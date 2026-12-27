"""One private JSON request per invocation of the bundled Mac helper."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool

from .demo import DEMO_DEVICE, demo_plan
from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor, RunRecord, RunStatus, StepStatus, check_id, write_atomic
from .model.layout import (
    NEVER_ON_HOME_SCREEN,
    FolderItem,
    LayoutChanges,
    LayoutState,
    WidgetItem,
    app_icons,
    can_place,
    layout_changes,
    validate_layout,
)
from .optimizer.engine import OptimizationPlan, fit_to_device, merge_with_phone
from .service import build_optimization_plan, paired_device, run_apply, run_restore, run_resume
from .telemetry.biome import BUNDLE_FRIENDLY_NAMES, discover_iphone_device_dir, is_system_screen
from .transports.lockdown import LockdownTransport
from .transports.negotiator import ExecutionMode


APPLY_TIMEOUT = 90


class Request(BaseModel, extra="forbid"):
    action: Literal["demo", "analyze", "pair", "review", "apply", "backups", "restore"]
    days: Literal[7, 14, 30] = 30
    stacks: int = Field(default=0, ge=0, le=2)
    hidden: list[str] = Field(default_factory=list)
    dock: list[str] = Field(default_factory=list, max_length=4)
    page: list[str] = Field(default_factory=list)
    widgets: dict[str, StrictBool] = Field(default_factory=dict)
    keepPages: StrictBool = False
    plan: str = ""
    device: str = ""
    backup: str = ""
    confirmed: StrictBool = False
    wifi: StrictBool = False


def _without_payloads(layout: LayoutState) -> str:
    """The preview needs names and sizes, not SpringBoard's private widget data."""
    pages = [
        [item.model_copy(update={"raw": None} | (
            {"pages": [[app.model_copy(update={"raw": None}) for app in page] for page in item.pages]} if isinstance(item, FolderItem) else {}
        )) for item in row]
        for row in [layout.dock, *layout.pages]
    ]
    return LayoutState(dock=pages[0], pages=pages[1:]).model_dump_json()


class SavedPhone(BaseModel):
    """The iPhone as it was last read, so a plan can show its real widgets and pages before it is connected again."""

    read: datetime
    layout: LayoutState
    installed: dict[str, dict[str, Any]]


def _save_phone(layout: LayoutState, installed: dict[str, dict[str, Any]], state_dir: Path) -> str:
    current = _without_payloads(layout)
    used = ("CFBundleDisplayName", "CFBundleName", "SBAppTags", "IsDemotedApp")
    write_atomic(state_dir / "phone.json", SavedPhone(
        read=datetime.now(timezone.utc), layout=LayoutState.model_validate_json(current),
        installed={bid: {key: meta[key] for key in used if key in meta} for bid, meta in installed.items()},
    ).model_dump_json().encode())
    return current


def _saved_phone(state_dir: Path) -> SavedPhone | None:
    try:
        return SavedPhone.model_validate_json((state_dir / "phone.json").read_text())
    except (OSError, ValueError):
        return None


async def _read_phone(phone: LockdownTransport, state_dir: Path) -> dict:
    """What is on the iPhone after a change. The change is already checked, so a failed read here only costs the preview."""
    try:
        layout, _, installed = await asyncio.wait_for(phone.read_layout(), 20)
        return {"current": _save_phone(layout, installed, state_dir)}
    except Exception:
        return {}


def _impact(plan: OptimizationPlan, before: LayoutState | None) -> dict:
    return {
        "oneTap": plan.one_tap(plan.target_layout), "oneTapNow": plan.one_tap(before) if before else None, "opens": sum(plan.launches.values()),
    }


def _changes(changes: LayoutChanges | None) -> dict:
    return {"changes": changes.lines(), "leaving": len(changes.to_app_library)} if changes else {"changes": []}


async def _finish_apply(run: RunRecord) -> dict:
    if run.status != RunStatus.COMPLETED:
        reason = next((step.error for step in run.steps if step.error), "Layout could not be verified.")
        raise RuntimeError(f"{reason} Check the phone and Backups before retrying.")
    return {"message": "Layout applied and verified. You can undo this change from Backups.", "followups": run.manual_followups, "backup": run.run_id}


