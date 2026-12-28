"""Interrupted runs, stale plans and damaged backups. Everything here uses simulated phones."""

from __future__ import annotations

import asyncio
import io
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from iphone_optimizer import cli, desktop, mcp_server, service
from iphone_optimizer.demo import demo_plan
from iphone_optimizer.executor.runner import HybridExecutor, RunStatus, StepStatus, exclusive
from iphone_optimizer.model.layout import (
    AppItem,
    FolderItem,
    LayoutState,
    fingerprint,
    from_icon_state,
    layout_matches,
    placed_bundle_ids,
    to_root_archive,
)
from iphone_optimizer.optimizer.engine import OptimizerEngine, fit_to_device
from iphone_optimizer.telemetry.biome import AppMetrics, BiomeSummary, CF_EPOCH, friendly_name
from iphone_optimizer.transports.lockdown import LockdownDeviceInfo, LockdownTransport, device_errors
from iphone_optimizer.transports.mirror import DOCK_Y, HumanActionRequired, MirrorHealth, MirrorTransport, PauseReason
from iphone_optimizer.transports.negotiator import ExecutionMode, TransportCapabilities, negotiate_transport

PHONE = LockdownDeviceInfo(udid="phone", connection_type="USB")
USB = TransportCapabilities(lockdown_devices=[PHONE], mirror=MirrorHealth(installed=False))
MIRROR = TransportCapabilities(mirror=MirrorHealth(installed=True, doctor_ok=True))


def real_plan():
    return demo_plan().model_copy(update={"device_id": "real-stream"})


def summary(**opens: int) -> BiomeSummary:
    apps = [
        AppMetrics(bundle_id=name.replace("_", "."), display_name=name, opens=n, manual_opens=n, friction_score=n)
        for name, n in opens.items()
    ]
    return BiomeSummary(
        device_id="real-stream", start_time=CF_EPOCH, end_time=CF_EPOCH, days=7,
        total_events=1, total_opens=sum(opens.values()), apps=apps, daily_friction_cost=10,
    )


class Phone:
    """A Lockdown phone that keeps its layout, and can lose the connection around a write."""

    def __init__(self, fail: str = "") -> None:
        self.raw = [["old.app"], ["com.apple.Maps"]]
        self.installed = {bid: {} for bid in placed_bundle_ids(demo_plan().target_layout) | {"old.app"}}
        self.fail = fail
        self.writes = 0

    async def read_layout(self):
        return from_icon_state(self.raw, self.installed), self.raw, self.installed

    async def apply_layout(self, target, installed_apps=None):
        self.writes += 1
        fail, self.fail = self.fail, ""
        if fail in ("before", "hang"):
            await asyncio.sleep(30 if fail == "hang" else 0)
            raise ConnectionError
        self.raw = to_root_archive(target)
        if fail == "after":
            raise ConnectionError
        return {"verified": True}


# Lockdown writes


@pytest.mark.parametrize(("fail", "writes"), [("before", 2), ("after", 1)])
async def test_resume_after_a_lost_connection_reads_the_phone_first(tmp_path, fail, writes) -> None:
    phone = Phone(fail)
    ex = HybridExecutor(tmp_path, lockdown=phone)
    run = await ex.execute_plan(real_plan(), negotiate_transport(USB), dry_run=False)
    assert run.status == RunStatus.INTERRUPTED
    # A new process has no memory of the first one.
    resumed = await HybridExecutor(tmp_path, lockdown=phone).resume_run(run.run_id)
    assert resumed.status == RunStatus.COMPLETED
    assert phone.writes == writes


async def test_resume_does_not_overwrite_a_layout_changed_by_hand(tmp_path) -> None:
    phone = Phone("before")
    ex = HybridExecutor(tmp_path, lockdown=phone)
    run = await ex.execute_plan(real_plan(), negotiate_transport(USB), dry_run=False)
    phone.raw = [["someone.else"], []]
    resumed = await ex.resume_run(run.run_id)
    assert resumed.status == RunStatus.FAILED and phone.writes == 1
    assert "neither the plan nor the backup" in resumed.steps[1].error


