"""Automatic transport negotiation: zero-USB default with Wi-Fi/USB Lockdown acceleration."""

from __future__ import annotations

from enum import Enum
from importlib.util import find_spec

from pydantic import BaseModel, Field

from .lockdown import LockdownDeviceInfo
from .mirror import MirrorHealth


class ExecutionMode(str, Enum):
    AUTO = "auto"
    HYBRID = "hybrid"       # Wi-Fi/USB Lockdown (apps/Dock/folders/gaps) + Mirroring (widgets/hidden pages)
    MIRROR = "mirror"       # 100% wireless iPhone Mirroring (zero USB / zero pairing required)
    LOCKDOWN = "lockdown"   # Wi-Fi/USB setIconState only (+ manual checklist for new widgets/hidden pages)


class TransportCapabilities(BaseModel):
    lockdown_devices: list[LockdownDeviceInfo] = Field(default_factory=list)
    mirror: MirrorHealth
    biome_available: bool = False
    biome_device_id: str | None = None
    biome_error: str | None = None

    @property
    def has_wifi_lockdown(self) -> bool:
        return any(d.connection_type.lower() == "network" for d in self.lockdown_devices)

    @property
    def has_any_lockdown(self) -> bool:
        return len(self.lockdown_devices) > 0

    @property
    def has_mirror(self) -> bool:
        return self.mirror.installed and self.mirror.doctor_ok


class TransportPlan(BaseModel):
    selected_mode: ExecutionMode
    preview_only: bool = False
    lockdown_device: LockdownDeviceInfo | None = None
    uses_lockdown: bool = False
    uses_mirror: bool = False
    rationale: str = ""
    manual_followups: list[str] = Field(default_factory=list)


def negotiate_transport(
    caps: TransportCapabilities,
    requested: ExecutionMode = ExecutionMode.AUTO,
    needs_widgets: bool = True,
    needs_hidden_pages: bool = True,
) -> TransportPlan:
    """Pick the fastest reliable transport without ever requiring a USB cable."""
    if requested != ExecutionMode.MIRROR and len({dev.udid for dev in caps.lockdown_devices}) > 1:
        raise RuntimeError("Multiple paired devices detected. Disconnect all but the target iPhone or use --mode mirror.")
    best_ld = caps.lockdown_devices[0] if caps.lockdown_devices else None

    if requested == ExecutionMode.HYBRID:
        if not best_ld or not caps.has_mirror:
            raise RuntimeError(
                "Hybrid mode requires both a paired Wi-Fi/USB Lockdown device and a live mirroir-mcp connection."
            )
        return TransportPlan(
            selected_mode=ExecutionMode.HYBRID,
            lockdown_device=best_ld,
            uses_lockdown=True,
            uses_mirror=True,
            rationale=f"Lockdown ({best_ld.connection_type}) for bulk layout + Mirroring for widgets and hidden pages.",
        )

    if requested == ExecutionMode.MIRROR:
        if not caps.has_mirror:
            raise RuntimeError(f"Mirror mode requested, but mirroir-mcp is unavailable: {caps.mirror.summary}")
        return TransportPlan(
            selected_mode=ExecutionMode.MIRROR,
            uses_lockdown=False,
            uses_mirror=True,
            rationale="100% wireless iPhone Mirroring (zero USB/pairing required).",
        )

    if requested == ExecutionMode.LOCKDOWN or (
        requested == ExecutionMode.AUTO and best_ld and not (needs_widgets or needs_hidden_pages)
    ):
        if not best_ld:
            raise RuntimeError(
                "No trusted iPhone found. Connect one by USB, unlock it and tap Trust, or turn on Finder Wi-Fi sync."
                if find_spec("pymobiledevice3") else
                "The device driver is missing. Install the `lockdown` extra, then connect a trusted iPhone."
            )
        followups: list[str] = []
        if needs_widgets:
            followups.append("Add/stack Smart Stack widgets into the reserved top 2 rows on Page 1.")
        if needs_hidden_pages:
            followups.append("Long-press Home Screen -> tap page dots -> hide Original Page 1 (Page 2).")
        return TransportPlan(
            selected_mode=ExecutionMode.LOCKDOWN,
            lockdown_device=best_ld,
            uses_lockdown=True,
            uses_mirror=False,
            rationale=f"{best_ld.connection_type} setIconState only; no Mirroring session needed.",
            manual_followups=followups,
        )

    # AUTO selection:
    # 1. If paired Wi-Fi/USB Lockdown + Mirroring -> HYBRID (fastest + full widget/hidden-page power)
    if best_ld and caps.has_mirror:
        return TransportPlan(
            selected_mode=ExecutionMode.HYBRID,
            lockdown_device=best_ld,
            uses_lockdown=True,
            uses_mirror=True,
            rationale=(
                f"Auto-selected HYBRID: {best_ld.connection_type} setIconState (apps/Dock/folders/gaps) "
                "+ iPhone Mirroring (widgets and hidden pages)."
            ),
        )
    # 2. If only Mirroring -> MIRROR (zero-USB consumer default!)
    if caps.has_mirror:
        return TransportPlan(
            selected_mode=ExecutionMode.MIRROR,
            uses_lockdown=False,
            uses_mirror=True,
            rationale=(
                "Auto-selected MIRROR (zero-USB default): no Wi-Fi/USB Lockdown device detected, "
                "using cable-free iPhone Mirroring."
            ),
        )
    # 3. If only Lockdown -> LOCKDOWN + manual checklist
    if best_ld:
        followups = []
        if needs_widgets:
            followups.append("Add/stack Smart Stack widgets into the reserved top 2 rows on Page 1.")
        if needs_hidden_pages:
            followups.append("Hide Original Page 1 in Edit Pages so iPhone unlocks directly on Page 1.")
        return TransportPlan(
            selected_mode=ExecutionMode.LOCKDOWN,
            lockdown_device=best_ld,
            uses_lockdown=True,
            uses_mirror=False,
            rationale=f"Auto-selected LOCKDOWN ({best_ld.connection_type}): Mirroring unavailable.",
            manual_followups=followups,
        )

    raise RuntimeError(
        "No execution transport available. Open iPhone Mirroring on your Mac (zero USB required) "
        "or enable Wi-Fi Sync / plug in via USB."
    )
