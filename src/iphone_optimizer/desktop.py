"""One private JSON request per invocation of the bundled Mac helper."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, StrictBool

from .demo import DEMO_DEVICE, demo_plan
from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor, RunStatus, check_id
from .optimizer.engine import OptimizationPlan
from .service import build_optimization_plan, run_apply, run_restore
from .transports.lockdown import LockdownTransport
from .transports.negotiator import ExecutionMode


class Request(BaseModel, extra="forbid"):
    action: Literal["demo", "analyze", "review", "apply", "backups", "restore"]
    days: Literal[7, 14, 30] = 30
    stacks: int = Field(default=2, ge=0, le=2)
    exclude: list[str] = Field(default_factory=list)
    hidden: list[str] = Field(default_factory=list)
    plan: str = ""
    device: str = ""
    backup: str = ""
    confirmed: StrictBool = False


async def handle(request: Request, state_dir: Path = DEFAULT_STATE_DIR) -> dict:
    if request.action == "demo":
        return {"plan": demo_plan().model_dump_json()}
    if request.action == "analyze":
        try:
            summary, plan = build_optimization_plan(request.days, request.exclude, request.hidden, request.stacks)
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
            directory = Path(item["path"])
            meta = json.loads((directory / "manifest.json").read_text())
            device = meta.get("lockdown_udid")
            backups.append({
                "id": item["id"], "date": item["created_at"], "mode": item["mode"],
                "suffix": device[-6:] if device else "",
                "available": bool(device and meta.get("lockdown_backup") and (directory / "raw_icon_state.plist").is_file()),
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
        return {"message": "Your original layout was restored and checked on the iPhone."}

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
            "steps": [step.description for step in run.steps], "followups": run.manual_followups,
        }
    if not request.confirmed or not request.device:
        raise ValueError("Review and confirm the destination iPhone before applying.")
    _, run = await run_apply(
        plan, ExecutionMode.LOCKDOWN, dry_run=False, state_dir=state_dir, expected_udid=request.device,
    )
    if run.status != RunStatus.COMPLETED:
        reason = next((step.error for step in run.steps if step.error), "Layout could not be verified.")
        raise RuntimeError(f"{reason} Check the phone and Backups before retrying.")
    return {"message": "Layout applied and verified. You can undo this change from Backups.", "followups": run.manual_followups}


async def respond() -> dict:
    request = Request.model_validate_json(sys.stdin.buffer.read())
    try:
        return await asyncio.wait_for(handle(request), timeout=90 if request.confirmed else 20)
    except TimeoutError:
        return {"error": "The operation timed out. Check the iPhone and Backups before trying again."}
    except Exception as exc:
        if request.action == "review":
            return {"error": "Connect one unlocked iPhone, tap Trust if asked, and try again. You can also use Finder Wi-Fi sync."}
        return {"error": str(exc) or "The operation failed. Check your iPhone and try again."}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(respond())))
