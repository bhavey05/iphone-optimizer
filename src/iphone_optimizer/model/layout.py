"""Canonical iPhone Home Screen layout model and SpringBoard root-archive serializer."""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Iterator, Literal, Union

from pydantic import BaseModel, Field

NEVER_ON_HOME_SCREEN: set[str] = {
    "com.apple.FTMInternal",
    "com.apple.Posters.ImagePlaygroundPosterApp",
    "com.apple.PreviewShell",
    "com.apple.TVRemoteApp",
    "com.apple.sidecar",
    "com.apple.webapp",
    "com.apple.appleseed.FeedbackAssistant",
}
MAX_PAGES = 15
SAFARI = "com.apple.mobilesafari"


class WidgetSize(str, Enum):
    SMALL = "small"    # 2x2 = 4 cells
    MEDIUM = "medium"  # 4x2 = 8 cells
    LARGE = "large"    # 4x4 = 16 cells

    @property
    def slot_cost(self) -> int:
        return {"small": 4, "medium": 8, "large": 16}[self.value]


class AppItem(BaseModel):
    kind: Literal["app"] = "app"
    bundle_id: str
    display_name: str = ""
    # Set for a second icon of an app. Also set for a web app or web clip, which a write can move but not create.
    item_id: str | None = None
    raw: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return self.item_id or self.bundle_id


class WidgetItem(BaseModel):
    kind: Literal["widget"] = "widget"
    display_name: str
    size: WidgetSize = WidgetSize.SMALL
    bundle_id: str | None = None
    app_id: str | None = None  # The app that owns it. A stack from several apps has none.
    unique_identifier: str | None = None
    raw: dict[str, Any] | None = None


class FolderItem(BaseModel):
    kind: Literal["folder"] = "folder"
    display_name: str
    pages: list[list[AppItem]] = Field(default_factory=list)
    raw: dict[str, Any] | None = None

    @property
    def all_apps(self) -> list[AppItem]:
        return [a for p in self.pages for a in p]


class SmartStackSpec(BaseModel):
    """Specification for a widget or Smart Stack to create/merge via iPhone Mirroring."""

    slot_name: str  # e.g. "top_left" or "top_right"
    size: WidgetSize = WidgetSize.SMALL
    widgets: list[str] = Field(default_factory=list)  # Widget gallery search names, top-most first


GridItem = Union[AppItem, WidgetItem, FolderItem]


class LayoutState(BaseModel):
    dock: list[AppItem | FolderItem] = Field(default_factory=list)
    pages: list[list[GridItem]] = Field(default_factory=list)
    app_library: list[AppItem] = Field(default_factory=list)
    # Optional per-page fixed grid cell pins ({bundle_id_or_id: cell_index}) for gaps (iOS 18+/26+)
    pins: list[dict[str, int]] = Field(default_factory=list)
    # 0-based page indices intended to be hidden in Edit Pages (via Mirroring)
    hidden_pages: list[int] = Field(default_factory=list)
    # New Smart Stacks to build via Mirroring (cannot be synthesized by setIconState)
    smart_stacks_to_create: list[SmartStackSpec] = Field(default_factory=list)


def is_raw_folder(item: Any) -> bool:
    """Widgets and second app icons also have an iconLists key, so that key alone does not make a folder."""
    if not isinstance(item, dict) or is_raw_widget(item):
        return False
    return "folder" in (item.get("listType"), item.get("iconType")) or (
        "iconLists" in item and not item.get("bundleIdentifier") and not item.get("displayIdentifier")
    )


def is_raw_widget(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return item.get("iconType") == "custom" or any(key in item for key in ("elements", "elementType", "widgetIdentifier"))


def app_name(meta: dict[str, Any], fallback: str) -> str:
    """Some names start with an invisible text direction mark, which breaks sorting."""
    return str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or fallback).strip("\u200e\u200f ")


