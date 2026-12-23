"""Production-hardened iPhone Mirroring transport built on mirroir-mcp (100% cable-free)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from threading import Event, Timer
from typing import Any, Callable, Iterator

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
EDIT_PAGES_COL_X = (66, 163, 260)  # Checkmarks under the 3-per-row page thumbnails
EDIT_PAGES_ROW_Y = (318, 535)
DOCK_Y = 662


class PauseReason(str, Enum):
    TOUCH_ID_REQUIRED = "touch_id_required"
    WINDOW_NOT_FRONTMOST = "window_not_frontmost"
    CONNECTION_INTERRUPTED = "connection_interrupted"
    MIRROIR_UNAVAILABLE = "mirroir_unavailable"
    SCREEN_MISMATCH = "screen_mismatch"
    CHECK_PLACEMENT = "check_placement"


# Called with (item, finished) around the one gesture that changes the Home Screen,
# so a checkpoint can tell "not started", "unknown" and "done" apart.
OnChange = Callable[[Any, bool], None]


def _ignore_change(item: Any, finished: bool) -> None:
    pass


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
        self._cancelled = Event()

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

    def cancel(self) -> None:
        """Stop before the next gesture. Safe to call from another thread."""
        self._cancelled.set()

    def _sleep(self, seconds: float) -> None:
        if self._cancelled.wait(seconds):
            raise RuntimeError("Mirroring was cancelled.")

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
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue  # A log line on stdout is not a reply.
                if isinstance(msg, dict) and msg.get("id") == req_id:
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
            self._sleep(0.25)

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
        self._sleep(0)
        return self._call(name, arguments)

    def _call(self, name: str, arguments: dict[str, Any] | None = None) -> str:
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
        self._sleep(wait)

    def _label_point(self, text: str) -> tuple[int, int]:
        for label, x, y in self.describe_screen():
            if text.casefold() == label.casefold():
                return x, y
        raise HumanActionRequired(
            PauseReason.SCREEN_MISMATCH,
            f"Could not find '{text}' in iPhone Mirroring. Return to the Home Screen, check that iOS is in English, then resume.",
        )

    def tap(self, x: int, y: int, wait: float = 0.6) -> None:
        self.focus_mirror()
        self.call_tool("tap", {"x": x, "y": y})
        self._sleep(wait)

    def long_press(self, x: int, y: int, duration_ms: int = 1100, wait: float = 0.6) -> None:
        self.focus_mirror()
        self.call_tool("long_press", {"x": x, "y": y, "duration_ms": duration_ms})
        self._sleep(wait)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 200, wait: float = 0.8) -> None:
        self.focus_mirror()
        self.call_tool("swipe", {"from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2, "duration_ms": duration_ms})
        self._sleep(wait)

    @contextmanager
    def _touch(self, x: int, y: int) -> Iterator[None]:
        """Hold a finger down for the block. Always lift it, even if a move fails."""
        try:
            self.call_tool("touch", {"action": "begin", "x": x, "y": y})
            yield
            self.call_tool("touch", {"action": "end"})
        except BaseException:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._call("touch", {"action": "end"})
                except Exception:
                    pass
            raise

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
        with self._touch(x1, y1):
            self._sleep(hold_before)
            self.call_tool("touch", {"action": "move", "x": x2, "y": y2, "duration_ms": move_ms})
            self._sleep(hold_after)
        self._sleep(0.5)

    def enter_jiggle_mode(self) -> None:
        self.long_press(*SAFE_EMPTY_STRIP, duration_ms=1100, wait=0.7)

    def exit_jiggle_mode(self) -> None:
        self.tap(*DONE_BUTTON_PT, wait=0.8)

    def add_widget(self, query: str, on_change: OnChange = _ignore_change) -> None:
        """Open Widget Gallery from jiggle mode, search for widget, and add its default small widget."""
        self.enter_jiggle_mode()
        self.tap(*EDIT_BUTTON_PT, wait=0.7)
        # Tap "Add Widget" in Edit menu via OCR
        self.tap(*self._label_point("Add Widget"), wait=0.9)
        # Tap Widget Gallery search bar
        self.tap(*self._label_point("Search Widgets"), wait=0.6)
        self.call_tool("type_text", {"text": query, "clear": True})
        self._sleep(0.9)
        elems = self.describe_screen()
        hit = next(((x, y) for lbl, x, y in elems if query.casefold() == lbl.casefold() and y > 170), None)
        if not hit:
            self.press_home()
            raise HumanActionRequired(
                PauseReason.SCREEN_MISMATCH,
                f"Widget '{query}' is not in the gallery. Resume to try again, or skip this step and add it by hand.",
            )
        self.tap(*hit, wait=0.9)
        add = self._label_point("Add Widget")
        on_change(query, False)
        self.tap(*add, wait=0.9)
        on_change(query, True)
        self.exit_jiggle_mode()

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
        self._sleep(0.4)
        self.call_tool("press_key", {"key": "return"})
        self._sleep(0.4)
        self.tap(*SAFE_EMPTY_STRIP, wait=0.6)
        self.exit_jiggle_mode()

    def hide_pages_in_edit_pages(self, page_indices_to_hide: list[int], on_change: OnChange = _ignore_change) -> None:
        """Uncheck 0-based page indices in iOS Edit Pages (grid of 3-per-row page thumbnails)."""
        if not page_indices_to_hide:
            return
        points = {}
        for idx in page_indices_to_hide:
            row, col = divmod(idx, 3)
            if row >= len(EDIT_PAGES_ROW_Y):
                raise HumanActionRequired(
                    PauseReason.SCREEN_MISMATCH,
                    f"Page {idx + 1} is off screen in Edit Pages. Hide it by hand, then skip this step.",
                )
            points[idx] = (EDIT_PAGES_COL_X[col], EDIT_PAGES_ROW_Y[row])
        self.enter_jiggle_mode()
        self.tap(*PAGE_DOTS_PT, wait=0.9)
        for idx, point in points.items():
            # The checkmark is a toggle, so a repeated tap would show the page again.
            on_change(idx, False)
            self.tap(*point, wait=0.5)
            on_change(idx, True)
        self.tap(*DONE_BUTTON_PT, wait=0.8)
        self.exit_jiggle_mode()

    def pull_app_from_app_library(
        self, app_name: str, target_pt: tuple[int, int], on_change: OnChange = _ignore_change,
    ) -> str:
        """Drag an app from App Library to Page 1. Returns placed, present (already there) or elsewhere (not moved)."""
        self.press_home()
        # iOS allows duplicate icons, so never pull an app that is already visible.
        for label, x, y in self.describe_screen():
            if label.casefold() == app_name.casefold():
                near = abs(x - target_pt[0]) <= 36 and -20 <= y - target_pt[1] <= 60
                return "present" if near else "elsewhere"
        # The drag returns to the page next to App Library. Stop rather than
        # placing Page 1 icons on another page or typing into an unrelated app.
        self.swipe(300, 255, 20, 255, duration_ms=100, wait=1.0)
        search = next(((x, y) for label, x, y in self.describe_screen()
                       if label.casefold() == "app library" and y < 170), None)
        if not search:
            raise HumanActionRequired(
                PauseReason.SCREEN_MISMATCH,
                "Expected App Library next to Page 1. Hide the other Home Screen pages and use iOS in English, then resume.",
            )
        self.tap(*search, wait=0.6)
        self.focus_mirror()
        self.call_tool("type_text", {"text": app_name, "clear": True})
        self._sleep(0.8)
        elems = self.describe_screen()
        hit = next(((x, y) for lbl, x, y in elems if app_name.casefold() == lbl.casefold() and 150 <= y <= 400), None)
        if not hit:
            self.press_home()
            raise HumanActionRequired(
                PauseReason.SCREEN_MISMATCH,
                f"Could not find '{app_name}' in App Library. Resume to try again, or skip this step and place it by hand.",
            )
        # Drag from icon column (~x=55) at the matched row y out onto the Home Screen
        self.focus_mirror()
        on_change(app_name, False)
        with self._touch(55, hit[1]):
            self._sleep(0.6)
            self.call_tool("touch", {"action": "move", "x": 20, "y": 300, "duration_ms": 350})
            self._sleep(0.9)
            self.call_tool("touch", {"action": "move", "x": target_pt[0], "y": target_pt[1], "duration_ms": 350})
            self._sleep(0.45)
        on_change(app_name, True)
        self._sleep(0.6)
        self.exit_jiggle_mode()
        return "placed"