async def test_a_cancelled_or_killed_write_can_resume(tmp_path) -> None:
    phone = Phone("hang")
    ex = HybridExecutor(tmp_path, lockdown=phone)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(ex.execute_plan(real_plan(), negotiate_transport(USB), dry_run=False), 0.1)
    run = ex.latest_run()
    assert run.status == RunStatus.INTERRUPTED and run.steps[1].status == StepStatus.INTERRUPTED
    # A killed process cannot record the interruption.
    run.status, run.steps[1].status = RunStatus.RUNNING, StepStatus.RUNNING
    ex.save_run(run)
    with exclusive(tmp_path), pytest.raises(RuntimeError, match="in progress"):
        await ex.resume_run(run.run_id)
    assert (await ex.resume_run(run.run_id)).status == RunStatus.COMPLETED


@pytest.mark.parametrize(("fail", "message"), [("after", None), ("before", "Home Screen is as it was")])
async def test_desktop_reports_what_happened_after_a_lost_connection(tmp_path, monkeypatch, fail, message) -> None:
    phone = Phone(fail)
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=USB))
    monkeypatch.setattr(LockdownTransport, "read_layout", lambda self: phone.read_layout())
    monkeypatch.setattr(LockdownTransport, "apply_layout", lambda self, *a, **kw: phone.apply_layout(*a, **kw))
    plan = service.merge_with_phone(real_plan(), (await phone.read_layout())[0]).model_dump_json()
    request = desktop.Request(action="apply", plan=plan, device="phone", confirmed=True)
    if message:
        with pytest.raises(RuntimeError, match=message):
            await desktop.handle(request, tmp_path)
    else:
        assert "applied and verified" in (await desktop.handle(request, tmp_path))["message"]
    assert phone.writes == 1


async def test_desktop_review_names_the_actual_problem(monkeypatch) -> None:
    two = USB.model_copy(update={"lockdown_devices": [PHONE, LockdownDeviceInfo(udid="other", connection_type="USB")]})
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=two))
    request = json.dumps({"action": "review", "plan": real_plan().model_dump_json()}).encode()
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(request)))
    assert "Multiple paired devices" in (await desktop.respond())["error"]


def test_driver_errors_become_next_steps() -> None:
    driver = pytest.importorskip("pymobiledevice3.exceptions")
    for error, text in ((driver.PasswordRequiredError(), "locked"), (driver.NotPairedError(), "trust"), (ConnectionError(), "Lost")):
        with pytest.raises(RuntimeError, match=text), device_errors():
            raise error
    with pytest.raises(ConnectionError), device_errors(writing=True):
        raise ConnectionError


async def test_usb_is_preferred_when_the_phone_is_also_on_wifi(monkeypatch) -> None:
    usbmux = pytest.importorskip("pymobiledevice3.usbmux")
    found = [SimpleNamespace(connection_type=kind, serial="phone") for kind in ("Network", "USB")]
    monkeypatch.setattr(usbmux, "list_devices", AsyncMock(return_value=found))
    assert [d.connection_type for d in await LockdownTransport.discover_devices()] == ["USB", "Network"]


# Widgets


def widget(name: str, size: str = "small") -> dict:
    """A widget as an iPhone sends it over USB: no display name, and typed private data."""
    return {
        "iconType": "custom", "elementType": "widget", "gridSize": size, "displayIdentifier": f"ID-{name}",
        "containerBundleIdentifier": "com.apple.weather", "widgetIdentifier": "com.apple.weather",
        "intent": {"secret": b"\xff\x00", "date": datetime(2026, 1, 1)},
    }


@pytest.fixture
def widget_phone(monkeypatch) -> Phone:
    phone = Phone()
    phone.installed["com.apple.weather"] = {"CFBundleDisplayName": "Weather"}
    phone.raw = [["old.app"], ["com.apple.Maps", widget("top"), widget("big", "large"), widget("wide", "medium")], [widget("other")]]
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=USB))
    monkeypatch.setattr(LockdownTransport, "read_layout", lambda self: phone.read_layout())
    monkeypatch.setattr(LockdownTransport, "apply_layout", lambda self, *a, **kw: phone.apply_layout(*a, **kw))
    monkeypatch.setattr(LockdownTransport, "device_info", AsyncMock(return_value=PHONE))
    return phone


