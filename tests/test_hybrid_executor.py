from __future__ import annotations

import json
import plistlib
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from iphone_optimizer import service
from iphone_optimizer.executor.runner import HybridExecutor, RunStatus, StepStatus
from iphone_optimizer.model.layout import AppItem, LayoutState, SmartStackSpec, WidgetItem
from iphone_optimizer.optimizer.engine import OptimizationPlan
from iphone_optimizer.transports import lockdown, negotiator
from iphone_optimizer.transports.lockdown import LockdownDeviceInfo, LockdownTransport
from iphone_optimizer.transports.mirror import HumanActionRequired, MirrorHealth, MirrorTransport, PauseReason
from iphone_optimizer.transports.negotiator import ExecutionMode, TransportCapabilities, negotiate_transport


def _sample_plan() -> OptimizationPlan:
    layout = LayoutState(
        dock=[AppItem(bundle_id="com.apple.MobileSMS", display_name="Messages")],
        pages=[[AppItem(bundle_id="com.google.Gmail", display_name="Gmail")]],
        hidden_pages=[1],
        smart_stacks_to_create=[SmartStackSpec(slot_name="top_left", widgets=["Google Calendar", "Reminders"])],
    )
    return OptimizationPlan(
        device_id="test-dev",
        target_layout=layout,
    )


def test_transport_negotiator_prefers_hybrid_and_never_picks_mirroring_alone(monkeypatch) -> None:
    wifi_dev = LockdownDeviceInfo(udid="WIFI-001", connection_type="Network")
    mirror_ok = MirrorHealth(installed=True, doctor_ok=True, screen_live=True, summary="ok")
    mirror_off = MirrorHealth(installed=False, doctor_ok=False, summary="missing")

    # 1. Wi-Fi Lockdown + Mirror -> HYBRID
    tp1 = negotiate_transport(TransportCapabilities(lockdown_devices=[wifi_dev], mirror=mirror_ok))
    assert tp1.selected_mode == ExecutionMode.HYBRID
    assert tp1.uses_lockdown and tp1.uses_mirror
    bulk = negotiate_transport(
        TransportCapabilities(lockdown_devices=[wifi_dev], mirror=mirror_ok),
        needs_widgets=False, needs_hidden_pages=False,
    )
    assert bulk.selected_mode == ExecutionMode.LOCKDOWN and not bulk.uses_mirror

    # 2. Mirror only (no paired phone) -> never picked automatically, only when asked for by name
    with pytest.raises(RuntimeError, match="No trusted iPhone found. Connect one by USB.*--mode mirror"):
        negotiate_transport(TransportCapabilities(lockdown_devices=[], mirror=mirror_ok))
    with pytest.raises(RuntimeError, match="Connect one by USB") as nothing:
        negotiate_transport(TransportCapabilities(lockdown_devices=[], mirror=mirror_off))
    assert "mirror" not in str(nothing.value).lower()
    monkeypatch.setattr(negotiator, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="device driver is missing"):
        negotiate_transport(TransportCapabilities(lockdown_devices=[], mirror=mirror_off))
    tp2 = negotiate_transport(TransportCapabilities(lockdown_devices=[], mirror=mirror_ok), ExecutionMode.MIRROR)
    assert tp2.selected_mode == ExecutionMode.MIRROR
    assert not tp2.uses_lockdown and tp2.uses_mirror

    # 3. Lockdown only -> LOCKDOWN + manual follow-ups for widgets/hidden pages
    tp3 = negotiate_transport(TransportCapabilities(lockdown_devices=[wifi_dev], mirror=mirror_off))
    assert tp3.selected_mode == ExecutionMode.LOCKDOWN
    assert len(tp3.manual_followups) == 2


