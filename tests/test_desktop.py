from unittest.mock import AsyncMock

import pytest

from iphone_optimizer import desktop, service
from iphone_optimizer.demo import demo_plan
from iphone_optimizer.desktop import Request, handle
from iphone_optimizer.model.layout import AppItem, LayoutState, placed_bundle_ids
from iphone_optimizer.optimizer.engine import OptimizationPlan
from iphone_optimizer.transports.lockdown import LockdownDeviceInfo, LockdownTransport
from iphone_optimizer.transports.mirror import MirrorHealth
from iphone_optimizer.transports.negotiator import TransportCapabilities


async def test_desktop_demo_never_probes_or_writes(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(side_effect=AssertionError))
    reply = await handle(Request(action="demo"), tmp_path)
    for action in ("review", "apply"):
        with pytest.raises(ValueError, match="preview only"):
            await handle(Request(action=action, plan=reply["plan"], confirmed=True, device="phone"), tmp_path)
    assert list(tmp_path.iterdir()) == []


async def test_desktop_binds_apply_to_reviewed_phone(monkeypatch, tmp_path):
    source = demo_plan().model_copy(update={"device_id": "real-stream"})
    plan = source.model_dump_json()
    installed = {bid: {} for bid in placed_bundle_ids(source.target_layout) - {"com.apple.Maps"}}
    before = LayoutState(dock=[AppItem(bundle_id="old.app", display_name="Old")], pages=[[AppItem(bundle_id="x", raw={"secret": b"\xff"})]])
    phone = LockdownDeviceInfo(udid="phone1", device_name="Test phone", connection_type="USB")
    caps = TransportCapabilities(lockdown_devices=[phone], mirror=MirrorHealth(installed=False))
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=caps))
    monkeypatch.setattr(LockdownTransport, "device_info", AsyncMock(return_value=phone))
    monkeypatch.setattr(LockdownTransport, "read_layout", AsyncMock(return_value=(before, [["old.app"]], installed)))
    review = await handle(Request(action="review", plan=plan), tmp_path)
    assert review["name"] == "Test phone" and review["device"] == "phone1"
    assert review["steps"] and review["followups"]
    # The review drops a deleted app, says so, and returns the exact plan to apply.
    assert "Skipped, not available on this iPhone (1): Maps" in review["changes"]
    assert "Moves to App Library (2): Old, x" in review["changes"]
    assert "com.apple.Maps" not in placed_bundle_ids(OptimizationPlan.model_validate_json(review["plan"]).target_layout)
    assert "secret" not in review["current"] and "old.app" in review["current"]
    with pytest.raises(RuntimeError, match="No longer available.*Maps"):
        await handle(Request(action="apply", plan=plan, device="phone1", confirmed=True), tmp_path)
    request = Request(action="apply", plan=review["plan"], device=review["device"])
    with pytest.raises(ValueError, match="confirm"):
        await handle(request, tmp_path)
    phone.udid = "phone2"
    with pytest.raises(RuntimeError, match="iPhone changed"):
        await handle(request.model_copy(update={"confirmed": True}), tmp_path)
    assert not list(tmp_path.iterdir())


async def test_desktop_restore_requires_an_explicit_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(desktop, "run_restore", AsyncMock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="Confirm"):
        await handle(Request(action="restore", backup="backup"), tmp_path)
    with pytest.raises(ValueError, match="no restorable"):
        await handle(Request(action="restore", backup="backup", confirmed=True), tmp_path)
    assert await handle(Request(action="backups"), tmp_path) == {"backups": []}


async def test_desktop_permission_denial_explains_which_app_to_grant(monkeypatch, tmp_path):
    def denied(*args, **kwargs):
        raise PermissionError("Access denied")

    monkeypatch.setattr(desktop, "build_optimization_plan", denied)
    with pytest.raises(ValueError, match="Full Disk Access for iPhone Optimizer"):
        await handle(Request(action="analyze"), tmp_path)
