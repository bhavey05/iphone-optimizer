"""Canonical iPhone Home Screen layout model and SpringBoard root-archive serializer."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Union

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
    raw: dict[str, Any] | None = None


class WidgetItem(BaseModel):
    kind: Literal["widget"] = "widget"
    display_name: str
    size: WidgetSize = WidgetSize.SMALL
    bundle_id: str | None = None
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
    return isinstance(item, dict) and "iconLists" in item and not is_raw_widget(item)


def is_raw_widget(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return item.get("iconType") == "custom" or "elements" in item or "widgetIdentifier" in item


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
        uid = raw.get("uniqueIdentifier") or raw.get("userSelectedElementIdentifier")
        bid = raw.get("bundleIdentifier") or raw.get("widgetIdentifier")
        dname = raw.get("displayName") or bid or "Widget"
        return WidgetItem(
            display_name=str(dname),
            size=_parse_widget_size(raw),
            bundle_id=str(bid) if bid else None,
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
    dname = str(raw.get("displayName") or names.get(bid, bid))
    return AppItem(bundle_id=bid, display_name=dname, raw=dict(raw))


def from_icon_state(
    raw_state: Any,
    installed_apps: dict[str, dict[str, Any]] | None = None,
) -> LayoutState:
    """Convert SpringBoard getIconState (list or root-archive dict) into LayoutState."""
    names = {
        b: str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or b)
        for b, meta in (installed_apps or {}).items()
    }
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


def placed_bundle_ids(state: LayoutState) -> set[str]:
    placed: set[str] = set()
    for item in state.dock:
        if isinstance(item, AppItem):
            placed.add(item.bundle_id)
        elif isinstance(item, FolderItem):
            placed.update(a.bundle_id for a in item.all_apps)
    for page in state.pages:
        for item in page:
            if isinstance(item, AppItem):
                placed.add(item.bundle_id)
            elif isinstance(item, FolderItem):
                placed.update(a.bundle_id for a in item.all_apps)
    return placed


def can_place(bundle_id: str, installed_apps: dict[str, dict[str, Any]]) -> bool:
    meta = installed_apps.get(bundle_id)
    return meta is not None and bundle_id not in NEVER_ON_HOME_SCREEN and "hidden" not in (meta.get("SBAppTags") or [])


def pin_apps(page: list[GridItem], first_cell: int) -> dict[str, int]:
    """Fix apps below the cells reserved for widgets. SpringBoard has no known key for a new folder."""
    return {item.bundle_id: first_cell + i for i, item in enumerate(page) if isinstance(item, AppItem)} if first_cell else {}


class LayoutChanges(BaseModel):
    """Readable difference between the iPhone's current layout and a target layout."""

    moves: list[str] = Field(default_factory=list)
    to_app_library: list[str] = Field(default_factory=list)
    removed_folders: list[str] = Field(default_factory=list)
    unavailable: list[str] = Field(default_factory=list)

    def lines(self) -> list[str]:
        out = list(self.moves)
        for label, names in (
            ("Moves to App Library", self.to_app_library),
            ("Folders removed", self.removed_folders),
            ("Skipped, not available on this iPhone", self.unavailable),
        ):
            if names:
                out.append(f"{label} ({len(names)}): {', '.join(names)}")
        return out or ["No apps change place."]


def layout_changes(before: LayoutState, after: LayoutState, unavailable: list[str] | None = None) -> LayoutChanges:
    def locate(state: LayoutState) -> tuple[dict[str, tuple[str, str]], set[str]]:
        places: dict[str, tuple[str, str]] = {}
        folders: set[str] = set()
        for where, row in [("Dock", state.dock), *((f"Page {i + 1}", page) for i, page in enumerate(state.pages))]:
            for item in row:
                if isinstance(item, AppItem):
                    places[item.bundle_id] = (item.display_name or item.bundle_id, where)
                elif isinstance(item, FolderItem):
                    folders.add(item.display_name)
                    for app in item.all_apps:
                        places[app.bundle_id] = (app.display_name or app.bundle_id, f"{item.display_name} folder, {where}")
        return places, folders

    old, old_folders = locate(before)
    new, new_folders = locate(after)
    return LayoutChanges(
        moves=[
            f"{name}: {old[bid][1] if bid in old else 'App Library'} -> {where}"
            for bid, (name, where) in new.items() if bid not in old or old[bid][1] != where
        ],
        to_app_library=sorted((name for bid, (name, _) in old.items() if bid not in new), key=str.casefold),
        removed_folders=sorted(old_folders - new_folders, key=str.casefold),
        unavailable=unavailable or [],
    )