async def _settle_interrupted(state_dir: Path, earlier: str | None) -> dict:
    """After a timeout or lost connection, read the phone instead of leaving the user to guess."""
    executor = HybridExecutor(state_dir)
    run = executor.latest_run()
    started = run is not None and run.run_id != earlier and any(
        step.kind == "lockdown_apply" and step.status != StepStatus.PENDING for step in run.steps
    )
    if not started:
        raise RuntimeError("The iPhone did not respond in time. Nothing was changed. Unlock it, reconnect it, and try again.")
    unknown = f"The connection dropped during the change. Reconnect the iPhone and check it. Backup {run.run_id} has the original layout."
    try:
        executor.lockdown = await paired_device(run.lockdown_udid)
        found = await asyncio.wait_for(executor.compare_with_phone(run), 20)
        if found == "applied":
            reply = await _finish_apply(await asyncio.wait_for(run_resume(run.run_id, state_dir), 30))
            return reply | await _read_phone(executor.lockdown, state_dir)
    except Exception as exc:
        raise RuntimeError(unknown) from exc
    if found == "unchanged":
        raise RuntimeError("The connection dropped before the layout changed. Your Home Screen is as it was. Try again.")
    raise RuntimeError(unknown)


async def _pair() -> str:
    while True:
        try:
            return await LockdownTransport.pair_wireless(lambda code: _emit({"code": code}))
        except RuntimeError:
            # A mistyped code ends one attempt. Stay visible to the iPhone so the user can simply tap again.
            _emit({"message": "That code did not work. On your iPhone, tap Pair with iPhone Optimizer again to get a new one."})


async def _parent_exit() -> None:
    """Pairing waits for minutes. If the app quits meanwhile, this Mac must stop showing up on the iPhone."""
    parent = os.getppid()
    while os.getppid() == parent:
        await asyncio.sleep(1)


