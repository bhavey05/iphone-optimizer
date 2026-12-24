"""Native macOS Biome App.InFocus (SEGB v2) parser and launch-friction analyzer."""

from __future__ import annotations

import re
import statistics
import struct
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from pydantic import BaseModel, Field

CF_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
DEFAULT_BIOME_REMOTE_DIR = Path.home() / "Library/Biome/streams/restricted/App.InFocus/remote"

SYSTEM_NOISE_BUNDLES = {
    "com.apple.springboard",
    "com.apple.springboard.today-view",
    "com.apple.springboard.lock-screen",
    "com.apple.springboard.app-switcher",
    "com.apple.springboard.spotlight",
    "com.apple.InCallService",
    "com.apple.SleepLockScreen",
    "com.apple.CoreAuthUI",
    "com.apple.Siri",
    "com.apple.PosterBoard",
    "com.apple.PassbookUIService",
    "com.apple.LoginUI",
}

BUNDLE_FRIENDLY_NAMES: dict[str, str] = {
    "com.apple.MobileSMS": "Messages",
    "com.apple.mobilephone": "Phone",
    "com.apple.Music": "Music",
    "com.apple.camera": "Camera",
    "com.apple.Maps": "Maps",
    "com.apple.mobiletimer": "Clock",
    "com.apple.weather": "Weather",
    "com.apple.reminders": "Reminders",
    "com.apple.AppStore": "App Store",
    "com.apple.Preferences": "Settings",
    "com.apple.findmy": "Find My",
    "com.apple.mobilesafari": "Safari",
    "com.apple.mobilecal": "Calendar",
    "com.apple.mobilenotes": "Notes",
    "com.apple.mobileslideshow": "Photos",
    "com.apple.mobilemail": "Mail",
    "com.google.Gmail": "Gmail",
    "com.google.chrome.ios": "Chrome",
    "com.google.calendar": "Google Calendar",
    "com.google.Maps": "Google Maps",
    "com.google.Photos": "Google Photos",
    "com.google.Drive": "Google Drive",
    "com.google.ios.youtube": "YouTube",
    "com.google.Gemini": "Gemini",
    "com.tinyspeck.chatlyio": "Slack",
    "com.slack.Slack": "Slack",
    "net.whatsapp.WhatsApp": "WhatsApp",
    "com.facebook.Messenger": "Messenger",
    "com.burbn.instagram": "Instagram",
    "com.reddit.Reddit": "Reddit",
    "co.hinge.mobile.ios": "Hinge",
    "com.pagerduty.iphone": "PagerDuty",
    "com.whoop.ios": "WHOOP",
    "com.lyft.bike": "Bay Wheels",
    "com.motivateco.baywheels": "Bay Wheels",
    "com.motivateco.gobike": "Lyft Bike",
    "com.ubercab.UberClient": "Uber",
    "com.ubercab.UberEats": "Uber Eats",
    "com.doordash.driver": "DoorDash",
    "doordash.DoorDashConsumer": "DoorDash",
    "com.partiful.partiful": "Partiful",
    "com.anthropic.claude": "Claude",
    "com.openai.chat": "ChatGPT",
    "net.kortina.labs.Venmo": "Venmo",
    "com.amazon.Amazon": "Amazon",
    "com.chase": "Chase",
    "com.capitalone.enterprisesdk": "Capital One",
    "com.americanexpress.amex": "Amex",
    "com.spotify.client": "Spotify",
    "com.atebits.Tweetie2": "X",
    "com.apple.Passbook": "Wallet",
    "com.apple.DocumentsApp": "Files",
    "com.apple.Bridge": "Watch",
    "com.apple.tv": "TV",
    "com.apple.MobileStore": "iTunes Store",
    "com.apple.MobileAddressBook": "Contacts",
    "com.apple.iBooks": "Books",
    "com.apple.VoiceMemos": "Voice Memos",
    "com.apple.facetime": "FaceTime",
    "com.zhiliaoapp.musically": "TikTok",
    "com.toyopagroup.picaboo": "Snapchat",
    "com.burbn.barcelona": "Threads",
    "com.squareup.cash": "Cash App",
    "com.teslamotors.TeslaApp": "Tesla",
    "com.linkedin.LinkedIn": "LinkedIn",
    "com.google.GoogleMobile": "Google",
    "com.google.ios.youtubemusic": "YouTube Music",
    "com.hammerandchisel.discord": "Discord",
    "ph.telegra.Telegraph": "Telegram",
    "org.whispersystems.signal": "Signal",
    "com.microsoft.Office.Outlook": "Outlook",
    "com.microsoft.skype.teams": "Teams",
    "us.zoom.videomeetings": "Zoom",
    "com.airbnb.app": "Airbnb",
    "com.waze.iphone": "Waze",
    "com.zimride.instant": "Lyft",
    "com.yourcompany.PPClient": "PayPal",
    "com.duolingo.DuolingoMobile": "Duolingo",
    "com.strava.stravaride": "Strava",
    "notion.id": "Notion",
    "com.apple.Fitness": "Fitness",
    "com.apple.Health": "Health",
    "com.apple.shortcuts": "Shortcuts",
    "com.apple.podcasts": "Podcasts",
    "com.apple.Translate": "Translate",
    "com.apple.stocks": "Stocks",
    "com.apple.tips": "Tips",
    "com.apple.calculator": "Calculator",
    "com.apple.freeform": "Freeform",
    "com.apple.Home": "Home",
    "com.apple.news": "News",
    "com.apple.compass": "Compass",
    "com.apple.measure": "Measure",
    "com.apple.Magnifier": "Magnifier",
    "com.apple.journal": "Journal",
    "com.apple.Passwords": "Passwords",
    "com.apple.Keynote": "Keynote",
    "com.apple.Numbers": "Numbers",
    "com.apple.Pages": "Pages",
    "com.apple.iMovie": "iMovie",
    "com.apple.mobilegarageband": "GarageBand",
    "com.apple.store.Jolly": "Apple Store",
    "com.apple.TestFlight": "TestFlight",
    "com.apple.games": "Games",
    "com.apple.Preview": "Preview",
    "com.apple.supportapp": "Support",
}


