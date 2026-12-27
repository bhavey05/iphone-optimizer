from __future__ import annotations

from datetime import datetime, timezone

import pytest

from iphone_optimizer.model.layout import (
    AppItem,
    FolderItem,
    LayoutState,
    WidgetItem,
    WidgetSize,
    app_icons,
    from_icon_state,
    layout_changes,
    layout_matches,
    placed_bundle_ids,
    preserve_items,
    restorable,
    to_root_archive,
    validate_layout,
)
from iphone_optimizer.optimizer.engine import OptimizerConfig, OptimizerEngine, cells, merge_with_phone
from iphone_optimizer.telemetry.biome import AppMetrics, BiomeSummary, LaunchSurface, TransitionPair


def test_root_archive_preserves_app_library_widget_uid_and_grid_pins() -> None:
    raw_widget = {
        "iconType": "custom",
        "displayName": "Reminders",
        "gridSize": "small",
        "userSelectedElementIdentifier": "REM-UID-123",
        "iconLists": [],
        "lastModified": datetime(2026, 11, 28, 12, 0, 0, 987654, tzinfo=timezone.utc),
    }
    raw_state = [
        [{"bundleIdentifier": "com.apple.MobileSMS", "displayName": "Messages"}],
        [raw_widget, {"bundleIdentifier": "com.google.Gmail", "displayName": "Gmail"}],
    ]
    installed = {
        "com.apple.MobileSMS": {"CFBundleDisplayName": "Messages"},
        "com.google.Gmail": {"CFBundleDisplayName": "Gmail"},
        "com.reddit.Reddit": {"CFBundleDisplayName": "Reddit"},
        "com.apple.appleseed.FeedbackAssistant": {"CFBundleDisplayName": "Feedback"},
        "com.example.Hidden": {"CFBundleDisplayName": "Hidden", "SBAppTags": ["hidden"]},
    }

    state = from_icon_state(raw_state, installed_apps=installed)
    assert [a.bundle_id for a in state.app_library] == ["com.reddit.Reddit"]

    state.pins = [{"com.google.Gmail": 8}]
    archive = to_root_archive(state, installed_apps=installed)
    assert archive["buttonBar"] == raw_state[0]
    assert archive["ignored"] == ["com.reddit.Reddit"]

    archived_widget = archive["iconLists"][0][0]
    assert archived_widget["uniqueIdentifier"] == "REM-UID-123"
    assert "iconLists" not in archived_widget
    assert archived_widget["lastModified"].microsecond == 0

    assert "listMetadata" in archive
    page_id = archive["listUniqueIdentifiers"][0]
    assert archive["listMetadata"][page_id]["fixedLocations"] == {"com.google.Gmail": 8}


def test_validate_layout_catches_errors() -> None:
    bad = LayoutState(
        dock=[AppItem(bundle_id=f"app.{i}") for i in range(5)],
        pages=[
            [
                WidgetItem(display_name="Big1", size=WidgetSize.LARGE),
                WidgetItem(display_name="Big2", size=WidgetSize.LARGE),
                AppItem(bundle_id="app.0"),  # duplicate with Dock
                FolderItem(display_name="Empty", pages=[]),
            ]
        ],
    )
    errs = validate_layout(bad, expected_bundles={"app.0", "app.missing"})
    joined = " | ".join(errs)
    assert "Dock has 5" in joined
    assert "uses 34 slots" in joined
    assert "Duplicate app 'app.0'" in joined
    assert "Empty folder" in joined
    assert "Missing 1 apps" in joined