def truncate_dates_to_seconds(obj: Any) -> Any:
    """iOS 18+/26+ SpringBoard rejects high-precision microsecond dates in setIconState."""
    if isinstance(obj, datetime):
        return obj.replace(microsecond=0)
    if isinstance(obj, list):
        return [truncate_dates_to_seconds(x) for x in obj]
    if isinstance(obj, dict):
        return {k: truncate_dates_to_seconds(v) for k, v in obj.items()}
    return obj


def _parse_widget_size(raw: dict[str, Any]) -> WidgetSize:
    gs = str(raw.get("gridSize") or "").lower()
    if "large" in gs:
        return WidgetSize.LARGE
    if "medium" in gs:
        return WidgetSize.MEDIUM
    return WidgetSize.SMALL


def _raw_to_item(raw: Any, names: dict[str, str] | None = None) -> GridItem:
    names = names or {}
    if isinstance(raw, str):
        return AppItem(bundle_id=raw, display_name=names.get(raw, raw))
    if is_raw_widget(raw):
        # The selected element changes when the user swipes through a Smart Stack.
        uid = raw.get("uniqueIdentifier") or raw.get("displayIdentifier") or raw.get("userSelectedElementIdentifier")
        bid = raw.get("bundleIdentifier") or raw.get("widgetIdentifier")
        owners = {part.get("containerBundleIdentifier"): None for part in raw.get("elements") or [raw] if isinstance(part, dict)}
        dname = raw.get("displayName") or " + ".join(filter(None, map(names.get, owners))) or bid or "Widget"
        return WidgetItem(
            display_name=str(dname),
            size=_parse_widget_size(raw),
            bundle_id=str(bid) if bid else None,
            app_id=next(iter(owners)) if len(owners) == 1 else None,
            unique_identifier=str(uid) if uid else None,
            raw=dict(raw),
        )
    if is_raw_folder(raw):
        dname = str(raw.get("displayName") or raw.get("defaultDisplayName") or "Folder")
        pages: list[list[AppItem]] = []
        for subpage in raw.get("iconLists", []):
            apps = [
                _raw_to_item(x, names)
                for x in subpage
                if not is_raw_widget(x) and not is_raw_folder(x)
            ]
            pages.append([a for a in apps if isinstance(a, AppItem)])
        return FolderItem(display_name=dname, pages=pages, raw=dict(raw))
    bid = str(raw.get("bundleIdentifier") or raw.get("displayIdentifier") or "")
    own_id = str(raw.get("displayIdentifier") or bid)
    dname = app_name({"CFBundleDisplayName": raw.get("displayName")}, names.get(bid, bid))
    # An offloaded app also has no bundle ID, but it is in the list of installed apps.
    if own_id == bid and "webClipURL" not in raw and (raw.get("bundleIdentifier") or not names or bid in names):
        return AppItem(bundle_id=bid, display_name=dname, raw=dict(raw))
    if "webClipURL" in raw or raw.get("displayName") or bid == SAFARI:
        # A web app carries its browser's bundle ID, but it is not a second icon of the browser.
        bid, dname = own_id, dname if raw.get("displayName") else "Web app"
    return AppItem(bundle_id=bid, display_name=dname, item_id=own_id, raw=dict(raw))


def from_icon_state(
    raw_state: Any,
    installed_apps: dict[str, dict[str, Any]] | None = None,
) -> LayoutState:
    """Convert SpringBoard getIconState (list or root-archive dict) into LayoutState."""
    names = {b: app_name(meta, b) for b, meta in (installed_apps or {}).items()}
    if isinstance(raw_state, dict) and "iconLists" in raw_state:
        dock_raw = raw_state.get("buttonBar", [])
        pages_raw = raw_state.get("iconLists", [])
        ignored_raw = raw_state.get("ignored", [])
        dock = [x for x in (_raw_to_item(i, names) for i in dock_raw) if isinstance(x, (AppItem, FolderItem))]
        pages = [[_raw_to_item(i, names) for i in p] for p in pages_raw]
        app_lib = [x for x in (_raw_to_item(i, names) for i in ignored_raw) if isinstance(x, AppItem)]
        return LayoutState(dock=dock, pages=pages, app_library=app_lib)

    if isinstance(raw_state, list) and raw_state:
        dock_raw = raw_state[0]
        pages_raw = raw_state[1:]
        dock = [x for x in (_raw_to_item(i, names) for i in dock_raw) if isinstance(x, (AppItem, FolderItem))]
        pages = [[_raw_to_item(i, names) for i in p] for p in pages_raw]
        state = LayoutState(dock=dock, pages=pages)
        if installed_apps:
            state.app_library = library_from_installed(state, installed_apps)
        return state

    return LayoutState()


