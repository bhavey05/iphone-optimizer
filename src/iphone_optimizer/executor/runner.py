"""Checkpointed, resumable transactional executor for Hybrid / Mirror / Lockdown runs."""

from __future__ import annotations

import json
import plistlib
import re
import tempfile
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..model.layout import AppItem, FolderItem, LayoutState, preserve_widgets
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
)
from ..transports.negotiator import ExecutionMode, TransportPlan

DEFAULT_STATE_DIR = Path.home() / ".iphone-optimizer"


def check_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Expected a run or backup ID, not a path.")
    return value


class StepStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    PAUSED = "paused"


class RunStatus(str, Enum):
    DRY_RUN = "dry_run"
    RUNNING = "running"
    PAUSED_FOR_HUMAN = "paused_for_human"
    COMPLETED = "completed"
    FAILED = "failed"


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
            "Replace Dock and pages; keep existing widgets on trailing pages and other apps in App Library",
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
        self._installed_cache: dict[str, dict[str, Any]] | None = None
        self._layout_before: LayoutState | None = None

    def _run_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{check_id(run_id)}.json"

    def save_run(self, record: RunRecord) -> Path:
        record.updated_at = datetime.now(timezone.utc)
        p = self._run_path(record.run_id)
        self.runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = record.model_dump_json()
        with tempfile.NamedTemporaryFile(dir=self.runs_dir, delete=False) as stream:
            stream.write(payload.encode())
        Path(stream.name).replace(p)
        return p

    def load_run(self, run_id: str) -> RunRecord:
        p = self._run_path(run_id)
        if not p.exists():
            raise FileNotFoundError(f"Run checkpoint '{run_id}' not found in {self.runs_dir}")
        record = RunRecord.model_validate_json(p.read_text())
        if record.run_id != run_id:
            raise ValueError("Run ID does not match the checkpoint.")
        return record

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
            meta = json.loads(manifest.read_text())
            out.append(
                {
                    "id": d.name,
                    "path": str(d),
                    "has_lockdown_archive": any((d / f"raw_icon_state.{ext}").is_file() for ext in ("plist", "json")),
                    "created_at": meta.get("created_at", d.name),
                    "mode": meta.get("mode", "unknown"),
                }
            )
        return out

    async def execute_plan(
        self,
        plan: OptimizationPlan,
        transport: TransportPlan,
        dry_run: bool = True,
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
        record = RunRecord(
            run_id=run_id,
            mode=transport.selected_mode,
            lockdown_udid=transport.lockdown_device.udid if transport.lockdown_device else None,
            status=RunStatus.DRY_RUN if dry_run else RunStatus.RUNNING,
            manual_followups=followups,
            plan=plan,
            steps=steps,
        )
        if dry_run:
            return record
        self.save_run(record)
        return await self._run_steps(record)

    async def resume_run(self, run_id: str) -> RunRecord:
        record = self.load_run(run_id)
        if record.status == RunStatus.COMPLETED:
            return record
        if record.status != RunStatus.PAUSED_FOR_HUMAN:
            raise ValueError("Only paused live runs can resume. Review a new dry-run before using apply --confirm.")
        record.status = RunStatus.RUNNING
        record.pause_reason = None
        record.pause_guidance = None
        for step in record.steps:
            if step.status == StepStatus.PAUSED:
                step.status = StepStatus.PENDING
                step.error = None
        self.save_run(record)
        return await self._run_steps(record)

    async def _run_steps(self, record: RunRecord) -> RunRecord:
        for step in record.steps:
            if step.status in (StepStatus.COMPLETED, StepStatus.SKIPPED):
                continue
            try:
                step.result = await self._execute_single_step(record, step)
                step.status = StepStatus.COMPLETED
                step.error = None
                self.save_run(record)
            except HumanActionRequired as exc:
                step.status = StepStatus.PAUSED
                step.error = exc.guidance
                record.status = RunStatus.PAUSED_FOR_HUMAN
                record.pause_reason = exc.reason.value
                record.pause_guidance = exc.guidance
                self.save_run(record)
                return record
            except Exception as exc:
                step.status = StepStatus.FAILED
                step.error = str(exc)
                record.status = RunStatus.FAILED
                self.save_run(record)
                return record

        record.status = RunStatus.COMPLETED
        self.save_run(record)
        return record

    async def _execute_single_step(self, record: RunRecord, step: ExecutionStep) -> dict[str, Any]:
        if step.kind == "backup":
            bdir = self.backups_dir / record.run_id
            bdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            record.backup_dir = str(bdir)
            (bdir / "plan.json").write_text(record.plan.model_dump_json(indent=2))
            manifest: dict[str, Any] = {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "mode": record.mode.value,
                "device_id": record.plan.device_id,
            }
            if step.params.get("uses_lockdown"):
                if self.lockdown is None or not record.lockdown_udid:
                    raise RuntimeError("Cannot start without a paired device for backup.")
                layout_state, raw_state, installed = await self.lockdown.read_layout()
                self._installed_cache = installed
                self._layout_before = layout_state
                (bdir / "layout_before.json").write_text(json.dumps(layout_state.model_dump(), default=str, indent=2))
                # Widget payloads can include raw bytes and dates. JSON loses these types.
                (bdir / "raw_icon_state.plist").write_bytes(plistlib.dumps(raw_state, fmt=plistlib.FMT_BINARY))
                manifest["lockdown_udid"] = record.lockdown_udid
                manifest["lockdown_backup"] = True
            if step.params.get("uses_mirror"):
                if self.mirror is None:
                    raise RuntimeError("Cannot start without iPhone Mirroring for backup.")
                elems = self.mirror.describe_screen()
                if not elems:
                    raise RuntimeError("No labels detected. Show the Home Screen in iPhone Mirroring and try again.")
                (bdir / "mirror_ocr_before.json").write_text(
                    json.dumps([{"text": t, "x": x, "y": y} for t, x, y in elems], indent=2)
                )
                manifest["mirror_ocr_backup"] = True
            (bdir / "manifest.json").write_text(json.dumps(manifest, indent=2))
            return {"backup_dir": str(bdir), **manifest}

        if step.kind == "lockdown_apply":
            if self.lockdown is None or self._layout_before is None:
                raise RuntimeError("Missing live backup. Start a new apply before writing the layout.")
            target = preserve_widgets(record.plan.target_layout, self._layout_before)
            result = await self.lockdown.apply_layout(target, installed_apps=self._installed_cache)
            if not result.get("verified"):
                raise RuntimeError(f"Layout readback mismatch. Inspect your iPhone and backup {record.run_id} before retrying.")
            return result

        if step.kind == "mirror_pull_app":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_pull_app step.")
            ok = self.mirror.pull_app_from_app_library(
                step.params["app_name"],
                (int(step.params["x"]), int(step.params["y"])),
            )
            if not ok:
                raise RuntimeError(f"Could not locate '{step.params['app_name']}' in App Library.")
            return {"placed": ok, "app_name": step.params["app_name"]}

        if step.kind == "mirror_create_stack":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_create_stack step.")
            widgets: list[str] = list(step.params.get("widgets") or [])
            added: list[str] = step.result.setdefault("widgets_added", [])
            for w in widgets[len(added):]:
                if not self.mirror.add_widget(w):
                    raise RuntimeError(f"Widget '{w}' is unavailable. Check the gallery or plan with --smart-stacks 0.")
                added.append(w)
                self.save_run(record)
            return {"slot": step.params.get("slot_name"), "widgets_added": added}

        if step.kind == "mirror_rename_folder":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_rename_folder step.")
            self.mirror.rename_folder((int(step.params["x"]), int(step.params["y"])), str(step.params["name"]))
            return {"renamed_to": step.params["name"]}

        if step.kind == "mirror_hide_pages":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_hide_pages step.")
            indices = [int(i) for i in step.params.get("page_indices") or []]
            self.mirror.hide_pages_in_edit_pages(indices)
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
                elems = self.mirror.describe_screen()
                if not elems:
                    raise RuntimeError("No visible labels after Mirroring. Check your Home Screen.")
                out["mirror_ocr_elements"] = len(elems)
                out["mirror_labels_sample"] = [t for t, _, _ in elems[:12]]
            return out

        raise ValueError(f"Unknown step kind: {step.kind}")
