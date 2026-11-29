"""Shared application service layer used by both the CLI and MCP server."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor, RunRecord
from .optimizer.engine import DEFAULT_DISTRACTION_BUNDLES, OptimizationPlan, OptimizerConfig, OptimizerEngine
from .telemetry.biome import (
    DEFAULT_BIOME_REMOTE_DIR,
    BiomeSummary,
    DriftReport,
    analyze_biome,
    compare_windows,
    discover_iphone_device_dir,
    load_device_events,
    summarize_events,
)
from .transports.lockdown import LockdownTransport
from .transports.mirror import MirrorTransport
from .transports.negotiator import (
    ExecutionMode,
    TransportCapabilities,
    TransportPlan,
    negotiate_transport,
)


async def probe_capabilities(remote_root: Path = DEFAULT_BIOME_REMOTE_DIR) -> TransportCapabilities:
    biome_dir = discover_iphone_device_dir(remote_root)
    lockdown_devices = await LockdownTransport.discover_devices()
    mirror_health = MirrorTransport.check_health()
    return TransportCapabilities(
        lockdown_devices=lockdown_devices,
        mirror=mirror_health,
        biome_available=biome_dir is not None,
        biome_device_id=biome_dir.name if biome_dir else None,
    )


def build_optimization_plan(
    days: int = 30,
    exclude_from_dock: list[str] | None = None,
    keep_in_library: list[str] | None = None,
    smart_stacks: int = 2,
    remote_root: Path = DEFAULT_BIOME_REMOTE_DIR,
) -> tuple[BiomeSummary, OptimizationPlan]:
    summary = analyze_biome(days=days, remote_root=remote_root)
    hidden = set(DEFAULT_DISTRACTION_BUNDLES)
    if keep_in_library:
        hidden.update(keep_in_library)
    cfg = OptimizerConfig(
        smart_stacks=smart_stacks,
        keep_in_library=hidden,
        exclude_from_dock=set(exclude_from_dock or []),
    )
    plan = OptimizerEngine(cfg).build_plan(summary)
    return summary, plan


async def run_apply(
    plan: OptimizationPlan,
    mode: ExecutionMode = ExecutionMode.AUTO,
    dry_run: bool = True,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> tuple[TransportPlan, RunRecord]:
    caps = await probe_capabilities()
    transport_plan = negotiate_transport(
        caps,
        requested=mode,
        needs_widgets=bool(plan.target_layout.smart_stacks_to_create),
        needs_hidden_pages=bool(plan.target_layout.hidden_pages),
    )
    ld = (
        LockdownTransport(
            udid=transport_plan.lockdown_device.udid,
            connection_type=transport_plan.lockdown_device.connection_type,
        )
        if transport_plan.uses_lockdown and transport_plan.lockdown_device
        else None
    )
    mirror = MirrorTransport() if (transport_plan.uses_mirror and not dry_run) else None
    executor = HybridExecutor(state_dir=state_dir, lockdown=ld, mirror=mirror)
    try:
        record = await executor.execute_plan(plan, transport_plan, dry_run=dry_run)
    finally:
        if mirror is not None:
            mirror.close()
    return transport_plan, record


async def run_resume(run_id: str, state_dir: Path = DEFAULT_STATE_DIR) -> RunRecord:
    executor = HybridExecutor(state_dir=state_dir)
    existing = executor.load_run(run_id)
    caps = await probe_capabilities()
    ld = (
        LockdownTransport(
            udid=caps.lockdown_devices[0].udid,
            connection_type=caps.lockdown_devices[0].connection_type,
        )
        if existing.mode in (ExecutionMode.HYBRID, ExecutionMode.LOCKDOWN) and caps.lockdown_devices
        else None
    )
    mirror = MirrorTransport() if existing.mode in (ExecutionMode.HYBRID, ExecutionMode.MIRROR) else None
    executor.lockdown = ld
    executor.mirror = mirror
    try:
        return await executor.resume_run(run_id)
    finally:
        if mirror is not None:
            mirror.close()


async def run_restore(backup_id: str, state_dir: Path = DEFAULT_STATE_DIR) -> dict[str, Any]:
    bdir = state_dir / "backups" / backup_id
    if not bdir.exists():
        raise FileNotFoundError(f"Backup '{backup_id}' not found under {state_dir / 'backups'}")
    raw_file = bdir / "raw_icon_state.json"
    if not raw_file.exists():
        return {
            "restored": False,
            "mode": "mirror_backup",
            "instructions": (
                "This backup was captured in cable-free Mirroring mode. To revert in ~10 seconds: "
                "long-press empty Home Screen space -> tap page dots -> uncheck Optimized Page 1 "
                "and re-check your preserved Original Page 1."
            ),
        }
    caps = await probe_capabilities()
    if not caps.lockdown_devices:
        raise RuntimeError(
            "No Wi-Fi or USB paired device available for Lockdown restore. "
            "Reconnect on Wi-Fi/USB or unhide Original Page 1 in Edit Pages."
        )
    dev = caps.lockdown_devices[0]
    ld = LockdownTransport(udid=dev.udid, connection_type=dev.connection_type)
    archive = json.loads(raw_file.read_text())
    return await ld.restore_archive(archive)


def run_drift_audit(recent_days: int = 7, remote_root: Path = DEFAULT_BIOME_REMOTE_DIR) -> DriftReport:
    device_dir = discover_iphone_device_dir(remote_root)
    if device_dir is None:
        raise FileNotFoundError(f"No Biome App.InFocus device directory found under {remote_root}")
    events = load_device_events(device_dir)
    if not events:
        raise RuntimeError("No App.InFocus events found in Biome stream.")
    cutoff = events[-1].timestamp - timedelta(days=recent_days)
    before_events = [e for e in events if e.timestamp < cutoff]
    after_events = [e for e in events if e.timestamp >= cutoff]
    before_summary = summarize_events(before_events, device_id=device_dir.name)
    after_summary = summarize_events(after_events, device_id=device_dir.name)
    return compare_windows(before_summary, after_summary)
