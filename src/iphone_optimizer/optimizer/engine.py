"""Data-driven Home Screen layout optimizer based on Biome launch-surface friction."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, Field

from ..model.layout import (
    MAX_PAGES,
    NEVER_ON_HOME_SCREEN,
    AppItem,
    FolderItem,
    GridItem,
    LayoutState,
    SmartStackSpec,
    WidgetItem,
    WidgetSize,
    app_icons,
    app_name,
    can_place,
    fingerprint,
    pin_apps,
    placed_bundle_ids,
)
from ..telemetry.biome import BiomeSummary, friendly_name, is_system_screen

PAGE_CELLS = 24
MIN_APP_CELLS = 8
# A second page has to add more than this share of the app opens.
SECOND_PAGE_SHARE = 0.05
# With less history, too many apps look unused to clear the other pages.
MIN_DAYS_TO_CLEAR_PAGES = 14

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
    smart_stacks: int = Field(default=0, ge=0, le=2)
    keep_in_library: set[str] = Field(default_factory=lambda: set(DEFAULT_DISTRACTION_BUNDLES))
    exclude_from_dock: set[str] = Field(default_factory=set)
    pin_in_dock: list[str] = Field(default_factory=list)
    pin_on_page: set[str] = Field(default_factory=set)
    preserve_original_page_hidden: bool = True
    max_folders: int = 3
    keep_pages: bool = False
    include_focus_recommendations: bool = True


class OptimizationPlan(BaseModel):
    device_id: str
    target_layout: LayoutState
    # Opens from an icon or a search, and how many of them were searches, for each app.
    launches: dict[str, int] = Field(default_factory=dict)
    searches: dict[str, int] = Field(default_factory=dict)
    dock_rationale: list[str] = Field(default_factory=list)
    smart_stack_rationale: list[str] = Field(default_factory=list)
    kept_hidden_apps: list[str] = Field(default_factory=list)
    focus_mode_hints: list[str] = Field(default_factory=list)
    ascii_preview: str = ""
    # Apps the user put on Page 1.
    pinned: list[str] = Field(default_factory=list)
    # Every app that may be placed, the most used first.
    ranking: list[AppItem] = Field(default_factory=list)
    # Keep the pages that are on the phone. Otherwise apps that do not fit on one page, or two if that helps, go to App Library.
    keep_pages: bool = False
    page_rationale: str = ""
    # Widgets the user switched on or off for Page 1, by identifier. The others stay where they are.
    widget_choices: dict[str, bool] = Field(default_factory=dict)
    # Apps the user sent to App Library. All other apps stay on the Home Screen.
    to_library: list[str] = Field(default_factory=list)
    # The phone layout this plan was fitted to. If the phone no longer matches it, the plan needs a new review.
    fitted_to: str | None = None

    def worth(self, item: AppItem | FolderItem) -> float:
        """How much a spot on Page 1 is used. A search counts twice, because it also takes typing. A folder takes a second tap, so it counts half."""
        if isinstance(item, FolderItem):
            return sum(map(self.worth, item.all_apps)) / 2
        return self.launches.get(item.bundle_id, 0) + self.searches.get(item.bundle_id, 0)

    def one_tap(self, layout: LayoutState) -> int:
        """Percent of the opens that were for an app in the Dock or on Page 1 of a layout."""
        near = {item.bundle_id for row in [layout.dock, *layout.pages[:1]] for item in row if isinstance(item, AppItem)}
        return self.percent(near)

    def percent(self, bundle_ids: Iterable[str]) -> int:
        return round(100 * sum(self.launches.get(bid, 0) for bid in bundle_ids) / max(sum(self.launches.values()), 1))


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
            if a.bundle_id not in self.config.keep_in_library | NEVER_ON_HOME_SCREEN and not is_system_screen(a.bundle_id)
            and (a.opens >= 3 or a.bundle_id in self.config.pin_on_page)
        ]

        launches = {
            a.bundle_id: a.launches for a in summary.apps
            if a.launches and a.bundle_id not in NEVER_ON_HOME_SCREEN and not is_system_screen(a.bundle_id)
        }
        plan = OptimizationPlan(
            device_id=summary.device_id, target_layout=LayoutState(), launches=launches,
            searches={a.bundle_id: a.search_opens for a in summary.apps if a.search_opens and a.bundle_id in launches},
            pinned=sorted(self.config.pin_on_page), keep_pages=self.config.keep_pages,
        )
        if not plan.keep_pages and summary.days < MIN_DAYS_TO_CLEAR_PAGES:
            plan.keep_pages = True
            plan.page_rationale = f"Your other pages stay, because there is less than {MIN_DAYS_TO_CLEAR_PAGES} days of app history to choose from."

        # 1. The Dock is one tap away on every page, so it gets the apps that are used the most.
        ranked = sorted(
            eligible, key=lambda a: (a.bundle_id in self.config.pin_on_page, plan.worth(AppItem(bundle_id=a.bundle_id)), a.opens), reverse=True,
        )
        dock_candidates = [a for a in ranked if a.bundle_id not in self.config.exclude_from_dock | self.config.pin_on_page]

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
                display_name=metrics_by_id[bid].display_name if bid in metrics_by_id else friendly_name(bid),
            )
            for bid in dock_ids
        ]
        dock_set = set(dock_ids)

        # 2. Pick Smart Stacks (up to 2 small 2x2 stacks = 8 cells at top of Page 1)
        smart_stacks = self._build_smart_stacks(summary)
        # A single small stack still occupies two rows in the four-column grid.
        widget_slots = 8 if smart_stacks else 0
        remaining_page1_slots = max(24 - widget_slots, 0)

        # 3. Fill Page 1 with the most used apps. A folder of the others gets a spot only if it is used more than the app there.
        others = [AppItem(bundle_id=a.bundle_id, display_name=a.display_name) for a in ranked if a.bundle_id not in dock_set]
        direct_apps, left_over = others[:remaining_page1_slots], others[remaining_page1_slots:]
        folders: list[FolderItem] = []
        for folder_name, rule_bundles in FOLDER_RULES.items():
            members = [item for item in left_over if item.bundle_id in rule_bundles][:9]
            folder = FolderItem(display_name=folder_name, pages=[members])
            if (
                len(members) > 1 and direct_apps and len(folders) < self.config.max_folders
                and direct_apps[-1].bundle_id not in self.config.pin_on_page and plan.worth(folder) > plan.worth(direct_apps[-1])
            ):
                direct_apps.pop()
                folders.append(folder)

        page1_items: list[GridItem] = [*direct_apps, *folders]

        # Reserve cells 0..(widget_slots-1) as explicit fixedLocations grid pins for USB setIconState
        # so the Mirroring pass drops Smart Stacks straight into the open top 2 rows!
        page1_pins = pin_apps(page1_items, widget_slots)

        pages: list[list[GridItem]] = [page1_items]
        pins: list[dict[str, int]] = [page1_pins] if page1_pins else []
        hidden_pages: list[int] = []

        # Preserve original Page 1 as a hidden trailing page for instant revert if provided
        if current_layout and current_layout.pages and self.config.preserve_original_page_hidden:
            placed_p1 = dock_set | {app.bundle_id for item in page1_items for app in (item.all_apps if isinstance(item, FolderItem) else [item])}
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

        dock_rationale = [
            f"{metrics_by_id[b].display_name}: {metrics_by_id[b].launches} opens from an icon or search, {metrics_by_id[b].search_opens} of them searches"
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

        plan = plan.model_copy(update={
            "target_layout": target, "ranking": [AppItem(bundle_id=a.bundle_id, display_name=a.display_name) for a in ranked],
            "dock_rationale": dock_rationale, "smart_stack_rationale": stack_rationale,
            "kept_hidden_apps": kept_hidden, "focus_mode_hints": focus_hints,
        })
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
                out.append(app.model_copy(update={"display_name": app_name(installed_apps[app.bundle_id], app.display_name)}))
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
    return plan.model_copy(update={
        "target_layout": target, "ascii_preview": render_ascii_layout(target),
        "ranking": [
            app.model_copy(update={"display_name": app_name(installed_apps[app.bundle_id], app.display_name)})
            for app in plan.ranking if can_place(app.bundle_id, installed_apps)
        ],
        "launches": {bid: count for bid, count in plan.launches.items() if can_place(bid, installed_apps)},
        "searches": {bid: count for bid, count in plan.searches.items() if can_place(bid, installed_apps)},
    }), dropped


def cells(row: list[GridItem]) -> int:
    return sum(item.size.slot_cost if isinstance(item, WidgetItem) else 1 for item in row)


def merge_with_phone(plan: OptimizationPlan, before: LayoutState) -> OptimizationPlan:
    """Lay the plan's Dock and Page 1 over the phone's own layout.

    Page 1 widgets stay on top, unless the user chose others. With keep_pages, the rest of the Home Screen stays, and what no longer
    fits goes to Page 2. Otherwise only the apps worth a page stay, and the others go to App Library. Plans are saved and sent as JSON,
    so they only name each item. preserve_items adds the phone's own data when writing.
    """
    layout = plan.target_layout
    icons: dict[str, AppItem] = {}
    for icon in app_icons(before):
        # iOS turns a second icon into the main one if it is the only one left, so without the other pages only main icons are used.
        if plan.keep_pages or not icon.item_id:
            icons.setdefault(icon.bundle_id, icon.model_copy(update={"raw": None}))
    used: set[str] = set()

    def planned(row: list[Any]) -> list[Any]:
        """Use the icon that is already on the phone. If an app has several, use the first one."""
        out = []
        for item in row:
            if isinstance(item, FolderItem):
                out.append(item.model_copy(update={"pages": [planned(page) for page in item.pages]}))
            elif isinstance(item, AppItem):
                out.append(icons.get(item.bundle_id, item))
                used.add(out[-1].key)
        return out

    def rest(row: list[Any]) -> list[Any]:
        out = []
        for item in row:
            if isinstance(item, FolderItem):
                pages = [page for page in map(rest, item.pages) if page]
                if sum(map(len, pages)) == 1 < len(item.all_apps):
                    out += pages[0]  # Do not leave a folder with one app in it.
                elif pages:
                    out.append(item.model_copy(update={"pages": pages, "raw": None}))
            elif isinstance(item, WidgetItem):
                if not any(item is widget for widget in kept):
                    out.append(item.model_copy(update={"raw": None}))
            elif item.key not in used and item.bundle_id not in plan.to_library:  # All its icons leave, or iOS keeps one.
                out.append(item.model_copy(update={"raw": None}))
        return out

    kept: list[GridItem] = []
    for number, page in enumerate(before.pages):
        for item in page:
            if (
                isinstance(item, WidgetItem) and cells([*kept, item]) <= PAGE_CELLS - MIN_APP_CELLS
                and plan.widget_choices.get(item.unique_identifier or "", number == 0)
            ):
                kept.append(item)
    taken = cells(kept)
    stacks = layout.smart_stacks_to_create
    if kept:
        # Only a single small widget, at the top left, leaves reserved space.
        stacks = [stack.model_copy(update={"slot_name": "top_right"}) for stack in stacks[:max(8 - taken, 0) // 4]]
    # The least used leave Page 1 first, and what the user put there leaves last.
    wanted = layout.pages[0] if layout.pages else []
    room = PAGE_CELLS - max(taken, 8 if stacks else 0)
    leaving = sorted(
        reversed(wanted), key=lambda item: (isinstance(item, AppItem) and item.bundle_id in plan.pinned, plan.worth(item)),
    )[:max(len(wanted) - room, 0)]
    dock, first = planned(layout.dock), planned([item for item in wanted if item not in leaving])
    rationale = plan.page_rationale
    if plan.keep_pages:
        # A new folder with no spot is not made, so its apps stay where they are.
        next_best = planned([item for item in wanted if item in leaving and isinstance(item, AppItem)])
        others = _keep_pages(plan, next_best, rest(before.dock), [rest(page) for page in before.pages or [[]]])
    else:
        others, rationale = _fewest_pages(plan, before, kept, set(used), planned([app for app in plan.ranking if app.bundle_id not in used]))

    target = layout.model_copy(update={
        "dock": dock, "pages": [[*(item.model_copy(update={"raw": None}) for item in kept), *first], *others], "smart_stacks_to_create": stacks,
        "pins": [pin_apps(first, 8 if stacks else 0)] if layout.pins else [],
    })
    placed = placed_bundle_ids(target)
    target.app_library = [app for app in layout.app_library if app.bundle_id not in placed]
    return plan.model_copy(update={
        "target_layout": target, "ascii_preview": render_ascii_layout(target), "fitted_to": fingerprint(before), "page_rationale": rationale,
    })


def _fill(pages: list[list[GridItem]], items: Iterable[GridItem]) -> list[list[GridItem]]:
    """Put each item on the first page with room, and add a page when there is none."""
    for item in items:
        page = next((page for page in pages if cells([*page, item]) <= PAGE_CELLS), None)
        if page is None:
            pages.append(page := [])
        page.append(item)
    return pages


def _fewest_pages(plan: OptimizationPlan, before: LayoutState, kept: list[GridItem], used: set[str], waiting: list[Any]) -> tuple[list[list[GridItem]], str]:
    """The pages after Page 1: none, or one if it adds enough opens.

    Widgets and web clips always keep a place, because App Library cannot hold them. The next most used apps fill the spots left there.
    """
    widgets = [
        item.model_copy(update={"raw": None}) for page in before.pages for item in page
        if isinstance(item, WidgetItem) and not any(item is widget for widget in kept)
    ]
    clips = [icon.model_copy(update={"raw": None}) for icon in app_icons(before) if icon.item_id == icon.bundle_id]
    near, missed = (sum(plan.launches.get(bid, 0) for bid in ids) for ids in (used, [app.bundle_id for app in waiting]))
    worth_it = missed > SECOND_PAGE_SHARE * (near + missed)
    pages = _fill([], widgets) or [[]] * bool(clips or worth_it)
    apps = waiting[:max(len(pages) * PAGE_CELLS - sum(map(cells, pages)) - len(clips), 0)]
    pages = _fill(pages, [*apps, *clips])

    has = f"has {plan.percent(used)}% of your app opens"
    if not pages:
        return [], f"One page is enough. It {has}. A second page would add {plan.percent(app.bundle_id for app in waiting[:PAGE_CELLS])}%."
    others = "Page 2 adds" if len(pages) == 1 else f"Pages 2 to {len(pages) + 1} add"
    note = f"Page 1 {has}. {others} {plan.percent(app.bundle_id for app in apps)}%."
    if not worth_it:
        note += " One page would be enough, but App Library cannot hold your other widgets and web shortcuts. Remove those on your iPhone if you do not need them."
    return pages, note


def _keep_pages(
    plan: OptimizationPlan, next_best: list[Any], old_dock: list[Any], pages: list[list[Any]],
) -> list[list[GridItem]]:
    """The phone's own pages after Page 1, with what no longer fits on Page 1 put on Page 2."""
    left, *others = pages
    others = [page for page in others if page]
    second = [
        *(item for item in left if isinstance(item, WidgetItem)), *next_best, *old_dock,
        *(item for item in left if not isinstance(item, WidgetItem)),
    ]
    if second:
        if others:
            # Use Page 2 if the least used apps that do not fit there have room on Page 3. Only then is no new page needed.
            both = [*second, *others[0]]
            extra = max(cells(both) - PAGE_CELLS, 0)
            spill = sorted(
                (item for item in reversed(both) if isinstance(item, AppItem)), key=lambda item: (not item.item_id, plan.worth(item)),
            )[:extra]
            if len(spill) == extra and (not extra or len(others) > 1 and cells(others[1]) + extra <= PAGE_CELLS):
                second = [item for item in both if item not in spill]
                others.pop(0)
                if spill:
                    others[0] = [*others[0], *(item for item in both if item in spill)]
        if len(others) + 2 <= MAX_PAGES:
            others.insert(0, [])
        _fill(others, sorted(second, key=lambda item: not isinstance(item, WidgetItem)))
    return others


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
