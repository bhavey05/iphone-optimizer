"""Wi-Fi and optional USB Lockdown transport via pymobiledevice3 SpringBoardServices."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from ..model.layout import (
    LayoutState,
    from_icon_state,
    placed_bundle_ids,
    to_root_archive,
    validate_layout,
)


class LockdownDeviceInfo(BaseModel):
    udid: str
    connection_type: str  # "Network" (Wi-Fi) or "USB"
    device_name: str = ""
    product_type: str = ""
    ios_version: str = ""


class LockdownTransport:
    """Reads/writes iPhone SpringBoard layouts over Wi-Fi usbmux (preferred) or optional USB."""

    def __init__(self, udid: str | None = None, connection_type: str | None = None, format_version: str = "2"):
        self.udid = udid
        self.connection_type = connection_type  # None = auto (prefers Network/Wi-Fi, falls back to USB)
        self.format_version = format_version

    @staticmethod
    async def discover_devices() -> list[LockdownDeviceInfo]:
        """Discover paired iOS devices over Wi-Fi (Network) and USB without requiring a cable."""
        try:
            from pymobiledevice3 import usbmux
        except ImportError:
            return []

        devices: list[LockdownDeviceInfo] = []
        try:
            raw_list = await usbmux.list_devices()
        except Exception:
            return []

        for dev in raw_list:
            ctype = str(getattr(dev, "connection_type", "Unknown"))
            serial = str(getattr(dev, "serial", ""))
            if serial:
                devices.append(LockdownDeviceInfo(udid=serial, connection_type=ctype))
        # Prefer Wi-Fi (Network) entries before USB so cable-free pairing is first-class
        devices.sort(key=lambda d: (0 if d.connection_type.lower() == "network" else 1, d.udid))
        return devices

    async def _connect(self):
        from pymobiledevice3.lockdown import create_using_usbmux

        return await create_using_usbmux(
            serial=self.udid,
            connection_type=self.connection_type,
        )

    async def device_info(self) -> LockdownDeviceInfo:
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

        async with await self._connect() as ld:
            async with SpringBoardServicesService(lockdown=ld) as sb:
                raw_state = await sb.get_icon_state(format_version=self.format_version)
            async with InstallationProxyService(lockdown=ld) as ip:
                installed = await ip.get_apps(
                    application_type="Any",
                    calculate_sizes=False,
                    show_placeholders=True,
                )
        state = from_icon_state(raw_state, installed_apps=installed)
        return state, raw_state, installed

    async def apply_layout(
        self,
        target: LayoutState,
        installed_apps: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically write root-archive layout via setIconState and verify readback."""
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        expected_bundles = set(installed_apps.keys()) if installed_apps else None
        errors = validate_layout(target, expected_bundles=expected_bundles)
        if errors:
            raise ValueError("Layout validation failed: " + "; ".join(errors))

        archive = to_root_archive(target, installed_apps=installed_apps)
        async with await self._connect() as ld:
            async with SpringBoardServicesService(lockdown=ld) as sb:
                await sb.set_icon_state(archive)
                readback = await sb.get_icon_state(format_version=self.format_version)

        readback_state = from_icon_state(readback, installed_apps=installed_apps)
        expected_placed = placed_bundle_ids(target)
        actual_placed = placed_bundle_ids(readback_state)
        missing_after = sorted(expected_placed - actual_placed)
        extra_after = sorted(actual_placed - expected_placed)

        return {
            "archive_written": archive,
            "verified": len(missing_after) == 0,
            "dock_count": len(readback_state.dock),
            "page_count": len(readback_state.pages),
            "missing_after_write": missing_after,
            "unexpected_after_write": extra_after,
        }

    async def restore_archive(self, archive: Any) -> dict[str, Any]:
        """Restore a previously saved root archive or raw icon state."""
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        async with await self._connect() as ld:
            async with SpringBoardServicesService(lockdown=ld) as sb:
                await sb.set_icon_state(archive)
                readback = await sb.get_icon_state(format_version=self.format_version)
        return {"restored": True, "pages_after": len(readback) - 1 if isinstance(readback, list) else 0}