class _FakeLockdown:
    def __init__(self) -> None:
        self.apply_calls = 0

    async def read_layout(self) -> tuple[LayoutState, Any, dict[str, dict[str, Any]]]:
        st = LayoutState(dock=[AppItem(bundle_id="com.apple.MobileSMS", display_name="Messages")], pages=[[]])
        return st, [[{"bundleIdentifier": "com.apple.MobileSMS"}], []], {"com.apple.MobileSMS": {}, "com.google.Gmail": {}}

    async def apply_layout(self, target: LayoutState, installed_apps: dict[str, Any] | None = None) -> dict[str, Any]:
        self.apply_calls += 1
        return {"verified": True, "dock_count": len(target.dock), "page_count": len(target.pages)}


class _FakeMirror:
    def __init__(self, fail_once_with_touch_id: bool = False) -> None:
        self.fail_once = fail_once_with_touch_id
        self.added_widgets: list[str] = []
        self.hidden_pages: list[int] = []

    def describe_screen(self) -> list[tuple[str, int, int]]:
        return [("Google Calendar", 91, 244), ("Gmail", 55, 322)]

    def press_home(self) -> None:
        pass

    def add_widget(self, query: str, on_change) -> None:
        if self.fail_once and self.added_widgets:
            self.fail_once = False
            raise HumanActionRequired(
                PauseReason.TOUCH_ID_REQUIRED,
                "Approve Touch ID on Mac, then resume.",
            )
        self.added_widgets.append(query)
        on_change(query, True)

    def hide_pages_in_edit_pages(self, indices: list[int], on_change) -> None:
        self.hidden_pages.extend(indices)


@pytest.mark.asyncio
async def test_hybrid_executor_checkpoints_and_resumes_after_touch_id(tmp_path: Path) -> None:
    plan = _sample_plan()
    tp = negotiate_transport(
        TransportCapabilities(
            lockdown_devices=[LockdownDeviceInfo(udid="WIFI-1", connection_type="Network")],
            mirror=MirrorHealth(installed=True, doctor_ok=True, screen_live=True),
        )
    )
    ld = _FakeLockdown()
    mirror = _FakeMirror(fail_once_with_touch_id=True)
    ex = HybridExecutor(state_dir=tmp_path, lockdown=ld, mirror=mirror)  # type: ignore[arg-type]

    # 1. Dry-run never touches transports
    dry = await ex.execute_plan(plan, tp, dry_run=True)
    assert dry.status == RunStatus.DRY_RUN
    assert ld.apply_calls == 0
    assert not list(tmp_path.iterdir())
    # Even a persisted dry run created by an older version cannot bypass confirmation.
    ex.save_run(dry)
    with pytest.raises(ValueError, match="Only paused"):
        await ex.resume_run(dry.run_id)

    # 2. Live run completes backup + lockdown_apply, then pauses cleanly on Touch ID during Smart Stack
    rec = await ex.execute_plan(plan, tp, dry_run=False)
    assert rec.status == RunStatus.PAUSED_FOR_HUMAN
    assert rec.pause_reason == PauseReason.TOUCH_ID_REQUIRED.value
    assert ld.apply_calls == 1
    assert rec.steps[0].status == StepStatus.COMPLETED  # backup
    assert rec.steps[1].status == StepStatus.COMPLETED  # lockdown_apply
    assert rec.steps[2].status == StepStatus.PAUSED     # mirror_create_stack
    assert mirror.added_widgets == ["Google Calendar"]

    # 3. Resume runs ONLY remaining steps (lockdown_apply is NOT re-run!)
    resumed = await ex.resume_run(rec.run_id)
    assert resumed.status == RunStatus.COMPLETED
    assert ld.apply_calls == 1  # idempotent checkpoint!
    assert mirror.added_widgets == ["Google Calendar", "Reminders"]
    assert mirror.hidden_pages == [1]
    assert len(ex.list_backups()) == 1


def test_ambiguous_device_selection_is_rejected() -> None:
    caps = TransportCapabilities(
        lockdown_devices=[LockdownDeviceInfo(udid=serial, connection_type="USB") for serial in ("A", "B")],
        mirror=MirrorHealth(installed=False),
    )
    with pytest.raises(RuntimeError, match="Multiple paired devices"):
        negotiate_transport(caps)


