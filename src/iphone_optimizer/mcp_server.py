"""MCP server (stdio) exposing iphone-optimizer tools to Devin, Claude, and Codex."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor
from .service import (
    build_optimization_plan,
    load_plan,
    probe_capabilities,
    run_apply,
    run_drift_audit,
    run_restore,
    run_resume,
    save_plan,
)
from .telemetry.biome import analyze_biome
from .transports.negotiator import ExecutionMode, negotiate_transport

mcp = FastMCP("iphone-optimizer")
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
LOCAL_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
CHANGES_PHONE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


@mcp.tool(annotations=READ_ONLY)
async def doctor() -> dict[str, Any]:
    """Check Biome telemetry, Wi-Fi/USB Lockdown devices, iPhone Mirroring health, and auto transport."""
    caps = await probe_capabilities()
    auto_mode: str | None = None
    rationale = ""
    try:
        tp = negotiate_transport(caps, requested=ExecutionMode.AUTO)
        auto_mode = tp.selected_mode.value
        rationale = tp.rationale
    except RuntimeError as exc:
        rationale = str(exc)
    return {
        "capabilities": caps.model_dump(),
        "recommended_mode": auto_mode,
        "rationale": rationale,
    }


@mcp.tool(annotations=READ_ONLY)
def analyze_usage(days: Annotated[int, Field(ge=1)] = 30, top: Annotated[int, Field(ge=1)] = 20) -> dict[str, Any]:
    """Analyze synced iPhone Biome App.InFocus telemetry (launch surfaces, friction, glance widget candidates, co-usage)."""
    summary = analyze_biome(days=days)
    return summary.model_copy(update={"apps": summary.apps[:top]}).model_dump(mode="json")


@mcp.tool(annotations=LOCAL_WRITE)
def generate_plan(
    days: Annotated[int, Field(ge=1)] = 30,
    exclude_from_dock: list[str] | None = None,
    keep_in_library: list[str] | None = None,
    smart_stacks: Annotated[int, Field(ge=0, le=2)] = 0,
    allow_on_home: list[str] | None = None,
    keep_pages: bool = False,
) -> dict[str, Any]:
    """Generate and save a Home Screen plan. Returns a plan_id to preview with apply_plan.

    Apps that do not earn a place on one or two pages move to App Library. Set keep_pages to keep the user's other pages.
    Social apps stay in App Library by default. Use allow_on_home (bundle IDs) only when the user asks for them.
    """
    _, plan = build_optimization_plan(
        days=days,
        exclude_from_dock=exclude_from_dock,
        keep_in_library=keep_in_library,
        smart_stacks=smart_stacks,
        allow_on_home=allow_on_home,
        keep_pages=keep_pages,
    )
    return {"plan_id": save_plan(plan), **plan.model_dump(mode="json")}


@mcp.tool(annotations=CHANGES_PHONE)
async def apply_plan(plan_id: str, mode: ExecutionMode = ExecutionMode.AUTO, confirm: bool = False) -> dict[str, Any]:
    """Preview a saved plan on the connected iPhone, then apply exactly what was previewed.

    1. Call with the plan_id from generate_plan. Show the user the returned changes and target device.
    2. After the user approves, call with the plan_id from that preview and confirm=true.
    """
    saved = load_plan(plan_id)
    if not confirm:
        transport_plan, record = await run_apply(saved.plan, mode=mode, dry_run=True)
        plan_id = save_plan(record.plan, transport_plan)
    else:
        if saved.mode is None:
            raise ValueError("Preview this plan on a connected device first: call apply_plan with confirm=false, then confirm its new plan_id.")
        if mode not in (ExecutionMode.AUTO, saved.mode):
            raise ValueError(f"This plan was previewed with mode '{saved.mode.value}'. Preview again to change the mode.")
        transport_plan, record = await run_apply(
            saved.plan, mode=saved.mode, dry_run=False, expected_udid=saved.udid, reviewed=True,
        )
    return {
        "dry_run": not confirm,
        "plan_id": plan_id,
        "changes": record.changes.lines() if record.changes else [],
        "transport": transport_plan.model_dump(mode="json"),
        "run": record.model_dump(mode="json"),
    }


@mcp.tool(annotations=CHANGES_PHONE)
async def resume_run(run_id: str, skip_step: bool = False) -> dict[str, Any]:
    """Resume a paused or interrupted run. Use skip_step only if the user will finish the paused step by hand."""
    record = await run_resume(run_id, skip=skip_step)
    return record.model_dump(mode="json")


@mcp.tool(annotations=READ_ONLY)
def list_backups() -> list[dict[str, Any]]:
    """List saved pre-apply Home Screen backups."""
    return HybridExecutor(state_dir=DEFAULT_STATE_DIR).list_backups()


@mcp.tool(annotations=CHANGES_PHONE)
async def restore_backup(backup_id: str, confirm: bool = False, udid: str | None = None) -> dict[str, Any]:
    """Preview a backup. Only confirm after user approval. Legacy JSON backups need the original udid."""
    return await run_restore(backup_id, confirm=confirm, udid=udid)


@mcp.tool(annotations=READ_ONLY)
def audit_drift(recent_days: int = 7) -> dict[str, Any]:
    """Compare recent N days vs baseline window in Biome to measure real launch-friction improvement."""
    return run_drift_audit(recent_days=recent_days).model_dump(mode="json")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
