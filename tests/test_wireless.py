"""The cable-free path: pair with a code, find the phone again, and survive the tunnel closing after a write."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from iphone_optimizer import desktop
from iphone_optimizer.model.layout import from_icon_state
from iphone_optimizer.transports import lockdown
from iphone_optimizer.transports.lockdown import WIRELESS, LockdownTransport

bonjour = pytest.importorskip("pymobiledevice3.bonjour")
from pymobiledevice3 import pair_records, usbmux  # noqa: E402
from pymobiledevice3.exceptions import ConnectionTerminatedError, PairingError  # noqa: E402
from pymobiledevice3.remote import tunnel_service, userspace_tunnel  # noqa: E402
from pymobiledevice3.services import springboard  # noqa: E402


@pytest.fixture
def network(monkeypatch, tmp_path):
    """One paired phone and one stranger, both advertising. The phone misses the first search, as a dozing one does."""
    searches = []

    async def browse(timeout):
        searches.append(timeout)
        for tag in ("stranger", "mine") if len(searches) > 1 else ():
            addresses = [SimpleNamespace(full_ip=ip) for ip in ("fe80::1%en0", "10.0.0.2")]
            yield SimpleNamespace(properties={"identifier": "id", "authTag": tag}, addresses=addresses, port=49152)

    async def answers(host, port):
        return (host, port) == ("10.0.0.2", 49152)

    monkeypatch.setattr(lockdown, "_answers", answers)
    monkeypatch.setattr(lockdown._nearby_wireless, "__defaults__", (8, tmp_path / "wireless.json"))

    monkeypatch.setattr(usbmux, "list_devices", AsyncMock(return_value=[]))
    monkeypatch.setattr(bonjour, "iter_browse_remotepairing", browse)
    monkeypatch.setattr(tunnel_service, "validate_auth_tag", lambda key, name, tag: tag == key.decode())
    monkeypatch.setattr(pair_records, "iter_remote_pair_records_by_identifier", lambda: [("phone", None, {tunnel_service.PEER_ALT_IRK_KEY: b"mine"})])
    return searches


async def test_a_phone_paired_with_a_code_is_found_without_a_cable(network) -> None:
    assert [(d.udid, d.connection_type) for d in await LockdownTransport.discover_devices()] == [("phone", WIRELESS)]
    assert len(network) == 2


async def test_the_last_address_is_tried_before_searching_and_replaced_when_stale(network, tmp_path) -> None:
    saved = tmp_path / "wireless.json"
    for content in ('{"phone": ["10.0.0.9", 49152]}', "[]", '{"phone": 1}', "{"):
        saved.write_text(content)
        network.clear()
        assert await lockdown._nearby_wireless() == {"phone": ("10.0.0.2", 49152)} and len(network) == 2
    network.clear()
    assert await lockdown._nearby_wireless() == {"phone": ("10.0.0.2", 49152)} and network == []


async def test_connecting_uses_the_address_that_answered(monkeypatch, network) -> None:
    connect = AsyncMock(return_value="service")
    monkeypatch.setattr(tunnel_service, "create_core_device_tunnel_service_using_remotepairing", connect)

    class Opens(Tunnel):
        async def aopen(self):
            assert (await self.provider()).service == "service"
            return await super().aopen()

    monkeypatch.setattr(userspace_tunnel, "UserspaceRsdTunnel", Opens)
    await LockdownTransport("phone", WIRELESS)._connect()
    connect.assert_awaited_once_with("phone", "10.0.0.2", 49152, autopair=False)


async def test_a_cable_wins_and_nothing_is_searched_without_a_pairing(monkeypatch, network) -> None:
    monkeypatch.setattr(usbmux, "list_devices", AsyncMock(return_value=[SimpleNamespace(connection_type="USB", serial="phone")]))
    assert [d.connection_type for d in await LockdownTransport.discover_devices()] == ["USB"]
    monkeypatch.setattr(usbmux, "list_devices", AsyncMock(return_value=[]))
    monkeypatch.setattr(pair_records, "iter_remote_pair_records_by_identifier", lambda: [])
    assert await LockdownTransport.discover_devices() == [] and network == []


class Tunnel:
    udid = "phone"
    opened = 0

    def __init__(self, provider_factory):
        self.provider = provider_factory

    async def aopen(self):
        Tunnel.opened += 1
        return SimpleNamespace(udid=self.udid, product_type="iPhone18,1")

    __aenter__ = aopen

    async def aclose(self, *_):
        pass

    __aexit__ = aclose


@pytest.mark.parametrize(("reply", "reads", "outcome"), [
    # No reply, a dropped tunnel and an old layout are all normal just after a write.
    (TimeoutError(), [ConnectionTerminatedError(), [["old"]], [["new"]]], True),
    (ConnectionTerminatedError(), [[["new"]]], True),
    (None, [[["old"]]] * 6, False),
    # The write may never have arrived, so the caller must treat it as a lost connection.
    (ConnectionTerminatedError(), [[["old"]]] * 6, ConnectionTerminatedError),
    (None, [ConnectionTerminatedError()] * 6, ConnectionError),
])
async def test_a_write_is_sent_once_and_only_a_read_proves_it(monkeypatch, reply, reads, outcome) -> None:
    sent = AsyncMock(side_effect=[reply])

    class Service:
        def __init__(self, lockdown): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *_): ...
        set_icon_state = sent
        get_icon_state = AsyncMock(side_effect=reads)

    monkeypatch.setattr(userspace_tunnel, "UserspaceRsdTunnel", Tunnel)
    monkeypatch.setattr(springboard, "SpringBoardServicesService", Service)
    monkeypatch.setattr(lockdown.asyncio, "sleep", AsyncMock())
    write = LockdownTransport("phone", WIRELESS)._write("layout", from_icon_state([["new"]]))
    if isinstance(outcome, bool):
        assert (await write)[0] is outcome
    else:
        with pytest.raises(outcome):
            await write
    sent.assert_awaited_once_with("layout")


async def test_a_different_phone_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(userspace_tunnel, "UserspaceRsdTunnel", type("Other", (Tunnel,), {"udid": "someone else"}))
    with pytest.raises(RuntimeError, match="different device"):
        await LockdownTransport("phone", WIRELESS).read_layout()


async def test_a_wrong_code_can_be_retried_without_starting_over(monkeypatch, tmp_path, capsys) -> None:
    record = tmp_path / "remote_phone.plist"
    record.touch(0o644)
    names, codes = [], iter(["111111", "222222"])

    async def serve(host, pin_callback):
        names.append((host.name, host.identifier))
        code = next(codes)
        pin_callback(code)
        if code == "111111":
            raise PairingError("wrong code")
        return SimpleNamespace(record_path=record, peer_device=SimpleNamespace(udid="phone"))

    monkeypatch.setattr(tunnel_service, "serve_pairable_host", serve)
    assert await desktop.handle(desktop.Request(action="pair"), tmp_path) == {"device": "phone"}
    updates = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [u.get("code") for u in updates] == ["111111", None, "222222"] and "did not work" in updates[1]["message"]
    assert {name for name, _ in names} == {"iPhone Optimizer"} and len(set(names)) == 2
    assert record.stat().st_mode & 0o777 == 0o600


async def test_pairing_stops_when_the_app_quits(monkeypatch, tmp_path) -> None:
    stopped = []

    async def wait(show_code):
        try:
            await asyncio.sleep(30)
        finally:
            stopped.append(True)

    monkeypatch.setattr(LockdownTransport, "pair_wireless", wait)
    monkeypatch.setattr(desktop.os, "getppid", iter([100, 100, 1]).__next__)
    assert await asyncio.wait_for(desktop.handle(desktop.Request(action="pair"), tmp_path), 5) == {}
    assert stopped