async def review_and_apply(tmp_path, plan):
    review = await desktop.handle(desktop.Request(action="review", plan=plan), tmp_path)
    request = desktop.Request(action="apply", plan=review["plan"], device="phone", confirmed=True)
    return review, lambda: desktop.handle(request, tmp_path)


async def test_the_review_shows_exactly_the_widgets_that_are_written(tmp_path, widget_phone) -> None:
    before = list(widget_phone.raw)
    review, apply = await review_and_apply(tmp_path, real_plan().model_dump_json())
    target = service.OptimizationPlan.model_validate_json(review["plan"]).target_layout
    assert "secret" not in json.dumps(review)
    assert [item.display_name for item in target.pages[0][:2]] == ["Weather", "Weather"]
    assert "Weather widget: Page 1 -> Page 2" in review["changes"]
    assert not any("Smart Stack" in note for note in review["followups"]), "kept widgets used the reserved rows"
    done = await apply()
    pages = widget_phone.raw["iconLists"]
    # Bytes and dates come back exactly as the phone sent them.
    assert pages[0][:2] == [before[1][1], before[1][3]] and pages[1][:2] == [before[1][2], before[2][0]]
    on_phone = (await widget_phone.read_layout())[0]
    assert layout_matches(target, on_phone)
    assert fingerprint(LayoutState.model_validate_json(done["current"])) == fingerprint(on_phone), "the last page shows the iPhone"
    written = widget_phone.raw
    review, apply = await review_and_apply(tmp_path, real_plan().model_dump_json())
    assert review["changes"] == ["No apps change place."]
    await apply()
    assert widget_phone.raw == written


async def test_other_pages_go_to_app_library_unless_they_are_kept(tmp_path, widget_phone, monkeypatch) -> None:
    history = summary(com_apple_Maps=9, com_apple_Music=5, com_apple_camera=3).model_copy(update={"days": 28})
    monkeypatch.setattr(service, "analyze_biome", lambda **kw: history)
    monkeypatch.setattr(desktop, "discover_iphone_device_dir", lambda: tmp_path)
    before = (await widget_phone.read_layout())[0]
    widgets = {item.unique_identifier for page in before.pages for item in page if item.kind == "widget"}
    leaving = placed_bundle_ids(before) - {"com.apple.Maps", "com.apple.Music", "com.apple.camera"}
    assert leaving

    async def analyze(**choice):
        return await desktop.handle(desktop.Request(action="analyze", **choice), tmp_path)

    review, apply = await review_and_apply(tmp_path, (await analyze())["plan"])
    assert review["leaving"] == len(leaving) and review["changes"][0].startswith(f"Moves to App Library ({len(leaving)})")
    assert (await analyze(keepPages=True))["leaving"] == 0
    await apply()
    after = (await widget_phone.read_layout())[0]
    assert not leaving & placed_bundle_ids(after)
    assert widgets == {item.unique_identifier for page in after.pages for item in page if item.kind == "widget"}


async def test_a_widget_switch_moves_it_off_page_1_and_back(tmp_path, widget_phone, monkeypatch) -> None:
    monkeypatch.setattr(service, "analyze_biome", lambda **kw: summary(com_apple_Maps=9, com_apple_Music=5, com_apple_camera=3))
    monkeypatch.setattr(desktop, "discover_iphone_device_dir", lambda: tmp_path)

    async def plan(**widgets: bool):
        reply = await desktop.handle(desktop.Request(action="analyze", widgets=widgets), tmp_path)
        layout = service.OptimizationPlan.model_validate_json(reply.get("fitted") or reply["plan"]).target_layout
        return reply, [[item.unique_identifier for item in page if item.kind == "widget"] for page in layout.pages[:2]]

    assert (await plan())[1] == [[]], "no iPhone was read yet"
    await review_and_apply(tmp_path, (await plan())[0]["plan"])
    reply, widgets = await plan()
    assert widgets == [["ID-top", "ID-wide"], ["ID-big", "ID-other"]] and reply["oneTap"] == 100
    reply, widgets = await plan(**{"ID-wide": False, "ID-other": True, "deleted": False})
    assert widgets == [["ID-top", "ID-other"], ["ID-big", "ID-wide"]]
    assert "Weather widget: Page 1 -> new Page 2" in reply["changes"] and widget_phone.writes == 0
    # The switch position is part of the plan, so a review and an apply use it too.
    _, apply = await review_and_apply(tmp_path, reply["plan"])
    await apply()
    assert (await plan())[1] == widgets


