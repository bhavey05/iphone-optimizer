"""Typer CLI for iphone-optimizer (iphone-opt)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .executor.runner import DEFAULT_STATE_DIR, HybridExecutor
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
    help="Data-driven iPhone Home Screen optimizer (Biome telemetry + Hybrid Wi-Fi/USB Lockdown & Mirroring).",
    no_args_is_help=True,
)
console = Console()


@app.command()
def setup(
    open_settings: bool = typer.Option(False, "--open-settings", help="Open macOS Privacy panes (Full Disk Access, Screen Recording, Accessibility)"),
    client: Optional[str] = typer.Option(None, "--client", "-c", help=f"Print MCP config for client: {', '.join(SUPPORTED_CLIENTS)}"),
    all_clients: bool = typer.Option(False, "--all-clients", help="Print MCP config snippets for all supported AI harnesses"),
) -> None:
    """Guided onboarding: check macOS permissions, open Privacy panes, and print MCP configs for any harness."""
    if open_settings:
        opened = open_privacy_panes()
        console.print(f"[green]Opened macOS System Settings panes:[/green] {', '.join(opened)}")

    if client:
        console.print(Panel(Text(render_mcp_config(client)), title=f"MCP Setup: {client}"))
        return

    if all_clients:
        for name in SUPPORTED_CLIENTS:
            console.print(Panel(Text(render_mcp_config(name)), title=f"MCP Setup: {name}"))
        return

    caps = asyncio.run(probe_capabilities())
    steps = build_setup_checklist(caps)

    table = Table(title="iphone-optimizer Setup Checklist")
    table.add_column("Step")
    table.add_column("Status")
    table.add_column("Detail")
    for st in steps:
        badge = {"ok": "[green]OK[/green]", "action_needed": "[red]ACTION NEEDED[/red]", "optional": "[yellow]OPTIONAL[/yellow]"}[st.status]
        table.add_row(st.title, badge, st.detail)
    console.print(table)

    fixes = [st for st in steps if st.how_to_fix]
    if fixes:
        console.print("\n[bold]Next steps to finish setup:[/bold]")
        for i, st in enumerate(fixes, 1):
            console.print(f"  {i}. [bold]{st.title}:[/bold] {st.how_to_fix}")
    else:
        console.print("\n[bold green]All setup checks passed![/bold green]")

    console.print(
        "\n[dim]Tip: run `iphone-opt setup --open-settings` to jump to macOS Privacy toggles, "
        "or `iphone-opt setup --client <claude-code|claude-desktop|codex|cursor|windsurf|devin|vscode|generic>` "
        "for copy-paste MCP config.[/dim]"
    )


@app.command()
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
        console.print_json(json.dumps({"capabilities": caps.model_dump(), "auto_mode": selected, "rationale": rationale}))
        return

    table = Table(title="iphone-optimizer Doctor")
    table.add_column("Subsystem")
    table.add_column("Status")
    table.add_column("Detail")
    table.add_row(
        "Biome App.InFocus",
        "[green]OK[/green]" if caps.biome_available else "[red]MISSING[/red]",
        caps.biome_device_id or "Enable Share Across Devices + Full Disk Access",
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
        caps.mirror.summary,
    )
    table.add_row(
        "Auto Transport",
        f"[bold cyan]{selected or 'NONE'}[/bold cyan]",
        rationale,
    )
    console.print(table)


@app.command()
def analyze(
    days: int = typer.Option(30, "--days", "-d", help="Lookback window in days"),
    top: int = typer.Option(15, "--top", "-n", help="Number of top apps to display"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Analyze synced iPhone Biome App.InFocus telemetry for launch-surface friction and widget candidates."""
    summary = analyze_biome(days=days)
    if as_json:
        console.print_json(summary.model_dump_json())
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


