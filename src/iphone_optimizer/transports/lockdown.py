"""Wi-Fi and optional USB Lockdown transport via pymobiledevice3 SpringBoardServices."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from ..model.layout import (
    NEVER_ON_HOME_SCREEN,
    LayoutState,
    from_icon_state,
    layout_matches,
    library_from_installed,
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

        client = await create_using_usbmux(
            serial=self.udid,
            connection_type=self.connection_type,
            autopair=False,
        )
        if not str(client.all_values.get("ProductType", "")).startswith("iPhone"):
            await client.close()
            raise RuntimeError("Expected a trusted iPhone. Check pairing and disconnect other devices.")
        return client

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
        if not raw_state or not installed:
            raise RuntimeError("Cannot back up the iPhone: empty icon state or installed-app inventory.")
        state = from_icon_state(raw_state, installed_apps=installed)
        if not state.pages and not state.dock:
            raise RuntimeError("Cannot back up an unrecognized Home Screen layout.")
        return state, raw_state, installed

    async def apply_layout(
        self,
        target: LayoutState,
        installed_apps: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically write root-archive layout via setIconState and verify readback."""
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        if not installed_apps:
            raise RuntimeError("Missing installed-app inventory. Start a new apply to capture a fresh backup.")
        errors = validate_layout(target)
        if errors:
            raise ValueError("Layout validation failed: " + "; ".join(errors))
        # Screen Time omits unused apps and can still contain apps since uninstalled.
        # Derive the ignored list from this device, not just the analytics window.
        expected_placed = placed_bundle_ids(target)
        missing = expected_placed - installed_apps.keys()
        if not expected_placed or missing:
            raise ValueError("No valid placements or missing installed apps: " + ", ".join(sorted(missing)))
        if any(bid in NEVER_ON_HOME_SCREEN or "hidden" in (installed_apps[bid].get("SBAppTags") or []) for bid in expected_placed):
            raise ValueError("The plan includes a hidden system app. Exclude it with --keep-hidden and review the new plan.")
        target = target.model_copy(update={"app_library": library_from_installed(target, installed_apps)})
        archive = to_root_archive(target)
        async with await self._connect() as ld:
            async with SpringBoardServicesService(lockdown=ld) as sb:
                await sb.set_icon_state(archive)
                readback = await sb.get_icon_state(format_version=self.format_version)

        readback_state = from_icon_state(readback)
        actual_placed = placed_bundle_ids(readback_state)
        missing_after = sorted(expected_placed - actual_placed)
        extra_after = sorted(actual_placed - expected_placed)

        return {
            "verified": layout_matches(target, readback_state),
            "dock_count": len(readback_state.dock),
            "page_count": len(readback_state.pages),
            "missing_after_write": missing_after,
            "unexpected_after_write": extra_after,
        }

    async def restore_archive(self, archive: Any) -> dict[str, Any]:
        """Restore a previously saved root archive or raw icon state."""
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        expected = from_icon_state(archive)
        if not expected.dock and not any(expected.pages):
            raise ValueError("Backup has no recognizable Home Screen items.")
        async with await self._connect() as ld:
            async with SpringBoardServicesService(lockdown=ld) as sb:
                await sb.set_icon_state(archive)
                readback = await sb.get_icon_state(format_version=self.format_version)
        actual = from_icon_state(readback)
        if not layout_matches(expected, actual):
            raise RuntimeError("Restore readback did not match the backup. Inspect the Home Screen before retrying.")
        return {"restored": True, "pages_after": len(actual.pages)}