def app_icons(state: LayoutState) -> Iterator[AppItem]:
    """Every app icon in reading order, including those in folders."""
    for item in (item for row in [state.dock, *state.pages] for item in row):
        if isinstance(item, AppItem):
            yield item
        elif isinstance(item, FolderItem):
            yield from item.all_apps


def placed_bundle_ids(state: LayoutState) -> set[str]:
    """Apps whose main icon is on the Home Screen. A second icon does not count: the main one can be in App Library."""
    return {icon.bundle_id for icon in app_icons(state) if not icon.item_id}


def can_place(bundle_id: str, installed_apps: dict[str, dict[str, Any]]) -> bool:
    meta = installed_apps.get(bundle_id)
    return (
        meta is not None and bundle_id not in NEVER_ON_HOME_SCREEN and "hidden" not in (meta.get("SBAppTags") or [])
        and not meta.get("IsDemotedApp")  # Offloaded, so tapping it would only start a download.
    )


def pin_apps(page: list[GridItem], first_cell: int) -> dict[str, int]:
    """Fix apps below the cells reserved for widgets. SpringBoard has no known key for a new folder."""
    return {item.key: first_cell + i for i, item in enumerate(page) if isinstance(item, AppItem)} if first_cell else {}


def widget_key(item: WidgetItem) -> tuple[str | None, str | None, WidgetSize]:
    return item.unique_identifier, item.bundle_id, item.size


class LayoutChanges(BaseModel):
    """Readable difference between the iPhone's current layout and a target layout."""

    moves: list[str] = Field(default_factory=list)
    renumbered: list[str] = Field(default_factory=list)
    to_app_library: list[str] = Field(default_factory=list)
    duplicates: list[str] = Field(default_factory=list)
    removed_folders: list[str] = Field(default_factory=list)
    unavailable: list[str] = Field(default_factory=list)

    def lines(self) -> list[str]:
        out = []
        for label, names in (
            ("Moves to App Library", self.to_app_library),
            ("Duplicate icons removed", self.duplicates),
            ("Folders removed", self.removed_folders),
            ("Skipped, not available on this iPhone", self.unavailable),
        ):
            if names:
                out.append(f"{label} ({len(names)}): {', '.join(names)}")
        if self.renumbered:
            out += self.renumbered
        return out + self.moves or ["No apps change place."]


