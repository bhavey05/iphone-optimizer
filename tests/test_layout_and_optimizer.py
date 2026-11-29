from __future__ import annotations

from datetime import datetime, timezone

from iphone_optimizer.model.layout import (
    AppItem,
    FolderItem,
    LayoutState,
    WidgetItem,
    WidgetSize,
    from_icon_state,
    to_root_archive,
    validate_layout,
)
from iphone_optimizer.optimizer.engine import OptimizerConfig, OptimizerEngine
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
    assert archive["buttonBar"] == ["com.apple.MobileSMS"]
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

    cfg = OptimizerConfig(exclude_from_dock={"com.apple.mobilephone"})
    plan = OptimizerEngine(cfg).build_plan(summary)

    dock_ids = [d.bundle_id for d in plan.target_layout.dock if isinstance(d, AppItem)]
    assert len(dock_ids) == 4
    assert "com.apple.mobilephone" not in dock_ids
    assert {"com.apple.MobileSMS", "com.google.Gmail", "com.google.chrome.ios", "com.tinyspeck.chatlyio"} == set(dock_ids)

    # Reddit must remain in App Library (kept hidden)
    lib_ids = {a.bundle_id for a in plan.target_layout.app_library}
    assert "com.reddit.Reddit" in lib_ids

    # AI folder created from Claude + Gemini
    folders = [item for item in plan.target_layout.pages[0] if isinstance(item, FolderItem)]
    assert any(f.display_name == "AI" for f in folders)
    assert len(plan.target_layout.smart_stacks_to_create) == 2
    assert plan.estimated_monthly_trips_saved > 1000
    assert "DOCK:" in plan.ascii_preview
