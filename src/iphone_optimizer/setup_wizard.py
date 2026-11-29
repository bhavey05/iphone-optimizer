"""Guided setup checks, macOS Privacy pane launchers, and universal MCP client snippets."""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
from dataclasses import dataclass

from .transports.negotiator import TransportCapabilities

SETTINGS_PANES: dict[str, tuple[str, str]] = {
    "full-disk-access": (
        "Full Disk Access (required to read local Biome Screen Time streams)",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
    ),
    "screen-recording": (
        "Screen Recording (required by mirroir-mcp for iPhone Mirroring)",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    ),
    "accessibility": (
        "Accessibility (required by mirroir-mcp to send taps/drags to iPhone Mirroring)",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    ),
}

SUPPORTED_CLIENTS = (
    "devin",
    "claude-code",
    "claude-desktop",
    "codex",
    "cursor",
    "windsurf",
    "vscode",
    "generic",
)


@dataclass(frozen=True)
class SetupStep:
    id: str
    title: str
    status: str  # ok | action_needed | optional
    detail: str
    how_to_fix: str = ""


def build_setup_checklist(caps: TransportCapabilities) -> list[SetupStep]:
    steps: list[SetupStep] = []
    is_mac = platform.system() == "Darwin"
    steps.append(
        SetupStep(
            id="macos",
            title="macOS host",
            status="ok" if is_mac else "action_needed",
            detail=f"{platform.system()} {platform.mac_ver()[0]}" if is_mac else platform.system(),
            how_to_fix="" if is_mac else "iphone-optimizer requires macOS (for synced Biome telemetry & iPhone Mirroring).",
        )
    )
    steps.append(
        SetupStep(
            id="biome",
            title="Screen Time Biome stream + Full Disk Access",
            status="ok" if caps.biome_available else "action_needed",
            detail=f"Synced iPhone stream found ({caps.biome_device_id})" if caps.biome_available else "No synced iPhone App.InFocus stream readable",
            how_to_fix=(
                ""
                if caps.biome_available
                else "1) Enable Settings -> Screen Time -> Share Across Devices on iPhone & Mac. "
                "2) Run `iphone-opt setup --open-settings` and grant Full Disk Access to your terminal, then restart your terminal."
            ),
        )
    )
    steps.append(
        SetupStep(
            id="mirroir",
            title="iPhone Mirroring driver (mirroir-mcp, zero USB required)",
            status="ok" if caps.has_mirror else "action_needed",
            detail=caps.mirror.summary if caps.mirror.installed else "mirroir-mcp not installed",
            how_to_fix=(
                ""
                if caps.has_mirror
                else (
                    "Install mirroir-mcp (`brew install jfarcand/tap/mirroir-mcp` or `npm i -g mirroir-mcp`), "
                    "open macOS iPhone Mirroring, grant Screen Recording + Accessibility (`iphone-opt setup --open-settings`), "
                    "and verify with `mirroir doctor`."
                )
            ),
        )
    )
    ld_detail = (
        ", ".join(f"{d.connection_type}:{d.udid[:8]}..." for d in caps.lockdown_devices)
        if caps.lockdown_devices
        else "Not detected (optional fast-path; zero USB required)"
    )
    steps.append(
        SetupStep(
            id="lockdown",
            title="Wi-Fi / USB Lockdown fast-path (optional)",
            status="ok" if caps.has_any_lockdown else "optional",
            detail=ld_detail,
            how_to_fix=(
                ""
                if caps.has_any_lockdown
                else "Optional: enable Finder -> 'Show this iPhone when on Wi-Fi' (or run `pymobiledevice3 lockdown wifi-connections on` once) to accelerate bulk app/folder moves to <2s over Wi-Fi."
            ),
        )
    )
    return steps


def open_privacy_panes(panes: list[str] | None = None) -> list[str]:
    """Open macOS System Settings privacy panes via `open`."""
    keys = panes or list(SETTINGS_PANES.keys())
    opened: list[str] = []
    for k in keys:
        if k not in SETTINGS_PANES:
            continue
        _, url = SETTINGS_PANES[k]
        if shutil.which("open"):
            subprocess.run(["open", url], check=False)
        opened.append(k)
    return opened


def mcp_server_command(command_path: str | None = None) -> tuple[str, list[str]]:
    resolved = command_path or shutil.which("iphone-opt-mcp")
    if resolved:
        return resolved, []
    return "uvx", ["--from", "git+https://github.com/bhavey05/iphone-optimizer", "iphone-opt-mcp"]


def render_mcp_config(client: str, command_path: str | None = None) -> str:
    """Return copy-paste setup instructions / JSON snippet for any MCP client."""
    c = client.lower().strip()
    if c not in SUPPORTED_CLIENTS:
        raise ValueError(f"Unsupported client '{client}'. Choose one of: {', '.join(SUPPORTED_CLIENTS)}")

    cmd, args = mcp_server_command(command_path)
    joined = " ".join([cmd, *args])
    entry = {"command": cmd, "args": args}
    servers_json = json.dumps({"mcpServers": {"iphone-optimizer": entry}}, indent=2)

    if c == "devin":
        return f"devin mcp add -s user iphone-optimizer -- {joined}"
    if c == "claude-code":
        return f"claude mcp add -s user iphone-optimizer -- {joined}"
    if c == "codex":
        return f"codex mcp add iphone-optimizer -- {joined}"
    if c == "claude-desktop":
        return (
            "# Add to ~/Library/Application Support/Claude/claude_desktop_config.json\n"
            + servers_json
        )
    if c == "cursor":
        return "# Add to ~/.cursor/mcp.json (or .cursor/mcp.json in your project)\n" + servers_json
    if c == "windsurf":
        return "# Add to ~/.codeium/windsurf/mcp_config.json\n" + servers_json
    if c == "vscode":
        vscode_json = json.dumps({"servers": {"iphone-optimizer": {"type": "stdio", **entry}}}, indent=2)
        return "# Add to .vscode/mcp.json (or User settings -> MCP)\n" + vscode_json
    return "# Standard MCP stdio configuration (works with Zed, Cline, Goose, etc.)\n" + servers_json