async def test_a_reviewed_layout_keeps_what_the_phone_has_but_a_plan_cannot_add(tmp_path, widget_phone) -> None:
    widget_phone.installed["old.game"] = {"CFBundleDisplayName": "Old game", "IsDemotedApp": True}
    offloaded = {"displayIdentifier": "old.game", "displayName": "Old game"}
    alone = {"displayName": "Alone", "listType": "folder", "iconLists": [["old.app"]]}
    clip = {"displayIdentifier": "c1", "displayName": "Recipes", "webClipURL": "https://example.com"}
    widget_phone.raw = [[], ["com.apple.Maps"], [offloaded, alone, clip]]
    review, apply = await review_and_apply(tmp_path, real_plan().model_dump_json())
    target = service.OptimizationPlan.model_validate_json(review["plan"]).target_layout
    assert {"Old game", "Alone", "Recipes"} <= {item.display_name for page in target.pages for item in page}
    await apply()
    assert fingerprint((await widget_phone.read_layout())[0]) == fingerprint(target)


async def test_an_app_deleted_from_app_library_after_the_review_stops_the_apply(tmp_path, widget_phone) -> None:
    _, apply = await review_and_apply(tmp_path, real_plan().model_dump_json())
    del widget_phone.installed["com.apple.Music"]
    with pytest.raises(RuntimeError, match="No longer available.*Music"):
        await apply()
    assert widget_phone.writes == 0 and [path.name for path in tmp_path.iterdir()] == ["phone.json"]


@pytest.mark.parametrize("change", [
    lambda page: page.pop(1), lambda page: page.append(widget("new")), lambda page: page.insert(0, page.pop(3)),
    lambda page: page.append("new.app"),
])
async def test_a_phone_changed_after_the_review_needs_a_new_review(tmp_path, widget_phone, change) -> None:
    _, apply = await review_and_apply(tmp_path, real_plan().model_dump_json())
    change(widget_phone.raw[1])
    with pytest.raises(RuntimeError, match="changed after the review"):
        await apply()
    assert widget_phone.writes == 0 and [path.name for path in tmp_path.iterdir()] == ["phone.json"]


@pytest.mark.parametrize(("fail", "writes"), [("before", 2), ("after", 1)])
async def test_kept_widgets_survive_an_interrupted_write(tmp_path, widget_phone, fail, writes) -> None:
    before = list(widget_phone.raw)
    widget_phone.fail = fail
    _, run = await service.run_apply(real_plan(), ExecutionMode.LOCKDOWN, dry_run=False, state_dir=tmp_path)
    assert run.status == RunStatus.INTERRUPTED
    assert (await service.run_resume(run.run_id, tmp_path)).status == RunStatus.COMPLETED
    assert widget_phone.writes == writes and widget_phone.raw["iconLists"][0][0] == before[1][1]


# Plans


def test_plan_fits_the_apps_on_the_phone() -> None:
    plan = real_plan()
    installed = {bid: {} for bid in placed_bundle_ids(plan.target_layout)}
    installed["com.apple.Music"] = {"CFBundleDisplayName": "Musik"}
    installed["com.apple.camera"] = {"SBAppTags": ["hidden"]}
    del installed["com.apple.Maps"], installed["net.kortina.labs.Venmo"], installed["com.apple.weather"]
    fitted, dropped = fit_to_device(plan, installed)
    page = fitted.target_layout.pages[0]
    assert sorted(dropped) == ["Camera", "Maps", "Venmo", "Weather"]
    assert page[0].display_name == "Musik" and "Musik" in fitted.ascii_preview
    assert not any(isinstance(item, FolderItem) for item in page), "a folder with one app left becomes that app"
    assert sorted(fitted.target_layout.pins[0].values()) == list(range(8, 8 + len(page)))
    assert all("Weather" not in stack.widgets for stack in fitted.target_layout.smart_stacks_to_create)