def layout_changes(before: LayoutState, after: LayoutState, unavailable: list[str] | None = None, same_pages: bool = True) -> LayoutChanges:
    def locate(state: LayoutState) -> tuple[dict[Any, tuple[str, int, str]], set[str]]:
        """Name, page (0 is the Dock) and folder of each item, and the folder names."""
        places: dict[Any, tuple[str, int, str]] = {}
        folders: set[str] = set()
        for number, row in enumerate([state.dock, *state.pages]):
            for item in row:
                if isinstance(item, AppItem):
                    places[item.key] = (item.display_name or item.bundle_id, number, "")
                elif isinstance(item, WidgetItem):
                    places[widget_key(item)] = (f"{item.display_name} widget", number, "")
                elif isinstance(item, FolderItem):
                    folders.add(item.display_name)
                    for app in item.all_apps:
                        places[app.key] = (app.display_name or app.bundle_id, number, f"{item.display_name} folder, ")
        return places, folders

    old, old_folders = locate(before)
    new, new_folders = locate(after)
    # The page that keeps most items of an old page is that page, even if a new page before it changes its number.
    came_from = {0: 0, 1: 1}
    if not same_pages:
        came_from = {number: number for number in range(min(len(before.pages), len(after.pages)) + 1)}
    for (now, was), _ in Counter((place[1], old[key][1]) for key, place in new.items() if key in old).most_common():
        if now > 1 and was > 1 and now not in came_from and was not in came_from.values():
            came_from[now] = was

    runs: list[list[int]] = []
    for now, was in sorted(came_from.items()):
        if runs and runs[-1][1] == was - 1 and runs[-1][2] == now - was:
            runs[-1][1] = was
        else:
            runs.append([was, was, now - was])

    def label(place: tuple[str, int, str], page: str = "Page") -> str:
        return place[2] + (f"{page} {place[1]}" if place[1] else "Dock")

    app_of = {icon.key: icon.bundle_id for state in (before, after) for icon in app_icons(state)}
    shown = {icon.bundle_id for icon in app_icons(after)}
    gone = sorted(((place[0], app_of.get(key) in shown) for key, place in old.items() if key not in new), key=lambda item: item[0].casefold())
    # An app whose main icon takes the place of its second icon does not move.
    replaced = {(app_of.get(key), *place[1:]) for key, place in old.items() if key not in new}

    def moved(key: Any, place: tuple[str, int, str]) -> bool:
        here = came_from.get(place[1]), place[2]
        return (key not in old or old[key][1:] != here) and (app_of.get(key), *here) not in replaced

    return LayoutChanges(
        moves=[
            f"{place[0]}: {label(old[key]) if key in old else 'App Library'} -> {label(place, 'Page' if place[1] in came_from else 'new Page')}"
            for key, place in new.items() if moved(key, place)
        ],
        renumbered=[
            f"Page {a} becomes Page {a + by}" if a == b else f"Pages {a} to {b} become Pages {a + by} to {b + by}"
            for a, b, by in runs if by
        ],
        to_app_library=list(dict.fromkeys(name for name, elsewhere in gone if not elsewhere)),
        duplicates=[name for name, elsewhere in gone if elsewhere],
        removed_folders=sorted(old_folders - new_folders, key=str.casefold),
        unavailable=unavailable or [],
    )


def preserve_items(target: LayoutState, before: LayoutState) -> LayoutState:
    """Give the target's items the phone's own data, and keep widgets it does not name on trailing pages."""
    left = [[item for item in page if isinstance(item, WidgetItem)] for page in before.pages]
    apps = {icon.key: icon.raw for icon in app_icons(before)}

    def from_phone(item: GridItem) -> GridItem:
        if isinstance(item, AppItem):
            return item.model_copy(update={"raw": apps.get(item.key)})
        if isinstance(item, FolderItem):
            return item.model_copy(update={"pages": [[from_phone(app) for app in page] for page in item.pages]})
        for page in left:
            for i, widget in enumerate(page):
                if widget_key(widget) == widget_key(item):
                    return page.pop(i)
        return item

    dock, *pages = [[from_phone(item) for item in row] for row in [target.dock, *target.pages]]
    return target.model_copy(update={"dock": dock, "pages": pages + [page for page in left if page]})


def positions(state: LayoutState, widget: Callable[[WidgetItem], Any] = widget_key) -> list[list[Any]]:
    """What is where, ignoring display metadata from the phone."""
    def position(item: GridItem) -> Any:
        if isinstance(item, AppItem):
            return item.key
        if isinstance(item, FolderItem):
            return "folder", item.display_name, [[app.key for app in page] for page in item.pages]
        return "widget", widget(item)

    return [[position(item) for item in row] for row in [state.dock, *state.pages]]


def fingerprint(state: LayoutState) -> str:
    return hashlib.sha256(repr(positions(state)).encode()).hexdigest()


