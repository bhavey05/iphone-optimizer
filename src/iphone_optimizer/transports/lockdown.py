"""Wi-Fi and optional USB Lockdown transport via pymobiledevice3 SpringBoardServices."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from pydantic import BaseModel

from ..model.layout import (
    LayoutState,
    app_icons,
    can_place,
    from_icon_state,
    layout_matches,
    library_from_installed,
    placed_bundle_ids,
    restorable,
    to_root_archive,
    validate_layout,
)


# The name to tap on the iPhone, under Settings > Developer Mode > Paired Macs.
PAIRING_NAME = "iPhone Optimizer"
# Paired with a code on iOS 27 or later. "Network" is Finder's Wi-Fi sync, which needs a cable once.
WIRELESS = "Wireless"
# Where each paired iPhone last answered on the local network.
ADDRESSES = Path.home() / ".iphone-optimizer" / "wireless.json"
REPLY_TIMEOUT = 5
READBACK_WAITS = (1, 2, 3, 3, 3, 3)


class LockdownDeviceInfo(BaseModel):
    udid: str
    connection_type: str  # "USB", "Network" or WIRELESS
    device_name: str = ""
    product_type: str = ""
    ios_version: str = ""


@contextlib.contextmanager
def device_errors(*, writing: bool = False, wireless: bool = False) -> Iterator[None]:
    """Turn driver errors into next steps. A lost connection while writing stays raw: the result is unknown."""
    from pymobiledevice3 import exceptions as driver

    try:
        yield
    except (driver.PasswordRequiredError, driver.PasscodeRequiredError) as exc:
        raise RuntimeError("The iPhone is locked. Unlock it, keep it awake, and try again.") from exc
    except (driver.PairingError, driver.NotPairedError, driver.NotTrustedError) as exc:
        raise RuntimeError(
            "The iPhone no longer recognizes this Mac over Wi-Fi. Pair it again with a new code." if wireless
            else "The iPhone does not trust this Mac. Connect it by USB, tap Trust, and try again."
        ) from exc
    except (driver.PyMobileDevice3Exception, OSError, EOFError) as exc:
        if writing:
            raise
        raise RuntimeError(
            "Could not reach the iPhone. Unlock it, keep it on the same Wi-Fi as this Mac, and try again." if wireless
            else "Lost the connection to the iPhone. Reconnect it, preferably by USB, and try again."
        ) from exc


async def _answers(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


async def _nearby_wireless(timeout: float = 8, addresses_file: Path = ADDRESSES) -> dict[str, tuple[str, int]]:
    """Phones paired with a code that are reachable on this network. Without a pairing, nothing is searched."""
    from pymobiledevice3.bonjour import iter_browse_remotepairing
    from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier
    from pymobiledevice3.remote.tunnel_service import PEER_ALT_IRK_KEY, validate_auth_tag

    keys = {udid: record[PEER_ALT_IRK_KEY] for udid, _, record in iter_remote_pair_records_by_identifier() if PEER_ALT_IRK_KEY in record}
    if not keys:
        return {}
    try:
        known = {udid: (str(host), int(port)) for udid, (host, port) in json.loads(addresses_file.read_text()).items() if udid in keys}
    except (OSError, ValueError, TypeError, AttributeError):
        known = {}
    # A dozing iPhone misses most searches but still answers at its last address.
    found = {udid: address for udid, address in known.items() if await _answers(*address)}
    if found:
        return found
    end = asyncio.get_running_loop().time() + timeout
    while not found and asyncio.get_running_loop().time() < end:
        answers = iter_browse_remotepairing(timeout=1)  # The driver asks once per search, so keep searching.
        try:
            async for answer in answers:
                name, tag = answer.properties.get("identifier"), answer.properties.get("authTag")
                udid = next((u for u, key in keys.items() if name and tag and validate_auth_tag(key, name, tag)), None)
                for host in sorted((a.full_ip for a in answer.addresses), key=lambda ip: ":" in ip) if udid else []:
                    if await _answers(host, answer.port):
                        found[udid] = (host, answer.port)
                        break
                if found:
                    break
        except OSError:
            await asyncio.sleep(1)
        finally:
            await answers.aclose()
    if found:
        addresses_file.parent.mkdir(parents=True, exist_ok=True)
        addresses_file.write_text(json.dumps(known | found))
    return found


class LockdownTransport:
    """Reads/writes iPhone SpringBoard layouts over USB (preferred when attached) or Wi-Fi usbmux."""

    def __init__(self, udid: str | None = None, connection_type: str | None = None, format_version: str = "2"):
        self.udid = udid
        self.connection_type = connection_type  # None = auto
        self.format_version = format_version

    @staticmethod
    async def discover_devices() -> list[LockdownDeviceInfo]:
        """Discover paired iPhones over USB, Finder Wi-Fi sync, or a cable-free iOS 27 pairing."""
        try:
            from pymobiledevice3 import usbmux
        except ImportError:
            return []

        devices: list[LockdownDeviceInfo] = []
        try:
            raw_list = await usbmux.list_devices()
        except Exception:
            raw_list = []

        for dev in raw_list:
            ctype = str(getattr(dev, "connection_type", "Unknown"))
            serial = str(getattr(dev, "serial", ""))
            if serial:
                devices.append(LockdownDeviceInfo(udid=serial, connection_type=ctype))
        # A phone can appear twice. The cable is the more reliable path for a layout write.
        devices.sort(key=lambda d: (d.connection_type.upper() != "USB", d.udid))
        return devices or [LockdownDeviceInfo(udid=udid, connection_type=WIRELESS) for udid in await _nearby_wireless()]

    @staticmethod
    async def pair_wireless(show_code: Callable[[str], None]) -> str:
        """Wait for an iPhone on this network to choose this Mac, then pair using the code the user types there."""
        from pymobiledevice3.remote.tunnel_service import PairableHostInfo, serve_pairable_host

        # A new identity each time: an iPhone ignores taps on a Mac it thinks it already knows.
        host = PairableHostInfo(name=PAIRING_NAME, identifier=str(uuid.uuid4()).upper())
        with device_errors(wireless=True):
            result = await serve_pairable_host(host, pin_callback=show_code)
        result.record_path.chmod(0o600)  # It holds the private key this iPhone now trusts.
        return result.peer_device.udid

    async def _connect(self):
        if self.connection_type == WIRELESS:
            return await self._connect_wireless()
        from pymobiledevice3.lockdown import create_using_usbmux

        client = await create_using_usbmux(
            serial=self.udid,
            connection_type=self.connection_type,
            autopair=False,
        )
        if not str(client.all_values.get("ProductType", "")).startswith("iPhone"):
            await client.close()
            raise RuntimeError("Expected a trusted iPhone. Check pairing and disconnect other devices.")
        return client

    async def _connect_wireless(self):
        from pymobiledevice3.exceptions import DeviceNotFoundError
        from pymobiledevice3.remote.tunnel_service import create_core_device_tunnel_service_using_remotepairing
        from pymobiledevice3.remote.userspace_tunnel import TunnelProvider, UserspaceRsdTunnel

        async def provider() -> TunnelProvider:
            address = (await _nearby_wireless()).get(self.udid)
            if address is None:
                raise DeviceNotFoundError(self.udid)
            return TunnelProvider(await create_core_device_tunnel_service_using_remotepairing(self.udid, *address, autopair=False))

        # The tunnel lives inside this process, so it needs no admin rights and closes with the `async with`.
        tunnel = UserspaceRsdTunnel(provider_factory=provider)
        phone = await tunnel.aopen()
        if phone.udid != self.udid or not str(phone.product_type).startswith("iPhone"):
            await tunnel.aclose()
            raise RuntimeError("A different device answered. Pair the iPhone again with a new code.")
        return tunnel

    async def device_info(self) -> LockdownDeviceInfo:
        with device_errors(wireless=self.connection_type == WIRELESS):
            async with await self._connect() as ld:
                vals = ld.all_values
                return LockdownDeviceInfo(
                    udid=str(vals.get("UniqueDeviceID") or self.udid or ""),
                    connection_type=self.connection_type or "Auto",
                    device_name=str(vals.get("DeviceName") or ""),
                    product_type=str(vals.get("ProductType") or ""),
                    ios_version=str(vals.get("ProductVersion") or ""),
                )

    async def read_layout(self) -> tuple[LayoutState, Any, dict[str, dict[str, Any]]]:
        """Read current Home Screen layout + installed apps over Wi-Fi/USB Lockdown."""
        from pymobiledevice3.services.installation_proxy import InstallationProxyService
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        with device_errors(wireless=self.connection_type == WIRELESS):
            async with await self._connect() as ld:
                async with SpringBoardServicesService(lockdown=ld) as sb:
                    raw_state = await sb.get_icon_state(format_version=self.format_version)
                async with InstallationProxyService(lockdown=ld) as ip:
                    installed = await ip.get_apps(
                        application_type="Any",
                        calculate_sizes=False,
                        show_placeholders=True,
                    )
        if not raw_state or not installed:
            raise RuntimeError("Cannot back up the iPhone: empty icon state or installed-app inventory.")
        state = from_icon_state(raw_state, installed_apps=installed)
        if not state.pages and not state.dock:
            raise RuntimeError("Cannot back up an unrecognized Home Screen layout.")
        return state, raw_state, installed

    async def read_icons(self, bundle_ids: list[str]) -> dict[str, bytes]:
        """App icons (PNG) as this iPhone draws them. Apps without one are left out."""
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        icons: dict[str, bytes] = {}
        queue = iter(bundle_ids)
        with device_errors(wireless=self.connection_type == WIRELESS):
            async with await self._connect() as ld:
                async def fetch() -> None:
                    async with SpringBoardServicesService(lockdown=ld) as sb:
                        for bundle_id in queue:
                            if png := await sb.get_icon_pngdata(bundle_id):
                                icons[bundle_id] = png

                # One at a time takes about 17 seconds for 150 icons over Wi-Fi. Four connections take 2.
                await asyncio.gather(*(fetch() for _ in range(4)))
        return icons

    async def allow_wifi(self) -> None:
        """Let this Mac reach the iPhone without a cable, like Finder's "Show this iPhone when on Wi-Fi"."""
        with device_errors(wireless=self.connection_type == WIRELESS):
            async with await self._connect() as ld:
                await ld.set_enable_wifi_connections(True)

    async def _write(self, archive: Any, expected: LayoutState) -> tuple[bool, LayoutState]:
        """Send a layout once, then read until the phone shows it. SpringBoard often never replies, so only a read proves it."""
        from pymobiledevice3.exceptions import PyMobileDevice3Exception
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        lost: Exception | None = None
        actual = None
        with device_errors(writing=True, wireless=self.connection_type == WIRELESS):
            async with await self._connect() as ld:
                async with SpringBoardServicesService(lockdown=ld) as sb:
                    try:
                        await asyncio.wait_for(sb.set_icon_state(archive), REPLY_TIMEOUT)
                    except TimeoutError:
                        pass
                    except (PyMobileDevice3Exception, OSError, EOFError) as exc:
                        lost = exc
            for wait in READBACK_WAITS:
                await asyncio.sleep(wait)
                try:
                    # Redrawing the Home Screen can close the wireless tunnel, so each read opens its own connection.
                    async with await self._connect() as ld:
                        async with SpringBoardServicesService(lockdown=ld) as sb:
                            raw = await asyncio.wait_for(sb.get_icon_state(format_version=self.format_version), 10)
                except (PyMobileDevice3Exception, OSError, EOFError):
                    continue
                actual = from_icon_state(raw)
                if layout_matches(expected, actual):
                    return True, actual
            if lost or actual is None:
                raise lost or ConnectionError("The iPhone did not answer after the write.")
        return False, actual

    async def apply_layout(
        self,
        target: LayoutState,
        installed_apps: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically write root-archive layout via setIconState and verify readback."""
        if not installed_apps:
            raise RuntimeError("Missing installed-app inventory. Start a new apply to capture a fresh backup.")
        errors = validate_layout(target)
        if errors:
            raise ValueError("Layout validation failed: " + "; ".join(errors))
        # Screen Time omits unused apps and can still contain apps since uninstalled.
        # Derive the ignored list from this device, not just the analytics window.
        expected_placed = placed_bundle_ids(target)
        added = {icon.bundle_id for icon in app_icons(target) if not icon.raw}
        missing = added - installed_apps.keys()
        if not expected_placed or missing:
            raise ValueError("No valid placements or missing installed apps: " + ", ".join(sorted(missing)))
        if not all(can_place(bid, installed_apps) for bid in added):
            raise ValueError("The plan includes a hidden system app. Exclude it with --keep-hidden and review the new plan.")
        target = target.model_copy(update={"app_library": library_from_installed(target, installed_apps)})
        verified, readback_state = await self._write(to_root_archive(target), target)
        actual_placed = placed_bundle_ids(readback_state)
        missing_after = sorted(expected_placed - actual_placed)
        extra_after = sorted(actual_placed - expected_placed)

        return {
            "verified": verified,
            "dock_count": len(readback_state.dock),
            "page_count": len(readback_state.pages),
            "missing_after_write": missing_after,
            "unexpected_after_write": extra_after,
        }

    async def restore_archive(
        self, archive: Any, current: LayoutState, installed_apps: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Restore a saved layout. Sent as it was read, iOS would add every App Library app to the pages."""
        saved = from_icon_state(archive, installed_apps=installed_apps)
        if not saved.dock and not any(saved.pages):
            raise ValueError("Backup has no recognizable Home Screen items.")
        target = restorable(saved, current, installed_apps)
        target.app_library = library_from_installed(target, installed_apps)
        verified, actual = await self._write(to_root_archive(target), target)
        if not verified:
            raise RuntimeError("Restore readback did not match the backup. Inspect the Home Screen before retrying.")
        return {"restored": True, "pages_after": len(actual.pages)}