def test_apps_that_can_never_be_placed_are_not_planned() -> None:
    plan = OptimizerEngine().build_plan(summary(com_apple_TVRemoteApp=90, com_apple_MobileSMS=50))
    assert placed_bundle_ids(plan.target_layout) == {"com.apple.MobileSMS"}


def test_social_apps_can_be_allowed(monkeypatch) -> None:
    monkeypatch.setattr(service, "analyze_biome", lambda **kw: summary(com_burbn_instagram=300, com_apple_MobileSMS=50))
    _, plan = service.build_optimization_plan()
    assert "com.burbn.instagram" not in placed_bundle_ids(plan.target_layout)
    _, plan = service.build_optimization_plan(allow_on_home=["com.burbn.instagram"])
    assert "com.burbn.instagram" in placed_bundle_ids(plan.target_layout)
    with pytest.raises(ValueError, match="both allowed and kept"):
        service.build_optimization_plan(allow_on_home=["a"], keep_in_library=["a"])


def test_parts_of_ios_are_not_offered_as_apps(monkeypatch) -> None:
    monkeypatch.setattr(service, "analyze_biome", lambda **kw: summary(com_apple_ControlCenter=90, com_apple_MobileSMS=50, com_apple_Fitness=9))
    _, plan = service.build_optimization_plan(smart_stacks=0)
    assert set(placed_bundle_ids(plan.target_layout)) == {"com.apple.MobileSMS", "com.apple.Fitness"}


def test_apps_can_be_pinned(monkeypatch) -> None:
    opens = {f"com_example_a{i}": 100 - i for i in range(40)}
    monkeypatch.setattr(service, "analyze_biome", lambda **kw: summary(com_ubercab_UberEats=50, net_kortina_labs_Venmo=50, com_reddit_Reddit=1, **opens))
    _, plan = service.build_optimization_plan(
        smart_stacks=0, pin_in_dock=["com.example.a39"], pin_on_page=["com.reddit.Reddit", "com.example.a0", "com.ubercab.UberEats"],
    )
    layout = plan.target_layout
    assert layout.dock[0].bundle_id == "com.example.a39" and len(layout.dock) == 4
    direct = [item.bundle_id for item in layout.pages[0] if isinstance(item, AppItem)]
    assert {"com.reddit.Reddit", "com.example.a0", "com.ubercab.UberEats"} == set(direct[:3])


def test_names_match_the_labels_on_the_phone() -> None:
    for bundle_id, name in {
        "com.zhiliaoapp.musically": "TikTok", "com.apple.DocumentsApp": "Files",
        "com.example.PhotoEditorApp": "Photo Editor", "com.example.my-notes.ios": "My Notes",
    }.items():
        assert friendly_name(bundle_id) == name


async def test_mcp_applies_only_the_previewed_plan(tmp_path, monkeypatch) -> None:
    phone = Phone()
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=USB))
    monkeypatch.setattr(LockdownTransport, "read_layout", lambda self: phone.read_layout())
    monkeypatch.setattr(LockdownTransport, "apply_layout", lambda self, *a, **kw: phone.apply_layout(*a, **kw))
    for name in ("save_plan", "load_plan", "run_apply"):
        fn = getattr(service, name)
        monkeypatch.setattr(mcp_server, name, lambda *a, fn=fn, **kw: fn(*a, state_dir=tmp_path, **kw))
    plan_id = mcp_server.save_plan(real_plan())
    with pytest.raises(ValueError, match="Preview this plan"):
        await mcp_server.apply_plan(plan_id, confirm=True)
    preview = await mcp_server.apply_plan(plan_id, mode=ExecutionMode.LOCKDOWN)
    assert preview["dry_run"] and preview["plan_id"] != plan_id and phone.writes == 0
    assert any(line.startswith("Maps: Page 1") or "Gmail" in line for line in preview["changes"])
    # No new analysis happens on confirm, and a different phone is refused.
    monkeypatch.setattr(mcp_server, "build_optimization_plan", lambda **kw: pytest.fail("replanned"))
    other = USB.model_copy(update={"lockdown_devices": [LockdownDeviceInfo(udid="other", connection_type="USB")]})
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=other))
    with pytest.raises(RuntimeError, match="iPhone changed"):
        await mcp_server.apply_plan(preview["plan_id"], confirm=True)
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=USB))
    done = await mcp_server.apply_plan(preview["plan_id"], confirm=True)
    assert done["run"]["status"] == "completed"
    assert done["run"]["plan"]["target_layout"] == preview["run"]["plan"]["target_layout"]
    tools = {tool.name: tool.annotations for tool in await mcp_server.mcp.list_tools()}
    assert tools["analyze_usage"].readOnlyHint and tools["apply_plan"].destructiveHint