def layout_matches(expected: LayoutState, actual: LayoutState) -> bool:
    """Compare a layout with one read back.

    iOS can give a widget a new ID, move it to fill a gap on its page, or show a web clip it did not report before.
    """
    known = {icon.key for icon in app_icons(expected)}
    new_clips = {icon.key for icon in app_icons(actual) if "webClipURL" in (icon.raw or {})} - known

    def settled(state: LayoutState) -> list[Any]:
        rows = positions(state, lambda item: (item.bundle_id or "", item.size.value))
        rows = [([x for x in row if x[0] != "widget" and not (isinstance(x, str) and x in new_clips)], sorted(x for x in row if x[0] == "widget")) for row in rows]
        return rows[:1] + [row for row in rows[1:] if any(row)]

    return settled(expected) == settled(actual)


def library_from_installed(state: LayoutState, installed_apps: dict[str, dict[str, Any]]) -> list[AppItem]:
    """Compute the App Library ('ignored') list: installed minus placed minus system/hidden."""
    placed = placed_bundle_ids(state)
    out: list[AppItem] = []
    for bid, meta in sorted(
        installed_apps.items(),
        key=lambda kv: app_name(kv[1], kv[0]).lower(),
    ):
        tags = meta.get("SBAppTags") or []
        if bid in placed or bid in NEVER_ON_HOME_SCREEN or "hidden" in tags:
            continue
        out.append(AppItem(bundle_id=bid, display_name=app_name(meta, bid)))
    return out


def _item_to_modern(item: GridItem) -> Any:
    if isinstance(item, AppItem):
        return truncate_dates_to_seconds(item.raw or {"bundleIdentifier": item.bundle_id, "displayIdentifier": item.key})
    if isinstance(item, WidgetItem):
        if item.raw:
            out = {k: v for k, v in item.raw.items() if k != "iconLists"}
            # Preserve configured widget settings by restoring uniqueIdentifier
            if (
                "uniqueIdentifier" not in out
                and out.get("userSelectedElementIdentifier")
                and "elements" not in out
            ):
                out["uniqueIdentifier"] = out["userSelectedElementIdentifier"]
            return truncate_dates_to_seconds(out)
        raise ValueError(
            f"Widget '{item.display_name}' has no existing SpringBoard raw payload; "
            "new widgets must be created via the Mirroring pass, not setIconState."
        )
    if isinstance(item, FolderItem):
        base = {k: v for k, v in (item.raw or {}).items() if k not in ("iconLists", "iconType")}
        # iOS 27 drops a folder that is not marked this way, without an error.
        base |= {"displayName": item.display_name, "listType": "folder"}
        icon_lists = [[_item_to_modern(a) for a in p] for p in item.pages if p]
        base["iconLists"] = icon_lists
        if "listUniqueIdentifiers" in base:
            ids = list(base["listUniqueIdentifiers"])
            base["listUniqueIdentifiers"] = (ids + [str(uuid.uuid4()).upper() for _ in range(len(icon_lists))])[: len(icon_lists)]
        return truncate_dates_to_seconds(base)
    raise TypeError(f"Unsupported GridItem: {type(item)}")


def to_root_archive(
    state: LayoutState,
    installed_apps: dict[str, dict[str, Any]] | None = None,
    columns: int = 4,
    rows: int = 6,
) -> dict[str, Any]:
    """Serialize LayoutState to SpringBoard's root-archive dict (preserves App Library, widgets, and gaps)."""
    library = list(state.app_library)
    if installed_apps:
        known = {a.bundle_id for a in library}
        for missing in library_from_installed(state, installed_apps):
            if missing.bundle_id not in known:
                library.append(missing)
                known.add(missing.bundle_id)

    archive: dict[str, Any] = {
        "buttonBar": [_item_to_modern(x) for x in state.dock],
        "iconLists": [[_item_to_modern(x) for x in page] for page in state.pages],
        "ignored": [a.bundle_id for a in library],
    }

    if state.pins and any(state.pins):
        page_ids = [str(uuid.uuid4()).upper() for _ in archive["iconLists"]]
        archive["listUniqueIdentifiers"] = page_ids
        archive["listMetadata"] = {
            page_ids[i]: {
                "fixedLocations": dict(pin_map),
                "fixedLocationsGridColumns": columns,
                "fixedLocationsGridRows": rows,
            }
            for i, pin_map in enumerate(state.pins)
            if pin_map and i < len(page_ids)
        }

    return truncate_dates_to_seconds(archive)