class LaunchSurface(str, Enum):
    HOMESCREEN = "homescreen"
    WIDGET = "widget"
    APP_SWITCHER = "appswitcher"
    NOTIFICATION = "notification"
    SPOTLIGHT = "spotlight"
    APP_LIBRARY_SUGGESTED = "app_library_suggested"
    APP_LIBRARY_RECENTS = "app_library_recents"
    APP_LIBRARY_CATEGORY = "app_library_category"
    APP_LIBRARY_SEARCH = "app_library_search"
    LOCK_SCREEN = "lock_screen"
    OTHER = "other"


SURFACE_FRICTION_COST: dict[LaunchSurface, float] = {
    LaunchSurface.WIDGET: 0.5,
    LaunchSurface.HOMESCREEN: 1.0,
    LaunchSurface.NOTIFICATION: 1.0,
    LaunchSurface.LOCK_SCREEN: 1.0,
    LaunchSurface.APP_SWITCHER: 1.5,
    LaunchSurface.APP_LIBRARY_SUGGESTED: 2.5,
    LaunchSurface.APP_LIBRARY_RECENTS: 2.5,
    LaunchSurface.APP_LIBRARY_CATEGORY: 3.5,
    LaunchSurface.SPOTLIGHT: 4.0,
    LaunchSurface.APP_LIBRARY_SEARCH: 5.0,
    LaunchSurface.OTHER: 1.5,
}


# Launches where someone went to find the app. Notifications, widgets, the app switcher and other apps open it without that.
ICON_SURFACES = (
    LaunchSurface.HOMESCREEN, LaunchSurface.APP_LIBRARY_CATEGORY, LaunchSurface.APP_LIBRARY_SUGGESTED,
    LaunchSurface.APP_LIBRARY_RECENTS, LaunchSurface.APP_LIBRARY_SEARCH, LaunchSurface.SPOTLIGHT,
)


