"""MCP server (stdio) exposing iphone-optimizer tools to Devin, Claude, and Codex."""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor
from .service import (
    build_optimization_plan,
    probe_capabilities,
    run_apply,
    run_drift_audit,
    run_restore,
    run_resume,
)
from .telemetry.biome import analyze_biome
from .transports.negotiator import ExecutionMode, negotiate_transport

mcp = FastMCP("iphone-optimizer")


@mcp.tool()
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


@mcp.tool()
def analyze_usage(days: int = 30, top: int = 20) -> dict[str, Any]:
    """Analyze synced iPhone Biome App.InFocus telemetry (launch surfaces, friction, glance widget candidates, co-usage)."""
    summary = analyze_biome(days=days)
    data = summary.model_dump(mode="json")
    data["apps"] = data["apps"][:top]
    return data


@mcp.tool()
def generate_plan(
    days: int = 30,
    exclude_from_dock: list[str] | None = None,
    keep_in_library: list[str] | None = None,
    smart_stacks: int = 2,
) -> dict[str, Any]:
    """Generate a data-driven Home Screen OptimizationPlan with ASCII preview and estimated savings."""
    _, plan = build_optimization_plan(
        days=days,
        exclude_from_dock=exclude_from_dock,
        keep_in_library=keep_in_library,
        smart_stacks=smart_stacks,
    )
    return plan.model_dump(mode="json")


@mcp.tool()
async def apply_plan(
    days: int = 30,
    mode: str = "auto",
    confirm: bool = False,
    exclude_from_dock: list[str] | None = None,
    keep_in_library: list[str] | None = None,
    smart_stacks: int = 2,
) -> dict[str, Any]:
    """Execute (or dry-run when confirm=False) an OptimizationPlan via Hybrid / Mirror / Lockdown transport."""
    _, plan = build_optimization_plan(
        days=days,
        exclude_from_dock=exclude_from_dock,
        keep_in_library=keep_in_library,
        smart_stacks=smart_stacks,
    )
    exec_mode = ExecutionMode(mode)
    transport_plan, record = await run_apply(plan, mode=exec_mode, dry_run=not confirm)
    return {
        "dry_run": not confirm,
        "transport": transport_plan.model_dump(mode="json"),
        "run": record.model_dump(mode="json"),
    }


@mcp.tool()
async def resume_run(run_id: str) -> dict[str, Any]:
    """Resume a checkpointed run that paused for Touch ID or Mirroring window focus."""
    record = await run_resume(run_id)
    return record.model_dump(mode="json")


@mcp.tool()
def list_backups() -> list[dict[str, Any]]:
    """List saved pre-apply Home Screen backups."""
    return HybridExecutor(state_dir=DEFAULT_STATE_DIR).list_backups()


@mcp.tool()
async def restore_backup(backup_id: str) -> dict[str, Any]:
    """Restore a saved Home Screen backup (or return Mirroring Edit Pages revert steps)."""
    return await run_restore(backup_id)


@mcp.tool()
def audit_drift(recent_days: int = 7) -> dict[str, Any]:
    """Compare recent N days vs baseline window in Biome to measure real launch-friction improvement."""
    return run_drift_audit(recent_days=recent_days).model_dump(mode="json")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