@pytest.mark.asyncio
async def test_failed_readback_stops_before_mirroring(tmp_path: Path) -> None:
    ld = _FakeLockdown()
    ld.apply_layout = AsyncMock(return_value={"verified": False})
    mirror = _FakeMirror()
    caps = TransportCapabilities(
        lockdown_devices=[LockdownDeviceInfo(udid="A", connection_type="USB")],
        mirror=MirrorHealth(installed=True, doctor_ok=True),
    )
    ex = HybridExecutor(state_dir=tmp_path, lockdown=ld, mirror=mirror)
    result = await ex.execute_plan(_sample_plan(), negotiate_transport(caps), dry_run=False)
    assert result.status == RunStatus.FAILED
    assert "readback mismatch" in result.steps[1].error
    assert not mirror.added_widgets
    with pytest.raises(ValueError, match="Only paused"):
        await ex.resume_run(result.run_id)


@pytest.mark.asyncio
async def test_typed_backup_and_restore_are_bound_to_original_device(tmp_path, monkeypatch) -> None:
    raw = {"iconType": "custom", "displayName": "Calendar", "gridSize": "small", "data": b"\xff\x00", "date": datetime(2026, 1, 1)}
    widget = WidgetItem(display_name="Calendar", raw=raw)
    state = LayoutState(pages=[[widget]])
    ld = _FakeLockdown()
    ld.read_layout = AsyncMock(return_value=(state, [[], [raw]], {"com.google.Gmail": {}}))
    ld.apply_layout = AsyncMock(return_value={"verified": True})
    caps = TransportCapabilities(
        lockdown_devices=[LockdownDeviceInfo(udid="original", connection_type="Network")],
        mirror=MirrorHealth(installed=False),
    )
    ex = HybridExecutor(state_dir=tmp_path, lockdown=ld)
    record = await ex.execute_plan(_sample_plan(), negotiate_transport(caps), dry_run=False)
    assert record.status == RunStatus.COMPLETED
    assert ld.read_layout.await_count == 1
    assert ld.apply_layout.await_args.args[0].pages[-1] == [widget]
    assert plistlib.loads((Path(record.backup_dir) / "raw_icon_state.plist").read_bytes()) == [[], [raw]]
    probe = AsyncMock(return_value=caps)
    restore = AsyncMock(return_value={"restored": True})
    monkeypatch.setattr(service, "probe_capabilities", probe)
    monkeypatch.setattr(LockdownTransport, "restore_archive", restore)
    current = LayoutState(dock=[AppItem(bundle_id="com.google.Gmail")])
    monkeypatch.setattr(LockdownTransport, "read_layout", AsyncMock(return_value=(current, [["com.google.Gmail"]], {"new.app": {}})))
    preview = await service.run_restore(record.run_id, tmp_path)
    assert preview["dry_run"] and not preview["restored"]
    probe.assert_not_awaited()
    caps.lockdown_devices = [LockdownDeviceInfo(udid="wrong", connection_type="USB")]
    with pytest.raises(RuntimeError, match="original iPhone"):
        await service.run_restore(record.run_id, tmp_path, confirm=True)
    restore.assert_not_awaited()
    caps.lockdown_devices.append(LockdownDeviceInfo(udid="original", connection_type="USB"))
    result = await service.run_restore(record.run_id, tmp_path, confirm=True)
    assert result["restored"]
    restore.assert_awaited_once_with([[], [raw]], current, {"new.app": {}})
    # The replaced layout is itself restorable.
    safety = tmp_path / "backups" / result["safety_backup"]
    assert plistlib.loads((safety / "raw_icon_state.plist").read_bytes()) == [["com.google.Gmail"]]
    assert next(b for b in ex.list_backups() if b["id"] == safety.name)["reason"] == "before_restore"
    restore.side_effect = ConnectionError()
    with pytest.raises(RuntimeError, match="previous layout is saved as backup"):
        await service.run_restore(record.run_id, tmp_path, confirm=True)
    with pytest.raises(ValueError, match="not a path"):
        await service.run_restore("../other", tmp_path, confirm=True)


