from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from iphone_optimizer.executor.runner import HybridExecutor, RunStatus, StepStatus
from iphone_optimizer.model.layout import AppItem, LayoutState, SmartStackSpec
from iphone_optimizer.optimizer.engine import OptimizationPlan
from iphone_optimizer.transports.lockdown import LockdownDeviceInfo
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
        current_daily_friction=200.0,
        estimated_daily_friction_after=60.0,
        estimated_daily_high_friction_saved=50.0,
        estimated_monthly_trips_saved=1500,
        estimated_friction_reduction_pct=70.0,
    )


def test_transport_negotiator_prefers_hybrid_and_defaults_cable_free() -> None:
    wifi_dev = LockdownDeviceInfo(udid="WIFI-001", connection_type="Network")
    mirror_ok = MirrorHealth(installed=True, doctor_ok=True, screen_live=True, summary="ok")
    mirror_off = MirrorHealth(installed=False, doctor_ok=False, summary="missing")

    # 1. Wi-Fi Lockdown + Mirror -> HYBRID
    tp1 = negotiate_transport(TransportCapabilities(lockdown_devices=[wifi_dev], mirror=mirror_ok))
    assert tp1.selected_mode == ExecutionMode.HYBRID
    assert tp1.uses_lockdown and tp1.uses_mirror

    # 2. Mirror only (no USB/Wi-Fi pairing) -> MIRROR (zero-USB consumer default)
    tp2 = negotiate_transport(TransportCapabilities(lockdown_devices=[], mirror=mirror_ok))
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

    def add_widget(self, query: str) -> bool:
        if self.fail_once:
            self.fail_once = False
            raise HumanActionRequired(
                PauseReason.TOUCH_ID_REQUIRED,
                "Approve Touch ID on Mac, then resume.",
            )
        self.added_widgets.append(query)
        return True

    def hide_pages_in_edit_pages(self, indices: list[int]) -> None:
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

    # 2. Live run completes backup + lockdown_apply, then pauses cleanly on Touch ID during Smart Stack
    rec = await ex.execute_plan(plan, tp, dry_run=False)
    assert rec.status == RunStatus.PAUSED_FOR_HUMAN
    assert rec.pause_reason == PauseReason.TOUCH_ID_REQUIRED.value
    assert ld.apply_calls == 1
    assert rec.steps[0].status == StepStatus.COMPLETED  # backup
    assert rec.steps[1].status == StepStatus.COMPLETED  # lockdown_apply
    assert rec.steps[2].status == StepStatus.PAUSED     # mirror_create_stack

    # 3. Resume runs ONLY remaining steps (lockdown_apply is NOT re-run!)
    resumed = await ex.resume_run(rec.run_id)
    assert resumed.status == RunStatus.COMPLETED
    assert ld.apply_calls == 1  # idempotent checkpoint!
    assert mirror.added_widgets == ["Google Calendar", "Reminders"]
    assert mirror.hidden_pages == [1]
    assert len(ex.list_backups()) == 1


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
