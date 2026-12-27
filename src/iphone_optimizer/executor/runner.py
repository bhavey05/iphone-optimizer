"""Checkpointed, resumable transactional executor for Hybrid / Mirror / Lockdown runs."""

from __future__ import annotations

import asyncio
import fcntl
import json
import plistlib
import re
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator

from pydantic import BaseModel, Field

from ..model.layout import (
    AppItem,
    FolderItem,
    LayoutChanges,
    LayoutState,
    WidgetItem,
    from_icon_state,
    layout_matches,
    preserve_items,
)
from ..optimizer.engine import OptimizationPlan
from ..transports.lockdown import LockdownTransport
from ..transports.mirror import (
    DOCK_Y,
    GRID_COL_X,
    GRID_ROW_Y,
    WIDGET_SLOT_TOP_LEFT,
    WIDGET_SLOT_TOP_RIGHT,
    HumanActionRequired,
    MirrorTransport,
    OnChange,
    PauseReason,
)
from ..transports.negotiator import ExecutionMode, TransportPlan

DEFAULT_STATE_DIR = Path.home() / ".iphone-optimizer"


def check_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Expected a run or backup ID, not a path.")
    return value


def write_atomic(path: Path, data: bytes) -> None:
    """Replace a file in one step, so a crash never leaves a half-written checkpoint or backup."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".", delete=False) as stream:
        stream.write(data)
    Path(stream.name).replace(path)


@contextmanager
def exclusive(state_dir: Path) -> Iterator[None]:
    """Allow one live change at a time across the app, CLI and MCP server. The OS drops the lock on a crash."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state_dir / "lock").open("w") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another layout change is in progress. Wait for it to finish, then try again.") from exc
        yield


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"


class RunStatus(str, Enum):
    DRY_RUN = "dry_run"
    RUNNING = "running"
    PAUSED_FOR_HUMAN = "paused_for_human"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"


# A run still marked RUNNING was killed: resume_run holds the lock when it checks this.
RESUMABLE = (RunStatus.PAUSED_FOR_HUMAN, RunStatus.INTERRUPTED, RunStatus.RUNNING)


class ExecutionStep(BaseModel):
    id: str
    kind: str  # backup | lockdown_apply | mirror_pull_app | mirror_create_stack | mirror_rename_folder | mirror_hide_pages | verify
    description: str
    params: dict[str, Any] = Field(default_factory=dict)
    status: StepStatus = StepStatus.PENDING
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class RunRecord(BaseModel):
    run_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    mode: ExecutionMode
    lockdown_udid: str | None = None
    status: RunStatus = RunStatus.RUNNING
    backup_dir: str | None = None
    pause_reason: str | None = None
    pause_guidance: str | None = None
    manual_followups: list[str] = Field(default_factory=list)
    plan: OptimizationPlan
    changes: LayoutChanges | None = None
    layout_before: LayoutState | None = Field(default=None, exclude=True)
    installed: dict[str, dict[str, Any]] = Field(default_factory=dict, exclude=True)
    steps: list[ExecutionStep] = Field(default_factory=list)