@lru_cache(maxsize=256)
def classify_launch_reason(reason: str) -> LaunchSurface:
    r = (reason or "").lower()
    if "applibrarysearch" in r or "app-library-search" in r:
        return LaunchSurface.APP_LIBRARY_SEARCH
    if "applibrarycategorysuggested" in r:
        return LaunchSurface.APP_LIBRARY_SUGGESTED
    if "applibrarycategoryrecents" in r:
        return LaunchSurface.APP_LIBRARY_RECENTS
    if "applibrarycategory" in r or "applibrary" in r:
        return LaunchSurface.APP_LIBRARY_CATEGORY
    if "homescreen" in r or "home-screen" in r:
        return LaunchSurface.HOMESCREEN
    if "widget" in r:
        return LaunchSurface.WIDGET
    if "spotlight" in r:
        return LaunchSurface.SPOTLIGHT
    if "appswitcher" in r or "app-switcher" in r:
        return LaunchSurface.APP_SWITCHER
    if "notification" in r or "banner" in r:
        return LaunchSurface.NOTIFICATION
    if "lock-screen" in r or "lockscreen" in r or "cover-sheet" in r:
        return LaunchSurface.LOCK_SCREEN
    return LaunchSurface.OTHER


@dataclass(slots=True)
class AppInFocusEvent:
    timestamp: datetime
    bundle_id: str
    starting: bool
    launch_reason: str = ""
    surface: LaunchSurface = LaunchSurface.OTHER


class AppMetrics(BaseModel):
    bundle_id: str
    display_name: str
    opens: int
    manual_opens: int
    surface_counts: dict[str, int] = Field(default_factory=dict)
    high_friction_opens: int = 0
    search_opens: int = 0
    friction_score: float = 0.0
    median_duration_s: float = 0.0
    pct_under_15s: float = 0.0
    glance_score: float = 0.0
    weekday_opens: int = 0
    weekend_opens: int = 0
    weekday_skew: float = 1.0
    time_buckets: dict[str, int] = Field(default_factory=dict)

    @property
    def launches(self) -> int:
        """Opens from an app icon or a search: the ones a better layout can shorten."""
        return sum(self.surface_counts.get(s.value, 0) for s in ICON_SURFACES) if self.surface_counts else self.manual_opens


class TransitionPair(BaseModel):
    source: str
    target: str
    count: int


class BiomeSummary(BaseModel):
    device_id: str
    start_time: datetime
    end_time: datetime
    days: float
    total_events: int
    total_opens: int
    surface_totals: dict[str, int] = Field(default_factory=dict)
    apps: list[AppMetrics] = Field(default_factory=list)
    transitions: list[TransitionPair] = Field(default_factory=list)
    widget_candidates: list[AppMetrics] = Field(default_factory=list)
    high_dwell_apps: list[AppMetrics] = Field(default_factory=list)
    daily_friction_cost: float = 0.0


class DriftReport(BaseModel):
    before_days: float
    after_days: float
    before_daily_opens: float
    after_daily_opens: float
    before_daily_friction: float
    after_daily_friction: float
    friction_delta_pct: float
    before_homescreen_share: float
    after_homescreen_share: float
    before_applib_share: float
    after_applib_share: float
    top_improvements: list[dict[str, float | str]] = Field(default_factory=list)


def is_system_screen(bundle_id: str) -> bool:
    """Screen Time also logs Control Center, Face ID prompts and other parts of iOS that have no icon to place."""
    return bundle_id.startswith("com.apple.") and bundle_id not in BUNDLE_FRIENDLY_NAMES