def test_optimizer_builds_data_driven_plan_respecting_exclusions() -> None:
    now = datetime.now(timezone.utc)
    apps = [
        AppMetrics(bundle_id="com.apple.MobileSMS", display_name="Messages", opens=900, manual_opens=800, high_friction_opens=200, friction_score=1400, surface_counts={LaunchSurface.APP_LIBRARY_CATEGORY.value: 200, LaunchSurface.HOMESCREEN.value: 700}),
        AppMetrics(bundle_id="com.google.Gmail", display_name="Gmail", opens=800, manual_opens=750, high_friction_opens=650, friction_score=2500, median_duration_s=5.5, pct_under_15s=82.0, glance_score=22.0, surface_counts={LaunchSurface.APP_LIBRARY_CATEGORY.value: 650}),
        AppMetrics(bundle_id="com.google.chrome.ios", display_name="Chrome", opens=700, manual_opens=650, high_friction_opens=500, friction_score=1900, surface_counts={LaunchSurface.APP_LIBRARY_CATEGORY.value: 500}),
        AppMetrics(bundle_id="com.tinyspeck.chatlyio", display_name="Slack", opens=550, manual_opens=500, high_friction_opens=400, friction_score=1600, weekday_skew=2.4, surface_counts={LaunchSurface.APP_LIBRARY_CATEGORY.value: 400}),
        AppMetrics(bundle_id="com.apple.mobilephone", display_name="Phone", opens=120, manual_opens=110, high_friction_opens=10, friction_score=150),
        AppMetrics(bundle_id="com.anthropic.claude", display_name="Claude", opens=45, manual_opens=40, high_friction_opens=35, search_opens=20, friction_score=180),
        AppMetrics(bundle_id="com.google.Gemini", display_name="Gemini", opens=40, manual_opens=35, high_friction_opens=30, search_opens=18, friction_score=160),
        AppMetrics(bundle_id="com.reddit.Reddit", display_name="Reddit", opens=80, manual_opens=80, high_friction_opens=70, median_duration_s=95.0, pct_under_15s=5.0, friction_score=280),
        AppMetrics(bundle_id="com.whoop.ios", display_name="WHOOP", opens=160, manual_opens=150, high_friction_opens=80, median_duration_s=9.0, pct_under_15s=60.0, glance_score=3.2, friction_score=400),
    ]
    summary = BiomeSummary(
        device_id="test-iphone",
        start_time=now,
        end_time=now,
        days=30.0,
        total_events=5000,
        total_opens=sum(a.opens for a in apps),
        apps=apps,
        transitions=[TransitionPair(source="com.apple.MobileSMS", target="com.google.Gmail", count=250)],
        widget_candidates=[a for a in apps if a.glance_score > 0],
        daily_friction_cost=300.0,
    )

    cfg = OptimizerConfig(exclude_from_dock={"com.apple.mobilephone"}, smart_stacks=2)
    plan = OptimizerEngine(cfg).build_plan(summary)

    dock_ids = [d.bundle_id for d in plan.target_layout.dock if isinstance(d, AppItem)]
    assert len(dock_ids) == 4
    assert "com.apple.mobilephone" not in dock_ids
    assert {"com.apple.MobileSMS", "com.google.Gmail", "com.google.chrome.ios", "com.tinyspeck.chatlyio"} == set(dock_ids)

    # Reddit must remain in App Library (kept hidden)
    lib_ids = {a.bundle_id for a in plan.target_layout.app_library}
    assert "com.reddit.Reddit" in lib_ids

    # Everything fits, so no app is put behind a folder.
    assert [item.display_name for item in plan.target_layout.pages[0]] == ["WHOOP", "Phone", "Claude", "Gemini"]
    assert len(plan.target_layout.smart_stacks_to_create) == 2
    assert "DOCK:" in plan.ascii_preview


def full_plan(stacks: int = 0, pinned: int = 0, apps: int = 40, folders: bool = False, keep_pages: bool = True, days: int = 28, step: int = 9):
    """Apps a0, a1, ... in order of use. The least used ones can be pinned."""
    ids = [f"a{i}" for i in range(apps)] + ["com.openai.chat", "com.google.Gemini"] * folders
    metrics = [AppMetrics(bundle_id=bid, display_name=bid, opens=max(900 - step * i, 3), manual_opens=max(900 - step * i, 3)) for i, bid in enumerate(ids)]
    glance = [AppMetrics(bundle_id=bid, display_name=bid, opens=0, manual_opens=0) for bid in ("com.apple.reminders", "com.apple.weather")]
    now = datetime.now(timezone.utc)
    config = OptimizerConfig(smart_stacks=stacks, pin_on_page={f"a{apps - 1 - i}" for i in range(pinned)}, keep_pages=keep_pages)
    return OptimizerEngine(config).build_plan(BiomeSummary(
        device_id="real", start_time=now, end_time=now, days=days, total_events=1, total_opens=1,
        apps=metrics, widget_candidates=glance, daily_friction_cost=1,
    ))