def test_saved_plans_are_pruned(tmp_path) -> None:
    ids = [service.save_plan(real_plan(), state_dir=tmp_path) for _ in range(23)]
    assert len(list((tmp_path / "plans").iterdir())) == 20
    with pytest.raises(ValueError, match="not a path"):
        service.load_plan("../" + ids[0], tmp_path)


# Backups


async def test_a_damaged_backup_does_not_hide_the_others(tmp_path, monkeypatch) -> None:
    ex = HybridExecutor(tmp_path)
    ex.save_backup("good", LayoutState(), [["a"], []], "phone")
    for name, manifest in (("empty", ""), ("list", "[1]")):
        ex.save_backup(name, LayoutState(), [["a"], []], "phone")
        (tmp_path / "backups" / name / "manifest.json").write_text(manifest)
    listed = {b["id"]: b for b in ex.list_backups()}
    assert set(listed) == {"good", "empty", "list"}
    assert listed["empty"]["error"] and "error" not in listed["good"]
    reply = await desktop.handle(desktop.Request(action="backups"), tmp_path)
    assert [b["id"] for b in reply["backups"] if b["available"]] == ["good"]
    monkeypatch.setattr(cli, "DEFAULT_STATE_DIR", tmp_path)
    assert "Unreadable" in CliRunner().invoke(cli.app, ["backups"]).output
    # The archive itself is intact, so naming the phone is enough to use it.
    with pytest.raises(ValueError, match="--udid"):
        await service.run_restore("empty", tmp_path, confirm=True)
    assert (await service.run_restore("empty", tmp_path))["dry_run"]


# Mirroring


class Screen(MirrorTransport):
    """The real gesture code against a simulated iPhone that allows duplicate icons, as iOS does."""

    def __init__(self, hidden: tuple[str, ...] = ()) -> None:
        super().__init__(activate_window=False)
        self.hidden = hidden
        self.view, self.query, self.finger = "home", "", None
        self.icons: list[tuple[str, int, int]] = []
        self.fail = lambda name, args: None
        self.delay = 0.0
        self._proc = SimpleNamespace(poll=lambda: None)

    def _sleep(self, seconds: float) -> None:
        super()._sleep(0)

    def _call(self, name, arguments=None):
        args = arguments or {}
        time.sleep(self.delay)
        self.fail(name, args)
        if name == "press_home":
            self.view = "home"
        elif name == "type_text":
            self.query = args["text"]
        elif name == "touch":
            if args["action"] == "end" and self.view == "home":
                self.view = "library"  # A sideways drag along the empty strip turns the page.
            elif args["action"] == "end" and self.finger:
                self.icons.append((self.query, *self.finger))
                self.view = "home"
            self.finger = (args.get("x"), args.get("y")) if args["action"] != "end" else None
        elif name == "describe_screen":
            # The Dock has no labels.
            rows = [(n, x, y + 38) for n, x, y in self.icons if y != DOCK_Y] or [("Search", 160, 592)]
            if self.view == "library":
                rows = [("Q App Library", 160, 100)] + [(self.query, 160, 250)] * (self.query not in self.hidden)
            return "\n".join(f'- "{n}" at ({x}, {y})' for n, x, y in rows)
        return ""


def mirror_plan():
    plan = real_plan()
    layout = plan.target_layout
    page = [item for item in layout.pages[0] if isinstance(item, AppItem)]
    return plan.model_copy(update={"target_layout": layout.model_copy(update={"smart_stacks_to_create": [], "pages": [page]})})


def fail_once(screen: Screen, match, error: Exception):
    def fail(name, args):
        if match(name, args):
            screen.fail = lambda *a: None
            raise error

    screen.fail = fail


