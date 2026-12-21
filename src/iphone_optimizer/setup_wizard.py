"""Guided setup checks, macOS Privacy pane launchers, and universal MCP client snippets."""

from __future__ import annotations

import json
import platform
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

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
    version = platform.mac_ver()[0]
    is_mac = platform.system() == "Darwin" and int(version.split(".")[0] or 0) >= 15
    steps.append(
        SetupStep(
            id="macos",
            title="macOS host",
            status="ok" if is_mac else "action_needed",
            detail=f"{platform.system()} {version}".strip(),
            how_to_fix="" if is_mac else "Use macOS 15 or newer for iPhone Mirroring and synced Screen Time.",
        )
    )
    steps.append(
        SetupStep(
            id="biome",
            title="Screen Time",
            status="ok" if caps.biome_available else "action_needed",
            detail="Synced app history found" if caps.biome_available else caps.biome_error or "No synced app history found",
            how_to_fix=(
                ""
                if caps.biome_available
                else "Enable Screen Time > Share Across Devices on iPhone and Mac. "
                "Run `iphone-opt setup --open-settings`, grant your terminal Full Disk Access, then restart it."
            ),
        )
    )
    steps.append(
        SetupStep(
            id="mirroir",
            title="Mirroring",
            status="ok" if caps.has_mirror else "optional",
            detail=caps.mirror.summary if caps.mirror.installed else "mirroir-mcp not installed",
            how_to_fix=(
                ""
                if caps.has_mirror or caps.has_any_lockdown
                else ("" if caps.mirror.installed else "Install `brew install jfarcand/tap/mirroir-mcp`. ")
                + "Open iPhone Mirroring, grant Screen Recording and Accessibility, then run `iphone-opt doctor`."
            ),
        )
    )
    ld_detail = (
        ", ".join(f"{d.connection_type}:{d.udid[:8]}..." for d in caps.lockdown_devices)
        if caps.lockdown_devices
        else "No paired device detected"
    )
    steps.append(
        SetupStep(
            id="lockdown",
            title="Wi-Fi / USB",
            status="ok" if caps.has_any_lockdown else "optional",
            detail=ld_detail,
        )
    )
    return steps


def open_privacy_panes(panes: list[str] | None = None) -> list[str]:
    """Open macOS System Settings privacy panes via `open`."""
    keys = list(SETTINGS_PANES) if panes is None else panes
    opened: list[str] = []
    for k in keys:
        if k not in SETTINGS_PANES:
            continue
        _, url = SETTINGS_PANES[k]
        if platform.system() == "Darwin" and shutil.which("open"):
            if subprocess.run(["open", url], check=False).returncode == 0:
                opened.append(k)
    return opened


def mcp_server_command(command_path: str | None = None) -> tuple[str, list[str]]:
    sibling = Path(sys.executable).with_name("iphone-opt-mcp")
    resolved = command_path or (str(sibling) if sibling.is_file() else shutil.which("iphone-opt-mcp"))
    if resolved:
        return resolved, []
    return "uvx", ["--from", "git+https://github.com/bhavey05/iphone-optimizer", "iphone-opt-mcp"]


def render_mcp_config(client: str, command_path: str | None = None) -> str:
    """Return copy-paste setup instructions / JSON snippet for any MCP client."""
    c = client.lower().strip()
    if c not in SUPPORTED_CLIENTS:
        raise ValueError(f"Unsupported client '{client}'. Choose one of: {', '.join(SUPPORTED_CLIENTS)}")

    cmd, args = mcp_server_command(command_path)
    joined = shlex.join([cmd, *args])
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