def test_only_real_searches_are_counted_as_searches() -> None:
    now = datetime.now(timezone.utc)
    counts = {
        "mail": {"app_library_category": 60, "notification": 500, "other": 90}, "maps": {"homescreen": 20, "app_library_search": 15},
        "tv": {"app_library_search": 5},
    }
    apps = [AppMetrics(bundle_id=bid, display_name=bid, opens=sum(c.values()), manual_opens=1, search_opens=c.get("app_library_search", 0), surface_counts=c) for bid, c in counts.items()]
    plan = OptimizerEngine(OptimizerConfig(keep_in_library={"tv"})).build_plan(BiomeSummary(
        device_id="real", start_time=now, end_time=now, days=7, total_events=1, total_opens=1, apps=apps,
    ))
    assert plan.launches == {"mail": 60, "maps": 35, "tv": 5}
    assert plan.one_tap(plan.target_layout) == 95 and plan.searches == {"maps": 15, "tv": 5}


def test_a_folder_gets_a_spot_only_if_it_is_used_more_than_the_app_there() -> None:
    now = datetime.now(timezone.utc)

    def last(opens: int) -> str:
        """The Dock and Page 1 are full, and three apps that can share a folder are each used less than the last app there."""
        uses = {f"a{i}": 100 - i for i in range(27)} | {"a27": 10} | dict.fromkeys(("com.openai.chat", "com.google.Gemini", "com.anthropic.claude"), opens)
        apps = [AppMetrics(bundle_id=bid, display_name=bid, opens=n, manual_opens=n) for bid, n in uses.items()]
        return names(OptimizerEngine().build_plan(BiomeSummary(
            device_id="real", start_time=now, end_time=now, days=7, total_events=1, total_opens=1, apps=apps,
        )).target_layout.pages[0])[-1]

    assert last(6) == "a27", "a folder needs a second tap, so 18 opens in it are worth 9"
    assert last(7) == "AI"


def app(bid: str) -> dict:
    return {"bundleIdentifier": bid, "displayIdentifier": bid, "displayName": bid, "bundleVersion": "1"}


def second_icon(bid: str, own_id: str) -> dict:
    """What iOS 27 sends for a second icon of an app. It has an iconLists key, but it is not a folder."""
    return {"bundleIdentifier": bid, "displayIdentifier": own_id, "iconType": "app", "iconLists": []}


def folder(name: str, *apps: dict, **kind: str) -> dict:
    return {"displayName": name, "iconLists": [list(apps)], **(kind or {"listType": "folder"})}


def phone_with(*sizes: str) -> LayoutState:
    widgets = [WidgetItem(display_name=size, size=size, unique_identifier=f"{i}", raw={"secret": b"\xff"}) for i, size in enumerate(sizes)]
    return LayoutState(pages=[[AppItem(bundle_id="a5"), *widgets]])


def names(row) -> list[str]:
    return [item.size.value if isinstance(item, WidgetItem) else getattr(item, "bundle_id", item.display_name) for item in row]


def test_every_kind_of_icon_is_read_as_what_it_is() -> None:
    clip = {"displayIdentifier": "c1", "displayName": "Recipes", "webClipURL": "https://example.com", "iconData": b"\xff"}
    web_app = second_icon("com.apple.mobilesafari", "W-1")
    offloaded = {"displayIdentifier": "old.game", "displayName": "Old game"}
    prediction = {"elementType": "appPredictions", "iconType": "custom", "gridSize": "medium", "iconLists": []}
    stack = {"iconType": "custom", "gridSize": "small", "displayIdentifier": "S", "elements": [
        {"containerBundleIdentifier": "mail"}, {"containerBundleIdentifier": "maps"},
    ]}
    raw = [
        [app("mail"), second_icon("maps", "M-2")],
        [second_icon("mail", "M-3"), clip, web_app, offloaded, prediction, stack],
        [folder("Work", app("maps"), second_icon("maps", "M-4")), folder("Old iOS", app("notes"), iconType="folder")],
    ]
    installed = {bid: {"CFBundleDisplayName": f"\u200e{bid.title()}"} for bid in ("mail", "maps", "notes", "old.game")}
    state = from_icon_state(raw, installed)
    assert [(item.bundle_id, item.item_id, item.display_name) for item in state.dock] == [("mail", None, "mail"), ("maps", "M-2", "Maps")]
    page = state.pages[0]
    assert [item.kind for item in page] == ["app"] * 4 + ["widget"] * 2 and page[4].size == WidgetSize.MEDIUM
    assert [item.item_id for item in page[:4]] == ["M-3", "c1", "W-1", None] and page[2].bundle_id != "com.apple.mobilesafari"
    assert page[5].display_name == "Mail + Maps" and page[5].app_id is None
    assert [[app.key for app in item.all_apps] for item in state.pages[1]] == [["maps", "M-4"], ["notes"]]
    assert not validate_layout(state)
    # Everything goes back with its own data, and the folder is marked the way iOS 27 needs it.
    archive = to_root_archive(state, installed)
    assert archive["buttonBar"] == raw[0] and archive["iconLists"][0][:4] == raw[1][:4]
    assert [item["listType"] for item in archive["iconLists"][1]] == ["folder"] * 2 and "iconType" not in archive["iconLists"][1][1]
    assert archive["iconLists"][1][0]["iconLists"] == raw[2][0]["iconLists"]
    assert layout_matches(state, from_icon_state([archive["buttonBar"], *archive["iconLists"]], installed))


