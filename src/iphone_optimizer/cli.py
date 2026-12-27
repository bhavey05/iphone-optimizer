"""Typer CLI for iphone-optimizer (iphone-opt)."""

from __future__ import annotations

import asyncio
import json
import shlex
from functools import wraps
from pathlib import Path
from typing import Callable, Optional

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .demo import demo_plan
from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor, RunRecord, RunStatus
from .optimizer.engine import OptimizationPlan
from .service import (
    build_optimization_plan,
    probe_capabilities,
    run_apply,
    run_drift_audit,
    run_restore,
    run_resume,
)
from .setup_wizard import (
    SUPPORTED_CLIENTS,
    build_setup_checklist,
    open_privacy_panes,
    render_mcp_config,
)
from .telemetry.biome import analyze_biome
from .transports.negotiator import ExecutionMode, negotiate_transport

app = typer.Typer(
    name="iphone-opt",
    help="Organize your iPhone Home Screen. Start with `iphone-opt demo` (no permissions), then `iphone-opt setup`.",
    no_args_is_help=True,
)
console = Console()


@app.callback(invoke_without_command=True)
def main(version: bool = typer.Option(False, "--version", is_eager=True, help="Print the installed version")) -> None:
    if version:
        typer.echo(f"iphone-opt {__version__}")
        raise typer.Exit()