def preserve_widgets(target: LayoutState, before: LayoutState) -> LayoutState:
    """Keep configured widgets on trailing pages instead of dropping them during a bulk write."""
    existing = [item for page in target.pages for item in page if isinstance(item, WidgetItem)]
    preserved: list[list[GridItem]] = []
    for page in before.pages:
        widgets: list[GridItem] = []
        for item in page:
            if not isinstance(item, WidgetItem):
                continue
            if item in existing:
                existing.remove(item)
            else:
                widgets.append(item)
        if widgets:
            preserved.append(widgets)
    return target.model_copy(update={"pages": target.pages + preserved})


def layout_matches(expected: LayoutState, actual: LayoutState) -> bool:
    """Compare positions and folder membership, ignoring device-supplied display metadata."""
    def position(item: GridItem):
        if isinstance(item, AppItem):
            return item.bundle_id
        if isinstance(item, FolderItem):
            return (item.display_name, [[app.bundle_id for app in page] for page in item.pages])
        return ("widget", item.bundle_id, item.size)

    def signature(state: LayoutState):
        return [[position(item) for item in row] for row in [state.dock, *state.pages]]

    return signature(expected) == signature(actual)


def library_from_installed(state: LayoutState, installed_apps: dict[str, dict[str, Any]]) -> list[AppItem]:
    """Compute the App Library ('ignored') list: installed minus placed minus system/hidden."""
    placed = placed_bundle_ids(state)
    out: list[AppItem] = []
    for bid, meta in sorted(
        installed_apps.items(),
        key=lambda kv: str(kv[1].get("CFBundleDisplayName") or kv[0]).lower(),
    ):
        tags = meta.get("SBAppTags") or []
        if bid in placed or bid in NEVER_ON_HOME_SCREEN or "hidden" in tags:
            continue
        name = str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or bid)
        out.append(AppItem(bundle_id=bid, display_name=name))
    return out


def _item_to_modern(item: GridItem) -> Any:
    if isinstance(item, AppItem):
        return item.bundle_id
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
        base = {k: v for k, v in (item.raw or {}).items() if k != "iconLists"}
        base["displayName"] = item.display_name
        icon_lists = [[a.bundle_id for a in p] for p in item.pages if p]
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
            _register_app(item.bundle_id, "Dock")
        elif isinstance(item, FolderItem):
            for pi, fp in enumerate(item.pages):
                if len(fp) > folder_page_capacity:
                    errors.append(f"Dock folder '{item.display_name}' page {pi+1} has {len(fp)} apps (max {folder_page_capacity}).")
                for a in fp:
                    _register_app(a.bundle_id, f"Dock folder '{item.display_name}'")

    for p_idx, page in enumerate(state.pages):
        used_slots = 0
        for item in page:
            if isinstance(item, WidgetItem):
                used_slots += item.size.slot_cost
            elif isinstance(item, AppItem):
                used_slots += 1
                _register_app(item.bundle_id, f"Page {p_idx+1}")
            elif isinstance(item, FolderItem):
                used_slots += 1
                if not item.all_apps:
                    errors.append(f"Empty folder '{item.display_name}' on Page {p_idx+1}.")
                for fi, fp in enumerate(item.pages):
                    if len(fp) > folder_page_capacity:
                        errors.append(f"Folder '{item.display_name}' page {fi+1} has {len(fp)} apps (max {folder_page_capacity}).")
                    for a in fp:
                        _register_app(a.bundle_id, f"Folder '{item.display_name}' on Page {p_idx+1}")
        if used_slots > page_capacity:
            errors.append(f"Page {p_idx+1} uses {used_slots} slots (max {page_capacity}).")

    for a in state.app_library:
        _register_app(a.bundle_id, "App Library")

    if expected_bundles is not None:
        missing = sorted(expected_bundles - seen_apps - NEVER_ON_HOME_SCREEN)
        if missing:
            errors.append(f"Missing {len(missing)} apps from layout+library: {', '.join(missing[:5])}")

    return errors