def friendly_name(bundle_id: str) -> str:
    if bundle_id in BUNDLE_FRIENDLY_NAMES:
        return BUNDLE_FRIENDLY_NAMES[bundle_id]
    low = bundle_id.lower()
    if "slack" in low:
        return "Slack"
    if "whoop" in low:
        return "WHOOP"
    if "pagerduty" in low:
        return "PagerDuty"
    if "baywheels" in low or "lyft.bike" in low:
        return "Bay Wheels"
    parts = [p for p in bundle_id.split(".") if p]
    if not parts:
        return bundle_id
    tail = parts[-1]
    if tail.lower() in {"ios", "app", "iphone", "mobile", "client"} and len(parts) >= 2:
        tail = parts[-2]
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", tail.replace("-", " ").replace("_", " ")).split()
    if len(words) > 1 and words[-1] == "App":
        words.pop()
    return " ".join(w[:1].upper() + w[1:] for w in words) or bundle_id


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    if pos < len(buf) and buf[pos] < 128:
        return buf[pos], pos + 1
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 63:
            raise ValueError("Malformed varint")
    raise ValueError("Truncated varint")


def _decode_app_infocus_protobuf(payload: bytes, min_ts: float = 0.0) -> tuple[float, bytes, bool, bytes]:
    """Keep strings as bytes, and stop early once the event time falls before the requested window."""
    pos = 0
    n = len(payload)
    timestamp = 0.0
    bundle = reason = b""
    starting = False
    while pos < n:
        tag = payload[pos]
        if tag < 128:
            pos += 1
        else:
            tag, pos = _read_varint(payload, pos)
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:
            val, pos = _read_varint(payload, pos)
            if field_num == 3:
                starting = bool(val)
        elif wire_type == 1:
            if pos + 8 > n:
                break
            if field_num == 4:
                (timestamp,) = struct.unpack_from("<d", payload, pos)
                if 1e7 < timestamp < min_ts:
                    break
            pos += 8
        elif wire_type == 2:
            length = payload[pos] if pos < n else 128
            if length < 128:
                pos += 1
            else:
                length, pos = _read_varint(payload, pos)
            if pos + length > n:
                break
            if field_num == 1 or (field_num == 14 and not reason):
                reason = payload[pos : pos + length]
            elif field_num == 6:
                bundle = payload[pos : pos + length]
            pos += length
        elif wire_type == 5:
            pos += 4
        else:
            break
    return timestamp, bundle, starting, reason


def parse_segb_v2_file(path: Path, *, since: datetime | None = None) -> list[AppInFocusEvent]:
    """Parse a single Biome SEGB v2 segment file into AppInFocusEvent records."""
    data = path.read_bytes()
    if len(data) < 32 or data[:4] != b"SEGB":
        return []
    _, n_entries, _ = struct.unpack_from("<4sId", data, 0)
    if n_entries == 0 or 32 + n_entries * 16 > len(data):
        return []

    events: list[AppInFocusEvent] = []
    min_ts = (since - CF_EPOCH).total_seconds() - 1e-6 if since else 0.0
    prev_end = 0
    data_len = len(data)
    body_end = data_len - n_entries * 16
    for i in range(n_entries):
        trailer_off = data_len - 16 * (i + 1)
        end_off, state, rec_ts = struct.unpack_from("<IId", data, trailer_off)
        if end_off < prev_end or 32 + end_off > body_end:
            break
        start = prev_end + 8  # Skip CRC32 + dataVersion
        prev_end = (end_off + 3) & ~3
        if state != 1 or end_off <= start:
            continue
        try:
            abs_ts, bundle, starting, raw_reason = _decode_app_infocus_protobuf(data[32 + start : 32 + end_off], min_ts)
        except ValueError:
            continue
        ts = abs_ts if abs_ts > 1e7 else rec_ts
        if not bundle or not (0 < ts < 2e10) or ts < min_ts:
            continue
        dt = CF_EPOCH + timedelta(seconds=ts)
        if since and dt < since:
            continue
        bundle_id = bundle.decode("utf-8", errors="ignore")
        if bundle_id:
            reason = raw_reason.decode("utf-8", errors="ignore")
            events.append(AppInFocusEvent(
                timestamp=dt, bundle_id=bundle_id, starting=starting,
                launch_reason=reason, surface=classify_launch_reason(reason),
            ))
    return events