async def start(tmp_path, screen):
    ex = HybridExecutor(tmp_path, mirror=screen)
    return ex, await ex.execute_plan(mirror_plan(), negotiate_transport(MIRROR, ExecutionMode.MIRROR), dry_run=False)


async def test_a_pause_after_the_drop_does_not_add_the_app_twice(tmp_path) -> None:
    screen = Screen()
    # Fail on the tap that leaves edit mode, just after the third app lands.
    fail_once(screen, lambda name, args: name == "tap" and len(screen.icons) == 3 and screen.view == "home",
              HumanActionRequired(PauseReason.TOUCH_ID_REQUIRED, "Touch ID"))
    ex, run = await start(tmp_path, screen)
    assert run.status == RunStatus.PAUSED_FOR_HUMAN and len(screen.icons) == 3
    run = await ex.resume_run(run.run_id)
    names = [name for name, *_ in screen.icons]
    assert run.status == RunStatus.COMPLETED and len(names) == len(set(names)) == 14
    assert run.steps[-1].result["mirror_labels_missing"] == []


async def test_a_drag_that_stops_partway_lifts_the_finger_and_asks(tmp_path) -> None:
    screen = Screen()
    fail_once(screen, lambda name, args: args.get("action") == "move" and args["y"] == DOCK_Y, RuntimeError("lost"))
    ex, run = await start(tmp_path, screen)
    assert screen.finger is None
    # An unknown result is never repeated without the user looking at the phone.
    assert run.status == RunStatus.PAUSED_FOR_HUMAN and run.pause_reason == "check_placement"
    dropped = len(screen.icons)
    run = await ex.resume_run(run.run_id)
    assert run.status == RunStatus.COMPLETED and len(screen.icons) == dropped + 3


async def test_a_missing_app_can_be_skipped(tmp_path, monkeypatch) -> None:
    screen = Screen(hidden=("Camera",))
    ex, run = await start(tmp_path, screen)
    assert run.status == RunStatus.PAUSED_FOR_HUMAN and "Camera" in run.pause_guidance
    assert (await ex.resume_run(run.run_id)).status == RunStatus.PAUSED_FOR_HUMAN
    monkeypatch.setattr(service, "MirrorTransport", lambda: screen)
    monkeypatch.setattr(screen, "close", lambda: None)
    run = await service.run_resume(run.run_id, tmp_path, skip=True)
    assert run.status == RunStatus.COMPLETED
    assert any("Skipped" in note and "Camera" in note for note in run.manual_followups)
    assert any("Not seen on Page 1" in note and "Camera" in note for note in run.manual_followups)


async def test_an_app_already_on_the_page_is_left_alone(tmp_path) -> None:
    screen = Screen()
    screen.icons = [("Maps", 269, 525)]
    _, run = await start(tmp_path, screen)
    assert [name for name, *_ in screen.icons].count("Maps") == 1
    assert any("'Maps' was already" in note for note in run.manual_followups)


async def test_mirroring_keeps_the_server_responsive_and_stops_on_cancel(tmp_path) -> None:
    screen = Screen()
    screen.delay = 0.02
    task = asyncio.create_task(start(tmp_path, screen))
    beats = 0
    while len(screen.icons) < 2:
        await asyncio.sleep(0.005)
        beats += 1
    assert beats > 20
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    placed = len(screen.icons)
    await asyncio.sleep(0.1)
    assert screen.finger is None and len(screen.icons) == placed
    assert HybridExecutor(tmp_path).latest_run().status == RunStatus.INTERRUPTED


def test_page_toggles_are_checkpointed_one_by_one() -> None:
    screen, seen = Screen(), []
    screen.hide_pages_in_edit_pages([1, 2], lambda page, done: seen.append((page, done)))
    assert seen == [(1, False), (1, True), (2, False), (2, True)]
    with pytest.raises(HumanActionRequired, match="Page 7"):
        screen.hide_pages_in_edit_pages([6])


def test_log_lines_from_mirroir_are_not_replies() -> None:
    mirror = MirrorTransport(activate_window=False)
    replies = io.StringIO('starting up\n{"jsonrpc":"2.0","id":1,"result":{}}\n')
    mirror._proc = SimpleNamespace(stdin=io.StringIO(), stdout=replies, kill=lambda: None)
    assert mirror._rpc("ping", {})["id"] == 1
