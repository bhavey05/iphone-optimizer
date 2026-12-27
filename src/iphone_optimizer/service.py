"""Shared application service layer used by both the CLI and MCP server."""

from __future__ import annotations

import asyncio
import json
import plistlib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .demo import DEMO_DEVICE
from .executor.runner import (
    DEFAULT_STATE_DIR,
    RESUMABLE,
    HybridExecutor,
    RunRecord,
    StepStatus,
    check_id,
    exclusive,
    write_atomic,
)
from .model.layout import app_icons, can_place, fingerprint, layout_changes, placed_bundle_ids, validate_layout
from .optimizer.engine import (
    DEFAULT_DISTRACTION_BUNDLES,
    OptimizationPlan,
    OptimizerConfig,
    OptimizerEngine,
    fit_to_device,
    merge_with_phone,
)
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
    smart_stacks: int = 0,
    remote_root: Path = DEFAULT_BIOME_REMOTE_DIR,
    allow_on_home: list[str] | None = None,
    pin_in_dock: list[str] | None = None,
    pin_on_page: list[str] | None = None,
    keep_pages: bool = False,
) -> tuple[BiomeSummary, OptimizationPlan]:
    allowed = {*(allow_on_home or []), *(pin_in_dock or []), *(pin_on_page or [])}
    kept = set(keep_in_library or [])
    if allowed & kept:
        raise ValueError("Apps cannot be both allowed and kept in App Library: " + ", ".join(sorted(allowed & kept)))
    hidden = (DEFAULT_DISTRACTION_BUNDLES - allowed) | kept
    cfg = OptimizerConfig(
        smart_stacks=smart_stacks,
        keep_in_library=hidden,
        exclude_from_dock=set(exclude_from_dock or []),
        pin_in_dock=pin_in_dock or [],
        pin_on_page=set(pin_on_page or []),
        keep_pages=keep_pages,
    )
    summary = analyze_biome(days=days, remote_root=remote_root)
    plan = OptimizerEngine(cfg).build_plan(summary)
    if not placed_bundle_ids(plan.target_layout):
        raise RuntimeError("No eligible apps yet. Use a longer --days window or wait for more launches to sync.")
    plan.to_library = sorted(kept)
    return summary, plan


class SavedPlan(BaseModel):
    """A plan a client can confirm by ID, with the transport it was previewed on."""

    plan: OptimizationPlan
    mode: ExecutionMode | None = None
    udid: str | None = None


def save_plan(plan: OptimizationPlan, transport: TransportPlan | None = None, state_dir: Path = DEFAULT_STATE_DIR) -> str:
    folder = state_dir / "plans"
    plan_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    live = transport is not None and not transport.preview_only
    saved = SavedPlan(
        plan=plan, mode=transport.selected_mode if live else None,
        udid=transport.lockdown_device.udid if live and transport.lockdown_device else None,
    )
    write_atomic(folder / f"{plan_id}.json", saved.model_dump_json().encode())
    for old in sorted(folder.glob("*.json"))[:-20]:
        old.unlink(missing_ok=True)
    return plan_id


def load_plan(plan_id: str, state_dir: Path = DEFAULT_STATE_DIR) -> SavedPlan:
    path = state_dir / "plans" / f"{check_id(plan_id)}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Plan '{plan_id}' not found. Generate and preview a new plan.")
    return SavedPlan.model_validate_json(path.read_text())


