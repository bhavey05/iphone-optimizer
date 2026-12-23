"""Data-driven Home Screen layout optimizer based on Biome launch-surface friction."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field

from ..model.layout import (
    NEVER_ON_HOME_SCREEN,
    AppItem,
    FolderItem,
    GridItem,
    LayoutState,
    SmartStackSpec,
    WidgetSize,
    can_place,
    pin_apps,
    placed_bundle_ids,
)
from ..telemetry.biome import BiomeSummary, LaunchSurface

DEFAULT_DISTRACTION_BUNDLES: set[str] = {
    "com.reddit.Reddit",
    "co.hinge.mobile.ios",
    "com.burbn.instagram",
    "com.zhiliaoapp.musically",
    "com.atebits.Tweetie2",
    "com.toyopagroup.picaboo",
    "com.facebook.Facebook",
}

FOLDER_RULES: dict[str, set[str]] = {
    "AI": {
        "com.anthropic.claude",
        "com.google.Gemini",
        "com.openai.chat",
        "ai.perplexity.app",
    },
    "Food & Pay": {
        "com.ubercab.UberEats",
        "doordash.DoorDashConsumer",
        "com.doordash.driver",
        "net.kortina.labs.Venmo",
        "com.chase",
        "com.capitalone.enterprisesdk",
        "com.americanexpress.amex",
        "com.squareup.cash",
    },
    "Utils": {
        "com.apple.Preferences",
        "com.apple.findmy",
        "com.whoop.ios",
        "com.amazon.Amazon",
        "com.teslamotors.TeslaApp",
        "com.apple.Passbook",
    },
}

WIDGET_CAPABLE_BUNDLES: dict[str, str] = {
    "com.whoop.ios": "WHOOP",
    "com.apple.weather": "Weather",
    "com.apple.mobiletimer": "Clock",
    "com.apple.reminders": "Reminders",
    "com.google.calendar": "Google Calendar",
    "com.apple.mobilecal": "Calendar",
    "com.google.Gmail": "Gmail",
    "com.lyft.bike": "Bay Wheels",
    "com.motivateco.baywheels": "Bay Wheels",
}


class OptimizerConfig(BaseModel):
    dock_size: int = 4
    smart_stacks: int = Field(default=2, ge=0, le=2)
    keep_in_library: set[str] = Field(default_factory=lambda: set(DEFAULT_DISTRACTION_BUNDLES))
    exclude_from_dock: set[str] = Field(default_factory=set)
    pin_in_dock: list[str] = Field(default_factory=list)
    preserve_original_page_hidden: bool = True
    max_folders: int = 3
    include_focus_recommendations: bool = True


class OptimizationPlan(BaseModel):
    device_id: str
    target_layout: LayoutState
    current_daily_friction: float
    estimated_daily_friction_after: float
    estimated_daily_high_friction_saved: float
    estimated_monthly_trips_saved: int
    estimated_friction_reduction_pct: float
    dock_rationale: list[str] = Field(default_factory=list)
    smart_stack_rationale: list[str] = Field(default_factory=list)
    kept_hidden_apps: list[str] = Field(default_factory=list)
    focus_mode_hints: list[str] = Field(default_factory=list)
    ascii_preview: str = ""


class OptimizerEngine:
    """Computes an optimal 1-page + Smart Stack + Dock layout from Biome metrics."""

    def __init__(self, config: OptimizerConfig | None = None):
        self.config = config or OptimizerConfig()

    def build_plan(
        self,
        summary: BiomeSummary,
        current_layout: LayoutState | None = None,
    ) -> OptimizationPlan:
        metrics_by_id = {a.bundle_id: a for a in summary.apps}
        eligible = [
            a for a in summary.apps
            if a.bundle_id not in self.config.keep_in_library | NEVER_ON_HOME_SCREEN and a.opens >= 3
        ]

        # 1. Pick Dock (4 highest manual-launch + co-usage core loop apps)
        co_usage_bonus: dict[str, float] = defaultdict(float)
        for pair in summary.transitions[:15]:
            co_usage_bonus[pair.source] += pair.count * 0.6
            co_usage_bonus[pair.target] += pair.count * 0.6

        dock_candidates = [
            a for a in eligible if a.bundle_id not in self.config.exclude_from_dock
        ]
        dock_candidates.sort(
            key=lambda a: (a.manual_opens * 1.2 + a.high_friction_opens * 1.5 + co_usage_bonus[a.bundle_id]),
            reverse=True,
        )

        dock_ids: list[str] = []
        for bid in self.config.pin_in_dock:
            if len(dock_ids) < self.config.dock_size and bid not in dock_ids:
                dock_ids.append(bid)
        for a in dock_candidates:
            if len(dock_ids) >= self.config.dock_size:
                break
            if a.bundle_id not in dock_ids:
                dock_ids.append(a.bundle_id)

        dock_items = [
            AppItem(
                bundle_id=bid,
                display_name=metrics_by_id[bid].display_name if bid in metrics_by_id else bid,
            )
            for bid in dock_ids
        ]
        dock_set = set(dock_ids)

        # 2. Pick Smart Stacks (up to 2 small 2x2 stacks = 8 cells at top of Page 1)
        smart_stacks = self._build_smart_stacks(summary)
        # A single small stack still occupies two rows in the four-column grid.
        widget_slots = 8 if smart_stacks else 0
        remaining_page1_slots = max(24 - widget_slots, 0)

        # 3. Build semantic folders for long-tail searched/grouped apps
        folders: list[FolderItem] = []
        foldered_ids: set[str] = set()
        for folder_name, rule_bundles in FOLDER_RULES.items():
            if len(folders) >= self.config.max_folders:
                break
            members = [
                a for a in eligible
                if a.bundle_id in rule_bundles and a.bundle_id not in dock_set
            ]
            members.sort(key=lambda a: (a.friction_score, a.opens), reverse=True)
            if len(members) >= 2:
                app_items = [AppItem(bundle_id=m.bundle_id, display_name=m.display_name) for m in members[:9]]
                folders.append(FolderItem(display_name=folder_name, pages=[app_items]))
                foldered_ids.update(m.bundle_id for m in members[:9])

        # 4. Fill remaining direct Page 1 slots with top high-friction / frequent apps
        direct_budget = max(remaining_page1_slots - len(folders), 0)
        direct_candidates = [
            a for a in eligible
            if a.bundle_id not in dock_set and a.bundle_id not in foldered_ids
        ]
        direct_candidates.sort(
            key=lambda a: (a.high_friction_opens * 2.0 + a.search_opens * 2.5 + a.opens),
            reverse=True,
        )
        direct_apps = [
            AppItem(bundle_id=a.bundle_id, display_name=a.display_name)
            for a in direct_candidates[:direct_budget]
        ]

        page1_items: list[GridItem] = [*direct_apps, *folders]

        # Reserve cells 0..(widget_slots-1) as explicit fixedLocations grid pins for USB setIconState
        # so the Mirroring pass drops Smart Stacks straight into the open top 2 rows!
        page1_pins = pin_apps(page1_items, widget_slots)

        pages: list[list[GridItem]] = [page1_items]
        pins: list[dict[str, int]] = [page1_pins] if page1_pins else []
        hidden_pages: list[int] = []

        # Preserve original Page 1 as a hidden trailing page for instant revert if provided
        if current_layout and current_layout.pages and self.config.preserve_original_page_hidden:
            placed_p1 = set(dock_set) | {a.bundle_id for a in direct_apps} | foldered_ids
            # Keep original page's existing widgets intact on hidden Page 2 for zero-loss rollback
            preserved = [
                item for item in current_layout.pages[0]
                if item.kind == "widget" or (item.kind == "app" and item.bundle_id not in placed_p1)
            ]
            if preserved:
                pages.append(preserved)
                pins.append({})
                hidden_pages.append(1)

        # Everything else stays cleanly in App Library ('ignored')
        target = LayoutState(
            dock=dock_items,
            pages=pages,
            pins=pins,
            hidden_pages=hidden_pages,
            smart_stacks_to_create=smart_stacks,
        )
        placed_now = placed_bundle_ids(target)
        target.app_library = [
            AppItem(bundle_id=a.bundle_id, display_name=a.display_name)
            for a in summary.apps
            if a.bundle_id not in placed_now
        ]

        # 5. Estimate friction savings (high-friction App Library/Search launches -> 1-tap Home/Dock!)
        days = max(summary.days, 0.1)
        direct_and_dock = dock_set | {a.bundle_id for a in direct_apps}
        saved_high_friction_total = 0.0
        saved_cost_total = 0.0
        for a in summary.apps:
            if a.bundle_id in direct_and_dock:
                saved_high_friction_total += a.high_friction_opens
                # App Library/Search cost (~3.5-5.0) drops to Home/Dock (1.0)
                saved_cost_total += (
                    a.surface_counts.get(LaunchSurface.APP_LIBRARY_CATEGORY.value, 0) * 2.5
                    + a.surface_counts.get(LaunchSurface.APP_LIBRARY_SEARCH.value, 0) * 4.0
                    + a.surface_counts.get(LaunchSurface.SPOTLIGHT.value, 0) * 3.0
                    + a.surface_counts.get(LaunchSurface.APP_LIBRARY_SUGGESTED.value, 0) * 1.5
                    + a.surface_counts.get(LaunchSurface.APP_LIBRARY_RECENTS.value, 0) * 1.5
                )
            elif a.bundle_id in foldered_ids:
                saved_high_friction_total += a.high_friction_opens * 0.75
                saved_cost_total += a.high_friction_opens * 1.5

        daily_saved_trips = round(saved_high_friction_total / days, 1)
        monthly_saved_trips = int(round(daily_saved_trips * 30.0))
        daily_cost_after = round(max(summary.daily_friction_cost - (saved_cost_total / days), 0.0), 1)
        reduction_pct = (
            round(100.0 * (summary.daily_friction_cost - daily_cost_after) / summary.daily_friction_cost, 1)
            if summary.daily_friction_cost > 0
            else 0.0
        )

        dock_rationale = [
            f"{metrics_by_id[b].display_name}: {metrics_by_id[b].opens} opens "
            f"({metrics_by_id[b].high_friction_opens} via App Library/Search)"
            for b in dock_ids
            if b in metrics_by_id
        ]
        stack_rationale = [
            f"{s.slot_name}: {' + '.join(s.widgets)}" for s in smart_stacks
        ]
        kept_hidden = [
            f"{a.display_name} ({a.opens} opens, med {a.median_duration_s}s)"
            for a in summary.apps
            if a.bundle_id in self.config.keep_in_library
        ]
        focus_hints = self._focus_hints(summary) if self.config.include_focus_recommendations else []

        plan = OptimizationPlan(
            device_id=summary.device_id,
            target_layout=target,
            current_daily_friction=summary.daily_friction_cost,
            estimated_daily_friction_after=daily_cost_after,
            estimated_daily_high_friction_saved=daily_saved_trips,
            estimated_monthly_trips_saved=monthly_saved_trips,
            estimated_friction_reduction_pct=reduction_pct,
            dock_rationale=dock_rationale,
            smart_stack_rationale=stack_rationale,
            kept_hidden_apps=kept_hidden,
            focus_mode_hints=focus_hints,
        )
        plan.ascii_preview = render_ascii_layout(target)
        return plan

    def _build_smart_stacks(self, summary: BiomeSummary) -> list[SmartStackSpec]:
        if self.config.smart_stacks <= 0:
            return []
        ranked = list(dict.fromkeys(
            WIDGET_CAPABLE_BUNDLES[a.bundle_id] for a in summary.widget_candidates
            if a.bundle_id in WIDGET_CAPABLE_BUNDLES and a.bundle_id not in self.config.keep_in_library
        ))
        if self.config.smart_stacks == 1:
            groups = [ranked[:3]]
        else:
            planning = {"Google Calendar", "Reminders", "Calendar", "Gmail"}
            groups = [[w for w in ranked if w in planning][:2], [w for w in ranked if w not in planning][:3]]
        return [
            SmartStackSpec(slot_name=slot, size=WidgetSize.SMALL, widgets=widgets)
            for slot, widgets in zip(("top_left", "top_right"), filter(None, groups))
        ]

    def _focus_hints(self, summary: BiomeSummary) -> list[str]:
        weekday_heavy = [
            a for a in summary.apps if a.opens >= 15 and a.weekday_skew >= 2.0
        ][:3]
        weekend_heavy = [
            a for a in summary.apps if a.opens >= 10 and a.weekday_skew <= 0.5
        ][:3]
        hints: list[str] = []
        if weekday_heavy:
            names = ", ".join(f"{a.display_name} ({a.weekday_skew}x)" for a in weekday_heavy)
            hints.append(f"Work Focus candidates (weekday-skewed): {names}")
        if weekend_heavy:
            names = ", ".join(
                f"{a.display_name} ({round(1.0 / max(a.weekday_skew, 0.05), 1)}x)"
                for a in weekend_heavy
            )
            hints.append(f"Weekend Focus candidates (weekend-skewed): {names}")
        return hints


def fit_to_device(plan: OptimizationPlan, installed_apps: dict[str, dict[str, Any]]) -> tuple[OptimizationPlan, list[str]]:
    """Drop apps this iPhone cannot place, use its own app names, and report what was dropped.

    Screen Time keeps apps that were since deleted, so a plan can name apps that no longer exist.
    """
    dropped: list[str] = []

    def keep(apps: list[AppItem]) -> list[AppItem]:
        out = []
        for app in apps:
            if can_place(app.bundle_id, installed_apps):
                name = installed_apps[app.bundle_id].get("CFBundleDisplayName") or app.display_name
                out.append(app.model_copy(update={"display_name": str(name)}))
            else:
                dropped.append(app.display_name or app.bundle_id)
        return out

    def fit(row: list[GridItem]) -> list[GridItem]:
        out: list[GridItem] = []
        for item in row:
            if isinstance(item, AppItem):
                out += keep([item])
            elif isinstance(item, FolderItem):
                pages = [page for page in map(keep, item.pages) if page]
                members = [app for page in pages for app in page]
                out += [item.model_copy(update={"pages": pages})] if len(members) > 1 else members
            else:
                out.append(item)
        return out

    layout = plan.target_layout
    installed_widgets = {name for bid, name in WIDGET_CAPABLE_BUNDLES.items() if bid in installed_apps}
    known_widgets = set(WIDGET_CAPABLE_BUNDLES.values())
    stacks = []
    for stack in layout.smart_stacks_to_create:
        widgets = [w for w in stack.widgets if w in installed_widgets or w not in known_widgets]
        if widgets:
            stacks.append(stack.model_copy(update={"widgets": widgets}))
    pages = [fit(page) for page in layout.pages]
    pins = [pin_apps(pages[0], 8 if stacks else 0), *layout.pins[1:]] if layout.pins and pages else layout.pins
    target = layout.model_copy(update={
        "dock": fit(layout.dock), "pages": pages, "pins": pins, "smart_stacks_to_create": stacks,
        "app_library": [app for app in layout.app_library if can_place(app.bundle_id, installed_apps)],
    })
    return plan.model_copy(update={"target_layout": target, "ascii_preview": render_ascii_layout(target)}), dropped


def render_ascii_layout(layout: LayoutState) -> str:
    """Render Page 1 (Smart Stacks + 4-col grid + Dock) as a compact terminal ASCII diagram."""
    lines: list[str] = []
    stacks = layout.smart_stacks_to_create
    if stacks:
        left = stacks[0] if len(stacks) >= 1 else None
        right = stacks[1] if len(stacks) >= 2 else None
        l_title = f"STACK 1 ({left.size.value})" if left else "OPEN (2x2)"
        r_title = f"STACK 2 ({right.size.value})" if right else "OPEN (2x2)"
        lines.append("┌────────────────────────┐  ┌────────────────────────┐")
        lines.append(f"│ {l_title:<22} │  │ {r_title:<22} │")
        max_w = max(len(left.widgets) if left else 0, len(right.widgets) if right else 0, 1)
        for i in range(max_w):
            lw = f"• {left.widgets[i]}" if left and i < len(left.widgets) else ""
            rw = f"• {right.widgets[i]}" if right and i < len(right.widgets) else ""
            lines.append(f"│ {lw[:22]:<22} │  │ {rw[:22]:<22} │")
        lines.append("└────────────────────────┘  └────────────────────────┘")
        lines.append("")

    page1 = layout.pages[0] if layout.pages else []
    cells: list[str] = []
    for item in page1:
        if isinstance(item, AppItem):
            cells.append(f"[{item.display_name[:11]}]")
        elif isinstance(item, FolderItem):
            cells.append(f"[/{item.display_name[:10]}]")
        else:
            cells.append(f"<{item.display_name[:11]}>")

    for r in range(0, len(cells), 4):
        row = cells[r : r + 4]
        lines.append(" ".join(f"{c:<13}" for c in row).rstrip())

    lines.append("")
    lines.append("═" * 54)
    dock_cells = [f"[{d.display_name[:11]}]" for d in layout.dock]
    lines.append(" DOCK: " + " ".join(f"{c:<11}" for c in dock_cells).rstrip())
    lines.append("═" * 54)

    if layout.hidden_pages:
        lines.append(f" Hidden pages (preserved for revert): {[p + 1 for p in layout.hidden_pages]}")
    return "\n".join(lines)
