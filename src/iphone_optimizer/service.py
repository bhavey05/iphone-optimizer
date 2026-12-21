"""Shared application service layer used by both the CLI and MCP server."""

from __future__ import annotations

import asyncio
import json
import plistlib
from datetime import timedelta
from pathlib import Path
from typing import Any

from .demo import DEMO_DEVICE
from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor, RunRecord, RunStatus, StepStatus, check_id
from .model.layout import placed_bundle_ids, validate_layout
from .optimizer.engine import DEFAULT_DISTRACTION_BUNDLES, OptimizationPlan, OptimizerConfig, OptimizerEngine
from .telemetry.biome import (
    DEFAULT_BIOME_REMOTE_DIR,
    BiomeSummary,
    DriftReport,
    analyze_biome,
    compare_windows,
    discover_iphone_device_dir,
    load_device_events,
    summarize_sorted_events,
)
from .transports.lockdown import LockdownTransport
from .transports.mirror import MirrorHealth, MirrorTransport
from .transports.negotiator import (
    ExecutionMode,
    TransportCapabilities,
    TransportPlan,
    negotiate_transport,
)


async def probe_capabilities(
    remote_root: Path | None = DEFAULT_BIOME_REMOTE_DIR, mode: ExecutionMode = ExecutionMode.AUTO,
) -> TransportCapabilities:
    async def discover():
        if mode == ExecutionMode.MIRROR:
            return []
        try:
            return await asyncio.wait_for(LockdownTransport.discover_devices(), timeout=5)
        except TimeoutError:
            return []

    async def check_mirror() -> MirrorHealth:
        if mode == ExecutionMode.LOCKDOWN:
            return MirrorHealth(installed=False, summary="Not checked")
        return await asyncio.to_thread(MirrorTransport.check_health)

    biome_dir = None
    biome_error = None
    if remote_root is not None:
        try:
            biome_dir = discover_iphone_device_dir(remote_root)
        except PermissionError:
            biome_error = "Access denied. Grant Full Disk Access to the host app and restart it."
    lockdown_devices, mirror_health = await asyncio.gather(discover(), check_mirror())
    return TransportCapabilities(
        lockdown_devices=lockdown_devices,
        mirror=mirror_health,
        biome_available=biome_dir is not None,
        biome_device_id=biome_dir.name if biome_dir else None,
        biome_error=biome_error,
    )


def build_optimization_plan(
    days: int = 30,
    exclude_from_dock: list[str] | None = None,
    keep_in_library: list[str] | None = None,
    smart_stacks: int = 2,
    remote_root: Path = DEFAULT_BIOME_REMOTE_DIR,
) -> tuple[BiomeSummary, OptimizationPlan]:
    hidden = set(DEFAULT_DISTRACTION_BUNDLES)
    if keep_in_library:
        hidden.update(keep_in_library)
    cfg = OptimizerConfig(
        smart_stacks=smart_stacks,
        keep_in_library=hidden,
        exclude_from_dock=set(exclude_from_dock or []),
    )
    summary = analyze_biome(days=days, remote_root=remote_root)
    plan = OptimizerEngine(cfg).build_plan(summary)
    if not placed_bundle_ids(plan.target_layout):
        raise RuntimeError("No eligible apps yet. Use a longer --days window or wait for more launches to sync.")
    return summary, plan


async def run_apply(
    plan: OptimizationPlan,
    mode: ExecutionMode = ExecutionMode.AUTO,
    dry_run: bool = True,
    state_dir: Path = DEFAULT_STATE_DIR,
    expected_udid: str | None = None,
) -> tuple[TransportPlan, RunRecord]:
    if plan.device_id == DEMO_DEVICE:
        raise ValueError("Demo plans are for preview only. Run `iphone-opt plan` for your own layout.")
    if not placed_bundle_ids(plan.target_layout):
        raise ValueError("Cannot apply an empty layout.")
    errors = validate_layout(plan.target_layout)
    if errors:
        raise ValueError("Invalid layout: " + "; ".join(errors))
    caps = await probe_capabilities(remote_root=None, mode=mode)
    if dry_run and mode == ExecutionMode.AUTO and not (caps.has_mirror or caps.has_any_lockdown):
        transport_plan = TransportPlan(
            selected_mode=ExecutionMode.MIRROR, uses_mirror=True, preview_only=True,
            rationale="Offline preview of Mirroring steps. No live transport detected.",
        )
    else:
        transport_plan = negotiate_transport(
            caps,
            requested=mode,
            needs_widgets=bool(plan.target_layout.smart_stacks_to_create),
            needs_hidden_pages=bool(plan.target_layout.hidden_pages),
        )
    if expected_udid is not None and (
        transport_plan.lockdown_device is None or transport_plan.lockdown_device.udid != expected_udid
    ):
        raise RuntimeError("The connected iPhone changed. Review the device again before applying.")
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
    if existing.status != RunStatus.PAUSED_FOR_HUMAN:
        return await executor.resume_run(run_id)
    if any(s.kind == "lockdown_apply" and s.status != StepStatus.COMPLETED for s in existing.steps):
        executor.lockdown = await _paired_device(existing.lockdown_udid)
    mirror = MirrorTransport() if existing.mode in (ExecutionMode.HYBRID, ExecutionMode.MIRROR) else None
    executor.mirror = mirror
    try:
        return await executor.resume_run(run_id)
    finally:
        if mirror is not None:
            mirror.close()