def discover_iphone_device_dir(remote_root: Path = DEFAULT_BIOME_REMOTE_DIR) -> Path | None:
    """Pick the remote Biome device directory with the richest iOS SpringBoard telemetry."""
    best_dir: Path | None = None
    best_score = -1
    try:
        children = sorted(remote_root.iterdir())
    except FileNotFoundError:
        return None
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        files = sorted(f for f in child.iterdir() if f.is_file() and not f.name.startswith("."))
        if not files:
            continue
        total_bytes = sum(f.stat().st_size for f in files)
        # Prefer devices containing iOS SpringBoard markers
        for path in reversed(files):
            with path.open("rb") as stream:
                sample = stream.read(65536)
            if sample.startswith(b"SEGB") and len(sample) >= 32 and struct.unpack_from("<I", sample, 4)[0]:
                break
        else:
            continue
        ios_bonus = 10_000_000 if b"SpringBoard" in sample or b"com.apple.MobileSMS" in sample else 0
        score = total_bytes + ios_bonus
        if score > best_score:
            best_score = score
            best_dir = child
    return best_dir


def load_device_events(
    device_dir: Path, since: datetime | None = None, until: datetime | None = None, *, days: int | None = None,
) -> list[AppInFocusEvent]:
    if days is not None and not 1 <= days <= 36500:
        raise ValueError("Lookback days must be between 1 and 36500.")
    window = timedelta(days=days) if days is not None else None
    # Newest segments usually come last. Only actual event timestamps advance the
    # cutoff, so out-of-order syncs and backfilled segments still work.
    chunks: list[list[AppInFocusEvent]] = []
    for f in sorted(device_dir.iterdir(), reverse=True):
        if f.name.startswith(".") or not f.is_file():
            continue
        chunk = parse_segb_v2_file(f, since=since)
        if until:
            chunk = [ev for ev in chunk if ev.timestamp <= until]
        if chunk and window:
            cutoff = max(ev.timestamp for ev in chunk) - window
            if since is None or cutoff > since:
                since = cutoff
        chunks.append(chunk)
    events: list[AppInFocusEvent] = []
    for chunk in reversed(chunks):
        events.extend(ev for ev in chunk if not since or ev.timestamp >= since)
    events.sort(key=lambda e: e.timestamp)
    return events


def _time_bucket(local_dt: datetime) -> str:
    h = local_dt.hour
    if 5 <= h < 11:
        return "morning"
    if 11 <= h < 17:
        return "workday"
    if 17 <= h < 22:
        return "evening"
    return "night"


def summarize_events(events: Iterable[AppInFocusEvent], device_id: str) -> BiomeSummary:
    return summarize_sorted_events(sorted(events, key=lambda e: e.timestamp), device_id)