def test_the_plan_keeps_every_page_and_reuses_the_icons_on_the_phone() -> None:
    plan = full_plan(apps=28)
    plan.to_library = ["z1", "z2"]
    raw = [
        [app("old.dock"), second_icon("a0", "A-0")],
        [app("old.page"), app("a27")],
        [app("a0"), app("a1"), *(app(f"b{i}") for i in range(18)), folder("Trips", app("z1"), app("a9"), app("b20"))],
        [app("z2"), second_icon("z2", "Z-2"), second_icon("a1", "A-1"), folder("Gone", app("a10"))],
    ]
    phone = from_icon_state(raw)
    merged = merge_with_phone(plan, phone)
    layout = merged.target_layout
    assert [item.key for item in layout.dock] == ["A-0", "a1", "a2", "a3"]
    assert names(layout.pages[0]) == names(plan.target_layout.pages[0])
    # Only what the user sent away leaves, with its second icon. Measured on iOS 27: a second icon left alone becomes the main one.
    assert names(layout.pages[1]) == ["old.dock", "old.page", "a0"] + [f"b{i}" for i in range(18)] + ["b20"]
    assert [item.key for item in layout.pages[2]] == ["A-1"]
    changes = layout_changes(phone, layout)
    assert changes.to_app_library == ["z1", "z2"] and not changes.duplicates and changes.removed_folders == ["Gone", "Trips"]
    # Only the app that was left alone in its folder moves.
    assert [line for line in changes.moves if line.startswith("b")] == ["b20: Trips folder, Page 2 -> Page 2"] and not validate_layout(layout)


def test_a_new_page_2_is_not_reported_as_a_move_of_every_app() -> None:
    phone = phone_with("large")
    phone.pages += [[AppItem(bundle_id=f"b{i}") for i in range(24)], [AppItem(bundle_id=f"c{i}") for i in range(10)]]
    layout = merge_with_phone(full_plan(), phone).target_layout
    assert names(layout.pages[2]) == [f"b{i}" for i in range(24)]
    lines = layout_changes(phone, layout).lines()
    assert lines[0] == "Pages 2 to 3 become Pages 3 to 4" and "a12: App Library -> new Page 2" in lines
    assert not any(line.startswith(("b", "c")) for line in lines)


def test_a_folder_that_loses_all_but_one_app_is_removed() -> None:
    phone = phone_with("medium")
    phone.pages.append([
        FolderItem(display_name="Emptied", pages=[[AppItem(bundle_id="a5"), AppItem(bundle_id="x")]]),
        FolderItem(display_name="Kept", pages=[[AppItem(bundle_id="y"), AppItem(bundle_id="z")]]),
        FolderItem(display_name="Always one", pages=[[AppItem(bundle_id="w")]]),
    ])
    pages = merge_with_phone(full_plan(), phone).target_layout.pages
    assert [item.display_name for page in pages for item in page if isinstance(item, FolderItem)] == ["Kept", "Always one"]
    assert [item.bundle_id for page in pages for item in page if isinstance(item, AppItem)].count("x") == 1


def test_no_page_is_added_while_page_3_has_room() -> None:
    phone = phone_with("large")
    phone.pages += [[AppItem(bundle_id="a5", item_id="A-5"), *(AppItem(bundle_id=f"b{i}") for i in range(23))], [AppItem(bundle_id="c1")]]
    layout = merge_with_phone(full_plan(), phone).target_layout
    assert [cells(page) for page in layout.pages] == [24, 24, 17]
    # Used apps stay on Page 2. Second icons and unused apps make room for them.
    assert names(layout.pages[1])[:16] == [f"a{i}" for i in range(12, 28)]
    assert [item.key for item in layout.pages[2]] == ["c1", "A-5"] + [f"b{i}" for i in range(8, 23)]


