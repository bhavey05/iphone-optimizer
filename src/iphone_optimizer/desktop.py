"""One private JSON request per invocation of the bundled Mac helper."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, StrictBool

from .demo import DEMO_DEVICE, demo_plan
from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor, RunRecord, RunStatus, StepStatus, check_id
from .model.layout import FolderItem, LayoutState
from .optimizer.engine import OptimizationPlan
from .service import build_optimization_plan, run_apply, run_restore, run_resume
from .transports.lockdown import LockdownTransport
from .transports.negotiator import ExecutionMode


APPLY_TIMEOUT = 90


class Request(BaseModel, extra="forbid"):
    action: Literal["demo", "analyze", "review", "apply", "backups", "restore"]
    days: Literal[7, 14, 30] = 30
    stacks: int = Field(default=2, ge=0, le=2)
    exclude: list[str] = Field(default_factory=list)
    hidden: list[str] = Field(default_factory=list)
    allow: list[str] = Field(default_factory=list)
    plan: str = ""
    device: str = ""
    backup: str = ""
    confirmed: StrictBool = False


def _without_payloads(layout: LayoutState) -> str:
    """The preview needs names and sizes, not SpringBoard's private widget data."""
    pages = [
        [item.model_copy(update={"raw": None} | (
            {"pages": [[app.model_copy(update={"raw": None}) for app in page] for page in item.pages]} if isinstance(item, FolderItem) else {}
        )) for item in row]
        for row in [layout.dock, *layout.pages]
    ]
    return LayoutState(dock=pages[0], pages=pages[1:]).model_dump_json()


async def _finish_apply(run: RunRecord) -> dict:
    if run.status != RunStatus.COMPLETED:
        reason = next((step.error for step in run.steps if step.error), "Layout could not be verified.")
        raise RuntimeError(f"{reason} Check the phone and Backups before retrying.")
    return {"message": "Layout applied and verified. You can undo this change from Backups.", "followups": run.manual_followups}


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
    executor.lockdown = LockdownTransport(run.lockdown_udid)
    try:
        found = await asyncio.wait_for(executor.compare_with_phone(run), 20)
        if found == "applied":
            return await _finish_apply(await asyncio.wait_for(run_resume(run.run_id, state_dir), 30))
    except Exception as exc:
        raise RuntimeError(unknown) from exc
    if found == "unchanged":
        raise RuntimeError("The connection dropped before the layout changed. Your Home Screen is as it was. Try again.")
    raise RuntimeError(unknown)


async def handle(request: Request, state_dir: Path = DEFAULT_STATE_DIR) -> dict:
    if request.action == "demo":
        return {"plan": demo_plan().model_dump_json()}
    if request.action == "analyze":
        try:
            summary, plan = build_optimization_plan(
                request.days, request.exclude, request.hidden, request.stacks, allow_on_home=request.allow,
            )
        except PermissionError as exc:
            raise ValueError("Allow Full Disk Access for iPhone Optimizer, quit the app, then reopen it.") from exc
        except FileNotFoundError as exc:
            raise ValueError("No synced app history yet. Check Share Across Devices and Full Disk Access, then try again.") from exc
        return {
            "plan": plan.model_dump_json(),
            "apps": [{"id": app.bundle_id, "name": app.display_name, "opens": app.opens} for app in summary.apps],
            "opens": summary.total_opens, "days": summary.days, "lastSync": summary.end_time.date().isoformat(),
        }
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
        return {"message": "The layout was restored and checked on the iPhone. The one it replaced is saved in Backups."}

    plan = OptimizationPlan.model_validate_json(request.plan)
    if plan.device_id == DEMO_DEVICE:
        raise ValueError("Sample layouts are preview only.")
    if request.action == "review":
        transport, run = await run_apply(plan, ExecutionMode.LOCKDOWN, dry_run=True, state_dir=state_dir)
        device = transport.lockdown_device
        if not device:
            raise ValueError("Connect one trusted iPhone to this Mac.")
        info = await LockdownTransport(device.udid, device.connection_type).device_info()
        return {
            "device": device.udid, "name": info.device_name or "iPhone",
            "connection": "Wi-Fi" if device.connection_type == "Network" else "USB",
            # Apply exactly this plan: it uses only apps found on the phone.
            "plan": run.plan.model_dump_json(),
            "current": _without_payloads(run.layout_before) if run.layout_before else None,
            "changes": run.changes.lines() if run.changes else [],
            "steps": [step.description for step in run.steps], "followups": run.manual_followups,
        }
    if not request.confirmed or not request.device:
        raise ValueError("Review and confirm the destination iPhone before applying.")
    earlier = HybridExecutor(state_dir).latest_run()
    try:
        _, run = await asyncio.wait_for(run_apply(
            plan, ExecutionMode.LOCKDOWN, dry_run=False, state_dir=state_dir, expected_udid=request.device, reviewed=True,
        ), APPLY_TIMEOUT)
    except TimeoutError:
        run = None
    if run is None or run.status == RunStatus.INTERRUPTED:
        return await _settle_interrupted(state_dir, earlier.run_id if earlier else None)
    return await _finish_apply(run)


async def respond() -> dict:
    request = Request.model_validate_json(sys.stdin.buffer.read())
    try:
        return await asyncio.wait_for(handle(request), {"apply": 150, "restore": 90}.get(request.action, 45))
    except TimeoutError:
        return {"error": {
            "review": "The iPhone did not respond in time. Unlock it, keep it awake, and try again. A USB cable is faster than Wi-Fi.",
            "restore": "The restore timed out. Check the iPhone. If the layout is wrong, use the newest entry in Backups.",
        }.get(request.action, "The operation timed out. Try again.")}
    except Exception as exc:
        return {"error": str(exc) or "The operation failed. Check your iPhone and try again."}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(respond())))