async def _paired_device(udid: str | None) -> LockdownTransport:
    if not udid:
        raise ValueError("No original iPhone ID recorded. Cannot select a device automatically.")
    caps = await probe_capabilities(remote_root=None, mode=ExecutionMode.LOCKDOWN)
    for dev in caps.lockdown_devices:
        if dev.udid == udid:
            return LockdownTransport(udid=dev.udid, connection_type=dev.connection_type)
    raise RuntimeError("The original iPhone is not connected. Reconnect it over Wi-Fi or USB.")


async def run_restore(
    backup_id: str, state_dir: Path = DEFAULT_STATE_DIR, *, confirm: bool = False, udid: str | None = None,
) -> dict[str, Any]:
    bdir = state_dir / "backups" / check_id(backup_id)
    manifest = bdir / "manifest.json"
    if not manifest.is_file():
        raise FileNotFoundError(f"Backup '{backup_id}' not found under {state_dir / 'backups'}")
    meta = json.loads(manifest.read_text())
    if meta.get("mode") == ExecutionMode.MIRROR.value:
        return {
            "restored": False,
            "mode": "mirror_backup",
            "instructions": (
                "Mirroring saves visible labels, not a restorable icon archive. Revert moves manually. "
                "Use Edit Pages to re-enable any pages you hid."
            ),
        }
    raw_file = bdir / "raw_icon_state.plist"
    legacy = bdir / "raw_icon_state.json"
    if not meta.get("lockdown_backup") or not (raw_file.is_file() or legacy.is_file()):
        raise ValueError("The backup is incomplete. No icon archive is available.")
    original = meta.get("lockdown_udid")
    if original and udid and original != udid:
        raise ValueError("The requested device is not the iPhone that created this backup.")
    if not confirm:
        return {
            "restored": False, "dry_run": True, "backup_id": backup_id,
            "created_at": meta.get("created_at"), "mode": meta.get("mode"),
            "instructions": "Restore replaces the current Home Screen. Confirm to restore on the original iPhone."
            + ("" if original else " This legacy JSON backup also requires the original --udid from doctor --json."),
        }
    if not original and not udid:
        raise ValueError("Legacy backup: pass the original iPhone's --udid from `iphone-opt doctor --json`.")
    try:
        archive = plistlib.loads(raw_file.read_bytes()) if raw_file.is_file() else json.loads(legacy.read_text())
    except plistlib.InvalidFileException as exc:
        raise ValueError("The icon archive is corrupt.") from exc
    ld = await _paired_device(original or udid)
    return await ld.restore_archive(archive)


def run_drift_audit(recent_days: int = 7, remote_root: Path = DEFAULT_BIOME_REMOTE_DIR) -> DriftReport:
    if recent_days < 1:
        raise ValueError("Recent days must be positive.")
    device_dir = discover_iphone_device_dir(remote_root)
    if device_dir is None:
        raise FileNotFoundError(f"No Biome App.InFocus device directory found under {remote_root}")
    events = load_device_events(device_dir)
    if not events:
        raise RuntimeError("No App.InFocus events found in Biome stream.")
    if (events[-1].timestamp - events[0].timestamp).days < recent_days:
        raise ValueError("Not enough history for a baseline. Try a shorter --recent-days window.")
    cutoff = events[-1].timestamp - timedelta(days=recent_days)
    before_events = [e for e in events if e.timestamp < cutoff]
    after_events = [e for e in events if e.timestamp >= cutoff]
    before_summary = summarize_sorted_events(before_events, device_id=device_dir.name)
    after_summary = summarize_sorted_events(after_events, device_id=device_dir.name)
    if not before_summary.total_opens or not after_summary.total_opens:
        raise ValueError("Both audit windows need app launches. Try a different --recent-days window.")
    return compare_windows(before_summary, after_summary)