def test_other_pages_go_unless_a_second_one_adds_enough() -> None:
    phone = phone_with("small")
    phone.dock = [AppItem(bundle_id="old.dock"), AppItem(bundle_id="a1", item_id="A-1")]
    phone.pages += [
        [AppItem(bundle_id="a0"), AppItem(bundle_id="a1"), AppItem(bundle_id="unused")],
        [FolderItem(display_name="Trips", pages=[[AppItem(bundle_id="a30"), AppItem(bundle_id="a39")]])],
    ]
    plan = full_plan(keep_pages=False)
    merged = merge_with_phone(plan, phone)
    layout = merged.target_layout
    assert [names(row) for row in [layout.dock, *layout.pages]] == [
        ["a0", "a1", "a2", "a3"], ["small"] + [f"a{i}" for i in range(4, 24)], [f"a{i}" for i in range(24, 40)],
    ]
    assert merged.page_rationale == "Page 1 has 66% of your app opens. Page 2 adds 34%."
    # iOS makes a second icon the main one if it is the only one left, so only main icons stay.
    assert not any(icon.item_id for icon in app_icons(layout))
    changes = layout_changes(phone, layout, same_pages=False)
    assert changes.to_app_library == ["old.dock", "unused"] and changes.duplicates == ["a1"] and changes.removed_folders == ["Trips"]
    assert "a30: Trips folder, Page 3 -> Page 2" in changes.moves and not changes.renumbered
    assert not any(line.startswith("a1:") for line in changes.moves), "it was in the Dock already"
    assert layout_changes(layout, merge_with_phone(plan, layout).target_layout, same_pages=False).lines() == ["No apps change place."]

    rarely = merge_with_phone(full_plan(keep_pages=False, step=40), phone)
    assert len(rarely.target_layout.pages) == 1 and rarely.page_rationale.startswith("One page is enough. It has 100%")
    kept = merge_with_phone(full_plan(keep_pages=False, step=40, days=13), phone)
    assert kept.keep_pages and "unused" in placed_bundle_ids(kept.target_layout), "too little history to call an app unused"


def test_widgets_and_web_clips_keep_a_place_when_the_other_pages_go() -> None:
    phone = phone_with(*["small"] * 5)
    clip = AppItem(bundle_id="c1", display_name="Recipes", item_id="c1")
    phone.pages += [[AppItem(bundle_id="x"), WidgetItem(display_name="own", size="large", unique_identifier="own")], [FolderItem(display_name="Web", pages=[[clip]])]]
    merged = merge_with_phone(full_plan(keep_pages=False, step=80), phone)
    first, second = merged.target_layout.pages
    assert names(first)[:4] == ["small"] * 4 and names(second)[:2] == ["small", "large"] and names(second)[-1] == "c1"
    assert cells(second) == 24 and "App Library cannot hold" in merged.page_rationale and not validate_layout(merged.target_layout)
    # Data from the phone finds its way back to every widget and web clip.
    assert len([item for page in preserve_items(merged.target_layout, phone).pages for item in page if isinstance(item, WidgetItem)]) == 6


def test_a_full_phone_says_what_to_do() -> None:
    phone = phone_with("large")
    phone.pages += [[AppItem(bundle_id=f"p{page}-{i}") for i in range(24)] for page in range(14)]
    assert "Move some apps to App Library" in validate_layout(merge_with_phone(full_plan(), phone).target_layout)[0]
    assert not validate_layout(merge_with_phone(full_plan(keep_pages=False), phone).target_layout)


def test_a_backup_is_restored_without_deleted_apps_and_with_the_web_clips_there_are_now() -> None:
    def clip(own_id: str) -> dict:
        return {"displayIdentifier": own_id, "displayName": own_id, "webClipURL": "https://example.com"}

    saved = from_icon_state([[app("mail")], [app("gone"), second_icon("mail", "M-1"), clip("C-1"), clip("C-deleted")], [folder("F", app("gone"))]])
    now = from_icon_state([[], [app("mail"), second_icon("mail", "M-2"), clip("C-1"), clip("C-new")]])
    target = restorable(saved, now, {"mail": {}})
    # Measured on iOS 27: a write can remove a second icon and add it again. It cannot create a web clip.
    assert [[item.key for item in row] for row in [target.dock, *target.pages]] == [["mail"], ["M-1", "C-1"], ["C-new"]]


