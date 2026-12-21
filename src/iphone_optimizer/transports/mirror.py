"""Production-hardened iPhone Mirroring transport built on mirroir-mcp (100% cable-free)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from enum import Enum
from pathlib import Path
from threading import Timer
from typing import Any

from pydantic import BaseModel

from .. import __version__

# Calibrated 326x720 iPhone Mirroring point coordinates (iOS 26 / iPhone 15-17 Pro grid)
SAFE_EMPTY_STRIP = (40, 592)      # Left of 'Q Search' pill: guaranteed empty for jiggle & folder dismiss
DONE_BUTTON_PT = (262, 68)        # Below macOS Mirroring titlebar (y=0..65 hovers titlebar!)
EDIT_BUTTON_PT = (56, 68)         # Top-left 'Edit' in jiggle mode
PAGE_DOTS_PT = (162, 592)         # Page dots / Q Search pill position
FOLDER_TITLE_PT = (163, 203)      # Folder title field inside an open folder in jiggle mode
WIDGET_SLOT_TOP_LEFT = (91, 178)
WIDGET_SLOT_TOP_RIGHT = (234, 178)

GRID_COL_X = (55, 126, 198, 269)
GRID_ROW_Y = (145, 222, 295, 370, 448, 525)
DOCK_Y = 662


class PauseReason(str, Enum):
    TOUCH_ID_REQUIRED = "touch_id_required"
    WINDOW_NOT_FRONTMOST = "window_not_frontmost"
    CONNECTION_INTERRUPTED = "connection_interrupted"
    MIRROIR_UNAVAILABLE = "mirroir_unavailable"


class HumanActionRequired(RuntimeError):
    """Raised when macOS/iOS requires human intervention (Touch ID, Space switch, unlock)."""

    def __init__(self, reason: PauseReason, guidance: str, raw_error: str = ""):
        super().__init__(guidance)
        self.reason = reason
        self.guidance = guidance
        self.raw_error = raw_error


class MirrorHealth(BaseModel):
    installed: bool
    binary_path: str | None = None
    doctor_ok: bool = False
    screen_live: bool = False
    summary: str = ""


class MirrorTransport:
    """Persistent JSON-RPC client for mirroir-mcp with pause detection & calibrated iOS gestures."""

    def __init__(self, binary: str | None = None, activate_window: bool = True):
        self.binary = binary or shutil.which("mirroir-mcp") or "/opt/homebrew/bin/mirroir-mcp"
        self.activate_window = activate_window
        self._proc: subprocess.Popen[str] | None = None
        self._msg_id = 0

    @classmethod
    def check_health(cls, binary: str | None = None) -> MirrorHealth:
        bin_path = binary or shutil.which("mirroir-mcp") or (
            "/opt/homebrew/bin/mirroir-mcp" if Path("/opt/homebrew/bin/mirroir-mcp").exists() else None
        )
        if not bin_path or not Path(bin_path).exists():
            return MirrorHealth(
                installed=False,
                summary="mirroir-mcp not installed (install via Homebrew or npm: mirroir-mcp).",
            )
        mirroir_cli = shutil.which("mirroir") or "/opt/homebrew/bin/mirroir"
        if Path(mirroir_cli).exists():
            try:
                r = subprocess.run([mirroir_cli, "doctor"], capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return MirrorHealth(installed=True, binary_path=bin_path, summary=f"mirroir doctor failed: {exc}")
            out = (r.stdout + "\n" + r.stderr).strip()
            ok = r.returncode == 0
            return MirrorHealth(
                installed=True,
                binary_path=bin_path,
                doctor_ok=ok,
                screen_live=ok,
                summary=out.splitlines()[-1] if out else ("OK" if ok else "doctor failed"),
            )
        return MirrorHealth(installed=True, binary_path=bin_path, summary="Cannot verify Mirroring: mirroir CLI not found.")

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if not Path(self.binary).exists():
            raise HumanActionRequired(
                PauseReason.MIRROIR_UNAVAILABLE,
                f"mirroir-mcp binary not found at {self.binary}. Install mirroir-mcp first.",
            )
        self._proc = subprocess.Popen(
            [self.binary],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=os.environ.copy(),
        )
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "iphone-optimizer", "version": __version__},
            },
        )
        self._notify("notifications/initialized", {})

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def __enter__(self) -> "MirrorTransport":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._msg_id += 1
        req_id = self._msg_id
        self._proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        )
        self._proc.stdin.flush()
        # Killing a hung child also unblocks readline on a partial JSON message.
        timeout = Timer(30, self._proc.kill)
        timeout.start()
        try:
            while True:
                line = self._proc.stdout.readline()
                if not line:
                    raise HumanActionRequired(
                        PauseReason.MIRROIR_UNAVAILABLE,
                        "mirroir-mcp stopped or timed out. Check the Home Screen before resuming.",
                    )
                msg = json.loads(line)
                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise RuntimeError(f"mirroir-mcp {method} failed: {msg['error']}")
                    return msg
        finally:
            timeout.cancel()

    def focus_mirror(self) -> None:
        if self.activate_window:
            subprocess.run(
                ["osascript", "-e", 'tell application "iPhone Mirroring" to activate'],
                capture_output=True,
                check=False,
                timeout=5,
            )
            time.sleep(0.25)

    def _check_for_pause_error(self, text: str) -> None:
        low = text.lower()
        if "authenticate to access iphone" in low or "touch id" in low or "password prompt" in low:
            raise HumanActionRequired(
                PauseReason.TOUCH_ID_REQUIRED,
                "Approve the Touch ID / password prompt on your Mac for iPhone Mirroring, then resume.",
                raw_error=text,
            )
        if "could not bring" in low and "to the front" in low:
            raise HumanActionRequired(
                PauseReason.WINDOW_NOT_FRONTMOST,
                "Switch to the macOS Space where iPhone Mirroring is visible (not behind a fullscreen window), then resume.",
                raw_error=text,
            )
        if "connection interrupted" in low or "unable to connect" in low:
            raise HumanActionRequired(
                PauseReason.CONNECTION_INTERRUPTED,
                "Unlock and re-lock your iPhone nearby, click 'Try Again' in iPhone Mirroring, then resume.",
                raw_error=text,
            )

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        self.start()
        resp = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        result = resp.get("result") or {}
        parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        text = "\n".join(parts)
        self._check_for_pause_error(text)
        if result.get("isError"):
            raise RuntimeError(f"mirroir tool '{name}' failed: {text}")
        return text

    # ---- High-level verified iOS 26 gestures ------------------------------------

    def describe_screen(self) -> list[tuple[str, int, int]]:
        """Return OCR-detected (label, x, y) tuples from the current iPhone screen."""
        raw = self.call_tool("describe_screen", {"omit_screenshot": True})
        elements: list[tuple[str, int, int]] = []
        for line in raw.splitlines():
            m = re.match(r'^-\s+"(.*)"\s+at\s+\((\d+),\s*(\d+)\)', line.strip())
            if m:
                elements.append((m.group(1), int(m.group(2)), int(m.group(3))))
        return elements

    def press_home(self, wait: float = 0.8) -> None:
        self.focus_mirror()
        self.call_tool("press_home", {})
        time.sleep(wait)

    def _label_point(self, text: str) -> tuple[int, int]:
        for label, x, y in self.describe_screen():
            if text.casefold() == label.casefold():
                return x, y
        raise RuntimeError(f"Could not find '{text}' in iPhone Mirroring. Check the screen and language.")

    def tap(self, x: int, y: int, wait: float = 0.6) -> None:
        self.focus_mirror()
        self.call_tool("tap", {"x": x, "y": y})
        time.sleep(wait)

    def long_press(self, x: int, y: int, duration_ms: int = 1100, wait: float = 0.6) -> None:
        self.focus_mirror()
        self.call_tool("long_press", {"x": x, "y": y, "duration_ms": duration_ms})
        time.sleep(wait)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 200, wait: float = 0.8) -> None:
        self.focus_mirror()
        self.call_tool("swipe", {"from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2, "duration_ms": duration_ms})
        time.sleep(wait)

    def drag_touch(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        hold_before: float = 0.5,
        move_ms: int = 600,
        hold_after: float = 0.5,
    ) -> None:
        self.focus_mirror()
        self.call_tool("touch", {"action": "begin", "x": x1, "y": y1})
        time.sleep(hold_before)
        self.call_tool("touch", {"action": "move", "x": x2, "y": y2, "duration_ms": move_ms})
        time.sleep(hold_after)
        self.call_tool("touch", {"action": "end"})
        time.sleep(0.5)

    def enter_jiggle_mode(self) -> None:
        self.long_press(*SAFE_EMPTY_STRIP, duration_ms=1100, wait=0.7)

    def exit_jiggle_mode(self) -> None:
        self.tap(*DONE_BUTTON_PT, wait=0.8)

    def add_widget(self, query: str) -> bool:
        """Open Widget Gallery from jiggle mode, search for widget, and add its default small widget."""
        self.enter_jiggle_mode()
        self.tap(*EDIT_BUTTON_PT, wait=0.7)
        # Tap "Add Widget" in Edit menu via OCR
        self.tap(*self._label_point("Add Widget"), wait=0.9)
        # Tap Widget Gallery search bar
        self.tap(*self._label_point("Search Widgets"), wait=0.6)
        self.call_tool("type_text", {"text": query, "clear": True})
        time.sleep(0.9)
        elems = self.describe_screen()
        hit = next(((x, y) for lbl, x, y in elems if query.casefold() == lbl.casefold() and y > 170), None)
        if not hit:
            self.press_home()
            return False
        self.tap(*hit, wait=0.9)
        self.tap(*self._label_point("Add Widget"), wait=0.9)
        self.exit_jiggle_mode()
        return True

    def stack_widget_onto(self, from_pt: tuple[int, int], target_pt: tuple[int, int]) -> None:
        self.enter_jiggle_mode()
        self.drag_touch(from_pt[0], from_pt[1], target_pt[0], target_pt[1], hold_before=0.45, move_ms=750, hold_after=0.8)
        self.exit_jiggle_mode()

    def rename_folder(self, folder_pt: tuple[int, int], new_name: str) -> None:
        self.enter_jiggle_mode()
        self.tap(folder_pt[0], folder_pt[1], wait=0.8)
        self.tap(*FOLDER_TITLE_PT, wait=0.6)
        self.focus_mirror()
        self.call_tool("type_text", {"text": new_name, "clear": True})
        time.sleep(0.4)
        self.call_tool("press_key", {"key": "return"})
        time.sleep(0.4)
        self.tap(*SAFE_EMPTY_STRIP, wait=0.6)
        self.exit_jiggle_mode()

    def hide_pages_in_edit_pages(self, page_indices_to_hide: list[int]) -> None:
        """Uncheck 0-based page indices in iOS Edit Pages (grid of 3-per-row page thumbnails)."""
        if not page_indices_to_hide:
            return
        self.enter_jiggle_mode()
        self.tap(*PAGE_DOTS_PT, wait=0.9)
        # Standard 3-col Edit Pages checkmark coordinates on 326x720 Mirroring canvas
        col_x = (66, 163, 260)
        row_y = (318, 535)
        for idx in page_indices_to_hide:
            r, c = divmod(idx, 3)
            if r < len(row_y):
                self.tap(col_x[c], row_y[r], wait=0.5)
        self.tap(*DONE_BUTTON_PT, wait=0.8)
        self.exit_jiggle_mode()

    def pull_app_from_app_library(self, app_name: str, target_pt: tuple[int, int]) -> bool:
        """Swipe to App Library, locate app via search/list OCR, hold 0.6s, drag left to Home Screen."""
        self.press_home()
        # The drag returns to the page next to App Library. Stop rather than
        # placing Page 1 icons on another page or typing into an unrelated app.
        self.swipe(300, 255, 20, 255, duration_ms=100, wait=1.0)
        search = next(((x, y) for label, x, y in self.describe_screen()
                       if label.casefold() == "app library" and y < 170), None)
        if not search:
            raise RuntimeError("Expected App Library next to Page 1. Use one visible page in English or use Lockdown.")
        self.tap(*search, wait=0.6)
        self.focus_mirror()
        self.call_tool("type_text", {"text": app_name, "clear": True})
        time.sleep(0.8)
        elems = self.describe_screen()
        hit = next(((x, y) for lbl, x, y in elems if app_name.casefold() == lbl.casefold() and 150 <= y <= 400), None)
        if not hit:
            self.press_home()
            return False
        # Drag from icon column (~x=55) at the matched row y out onto the Home Screen
        ix, iy = 55, hit[1]
        self.focus_mirror()
        self.call_tool("touch", {"action": "begin", "x": ix, "y": iy})
        time.sleep(0.6)
        self.call_tool("touch", {"action": "move", "x": 20, "y": 300, "duration_ms": 350})
        time.sleep(0.9)
        self.call_tool("touch", {"action": "move", "x": target_pt[0], "y": target_pt[1], "duration_ms": 350})
        time.sleep(0.45)
        self.call_tool("touch", {"action": "end"})
        time.sleep(0.6)
        self.exit_jiggle_mode()
        return True