def restorable(backup: LayoutState, current: LayoutState, installed_apps: dict[str, dict[str, Any]]) -> LayoutState:
    """The saved layout without apps deleted since. A web clip cannot be created again or moved to App Library, so today's stay."""
    clips = {icon.key: icon for icon in app_icons(current) if icon.item_id == icon.bundle_id}

    def keep(row: list[Any]) -> list[Any]:
        out = []
        for item in row:
            if isinstance(item, AppItem):
                out += [item] if (item.key in clips if item.item_id == item.bundle_id else item.bundle_id in installed_apps) else []
            elif isinstance(item, FolderItem):
                if pages := [page for page in map(keep, item.pages) if page]:
                    out.append(item.model_copy(update={"pages": pages}))
            else:
                out.append(item)
        return out

    dock, *pages = [keep(row) for row in [backup.dock, *backup.pages]]
    named = {icon.key for icon in app_icons(backup)}
    added = [icon for key, icon in clips.items() if key not in named]
    return backup.model_copy(update={"dock": dock, "pages": [page for page in [*pages, added] if page]})


def validate_layout(
    state: LayoutState,
    expected_bundles: set[str] | None = None,
    max_dock: int = 4,
    page_capacity: int = 24,
    folder_page_capacity: int = 9,
) -> list[str]:
    """Return a list of validation errors (empty list == safe to apply)."""
    errors: list[str] = []
    if len(state.dock) > max_dock:
        errors.append(f"Dock has {len(state.dock)} items (max {max_dock}).")
    if len(state.pages) > MAX_PAGES:
        errors.append(f"The layout needs {len(state.pages)} pages, but an iPhone has {MAX_PAGES}. Move some apps to App Library first.")

    seen_apps: set[str] = set()

    def _register_app(bid: str, where: str) -> None:
        if not bid:
            errors.append(f"Empty bundle_id in {where}.")
            return
        if bid in seen_apps:
            errors.append(f"Duplicate app '{bid}' found in {where}.")
        seen_apps.add(bid)

    for item in state.dock:
        if isinstance(item, AppItem):
            _register_app(item.key, "Dock")
        elif isinstance(item, FolderItem):
            for pi, fp in enumerate(item.pages):
                if len(fp) > folder_page_capacity:
                    errors.append(f"Dock folder '{item.display_name}' page {pi+1} has {len(fp)} apps (max {folder_page_capacity}).")
                for a in fp:
                    _register_app(a.key, f"Dock folder '{item.display_name}'")

    for p_idx, page in enumerate(state.pages):
        used_slots = 0
        for item in page:
            if isinstance(item, WidgetItem):
                used_slots += item.size.slot_cost
            elif isinstance(item, AppItem):
                used_slots += 1
                _register_app(item.key, f"Page {p_idx+1}")
            elif isinstance(item, FolderItem):
                used_slots += 1
                if not item.all_apps:
                    errors.append(f"Empty folder '{item.display_name}' on Page {p_idx+1}.")
                for fi, fp in enumerate(item.pages):
                    if len(fp) > folder_page_capacity:
                        errors.append(f"Folder '{item.display_name}' page {fi+1} has {len(fp)} apps (max {folder_page_capacity}).")
                    for a in fp:
                        _register_app(a.key, f"Folder '{item.display_name}' on Page {p_idx+1}")
        if used_slots > page_capacity:
            errors.append(f"Page {p_idx+1} uses {used_slots} slots (max {page_capacity}).")

    for a in state.app_library:
        _register_app(a.bundle_id, "App Library")

    if expected_bundles is not None:
        missing = sorted(expected_bundles - seen_apps - NEVER_ON_HOME_SCREEN)
        if missing:
            errors.append(f"Missing {len(missing)} apps from layout+library: {', '.join(missing[:5])}")

    return errors