def summarize_sorted_events(ev_list: list[AppInFocusEvent], device_id: str) -> BiomeSummary:
    if not ev_list:
        now = datetime.now(timezone.utc)
        return BiomeSummary(
            device_id=device_id,
            start_time=now,
            end_time=now,
            days=0.0,
            total_events=0,
            total_opens=0,
        )

    start_time = ev_list[0].timestamp
    end_time = ev_list[-1].timestamp
    days = max((end_time - start_time).total_seconds() / 86400.0, 1.0 / 24.0)

    active_starts: dict[str, datetime] = {}
    durations: dict[str, list[float]] = defaultdict(list)
    surfaces_by_app: dict[str, Counter[str]] = defaultdict(Counter)
    weekday_opens: Counter[str] = Counter()
    weekend_opens: Counter[str] = Counter()
    buckets_by_app: dict[str, Counter[str]] = defaultdict(Counter)
    surface_totals: Counter[str] = Counter()
    transition_counts: Counter[tuple[str, str]] = Counter()

    prev_user_app: tuple[str, datetime] | None = None
    total_opens = 0
    total_friction = 0.0

    for ev in ev_list:
        if ev.bundle_id in SYSTEM_NOISE_BUNDLES or ev.bundle_id.startswith("com.apple.springboard"):
            continue
        if ev.starting:
            total_opens += 1
            active_starts[ev.bundle_id] = ev.timestamp
            surfaces_by_app[ev.bundle_id][ev.surface.value] += 1
            surface_totals[ev.surface.value] += 1
            total_friction += SURFACE_FRICTION_COST.get(ev.surface, 1.5)
            local_dt = ev.timestamp.astimezone()
            if local_dt.weekday() < 5:
                weekday_opens[ev.bundle_id] += 1
            else:
                weekend_opens[ev.bundle_id] += 1
            buckets_by_app[ev.bundle_id][_time_bucket(local_dt)] += 1

            if prev_user_app is not None:
                prev_bid, prev_ts = prev_user_app
                gap_s = (ev.timestamp - prev_ts).total_seconds()
                if prev_bid != ev.bundle_id and 0 < gap_s <= 45.0:
                    a, b = sorted((prev_bid, ev.bundle_id))
                    transition_counts[(a, b)] += 1
            prev_user_app = (ev.bundle_id, ev.timestamp)
        else:
            st = active_starts.pop(ev.bundle_id, None)
            if st is not None:
                dur = (ev.timestamp - st).total_seconds()
                if 0.1 <= dur <= 7200.0:
                    durations[ev.bundle_id].append(dur)

    apps: list[AppMetrics] = []
    for bid, sc in surfaces_by_app.items():
        opens = sum(sc.values())
        manual_opens = opens - sc.get(LaunchSurface.NOTIFICATION.value, 0) - sc.get(LaunchSurface.APP_SWITCHER.value, 0)
        high_friction = (
            sc.get(LaunchSurface.APP_LIBRARY_CATEGORY.value, 0)
            + sc.get(LaunchSurface.APP_LIBRARY_SEARCH.value, 0)
            + sc.get(LaunchSurface.APP_LIBRARY_SUGGESTED.value, 0)
            + sc.get(LaunchSurface.APP_LIBRARY_RECENTS.value, 0)
            + sc.get(LaunchSurface.SPOTLIGHT.value, 0)
        )
        search_opens = sc.get(LaunchSurface.APP_LIBRARY_SEARCH.value, 0) + sc.get(LaunchSurface.SPOTLIGHT.value, 0)
        f_score = sum(cnt * SURFACE_FRICTION_COST.get(LaunchSurface(surf), 1.5) for surf, cnt in sc.items())
        durs = durations.get(bid, [])
        med_dur = round(statistics.median(durs), 1) if durs else 0.0
        pct_short = round(100.0 * sum(1 for d in durs if d <= 15.0) / len(durs), 1) if durs else 0.0
        glance_score = round((opens / days) * (pct_short / 100.0), 2) if med_dur <= 20.0 else 0.0
        wd = weekday_opens[bid]
        we = weekend_opens[bid]
        # Normalized weekday-per-day vs weekend-per-day ratio
        wd_rate = (wd / 5.0) if wd else 0.01
        we_rate = (we / 2.0) if we else 0.01
        skew = round(wd_rate / we_rate, 2)
        apps.append(
            AppMetrics(
                bundle_id=bid,
                display_name=friendly_name(bid),
                opens=opens,
                manual_opens=max(manual_opens, 0),
                surface_counts=dict(sc),
                high_friction_opens=high_friction,
                search_opens=search_opens,
                friction_score=round(f_score, 1),
                median_duration_s=med_dur,
                pct_under_15s=pct_short,
                glance_score=glance_score,
                weekday_opens=wd,
                weekend_opens=we,
                weekday_skew=skew,
                time_buckets=dict(buckets_by_app[bid]),
            )
        )

    apps.sort(key=lambda a: (a.friction_score, a.opens), reverse=True)
    transitions = [
        TransitionPair(source=a, target=b, count=c)
        for (a, b), c in transition_counts.most_common(25)
    ]
    widget_candidates = sorted(
        [a for a in apps if a.opens >= max(10, int(days)) and a.pct_under_15s >= 50.0 and a.median_duration_s <= 15.0],
        key=lambda a: a.glance_score,
        reverse=True,
    )[:10]
    high_dwell = sorted(
        [a for a in apps if a.opens >= 10 and a.median_duration_s >= 45.0 and a.pct_under_15s <= 25.0],
        key=lambda a: a.median_duration_s,
        reverse=True,
    )[:10]

    return BiomeSummary(
        device_id=device_id,
        start_time=start_time,
        end_time=end_time,
        days=round(days, 2),
        total_events=len(ev_list),
        total_opens=total_opens,
        surface_totals=dict(surface_totals),
        apps=apps,
        transitions=transitions,
        widget_candidates=widget_candidates,
        high_dwell_apps=high_dwell,
        daily_friction_cost=round(total_friction / days, 1),
    )