async def handle(request: Request, state_dir: Path = DEFAULT_STATE_DIR) -> dict:
    if request.action == "demo":
        return {"plan": demo_plan(request.stacks).model_dump_json()}
    if request.action == "analyze":
        # Each request is a new process, so this sees a permission granted while the app is open.
        try:
            if discover_iphone_device_dir() is None:
                return {"access": "empty"}
            summary, plan = build_optimization_plan(
                request.days, keep_in_library=request.hidden, smart_stacks=request.stacks,
                pin_in_dock=request.dock, pin_on_page=request.page, keep_pages=request.keepPages,
            )
        except PermissionError:
            return {"access": "denied"}
        plan.widget_choices = request.widgets
        phone, on_phone = _saved_phone(state_dir), {}
        fitted = plan
        if phone:
            fitted, unavailable = fit_to_device(plan, phone.installed)
            fitted = merge_with_phone(fitted, phone.layout)
            if errors := validate_layout(fitted.target_layout):
                raise ValueError(" ".join(errors))
            on_phone = {
                "fitted": fitted.model_dump_json(), "current": phone.layout.model_dump_json(), "phoneRead": phone.read.isoformat(),
                **_changes(layout_changes(phone.layout, fitted.target_layout, unavailable, fitted.keep_pages)),
            }
        return {
            "access": "ready",
            "plan": plan.model_dump_json(),
            "apps": [
                {"id": app.bundle_id, "name": app.display_name, "opens": app.launches,
                 "searches": app.search_opens, "known": app.bundle_id in BUNDLE_FRIENDLY_NAMES}
                for app in summary.apps if app.launches and app.bundle_id not in NEVER_ON_HOME_SCREEN
                and not is_system_screen(app.bundle_id) and (not phone or can_place(app.bundle_id, phone.installed))
            ],
            "days": summary.days, "lastSync": summary.end_time.date().isoformat(), **_impact(fitted, phone.layout if phone else None), **on_phone,
        }
    if request.action == "pair":
        pairing, app_quit = asyncio.create_task(_pair()), asyncio.create_task(_parent_exit())
        try:
            await asyncio.wait({pairing, app_quit}, return_when=asyncio.FIRST_COMPLETED)
            return {"device": pairing.result()} if pairing.done() else {}
        finally:
            pairing.cancel()
            app_quit.cancel()
            await asyncio.gather(pairing, app_quit, return_exceptions=True)
    if request.action == "backups":
        backups = []
        for item in HybridExecutor(state_dir).list_backups():
            device = item.get("lockdown_udid")
            backups.append({
                "id": item["id"], "date": item["created_at"], "mode": item.get("error") or item["mode"],
                "suffix": device[-6:] if device else "", "beforeRestore": item.get("reason") == "before_restore",
                "available": bool(device and (Path(item["path"]) / "raw_icon_state.plist").is_file()),
            })
        return {"backups": backups}
    if request.action == "restore":
        if not request.confirmed:
            raise ValueError("Confirm before restoring a backup.")
        directory = state_dir / "backups" / check_id(request.backup)
        if not (directory / "raw_icon_state.plist").is_file():
            raise ValueError("This backup has no restorable icon archive.")
        result = await run_restore(request.backup, state_dir, confirm=True)
        if not result["restored"]:
            raise ValueError(result["instructions"])
        reply = {"message": "The layout was restored and checked on the iPhone. The one it replaced is saved in Backups."}
        try:
            phone = await paired_device(json.loads((directory / "manifest.json").read_text())["lockdown_udid"])
        except Exception:
            return reply
        return reply | await _read_phone(phone, state_dir)

    plan = OptimizationPlan.model_validate_json(request.plan)
    if plan.device_id == DEMO_DEVICE:
        raise ValueError("Sample layouts are preview only.")
    if request.action == "review":
        transport, run = await run_apply(plan, ExecutionMode.LOCKDOWN, dry_run=True, state_dir=state_dir)
        device = transport.lockdown_device
        if not device:
            raise ValueError("Connect one trusted iPhone to this Mac.")
        phone = LockdownTransport(device.udid, device.connection_type)
        info = await phone.device_info()
        layouts = [layout for layout in (run.layout_before, run.plan.target_layout) if layout]
        shown = [icon.bundle_id for layout in layouts for icon in app_icons(layout) if icon.item_id != icon.bundle_id]
        shown += [item.app_id for layout in layouts for page in layout.pages for item in page if isinstance(item, WidgetItem) and item.app_id]
        try:
            icons = await asyncio.wait_for(phone.read_icons(list(dict.fromkeys(shown))), 20)
        except Exception:
            icons = {}  # Decoration only. The review is still valid without it.
        current = _save_phone(run.layout_before, run.installed, state_dir) if run.layout_before else None
        return {
            "icons": {bid: base64.b64encode(png).decode() for bid, png in icons.items()},
            "device": device.udid, "name": info.device_name or "iPhone",
            "connection": "USB" if device.connection_type.upper() == "USB" else "Wi-Fi",
            # Apply exactly this plan: it uses only apps found on the phone.
            "plan": run.plan.model_dump_json(),
            "current": current, **_impact(run.plan, run.layout_before),
            **_changes(run.changes),
            "steps": [step.description for step in run.steps], "followups": run.manual_followups,
        }
    if not request.confirmed or not request.device:
        raise ValueError("Review and confirm the destination iPhone before applying.")
    earlier = HybridExecutor(state_dir).latest_run()
    try:
        transport, run = await asyncio.wait_for(run_apply(
            plan, ExecutionMode.LOCKDOWN, dry_run=False, state_dir=state_dir, expected_udid=request.device, reviewed=True,
        ), APPLY_TIMEOUT)
    except TimeoutError:
        run = None
    if run is None or run.status == RunStatus.INTERRUPTED:
        return await _settle_interrupted(state_dir, earlier.run_id if earlier else None)
    reply = await _finish_apply(run)
    if device := transport.lockdown_device:
        reply |= await _read_phone(LockdownTransport(device.udid, device.connection_type), state_dir)
    if request.wifi:
        try:
            await asyncio.wait_for(LockdownTransport(request.device).allow_wifi(), 15)
        except Exception:
            reply["followups"] = [*reply["followups"], "Wi-Fi could not be turned on. Use the cable next time."]
    return reply


def _emit(update: dict) -> None:
    """A progress line before the final reply."""
    print(json.dumps(update), flush=True)


async def respond() -> dict:
    request = Request.model_validate_json(sys.stdin.buffer.read())
    try:
        return await asyncio.wait_for(handle(request), {"apply": 150, "restore": 90, "pair": 900}.get(request.action, 45))
    except TimeoutError:
        return {"error": {
            "review": "The iPhone did not respond in time. Unlock it, keep it awake, and try again. A USB cable is faster than Wi-Fi.",
            "pair": "No iPhone connected. Try again when you have it with you.",
            "restore": "The restore timed out. Check the iPhone. If the layout is wrong, use the newest entry in Backups.",
        }.get(request.action, "The operation timed out. Try again.")}
    except Exception as exc:
        return {"error": str(exc) or "The operation failed. Check your iPhone and try again."}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(respond())))