@pytest.mark.asyncio
async def test_legacy_restore_requires_explicit_original_device(tmp_path, monkeypatch) -> None:
    path = tmp_path / "backups" / "legacy"
    path.mkdir(parents=True)
    (path / "manifest.json").write_text(json.dumps({"mode": "lockdown", "lockdown_backup": True}))
    (path / "raw_icon_state.json").write_text(json.dumps([["com.apple.MobileSMS"], []]))
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="--udid"):
        await service.run_restore("legacy", tmp_path, confirm=True)


@pytest.mark.asyncio
async def test_lockdown_writes_unobserved_apps_to_library_and_detects_wrong_dock(monkeypatch) -> None:
    springboard = pytest.importorskip("pymobiledevice3.services.springboard")
    ld = LockdownTransport("original", "USB")
    monkeypatch.setattr(ld, "_connect", AsyncMock(return_value=AsyncMock()))
    sb = AsyncMock()
    sb.__aenter__.return_value = sb
    monkeypatch.setattr(springboard, "SpringBoardServicesService", lambda lockdown: sb)
    target = _sample_plan().target_layout
    sb.get_icon_state.return_value = [["com.google.Gmail"], ["com.apple.MobileSMS"]]
    apps = {"com.apple.MobileSMS": {}, "com.google.Gmail": {}, "unused": {}, "hidden": {"SBAppTags": ["hidden"]}}
    monkeypatch.setattr(lockdown.asyncio, "sleep", AsyncMock())
    result = await ld.apply_layout(target, installed_apps=apps)
    assert sb.set_icon_state.await_args.args[0]["ignored"] == ["unused"]
    assert not result["verified"]
    with pytest.raises(ValueError, match="missing installed apps"):
        await ld.apply_layout(target, installed_apps={"other": {}})
    sb.set_icon_state.assert_awaited_once()

    # A backup is a plain list. Sent like that, iOS puts every App Library app on the pages.
    saved = [[{"bundleIdentifier": "com.apple.MobileSMS"}], [{"bundleIdentifier": "com.google.Gmail"}]]
    sb.get_icon_state.return_value = saved
    assert (await ld.restore_archive(saved, LayoutState(), apps))["restored"]
    sent = sb.set_icon_state.await_args.args[0]
    assert (sent["buttonBar"], sent["iconLists"], sent["ignored"]) == (saved[0], saved[1:], ["unused"])


def test_mirror_pause_error_classifier() -> None:
    mt = MirrorTransport(activate_window=False)
    with pytest.raises(HumanActionRequired) as e1:
        mt._check_for_pause_error("Authenticate to access iPhone. Touch ID or enter your password to continue.")
    assert e1.value.reason == PauseReason.TOUCH_ID_REQUIRED

    with pytest.raises(HumanActionRequired) as e2:
        mt._check_for_pause_error("Could not bring 'iphone' to the front: the front window belongs to Google Chrome.")
    assert e2.value.reason == PauseReason.WINDOW_NOT_FRONTMOST

    with pytest.raises(HumanActionRequired) as e3:
        mt._check_for_pause_error("Connection Interrupted — Ensure iPhone is near your Mac.")
    assert e3.value.reason == PauseReason.CONNECTION_INTERRUPTED


def test_mirror_does_not_type_into_an_unrecognized_screen(monkeypatch) -> None:
    mirror = MirrorTransport(activate_window=False)
    monkeypatch.setattr(mirror, "press_home", lambda: None)
    monkeypatch.setattr(mirror, "drag_touch", lambda *a, **kw: None)
    monkeypatch.setattr(mirror, "describe_screen", lambda: [("Page 2", 150, 127)])
    monkeypatch.setattr(mirror, "call_tool", lambda *a: pytest.fail("unexpected gesture"))
    with pytest.raises(RuntimeError, match="App Library"):
        mirror.pull_app_from_app_library("Calendar", (50, 150))