def analyze_biome(
    days: int | None = None,
    device_dir: Path | None = None,
    remote_root: Path = DEFAULT_BIOME_REMOTE_DIR,
) -> BiomeSummary:
    target_dir = device_dir or discover_iphone_device_dir(remote_root)
    if target_dir is None:
        raise FileNotFoundError(
            f"No synced iPhone Biome App.InFocus streams found under {remote_root}. "
            "Enable Screen Time -> Share Across Devices and grant Full Disk Access to your terminal."
        )
    events = load_device_events(target_dir, days=days)
    summary = summarize_sorted_events(events, device_id=target_dir.name)
    if not summary.total_opens:
        raise RuntimeError("No app launches in this window. Allow Screen Time to sync or try a longer --days window.")
    return summary


def compare_windows(before: BiomeSummary, after: BiomeSummary) -> DriftReport:
    def _share(summary: BiomeSummary, keys: set[str]) -> float:
        if summary.total_opens <= 0:
            return 0.0
        return round(100.0 * sum(summary.surface_totals.get(k, 0) for k in keys) / summary.total_opens, 1)

    applib_keys = {
        LaunchSurface.APP_LIBRARY_CATEGORY.value,
        LaunchSurface.APP_LIBRARY_SEARCH.value,
        LaunchSurface.APP_LIBRARY_SUGGESTED.value,
        LaunchSurface.APP_LIBRARY_RECENTS.value,
        LaunchSurface.SPOTLIGHT.value,
    }
    hs_keys = {LaunchSurface.HOMESCREEN.value, LaunchSurface.WIDGET.value}

    b_daily_f = before.daily_friction_cost
    a_daily_f = after.daily_friction_cost
    delta_pct = round(100.0 * (a_daily_f - b_daily_f) / b_daily_f, 1) if b_daily_f > 0 else 0.0

    b_map = {a.bundle_id: a for a in before.apps}
    a_map = {a.bundle_id: a for a in after.apps}
    improvements: list[dict[str, float | str]] = []
    for bid, ba in b_map.items():
        b_rate = ba.high_friction_opens / max(before.days, 0.1)
        aa = a_map.get(bid)
        a_rate = (aa.high_friction_opens / max(after.days, 0.1)) if aa else 0.0
        saved = round(b_rate - a_rate, 2)
        if saved > 0.2:
            improvements.append(
                {
                    "bundle_id": bid,
                    "display_name": ba.display_name,
                    "before_daily_high_friction": round(b_rate, 2),
                    "after_daily_high_friction": round(a_rate, 2),
                    "daily_saved": saved,
                }
            )
    improvements.sort(key=lambda x: float(x["daily_saved"]), reverse=True)

    return DriftReport(
        before_days=before.days,
        after_days=after.days,
        before_daily_opens=round(before.total_opens / max(before.days, 0.1), 1),
        after_daily_opens=round(after.total_opens / max(after.days, 0.1), 1),
        before_daily_friction=b_daily_f,
        after_daily_friction=a_daily_f,
        friction_delta_pct=delta_pct,
        before_homescreen_share=_share(before, hs_keys),
        after_homescreen_share=_share(after, hs_keys),
        before_applib_share=_share(before, applib_keys),
        after_applib_share=_share(after, applib_keys),
        top_improvements=improvements[:10],
    )
