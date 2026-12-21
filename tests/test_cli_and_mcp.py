from __future__ import annotations

import json
import shlex
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from iphone_optimizer import cli, service
from iphone_optimizer.cli import app
from iphone_optimizer.model.layout import AppItem, FolderItem, LayoutState
from iphone_optimizer.optimizer.engine import render_ascii_layout
from iphone_optimizer.setup_wizard import render_mcp_config
from iphone_optimizer.transports.mirror import MirrorHealth
from iphone_optimizer.transports.negotiator import TransportCapabilities


def test_ascii_renderer_does_not_break_rich_markup() -> None:
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text

    layout = LayoutState(
        dock=[AppItem(bundle_id="com.apple.MobileSMS", display_name="Messages")],
        pages=[[FolderItem(display_name="Food & Pay", pages=[[AppItem(bundle_id="com.ubercab.UberEats", display_name="Uber Eats")]])]],
    )
    ascii_art = render_ascii_layout(layout)
    c = Console(record=True)
    c.print(Panel(Text(ascii_art), title="Test"))
    assert "Food & Pay" in c.export_text()


def test_cli_help_and_backups() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    assert "setup" in res.stdout
    assert "analyze" in res.stdout
    assert "plan" in res.stdout
    assert "apply" in res.stdout
    assert "audit" in res.stdout


def test_setup_mcp_config_all_clients() -> None:
    from iphone_optimizer.setup_wizard import SUPPORTED_CLIENTS, render_mcp_config

    runner = CliRunner()
    for client in SUPPORTED_CLIENTS:
        snippet = render_mcp_config(client, command_path="/usr/local/bin/iphone-opt-mcp")
        assert "iphone-optimizer" in snippet
        assert "/usr/local/bin/iphone-opt-mcp" in snippet

    res = runner.invoke(app, ["setup", "--client", "cursor"])
    assert res.exit_code == 0
    assert "mcpServers" in res.stdout
    assert "iphone-optimizer" in res.stdout


def test_config_is_copyable_even_in_a_narrow_terminal() -> None:
    result = CliRunner().invoke(app, ["setup", "--client", "cursor"], terminal_width=30)
    assert json.loads(result.stdout)["mcpServers"]["iphone-optimizer"]["command"]
    path = "/Applications/My Tools/iphone-opt-mcp"
    assert shlex.split(render_mcp_config("codex", command_path=path))[-1] == path


def test_demo_is_offline_and_never_applicable(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(service, "probe_capabilities", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(service, "analyze_biome", lambda **kw: pytest.fail("read private data"))
    runner = CliRunner()
    result = runner.invoke(app, ["demo", "--json"])
    data = json.loads(result.stdout)
    assert len(data["target_layout"]["dock"]) == 4
    path = tmp_path / "demo.json"
    path.write_text(result.stdout)
    result = runner.invoke(app, ["apply", "--plan", str(path), "--confirm"])
    assert result.exit_code == 1
    assert "preview only" in result.output


def test_planning_needs_no_device_transport(monkeypatch) -> None:
    caps = TransportCapabilities(biome_available=True, mirror=MirrorHealth(installed=False))
    monkeypatch.setattr(cli, "probe_capabilities", AsyncMock(return_value=caps))
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.mac_ver", lambda: ("15.0", (), ""))
    result = CliRunner().invoke(app, ["setup"])
    assert "Ready to plan" in result.output
    assert "ACTION NEEDED" not in result.output


def test_errors_are_actionable_without_tracebacks(monkeypatch) -> None:
    def denied(**kwargs):
        raise PermissionError("Biome")

    monkeypatch.setattr(cli, "analyze_biome", denied)
    runner = CliRunner()
    result = runner.invoke(app, ["analyze", "--json"])
    assert result.exit_code == 1
    assert "setup --open-settings" in result.output
    assert "Traceback" not in result.output
    assert runner.invoke(app, ["plan", "--smart-stacks", "3"]).exit_code == 2
    assert runner.invoke(app, ["setup", "--client", "unknown"]).exit_code == 1
