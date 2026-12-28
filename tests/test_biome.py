from __future__ import annotations

import json
import struct
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from iphone_optimizer import cli, service
from iphone_optimizer.telemetry.biome import (
    CF_EPOCH,
    AppInFocusEvent,
    LaunchSurface,
    analyze_biome,
    classify_launch_reason,
    compare_windows,
    discover_iphone_device_dir,
    load_device_events,
    parse_segb_v2_file,
    summarize_events,
)
from iphone_optimizer.transports.mirror import MirrorHealth
from iphone_optimizer.transports.negotiator import TransportCapabilities


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_str(field_num: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def _pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb_double(field_num: int, value: float) -> bytes:
    return _encode_varint((field_num << 3) | 1) + struct.pack("<d", value)


def _build_segb_v2(records: list[tuple[int, float, bytes]]) -> bytes:
    """Build a valid SEGB v2 segment file from (state, cf_ts, protobuf_payload) tuples."""
    body = bytearray()
    trailers: list[bytes] = []
    for state, ts, payload in records:
        if len(body) % 4:
            body.extend(b"\x00" * (4 - (len(body) % 4)))
        rec = struct.pack("<II", 0x12345678, 10) + payload
        body.extend(rec)
        end_off = len(body)
        trailers.append(struct.pack("<IId", end_off, state, ts))
    header = struct.pack("<4sId", b"SEGB", len(records), 815000000.0) + b"\x00" * 16
    # Trailer is written in reverse order at EOF
    trailer_blob = b"".join(reversed(trailers))
    return header + bytes(body) + trailer_blob


def test_parse_segb_v2_and_skip_tombstones(tmp_path: Path) -> None:
    ts1 = 815_000_000.0
    ts2 = ts1 + 6.0
    pb1 = (
        _pb_str(1, "com.apple.SpringBoard.transitionReason.appLibrarySearch")
        + _pb_varint(2, 1)
        + _pb_varint(3, 1)
        + _pb_double(4, ts1)
        + _pb_str(6, "com.google.Gmail")
    )
    pb2 = (
        _pb_varint(2, 1)
        + _pb_varint(3, 0)
        + _pb_double(4, ts2)
        + _pb_str(6, "com.google.Gmail")
    )
    seg = tmp_path / "815000000"
    seg.write_bytes(_build_segb_v2([(3, ts1 - 10, b"\x00" * 24), (1, ts1, pb1), (1, ts2, pb2)]))

    events = parse_segb_v2_file(seg)
    assert len(events) == 2
    assert events[0].bundle_id == "com.google.Gmail"
    assert events[0].starting is True
    assert events[0].surface == LaunchSurface.APP_LIBRARY_SEARCH
    assert events[1].starting is False
    assert abs((events[1].timestamp - events[0].timestamp).total_seconds() - 6.0) < 0.01


def test_summarize_friction_glances_transitions_and_drift() -> None:
    base = CF_EPOCH + timedelta(seconds=815_000_000)
    before_events: list[AppInFocusEvent] = []
    # 15 days of heavy App Library Gmail + Clock glances + Gmail<->Slack switches
    for day in range(15):
        t = base + timedelta(days=day, hours=10)
        for i in range(4):
            s = t + timedelta(minutes=i * 15)
            before_events.append(AppInFocusEvent(timestamp=s, bundle_id="com.google.Gmail", starting=True, surface=LaunchSurface.APP_LIBRARY_CATEGORY))
            before_events.append(AppInFocusEvent(timestamp=s + timedelta(seconds=5), bundle_id="com.google.Gmail", starting=False))
            before_events.append(AppInFocusEvent(timestamp=s + timedelta(seconds=12), bundle_id="com.tinyspeck.chatlyio", starting=True, surface=LaunchSurface.APP_LIBRARY_SEARCH))
            before_events.append(AppInFocusEvent(timestamp=s + timedelta(seconds=22), bundle_id="com.tinyspeck.chatlyio", starting=False))

    after_events: list[AppInFocusEvent] = []
    # 5 days after optimization: same opens, now via Home Screen!
    for day in range(5):
        t = base + timedelta(days=16 + day, hours=10)
        for i in range(4):
            s = t + timedelta(minutes=i * 15)
            after_events.append(AppInFocusEvent(timestamp=s, bundle_id="com.google.Gmail", starting=True, surface=LaunchSurface.HOMESCREEN))
            after_events.append(AppInFocusEvent(timestamp=s + timedelta(seconds=5), bundle_id="com.google.Gmail", starting=False))
            after_events.append(AppInFocusEvent(timestamp=s + timedelta(seconds=12), bundle_id="com.tinyspeck.chatlyio", starting=True, surface=LaunchSurface.HOMESCREEN))
            after_events.append(AppInFocusEvent(timestamp=s + timedelta(seconds=22), bundle_id="com.tinyspeck.chatlyio", starting=False))

    before = summarize_events(before_events, "dev-1")
    after = summarize_events(after_events, "dev-1")

    assert before.total_opens == 120
    assert any(p.count >= 50 for p in before.transitions)
    assert any(w.bundle_id == "com.google.Gmail" for w in before.widget_candidates)

    drift = compare_windows(before, after)
    assert drift.after_daily_friction < drift.before_daily_friction
    assert drift.friction_delta_pct < -50.0
    assert drift.after_homescreen_share == 100.0
    assert drift.after_applib_share == 0.0


def test_classify_launch_reasons() -> None:
    assert classify_launch_reason("com.apple.SpringBoard.transitionReason.homescreen") == LaunchSurface.HOMESCREEN
    assert classify_launch_reason("com.apple.SpringBoard.transitionReason.appLibrarySearch") == LaunchSurface.APP_LIBRARY_SEARCH
    assert classify_launch_reason("com.apple.SpringBoard.transitionReason.appLibraryCategory") == LaunchSurface.APP_LIBRARY_CATEGORY
    assert classify_launch_reason("com.apple.SpringBoard.transitionReason.widget") == LaunchSurface.WIDGET


def test_window_uses_actual_timestamps_across_out_of_order_segments(tmp_path: Path) -> None:
    device = tmp_path / "phone"
    device.mkdir()
    latest = 815_000_000.0
    for name, offsets in {"a": [0, 86400], "b": [200000], "c": [86401, 20]}.items():
        records = []
        for offset in offsets:
            payload = _pb_varint(3, 1) + _pb_double(4, latest - offset) + _pb_str(6, "com.apple.MobileSMS")
            records.append((1, latest - 300000, payload))
        (device / name).write_bytes(_build_segb_v2(records))
    (device / "zz").write_bytes(b"unrelated metadata")
    full = load_device_events(device)
    cutoff = full[-1].timestamp - timedelta(days=1)
    assert load_device_events(device, days=1) == [event for event in full if event.timestamp >= cutoff]
    assert analyze_biome(days=1, remote_root=tmp_path).total_opens == 3


def test_no_readable_history_is_not_ready(tmp_path: Path) -> None:
    device = tmp_path / "phone"
    device.mkdir()
    (device / "bad").write_bytes(b"not a segment")
    assert discover_iphone_device_dir(tmp_path) is None
    (device / "empty").write_bytes(_build_segb_v2([(3, 815_000_000.0, b"tombstone")]))
    with pytest.raises(RuntimeError, match="No app launches"):
        analyze_biome(remote_root=tmp_path)


def test_synced_history_to_saved_plan_and_offline_preview(tmp_path, monkeypatch) -> None:
    device = tmp_path / "phone"
    device.mkdir()
    records = []
    for i in range(30):
        time = 815_000_000.0 + i * 10
        payload = _pb_varint(3, 1) + _pb_str(6, f"com.example.app{i % 6}")
        records.append((1, time, payload))
    (device / "segment").write_bytes(_build_segb_v2(records))
    build = partial(service.build_optimization_plan, remote_root=tmp_path)
    monkeypatch.setattr(cli, "build_optimization_plan", build)
    caps = TransportCapabilities(mirror=MirrorHealth(installed=False))
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(return_value=caps))
    runner = CliRunner()
    saved = str(tmp_path / "my plan.json")
    result = runner.invoke(cli.app, ["plan", "-o", saved, "--json", "--exclude-dock", "com.example.app0"])
    layout = json.loads(result.stdout)["target_layout"]
    assert not layout["smart_stacks_to_create"]
    assert all(item["bundle_id"] != "com.example.app0" for item in layout["dock"])
    monkeypatch.setattr(cli, "build_optimization_plan", lambda *args: pytest.fail("replanned"))
    result = runner.invoke(cli.app, ["apply", "--plan", saved])
    assert result.exit_code == 0 and "Transport: lockdown — Offline preview. No trusted iPhone found" in result.output
    result = runner.invoke(cli.app, ["apply", "--plan", saved, "--confirm"])
    assert result.exit_code == 1 and "No trusted iPhone found" in result.output