async def run_apply(
    plan: OptimizationPlan,
    mode: ExecutionMode = ExecutionMode.AUTO,
    dry_run: bool = True,
    state_dir: Path = DEFAULT_STATE_DIR,
    expected_udid: str | None = None,
    reviewed: bool = False,
) -> tuple[TransportPlan, RunRecord]:
    """Preview or run a plan. With reviewed=True, stop if the plan no longer fits the phone exactly."""
    if plan.device_id == DEMO_DEVICE:
        raise ValueError("Demo plans are for preview only. Run `iphone-opt plan` for your own layout.")
    if not placed_bundle_ids(plan.target_layout):
        raise ValueError("Cannot apply an empty layout.")
    errors = validate_layout(plan.target_layout)
    if errors:
        raise ValueError("Invalid layout: " + "; ".join(errors))
    needs_widgets = bool(plan.target_layout.smart_stacks_to_create)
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
            needs_widgets=needs_widgets,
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
    snapshot = changes = None
    if ld is not None:
        snapshot = before, _, installed = await ld.read_layout()
        fitted, unavailable = plan.fitted_to == fingerprint(before), []
        if fitted:
            # What is already on the phone can stay, even if it could not be added now, such as an offloaded app.
            on_phone = {icon.key for icon in app_icons(before)}
            unavailable = [
                icon.display_name for icon in app_icons(plan.target_layout)
                if icon.key not in on_phone and not can_place(icon.bundle_id, installed)
            ]
        if not fitted or (unavailable and not reviewed):
            fitted = False
            plan, unavailable = fit_to_device(plan, installed)
        if unavailable and reviewed:
            raise RuntimeError(f"No longer available on this iPhone: {', '.join(unavailable)}. Review the plan again before applying.")
        if not placed_bundle_ids(plan.target_layout):
            raise RuntimeError("None of the planned apps are on this iPhone. Check that the right phone is connected.")

        if not fitted:
            if reviewed:
                raise RuntimeError("The Home Screen changed after the review. Review the plan again before applying.")
            plan = merge_with_phone(plan, before)
        if errors := validate_layout(plan.target_layout):
            raise ValueError(" ".join(errors))
        if needs_widgets and not plan.target_layout.smart_stacks_to_create:
            # Nothing is left to add by hand, so drop that follow-up.
            transport_plan = negotiate_transport(
                caps, transport_plan.selected_mode, needs_widgets=False, needs_hidden_pages=bool(plan.target_layout.hidden_pages),
            )
        changes = layout_changes(before, plan.target_layout, unavailable, plan.keep_pages)
    mirror = MirrorTransport() if (transport_plan.uses_mirror and not dry_run) else None
    executor = HybridExecutor(state_dir=state_dir, lockdown=ld, mirror=mirror)
    executor.snapshot = snapshot
    try:
        record = await executor.execute_plan(plan, transport_plan, dry_run=dry_run, changes=changes)
    finally:
        if mirror is not None:
            mirror.close()
    return transport_plan, record


async def run_resume(run_id: str, state_dir: Path = DEFAULT_STATE_DIR, skip: bool = False) -> RunRecord:
    executor = HybridExecutor(state_dir=state_dir)
    existing = executor.load_run(run_id)
    if existing.status not in RESUMABLE:
        return await executor.resume_run(run_id)
    if any(s.kind == "lockdown_apply" and s.status != StepStatus.COMPLETED for s in existing.steps):
        executor.lockdown = await paired_device(existing.lockdown_udid)
    mirror = MirrorTransport() if existing.mode in (ExecutionMode.HYBRID, ExecutionMode.MIRROR) else None
    executor.mirror = mirror
    try:
        return await executor.resume_run(run_id, skip=skip)
    finally:
        if mirror is not None:
            mirror.close()


async def paired_device(udid: str | None) -> LockdownTransport:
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
    try:
        meta = dict(json.loads(manifest.read_text()))
    except (ValueError, TypeError):
        # The archive is a separate file, so it can still be used once the user names the phone.
        meta = {"lockdown_backup": True, "mode": "unknown"}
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
            + ("" if original else " This backup does not name its iPhone. Pass the original --udid from doctor --json."),
        }
    if not original and not udid:
        raise ValueError("This backup does not name its iPhone: pass the original iPhone's --udid from `iphone-opt doctor --json`.")
    try:
        archive = plistlib.loads(raw_file.read_bytes()) if raw_file.is_file() else json.loads(legacy.read_text())
    except plistlib.InvalidFileException as exc:
        raise ValueError("The icon archive is corrupt.") from exc
    ld = await paired_device(original or udid)
    with exclusive(state_dir):
        # The current layout may be the one the user wants back, so save it before replacing it.
        state, raw, installed = await ld.read_layout()
        safety_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        HybridExecutor(state_dir).save_backup(safety_id, state, raw, ld.udid or "", reason="before_restore")
        try:
            result = await ld.restore_archive(archive, state, installed)
        except Exception as exc:
            reason = str(exc) or f"The restore stopped ({type(exc).__name__})."
            raise RuntimeError(f"{reason} The previous layout is saved as backup {safety_id}.") from exc
    return {**result, "safety_backup": safety_id}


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