def test_a_readback_may_differ_only_in_what_ios_does_by_itself() -> None:
    state = phone_with("small", "medium")
    moved = state.model_copy(update={"pages": [[*state.pages[0][1:], state.pages[0][0]], []]})
    moved.pages[0][0].unique_identifier = "new"
    assert layout_matches(state, moved)
    clip = AppItem(bundle_id="c", item_id="c", raw={"webClipURL": "https://example.com"})
    assert layout_matches(state, LayoutState(pages=[[*state.pages[0], clip]]))
    assert not layout_matches(state, LayoutState(pages=[[*state.pages[0], AppItem(bundle_id="other")]]))


def test_widgets_stay_on_top_and_the_least_used_apps_go_to_page_2() -> None:
    plan, phone = full_plan(), phone_with("small")
    fitted = merge_with_phone(plan, phone)
    layout = fitted.target_layout
    assert isinstance(layout.pages[0][0], WidgetItem) and layout.pages[0][0].raw is None
    assert names(layout.pages[0])[1:] == names(plan.target_layout.pages[0])[:20] and layout.dock == plan.target_layout.dock
    assert names(layout.pages[1]) == ["a24", "a25", "a26", "a27"]
    assert not validate_layout(layout)
    assert preserve_items(layout, phone).pages[0][0].raw == {"secret": b"\xff"}


def test_pinned_apps_leave_page_1_last() -> None:
    plan = full_plan(pinned=10, folders=True)
    pinned = {f"a{i}" for i in range(30, 40)}
    first, second, *_ = merge_with_phone(plan, phone_with("medium", "medium")).target_layout.pages
    # Ten pinned apps want eight cells, so every other app goes first.
    assert len(first) == 10 and set(names(first[2:])) < pinned and pinned < {*names(first), *names(second)}
    first = merge_with_phone(plan, phone_with("medium")).target_layout.pages[0]
    assert set(names(first[1:])) == pinned | {f"a{i}" for i in range(4, 10)}


def test_an_app_left_over_from_a_folder_keeps_its_rank() -> None:
    plan = full_plan()
    page = plan.target_layout.pages[0]
    page.append(page.pop(0))  # fit_to_device puts it where the folder was.
    assert names(merge_with_phone(plan, phone_with("small")).target_layout.pages[0])[-1] == "a4"


@pytest.mark.parametrize(("sizes", "kept", "second"), [
    (["large", "small"], ["large"], ["small"]),
    (["medium", "large", "small"], ["medium", "small"], ["large"]),
    (["small"] * 5, ["small"] * 4, ["small"]),
])
def test_widgets_that_do_not_fit_go_to_the_top_of_page_2(sizes, kept, second) -> None:
    phone = phone_with(*sizes)
    phone.pages.append([AppItem(bundle_id="b1"), WidgetItem(display_name="own", size="small", unique_identifier="own")])
    pages = merge_with_phone(full_plan(), phone).target_layout.pages
    apps = 24 - sum(WidgetSize(size).slot_cost for size in kept)
    assert names(pages[0]) == kept + [f"a{4 + i}" for i in range(apps)]
    assert names(pages[1])[:2] == second + (["small"] if len(pages) == 2 else [f"a{4 + apps}"])
    assert {f"a{i}" for i in range(4, 28)} | {"b1"} == set(sum(map(names, pages), [])) - {"small", "medium", "large"}


@pytest.mark.parametrize(("stacks", "sizes", "left", "apps"), [
    (2, ["small"], ["top_right"], 16), (1, ["small"], ["top_right"], 16), (2, ["medium"], [], 16), (2, ["large"], [], 8),
])
def test_kept_widgets_use_the_reserved_rows_first(stacks, sizes, left, apps) -> None:
    plan = full_plan(stacks)
    layout = merge_with_phone(plan, phone_with(*sizes)).target_layout
    assert [stack.slot_name for stack in layout.smart_stacks_to_create] == left
    assert names(layout.pages[0])[len(sizes):] == names(plan.target_layout.pages[0])[:apps]
    assert (sorted(layout.pins[0].values()) if layout.pins else []) == (list(range(8, 24)) if left else [])


@pytest.mark.parametrize("sizes", [[], ["small"], ["large", "medium"], ["small"] * 5])
def test_planning_again_after_an_apply_changes_nothing(sizes) -> None:
    plan, phone = full_plan(folders=True), phone_with(*sizes)
    phone.pages += [[AppItem(bundle_id=f"b{i}") for i in range(count)] for count in (20, 3)]
    after = merge_with_phone(plan, phone).target_layout
    assert layout_changes(after, merge_with_phone(plan, after).target_layout).lines() == ["No apps change place."]