def compile_steps(plan: OptimizationPlan, transport: TransportPlan) -> list[ExecutionStep]:
    """Compile an OptimizationPlan into idempotent, resumable execution steps."""
    steps: list[ExecutionStep] = []
    idx = 0

    def add(kind: str, description: str, params: dict[str, Any] | None = None) -> None:
        nonlocal idx
        idx += 1
        steps.append(ExecutionStep(id=f"step-{idx:02d}", kind=kind, description=description, params=params or {}))

    target = plan.target_layout

    # 1. Always back up first
    add(
        "backup",
        "Save the current icon archive and plan" if transport.uses_lockdown else "Save visible labels and plan (not a restorable archive)",
        {"uses_lockdown": transport.uses_lockdown, "uses_mirror": transport.uses_mirror},
    )

    # 2. Bulk app/Dock/folder/gap placement
    if transport.uses_lockdown:
        add(
            "lockdown_apply",
            "Replace the Dock and Page 1; keep Page 1 widgets on top, put what no longer fits on Page 2 and keep the other pages"
            if plan.keep_pages else "Replace the Dock and pages; keep every widget, and move the apps with no place on them to App Library",
            {"reserve_widget_gap": bool(target.smart_stacks_to_create)},
        )
    elif transport.uses_mirror:
        # Cable-free Mirroring-only placement of Page 1 apps & Dock
        page1 = target.pages[0] if target.pages else []
        start_row = 2 if target.smart_stacks_to_create else 0
        for i, item in enumerate(page1):
            r = start_row + (i // 4)
            c = i % 4
            if r >= len(GRID_ROW_Y):
                break
            tx, ty = GRID_COL_X[c], GRID_ROW_Y[r]
            if isinstance(item, AppItem):
                add(
                    "mirror_pull_app",
                    f"Pull '{item.display_name}' from App Library to Page 1 ({r+1},{c+1})",
                    {"app_name": item.display_name, "bundle_id": item.bundle_id, "x": tx, "y": ty},
                )
            elif isinstance(item, FolderItem):
                for ai, app in enumerate(item.all_apps):
                    add(
                        "mirror_pull_app",
                        f"Place '{app.display_name}' into folder '{item.display_name}' ({r+1},{c+1})",
                        {"app_name": app.display_name, "bundle_id": app.bundle_id, "x": tx, "y": ty, "merge": ai > 0},
                    )
                add(
                    "mirror_rename_folder",
                    f"Rename folder at ({r+1},{c+1}) to '{item.display_name}'",
                    {"x": tx, "y": ty, "name": item.display_name},
                )
        for di, ditem in enumerate(target.dock[:4]):
            if isinstance(ditem, AppItem):
                add(
                    "mirror_pull_app",
                    f"Place '{ditem.display_name}' in Dock slot {di+1}",
                    {"app_name": ditem.display_name, "bundle_id": ditem.bundle_id, "x": GRID_COL_X[di], "y": DOCK_Y},
                )

    # 3. Smart Stack widget creation (ONLY Mirroring can synthesize new widgets/stacks!)
    if transport.uses_mirror and target.smart_stacks_to_create:
        for stack in target.smart_stacks_to_create:
            slot_pt = WIDGET_SLOT_TOP_LEFT if stack.slot_name == "top_left" else WIDGET_SLOT_TOP_RIGHT
            add(
                "mirror_create_stack",
                f"Add widgets for '{stack.slot_name}' ({' + '.join(stack.widgets)}) via Mirroring",
                {"slot_name": stack.slot_name, "widgets": list(stack.widgets), "x": slot_pt[0], "y": slot_pt[1]},
            )

    # 4. Hide original / trailing pages in Edit Pages (ONLY Mirroring can hide pages!)
    if transport.uses_mirror and target.hidden_pages:
        add(
            "mirror_hide_pages",
            f"Hide pages {[p + 1 for p in target.hidden_pages]} in Edit Pages (preserved for instant revert)",
            {"page_indices": list(target.hidden_pages)},
        )

    # 5. Final verification
    add(
        "verify",
        "Check SpringBoard readback and/or visible Mirroring labels",
        {"uses_lockdown": transport.uses_lockdown, "uses_mirror": transport.uses_mirror},
    )
    return steps


class HybridExecutor:
    """Executes compiled steps with disk checkpoints so interrupted runs resume cleanly."""

    def __init__(
        self,
        state_dir: Path = DEFAULT_STATE_DIR,
        lockdown: LockdownTransport | None = None,
        mirror: MirrorTransport | None = None,
    ):
        self.state_dir = state_dir
        self.runs_dir = state_dir / "runs"
        self.backups_dir = state_dir / "backups"
        self.lockdown = lockdown
        self.mirror = mirror
        # A (layout, raw archive, installed apps) read made just before the run, to avoid a second one.
        self.snapshot: tuple[LayoutState, Any, dict[str, dict[str, Any]]] | None = None
        self._installed_cache: dict[str, dict[str, Any]] | None = None
        self._layout_before: LayoutState | None = None

    def _run_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{check_id(run_id)}.json"

    def save_run(self, record: RunRecord) -> Path:
        record.updated_at = datetime.now(timezone.utc)
        p = self._run_path(record.run_id)
        write_atomic(p, record.model_dump_json().encode())
        return p

    def load_run(self, run_id: str) -> RunRecord:
        p = self._run_path(run_id)
        if not p.exists():
            raise FileNotFoundError(f"Run checkpoint '{run_id}' not found in {self.runs_dir}")
        record = RunRecord.model_validate_json(p.read_text())
        if record.run_id != run_id:
            raise ValueError("Run ID does not match the checkpoint.")
        return record

    def latest_run(self) -> RunRecord | None:
        """The most recent live run, if its checkpoint is readable."""
        for path in sorted(self.runs_dir.glob("*.json"), reverse=True):
            try:
                return self.load_run(path.stem)
            except ValueError:
                continue
        return None

    def save_backup(self, backup_id: str, state: LayoutState, raw: Any, udid: str, **meta: Any) -> dict[str, Any]:
        """Save a restorable icon archive. The manifest goes last, so an incomplete backup is never listed."""
        folder = self.backups_dir / check_id(backup_id)
        write_atomic(folder / "layout_before.json", json.dumps(state.model_dump(), default=str, indent=2).encode())
        # Widget payloads can include raw bytes and dates. JSON loses these types.
        write_atomic(folder / "raw_icon_state.plist", plistlib.dumps(raw, fmt=plistlib.FMT_BINARY))
        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "mode": ExecutionMode.LOCKDOWN.value, "lockdown_udid": udid, "lockdown_backup": True, **meta,
        }
        write_atomic(folder / "manifest.json", json.dumps(manifest, indent=2).encode())
        return manifest

    def list_backups(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.backups_dir.exists():
            return out
        for d in sorted(self.backups_dir.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            manifest = d / "manifest.json"
            if not manifest.is_file():
                continue
            entry = {
                "id": d.name,
                "path": str(d),
                "has_lockdown_archive": any((d / f"raw_icon_state.{ext}").is_file() for ext in ("plist", "json")),
                "created_at": d.name,
                "mode": "unknown",
            }
            try:
                meta = dict(json.loads(manifest.read_text()))
                entry |= {k: meta[k] for k in ("created_at", "mode", "lockdown_udid", "reason") if meta.get(k)}
            except (OSError, ValueError, TypeError):
                entry["error"] = "Unreadable manifest"
            out.append(entry)
        return out

    async def execute_plan(
        self,
        plan: OptimizationPlan,
        transport: TransportPlan,
        dry_run: bool = True,
        changes: LayoutChanges | None = None,
    ) -> RunRecord:
        if transport.preview_only and not dry_run:
            raise ValueError("An offline transport preview cannot execute on a device.")
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        steps = compile_steps(plan, transport)
        followups = list(transport.manual_followups)
        if transport.uses_mirror:
            for stack in plan.target_layout.smart_stacks_to_create:
                followups.append(f"Arrange {', '.join(stack.widgets)} at {stack.slot_name}; drag widgets together to stack.")
            followups.append("Check app and widget positions on the iPhone; visible labels cannot verify every placement.")
        target = plan.target_layout
        if transport.uses_lockdown and target.smart_stacks_to_create and any(
            isinstance(item, FolderItem) for page in target.pages[:1] for item in page
        ):
            followups.append("Check that no folder moved into the empty top rows. The readback cannot verify gaps.")
        if transport.uses_lockdown:
            followups.append("An iPhone does not report empty gaps or hidden pages. After this change, gaps close and hidden pages show again. Undo cannot bring them back.")
        record = RunRecord(
            run_id=run_id,
            mode=transport.selected_mode,
            lockdown_udid=transport.lockdown_device.udid if transport.lockdown_device else None,
            status=RunStatus.DRY_RUN if dry_run else RunStatus.RUNNING,
            manual_followups=followups,
            plan=plan,
            changes=changes,
            layout_before=self.snapshot[0] if self.snapshot else None,
            installed=self.snapshot[2] if self.snapshot else {},
            steps=steps,
        )
        if dry_run:
            return record
        with exclusive(self.state_dir):
            self.save_run(record)
            return await self._run_steps(record)

    async def resume_run(self, run_id: str, skip: bool = False) -> RunRecord:
        if self.load_run(run_id).status == RunStatus.COMPLETED:
            return self.load_run(run_id)
        with exclusive(self.state_dir):
            record = self.load_run(run_id)
            if record.status not in RESUMABLE:
                raise ValueError("Only paused or interrupted live runs can resume. Review a new dry-run before using apply --confirm.")
            if skip:
                step = next((s for s in record.steps if s.status not in (StepStatus.COMPLETED, StepStatus.SKIPPED)), None)
                if step is None or record.status != RunStatus.PAUSED_FOR_HUMAN or not step.kind.startswith("mirror_"):
                    raise ValueError("Only a paused Mirroring step can be skipped.")
                step.status = StepStatus.SKIPPED
                step.error = None
                record.manual_followups.append(f"Skipped, finish by hand: {step.description}")
            record.status = RunStatus.RUNNING
            record.pause_reason = None
            record.pause_guidance = None
            self.save_run(record)
            return await self._run_steps(record)

    async def compare_with_phone(self, record: RunRecord) -> str:
        """Read the phone after an interrupted write: applied, unchanged, or different from both layouts."""
        archive = self.backups_dir / record.run_id / "raw_icon_state.plist"
        if self.lockdown is None or not archive.is_file():
            raise RuntimeError("Missing backup or iPhone connection. Start a new apply.")
        before = from_icon_state(plistlib.loads(archive.read_bytes()))
        current, _, self._installed_cache = await self.lockdown.read_layout()
        self._layout_before = before
        if layout_matches(preserve_items(record.plan.target_layout, before), current):
            return "applied"
        return "unchanged" if layout_matches(before, current) else "different"

    async def _run_steps(self, record: RunRecord) -> RunRecord:
        for step in record.steps:
            if step.status in (StepStatus.COMPLETED, StepStatus.SKIPPED):
                continue
            retry = step.status != StepStatus.PENDING
            step.status = StepStatus.RUNNING
            self.save_run(record)
            try:
                step.result = await self._execute_single_step(record, step, retry)
                step.status = StepStatus.COMPLETED
                step.error = None
                self.save_run(record)
            except HumanActionRequired as exc:
                return self._pause(record, step, self._settle_uncertain(record, step) or exc)
            except asyncio.CancelledError:
                self._interrupt(record, step, "Stopped before the step finished.")
                raise
            except Exception as exc:
                # Checks raise RuntimeError or ValueError. Anything else during a write is a lost
                # connection, so the phone may or may not have the new layout.
                if step.kind == "lockdown_apply" and not isinstance(exc, (RuntimeError, ValueError)):
                    self._interrupt(record, step, f"Lost the connection during the write ({type(exc).__name__}).")
                    return record
                if step.kind.startswith("mirror_") and self.mirror is not None and isinstance(exc, (RuntimeError, OSError)):
                    return self._pause(record, step, self._settle_uncertain(record, step) or HumanActionRequired(
                        PauseReason.MIRROIR_UNAVAILABLE, f"{exc} Check iPhone Mirroring, then resume.",
                    ))
                step.status = StepStatus.FAILED
                step.error = str(exc)
                record.status = RunStatus.FAILED
                self.save_run(record)
                return record

        record.status = RunStatus.COMPLETED
        self.save_run(record)
        return record

    def _pause(self, record: RunRecord, step: ExecutionStep, need: HumanActionRequired) -> RunRecord:
        step.status = StepStatus.PAUSED
        step.error = need.guidance
        record.status = RunStatus.PAUSED_FOR_HUMAN
        record.pause_reason = need.reason.value
        record.pause_guidance = need.guidance
        self.save_run(record)
        return record

    def _settle_uncertain(self, record: RunRecord, step: ExecutionStep) -> HumanActionRequired | None:
        """If a gesture stopped halfway, count it as done and ask. Repeating it could add a duplicate."""
        key = {"mirror_pull_app": "placed", "mirror_create_stack": "widgets_added", "mirror_hide_pages": "hidden_pages"}.get(step.kind)
        if key is None or "uncertain" not in step.result:
            return None
        self._tracker(record, step, key)(step.result["uncertain"], True)
        return HumanActionRequired(
            PauseReason.CHECK_PLACEMENT,
            f"This step stopped partway: {step.description}. Check the iPhone, finish it by hand if needed, then resume.",
        )

    def _interrupt(self, record: RunRecord, step: ExecutionStep, error: str) -> None:
        step.status = StepStatus.INTERRUPTED
        step.error = error
        record.status = RunStatus.INTERRUPTED
        record.pause_guidance = "Reconnect the iPhone, then resume. The run checks what was applied before it continues."
        self.save_run(record)

    async def _on_screen(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run blocking gestures in a thread. On cancel, wait until the finger is up before returning."""
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self.mirror.cancel()
            await asyncio.wait([task])
            if not task.cancelled():
                task.exception()
            raise

    def _tracker(self, record: RunRecord, step: ExecutionStep, key: str) -> OnChange:
        """Checkpoint around each gesture that must not be repeated."""
        def on_change(item: Any, finished: bool) -> None:
            if finished:
                step.result.pop("uncertain", None)
                step.result.setdefault(key, []).append(item)
            else:
                step.result["uncertain"] = item
            self.save_run(record)

        return on_change

    async def _execute_single_step(self, record: RunRecord, step: ExecutionStep, retry: bool = False) -> dict[str, Any]:
        # Set only if the last process stopped before it could ask.
        if check := self._settle_uncertain(record, step):
            raise check
        if retry and step.kind.startswith("mirror_") and self.mirror is not None:
            await self._on_screen(self.mirror.press_home)

        if step.kind == "backup":
            bdir = self.backups_dir / record.run_id
            record.backup_dir = str(bdir)
            write_atomic(bdir / "plan.json", record.plan.model_dump_json(indent=2).encode())
            meta: dict[str, Any] = {"mode": record.mode.value, "device_id": record.plan.device_id}
            if step.params.get("uses_mirror"):
                if self.mirror is None:
                    raise RuntimeError("Cannot start without iPhone Mirroring for backup.")
                elems = await self._on_screen(self.mirror.describe_screen)
                if not elems:
                    raise HumanActionRequired(
                        PauseReason.SCREEN_MISMATCH,
                        "No labels detected. Show the Home Screen in iPhone Mirroring, then resume.",
                    )
                labels = [{"text": t, "x": x, "y": y} for t, x, y in elems]
                write_atomic(bdir / "mirror_ocr_before.json", json.dumps(labels, indent=2).encode())
                meta["mirror_ocr_backup"] = True
            if step.params.get("uses_lockdown"):
                if self.lockdown is None or not record.lockdown_udid:
                    raise RuntimeError("Cannot start without a paired device for backup.")
                state, raw, self._installed_cache = self.snapshot or await self.lockdown.read_layout()
                self.snapshot = None
                self._layout_before = state
                meta = self.save_backup(record.run_id, state, raw, record.lockdown_udid, **meta)
            else:
                meta["created_at"] = datetime.now(timezone.utc).isoformat()
                write_atomic(bdir / "manifest.json", json.dumps(meta, indent=2).encode())
            return {"backup_dir": str(bdir), **meta}

        if step.kind == "lockdown_apply":
            if retry:
                found = await self.compare_with_phone(record)
                if found == "applied":
                    return {"verified": True, "recovered": True}
                if found == "different":
                    raise RuntimeError(
                        f"The Home Screen matches neither the plan nor the backup. Inspect it, then restore backup {record.run_id} if needed."
                    )
            if self.lockdown is None or self._layout_before is None:
                raise RuntimeError("Missing live backup. Start a new apply before writing the layout.")
            target = preserve_items(record.plan.target_layout, self._layout_before)
            result = await self.lockdown.apply_layout(target, installed_apps=self._installed_cache)
            if not result.get("verified"):
                raise RuntimeError(f"Layout readback mismatch. Inspect your iPhone and backup {record.run_id} before retrying.")
            return result

        if step.kind == "mirror_pull_app":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_pull_app step.")
            name = step.params["app_name"]
            if not step.result.get("placed"):
                point = (int(step.params["x"]), int(step.params["y"]))
                found = await self._on_screen(
                    self.mirror.pull_app_from_app_library, name, point, self._tracker(record, step, "placed"),
                )
                if found == "elsewhere":
                    record.manual_followups.append(f"'{name}' was already on the Home Screen. Move it by hand: {step.description}")
                return {"app_name": name, "outcome": found}
            return {"app_name": name, "outcome": "placed"}

        if step.kind == "mirror_create_stack":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_create_stack step.")
            widgets: list[str] = list(step.params.get("widgets") or [])
            added: list[str] = step.result.setdefault("widgets_added", [])
            for w in widgets[len(added):]:
                await self._on_screen(self.mirror.add_widget, w, self._tracker(record, step, "widgets_added"))
            return {"slot": step.params.get("slot_name"), "widgets_added": added}

        if step.kind == "mirror_rename_folder":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_rename_folder step.")
            await self._on_screen(self.mirror.rename_folder, (int(step.params["x"]), int(step.params["y"])), str(step.params["name"]))
            return {"renamed_to": step.params["name"]}

        if step.kind == "mirror_hide_pages":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_hide_pages step.")
            indices = [int(i) for i in step.params.get("page_indices") or []]
            left = [i for i in indices if i not in step.result.get("hidden_pages", [])]
            await self._on_screen(self.mirror.hide_pages_in_edit_pages, left, self._tracker(record, step, "hidden_pages"))
            return {"hidden_pages": indices}

        if step.kind == "verify":
            out: dict[str, Any] = {}
            if step.params.get("uses_lockdown"):
                # apply_layout already read back the archive on the same connection.
                write = next(s for s in record.steps if s.kind == "lockdown_apply")
                if not write.result.get("verified"):
                    raise RuntimeError("Missing verified layout readback.")
                out["lockdown_verified"] = True
            if step.params.get("uses_mirror") and self.mirror is not None:
                await self._on_screen(self.mirror.press_home)
                elems = await self._on_screen(self.mirror.describe_screen)
                if not elems:
                    raise HumanActionRequired(
                        PauseReason.SCREEN_MISMATCH, "No labels detected. Show the Home Screen in iPhone Mirroring, then resume.",
                    )
                # Long names are cut short on screen, for example "Google Calen...".
                seen = [t.casefold().rstrip(".\u2026 ") for t, _, _ in elems]
                page = record.plan.target_layout.pages[0] if record.plan.target_layout.pages else []
                missing = [
                    item.display_name for item in page
                    if not isinstance(item, WidgetItem) and not any(t == item.display_name.casefold() or (len(t) > 3 and item.display_name.casefold().startswith(t)) for t in seen)
                ]
                if missing:
                    record.manual_followups.append("Not seen on Page 1, check by hand: " + ", ".join(missing))
                out["mirror_ocr_elements"] = len(elems)
                out["mirror_labels_missing"] = missing
            return out

        raise ValueError(f"Unknown step kind: {step.kind}")
