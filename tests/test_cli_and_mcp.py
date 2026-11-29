from __future__ import annotations

from typer.testing import CliRunner

from iphone_optimizer.cli import app
from iphone_optimizer.model.layout import AppItem, FolderItem, LayoutState
from iphone_optimizer.optimizer.engine import render_ascii_layout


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
