"""Checkpointed, resumable transactional executor for Hybrid / Mirror / Lockdown runs."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..model.layout import AppItem, FolderItem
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
        "Back up current layout and plan manifest before making any device changes",
        {"uses_lockdown": transport.uses_lockdown, "uses_mirror": transport.uses_mirror},
    )

    # 2. Bulk app/Dock/folder/gap placement
    if transport.uses_lockdown:
        add(
            "lockdown_apply",
            f"Apply atomic root-archive layout via {transport.lockdown_device.connection_type if transport.lockdown_device else 'Lockdown'} setIconState",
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
                f"Create Smart Stack '{stack.slot_name}' ({' + '.join(stack.widgets)}) via Mirroring",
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
        "Verify final Home Screen state via OCR / Lockdown readback",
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
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        self.lockdown = lockdown
        self.mirror = mirror
        self._installed_cache: dict[str, dict[str, Any]] | None = None

    def _run_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{run_id}.json"

    def save_run(self, record: RunRecord) -> Path:
        record.updated_at = datetime.now(timezone.utc)
        p = self._run_path(record.run_id)
        p.write_text(record.model_dump_json(indent=2))
        return p

    def load_run(self, run_id: str) -> RunRecord:
        p = self._run_path(run_id)
        if not p.exists():
            raise FileNotFoundError(f"Run checkpoint '{run_id}' not found in {self.runs_dir}")
        return RunRecord.model_validate_json(p.read_text())

    def list_backups(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for d in sorted(self.backups_dir.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            manifest = d / "manifest.json"
            meta = json.loads(manifest.read_text()) if manifest.exists() else {}
            out.append(
                {
                    "id": d.name,
                    "path": str(d),
                    "has_lockdown_archive": (d / "raw_icon_state.json").exists(),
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
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        steps = compile_steps(plan, transport)
        record = RunRecord(
            run_id=run_id,
            mode=transport.selected_mode,
            status=RunStatus.DRY_RUN if dry_run else RunStatus.RUNNING,
            manual_followups=list(transport.manual_followups),
            plan=plan,
            steps=steps,
        )
        self.save_run(record)
        if dry_run:
            return record
        return await self._run_steps(record)

    async def resume_run(self, run_id: str) -> RunRecord:
        record = self.load_run(run_id)
        if record.status == RunStatus.COMPLETED:
            return record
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
            bdir.mkdir(parents=True, exist_ok=True)
            record.backup_dir = str(bdir)
            (bdir / "plan.json").write_text(record.plan.model_dump_json(indent=2))
            manifest: dict[str, Any] = {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "mode": record.mode.value,
                "device_id": record.plan.device_id,
            }
            if step.params.get("uses_lockdown") and self.lockdown is not None:
                layout_state, raw_state, installed = await self.lockdown.read_layout()
                self._installed_cache = installed
                (bdir / "layout_before.json").write_text(layout_state.model_dump_json(indent=2))
                (bdir / "raw_icon_state.json").write_text(json.dumps(raw_state, default=str, indent=2))
                manifest["lockdown_backup"] = True
            if step.params.get("uses_mirror") and self.mirror is not None:
                elems = self.mirror.describe_screen()
                (bdir / "mirror_ocr_before.json").write_text(
                    json.dumps([{"text": t, "x": x, "y": y} for t, x, y in elems], indent=2)
                )
                manifest["mirror_ocr_backup"] = True
            (bdir / "manifest.json").write_text(json.dumps(manifest, indent=2))
            return {"backup_dir": str(bdir), **manifest}

        if step.kind == "lockdown_apply":
            if self.lockdown is None:
                raise RuntimeError("LockdownTransport not configured for lockdown_apply step.")
            return await self.lockdown.apply_layout(record.plan.target_layout, installed_apps=self._installed_cache)

        if step.kind == "mirror_pull_app":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_pull_app step.")
            ok = self.mirror.pull_app_from_app_library(
                step.params["app_name"],
                (int(step.params["x"]), int(step.params["y"])),
            )
            return {"placed": ok, "app_name": step.params["app_name"]}

        if step.kind == "mirror_create_stack":
            if self.mirror is None:
                raise RuntimeError("MirrorTransport not configured for mirror_create_stack step.")
            widgets: list[str] = list(step.params.get("widgets") or [])
            added: list[str] = []
            for w in widgets:
                if self.mirror.add_widget(w):
                    added.append(w)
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
            if step.params.get("uses_lockdown") and self.lockdown is not None:
                st, _, _ = await self.lockdown.read_layout()
                out["lockdown_dock"] = [d.display_name for d in st.dock]
                out["lockdown_pages"] = len(st.pages)
            if step.params.get("uses_mirror") and self.mirror is not None:
                elems = self.mirror.describe_screen()
                out["mirror_ocr_elements"] = len(elems)
                out["mirror_labels_sample"] = [t for t, _, _ in elems[:12]]
            return out

        raise ValueError(f"Unknown step kind: {step.kind}")
