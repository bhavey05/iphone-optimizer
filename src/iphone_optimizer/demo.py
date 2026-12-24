"""An offline example that runs the same planner as a real Screen Time report."""

from datetime import datetime, timedelta, timezone

from .optimizer.engine import OptimizationPlan, OptimizerConfig, OptimizerEngine
from .telemetry.biome import AppMetrics, BiomeSummary, LaunchSurface, friendly_name

DEMO_DEVICE = "sample-data"


def demo_plan(smart_stacks: int = 2) -> OptimizationPlan:
    # Weekly launches, searches and median session length, all fictional.
    sample = [
        ("com.apple.MobileSMS", 168, 21, 40),
        ("com.google.Gmail", 112, 70, 25),
        ("com.apple.mobilesafari", 105, 63, 80),
        ("com.tinyspeck.chatlyio", 98, 56, 35),
        ("com.apple.Maps", 49, 35, 180),
        ("com.apple.Music", 49, 21, 30),
        ("com.apple.camera", 42, 21, 30),
        ("com.apple.mobilenotes", 35, 14, 25),
        ("com.apple.mobilecal", 35, 7, 8),
        ("com.apple.weather", 28, 7, 6),
        ("com.apple.reminders", 21, 7, 10),
        ("com.apple.mobiletimer", 21, 7, 5),
        ("com.ubercab.UberEats", 14, 7, 90),
        ("net.kortina.labs.Venmo", 14, 7, 40),
        ("com.reddit.Reddit", 70, 42, 115),
    ]
    apps = [
        AppMetrics(
            bundle_id=bid, display_name=friendly_name(bid), opens=opens, manual_opens=opens,
            high_friction_opens=searches, search_opens=searches, median_duration_s=seconds,
            surface_counts={LaunchSurface.APP_LIBRARY_SEARCH.value: searches, LaunchSurface.HOMESCREEN.value: opens - searches},
            friction_score=opens + 4 * searches,
        )
        for bid, opens, searches, seconds in sample
    ]
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    opens = sum(a.opens for a in apps)
    summary = BiomeSummary(
        device_id=DEMO_DEVICE, start_time=start, end_time=start + timedelta(days=7), days=7,
        total_events=opens * 2, total_opens=opens, apps=apps,
        widget_candidates=[a for a in apps if a.median_duration_s <= 15],
        daily_friction_cost=sum(a.friction_score for a in apps) / 7,
    )
    return OptimizerEngine(OptimizerConfig(smart_stacks=smart_stacks)).build_plan(summary)