def command(fn: Callable) -> Callable:
    """Keep actionable command errors on stderr, including when stdout is JSON."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except KeyboardInterrupt as exc:
            run = HybridExecutor(state_dir=DEFAULT_STATE_DIR).latest_run()
            if run and run.status == RunStatus.INTERRUPTED:
                typer.echo(f"Stopped partway. Check the iPhone, then: iphone-opt resume {run.run_id}", err=True)
            raise typer.Exit(130) from exc
        except (OSError, ValueError, RuntimeError) as exc:
            message = str(exc)
            if isinstance(exc, ValidationError):
                message = "Invalid plan or options: " + exc.errors(include_input=False)[0]["msg"]
            elif isinstance(exc, PermissionError) and "Biome" in str(exc):
                message = "Screen Time access denied. Run `iphone-opt setup --open-settings` and restart your terminal."
            typer.echo(f"Error: {message}", err=True)
            raise typer.Exit(1) from exc

    return app.command()(wrapped)


@command
def demo(as_json: bool = typer.Option(False, "--json", help="Emit the sample plan as JSON")) -> None:
    """Preview an example layout offline. No phone, permissions, or personal data needed."""
    sample = demo_plan()
    if as_json:
        typer.echo(sample.model_dump_json())
        return
    console.print("[bold cyan]Sample data[/bold cyan]  No device or Screen Time access used.")
    _show_plan(sample)
    console.print("\n[bold]Get your layout:[/bold] iphone-opt setup")


@command
def setup(
    open_settings: bool = typer.Option(False, "--open-settings", help="Open macOS Privacy panes (Full Disk Access, Screen Recording, Accessibility)"),
    client: Optional[str] = typer.Option(None, "--client", "-c", help=f"Print MCP config for client: {', '.join(SUPPORTED_CLIENTS)}"),
    all_clients: bool = typer.Option(False, "--all-clients", help="Print MCP config snippets for all supported AI harnesses"),
) -> None:
    """Guided onboarding: check macOS permissions, open Privacy panes, and print MCP configs for any harness."""
    if client:
        snippet = render_mcp_config(client)
        if snippet.startswith("#"):
            hint, snippet = snippet.split("\n", 1)
            typer.echo(hint, err=True)
        typer.echo(snippet)
        return

    if all_clients:
        for name in SUPPORTED_CLIENTS:
            typer.echo(f"\n# {name}\n{render_mcp_config(name)}")
        return

    caps = asyncio.run(probe_capabilities())
    steps = build_setup_checklist(caps)
    if open_settings:
        panes = ["full-disk-access"] if not caps.biome_available else ["screen-recording", "accessibility"]
        opened = open_privacy_panes(panes)
        if not opened:
            raise RuntimeError("Could not open System Settings. Open Privacy & Security manually.")
        typer.echo(f"Opened System Settings: {', '.join(opened)}")

    table = Table(title="iphone-optimizer Setup Checklist")
    table.add_column("Step")
    table.add_column("Status")
    table.add_column("Detail")
    for st in steps:
        badge = {"ok": "[green]OK[/green]", "action_needed": "[red]ACTION NEEDED[/red]", "optional": "[yellow]OPTIONAL[/yellow]"}[st.status]
        table.add_row(st.title, badge, Text(st.detail))
    console.print(table)

    fixes = [st for st in steps if st.status == "action_needed"]
    if fixes:
        console.print(f"\n[bold]Next:[/bold] {fixes[0].how_to_fix}")
        console.print("While you wait, try [bold]iphone-opt demo[/bold] without any permissions.")
    else:
        console.print("\n[bold green]Ready to plan:[/bold green] iphone-opt plan --out layout.json")
        console.print("[bold]Preview steps:[/bold] iphone-opt apply --plan layout.json")
        if not (caps.has_mirror or caps.has_any_lockdown):
            for st in steps:
                if st.how_to_fix:
                    console.print(f"[dim]Optional, for live edits:[/dim] {st.how_to_fix}")


@command
def doctor(as_json: bool = typer.Option(False, "--json", help="Emit JSON output")) -> None:
    """Check Biome telemetry, Wi-Fi/USB Lockdown discovery, and iPhone Mirroring readiness."""
    caps = asyncio.run(probe_capabilities())
    selected = None
    rationale = ""
    try:
        tp = negotiate_transport(caps, requested=ExecutionMode.AUTO)
        selected = tp.selected_mode.value
        rationale = tp.rationale
    except RuntimeError as exc:
        rationale = str(exc)

    if as_json:
        typer.echo(json.dumps({"capabilities": caps.model_dump(), "auto_mode": selected, "rationale": rationale}))
        return

    table = Table(title="iphone-optimizer Doctor")
    table.add_column("Subsystem")
    table.add_column("Status")
    table.add_column("Detail")
    table.add_row(
        "Biome App.InFocus",
        "[green]OK[/green]" if caps.biome_available else "[red]MISSING[/red]",
        caps.biome_device_id or caps.biome_error or "Enable Share Across Devices + Full Disk Access",
    )
    ld_detail = (
        ", ".join(f"{d.connection_type}:{d.udid[:8]}…" for d in caps.lockdown_devices)
        if caps.lockdown_devices
        else "None detected (optional; zero USB required)"
    )
    table.add_row(
        "Lockdown (Wi-Fi/USB)",
        "[green]READY[/green]" if caps.has_any_lockdown else "[yellow]OPTIONAL[/yellow]",
        ld_detail,
    )
    table.add_row(
        "iPhone Mirroring (mirroir)",
        "[green]READY[/green]" if caps.has_mirror else "[red]NOT READY[/red]",
        Text(caps.mirror.summary),
    )
    table.add_row(
        "Auto Transport",
        f"[bold cyan]{selected or 'NONE'}[/bold cyan]",
        rationale,
    )
    console.print(table)


@command
def analyze(
    days: int = typer.Option(30, "--days", "-d", min=1, help="Lookback window in days"),
    top: int = typer.Option(15, "--top", "-n", min=1, help="Number of top apps to display"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Analyze synced iPhone Biome App.InFocus telemetry for launch-surface friction and widget candidates."""
    summary = analyze_biome(days=days)
    if as_json:
        typer.echo(summary.model_dump_json())
        return

    console.print(
        Panel.fit(
            f"Device: [bold]{summary.device_id}[/bold]  |  Window: {summary.days:.1f}d  |  "
            f"Opens: [bold]{summary.total_opens:,}[/bold]  |  Daily friction cost: [bold]{summary.daily_friction_cost}[/bold]",
            title="Biome Launch-Friction Summary",
        )
    )

    surf_table = Table(title="Launch Surfaces")
    surf_table.add_column("Surface")
    surf_table.add_column("Opens", justify="right")
    surf_table.add_column("Share", justify="right")
    for surf, cnt in sorted(summary.surface_totals.items(), key=lambda kv: kv[1], reverse=True):
        pct = 100.0 * cnt / max(summary.total_opens, 1)
        surf_table.add_row(surf, f"{cnt:,}", f"{pct:.1f}%")
    console.print(surf_table)

    app_table = Table(title=f"Top {top} Apps by Launch Friction")
    app_table.add_column("App")
    app_table.add_column("Opens", justify="right")
    app_table.add_column("AppLib/Search", justify="right")
    app_table.add_column("Search", justify="right")
    app_table.add_column("Med(s)", justify="right")
    app_table.add_column("<15s", justify="right")
    app_table.add_column("Friction", justify="right")
    for a in summary.apps[:top]:
        app_table.add_row(
            a.display_name,
            str(a.opens),
            str(a.high_friction_opens),
            str(a.search_opens),
            f"{a.median_duration_s:.1f}",
            f"{a.pct_under_15s:.0f}%",
            f"{a.friction_score:.0f}",
        )
    console.print(app_table)

    if summary.widget_candidates:
        w_names = ", ".join(f"{w.display_name} ({w.pct_under_15s:.0f}% <15s)" for w in summary.widget_candidates[:6])
        console.print(f"[bold]Top Glance / Widget Candidates:[/bold] {w_names}")