@app.command()
def plan(
    days: int = typer.Option(30, "--days", "-d", help="Lookback window in days"),
    exclude_dock: list[str] = typer.Option([], "--exclude-dock", help="Bundle IDs to keep out of the Dock"),
    keep_hidden: list[str] = typer.Option([], "--keep-hidden", help="Extra bundle IDs to keep in App Library"),
    smart_stacks: int = typer.Option(2, "--smart-stacks", help="Number of 2x2 Smart Stacks at top of Page 1"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Write plan JSON to file"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Generate a data-driven Home Screen OptimizationPlan with ASCII preview and savings estimate."""
    _, opt_plan = build_optimization_plan(
        days=days,
        exclude_from_dock=exclude_dock,
        keep_in_library=keep_hidden,
        smart_stacks=smart_stacks,
    )
    if out:
        out.write_text(opt_plan.model_dump_json(indent=2))
    if as_json:
        console.print_json(opt_plan.model_dump_json())
        return

    console.print(Panel(Text(opt_plan.ascii_preview), title="Proposed Optimized Page 1"))
    console.print(
        f"[bold green]Estimated impact:[/bold green] "
        f"~{opt_plan.estimated_monthly_trips_saved:,} fewer App Library/Search trips/month "
        f"({opt_plan.estimated_daily_high_friction_saved}/day), "
        f"daily friction {opt_plan.current_daily_friction} -> {opt_plan.estimated_daily_friction_after} "
        f"([bold]-{opt_plan.estimated_friction_reduction_pct}%[/bold])."
    )
    if opt_plan.dock_rationale:
        console.print("[bold]Dock rationale:[/bold] " + " | ".join(opt_plan.dock_rationale))
    if opt_plan.focus_mode_hints:
        for h in opt_plan.focus_mode_hints:
            console.print(f"[cyan]Focus hint:[/cyan] {h}")
    if out:
        console.print(f"[dim]Plan saved to {out}[/dim]")


@app.command()
def apply(
    plan_file: Optional[Path] = typer.Option(None, "--plan", "-p", help="Path to saved plan JSON (generates fresh if omitted)"),
    days: int = typer.Option(30, "--days", "-d", help="Lookback window when generating plan on the fly"),
    mode: ExecutionMode = typer.Option(ExecutionMode.AUTO, "--mode", "-m", help="Transport mode: auto|hybrid|mirror|lockdown"),
    exclude_dock: list[str] = typer.Option([], "--exclude-dock", help="Bundle IDs to keep out of the Dock"),
    confirm: bool = typer.Option(False, "--confirm", help="Execute live on device (default is safe dry-run)"),
) -> None:
    """Apply an OptimizationPlan using auto-negotiated Hybrid / Mirroring / Lockdown execution."""
    if plan_file:
        opt_plan = OptimizationPlan.model_validate_json(plan_file.read_text())
    else:
        _, opt_plan = build_optimization_plan(days=days, exclude_from_dock=exclude_dock)

    transport_plan, record = asyncio.run(run_apply(opt_plan, mode=mode, dry_run=not confirm))
    console.print(f"[bold]Transport:[/bold] {transport_plan.selected_mode.value} — {transport_plan.rationale}")
    console.print(f"[bold]Run ID:[/bold] {record.run_id}  |  [bold]Status:[/bold] {record.status.value}")

    table = Table(title="Execution Steps")
    table.add_column("Step")
    table.add_column("Kind")
    table.add_column("Status")
    table.add_column("Description")
    for st in record.steps:
        table.add_row(st.id, st.kind, st.status.value, st.description)
    console.print(table)

    if not confirm:
        console.print("[yellow]Dry-run only — nothing changed on your iPhone. Re-run with --confirm to execute.[/yellow]")
    elif record.status.value == "paused_for_human":
        console.print(
            Panel(
                f"{record.pause_guidance}\n\nResume cleanly with:\n[bold]iphone-opt resume {record.run_id}[/bold]",
                title=f"Paused ({record.pause_reason})",
                border_style="yellow",
            )
        )
    if record.manual_followups:
        console.print("[bold]Optional manual follow-ups:[/bold]")
        for item in record.manual_followups:
            console.print(f"  • {item}")


@app.command()
def resume(run_id: str = typer.Argument(..., help="Run ID from a paused execution")) -> None:
    """Resume a paused run from the exact next incomplete checkpointed step."""
    record = asyncio.run(run_resume(run_id))
    console.print(f"[bold]Run {record.run_id}:[/bold] {record.status.value}")
    if record.status.value == "paused_for_human":
        console.print(f"[yellow]{record.pause_guidance}[/yellow]")


@app.command()
def backups() -> None:
    """List saved pre-apply backups."""
    items = HybridExecutor(state_dir=DEFAULT_STATE_DIR).list_backups()
    if not items:
        console.print("No backups saved yet.")
        return
    table = Table(title="Saved Backups")
    table.add_column("Backup ID")
    table.add_column("Mode")
    table.add_column("Lockdown Archive")
    table.add_column("Created")
    for b in items:
        table.add_row(b["id"], b["mode"], "yes" if b["has_lockdown_archive"] else "no (Mirroring)", b["created_at"])
    console.print(table)


@app.command()
def restore(backup_id: str = typer.Argument(..., help="Backup ID from `iphone-opt backups`")) -> None:
    """Restore a saved Home Screen backup."""
    res = asyncio.run(run_restore(backup_id))
    console.print_json(json.dumps(res, indent=2))


@app.command()
def audit(
    recent_days: int = typer.Option(7, "--recent-days", "-r", help="Compare last N days vs earlier baseline"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Measure real-world before/after launch friction drift in Biome."""
    report = run_drift_audit(recent_days=recent_days)
    if as_json:
        console.print_json(report.model_dump_json())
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