@command
def plan(
    days: int = typer.Option(30, "--days", "-d", min=1, help="Lookback window in days"),
    exclude_dock: list[str] = typer.Option([], "--exclude-dock", help="Bundle IDs to keep out of the Dock"),
    keep_hidden: list[str] = typer.Option([], "--keep-hidden", help="Bundle IDs to move to App Library"),
    allow: list[str] = typer.Option([], "--allow", help="Bundle IDs to allow on the Home Screen, such as social apps hidden by default"),
    smart_stacks: int = typer.Option(0, "--smart-stacks", min=0, max=2, help="New 2x2 widget stacks to leave room for. You add them by hand."),
    keep_pages: bool = typer.Option(False, "--keep-pages", help="Keep your other pages. By default, apps that do not earn a place on one or two pages move to App Library"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Write plan JSON to file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Generate a data-driven Home Screen OptimizationPlan with ASCII preview and savings estimate."""
    _, opt_plan = build_optimization_plan(
        days=days,
        exclude_from_dock=exclude_dock,
        keep_in_library=keep_hidden,
        smart_stacks=smart_stacks,
        allow_on_home=allow,
        keep_pages=keep_pages,
    )
    if out:
        out.write_text(opt_plan.model_dump_json(indent=2))
    if as_json:
        typer.echo(opt_plan.model_dump_json())
        return
    _show_plan(opt_plan)
    if out:
        typer.echo(f"Preview these exact steps: iphone-opt apply --plan {shlex.quote(str(out))}")


def _show_plan(opt_plan: OptimizationPlan) -> None:
    console.print(Panel(Text(opt_plan.ascii_preview), title="Proposed Optimized Page 1"))
    console.print(
        f"[bold green]One tap away:[/bold green] {opt_plan.one_tap(opt_plan.target_layout)}% of the times you opened an app from its icon or a search."
    )
    if opt_plan.dock_rationale:
        console.print("[bold]Dock rationale:[/bold] " + " | ".join(opt_plan.dock_rationale))
    if opt_plan.focus_mode_hints:
        for h in opt_plan.focus_mode_hints:
            console.print(f"[cyan]Focus hint:[/cyan] {h}")
    if opt_plan.kept_hidden_apps:
        console.print("[bold]Kept in App Library:[/bold] " + ", ".join(opt_plan.kept_hidden_apps))


@command
def apply(
    plan_file: Optional[Path] = typer.Option(None, "--plan", "-p", help="Path to saved plan JSON (generates fresh if omitted)"),
    days: int = typer.Option(30, "--days", "-d", min=1, help="Lookback window when generating plan on the fly"),
    mode: ExecutionMode = typer.Option(ExecutionMode.AUTO, "--mode", "-m", help="Transport mode: auto|hybrid|mirror|lockdown"),
    exclude_dock: list[str] = typer.Option([], "--exclude-dock", help="Bundle IDs to keep out of the Dock"),
    keep_hidden: list[str] = typer.Option([], "--keep-hidden", help="Bundle IDs to move to App Library"),
    allow: list[str] = typer.Option([], "--allow", help="Bundle IDs to allow on the Home Screen, such as social apps hidden by default"),
    smart_stacks: int = typer.Option(0, "--smart-stacks", min=0, max=2, help="New 2x2 widget stacks to leave room for. You add them by hand."),
    keep_pages: bool = typer.Option(False, "--keep-pages", help="Keep your other pages. By default, apps that do not earn a place on one or two pages move to App Library"),
    confirm: bool = typer.Option(False, "--confirm", help="Execute live on device (default is safe dry-run)"),
) -> None:
    """Apply an OptimizationPlan using auto-negotiated Hybrid / Mirroring / Lockdown execution."""
    if plan_file:
        if exclude_dock or keep_hidden or allow or days != 30 or smart_stacks or keep_pages:
            raise ValueError("Use planning options with `iphone-opt plan`, not with a saved --plan.")
        opt_plan = OptimizationPlan.model_validate_json(plan_file.read_text())
    else:
        _, opt_plan = build_optimization_plan(days, exclude_dock, keep_hidden, smart_stacks, allow_on_home=allow, keep_pages=keep_pages)

    transport_plan, record = asyncio.run(run_apply(opt_plan, mode=mode, dry_run=not confirm))
    console.print(f"[bold]Transport:[/bold] {transport_plan.selected_mode.value} — {transport_plan.rationale}")
    if confirm:
        console.print(f"[bold]Run ID:[/bold] {record.run_id}  |  [bold]Status:[/bold] {record.status.value}")

    table = Table(title="Execution Steps")
    table.add_column("Step")
    table.add_column("Kind")
    table.add_column("Status")
    table.add_column("Description")
    for st in record.steps:
        table.add_row(st.id, st.kind, st.status.value, st.description)
    console.print(table)
    if record.changes:
        typer.echo("Changes on this iPhone:" if confirm else "What would change on this iPhone:")
        for line in record.changes.lines():
            typer.echo(f"  {line}")
    _check_run(record)

    if transport_plan.preview_only:
        console.print("[yellow]Nothing changed. Run `iphone-opt setup` to connect a device, then preview again.[/yellow]")
    elif not confirm:
        console.print("[yellow]Dry-run only — nothing changed on your iPhone. Re-run with --confirm to execute.[/yellow]")
    else:
        _show_pause(record)
    if record.manual_followups:
        console.print("[bold]Manual follow-ups:[/bold]")
        for item in record.manual_followups:
            console.print(f"  • {item}")


def _check_run(record: RunRecord) -> None:
    if record.status == RunStatus.FAILED:
        error = next((step.error for step in record.steps if step.error), "Execution failed")
        raise RuntimeError(f"Run {record.run_id} failed: {error}")


def _show_pause(record: RunRecord) -> None:
    if record.status not in (RunStatus.PAUSED_FOR_HUMAN, RunStatus.INTERRUPTED):
        return
    step = next((s for s in record.steps if s.status.value in ("paused", "interrupted")), None)
    text = f"{record.pause_guidance}\n\nResume: iphone-opt resume {record.run_id}"
    if record.status == RunStatus.PAUSED_FOR_HUMAN and step and step.kind.startswith("mirror_"):
        text += f"\nSkip this step and finish it by hand: iphone-opt resume {record.run_id} --skip"
    console.print(Panel(Text(text), title=f"Paused ({record.pause_reason or 'connection lost'})", border_style="yellow"))


@command
def resume(
    run_id: str = typer.Argument(..., help="Run ID from a paused or interrupted execution"),
    skip: bool = typer.Option(False, "--skip", help="Skip the paused Mirroring step and finish it by hand"),
) -> None:
    """Resume a run from the next incomplete step. Checks the phone first if a write was interrupted."""
    record = asyncio.run(run_resume(run_id, skip=skip))
    console.print(f"[bold]Run {record.run_id}:[/bold] {record.status.value}")
    _check_run(record)
    _show_pause(record)
    if record.status == RunStatus.COMPLETED:
        for item in record.manual_followups:
            typer.echo(item)


@command
def backups() -> None:
    """List saved pre-apply backups."""
    items = HybridExecutor(state_dir=DEFAULT_STATE_DIR).list_backups()
    if not items:
        console.print("No backups saved yet.")
        return
    table = Table(title="Saved Backups")
    table.add_column("Backup ID")
    table.add_column("Type")
    table.add_column("Lockdown Archive")
    table.add_column("Created")
    for b in items:
        note = b.get("error") or ("saved before a restore" if b.get("reason") == "before_restore" else b["mode"])
        table.add_row(b["id"], note, "yes" if b["has_lockdown_archive"] else "no (Mirroring)", b["created_at"])
    console.print(table)


@command
def restore(
    backup_id: str = typer.Argument(..., help="Backup ID from `iphone-opt backups`"),
    confirm: bool = typer.Option(False, "--confirm", help="Replace the current Home Screen with the backup"),
    udid: Optional[str] = typer.Option(None, "--udid", help="Original device ID, only for backups that do not record one"),
) -> None:
    """Preview a saved backup. --confirm saves the current layout, then restores the backup on the original iPhone."""
    res = asyncio.run(run_restore(backup_id, confirm=confirm, udid=udid))
    typer.echo(json.dumps(res, indent=2))


@command
def audit(
    recent_days: int = typer.Option(7, "--recent-days", "-r", min=1, help="Compare last N days vs earlier baseline"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Measure real-world before/after launch friction drift in Biome."""
    report = run_drift_audit(recent_days=recent_days)
    if as_json:
        typer.echo(report.model_dump_json())
        return
    console.print(
        Panel.fit(
            f"Baseline ({report.before_days:.1f}d) -> Recent ({report.after_days:.1f}d)\n"
            f"Daily friction: {report.before_daily_friction} -> {report.after_daily_friction} ({report.friction_delta_pct:+.1f}%)\n"
            f"Home Screen/Widget share: {report.before_homescreen_share}% -> {report.after_homescreen_share}%\n"
            f"App Library/Search share: {report.before_applib_share}% -> {report.after_applib_share}%",
            title="Launch-Friction Drift Audit",
        )
    )
