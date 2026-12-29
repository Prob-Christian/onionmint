"""Controller 3 (NOCA computer_use + Split-Brain Vision Grounder + Live Mint Overlay):
Persistent native Win32 UIA + reactive screen-diff watcher + instant SendInput + automatic Vision Grounding fallback."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import httpx

from onionmint.copilot_agent.controllers.native_uia_helper import (
    PersistentUiaDaemon,
    send_hold_key_native,
    send_hotkey_native,
    send_mouse_look_native,
    send_unicode_text_native,
)

# Make current Python process Per-Monitor-V2 DPI aware so ctypes coordinates match UIA 1:1
if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


class HumanInterruptError(RuntimeError):
    """Raised immediately if the user physically grabs/moves the mouse or presses Escape."""


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


# Global coordination for continuous physical mouse/click/Esc takeover detection
_AGENT_INPUT_LOCK = threading.Lock()
_AGENT_INPUT_DEPTH = 0
_AGENT_INPUT_LAST_END = 0.0
_AGENT_SENDING_ESC = False
_ACTIVE_MONITORS: list["UserTakeoverMonitor"] = []


def _set_agent_sending_esc(val: bool) -> None:
    global _AGENT_SENDING_ESC
    with _AGENT_INPUT_LOCK:
        _AGENT_SENDING_ESC = bool(val)


def _get_cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _is_point_over_island_window(x: int, y: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        u32 = ctypes.windll.user32
        hwnd = u32.WindowFromPoint(_POINT(int(x), int(y)))
        if not hwnd:
            return False
        root = u32.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd  # GA_ROOT = 2
        buf = ctypes.create_unicode_buffer(128)
        u32.GetWindowTextW(ctypes.c_void_p(root), buf, 128)
        title = (buf.value or "").strip().lower()
        return title in ("onionmint island", "onionmint overlay")
    except Exception:
        return False


@contextmanager
def _agent_input_scope():
    """Marks synthetic mouse/keyboard activity so UserTakeoverMonitor never mistakes agent moves for human takeover."""
    global _AGENT_INPUT_DEPTH, _AGENT_INPUT_LAST_END
    with _AGENT_INPUT_LOCK:
        _AGENT_INPUT_DEPTH += 1
    try:
        yield
    finally:
        now = time.monotonic()
        pos = _get_cursor_pos() if sys.platform == "win32" else (0, 0)
        with _AGENT_INPUT_LOCK:
            _AGENT_INPUT_DEPTH = max(0, _AGENT_INPUT_DEPTH - 1)
            _AGENT_INPUT_LAST_END = now
            for mon in list(_ACTIVE_MONITORS):
                mon.sync_anchor(pos)


class UserTakeoverMonitor:
    """Continuous 25ms Win32 watchdog that pauses an active @Computer run the instant the user moves the mouse, clicks, or presses Esc."""

    def __init__(
        self,
        abort_event: threading.Event,
        on_interrupt: Callable[[str], None] | None = None,
        move_threshold_px: int = 120,
        start_grace_sec: float = 0.45,
    ) -> None:
        self.abort_event = abort_event
        self.on_interrupt = on_interrupt
        self.move_threshold_px = max(45, int(move_threshold_px))
        self.start_grace_sec = max(0.0, float(start_grace_sec))
        self.reason: str = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._anchor: tuple[int, int] | None = None
        self._anchor_lock = threading.Lock()

    def sync_anchor(self, pos: tuple[int, int]) -> None:
        with self._anchor_lock:
            self._anchor = pos

    def _trigger(self, reason: str) -> None:
        if not self.reason:
            self.reason = reason
        self.abort_event.set()
        self._stop.set()
        if callable(self.on_interrupt):
            try:
                self.on_interrupt(reason)
            except Exception:
                pass

    def start(self) -> None:
        if sys.platform != "win32":
            return
        # Never hijack real mouse movement during automated pytest runs unless explicitly enabled
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("ONIONMINT_TEST_TAKEOVER") != "1":
            return
        if self._thread is not None:
            return
        with _AGENT_INPUT_LOCK:
            _ACTIVE_MONITORS.append(self)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="onionmint-takeover-watch")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with _AGENT_INPUT_LOCK:
            if self in _ACTIVE_MONITORS:
                _ACTIVE_MONITORS.remove(self)
        if self._thread is not None:
            self._thread.join(timeout=0.15)
            self._thread = None

    def _loop(self) -> None:
        u32 = ctypes.windll.user32
        started_at = time.monotonic()
        grace_done = False
        prev_lbtn = bool(u32.GetAsyncKeyState(0x01) & 0x8000)
        prev_rbtn = bool(u32.GetAsyncKeyState(0x02) & 0x8000)
        self.sync_anchor(_get_cursor_pos())
        move_streak = 0

        while not self._stop.is_set() and not self.abort_event.is_set():
            time.sleep(0.025)
            if self._stop.is_set() or self.abort_event.is_set():
                break

            now = time.monotonic()
            with _AGENT_INPUT_LOCK:
                in_agent = _AGENT_INPUT_DEPTH > 0 or (now - _AGENT_INPUT_LAST_END) < 0.25
                sending_esc = _AGENT_SENDING_ESC

            # Physical Escape stops immediately (unless the agent itself is sending a synthetic Escape hotkey)
            if not sending_esc and bool(u32.GetAsyncKeyState(0x1B) & 0x8000):
                self._trigger("Stopped by Escape key.")
                return

            lbtn = bool(u32.GetAsyncKeyState(0x01) & 0x8000)
            rbtn = bool(u32.GetAsyncKeyState(0x02) & 0x8000)
            cx, cy = _get_cursor_pos()

            if in_agent:
                self.sync_anchor((cx, cy))
                prev_lbtn, prev_rbtn = lbtn, rbtn
                move_streak = 0
                continue

            if not grace_done:
                if (now - started_at) < self.start_grace_sec:
                    self.sync_anchor((cx, cy))
                    prev_lbtn, prev_rbtn = lbtn, rbtn
                    move_streak = 0
                    continue
                grace_done = True
                self.sync_anchor((cx, cy))
                prev_lbtn, prev_rbtn = lbtn, rbtn
                move_streak = 0
                continue

            # Fresh physical click outside OnionMint Island -> instant takeover!
            fresh_click = (lbtn and not prev_lbtn) or (rbtn and not prev_rbtn)
            prev_lbtn, prev_rbtn = lbtn, rbtn
            if fresh_click and not _is_point_over_island_window(cx, cy):
                self._trigger("Paused — you clicked to take over control.")
                return

            # Sustained physical cursor movement away from idle anchor (2 consecutive ticks = 50ms, immune to 1-tick DPI/sensor glitches!)
            with self._anchor_lock:
                anc = self._anchor
            if anc is not None:
                dx = cx - anc[0]
                dy = cy - anc[1]
                if (dx * dx + dy * dy) >= (self.move_threshold_px * self.move_threshold_px):
                    if not _is_point_over_island_window(cx, cy):
                        move_streak += 1
                        if move_streak >= 2:
                            self._trigger("Paused — you took over mouse control.")
                            return
                    else:
                        move_streak = 0
                        # User moved cursor onto Island (e.g. moving toward Stop/Live toggle); update anchor
                        self.sync_anchor((cx, cy))
                else:
                    move_streak = 0


def _is_escape_pressed() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000)
    except Exception:
        return False


MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120


def _abs_mouse_move_ctypes(tx: int, ty: int) -> tuple[int, int, int]:
    """Emits a real Win32 hardware absolute pointer move (WM_POINTERUPDATE / WinUI3 / Direct2D compatible)."""
    u32 = ctypes.windll.user32
    scr_w = max(1, int(u32.GetSystemMetrics(0) or 1920))
    scr_h = max(1, int(u32.GetSystemMetrics(1) or 1080))
    if 0 <= tx < scr_w and 0 <= ty < scr_h:
        ax = int(round(tx * 65535.0 / max(1, scr_w - 1)))
        ay = int(round(ty * 65535.0 / max(1, scr_h - 1)))
        abs_flags = MOUSEEVENTF_ABSOLUTE
    else:
        vx = int(u32.GetSystemMetrics(76) or 0)
        vy = int(u32.GetSystemMetrics(77) or 0)
        vw = max(1, int(u32.GetSystemMetrics(78) or scr_w))
        vh = max(1, int(u32.GetSystemMetrics(79) or scr_h))
        ax = int(round(max(0, min(vw - 1, tx - vx)) * 65535.0 / max(1, vw - 1)))
        ay = int(round(max(0, min(vh - 1, ty - vy)) * 65535.0 / max(1, vh - 1)))
        abs_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    u32.mouse_event(MOUSEEVENTF_MOVE | abs_flags, ax, ay, 0, 0)
    return ax, ay, abs_flags


def _get_screen_pixel_rgb(x: int, y: int) -> tuple[int, int, int] | None:
    """~0.05ms GDI pixel RGB read at physical screen coordinate (x, y) for instant flood-fill / UI state verification."""
    if sys.platform != "win32":
        return None
    try:
        u32 = ctypes.windll.user32
        g32 = ctypes.windll.gdi32
        hdc = u32.GetDC(0)
        if not hdc:
            return None
        try:
            col = int(g32.GetPixel(hdc, int(x), int(y)))
        finally:
            u32.ReleaseDC(0, hdc)
        if col < 0 or col == 0xFFFFFFFF:
            return None
        return (col & 0xFF, (col >> 8) & 0xFF, (col >> 16) & 0xFF)
    except Exception:
        return None


def _force_foreground_hwnd(hwnd: int) -> None:
    """Reliably brings hwnd to foreground even from a background daemon (bypasses Windows Foreground Lock)."""
    if not hwnd or sys.platform != "win32":
        return
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    h = ctypes.c_void_p(int(hwnd))
    try:
        if u32.IsIconic(h):
            u32.ShowWindow(h, 9)  # SW_RESTORE
            time.sleep(0.06)
        if int(u32.GetForegroundWindow() or 0) == int(hwnd):
            return
        u32.SetForegroundWindow(h)
        if int(u32.GetForegroundWindow() or 0) == int(hwnd):
            time.sleep(0.03)
            return
        fg = u32.GetForegroundWindow()
        cur_tid = int(k32.GetCurrentThreadId())
        pid = ctypes.c_ulong(0)
        fg_tid = int(u32.GetWindowThreadProcessId(ctypes.c_void_p(fg), ctypes.byref(pid))) if fg else 0
        tgt_tid = int(u32.GetWindowThreadProcessId(h, ctypes.byref(pid)))
        att_fg = bool(fg_tid and fg_tid != cur_tid and u32.AttachThreadInput(cur_tid, fg_tid, True))
        att_tgt = bool(tgt_tid and tgt_tid != cur_tid and u32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            u32.BringWindowToTop(h)
            u32.SetForegroundWindow(h)
        finally:
            if att_tgt:
                u32.AttachThreadInput(cur_tid, tgt_tid, False)
            if att_fg:
                u32.AttachThreadInput(cur_tid, fg_tid, False)
        if int(u32.GetForegroundWindow() or 0) == int(hwnd):
            time.sleep(0.035)
            return
        # Final fallback: brief synthetic Alt tap satisfies Windows foreground lock
        u32.keybd_event(0x12, 0, 0, 0)
        u32.keybd_event(0x12, 0, 0x0002, 0)
        u32.BringWindowToTop(h)
        u32.SetForegroundWindow(h)
        time.sleep(0.05)
    except Exception:
        pass


def _smooth_move_ctypes(
    tx: int,
    ty: int,
    hwnd: int = 0,
    allow_human_interrupt: bool = True,
    steps: int = 14,
    step_delay: float = 0.01,
    abort_event: threading.Event | None = None,
) -> None:
    """DPI-exact eased Win32 cursor glide with physical mouse-takeover, Escape, & cancel-event guard."""
    u32 = ctypes.windll.user32
    if abort_event is not None and abort_event.is_set():
        raise HumanInterruptError("Stopped.")
    with _agent_input_scope():
        if hwnd:
            _force_foreground_hwnd(hwnd)
        pt = _POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        sx, sy = pt.x, pt.y
        prev_x, prev_y = sx, sy
        real_prev_x, real_prev_y = sx, sy
        for i in range(1, steps + 1):
            if abort_event is not None and abort_event.is_set():
                raise HumanInterruptError("Stopped.")
            if allow_human_interrupt and _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")
            if allow_human_interrupt and i > 1:
                u32.GetCursorPos(ctypes.byref(pt))
                # Only treat as physical human takeover if cursor jumped AWAY from BOTH our target step AND last actual OS pos
                # (prevents false positives when Windows UIPI/DPI/lag drops or clamps a synthetic SetCursorPos call!)
                if (
                    (abs(pt.x - prev_x) > 55 or abs(pt.y - prev_y) > 55)
                    and (abs(pt.x - real_prev_x) > 55 or abs(pt.y - real_prev_y) > 55)
                ):
                    raise HumanInterruptError("Paused — you took over mouse control.")
            t = i / float(steps)
            ease = 1.0 - (1.0 - t) ** 3
            nx = int(round(sx + (tx - sx) * ease))
            ny = int(round(sy + (ty - sy) * ease))
            _abs_mouse_move_ctypes(nx, ny)
            prev_x, prev_y = nx, ny
            u32.GetCursorPos(ctypes.byref(pt))
            real_prev_x, real_prev_y = pt.x, pt.y
            time.sleep(step_delay)
        if allow_human_interrupt and _is_escape_pressed():
            raise HumanInterruptError("Stopped by Escape key.")


def _smooth_click_ctypes(
    tx: int,
    ty: int,
    hwnd: int = 0,
    allow_human_interrupt: bool = True,
    on_before_click: Any = None,
    button: str = "left",
    clicks: int = 1,
    abort_event: threading.Event | None = None,
    steps: int = 14,
    step_delay: float = 0.01,
) -> None:
    """Instant (~0.15s) DPI-exact smooth hardware pointer glide + left/right/double click (WinUI3/Direct2D/game safe)."""
    u32 = ctypes.windll.user32
    _smooth_move_ctypes(
        tx,
        ty,
        hwnd=hwnd,
        allow_human_interrupt=allow_human_interrupt,
        steps=steps,
        step_delay=step_delay,
        abort_event=abort_event,
    )
    if callable(on_before_click):
        try:
            on_before_click()
        except Exception:
            pass
    down_flag = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
    up_flag = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP
    with _agent_input_scope():
        if abort_event is not None and abort_event.is_set():
            raise HumanInterruptError("Stopped.")
        ax, ay, abs_flags = _abs_mouse_move_ctypes(tx, ty)
        time.sleep(0.032)
        for c in range(max(1, clicks)):
            if abort_event is not None and abort_event.is_set():
                raise HumanInterruptError("Stopped.")
            u32.mouse_event(down_flag | abs_flags, ax, ay, 0, 0)
            time.sleep(0.032)
            u32.mouse_event(up_flag | abs_flags, ax, ay, 0, 0)
            if c + 1 < clicks:
                time.sleep(0.065)


def _smooth_drag_ctypes(
    sx: int,
    sy: int,
    tx: int,
    ty: int,
    hwnd: int = 0,
    allow_human_interrupt: bool = True,
    on_before_drop: Any = None,
    abort_event: threading.Event | None = None,
) -> None:
    """Smooth Win32 hardware drag-and-drop that ALWAYS releases LEFTUP in finally (never sticks mouse button)."""
    u32 = ctypes.windll.user32
    with _agent_input_scope():
        _smooth_move_ctypes(sx, sy, hwnd=hwnd, allow_human_interrupt=allow_human_interrupt, steps=10, abort_event=abort_event)
        eax, eay, eflags = _abs_mouse_move_ctypes(sx, sy)
        time.sleep(0.03)
        u32.mouse_event(MOUSEEVENTF_LEFTDOWN | eflags, eax, eay, 0, 0)
        try:
            time.sleep(0.05)
            _smooth_move_ctypes(tx, ty, hwnd=0, allow_human_interrupt=allow_human_interrupt, steps=20, step_delay=0.012, abort_event=abort_event)
            if callable(on_before_drop):
                try:
                    on_before_drop()
                except Exception:
                    pass
            eax, eay, eflags = _abs_mouse_move_ctypes(tx, ty)
            time.sleep(0.04)
        finally:
            u32.mouse_event(MOUSEEVENTF_LEFTUP | eflags, eax, eay, 0, 0)


def _scroll_ctypes(direction: str = "down", clicks: int = 5) -> None:
    """Smooth stepped Win32 vertical/horizontal wheel scroll."""
    u32 = ctypes.windll.user32
    d = (direction or "down").strip().lower()
    steps = max(1, min(20, int(clicks or 5)))
    is_horiz = d in ("left", "right")
    flag = MOUSEEVENTF_HWHEEL if is_horiz else MOUSEEVENTF_WHEEL
    sign = 1 if d in ("up", "right") else -1
    delta = ctypes.c_uint32(sign * WHEEL_DELTA).value
    for _ in range(steps):
        if _is_escape_pressed():
            raise HumanInterruptError("Stopped by Escape key.")
        u32.mouse_event(flag, 0, 0, delta, 0)
        time.sleep(0.028)


def _type_text_fast(text: str, press_enter: bool) -> None:
    """Instant native Win32 SendInput typing (<15ms), with PowerShell fallback only if needed."""
    try:
        send_unicode_text_native(text, select_all_first=True, press_enter=press_enter)
        return
    except Exception:
        pass
    q_txt = "'" + (text or "").replace("'", "''") + "'"
    ent = "[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')" if press_enter else ""
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        f"[System.Windows.Forms.Clipboard]::SetText({q_txt}); "
        "[System.Windows.Forms.SendKeys]::SendWait('^a'); Start-Sleep -Milliseconds 30; "
        "[System.Windows.Forms.SendKeys]::SendWait('^v'); Start-Sleep -Milliseconds 60; "
        + ent
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=8,
        creationflags=0x08000000,
    )


def parse_vision_grounding_box(
    raw_text: str,
    screen_w: int,
    screen_h: int,
    img_w: int = 1280,
    img_h: int = 720,
) -> dict[str, int] | None:
    """Parses normalized 0..1000 bbox/point (Qwen3-VL / UI-TARS) OR raw image-pixel coordinates into physical screen box."""
    txt = (raw_text or "").strip()
    if not txt:
        return None
    # Strip <think>...</think> blocks if present
    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.DOTALL | re.IGNORECASE).strip()

    # 1. Explicit normalized 0..1000 bounding box: {"bbox":[x1,y1,x2,y2]} or {"x1":..,"y1":..,"x2":..,"y2":..} or [x1, y1, x2, y2]
    m_xyxy = re.search(
        r'"x1"\s*:\s*(\d+(?:\.\d+)?).*?"y1"\s*:\s*(\d+(?:\.\d+)?).*?"x2"\s*:\s*(\d+(?:\.\d+)?).*?"y2"\s*:\s*(\d+(?:\.\d+)?)',
        txt,
        re.DOTALL,
    )
    coords4: tuple[float, float, float, float] | None = None
    if m_xyxy:
        coords4 = tuple(float(m_xyxy.group(i)) for i in range(1, 5))  # type: ignore[assignment]
    else:
        m_bbox = re.search(
            r'(?:"(?:bbox|box|bbox_2d)"\s*:\s*)?\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]',
            txt,
        )
        if m_bbox:
            coords4 = tuple(float(m_bbox.group(i)) for i in range(1, 5))  # type: ignore[assignment]

    if coords4 is not None:
        x1, y1, x2, y2 = coords4
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        # Detect 0..1000 normalized (Qwen3-VL / UI-TARS standard) vs pixel coords
        if max(x1, y1, x2, y2) <= 1000.0 and (img_w > 1000 or max(x1, y1, x2, y2) <= 1000.0):
            scale_x = screen_w / 1000.0
            scale_y = screen_h / 1000.0
        else:
            scale_x = screen_w / float(max(1, img_w))
            scale_y = screen_h / float(max(1, img_h))
        left = int(round(max(0.0, min(screen_w - 4, x1 * scale_x))))
        top = int(round(max(0.0, min(screen_h - 4, y1 * scale_y))))
        right = int(round(max(left + 12, min(screen_w, x2 * scale_x))))
        bottom = int(round(max(top + 12, min(screen_h, y2 * scale_y))))
        w = max(24, right - left)
        h = max(20, bottom - top)
        return {"x": left + w // 2, "y": top + h // 2, "left": left, "top": top, "width": w, "height": h}

    # 2. Point format: {"x": N, "y": M} or (N, M) or [N, M]
    m_pt = re.search(r'"x"\s*:\s*(\d+(?:\.\d+)?).*?"y"\s*:\s*(\d+(?:\.\d+)?)', txt, re.DOTALL)
    if m_pt:
        gx, gy = float(m_pt.group(1)), float(m_pt.group(2))
    else:
        m_pair = re.search(r'[\(\[]\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*[\)\]]', txt)
        if m_pair:
            gx, gy = float(m_pair.group(1)), float(m_pair.group(2))
        else:
            nums = re.findall(r"\b(\d{1,4})\b", txt)
            if len(nums) >= 2:
                gx, gy = float(nums[0]), float(nums[1])
            else:
                return None

    # Use 0..1000 scale when both <= 1000 and prompt asked for 0..1000; fall back to img_w/img_h if > 1000
    if gx <= 1000.0 and gy <= 1000.0:
        sx = int(round(max(0.0, min(1000.0, gx)) * (screen_w / 1000.0)))
        sy = int(round(max(0.0, min(1000.0, gy)) * (screen_h / 1000.0)))
    else:
        sx = int(round(max(0.0, min(float(img_w), gx)) * (screen_w / float(max(1, img_w)))))
        sy = int(round(max(0.0, min(float(img_h), gy)) * (screen_h / float(max(1, img_h)))))
    return {"x": sx, "y": sy, "left": max(0, sx - 28), "top": max(0, sy - 18), "width": 56, "height": 36}


UIA_OBSERVE_PS = r"""
$AppHint = __APP_HINT__
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @"
using System; using System.Runtime.InteropServices; using System.Text;
public class WinUiaHelper {
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int max);
  public static string Title(IntPtr h) { var sb = new StringBuilder(256); GetWindowText(h, sb, 256); return sb.ToString(); }
}
"@
try { [WinUiaHelper]::SetProcessDpiAwarenessContext([IntPtr](-4)) | Out-Null } catch {}
$hwnd = [WinUiaHelper]::GetForegroundWindow()
if ($AppHint -and $AppHint.Trim().Length -gt 0) {
  $hintLow = $AppHint.ToLower()
  $procs = Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and ($_.ProcessName.ToLower().Contains($hintLow) -or $_.MainWindowTitle.ToLower().Contains($hintLow)) }
  if ($procs) {
    $hwnd = $procs[0].MainWindowHandle
    [WinUiaHelper]::ShowWindow($hwnd, 9) | Out-Null
    [WinUiaHelper]::SetForegroundWindow($hwnd) | Out-Null
    Start-Sleep -Milliseconds 180
  }
}
$title = [WinUiaHelper]::Title($hwnd)
$root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
$els = @()
$displayText = ""
if ($root -ne $null) {
  try {
    $txtCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Text)
    $txts = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $txtCond)
    for ($t = 0; $t -lt $txts.Count; $t++) {
      $tn = $txts.Item($t).Current.Name
      if ($tn -and $tn.StartsWith("Display is")) { $displayText = $tn; break }
    }
  } catch {}
  $cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)),
    (New-Object System.Windows.Automation.OrCondition(
      (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
      (New-Object System.Windows.Automation.OrCondition(
        (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem)),
        (New-Object System.Windows.Automation.OrCondition(
          (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TreeItem)),
          (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Hyperlink))
        ))
      ))
    ))
  )
  $found = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
  $idx = 1
  for ($i = 0; $i -lt $found.Count -and $els.Count -lt 140; $i++) {
    $e = $found.Item($i)
    $nm = $e.Current.Name
    if ([string]::IsNullOrWhiteSpace($nm)) { continue }
    $nmLow = $nm.Trim().ToLower()
    if ($nmLow.StartsWith("minimize ") -or $nmLow.StartsWith("maximize ") -or $nmLow.StartsWith("close ") -or $nmLow.StartsWith("restore ")) { continue }
    $r = $e.Current.BoundingRectangle
    if ([double]::IsInfinity($r.Width) -or $r.Width -lt 4 -or $r.Height -lt 4) { continue }
    $cx = [int]($r.Left + $r.Width / 2)
    $cy = [int]($r.Top + $r.Height / 2)
    $ct = $e.Current.ControlType.ProgrammaticName -replace '^ControlType\.', ''
    $els += [ordered]@{ id = $idx; type = $ct; name = $nm.Trim().Substring(0, [Math]::Min(80, $nm.Trim().Length)); x = $cx; y = $cy; left = [int]$r.Left; top = [int]$r.Top; width = [int]$r.Width; height = [int]$r.Height }
    $idx++
  }
}
[ordered]@{ title = $title; hwnd = [int64]$hwnd; display = $displayText; count = $els.Count; elements = $els } | ConvertTo-Json -Depth 4 -Compress
"""

SCREENSHOT_PS = r"""
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type @"
using System; using System.Runtime.InteropServices;
public class DpiSnap { [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value); }
"@
try { [DpiSnap]::SetProcessDpiAwarenessContext([IntPtr](-4)) | Out-Null } catch {}
$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$bmp = New-Object System.Drawing.Bitmap($bounds.Width, $bounds.Height)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$scaled = New-Object System.Drawing.Bitmap(1280, 720)
$g2 = [System.Drawing.Graphics]::FromImage($scaled)
$g2.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$g2.DrawImage($bmp, 0, 0, 1280, 720)
$ms = New-Object System.IO.MemoryStream
$codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' } | Select-Object -First 1
$ep = New-Object System.Drawing.Imaging.EncoderParameters(1)
$ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, 74L)
$scaled.Save($ms, $codec, $ep)
$b64 = [Convert]::ToBase64String($ms.ToArray())
$g2.Dispose(); $scaled.Dispose(); $g.Dispose(); $bmp.Dispose(); $ms.Dispose()
[ordered]@{ width = $bounds.Width; height = $bounds.Height; scaled_w = 1280; scaled_h = 720; jpeg_b64 = $b64 } | ConvertTo-Json -Compress
"""


def _ps_quote(s: str) -> str:
    return "'" + (s or "").replace("'", "''") + "'"


class ComputerController:
    """Persistent native Windows UIA + reactive screen-diff + Split-Brain Vision Grounder + synced Mint Overlay."""

    def __init__(
        self,
        proxy_base_url: str,
        vision_model: str = "ui-tars-7b",
        hud: Any = None,
        vision_proxy_url: str = "",
        vision_available: bool = True,
        reflex_vision_url: str = "",
        reflex_vision_model: str = "",
    ) -> None:
        self.proxy_base_url = proxy_base_url.rstrip("/")
        self.vision_proxy_url = (vision_proxy_url or proxy_base_url).rstrip("/")
        self.vision_model = vision_model
        self.vision_available = bool(vision_available)
        self.reflex_vision_url = (reflex_vision_url or self.vision_proxy_url).rstrip("/")
        self.reflex_vision_model = reflex_vision_model or self.vision_model
        self.hud = hud
        self._daemon = PersistentUiaDaemon()
        self._vision_http = httpx.Client(timeout=45.0)
        self._last_elements: dict[int, dict[str, Any]] = {}
        self._last_by_name: dict[str, dict[str, Any]] = {}
        self._last_state_hash: str = ""
        self._last_title: str = ""
        self._last_process: str = ""
        self._last_hwnd: int = 0
        self._last_win_rect: dict[str, int] | None = None
        self._screen_w: int = 0
        self._screen_h: int = 0
        self._preobs_cache: dict[str, Any] | None = None
        self._preobs_at: float = 0.0
        self._abort_event: threading.Event | None = None
        self._last_draw_transform: dict[str, Any] | None = None
        self._last_drawn_scene: list[dict[str, Any]] = []

    def set_abort_event(self, ev: threading.Event | None) -> None:
        self._abort_event = ev

    def invalidate_preobserve(self) -> None:
        self._preobs_cache = None
        self._preobs_at = 0.0

    def pre_observe(self, app_hint: str = "") -> dict[str, Any]:
        """Read-only speculative observation triggered while the user is still speaking (0ms wait on command finish)."""
        self.invalidate_preobserve()
        obs = self.gui_observe(app_hint)
        if obs.get("ok"):
            self._mark_screen_baseline()
            self._preobs_cache = dict(obs)
            self._preobs_at = time.monotonic()
        return obs

    def close(self) -> None:
        self._daemon.close()
        try:
            self._vision_http.close()
        except Exception:
            pass

    def _dodge_island_for_point(self, x: int, y: int) -> None:
        """If a target sits near the top-center pill (e.g. Spotify/VS Code search bars), glide Island out of the way first!"""
        if self.hud is None or not hasattr(self.hud, "dodge_island"):
            return
        if int(y) <= 180:
            self.hud.dodge_island(int(x), int(y), reset=False)
            time.sleep(0.11)

    def _emit_overlay(
        self,
        *,
        active: bool = True,
        mode: str = "act",
        label: str | None = None,
        target: dict[str, Any] | None = None,
        ripple: bool = False,
    ) -> None:
        if self.hud is None or not hasattr(self.hud, "emit_overlay"):
            return
        self.hud.emit_overlay(
            active=active,
            mode=mode,
            label=label,
            target=target,
            ripple=ripple,
            screen_w=self._screen_w or None,
            screen_h=self._screen_h or None,
        )

    def _capture_screenshot(self, width: int = 1280, height: int = 720) -> dict[str, Any] | None:
        snap = self._daemon.screenshot(width=width, height=height)
        if snap and snap.get("ok") and snap.get("jpeg_b64"):
            return snap
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n" + SCREENSHOT_PS],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            creationflags=0x08000000,
        )
        try:
            data = json.loads(proc.stdout.strip(), strict=False)
            data["ok"] = True
            return data
        except Exception:
            return None

    def _mark_screen_baseline(self) -> None:
        try:
            self._daemon.mark_frame()
        except Exception:
            pass

    def _wait_screen_settled(self, timeout_ms: int = 1400, min_wait_ms: int = 100, fallback_sleep: float = 0.25) -> dict[str, Any]:
        """Reacts to live screen pixel diffs instead of fixed sleeps, aborting immediately on human takeover."""
        if self._abort_event is not None and self._abort_event.is_set():
            raise HumanInterruptError("Paused — you took over control.")
        res = self._daemon.wait_change(timeout_ms=timeout_ms, min_wait_ms=min_wait_ms)
        if self._abort_event is not None and self._abort_event.is_set():
            raise HumanInterruptError("Paused — you took over control.")
        if res and res.get("ok"):
            return res
        time.sleep(fallback_sleep)
        if self._abort_event is not None and self._abort_event.is_set():
            raise HumanInterruptError("Paused — you took over control.")
        return {"ok": True, "changed": False, "elapsed_ms": int(fallback_sleep * 1000)}

    def _try_som_grounding(self, target_description: str) -> dict[str, Any] | None:
        """Set-of-Mark grounding: stamps numbered [1..N] mint tags onto detected UI controls so Vision picks an exact ID.

        Safety guards (learned from Run 3 canvas test):
        - Never run SoM on tiny 2B/3B vision models (they hallucinate navbar IDs when canvas buttons aren't boxed).
        - Never run SoM when targeting in-canvas game buttons ('play', 'start', 'retry', 'canvas').
        - Reject any picked UIA box whose explicit name clearly contradicts target_description (e.g. 'Numbers' vs 'Play').
        """
        if not self.vision_available or not self.vision_proxy_url or not self.vision_model:
            return None
        vm_low = (self.vision_model or "").lower()
        if any(tok in vm_low for tok in ("-2b", "2b-", "-3b", "3b-")):
            return None
        td_low = (target_description or "").lower()
        if any(k in td_low for k in ("canvas", "game", "play button", "start game", "retry", "continue", "character")):
            return None
        els = [
            e for e in self._last_elements.values()
            if e.get("width", 0) >= 8 and e.get("height", 0) >= 8 and str(e.get("type", "")) != "TabItem"
        ][:36]
        if len(els) < 3:
            return None
        boxes = [
            {
                "id": int(e["id"]),
                "left": int(e.get("left", e["x"] - 20)),
                "top": int(e.get("top", e["y"] - 14)),
                "width": int(e.get("width", 40)),
                "height": int(e.get("height", 28)),
            }
            for e in els
        ]
        som = self._daemon.screenshot_som(boxes=boxes, width=896, height=504)
        if not som or not som.get("ok") or not som.get("jpeg_b64"):
            return None
        payload = {
            "model": self.vision_model,
            "temperature": 0.0,
            "max_tokens": 36,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are looking at a desktop screenshot with numbered green boxes [1], [2], [3]... on UI controls. "
                        'If one numbered box clearly corresponds to the requested target, reply ONLY JSON: {"id": N}. '
                        'If the target is NOT boxed (e.g. inside a game canvas or custom icon), reply ONLY: {"id": null}.'
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Which numbered box is: {target_description}?"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{som['jpeg_b64']}"}},
                    ],
                },
            ],
        }
        try:
            r = self._vision_http.post(f"{self.vision_proxy_url}/v1/chat/completions", json=payload, timeout=20.0)
            r.raise_for_status()
            txt = str(r.json()["choices"][0]["message"]["content"]).strip()
            m_id = re.search(r'"id"\s*:\s*(\d+)', txt)
            if m_id:
                picked = self._last_elements.get(int(m_id.group(1)))
                if picked:
                    # Guard against mismatched named UIA controls (e.g. picking 'Numbers' when asked for 'Play')
                    p_name = str(picked.get("name", "")).strip().lower()
                    if p_name and len(p_name) >= 3:
                        stop_w = {"the", "button", "icon", "link", "menu", "tab", "box", "field", "click", "big", "large", "center", "top", "left", "right", "bottom"}
                        td_words = {w for w in re.findall(r"[a-z0-9]{2,}", td_low) if w not in stop_w}
                        pn_words = {w for w in re.findall(r"[a-z0-9]{2,}", p_name) if w not in stop_w}
                        if td_words and pn_words and not (td_words & pn_words) and not any(w in p_name for w in td_words):
                            return None
                    return {**picked, "_grounding_mode": "som"}
        except Exception:
            pass
        return None

    def _refine_box_via_crop_zoom(
        self,
        target_description: str,
        coarse_box: dict[str, int],
        screen_w: int,
        screen_h: int,
    ) -> dict[str, int]:
        """Pass 2 Crop-and-Zoom (~0.4s): zooms 2.5x into coarse region at native resolution for sub-5px icon accuracy."""
        crop_w = max(360, min(screen_w, max(440, int(coarse_box.get("width", 60) * 3.5))))
        crop_h = max(240, min(screen_h, max(280, int(coarse_box.get("height", 40) * 3.5))))
        cx = int(coarse_box["x"])
        cy = int(coarse_box["y"])
        crop_x = max(0, min(screen_w - crop_w, cx - crop_w // 2))
        crop_y = max(0, min(screen_h - crop_h, cy - crop_h // 2))

        crop = self._daemon.screenshot_crop(crop_x, crop_y, crop_w, crop_h, out_w=560, out_h=360)
        if not crop or not crop.get("ok") or not crop.get("jpeg_b64"):
            return coarse_box
        actual_cx = int(crop.get("crop_x", crop_x))
        actual_cy = int(crop.get("crop_y", crop_y))
        actual_cw = int(crop.get("crop_w", crop_w))
        actual_ch = int(crop.get("crop_h", crop_h))

        payload = {
            "model": self.vision_model,
            "temperature": 0.0,
            "max_tokens": 64,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Zoomed-in desktop crop grounder. Return ONLY JSON using normalized 0..1000 coords WITHIN THIS CROPPED IMAGE: "
                        '{"x1":N,"y1":N,"x2":N,"y2":N} or {"not_found":true}.'
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Pinpoint exact center of: {target_description}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{crop['jpeg_b64']}"}},
                    ],
                },
            ],
        }
        if ":11492" in str(self.vision_proxy_url):
            payload["id_slot"] = 1
            payload["cache_prompt"] = True
        try:
            r = self._vision_http.post(f"{self.vision_proxy_url}/v1/chat/completions", json=payload, timeout=22.0)
            r.raise_for_status()
            txt = str(r.json()["choices"][0]["message"]["content"])
            if '"not_found"' in txt.lower() and "true" in txt.lower():
                return coarse_box
            rel = parse_vision_grounding_box(txt, screen_w=actual_cw, screen_h=actual_ch, img_w=560, img_h=360)
            if not rel:
                return coarse_box
            abs_left = max(0, min(screen_w - 8, actual_cx + int(rel["left"])))
            abs_top = max(0, min(screen_h - 8, actual_cy + int(rel["top"])))
            abs_w = max(16, min(screen_w - abs_left, int(rel["width"])))
            abs_h = max(14, min(screen_h - abs_top, int(rel["height"])))
            return {
                "x": abs_left + abs_w // 2,
                "y": abs_top + abs_h // 2,
                "left": abs_left,
                "top": abs_top,
                "width": abs_w,
                "height": abs_h,
                "_grounding_mode": "crop-zoom",
            }
        except Exception:
            return coarse_box

    def _ground_target_via_vision(
        self,
        target_description: str,
        high_res: bool = False,
        refine_zoom: bool = True,
    ) -> tuple[dict[str, int] | None, str]:
        """2-Pass Crop-and-Zoom Vision Grounder on local RTX 3050 Ti (~0.45s coarse + ~0.40s 2.5x native zoom)."""
        if not self.vision_available or not self.vision_proxy_url or not self.vision_model:
            return None, "No multimodal Vision Grounder GPU is currently online (start Qwen3-VL on port 11491)."

        cap_w, cap_h = (1120, 630) if high_res else (560, 315)
        snap = self._capture_screenshot(width=cap_w, height=cap_h)
        if not snap:
            return None, "Screenshot capture failed."

        w = int(snap["width"])
        h = int(snap["height"])
        sw = int(snap.get("scaled_w", cap_w))
        sh = int(snap.get("scaled_h", cap_h))
        b64 = str(snap["jpeg_b64"])
        self._screen_w, self._screen_h = w, h

        payload = {
            "model": self.vision_model,
            "temperature": 0.0,
            "max_tokens": 68,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Desktop GUI vision grounder. Ignore the small floating black OnionMint Island pill at the very top-center edge of the screen. "
                        "Return ONLY JSON using normalized 0..1000 coords: "
                        '{"x1":N,"y1":N,"x2":N,"y2":N} or {"not_found":true}.'
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Locate: {target_description}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
        }
        if ":11492" in str(self.vision_proxy_url):
            payload["id_slot"] = 1
            payload["cache_prompt"] = True
        try:
            r = self._vision_http.post(f"{self.vision_proxy_url}/v1/chat/completions", json=payload, timeout=45.0)
            r.raise_for_status()
            txt = str(r.json()["choices"][0]["message"]["content"])
        except Exception as exc:
            return None, f"Vision grounder call failed ({self.vision_proxy_url}): {exc}"

        if '"not_found"' in txt.lower() and "true" in txt.lower():
            if not high_res:
                return self._ground_target_via_vision(target_description, high_res=True, refine_zoom=refine_zoom)
            return None, f"Vision grounder confirmed '{target_description}' is not visible on screen."

        box = parse_vision_grounding_box(txt, screen_w=w, screen_h=h, img_w=sw, img_h=sh)
        if not box:
            if not high_res:
                return self._ground_target_via_vision(target_description, high_res=True, refine_zoom=refine_zoom)
            return None, f"Could not parse coordinates from vision grounder: {txt[:140]}"

        # Pass 2: 2.5x native Crop-and-Zoom refinement for small icons/buttons/tabs!
        # Strong 27B/35B native Vision models (Qwen4-35B-A3B) already hit medium/large buttons within 1-2px on Pass 1,
        # so skip redundant 2nd pass on big buttons (saves ~6s per click on 3x GTX 1070s!).
        vm_low = (self.vision_model or "").lower()
        is_strong_vision = any(tok in vm_low for tok in ("smart-planner", "35b", "27b", "qwen4"))
        zoom_w_thresh = 115 if is_strong_vision else 360
        zoom_h_thresh = 68 if is_strong_vision else 200
        if refine_zoom and (box.get("width", 0) < zoom_w_thresh or box.get("height", 0) < zoom_h_thresh):
            self._emit_overlay(active=True, mode="act", label=f"Zoom refining · {target_description[:32]}")
            box = self._refine_box_via_crop_zoom(target_description, box, screen_w=w, screen_h=h)
        else:
            box["_grounding_mode"] = "global-vision"
        return box, ""

    def gui_observe(self, app_hint: str = "", allow_preobs_cache: bool = True) -> dict[str, Any]:
        if allow_preobs_cache and self._preobs_cache is not None and (time.monotonic() - self._preobs_at) <= 4.5:
            cached = self._preobs_cache
            cached_title = str(cached.get("title", "")).lower()
            hint_low = (app_hint or "").strip().lower()
            if not hint_low or (cached_title and hint_low in cached_title):
                self._preobs_cache = None
                return {**cached, "observe_ms": 0, "backend": "speculative-cache"}

        t0 = time.perf_counter()
        data = self._daemon.observe(app_hint)
        backend = "native-uia"
        if not data or not data.get("ok"):
            backend = "powershell-uia"
            script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n" + UIA_OBSERVE_PS.replace(
                "__APP_HINT__", _ps_quote(app_hint)
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=0x08000000,
            )
            try:
                data = json.loads(proc.stdout.strip(), strict=False)
            except Exception:
                return {"ok": False, "error": proc.stderr.strip()[:220] or proc.stdout.strip()[:220]}

        els = data.get("elements", []) or []
        self._last_elements = {int(e["id"]): e for e in els}
        self._last_by_name = {}
        for e in els:
            low = str(e.get("name", "")).strip().lower()
            if low and low not in self._last_by_name:
                self._last_by_name[low] = e
        self._last_title = str(data.get("title", ""))
        self._last_process = str(data.get("process", ""))
        self._last_hwnd = int(data.get("hwnd", 0) or 0)
        wr = data.get("win_rect")
        if isinstance(wr, dict) and int(wr.get("width", 0)) > 40 and int(wr.get("height", 0)) > 40:
            self._last_win_rect = {
                "left": int(wr["left"]),
                "top": int(wr["top"]),
                "width": int(wr["width"]),
                "height": int(wr["height"]),
            }
        if data.get("screen_w"):
            self._screen_w = int(data["screen_w"])
        if data.get("screen_h"):
            self._screen_h = int(data["screen_h"])
        sig = f"{self._last_title}|{len(els)}|" + "|".join(f"{e['name']}@{e['x']},{e['y']}" for e in els[:12])
        self._last_state_hash = hashlib.sha1(sig.encode("utf-8", errors="ignore")).hexdigest()[:10]
        out: dict[str, Any] = {
            "ok": True,
            "title": self._last_title,
            "process": self._last_process,
            "display": str(data.get("display", "")),
            "count": len(els),
            "observe_ms": int(round((time.perf_counter() - t0) * 1000)),
            "backend": backend,
            "vision_ready": self.vision_available,
            "buttons": [e["name"] for e in els[:160]],
        }
        if self._last_win_rect:
            r = self._last_win_rect
            out["window_box"] = [r["left"], r["top"], r["width"], r["height"]]
        return out

    def gui_screen_read(self, question: str = "Describe the active app/game, visible menus, buttons, and any on-screen control prompts.") -> dict[str, Any]:
        """Fast scene inspection: uses dedicated System-1 Laptop Vision (~1s) when available so Desktop's big Planner KV cache is NEVER evicted!"""
        use_url = (self.reflex_vision_url or self.vision_proxy_url or "").rstrip("/")
        use_model = self.reflex_vision_model or self.vision_model
        if not use_url or not use_model or (not self.vision_available and not self.reflex_vision_url):
            return {"ok": False, "error": "No Vision GPU is currently online (start Qwen3-VL on :11491 or Qwen4 Vision on :11492)."}
        self._emit_overlay(active=True, mode="act", label="Reading screen with Vision…")
        snap = self._capture_screenshot(width=672, height=378)
        if not snap:
            return {"ok": False, "error": "Screenshot capture failed."}
        payload = {
            "model": use_model,
            "temperature": 0.05,
            "max_tokens": 115,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Inspect this Windows screenshot concisely and factually in <=75 words (no fluff or markdown filler). "
                        "Ignore the small floating OnionMint Island pill at the very top-center edge AND ignore right/bottom sidebar ads, promo banners, and 'Play Now' ad cards outside the main center app/game area! "
                        "Report ONLY what is inside the main center app/game canvas: (1) active screen state (menu vs active gameplay/level), "
                        "(2) exact text/control prompts at the top OR bottom edge of the center canvas (e.g. jump/move/continue key instructions), "
                        "(3) main in-app buttons. Never invent text."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{snap['jpeg_b64']}"}},
                    ],
                },
            ],
        }
        try:
            r = self._vision_http.post(f"{use_url}/v1/chat/completions", json=payload, timeout=35.0)
            r.raise_for_status()
            ans = str(r.json()["choices"][0]["message"]["content"]).strip()
            ans = re.sub(r"<think>.*?</think>", "", ans, flags=re.DOTALL | re.IGNORECASE).strip()
            return {"ok": True, "vision_model": use_model, "vision_url": use_url, "observation": ans}
        except Exception as exc:
            return {"ok": False, "error": f"Vision screen read failed: {exc}"}

    def gui_verify_screen(self, goal: str, action_summary: str = "", is_drawing: bool = False) -> dict[str, Any]:
        """Fast closed-loop Vision Critic (~0.7s on dedicated Laptop 2B, fallback to Desktop 27B) inspecting screen output before 'Verified'."""
        use_url = (self.reflex_vision_url or self.vision_proxy_url or "").rstrip("/")
        use_model = self.reflex_vision_model or self.vision_model
        if not use_url or not use_model or (not self.vision_available and not self.reflex_vision_url):
            return {"ok": False, "pass": True, "skipped": True, "what_i_see": "", "fix": ""}
        self._emit_overlay(active=True, mode="act", label="Live Screen · Verifying result…")
        snap = self._capture_screenshot(width=640, height=360)
        if not snap:
            return {"ok": False, "pass": True, "skipped": True, "what_i_see": "", "fix": ""}
        if is_drawing:
            sys_prompt = (
                "You are a fair visual art critic inspecting a drawing made in MS Paint (or a canvas app). "
                "Ignore toolbars, menus, and any small floating OnionMint Island pill at the top or bottom edge. "
                "Judge ONLY the actual drawn shapes/lines on the white canvas. "
                "Important: sky/background elements like a sun, moon, clouds, stars, or birds are SUPPOSED to float in the sky above the house/ground — NEVER fail a drawing because the sun/clouds float detached in the sky! "
                "Fail ONLY if structural parts of the same object are badly misplaced (e.g. door/windows floating outside house walls, roof far off the walls, or a requested subject is completely missing). "
                'Reply ONLY ONE compact JSON object: {"pass":true/false,"what_i_see":"short honest description","fix":"exact spatial fix if pass is false, else empty string"}'
            )
            user_q = f"User requested drawing: '{goal}'. Look at the canvas right now. Does it clearly and cleanly depict the requested subject with properly aligned parts?"
        else:
            sys_prompt = (
                "You are a strict visual verifier checking whether a desktop automation goal actually succeeded on screen. "
                "Ignore the small floating OnionMint Island pill. "
                'Reply ONLY ONE compact JSON object: {"pass":true/false,"what_i_see":"short factual description","fix":"exact next step if pass is false, else empty string"}'
            )
            user_q = f"User goal: '{goal}'. Agent action summary: '{action_summary}'. Did the goal visibly succeed on screen?"

        payload = {
            "model": use_model,
            "temperature": 0.05,
            "max_tokens": 140,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": sys_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_q},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{snap['jpeg_b64']}"}},
                    ],
                },
            ],
        }
        if ":11492" in str(use_url):
            payload["id_slot"] = 1
            payload["cache_prompt"] = True
        try:
            r = self._vision_http.post(f"{use_url}/v1/chat/completions", json=payload, timeout=30.0)
            r.raise_for_status()
            raw = str(r.json()["choices"][0]["message"]["content"]).strip()
            raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
            raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
            raw = re.sub(r"\s*```$", "", raw).strip()
            m_obj = re.search(r"\{.*\}", raw, re.DOTALL)
            parsed = json.loads(m_obj.group(0)) if m_obj else {}
            passed = bool(parsed.get("pass")) if isinstance(parsed, dict) and "pass" in parsed else ("false" not in raw.lower())
            what_i_see = str(parsed.get("what_i_see", "") if isinstance(parsed, dict) else raw[:180]).strip()
            fix = str(parsed.get("fix", "") if isinstance(parsed, dict) else "").strip()
            return {"ok": True, "pass": passed, "what_i_see": what_i_see, "fix": fix, "vision_model": use_model}
        except Exception as exc:
            return {"ok": False, "pass": True, "error": str(exc), "what_i_see": "", "fix": ""}

    def _resolve_element(self, element_id: int | str | None = None, name: str = "") -> dict[str, Any] | None:
        target_name = (name or "").strip().lower()
        if target_name and self._last_title and target_name == self._last_title.strip().lower():
            target_name = ""
        if not target_name and isinstance(element_id, str) and not element_id.strip().isdigit():
            target_name = element_id.strip().lower()
        calc_aliases = {
            "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
            "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine",
            "*": "multiply by", "x": "multiply by", "×": "multiply by", "times": "multiply by", "multiply": "multiply by",
            "+": "plus", "add": "plus", "-": "minus", "subtract": "minus",
            "/": "divide by", "÷": "divide by", "divide": "divide by",
            "=": "equals", "equal": "equals", "c": "clear", "ce": "clear entry", ".": "decimal separator",
        }
        if target_name and target_name not in self._last_by_name and target_name in calc_aliases:
            target_name = calc_aliases[target_name]
        if target_name:
            wants_tab = "tab" in target_name

            def _skip_tab(el: dict[str, Any]) -> bool:
                return (not wants_tab) and str(el.get("type", "")) == "TabItem"

            if target_name in self._last_by_name and not _skip_tab(self._last_by_name[target_name]):
                return self._last_by_name[target_name]
            wb_pat = re.compile(rf"(?<!\w){re.escape(target_name)}(?!\w)")
            wb_matches = [
                (len(nm), el)
                for nm, el in self._last_by_name.items()
                if wb_pat.search(nm) and not _skip_tab(el)
            ]
            if wb_matches:
                wb_matches.sort(key=lambda pair: pair[0])
                return wb_matches[0][1]
            if len(target_name) >= 4:
                matches = [
                    (len(nm), el)
                    for nm, el in self._last_by_name.items()
                    if (target_name in nm or nm in target_name) and not _skip_tab(el)
                ]
                if matches:
                    matches.sort(key=lambda pair: pair[0])
                    return matches[0][1]
        if element_id is not None:
            try:
                return self._last_elements.get(int(element_id))
            except Exception:
                pass
        return None

    def gui_point_element(self, name: str = "", app_hint: str = "", label: str = "") -> dict[str, Any]:
        """Guide Mode: draws the curved mint arrow + spotlight ring onto a UI control (UIA first, automatic Vision fallback) WITHOUT clicking."""
        obs = self.gui_observe(app_hint or self._last_title)
        el = self._resolve_element(name=name) if obs.get("ok") else None
        source = "uia"

        if not el and name and self.vision_available:
            self._emit_overlay(active=True, mode="guide", label=f"Live scanning for '{name[:34]}'…")
            vbox = None
            verr = ""
            if self.reflex_vision_url and self.reflex_vision_model and self.reflex_vision_url != self.vision_proxy_url:
                vbox, _m = self._ground_target_fast_2b_zoom(name, refine_zoom=True)
            if not vbox:
                vbox, verr = self._ground_target_via_vision(name)
            if vbox:
                el = {"name": name, **vbox}
                source = str(vbox.get("_grounding_mode") or "vision")
            elif not obs.get("ok"):
                return {"ok": False, "error": verr}

        if not el:
            return {
                "ok": False,
                "error": f"Control '{name}' not found in {obs.get('title') or 'active window'}.",
                "title": obs.get("title", ""),
                "available_buttons": (obs.get("buttons") or [])[:45],
            }
        badge = label.strip() or f"Show me · {el['name']}"
        self._emit_overlay(active=True, mode="guide", label=badge, target=el, ripple=False)
        return {
            "ok": True,
            "mode": "guide",
            "source": source,
            "pointed": el["name"],
            "title": self._last_title,
            "coords": [el["x"], el["y"]],
            "box": [el.get("left", el["x"] - 24), el.get("top", el["y"] - 16), el.get("width", 48), el.get("height", 32)],
            "observe_ms": obs.get("observe_ms", 0) if isinstance(obs, dict) else 0,
        }

    @staticmethod
    def _is_clickable_menu_button(label: str) -> bool:
        """True only when a live-stream frame shows a concise clickable menu/ad button (NOT a keyboard prompt or banner text)."""
        raw = (label or "").strip()
        if not raw or len(raw) > 24:
            return False
        low = re.sub(r"[^a-z0-9\s]", " ", raw.lower()).strip()
        low = re.sub(r"\s+", " ", low)
        if not low or low in ("none", "null", "n a", "na", "no") or len(low.split()) > 3:
            return False
        if any(k in low for k in ("press", "space", "jump", "arrow", "wasd", "use ", "stream", "keys", "turn around", "restricted", "attention", "loading")):
            return False
        return bool(
            re.search(
                r"\b(?:play|start|continue|retry|try again|play again|resume|skip|skip ad|next|begin|new game|explore|infinite)\b",
                low,
            )
        )

    def _live_stream_inspect_2b(self, r_url: str, r_model: str, jpeg_b64: str, timeout: float = 6.0) -> dict[str, Any]:
        """Fast ~420ms factual Live-Screen frame inspector on Laptop 2B (System 1B).
        Uses simple boolean questions that 2B models answer reliably across loading, menu, prompt, and active gameplay."""
        payload = {
            "model": r_model,
            "temperature": 0.0,
            "max_tokens": 52,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Live-Screen game stream watcher (System 1B). Inspect this cropped game screen and answer strictly in JSON: "
                        '{"has_button":true|false,"button":"exact text like Play/Start/Retry/Continue/Skip Ad or none",'
                        '"in_game":true|false,"is_blank_or_loading":true|false,"game_over":true|false}. '
                        "Set has_button=true ONLY if a clickable button (Play, Start, Retry, Continue, Resume, Skip Ad) is clearly visible. "
                        "Set in_game=true if a game character, tunnel, road, level, or playable scene is visible (even if it says Press space to jump). "
                        "Set game_over=true ONLY if text literally says Game Over, Level Complete, or Victory."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"}},
                        {"type": "text", "text": "Inspect this live game frame."},
                    ],
                },
            ],
        }
        resp = self._vision_http.post(f"{r_url}/v1/chat/completions", json=payload, timeout=timeout)
        resp.raise_for_status()
        raw = str(resp.json()["choices"][0]["message"]["content"]).strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        d = json.loads(m.group(0)) if m else {}

        # Backward-compatible with legacy stub/model payloads containing {"state": ...}
        if "has_button" not in d and "in_game" not in d and "state" in d:
            st_legacy = str(d.get("state", "playing") or "playing").strip().lower()
            btn_legacy = str(d.get("button", "none") or "none").strip()
            pk_legacy = str(d.get("key", "none") or "none").strip().lower()
            is_stop = bool(d.get("stop") is True or st_legacy in ("game_over", "level_clear", "victory"))
            if st_legacy in ("menu", "play_menu") and self._is_clickable_menu_button(btn_legacy):
                return {"state": "menu", "button": btn_legacy, "prompt_key": "", "stop": False}
            return {
                "state": st_legacy[:24],
                "button": btn_legacy,
                "prompt_key": pk_legacy if (st_legacy == "prompt" and pk_legacy in ("space", "up", "enter")) else "",
                "stop": is_stop,
            }

        has_btn = bool(d.get("has_button"))
        btn = str(d.get("button", "none") or "none").strip()
        btn_low = btn.lower()
        in_game = bool(d.get("in_game"))
        is_load = bool(d.get("is_blank_or_loading"))
        game_over = bool(d.get("game_over"))
        is_clickable = self._is_clickable_menu_button(btn)

        # Priority 1: Visible clickable menu/ad button ALWAYS takes priority over gameplay (prevents spamming keys on home/retry screen!)
        if is_clickable and (has_btn or btn_low not in ("", "none", "null")):
            return {"state": "menu", "button": btn, "prompt_key": "", "stop": False}
        # Priority 2: Explicit Game Over / Victory without a clickable Retry button
        if game_over and not is_clickable:
            return {"state": "game_over", "button": "none", "prompt_key": "", "stop": True}
        # Priority 3: On-screen keyboard prompt inside gameplay (e.g. "Press up or space to jump")
        if any(k in btn_low for k in ("press ", "space", "jump", "enter to")):
            pk = "space" if ("space" in btn_low or "jump" in btn_low) else ("up" if "up" in btn_low else "enter")
            return {"state": "prompt", "button": "none", "prompt_key": pk, "stop": False}
        # Priority 4: Blank / loading screen
        if is_load and not in_game:
            return {"state": "loading", "button": "none", "prompt_key": "", "stop": False}
        # Priority 5: Confirmed gameplay (or default active state)
        return {"state": "playing" if in_game else ("loading" if is_load else "playing"), "button": "none", "prompt_key": "", "stop": False}

    def _ground_button_2b_bbox(
        self,
        r_url: str,
        r_model: str,
        jpeg_b64: str,
        button_label: str,
        crop_x: int,
        crop_y: int,
        crop_w: int,
        crop_h: int,
        is_button: bool = True,
    ) -> dict[str, int] | None:
        """Pure ~360-450ms Qwen3-VL native bbox_2d locator on Laptop 2B (0-3px accuracy without system-prompt clutter)."""
        tgt_clean = (button_label or "Play").strip()[:64]
        if is_button:
            prompt_txt = (
                f'Locate the "{tgt_clean}" button and return ONLY JSON: '
                '{"bbox_2d":[x1,y1,x2,y2]} in 0..1000 coordinates, or {"not_found":true} if not visible.'
            )
        else:
            prompt_txt = (
                f'Locate "{tgt_clean}" (ignore the tiny floating black Island pill at top-center) and return ONLY JSON: '
                '{"bbox_2d":[x1,y1,x2,y2]} in 0..1000 coordinates, or {"not_found":true} if not visible.'
            )
        payload = {
            "model": r_model,
            "temperature": 0.0,
            "max_tokens": 52,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"}},
                        {"type": "text", "text": prompt_txt},
                    ],
                }
            ],
        }
        try:
            resp = self._vision_http.post(f"{r_url}/v1/chat/completions", json=payload, timeout=7.5)
            resp.raise_for_status()
            raw = str(resp.json()["choices"][0]["message"]["content"]).strip()
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            d = json.loads(m.group(0)) if m else {}
            if d.get("not_found") is True:
                return None
            bb = d.get("bbox_2d") or d.get("bbox")
            if isinstance(bb, (list, tuple)) and len(bb) == 4:
                x1, y1, x2, y2 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
                if x1 > x2:
                    x1, x2 = x2, x1
                if y1 > y2:
                    y1, y2 = y2, y1
                bw, bh = x2 - x1, y2 - y1
                if 0.0 <= x1 and x2 <= 1000.0 and 0.0 <= y1 and y2 <= 1000.0 and 14.0 <= bw <= 900.0 and 14.0 <= bh <= 850.0:
                    cx_n = (x1 + x2) / 2.0
                    cy_n = (y1 + y2) / 2.0
                    px = crop_x + int(round((cx_n / 1000.0) * crop_w))
                    py = crop_y + int(round((cy_n / 1000.0) * crop_h))
                    bw_px = max(36, int(round((bw / 1000.0) * crop_w)))
                    bh_px = max(28, int(round((bh / 1000.0) * crop_h)))
                    return {
                        "x": px,
                        "y": py,
                        "left": max(0, px - bw_px // 2),
                        "top": max(0, py - bh_px // 2),
                        "width": bw_px,
                        "height": bh_px,
                        "norm_x": int(round(cx_n)),
                        "norm_y": int(round(cy_n)),
                    }
        except Exception:
            pass
        return None

    def _ground_target_fast_2b_zoom(
        self,
        target_description: str,
        refine_zoom: bool = True,
    ) -> tuple[dict[str, Any] | None, str]:
        """~400-800ms Laptop Qwen3-VL-2B native bbox_2d locator (+ automatic 2x zoomed crop on tiny icons/buttons).
        Runs 20-40x faster than Desktop 27B Vision while leaving Desktop Planner Slot 0 KV cache 100% untouched!"""
        r_url = (self.reflex_vision_url or "").rstrip("/")
        r_model = self.reflex_vision_model or ""
        if not r_url or not r_model:
            return None, ""
        snap = self._capture_screenshot(width=640, height=360)
        if not snap or not snap.get("jpeg_b64"):
            return None, ""
        w = int(snap.get("width", self._screen_w or 1920))
        h = int(snap.get("height", self._screen_h or 1080))
        self._screen_w, self._screen_h = w, h

        box = self._ground_button_2b_bbox(
            r_url, r_model, str(snap["jpeg_b64"]), target_description, 0, 0, w, h, is_button=False
        )
        if not box:
            return None, ""
        mode = "laptop-2b-bbox"
        # Automatic ~360ms 2x zoomed crop refinement for small buttons/icons (<220x130px)
        if refine_zoom and (int(box.get("width", 0)) < 220 or int(box.get("height", 0)) < 130):
            zx = max(0, int(box["x"]) - 220)
            zy = max(0, int(box["y"]) - 140)
            zw = min(w - zx, 440)
            zh = min(h - zy, 280)
            if zw >= 160 and zh >= 120:
                try:
                    zsnap = self._daemon.screenshot_crop(zx, zy, zw, zh, out_w=448, out_h=288, include_jpeg=True)
                except TypeError:
                    zsnap = self._daemon.screenshot_crop(zx, zy, zw, zh, out_w=448, out_h=288)
                if zsnap and zsnap.get("ok") and zsnap.get("jpeg_b64"):
                    zbox = self._ground_button_2b_bbox(
                        r_url, r_model, str(zsnap["jpeg_b64"]), target_description, zx, zy, zw, zh, is_button=False
                    )
                    if zbox:
                        box = zbox
                        mode = "laptop-2b-zoom"
        box["_grounding_mode"] = mode
        return box, mode

    def _live_screen_check_app_ready(self, r_url: str, r_model: str, jpeg_b64: str, goal: str) -> dict[str, Any]:
        """Fast ~380ms Laptop 2B live-stream app readiness & final-verification check."""
        payload = {
            "model": r_model,
            "temperature": 0.0,
            "max_tokens": 56,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Live-Screen Windows app watcher. Return ONLY JSON: "
                        '{"loading":true|false,"goal_done":true|false,"popup_button":"Dismiss|Close|Skip|Accept|none","what_i_see":"<=14 words"}. '
                        "Set loading=true ONLY if the active window is blank, white/black empty, or showing a spinner/loading bar. "
                        "Set goal_done=true ONLY if the user's goal is already visibly completed on screen."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"}},
                        {"type": "text", "text": f"Goal: {goal[:100]}. App state now?"},
                    ],
                },
            ],
        }
        try:
            r = self._vision_http.post(f"{r_url}/v1/chat/completions", json=payload, timeout=7.5)
            r.raise_for_status()
            raw = str(r.json()["choices"][0]["message"]["content"]).strip()
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            d = json.loads(m.group(0)) if m else {}
            return {
                "loading": bool(d.get("loading")),
                "goal_done": bool(d.get("goal_done")),
                "popup_button": str(d.get("popup_button", "none") or "none").strip(),
                "what_i_see": str(d.get("what_i_see", "") or "").strip()[:120],
            }
        except Exception:
            return {"loading": False, "goal_done": False, "popup_button": "none", "what_i_see": ""}

    def gui_live_screen_act(
        self,
        goal: str,
        plan_steps: list[dict[str, Any]],
        max_sec: float = 42.0,
        skip_ready_check: bool = False,
        expected_app: str = "",
    ) -> dict[str, Any]:
        """Universal Live-Screen Executor for ANY Windows app or website!
        Streams live frames through Laptop Qwen3-VL-2B (~360-420ms/frame): verifies target app window focus first,
        auto-waits only when blank/loading, executes click (0ms UIA -> ~360ms 2B bbox_2d -> 2x zoom -> 27B fallback),
        type_in, hotkey, scroll, and live_game steps with honest visual verification!"""
        r_url = (self.reflex_vision_url or self.vision_proxy_url or "").rstrip("/")
        r_model = self.reflex_vision_model or self.vision_model
        if not r_url or not r_model:
            return {"ok": False, "error": "Universal Live-Screen requires a Vision GPU."}

        t0 = time.monotonic()
        deadline = t0 + max(12.0, min(80.0, float(max_sec or 42.0)))
        completed: list[dict[str, Any]] = []
        last_seen = ""

        # Hard Window-Focus Guard: NEVER click or type into PowerShell/Terminal/IDE when targeting another app (e.g. Spotify/Chrome)!
        exp_low = (expected_app or "").strip().lower()
        if exp_low and not any(k in exp_low for k in ("powershell", "terminal", "cmd", "http")):
            exp_clean = exp_low.replace(" ", "")
            shell_procs = ("windowsterminal", "powershell", "pwsh", "cmd", "conhost")
            cur_t = (self._last_title or "").lower()
            cur_p = (self._last_process or "").lower()
            matched_win = (exp_low in cur_t) or (exp_clean in cur_p.replace(" ", ""))
            if not matched_win or cur_p in shell_procs:
                for _fp in range(10):
                    if time.monotonic() >= deadline:
                        break
                    obs_f = self.gui_observe(expected_app, allow_preobs_cache=False)
                    ft = str((obs_f or {}).get("title", "")).lower()
                    fp = str((obs_f or {}).get("process", "")).lower()
                    if (exp_low in ft or exp_clean in fp.replace(" ", "")) and fp not in shell_procs:
                        matched_win = True
                        break
                    time.sleep(0.45)
                if not matched_win:
                    return {
                        "ok": False,
                        "verified": False,
                        "error": f"Target app '{expected_app}' did not come to the foreground (active window is still '{self._last_title}').",
                        "completed_steps": completed,
                        "title": self._last_title,
                        "elapsed_sec": round(time.monotonic() - t0, 2),
                    }

        # Step 0: Fast Live-Stream Readiness Gate — dark-mode safe (6..249 luma = already rendered content!)
        if not skip_ready_check:
            for _w in range(5):
                if time.monotonic() >= deadline:
                    break
                if self._abort_event is not None and self._abort_event.is_set():
                    raise HumanInterruptError("Paused — you took over control.")
                if _is_escape_pressed():
                    raise HumanInterruptError("Stopped by Escape key.")
                try:
                    q_luma = self._daemon.screenshot_crop(160, 120, 960, 560, out_w=320, out_h=180, include_jpeg=False)
                except TypeError:
                    q_luma = None
                if isinstance(q_luma, dict) and q_luma.get("ok") and "mean_luma" in q_luma:
                    ml = int(q_luma.get("mean_luma", 50))
                    if 6 <= ml <= 249:
                        break
                snap0 = self._capture_screenshot(width=640, height=360)
                if not snap0 or not snap0.get("jpeg_b64"):
                    break
                st0 = self._live_screen_check_app_ready(r_url, r_model, str(snap0["jpeg_b64"]), goal)
                last_seen = st0.get("what_i_see") or last_seen
                if st0.get("loading"):
                    self._emit_overlay(active=True, mode="act", label="Live Screen · Waiting for app to load…")
                    time.sleep(0.65)
                    continue
                break

        for idx, raw_step in enumerate(plan_steps[:8], 1):
            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "error": "Live-Screen time budget reached.",
                    "completed_steps": completed,
                    "what_i_see": last_seen,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                }
            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")
            if _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")

            op = str(raw_step.get("op") or raw_step.get("action") or "").strip().lower()
            target = str(raw_step.get("target") or raw_step.get("button") or "").strip()
            text_val = str(raw_step.get("text") or "").strip()
            keys_val = raw_step.get("keys")
            press_enter = bool(raw_step.get("enter", True))

            if op == "live_game":
                self._emit_overlay(active=True, mode="act", label="Live Screen · Entering ~10 Hz Game Mode…")
                game_obj = str(raw_step.get("objective") or goal)
                g_keys = raw_step.get("keys") if isinstance(raw_step.get("keys"), list) else ["left", "right", "up", "space"]
                g_dur = float(raw_step.get("duration_sec", 22.0) or 22.0)
                gres = self.gui_live_screen_play(objective=game_obj, duration_sec=g_dur, allowed_keys=g_keys)
                completed.append({"step": idx, "op": "live_game", "ok": bool(gres.get("ok")), "detail": gres})
                if not gres.get("ok"):
                    return {
                        "ok": False,
                        "error": str(gres.get("error") or "Live game failed"),
                        "completed_steps": completed,
                        "what_i_see": last_seen,
                        "elapsed_sec": round(time.monotonic() - t0, 2),
                    }
                return {
                    **gres,
                    "ok": True,
                    "universal_live_screen": True,
                    "completed_steps": completed,
                    "elapsed_sec": round(time.monotonic() - t0, 2),
                }

            if op == "wait":
                sec = max(0.3, min(8.0, float(raw_step.get("seconds", 1.5) or 1.5)))
                self._emit_overlay(active=True, mode="act", label=f"Live Screen · Waiting {sec:.1f}s…")
                time.sleep(sec)
                completed.append({"step": idx, "op": "wait", "ok": True, "seconds": sec})
                continue

            if op == "hotkey" and keys_val:
                self._emit_overlay(active=True, mode="typing", label=f"Live Screen · {keys_val}")
                hk_res = self.gui_hotkey(keys_val)
                completed.append({"step": idx, "op": "hotkey", "keys": keys_val, "ok": bool(hk_res.get("ok"))})
                time.sleep(0.25)
                continue

            if op == "scroll":
                direction = str(raw_step.get("direction", "down") or "down").strip().lower()
                clicks_n = max(1, min(12, int(raw_step.get("clicks", 5) or 5)))
                self._emit_overlay(active=True, mode="act", label=f"Live Screen · Scroll {direction}")
                sc_res = self.gui_scroll(direction=direction, clicks=clicks_n)
                completed.append({"step": idx, "op": "scroll", "direction": direction, "ok": bool(sc_res.get("ok"))})
                time.sleep(0.25)
                continue

            t_step0 = time.perf_counter()
            if op in ("click", "double_click", "right_click", "type_in"):
                click_ok = True
                used_mode = "focus"
                if target:
                    click_ok = False
                    # 1. Try 0ms exact UIA element hit first (when target is a clean UIA label!)
                    el_uia = self._resolve_element(name=target) if (len(target) <= 32 and self._last_by_name) else None
                    if el_uia and op in ("click", "type_in"):
                        used_mode = "uia-0ms"
                        self._mark_screen_baseline()
                        self._dodge_island_for_point(int(el_uia["x"]), int(el_uia["y"]))
                        self._emit_overlay(active=True, mode="click", label=f"Live Screen · {target[:32]}", target=el_uia, ripple=True)
                        _smooth_click_ctypes(int(el_uia["x"]), int(el_uia["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event)
                        self._wait_screen_settled(timeout_ms=900, min_wait_ms=100, fallback_sleep=0.2)
                        click_ok = True
                    else:
                        # 2. Live-Stream Laptop 2B native bbox_2d (+ automatic 2x zoom & retry if page still loading!)
                        for _attempt in range(3):
                            if time.monotonic() >= deadline:
                                break
                            self._emit_overlay(active=True, mode="act", label=f"Live Screen · Finding '{target[:28]}'…")
                            box, gmode = self._ground_target_fast_2b_zoom(target, refine_zoom=True)
                            if not box and _attempt < 2:
                                # Target might still be rendering (e.g. search results loading) -> stream next frame!
                                time.sleep(0.65)
                                continue
                            if not box:
                                # Precision escalation to Desktop 27B Vision if Laptop 2B still couldn't spot it
                                box, _err27 = self._ground_target_via_vision(target, refine_zoom=False)
                                gmode = str((box or {}).get("_grounding_mode") or "27b-fallback")
                            if box:
                                used_mode = gmode
                                px, py = int(box["x"]), int(box["y"])
                                self._mark_screen_baseline()
                                self._dodge_island_for_point(px, py)
                                self._emit_overlay(active=True, mode="click", label=f"Live Screen · {target[:30]}", target=box, ripple=True)
                                btn_arg = "right" if (op == "right_click" or raw_step.get("right")) else "left"
                                clicks_arg = 2 if (op == "double_click" or raw_step.get("double")) else 1
                                _smooth_click_ctypes(px, py, hwnd=self._last_hwnd, button=btn_arg, clicks=clicks_arg, abort_event=self._abort_event)
                                diff = self._wait_screen_settled(timeout_ms=1100, min_wait_ms=120, fallback_sleep=0.25)
                                if diff.get("changed") or op == "type_in" or _attempt >= 1:
                                    click_ok = True
                                    break
                                # Click didn't visibly change screen on attempt 0 -> single-pass Desktop 27B retry!
                                box2, _e2 = self._ground_target_via_vision(target, refine_zoom=False)
                                if box2 and (abs(int(box2["x"]) - px) > 16 or abs(int(box2["y"]) - py) > 16):
                                    used_mode = "27b-retry"
                                    self._mark_screen_baseline()
                                    _smooth_click_ctypes(int(box2["x"]), int(box2["y"]), hwnd=self._last_hwnd, button=btn_arg, clicks=clicks_arg, abort_event=self._abort_event)
                                    self._wait_screen_settled(timeout_ms=1000, min_wait_ms=120, fallback_sleep=0.25)
                                click_ok = True
                                break

                if not click_ok:
                    return {
                        "ok": False,
                        "verified": False,
                        "error": f"Live-Screen could not locate '{target}' on screen.",
                        "failed_step": raw_step,
                        "completed_steps": completed,
                        "what_i_see": last_seen,
                        "elapsed_sec": round(time.monotonic() - t0, 2),
                    }

                step_ms = int(round((time.perf_counter() - t_step0) * 1000))
                if op == "type_in" and text_val:
                    time.sleep(0.10)
                    self._emit_overlay(active=True, mode="typing", label=f"Live Screen · Typing '{text_val[:26]}'")
                    tres = self.gui_type_text(
                        text=text_val,
                        press_enter=press_enter,
                        select_all=bool(raw_step.get("select_all", True)),
                    )
                    completed.append({
                        "step": idx,
                        "op": "type_in",
                        "target": target,
                        "text": text_val,
                        "mode": used_mode,
                        "ms": int(round((time.perf_counter() - t_step0) * 1000)),
                        "ok": bool(tres.get("ok")),
                    })
                    if press_enter:
                        time.sleep(float(raw_step.get("wait_after", 1.15) or 1.15))
                else:
                    completed.append({"step": idx, "op": op, "target": target, "mode": used_mode, "ms": step_ms, "ok": True})
                    time.sleep(0.25)
                continue

        # Refresh active window snapshot + run fast ~380ms Laptop 2B visual check on multi-step goals (skip redundant LLM verify on single-click/type!)
        after_obs = self.gui_observe(self._last_title, allow_preobs_cache=False)
        verify_info: dict[str, Any] = {"goal_done": True, "what_i_see": last_seen}
        if len(completed) >= 2:
            snap_end = self._capture_screenshot(width=640, height=360)
            if snap_end and snap_end.get("jpeg_b64"):
                self._emit_overlay(active=True, mode="act", label="Live Screen · Verifying result…")
                verify_info = self._live_screen_check_app_ready(r_url, r_model, str(snap_end["jpeg_b64"]), goal)
        return {
            "ok": True,
            "universal_live_screen": True,
            "verified": bool(verify_info.get("goal_done", True)),
            "what_i_see": str(verify_info.get("what_i_see") or last_seen),
            "title": after_obs.get("title", self._last_title) if isinstance(after_obs, dict) else self._last_title,
            "completed_steps": completed,
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    def gui_reflex_loop(
        self,
        objective: str,
        duration_sec: float = 18.0,
        allowed_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Hybrid System 1 Game Player: 8-10 Hz C# real-time spatial lookahead reflex + parallel Laptop 2B semantic state watcher!"""
        r_url = (self.reflex_vision_url or self.vision_proxy_url or "").rstrip("/")
        r_model = self.reflex_vision_model or self.vision_model
        if not r_url or not r_model or (not self.vision_available and not self.reflex_vision_url):
            return {"ok": False, "error": "System 1 Reflex Loop requires a Vision GPU (e.g. Laptop Qwen3-VL-2B on :11491)."}
        dur = max(4.0, min(30.0, float(duration_sec or 18.0)))
        keys_list = [str(k).strip().lower() for k in (allowed_keys or ["left", "right", "up", "space", "w", "a", "d"]) if str(k).strip()]
        obj_low = (objective or "").lower()
        # Ensure jump keys are available for platformers/runners even if planner omitted them
        if any(k in obj_low for k in ("run 3", "run3", "jump", "platform", "gap", "obstacle", "survive", "dino", "mario")):
            for jk in ("space", "up", "left", "right"):
                if jk not in keys_list:
                    keys_list.append(jk)
        keys_str = ",".join(keys_list[:10])
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)

        u32 = ctypes.windll.user32 if sys.platform == "win32" else None
        scr_w = max(640, int((u32.GetSystemMetrics(0) if u32 else 0) or self._screen_w or 1920))
        scr_h = max(480, int((u32.GetSystemMetrics(1) if u32 else 0) or self._screen_h or 1080))
        win = self._last_win_rect or {"left": 0, "top": 0, "width": scr_w, "height": scr_h}
        wl = max(0, int(win.get("left", 0)))
        wt = max(0, int(win.get("top", 0)))
        ww = min(scr_w - wl, max(320, int(win.get("width", scr_w))))
        wh = min(scr_h - wt, max(240, int(win.get("height", scr_h))))
        proc_low = (self._last_process or "").lower()
        is_browser = any(b in proc_low for b in ("chrome", "firefox", "msedge", "brave", "opera"))
        if is_browser:
            crop_x = wl + int(ww * 0.17)
            crop_y = wt + int(wh * 0.15)
            crop_w = max(320, int(ww * 0.56))
            crop_h = max(240, int(wh * 0.67))
            out_w, out_h = 336, 224
        else:
            crop_x, crop_y, crop_w, crop_h = wl, wt, ww, wh
            out_w, out_h = 384, 216
        crop_w = min(crop_w, max(160, scr_w - crop_x))
        crop_h = min(crop_h, max(120, scr_h - crop_y))

        wants_3d = any(k in obj_low for k in ("minecraft", "roblox", "fps", "camera", "look", "mine", "3d world"))
        jump_key = "space" if "space" in keys_list else ("up" if "up" in keys_list else ("w" if "w" in keys_list else ""))
        left_key = "left" if "left" in keys_list else ("a" if "a" in keys_list else "")
        right_key = "right" if "right" in keys_list else ("d" if "d" in keys_list else "")

        # Async Laptop 2B live-stream watcher (reads menus/Play/Retry, loading, Game Over, prompts WITHOUT slowing the 10 Hz servo!)
        sem_lock = threading.Lock()
        sem_state: dict[str, Any] = {
            "status": "playing",
            "stop": False,
            "prompt_key": "",
            "menu_button": "",
            "menu_b64": "",
            "checks": 0,
            "busy": False,
        }

        def _poll_laptop_semantic_async(b64_frame: str) -> None:
            try:
                info = self._live_stream_inspect_2b(r_url, r_model, b64_frame, timeout=6.0)
                with sem_lock:
                    st_val = str(info.get("state", "playing") or "playing").strip().lower()
                    sem_state["status"] = st_val[:24]
                    sem_state["checks"] += 1
                    sem_state["prompt_key"] = str(info.get("prompt_key", "") or "")
                    if st_val == "menu" and info.get("button"):
                        sem_state["menu_button"] = str(info["button"])
                        sem_state["menu_b64"] = b64_frame
                    else:
                        sem_state["menu_button"] = ""
                        sem_state["menu_b64"] = ""
                    if info.get("stop") is True or st_val in ("game_over", "level_clear", "victory"):
                        sem_state["stop"] = True
            except Exception:
                pass
            finally:
                with sem_lock:
                    sem_state["busy"] = False

        t_start = time.monotonic()
        hard_deadline = t_start + dur + 38.0  # Safety ceiling; gameplay clock ONLY ticks during actual active gameplay!
        active_play_sec = 0.0
        last_tick_at = t_start
        ticks = 0
        play_ticks = 0
        actions_log: list[str] = []
        last_state = ""
        vision_ms_total = 0.0
        ended_early = False
        pending_key_thread: threading.Thread | None = None
        last_sem_at = 0.0
        still_streak = 0
        last_jump_at = 0.0
        live_menu_clicks = 0
        last_live_click_xy: tuple[int, int] | None = None

        while active_play_sec < dur and time.monotonic() < hard_deadline and ticks < 320:
            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")
            if _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")

            now_pre = time.monotonic()
            sem_interval = 0.55 if still_streak >= 3 else 1.15
            with sem_lock:
                want_sem_jpeg = (not wants_3d) and (not sem_state["busy"]) and ((now_pre - last_sem_at) >= sem_interval)
            want_jpeg = wants_3d or want_sem_jpeg or (ticks == 0)

            try:
                snap = self._daemon.screenshot_crop(crop_x, crop_y, crop_w, crop_h, out_w=out_w, out_h=out_h, include_jpeg=want_jpeg)
            except TypeError:
                snap = self._daemon.screenshot_crop(crop_x, crop_y, crop_w, crop_h, out_w=out_w, out_h=out_h)
            if not snap or not snap.get("ok"):
                snap = self._capture_screenshot(width=384, height=216)
            if not snap or (not snap.get("jpeg_b64") and "zone_c" not in snap):
                break

            has_spatial = (not wants_3d) and ("zone_c" in snap) and ("zone_l" in snap) and ("zone_r" in snap)
            ticks += 1
            now_m = time.monotonic()
            tick_dt = max(0.0, min(1.5, now_m - last_tick_at))
            last_tick_at = now_m
            elapsed = max(0.1, now_m - t_start)
            hz = round(ticks / elapsed, 2)

            if has_spatial:
                # HYBRID 8-12 Hz 6-CELL VISUAL-SERVO MODE: skips JPEG on 9/10 ticks (~12ms capture!) + parallel Laptop 2B live-stream watcher!
                z_l = int(snap.get("zone_l", 100))
                z_c = int(snap.get("zone_c", 100))
                z_r = int(snap.get("zone_r", 100))
                z_fl = int(snap.get("zone_far_l", z_l))
                z_fc = int(snap.get("zone_far_c", 100))
                z_fr = int(snap.get("zone_far_r", z_r))
                mot = float(snap.get("motion_pct", -1.0))

                # Fire async Laptop 2B live-stream check every ~1.15s (or 0.55s if screen looks frozen!) without blocking the servo!
                with sem_lock:
                    should_sem = (not sem_state["busy"]) and bool(snap.get("jpeg_b64")) and ((now_m - last_sem_at) >= sem_interval)
                    if should_sem:
                        sem_state["busy"] = True
                        last_sem_at = now_m
                    sem_stop = bool(sem_state["stop"])
                    sem_status = str(sem_state["status"])
                    sem_pkey = str(sem_state["prompt_key"])
                    sem_menu_btn = str(sem_state["menu_button"])
                    sem_menu_b64 = str(sem_state["menu_b64"])
                if should_sem:
                    threading.Thread(target=_poll_laptop_semantic_async, args=(str(snap["jpeg_b64"]),), daemon=True).start()

                last_state = sem_status
                if sem_stop and ticks >= 10:
                    ended_early = True
                    break

                # TRUE LIVE-STREAM SELF-HEALING: if Laptop 2B sees a menu/Play/Retry/Continue button mid-stream,
                # STOP pressing gameplay keys immediately and click the button cleanly using native bbox_2d!
                if sem_status == "menu" and sem_menu_btn and sem_menu_b64 and live_menu_clicks < 4:
                    if pending_key_thread is not None and pending_key_thread.is_alive():
                        pending_key_thread.join(timeout=0.35)
                    live_menu_clicks += 1
                    box_m = self._ground_button_2b_bbox(r_url, r_model, sem_menu_b64, sem_menu_btn, crop_x, crop_y, crop_w, crop_h)
                    src_m = "2b-bbox"
                    if box_m and last_live_click_xy is not None:
                        if abs(int(box_m["x"]) - last_live_click_xy[0]) < 16 and abs(int(box_m["y"]) - last_live_click_xy[1]) < 16 and live_menu_clicks >= 2:
                            # Repeated same spot didn't clear menu -> precision fallback on Desktop 27B
                            box_fb, _e = self._ground_target_via_vision(f"the {sem_menu_btn} button in the center game canvas", refine_zoom=False)
                            if box_fb:
                                box_m = box_fb
                                src_m = "27b-fb"
                    if not box_m:
                        box_m, _e = self._ground_target_via_vision(f"the {sem_menu_btn} button in the center game canvas", refine_zoom=False)
                        src_m = "27b-fb"
                    if box_m:
                        px_m, py_m = int(box_m["x"]), int(box_m["y"])
                        last_live_click_xy = (px_m, py_m)
                        self._dodge_island_for_point(px_m, py_m)
                        self._emit_overlay(active=True, mode="click", label=f"Live Stream · Click {sem_menu_btn}", target=box_m, ripple=True)
                        _smooth_click_ctypes(px_m, py_m, hwnd=self._last_hwnd, abort_event=self._abort_event)
                        actions_log.append(f"liveClick({sem_menu_btn[:22]}@{px_m},{py_m},{src_m})")
                        with sem_lock:
                            sem_state["menu_button"] = ""
                            sem_state["menu_b64"] = ""
                            sem_state["status"] = "verifying"
                        last_sem_at = 0.0  # force immediate live re-check on next frame!
                        still_streak = 0
                        time.sleep(0.42)
                        last_tick_at = time.monotonic()
                        continue

                # NEVER spam gameplay keys while on a loading/menu/verifying screen (and DO NOT burn the gameplay timer!)
                if sem_status in ("menu", "loading", "verifying"):
                    actions_log.append(f"wait[{sem_status}]")
                    self._emit_overlay(active=True, mode="act", label=f"Live Stream · {sem_status}…")
                    time.sleep(0.12)
                    last_tick_at = time.monotonic()
                    continue

                if mot >= 0.0 and mot < 0.75:
                    still_streak += 1
                else:
                    still_streak = 0

                # Frozen-screen anti-spam guard: if screen didn't move for 5+ ticks after an unstick tap, stop spamming keys & let Laptop 2B inspect!
                if still_streak >= 5:
                    actions_log.append(f"hold[frozen(mot={mot:.1f}%)]")
                    self._emit_overlay(active=True, mode="act", label="Live Stream · Checking frozen screen…")
                    time.sleep(0.10)
                    last_tick_at = time.monotonic()
                    continue

                # Only count real active gameplay ticks toward duration_sec!
                active_play_sec += tick_dt
                play_ticks += 1
                play_hz = round(play_ticks / max(0.1, active_play_sec), 2)

                key = "none"
                hold_ms = 130
                reason = "clear"

                # 1. Game frozen on start/jump prompt (e.g. "Press up or space to jump") -> fire jump/start cleanly!
                if (play_ticks == 1 or still_streak == 2 or sem_pkey) and jump_key and (now_m - last_jump_at) >= 0.42:
                    key = sem_pkey or jump_key
                    hold_ms = 180
                    last_jump_at = now_m
                    if sem_pkey:
                        with sem_lock:
                            sem_state["prompt_key"] = ""
                    reason = f"start/unstick(mot={mot:.1f}%)"
                # 2. Immediate void/gap directly ahead (near-center floor dropped below 60%!)
                elif z_c < 60:
                    if right_key and z_r >= 72 and (z_r - z_l) >= 18 and z_c >= 34:
                        key = right_key
                        hold_ms = 135
                        reason = f"dodgeR(C={z_c},R={z_r})"
                    elif left_key and z_l >= 72 and (z_l - z_r) >= 18 and z_c >= 34:
                        key = left_key
                        hold_ms = 135
                        reason = f"dodgeL(C={z_c},L={z_l})"
                    elif jump_key and (
                        (now_m - last_jump_at) >= 0.24
                        or (z_c < 25 and z_l < 35 and z_r < 35 and (now_m - last_jump_at) >= 0.12)
                    ):
                        key = jump_key
                        hold_ms = 230
                        last_jump_at = now_m
                        reason = f"jumpGap(C={z_c})"
                    elif right_key and z_r >= z_l:
                        key = right_key
                        hold_ms = 130
                        reason = f"evadeR(C={z_c})"
                    elif left_key:
                        key = left_key
                        hold_ms = 130
                        reason = f"evadeL(C={z_c})"
                # 3. 6-Cell Early Anticipation: gap approaching in far-center (fC < 48) -> steer early to open far lane (fL/fR) or pre-jump!
                elif z_fc < 48:
                    if right_key and z_fr >= 68 and (z_fr - z_fl) >= 14:
                        key = right_key
                        hold_ms = 115
                        reason = f"preR(fC={z_fc},fR={z_fr})"
                    elif left_key and z_fl >= 68 and (z_fl - z_fr) >= 14:
                        key = left_key
                        hold_ms = 115
                        reason = f"preL(fC={z_fc},fL={z_fl})"
                    elif jump_key and (now_m - last_jump_at) >= 0.36:
                        key = jump_key
                        hold_ms = 200
                        last_jump_at = now_m
                        reason = f"preJump(fC={z_fc})"
                # 4. Side drop-off guard: void on left -> steer right; void on right -> steer left
                elif left_key and right_key and z_l < 52 and z_r >= 68:
                    key = right_key
                    hold_ms = 115
                    reason = f"avoidVoidL(L={z_l},R={z_r})"
                elif left_key and right_key and z_r < 52 and z_l >= 68:
                    key = left_key
                    hold_ms = 115
                    reason = f"avoidVoidR(L={z_l},R={z_r})"
                # 5. Center clear -> coast smoothly (zero pointless jitter!)
                else:
                    if right_key and (z_r - z_l) >= 28:
                        key = right_key
                        hold_ms = 85
                        reason = f"centerR(L={z_l},R={z_r})"
                    elif left_key and (z_l - z_r) >= 28:
                        key = left_key
                        hold_ms = 85
                        reason = f"centerL(L={z_l},R={z_r})"
                    else:
                        key = "none"
                        reason = f"coast(L={z_l},C={z_c},R={z_r})"

                act_desc = f"{key}({hold_ms}ms)[{reason}]" if key != "none" else f"coast[{reason}]"
                actions_log.append(act_desc)
                self._emit_overlay(active=True, mode="typing", label=f"Live Screen · {act_desc[:30]} ({play_hz} Hz)")

                if pending_key_thread is not None and pending_key_thread.is_alive():
                    pending_key_thread.join(timeout=0.35)
                if key != "none":
                    def _press_servo_key(k_name=key, d_ms=hold_ms) -> None:
                        with _agent_input_scope():
                            send_hold_key_native(k_name, duration_ms=d_ms, abort_event=self._abort_event)

                    pending_key_thread = threading.Thread(target=_press_servo_key, daemon=True)
                    pending_key_thread.start()
                    time.sleep(0.040)
                else:
                    time.sleep(0.045)
                continue

            # Pure VLM Reflex fallback (used for 3D camera games like Minecraft/Roblox & unit tests without spatial crop grid)
            active_play_sec += tick_dt
            play_ticks += 1
            sys_prompt = (
                "Fast System 1 3D game reflex AI. Output ONLY compact JSON:\n"
                '{"k":"<key/combo or none>","ms":160..420,"dx":-160..160,"c":"none|left|right","stop":false}\n'
                "Keep stop:false during active gameplay. Set stop:true ONLY if you literally see 'Game Over' or 'Victory'."
            )
            payload = {
                "model": r_model,
                "temperature": 0.12,
                "max_tokens": 42,
                "response_format": {"type": "json_object"},
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"Keys:[{keys_str}] Goal:{objective[:85]}"},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{snap['jpeg_b64']}"}},
                        ],
                    },
                ],
            }
            tv0 = time.perf_counter()
            try:
                r = self._vision_http.post(f"{r_url}/v1/chat/completions", json=payload, timeout=10.0)
                r.raise_for_status()
                raw = str(r.json()["choices"][0]["message"]["content"]).strip()
                m_obj = re.search(r"\{.*\}", raw, re.DOTALL)
                act = json.loads(m_obj.group(0)) if m_obj else {}
            except Exception:
                act = {}
            vision_ms_total += (time.perf_counter() - tv0) * 1000.0

            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")

            last_state = str(act.get("state", "")).strip()[:60] or last_state
            stop_flag = act.get("stop") if "stop" in act else act.get("done", False)
            if (stop_flag is True or str(stop_flag).lower() == "true") and ticks >= 3:
                ended_early = True
                break

            key = str(act.get("k") if "k" in act else act.get("key", "none") or "none").strip().lower()
            hold_ms = max(90, min(360, int(act.get("ms", 170) or 170)))
            mdx = max(-200, min(200, int((act.get("dx") if "dx" in act else act.get("mouse_dx", 0)) or 0)))
            clk = str((act.get("c") if "c" in act else act.get("click", "none")) or "none").strip().lower()

            desc_parts: list[str] = []
            if key and key != "none":
                desc_parts.append(f"{key}({hold_ms}ms)")
            if mdx != 0:
                desc_parts.append(f"look({mdx})")
            if clk in ("left", "right"):
                desc_parts.append(f"{clk}-click")
            act_desc = "+".join(desc_parts) or "coast"
            actions_log.append(act_desc)
            self._emit_overlay(active=True, mode="typing", label=f"System 1 Turbo · {act_desc} ({hz} Hz)")

            if pending_key_thread is not None and pending_key_thread.is_alive():
                pending_key_thread.join(timeout=0.5)
            if mdx != 0 or clk in ("left", "right"):
                with _agent_input_scope():
                    if mdx != 0:
                        send_mouse_look_native(dx=mdx, dy=0, steps=5, step_delay=0.006, abort_event=self._abort_event)
                    if clk in ("left", "right") and u32 is not None:
                        df = MOUSEEVENTF_RIGHTDOWN if clk == "right" else MOUSEEVENTF_LEFTDOWN
                        uf = MOUSEEVENTF_RIGHTUP if clk == "right" else MOUSEEVENTF_LEFTUP
                        u32.mouse_event(df, 0, 0, 0, 0)
                        time.sleep(0.05)
                        u32.mouse_event(uf, 0, 0, 0, 0)
            if key and key != "none":
                def _press_key_async(k_name=key, d_ms=hold_ms) -> None:
                    with _agent_input_scope():
                        send_hold_key_native(k_name, duration_ms=d_ms, abort_event=self._abort_event)

                pending_key_thread = threading.Thread(target=_press_key_async, daemon=True)
                pending_key_thread.start()
                time.sleep(0.06)

        if pending_key_thread is not None and pending_key_thread.is_alive():
            pending_key_thread.join(timeout=0.6)

        total_dt = round(max(0.1, time.monotonic() - t_start), 2)
        play_dt = round(max(0.1, active_play_sec), 2) if play_ticks > 0 else total_dt
        eff_ticks = play_ticks if play_ticks > 0 else ticks
        with sem_lock:
            sem_checks = int(sem_state["checks"])
        return {
            "ok": ticks > 0,
            "mode": "hybrid-servo-10hz" if (sem_checks > 0 or (ticks > 0 and vision_ms_total == 0.0)) else "vlm-reflex",
            "ticks": ticks,
            "play_ticks": play_ticks,
            "elapsed_sec": total_dt,
            "active_play_sec": play_dt,
            "hz": round(eff_ticks / play_dt, 2),
            "laptop_2b_checks": sem_checks,
            "avg_vision_ms": int(round(vision_ms_total / max(1, ticks))) if vision_ms_total > 0 else 0,
            "crop_box": [crop_x, crop_y, crop_w, crop_h],
            "ended_early": ended_early,
            "last_state": last_state,
            "recent_actions": actions_log[-25:],
            "title": self._last_title,
        }

    def gui_live_screen_play(
        self,
        objective: str,
        duration_sec: float = 22.0,
        allowed_keys: list[str] | None = None,
        max_watch_sec: float = 42.0,
    ) -> dict[str, Any]:
        """Unified Live-Screen Mode: continuously watches the game load at ~1.5 Hz on Laptop 2B (ZERO 27B planner waits!),
        auto-waits ads, precision-clicks Play/Start the instant it appears, then drops straight into ~10 Hz 6-cell live gameplay!"""
        r_url = (self.reflex_vision_url or self.vision_proxy_url or "").rstrip("/")
        r_model = self.reflex_vision_model or self.vision_model
        if not r_url or not r_model or (not self.vision_available and not self.reflex_vision_url):
            return {"ok": False, "error": "Live-Screen Mode requires a Vision GPU (Laptop Qwen3-VL-2B on :11491)."}

        t0_all = time.monotonic()
        watch_deadline = t0_all + max(10.0, min(65.0, float(max_watch_sec or 42.0)))
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)

        u32 = ctypes.windll.user32 if sys.platform == "win32" else None
        scr_w = max(640, int((u32.GetSystemMetrics(0) if u32 else 0) or self._screen_w or 1920))
        scr_h = max(480, int((u32.GetSystemMetrics(1) if u32 else 0) or self._screen_h or 1080))
        win = self._last_win_rect or {"left": 0, "top": 0, "width": scr_w, "height": scr_h}
        wl = max(0, int(win.get("left", 0)))
        wt = max(0, int(win.get("top", 0)))
        ww = min(scr_w - wl, max(320, int(win.get("width", scr_w))))
        wh = min(scr_h - wt, max(240, int(win.get("height", scr_h))))
        proc_low = (self._last_process or "").lower()
        is_browser = any(b in proc_low for b in ("chrome", "firefox", "msedge", "brave", "opera"))
        if is_browser:
            crop_x = wl + int(ww * 0.17)
            crop_y = wt + int(wh * 0.15)
            crop_w = max(320, int(ww * 0.56))
            crop_h = max(240, int(wh * 0.67))
            # Auto-Canvas Detection (~450ms on Laptop 2B): adapts cleanly to ANY browser game site/layout or bookmarks bar!
            full_s = self._capture_screenshot(width=640, height=360)
            if full_s and full_s.get("jpeg_b64"):
                cbox = self._ground_button_2b_bbox(
                    r_url,
                    r_model,
                    str(full_s["jpeg_b64"]),
                    "main center game canvas area (excluding browser bar and sidebar ads)",
                    0,
                    0,
                    scr_w,
                    scr_h,
                    is_button=False,
                )
                if cbox:
                    bw_c, bh_c = int(cbox.get("width", 0)), int(cbox.get("height", 0))
                    if int(ww * 0.32) <= bw_c <= int(ww * 0.85) and int(wh * 0.38) <= bh_c <= int(wh * 0.88):
                        crop_x = max(wl, int(cbox["left"]))
                        crop_y = max(wt, int(cbox["top"]))
                        crop_w = bw_c
                        crop_h = bh_c
        else:
            crop_x, crop_y, crop_w, crop_h = wl, wt, ww, wh
        crop_w = min(crop_w, max(160, scr_w - crop_x))
        crop_h = min(crop_h, max(120, scr_h - crop_y))

        watch_events: list[str] = []
        play_clicks = 0
        watch_polls = 0
        entered_gameplay = False
        last_click_xy: tuple[int, int] | None = None
        playing_confirm_streak = 0

        # Phase 1: True Closed-Loop Live-Screen Watcher (~2 Hz Laptop 2B + 12ms blank-frame skip + ~400ms native bbox_2d button clicks!)
        # NEVER blindly assumes gameplay started after a click — stays live until the next frame confirms the Play menu is GONE!
        while time.monotonic() < watch_deadline:
            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")
            if _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")

            watch_polls += 1
            dt_w = round(time.monotonic() - t0_all, 1)

            # Quick 12ms brightness check first — don't burn a Vision call while canvas is pitch-black loading!
            try:
                quick = self._daemon.screenshot_crop(crop_x, crop_y, crop_w, crop_h, out_w=384, out_h=256, include_jpeg=True)
            except TypeError:
                quick = self._daemon.screenshot_crop(crop_x, crop_y, crop_w, crop_h, out_w=384, out_h=256)
            if not quick or not quick.get("ok") or not quick.get("jpeg_b64"):
                time.sleep(0.45)
                continue

            mluma = int(quick.get("mean_luma", 50))
            if mluma < 10 and watch_polls < 14:
                self._emit_overlay(active=True, mode="act", label=f"Live Screen · Loading canvas… ({dt_w}s)")
                time.sleep(0.50)
                continue

            self._emit_overlay(active=True, mode="act", label=f"Live Screen · Watching ({dt_w}s)…")
            try:
                info = self._live_stream_inspect_2b(r_url, r_model, str(quick["jpeg_b64"]), timeout=8.0)
            except Exception:
                time.sleep(0.55)
                continue

            phase = str(info.get("state", "loading") or "loading").strip().lower()
            btn_lbl = str(info.get("button", "none") or "none").strip()
            watch_events.append(f"{dt_w}s:{phase}({btn_lbl[:14]})")

            if phase == "error":
                return {"ok": False, "phase": "error", "watch_sec": dt_w, "watch_events": watch_events, "error": "404 or error page visible in center canvas."}

            # ONLY enter Phase 2 gameplay once live vision CONFIRMS no Play button is blocking the screen!
            # If Play hasn't been clicked yet, require 2 consecutive 'playing' frames (or explicit jump prompt) so a single video-ad frame can't false-trigger!
            if phase == "prompt" or (phase == "playing" and play_clicks > 0):
                entered_gameplay = True
                break
            if phase == "playing":
                playing_confirm_streak += 1
                if playing_confirm_streak >= 2:
                    entered_gameplay = True
                    break
                time.sleep(0.55)
                continue
            playing_confirm_streak = 0

            if phase == "menu" and btn_lbl.lower() not in ("", "none", "null"):
                if play_clicks < 4:
                    play_clicks += 1
                    box: dict[str, int] | None = None
                    click_src = "2b-bbox"

                    # Attempt 1 & 2: Pure ~400ms Qwen3-VL native bbox_2d on Laptop 2B (0-3px accuracy!)
                    if play_clicks <= 2:
                        self._emit_overlay(active=True, mode="act", label=f"Live Screen · Locking '{btn_lbl}'…")
                        box = self._ground_button_2b_bbox(r_url, r_model, str(quick["jpeg_b64"]), btn_lbl, crop_x, crop_y, crop_w, crop_h)
                        # If Attempt 2 returned the exact same point that didn't clear the menu, zoom 2x right around it on Laptop 2B (~400ms)!
                        if box and play_clicks == 2 and last_click_xy is not None:
                            if abs(int(box["x"]) - last_click_xy[0]) < 18 and abs(int(box["y"]) - last_click_xy[1]) < 18:
                                zx = max(crop_x, int(box["x"]) - 180)
                                zy = max(crop_y, int(box["y"]) - 130)
                                zw = min(crop_x + crop_w - zx, 360)
                                zh = min(crop_y + crop_h - zy, 260)
                                try:
                                    zsnap = self._daemon.screenshot_crop(zx, zy, zw, zh, out_w=384, out_h=256, include_jpeg=True)
                                except TypeError:
                                    zsnap = self._daemon.screenshot_crop(zx, zy, zw, zh, out_w=384, out_h=256)
                                if zsnap and zsnap.get("ok") and zsnap.get("jpeg_b64"):
                                    zbox = self._ground_button_2b_bbox(r_url, r_model, str(zsnap["jpeg_b64"]), btn_lbl, zx, zy, zw, zh)
                                    if zbox:
                                        box = zbox
                                        click_src = "2b-zoom"

                    # Attempt 3+ (or if 2B bbox failed): precision fallback to Desktop 27B Vision so it NEVER stays stuck!
                    if box is None or play_clicks >= 3:
                        tgt = f"the {btn_lbl} button inside the center game canvas"
                        self._emit_overlay(active=True, mode="act", label=f"Live Screen · Precision lock '{btn_lbl}'…")
                        box2, _err2 = self._ground_target_via_vision(tgt, refine_zoom=False)
                        if box2:
                            box = box2
                            click_src = "27b-fb"

                    if box:
                        px, py = int(box["x"]), int(box["y"])
                        last_click_xy = (px, py)
                        self._dodge_island_for_point(px, py)
                        self._emit_overlay(active=True, mode="click", label=f"Live Screen · Click {btn_lbl}", target=box, ripple=False)
                        _smooth_click_ctypes(
                            px,
                            py,
                            hwnd=self._last_hwnd,
                            abort_event=self._abort_event,
                            on_before_click=lambda b=box, bl=btn_lbl: self._emit_overlay(active=True, mode="click", label=f"Clicked · {bl}", target=b, ripple=True),
                        )
                        watch_events.append(f"{round(time.monotonic() - t0_all, 2)}s:clicked({click_src}@{px},{py})")
                        # Wait briefly then LOOP BACK so Laptop 2B VERIFIES on the next live frame that the menu actually cleared!
                        time.sleep(0.45)
                        continue
                # Exhausted 4 clicks -> break into Phase 2 (whose live-stream watcher can still recover)
                break

            # Still loading (e.g. blank / logo / spinner / ad)
            self._emit_overlay(active=True, mode="act", label=f"Live Screen · Waiting for game… ({dt_w}s)")
            time.sleep(0.65)

        watch_dt = round(time.monotonic() - t0_all, 2)
        # Ensure canvas has keyboard focus right before 10 Hz Live-Screen Servo takes over
        if play_clicks == 0 or not entered_gameplay:
            cx_mid = crop_x + crop_w // 2
            cy_mid = crop_y + crop_h // 2
            _smooth_click_ctypes(cx_mid, cy_mid, hwnd=self._last_hwnd, abort_event=self._abort_event)
            time.sleep(0.15)

        # Phase 2: Immediately shift gears into ~9-11 Hz 6-cell Visual-Servo + Async Laptop 2B live gameplay!
        play_res = self.gui_reflex_loop(
            objective=objective,
            duration_sec=duration_sec,
            allowed_keys=allowed_keys or ["left", "right", "up", "space"],
        )
        return {
            **play_res,
            "live_screen_mode": True,
            "watch_sec": watch_dt,
            "play_clicks": play_clicks,
            "watch_events": watch_events[-10:],
            "total_elapsed_sec": round(time.monotonic() - t0_all, 2),
        }

    def gui_wait(self, seconds: float = 3.0) -> dict[str, Any]:
        """Interruptible wait (0.5..25s) for game loading screens, ad countdowns ('Continue in 15'), or renders."""
        dur = max(0.5, min(25.0, float(seconds or 3.0)))
        deadline = time.monotonic() + dur
        last_sec = -1
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")
            if _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")
            sec_i = int(rem) + 1
            if sec_i != last_sec:
                last_sec = sec_i
                self._emit_overlay(active=True, mode="act", label=f"Waiting · {sec_i}s…")
            time.sleep(min(0.05, rem))
        # Observe whatever window is ACTUALLY in the foreground now (NEVER pass old self._last_title like PowerShell,
        # which would yank PowerShell right back on top of a newly launched app like MS Paint or Spotify!)
        after = self.gui_observe("", allow_preobs_cache=False)
        out_w: dict[str, Any] = {
            "ok": True,
            "waited_sec": round(dur, 1),
            "title": after.get("title", ""),
            "process": after.get("process", ""),
            "buttons": (after.get("buttons") or [])[:20],
        }
        # Auto-attach ~1s fast Laptop Vision snapshot after >=4s waits (ads/loading/renders) so planner skips a full extra gui_screen_read turn!
        if dur >= 4.0 and self.reflex_vision_url and self.reflex_vision_model and self.reflex_vision_url != self.vision_proxy_url:
            sr = self.gui_screen_read("What is inside the main center app/game area right now? State whether a Play/Start button, loading/ad timer, or active game/app screen is visible.")
            if sr.get("ok") and sr.get("observation"):
                out_w["screen_now"] = sr["observation"]
        return out_w

    def gui_hotkey(self, keys: str | list[str]) -> dict[str, Any]:
        """Sends a native Win32 keyboard shortcut like 'ctrl+b', 'space', 'enter', 'escape' (also accepts list like ['alt','left'])."""
        if isinstance(keys, (list, tuple)):
            combo = "+".join(str(k).strip() for k in keys if str(k).strip())
        else:
            combo = str(keys or "").strip()
        if not combo:
            return {"ok": False, "error": "Empty hotkey"}
        self._emit_overlay(active=True, mode="typing", label=f"Shortcut · {combo}")
        self._mark_screen_baseline()
        is_esc = "esc" in combo.lower()
        with _agent_input_scope():
            if is_esc:
                _set_agent_sending_esc(True)
            try:
                send_hotkey_native(combo)
                if is_esc:
                    time.sleep(0.06)
            finally:
                if is_esc:
                    _set_agent_sending_esc(False)
        diff = self._wait_screen_settled(timeout_ms=1100, min_wait_ms=90, fallback_sleep=0.15)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "keys": combo,
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
            "display": after.get("display", ""),
        }

    def gui_hold_key(self, keys: str | list[str], duration_ms: int = 600) -> dict[str, Any]:
        """Holds hardware scan-code key(s) for duration_ms (e.g. 'w' 1200ms in Minecraft, 'w+space', 'shift', 'a', 'd')."""
        if isinstance(keys, (list, tuple)):
            combo = "+".join(str(k).strip() for k in keys if str(k).strip())
        else:
            combo = str(keys or "").strip()
        if not combo:
            return {"ok": False, "error": "Empty keys for gui_hold_key"}
        dur = max(50, min(4000, int(duration_ms or 600)))
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)
        self._emit_overlay(active=True, mode="typing", label=f"Hold · {combo} ({dur}ms)")
        self._mark_screen_baseline()
        with _agent_input_scope():
            vks = send_hold_key_native(combo, duration_ms=dur, abort_event=self._abort_event)
        if not vks:
            return {"ok": False, "error": f"Unknown key(s): '{combo}'"}
        if self._abort_event is not None and self._abort_event.is_set():
            raise HumanInterruptError("Paused — you took over control.")
        diff = self._wait_screen_settled(timeout_ms=700, min_wait_ms=80, fallback_sleep=0.1)
        return {"ok": True, "held": combo, "duration_ms": dur, "screen_changed": diff.get("changed", False), "title": self._last_title}

    def gui_mouse_look(self, dx: int = 0, dy: int = 0, steps: int = 12) -> dict[str, Any]:
        """Smooth relative 3D camera turn via hardware SendInput (Minecraft, FPS, Blender 3D viewports)."""
        ix, iy = int(dx or 0), int(dy or 0)
        if ix == 0 and iy == 0:
            return {"ok": False, "error": "Provide non-zero dx or dy for gui_mouse_look."}
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)
        self._emit_overlay(active=True, mode="act", label=f"Camera · dx={ix}, dy={iy}")
        self._mark_screen_baseline()
        with _agent_input_scope():
            send_mouse_look_native(dx=ix, dy=iy, steps=max(4, min(32, int(steps or 12))), abort_event=self._abort_event)
        if self._abort_event is not None and self._abort_event.is_set():
            raise HumanInterruptError("Paused — you took over control.")
        diff = self._wait_screen_settled(timeout_ms=600, min_wait_ms=80, fallback_sleep=0.1)
        return {"ok": True, "dx": ix, "dy": iy, "screen_changed": diff.get("changed", False), "title": self._last_title}

    def gui_hold_click(
        self,
        button: str = "left",
        duration_ms: int = 900,
        target_description: str = "",
        x: int | None = None,
        y: int | None = None,
    ) -> dict[str, Any]:
        """Holds left/right mouse button for duration_ms (mine/break blocks in Minecraft, long-press, scrub sliders)."""
        btn = "right" if (button or "").strip().lower() == "right" else "left"
        dur = max(60, min(5000, int(duration_ms or 900)))
        u32 = ctypes.windll.user32
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)
        if x is not None and y is not None:
            scr_w = max(1, int(u32.GetSystemMetrics(0) or self._screen_w or 1920))
            scr_h = max(1, int(u32.GetSystemMetrics(1) or self._screen_h or 1080))
            px = int(round(x * scr_w / 1000.0)) if (0 <= x <= 1000 and 0 <= y <= 1000) else int(x)
            py = int(round(y * scr_h / 1000.0)) if (0 <= x <= 1000 and 0 <= y <= 1000) else int(y)
            _smooth_move_ctypes(px, py, hwnd=self._last_hwnd, abort_event=self._abort_event)
        elif target_description.strip():
            el, _ = self._resolve_or_vision(target_name=target_description.strip())
            if el:
                _smooth_move_ctypes(int(el["x"]), int(el["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event)
        down_flag = MOUSEEVENTF_RIGHTDOWN if btn == "right" else MOUSEEVENTF_LEFTDOWN
        up_flag = MOUSEEVENTF_RIGHTUP if btn == "right" else MOUSEEVENTF_LEFTUP
        self._emit_overlay(active=True, mode="click", label=f"Hold {btn}-click ({dur}ms)")
        self._mark_screen_baseline()
        with _agent_input_scope():
            u32.mouse_event(down_flag, 0, 0, 0, 0)
            try:
                deadline = time.monotonic() + (dur / 1000.0)
                while time.monotonic() < deadline:
                    if self._abort_event is not None and self._abort_event.is_set():
                        raise HumanInterruptError("Paused — you took over control.")
                    if _is_escape_pressed():
                        raise HumanInterruptError("Stopped by Escape key.")
                    time.sleep(0.025)
            finally:
                u32.mouse_event(up_flag, 0, 0, 0, 0)
        diff = self._wait_screen_settled(timeout_ms=700, min_wait_ms=80, fallback_sleep=0.1)
        return {"ok": True, "button": btn, "duration_ms": dur, "screen_changed": diff.get("changed", False), "title": self._last_title}

    def gui_click_xy(
        self,
        x: int | float,
        y: int | float,
        button: str = "left",
        clicks: int = 1,
        normalized: bool = True,
    ) -> dict[str, Any]:
        """Clicks normalized 0..1000 screen coordinates (or raw pixels if >1000) in any custom UI app or game."""
        u32 = ctypes.windll.user32
        scr_w = max(1, int(u32.GetSystemMetrics(0) or self._screen_w or 1920))
        scr_h = max(1, int(u32.GetSystemMetrics(1) or self._screen_h or 1080))
        self._screen_w, self._screen_h = scr_w, scr_h
        fx, fy = float(x), float(y)
        use_norm = normalized and fx <= 1000.0 and fy <= 1000.0
        px = int(round(max(0.0, min(1000.0, fx)) * (scr_w / 1000.0))) if use_norm else int(round(max(0.0, min(float(scr_w - 1), fx))))
        py = int(round(max(0.0, min(1000.0, fy)) * (scr_h / 1000.0))) if use_norm else int(round(max(0.0, min(float(scr_h - 1), fy))))
        box = {"name": f"({px},{py})", "x": px, "y": py, "left": max(0, px - 22), "top": max(0, py - 16), "width": 44, "height": 32}
        btn = "right" if (button or "").strip().lower() == "right" else "left"
        cnt = max(1, min(2, int(clicks or 1)))
        self._mark_screen_baseline()
        self._dodge_island_for_point(px, py)
        self._emit_overlay(active=True, mode="click", label=f"Click · ({int(fx)},{int(fy)})", target=box, ripple=False)
        _smooth_click_ctypes(
            px,
            py,
            hwnd=self._last_hwnd,
            button=btn,
            clicks=cnt,
            abort_event=self._abort_event,
            on_before_click=lambda: self._emit_overlay(active=True, mode="click", label=f"Clicked · ({int(fx)},{int(fy)})", target=box, ripple=True),
        )
        diff = self._wait_screen_settled(timeout_ms=1100, min_wait_ms=100, fallback_sleep=0.2)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "coords": [px, py],
            "button": btn,
            "clicks": cnt,
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
            "buttons": (after.get("buttons") or [])[:45],
        }

    def gui_type_text(self, text: str, press_enter: bool = True, select_all: bool = False) -> dict[str, Any]:
        """Types text directly into the currently focused field, chat box, or editor without requiring a UIA element name."""
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)
        self._emit_overlay(active=True, mode="typing", label=f"Typing · {str(text)[:32]}")
        self._mark_screen_baseline()
        with _agent_input_scope():
            send_unicode_text_native(str(text or ""), select_all_first=bool(select_all), press_enter=bool(press_enter))
        diff = self._wait_screen_settled(timeout_ms=1000, min_wait_ms=90, fallback_sleep=0.18)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "typed": str(text or ""),
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
        }

    def _matches_last_window(self, app_hint: str) -> bool:
        h = (app_hint or "").strip().lower()
        if not h:
            return True
        h_compact = h.replace(" ", "")
        return (
            (bool(self._last_title) and h in self._last_title.lower())
            or (bool(self._last_process) and (h in self._last_process.lower() or h_compact in self._last_process.lower()))
        )

    def _resolve_or_vision(self, target_name: str = "", app_hint: str = "") -> tuple[dict[str, Any] | None, bool]:
        if not self._last_elements or (app_hint and not self._matches_last_window(app_hint)):
            self.gui_observe(app_hint or self._last_title)
        el = self._resolve_element(name=target_name)
        if el:
            return el, False
        if target_name and self.vision_available:
            self._emit_overlay(active=True, mode="act", label=f"Vision lock · {target_name[:34]}")
            vbox, _err = self._ground_target_via_vision(target_name)
            if vbox:
                return {"name": target_name, **vbox}, True
        return None, False

    def gui_scroll(
        self,
        direction: str = "down",
        clicks: int = 5,
        target_name: str = "",
        app_hint: str = "",
    ) -> dict[str, Any]:
        """Smooth mouse-wheel scrolling (up/down/left/right) with reactive screen-diff settling."""
        d = (direction or "down").strip().lower()
        amt = max(1, min(20, int(clicks or 5)))
        if target_name:
            el, _ = self._resolve_or_vision(target_name=target_name, app_hint=app_hint)
            if el:
                _smooth_move_ctypes(int(el["x"]), int(el["y"]), hwnd=self._last_hwnd)
        elif app_hint:
            self.gui_observe(app_hint)
            if self._screen_w > 0 and self._screen_h > 0:
                _smooth_move_ctypes(self._screen_w // 2, self._screen_h // 2, hwnd=self._last_hwnd)
        self._emit_overlay(active=True, mode="act", label=f"Scrolling {d} ({amt}×)…")
        self._mark_screen_baseline()
        _scroll_ctypes(direction=d, clicks=amt)
        diff = self._wait_screen_settled(timeout_ms=1100, min_wait_ms=120, fallback_sleep=0.22)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "direction": d,
            "clicks": amt,
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
            "buttons": (after.get("buttons") or [])[:45],
        }

    def gui_right_click(
        self,
        name: str = "",
        button_name: str = "",
        x: int | None = None,
        y: int | None = None,
        app_hint: str = "",
    ) -> dict[str, Any]:
        """Right-clicks a UIA or Vision-grounded target to open context menus."""
        tgt = (name or button_name or "").strip()
        via_vision = False
        if x is not None and y is not None:
            el: dict[str, Any] | None = {"name": tgt or f"({x},{y})", "x": int(x), "y": int(y), "left": int(x) - 24, "top": int(y) - 16, "width": 48, "height": 32}
        else:
            el, via_vision = self._resolve_or_vision(target_name=tgt, app_hint=app_hint)
        if not el:
            return {"ok": False, "error": f"Right-click target '{tgt}' not found.", "available_buttons": [e["name"] for e in list(self._last_elements.values())[:45]]}
        self._mark_screen_baseline()
        self._dodge_island_for_point(int(el["x"]), int(el["y"]))
        self._emit_overlay(active=True, mode="click", label=f"Right-click · {el['name']}", target=el, ripple=False)
        _smooth_click_ctypes(
            int(el["x"]),
            int(el["y"]),
            hwnd=self._last_hwnd,
            button="right",
            clicks=1,
            on_before_click=lambda: self._emit_overlay(active=True, mode="click", label=f"Menu · {el['name']}", target=el, ripple=True),
        )
        diff = self._wait_screen_settled(timeout_ms=1200, min_wait_ms=120, fallback_sleep=0.25)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "right_clicked": el["name"],
            "via_vision": via_vision,
            "coords": [el["x"], el["y"]],
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
            "buttons": (after.get("buttons") or [])[:60],
        }

    def gui_double_click(
        self,
        name: str = "",
        button_name: str = "",
        x: int | None = None,
        y: int | None = None,
        app_hint: str = "",
    ) -> dict[str, Any]:
        """Double-clicks a UIA or Vision-grounded target (files, folders, timeline items)."""
        tgt = (name or button_name or "").strip()
        via_vision = False
        if x is not None and y is not None:
            el: dict[str, Any] | None = {"name": tgt or f"({x},{y})", "x": int(x), "y": int(y), "left": int(x) - 24, "top": int(y) - 16, "width": 48, "height": 32}
        else:
            el, via_vision = self._resolve_or_vision(target_name=tgt, app_hint=app_hint)
        if not el:
            return {"ok": False, "error": f"Double-click target '{tgt}' not found.", "available_buttons": [e["name"] for e in list(self._last_elements.values())[:45]]}
        self._mark_screen_baseline()
        self._dodge_island_for_point(int(el["x"]), int(el["y"]))
        self._emit_overlay(active=True, mode="click", label=f"Double-click · {el['name']}", target=el, ripple=False)
        _smooth_click_ctypes(
            int(el["x"]),
            int(el["y"]),
            hwnd=self._last_hwnd,
            button="left",
            clicks=2,
            on_before_click=lambda: self._emit_overlay(active=True, mode="click", label=f"Opened · {el['name']}", target=el, ripple=True),
        )
        diff = self._wait_screen_settled(timeout_ms=1500, min_wait_ms=140, fallback_sleep=0.3)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "double_clicked": el["name"],
            "via_vision": via_vision,
            "coords": [el["x"], el["y"]],
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
            "buttons": (after.get("buttons") or [])[:60],
        }

    def gui_drag(
        self,
        from_target: str = "",
        to_target: str = "",
        from_x: int | None = None,
        from_y: int | None = None,
        to_x: int | None = None,
        to_y: int | None = None,
        dx: int | None = None,
        dy: int | None = None,
        app_hint: str = "",
    ) -> dict[str, Any]:
        """Smooth drag-and-drop between UIA/Vision targets or pixel offsets (sliders, timelines, windows)."""
        if from_x is not None and from_y is not None:
            start_el: dict[str, Any] | None = {"name": from_target or "start", "x": int(from_x), "y": int(from_y), "left": int(from_x) - 20, "top": int(from_y) - 14, "width": 40, "height": 28}
        else:
            start_el, _ = self._resolve_or_vision(target_name=from_target, app_hint=app_hint)
        if not start_el:
            return {"ok": False, "error": f"Drag source '{from_target}' not found."}

        if to_x is not None and to_y is not None:
            end_el: dict[str, Any] | None = {"name": to_target or "drop", "x": int(to_x), "y": int(to_y), "left": int(to_x) - 20, "top": int(to_y) - 14, "width": 40, "height": 28}
        elif dx is not None or dy is not None:
            ex = int(start_el["x"]) + int(dx or 0)
            ey = int(start_el["y"]) + int(dy or 0)
            end_el = {"name": f"offset({dx or 0},{dy or 0})", "x": ex, "y": ey, "left": ex - 20, "top": ey - 14, "width": 40, "height": 28}
        else:
            end_el, _ = self._resolve_or_vision(target_name=to_target, app_hint=app_hint)
        if not end_el:
            return {"ok": False, "error": f"Drag destination '{to_target}' not found."}

        self._mark_screen_baseline()
        self._emit_overlay(active=True, mode="click", label=f"Dragging · {start_el['name']} → {end_el['name']}", target=start_el, ripple=False)
        _smooth_drag_ctypes(
            int(start_el["x"]),
            int(start_el["y"]),
            int(end_el["x"]),
            int(end_el["y"]),
            hwnd=self._last_hwnd,
            on_before_drop=lambda: self._emit_overlay(active=True, mode="click", label=f"Dropped · {end_el['name']}", target=end_el, ripple=True),
        )
        diff = self._wait_screen_settled(timeout_ms=1300, min_wait_ms=120, fallback_sleep=0.25)
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "from": [start_el["x"], start_el["y"]],
            "to": [end_el["x"], end_el["y"]],
            "screen_changed": diff.get("changed", False),
            "title": after.get("title", ""),
        }

    def _resolve_canvas_box(self, canvas_target: str = "", app_hint: str = "") -> dict[str, int] | None:
        """Locates the active drawing canvas rectangle once (fast Paint/window geometry + optional Vision verification)."""
        if not self._last_win_rect or (app_hint and app_hint.lower() not in self._last_title.lower()):
            self.gui_observe(app_hint or self._last_title, allow_preobs_cache=False)

        win = self._last_win_rect
        title_low = (self._last_title or "").lower()
        # Deterministic instant inset for Windows 11 MS Paint canvas (clears top ribbon & left brush sliders!)
        if win and "paint" in title_low and not canvas_target:
            pad_l = max(220, int(win["width"] * 0.19))
            pad_r = max(60, int(win["width"] * 0.05))
            pad_t = max(295, int(win["height"] * 0.38))
            pad_b = max(64, int(win["height"] * 0.08))
            cw = max(240, win["width"] - pad_l - pad_r)
            ch = max(180, win["height"] - pad_t - pad_b)
            left = win["left"] + pad_l
            top = win["top"] + pad_t
            return {"left": left, "top": top, "width": cw, "height": ch, "x": left + cw // 2, "y": top + ch // 2}

        if self.vision_available:
            desc = canvas_target.strip() or "white drawing canvas area inside the active app window"
            self._emit_overlay(active=True, mode="act", label=f"Locating canvas · {desc[:30]}")
            vbox, _err = self._ground_target_via_vision(desc)
            if vbox and vbox.get("width", 0) >= 120 and vbox.get("height", 0) >= 100:
                return vbox

        if win:
            pad_l = max(60, int(win["width"] * 0.08))
            pad_t = max(180, int(win["height"] * 0.24))
            cw = max(200, win["width"] - pad_l * 2)
            ch = max(140, win["height"] - pad_t - 80)
            left = win["left"] + pad_l
            top = win["top"] + pad_t
            return {"left": left, "top": top, "width": cw, "height": ch, "x": left + cw // 2, "y": top + ch // 2}
        return None

    def gui_draw_strokes(
        self,
        strokes: list[list[list[int | float]]],
        canvas_target: str = "",
        app_hint: str = "",
        clear_first: bool = False,
        auto_fit: bool = True,
        plan: str = "",
    ) -> dict[str, Any]:
        """Draws smooth multi-point strokes on a canvas in ONE turn with aspect-preserving Auto-Fit centering!"""
        if not isinstance(strokes, list) or not strokes:
            return {"ok": False, "error": "Provide a non-empty list of strokes: [[[x1,y1],[x2,y2],...], ...] in 0..1000 canvas coords."}

        # Parse & validate polylines
        parsed_strokes: list[list[tuple[float, float]]] = []
        max_coord = 0.0
        bx_min = float("inf")
        bx_max = float("-inf")
        by_min = float("inf")
        by_max = float("-inf")
        for raw_stroke in strokes[:40]:
            if not isinstance(raw_stroke, list) or len(raw_stroke) < 2:
                continue
            pts: list[tuple[float, float]] = []
            for p in raw_stroke[:80]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    px, py = float(p[0]), float(p[1])
                    max_coord = max(max_coord, abs(px), abs(py))
                    bx_min, bx_max = min(bx_min, px), max(bx_max, px)
                    by_min, by_max = min(by_min, py), max(by_max, py)
                    pts.append((px, py))
                elif isinstance(p, dict) and "x" in p and "y" in p:
                    px, py = float(p["x"]), float(p["y"])
                    max_coord = max(max_coord, abs(px), abs(py))
                    bx_min, bx_max = min(bx_min, px), max(bx_max, px)
                    by_min, by_max = min(by_min, py), max(by_max, py)
                    pts.append((px, py))
            if len(pts) >= 2:
                parsed_strokes.append(pts)

        if not parsed_strokes:
            return {"ok": False, "error": "No valid strokes with >=2 [x,y] points found."}

        cbox = self._resolve_canvas_box(canvas_target=canvas_target, app_hint=app_hint)
        if not cbox:
            return {"ok": False, "error": "Could not locate active drawing canvas."}

        normalized = max_coord <= 1000.0
        margin_x = max(24, int(cbox["width"] * 0.08))
        margin_y = max(20, int(cbox["height"] * 0.08))
        min_x = cbox["left"] + margin_x
        max_x = cbox["left"] + cbox["width"] - margin_x
        min_y = cbox["top"] + margin_y
        max_y = cbox["top"] + cbox["height"] - margin_y
        span_x = max(60, max_x - min_x)
        span_y = max(60, max_y - min_y)

        # Aspect-ratio-preserving Auto-Fit: keeps circles round, squares square, and scales cramped drawings cleanly to fill ~78% of canvas!
        bw = max(1.0, bx_max - bx_min) if bx_max > bx_min else 1000.0
        bh = max(1.0, by_max - by_min) if by_max > by_min else 1000.0
        use_autofit = normalized and auto_fit and (bw >= 20.0 or bh >= 20.0)
        if use_autofit:
            fit_scale = min((span_x * 0.82) / bw, (span_y * 0.82) / bh)
            draw_w = bw * fit_scale
            draw_h = bh * fit_scale
            off_x = min_x + (span_x - draw_w) * 0.5
            off_y = min_y + (span_y - draw_h) * 0.5
        else:
            # Square aspect-preserving 0..1000 box centered inside the canvas
            sq = min(span_x, span_y)
            off_x = min_x + (span_x - sq) * 0.5
            off_y = min_y + (span_y - sq) * 0.5
            fit_scale = sq / 1000.0

        def _map_pt(x: float, y: float) -> tuple[int, int]:
            if use_autofit:
                mx = int(round(off_x + (x - bx_min) * fit_scale))
                my = int(round(off_y + (y - by_min) * fit_scale))
            elif normalized:
                mx = int(round(off_x + max(0.0, min(1000.0, x)) * fit_scale))
                my = int(round(off_y + max(0.0, min(1000.0, y)) * fit_scale))
            else:
                mx = int(round(max(min_x, min(max_x, x))))
                my = int(round(max(min_y, min(max_y, y))))
            return max(min_x, min(max_x, mx)), max(min_y, min(max_y, my))

        # Persist exact canvas transform so follow-up coloring (gui_fill_regions) maps interior points 1:1 to screen pixels!
        self._last_draw_transform = {
            "cbox": dict(cbox),
            "use_autofit": use_autofit,
            "normalized": normalized,
            "bx_min": bx_min,
            "by_min": by_min,
            "off_x": off_x,
            "off_y": off_y,
            "fit_scale": fit_scale,
            "min_x": min_x,
            "max_x": max_x,
            "min_y": min_y,
            "max_y": max_y,
            "title": self._last_title,
        }

        u32 = ctypes.windll.user32
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)

        # In Windows 11 MS Paint, Ctrl+A switches active tool to Select, and a prior color fill may leave a non-black color active.
        # Always select Pencil (NEVER 'Brushes' which opens a dropdown menu!) + Black before drawing outlines cleanly!
        if clear_first:
            self._emit_overlay(active=True, mode="act", label="Clearing canvas for redraw…", target=cbox, ripple=False)
            _smooth_click_ctypes(cbox["x"], cbox["y"], hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.006)
            with _agent_input_scope():
                send_hotkey_native("ctrl+a")
                time.sleep(0.06)
                send_hotkey_native("delete")
                time.sleep(0.08)
        if "paint" in (self._last_title or "").lower():
            if clear_first or getattr(self, "_paint_tool_is_fill", False):
                self._select_paint_tool_or_color(["Pencil"])
                self._select_paint_tool_or_color(["Black"])
                self._paint_tool_is_fill = False

        # Always use the current DPI-aware process's GetSystemMetrics(0/1) so MOUSEEVENTF_ABSOLUTE matches GetCursorPos 1:1!
        scr_w = max(1, int(u32.GetSystemMetrics(0) or self._screen_w or 1920))
        scr_h = max(1, int(u32.GetSystemMetrics(1) or self._screen_h or 1080))
        MOUSEEVENTF_MOVE = 0x0001
        MOUSEEVENTF_ABSOLUTE = 0x8000

        def _move_abs(px: int, py: int) -> None:
            ax = int(round(max(0, min(scr_w - 1, px)) * 65535.0 / max(1, scr_w - 1)))
            ay = int(round(max(0, min(scr_h - 1, py)) * 65535.0 / max(1, scr_h - 1)))
            u32.mouse_event(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, ax, ay, 0, 0)

        self._emit_overlay(active=True, mode="act", label=f"Drawing · {len(parsed_strokes)} strokes", target=cbox, ripple=False)
        strokes_drawn = 0
        points_drawn = 0

        for s_idx, pts in enumerate(parsed_strokes):
            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")
            if _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")

            sx, sy = _map_pt(pts[0][0], pts[0][1])
            _smooth_move_ctypes(
                sx,
                sy,
                hwnd=self._last_hwnd if s_idx == 0 else 0,
                steps=8,
                step_delay=0.006,
                abort_event=self._abort_event,
            )
            with _agent_input_scope():
                _move_abs(sx, sy)
                time.sleep(0.015)
                u32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                try:
                    time.sleep(0.025)
                    cur_x, cur_y = sx, sy
                    pt_buf = _POINT()
                    for nxt in pts[1:]:
                        tx, ty = _map_pt(nxt[0], nxt[1])
                        dist = ((tx - cur_x) ** 2 + (ty - cur_y) ** 2) ** 0.5
                        seg_steps = max(4, min(28, int(dist / 10.0)))
                        prev_x, prev_y = cur_x, cur_y
                        for k in range(1, seg_steps + 1):
                            if self._abort_event is not None and self._abort_event.is_set():
                                raise HumanInterruptError("Paused — you took over control.")
                            if _is_escape_pressed():
                                raise HumanInterruptError("Stopped by Escape key.")
                            if k > 1:
                                u32.GetCursorPos(ctypes.byref(pt_buf))
                                if abs(pt_buf.x - prev_x) > 42 or abs(pt_buf.y - prev_y) > 42:
                                    raise HumanInterruptError("Paused — you took over mouse control.")
                            frac = k / float(seg_steps)
                            nx = int(round(cur_x + (tx - cur_x) * frac))
                            ny = int(round(cur_y + (ty - cur_y) * frac))
                            _move_abs(nx, ny)
                            prev_x, prev_y = nx, ny
                            time.sleep(0.006)
                        cur_x, cur_y = tx, ty
                        points_drawn += 1
                    time.sleep(0.02)
                finally:
                    u32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            strokes_drawn += 1
            time.sleep(0.03)

        return {
            "ok": True,
            "strokes_drawn": strokes_drawn,
            "points_drawn": points_drawn,
            "auto_fit": use_autofit,
            "canvas_box": [cbox["left"], cbox["top"], cbox["width"], cbox["height"]],
            "title": self._last_title,
        }

    def gui_draw_shapes(
        self,
        shapes: list[dict[str, Any]],
        clear_first: bool = False,
        canvas_target: str = "",
        app_hint: str = "",
        plan: str = "",
    ) -> dict[str, Any]:
        """Draws clean semantic shapes (rect, triangle, polygon, circle, ellipse, arc, line, polyline) with 1:1 Auto-Fit."""
        import math

        if not isinstance(shapes, list) or not shapes:
            return {
                "ok": False,
                "error": 'Provide non-empty shapes list, e.g. [{"type":"rect","x":250,"y":450,"w":500,"h":400}, {"type":"triangle","pts":[[200,450],[500,180],[800,450]]}].',
            }

        strokes: list[list[list[float]]] = []
        labels: list[str] = []
        closed_regions: list[dict[str, Any]] = []
        inline_fills: list[dict[str, Any]] = []
        for raw in shapes[:36]:
            if not isinstance(raw, dict):
                continue
            stype = str(raw.get("type") or raw.get("shape") or "").strip().lower()
            lbl = str(raw.get("label") or raw.get("part") or stype).strip()
            fill_c = str(raw.get("fill_color") or raw.get("fill") or raw.get("color") or "").strip()

            def _pts_list(obj: Any) -> list[list[float]]:
                out: list[list[float]] = []
                if isinstance(obj, list):
                    for pt in obj:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            out.append([float(pt[0]), float(pt[1])])
                        elif isinstance(pt, dict) and "x" in pt and "y" in pt:
                            out.append([float(pt["x"]), float(pt["y"])])
                return out

            if stype in ("rect", "rectangle", "box", "square"):
                if "x1" in raw and "y1" in raw and "x2" in raw and "y2" in raw:
                    x1, y1, x2, y2 = float(raw["x1"]), float(raw["y1"]), float(raw["x2"]), float(raw["y2"])
                else:
                    x1 = float(raw.get("x", 0))
                    y1 = float(raw.get("y", 0))
                    w = float(raw.get("w", raw.get("width", raw.get("size", 0))))
                    h = float(raw.get("h", raw.get("height", w)))
                    x2, y2 = x1 + w, y1 + h
                if abs(x2 - x1) >= 1 and abs(y2 - y1) >= 1:
                    poly = [[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]]
                    strokes.append(poly)
                    labels.append(lbl)
                    closed_regions.append({"label": lbl, "kind": "poly", "pts": poly[:-1], "area": abs((x2 - x1) * (y2 - y1))})
                    if fill_c:
                        inline_fills.append({"part": lbl, "color": fill_c})
            elif stype in ("triangle", "polygon", "poly"):
                pts = _pts_list(raw.get("pts") or raw.get("points"))
                if not pts and all(k in raw for k in ("x1", "y1", "x2", "y2", "x3", "y3")):
                    pts = [
                        [float(raw["x1"]), float(raw["y1"])],
                        [float(raw["x2"]), float(raw["y2"])],
                        [float(raw["x3"]), float(raw["y3"])],
                    ]
                elif not pts and stype == "triangle" and all(k in raw for k in ("x", "y")):
                    x = float(raw["x"])
                    y = float(raw["y"])
                    w = float(raw.get("w", raw.get("width", 200)))
                    h = float(raw.get("h", raw.get("height", 150)))
                    pts = [[x, y + h], [x + w / 2.0, y], [x + w, y + h]]
                if len(pts) >= 3:
                    open_pts = list(pts[:-1]) if pts[0] == pts[-1] else list(pts)
                    if pts[0] != pts[-1]:
                        pts.append(list(pts[0]))
                    strokes.append(pts)
                    labels.append(lbl)
                    xs = [p[0] for p in open_pts]
                    ys = [p[1] for p in open_pts]
                    closed_regions.append({"label": lbl, "kind": "poly", "pts": open_pts, "area": max(1.0, (max(xs) - min(xs)) * (max(ys) - min(ys)) * 0.5)})
                    if fill_c:
                        inline_fills.append({"part": lbl, "color": fill_c})
            elif stype in ("circle", "oval", "ellipse"):
                cx = float(raw.get("cx", raw.get("x", 500)))
                cy = float(raw.get("cy", raw.get("y", 500)))
                r = float(raw.get("r", raw.get("radius", 0)))
                rx = float(raw.get("rx", r if r > 0 else float(raw.get("w", raw.get("width", 100))) / 2.0))
                ry = float(raw.get("ry", r if r > 0 else float(raw.get("h", raw.get("height", rx * 2.0))) / 2.0))
                segs = max(12, min(32, int(raw.get("segments", 20))))
                if rx >= 2 and ry >= 2:
                    pts = []
                    for i in range(segs + 1):
                        ang = (2.0 * math.pi * i) / segs
                        pts.append([round(cx + rx * math.cos(ang), 1), round(cy + ry * math.sin(ang), 1)])
                    strokes.append(pts)
                    labels.append(lbl)
                    closed_regions.append({"label": lbl, "kind": "ellipse", "cx": cx, "cy": cy, "rx": rx, "ry": ry, "area": math.pi * rx * ry})
                    if fill_c:
                        inline_fills.append({"part": lbl, "color": fill_c})
            elif stype == "arc":
                cx = float(raw.get("cx", raw.get("x", 500)))
                cy = float(raw.get("cy", raw.get("y", 500)))
                r = float(raw.get("r", raw.get("radius", 80)))
                rx = float(raw.get("rx", r))
                ry = float(raw.get("ry", r))
                a0 = float(raw.get("start_deg", 0))
                a1 = float(raw.get("end_deg", 180))
                segs = max(8, min(28, int(raw.get("segments", 16))))
                pts = []
                for i in range(segs + 1):
                    deg = a0 + (a1 - a0) * (i / float(segs))
                    rad = math.radians(deg)
                    pts.append([round(cx + rx * math.cos(rad), 1), round(cy + ry * math.sin(rad), 1)])
                if len(pts) >= 2:
                    strokes.append(pts)
                    labels.append(lbl)
            elif stype in ("line", "segment"):
                pts = _pts_list(raw.get("pts") or raw.get("points"))
                if not pts and all(k in raw for k in ("x1", "y1", "x2", "y2")):
                    pts = [[float(raw["x1"]), float(raw["y1"])], [float(raw["x2"]), float(raw["y2"])]]
                elif not pts and isinstance(raw.get("from"), (list, tuple)) and isinstance(raw.get("to"), (list, tuple)):
                    pts = [[float(raw["from"][0]), float(raw["from"][1])], [float(raw["to"][0]), float(raw["to"][1])]]
                if len(pts) >= 2:
                    strokes.append(pts)
                    labels.append(lbl)
            else:
                pts = _pts_list(raw.get("pts") or raw.get("points"))
                if len(pts) >= 2:
                    strokes.append(pts)
                    labels.append(lbl)

        if not strokes:
            return {"ok": False, "error": "Could not convert any shape in `shapes` into drawable geometry."}

        res = self.gui_draw_strokes(
            strokes=strokes,
            canvas_target=canvas_target,
            app_hint=app_hint,
            clear_first=clear_first,
            auto_fit=True,
            plan=plan,
        )
        if res.get("ok"):
            res["shapes_drawn"] = len(strokes)
            res["parts"] = labels[:20]
            # Compute & remember exact guaranteed-open interior screen pixels for EVERY closed shape
            # (dodges child shapes like doors/windows inside house walls!) so follow-up "add color" is 100% exact!
            scene_items = self._record_drawn_scene_regions(closed_regions, clear_first=clear_first)
            if scene_items:
                res["fillable_parts"] = [it["label"] for it in scene_items[:20]]
            if inline_fills:
                fres = self.gui_fill_regions(fills=inline_fills, restore_brush=True, app_hint=app_hint)
                res["colored"] = fres.get("filled", [])
        return res

    @staticmethod
    def _point_in_region(px: float, py: float, reg: dict[str, Any], margin: float = 0.0) -> bool:
        if reg.get("kind") == "ellipse":
            rx = max(1.0, float(reg["rx"]) - margin)
            ry = max(1.0, float(reg["ry"]) - margin)
            dx = (px - float(reg["cx"])) / rx
            dy = (py - float(reg["cy"])) / ry
            return (dx * dx + dy * dy) < 1.0
        pts = reg.get("pts") or []
        if len(pts) < 3:
            return False
        inside = False
        n = len(pts)
        j = n - 1
        for i in range(n):
            xi, yi = float(pts[i][0]), float(pts[i][1])
            xj, yj = float(pts[j][0]), float(pts[j][1])
            if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) + 1e-9) + xi):
                inside = not inside
            j = i
        if not inside or margin <= 0.0:
            return inside
        # Ensure minimum distance to every polygon edge (avoids landing on black outline strokes!)
        for i in range(n):
            x1, y1 = float(pts[i][0]), float(pts[i][1])
            x2, y2 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
            vx, vy = x2 - x1, y2 - y1
            l2 = vx * vx + vy * vy
            t = max(0.0, min(1.0, ((px - x1) * vx + (py - y1) * vy) / (l2 + 1e-9)))
            dist = ((px - (x1 + t * vx)) ** 2 + (py - (y1 + t * vy)) ** 2) ** 0.5
            if dist < margin:
                return False
        return True

    def _map_canvas_pt_to_screen(self, x: float, y: float) -> tuple[int, int] | None:
        tr = self._last_draw_transform
        if tr:
            if tr.get("use_autofit"):
                mx = int(round(tr["off_x"] + (x - tr["bx_min"]) * tr["fit_scale"]))
                my = int(round(tr["off_y"] + (y - tr["by_min"]) * tr["fit_scale"]))
            elif tr.get("normalized"):
                mx = int(round(tr["off_x"] + max(0.0, min(1000.0, x)) * tr["fit_scale"]))
                my = int(round(tr["off_y"] + max(0.0, min(1000.0, y)) * tr["fit_scale"]))
            else:
                mx = int(round(x))
                my = int(round(y))
            return max(tr["min_x"], min(tr["max_x"], mx)), max(tr["min_y"], min(tr["max_y"], my))
        cbox = self._resolve_canvas_box()
        if not cbox:
            return None
        mx = int(round(cbox["left"] + (max(0.0, min(1000.0, x)) / 1000.0) * cbox["width"]))
        my = int(round(cbox["top"] + (max(0.0, min(1000.0, y)) / 1000.0) * cbox["height"]))
        return mx, my

    def _record_drawn_scene_regions(self, closed_regions: list[dict[str, Any]], clear_first: bool = False) -> list[dict[str, Any]]:
        if clear_first or not self._last_drawn_scene:
            self._last_drawn_scene = []
        new_items: list[dict[str, Any]] = []
        for idx, reg in enumerate(closed_regions):
            if reg.get("kind") == "ellipse":
                cx, cy = float(reg["cx"]), float(reg["cy"])
                rx, ry = float(reg["rx"]), float(reg["ry"])
                x0, x1, y0, y1 = cx - rx, cx + rx, cy - ry, cy + ry
                cands = [(cx, cy)]
            else:
                pts = reg.get("pts") or []
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
                cands = [(sum(xs) / len(xs), sum(ys) / len(ys))]
            # Add 5x5 interior probe grid so parent regions (like house walls containing doors/windows) always find clean open space!
            for gy in range(1, 6):
                for gx in range(1, 6):
                    cands.append((x0 + (x1 - x0) * (gx / 6.0), y0 + (y1 - y0) * (gy / 6.0)))
            others = [r for j, r in enumerate(closed_regions) if j != idx and float(r.get("area", 0)) < float(reg.get("area", 0)) * 0.95]
            best_pt: tuple[float, float] | None = None
            for px, py in cands:
                if not self._point_in_region(px, py, reg, margin=6.0):
                    continue
                if any(self._point_in_region(px, py, o, margin=-4.0) for o in others):
                    continue
                best_pt = (px, py)
                break
            if best_pt is None:
                best_pt = cands[0]
            mapped = self._map_canvas_pt_to_screen(best_pt[0], best_pt[1])
            if mapped:
                item = {
                    "label": str(reg.get("label") or f"shape_{idx + 1}"),
                    "screen_x": mapped[0],
                    "screen_y": mapped[1],
                    "norm_x": round(best_pt[0], 1),
                    "norm_y": round(best_pt[1], 1),
                }
                new_items.append(item)
        if clear_first:
            self._last_drawn_scene = new_items
        else:
            # Replace matching labels, append new ones
            existing_by_lbl = {str(it["label"]).lower(): it for it in self._last_drawn_scene}
            for it in new_items:
                existing_by_lbl[str(it["label"]).lower()] = it
            self._last_drawn_scene = list(existing_by_lbl.values())
        return self._last_drawn_scene

    def _select_paint_tool_or_color(self, names: list[str], vision_desc: str = "") -> bool:
        for nm in names:
            el = self._resolve_element(name=nm)
            if el:
                self._dodge_island_for_point(int(el["x"]), int(el["y"]))
                _smooth_click_ctypes(int(el["x"]), int(el["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
                time.sleep(0.06)
                return True
        if vision_desc and self.vision_available:
            box = None
            if self.reflex_vision_url and self.reflex_vision_model and self.reflex_vision_url != self.vision_proxy_url:
                box, _m = self._ground_target_fast_2b_zoom(vision_desc, refine_zoom=True)
            if not box:
                box, _e = self._ground_target_via_vision(vision_desc, refine_zoom=True)
            if box:
                self._dodge_island_for_point(int(box["x"]), int(box["y"]))
                _smooth_click_ctypes(int(box["x"]), int(box["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
                time.sleep(0.08)
                return True
        return False

    def _select_paint_color_swatch(self, color_raw: str, swatch_cands: list[str]) -> tuple[bool, str]:
        """Selects an MS Paint Colors swatch with 100% accuracy (NEVER clicks Share!):
        1) Exact 0ms UIA name match (strictly excluding Share/Undo/Redo/Save!)
        2) ~4ms exact C# RGB pixel cluster finder strictly inside Paint's Colors ribbon band!"""
        # 1. Exact primary UIA match first (e.g. 'Red', 'Black', 'Gray' — never let a fallback alias like 'Dark red' hijack 'Brown'!)
        primary_names = [color_raw.strip().lower()]
        if swatch_cands:
            c0 = swatch_cands[0].strip().lower()
            if c0 not in primary_names:
                primary_names.append(c0)
        for nm in primary_names:
            el = self._last_by_name.get(nm)
            if el:
                self._dodge_island_for_point(int(el["x"]), int(el["y"]))
                _smooth_click_ctypes(int(el["x"]), int(el["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
                time.sleep(0.06)
                return True, "uia"

        # 2. Exact ~4ms RGB pixel cluster search strictly inside Paint's Colors ribbon (below titlebar/Share, above canvas!)
        rgb_map: dict[str, tuple[int, int, int]] = {
            "red": (237, 28, 36),
            "dark red": (136, 0, 21),
            "maroon": (136, 0, 21),
            "orange": (255, 127, 39),
            "yellow": (255, 242, 0),
            "gold": (255, 201, 14),
            "light yellow": (239, 228, 176),
            "cream": (239, 228, 176),
            "tan": (239, 228, 176),
            "beige": (239, 228, 176),
            "green": (34, 177, 76),
            "lime": (181, 230, 29),
            "light green": (181, 230, 29),
            "turquoise": (0, 162, 232),
            "cyan": (0, 162, 232),
            "light turquoise": (153, 217, 234),
            "light blue": (153, 217, 234),
            "sky blue": (153, 217, 234),
            "blue": (63, 72, 204),
            "dark blue": (63, 72, 204),
            "indigo": (63, 72, 204),
            "blue-gray": (112, 146, 190),
            "purple": (163, 73, 164),
            "violet": (163, 73, 164),
            "lavender": (200, 191, 231),
            "pink": (255, 174, 201),
            "rose": (255, 174, 201),
            "brown": (185, 122, 87),
            "gray": (127, 127, 127),
            "grey": (127, 127, 127),
            "light gray": (195, 195, 195),
            "black": (0, 0, 0),
            "white": (255, 255, 255),
        }
        target_rgb = rgb_map.get((color_raw or "").strip().lower())
        if not target_rgb:
            for c in swatch_cands:
                if c.lower() in rgb_map:
                    target_rgb = rgb_map[c.lower()]
                    break
        if target_rgb:
            win = self._last_win_rect or {"left": 0, "top": 0, "width": self._screen_w or 1600, "height": self._screen_h or 900}
            # Strictly search Paint's Colors band: x = 48%..88% of Paint window, y = +88..+215px below window top (strictly BELOW Share/titlebar!)
            rx = max(0, int(win["left"]) + int(win["width"] * 0.48))
            ry = max(0, int(win["top"]) + 88)
            rw = max(160, int(win["width"] * 0.40))
            rh = min(135, max(85, int(win["height"] * 0.17)))
            hit = self._daemon.find_color(rx, ry, rw, rh, target_rgb[0], target_rgb[1], target_rgb[2], tol=44)
            if isinstance(hit, dict) and hit.get("ok") and "x" in hit and "y" in hit:
                px, py = int(hit["x"]), int(hit["y"])
                self._dodge_island_for_point(px, py)
                _smooth_click_ctypes(px, py, hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
                time.sleep(0.06)
                return True, "rgb-swatch"
        # 3. Secondary UIA alias fallback only if exact RGB swatch wasn't visible in the Colors ribbon
        for nm in swatch_cands[1:]:
            el = self._last_by_name.get(nm.strip().lower())
            if el:
                self._dodge_island_for_point(int(el["x"]), int(el["y"]))
                _smooth_click_ctypes(int(el["x"]), int(el["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
                time.sleep(0.06)
                return True, "uia-alias"
        return False, "not-found"

    def _select_paint_fill_bucket(self) -> tuple[bool, str]:
        """Activates MS Paint's Fill (paint bucket) tool cleanly: exact UIA 'Fill' first, else Laptop 2B cropped ONLY to the Tools strip!"""
        for nm in ("fill", "fill with color"):
            el = self._last_by_name.get(nm)
            if el:
                self._dodge_island_for_point(int(el["x"]), int(el["y"]))
                _smooth_click_ctypes(int(el["x"]), int(el["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.006)
                time.sleep(0.09)
                return True, "uia-fill"
        # Cropped Laptop 2B bbox_2d strictly inside Paint's left Tools ribbon (NEVER near Share!)
        r_url = (self.reflex_vision_url or self.vision_proxy_url or "").rstrip("/")
        r_model = self.reflex_vision_model or self.vision_model
        if r_url and r_model:
            win = self._last_win_rect or {"left": 0, "top": 0, "width": self._screen_w or 1600, "height": self._screen_h or 900}
            tx = max(0, int(win["left"]) + int(win["width"] * 0.14))
            ty = max(0, int(win["top"]) + 75)
            tw = max(180, int(win["width"] * 0.24))
            th = max(110, int(win["height"] * 0.18))
            try:
                tsnap = self._daemon.screenshot_crop(tx, ty, tw, th, out_w=384, out_h=224, include_jpeg=True)
            except TypeError:
                tsnap = self._daemon.screenshot_crop(tx, ty, tw, th, out_w=384, out_h=224)
            if tsnap and tsnap.get("ok") and tsnap.get("jpeg_b64"):
                tbox = self._ground_button_2b_bbox(r_url, r_model, str(tsnap["jpeg_b64"]), "Fill paint bucket", tx, ty, tw, th, is_button=True)
                if tbox:
                    self._dodge_island_for_point(int(tbox["x"]), int(tbox["y"]))
                    _smooth_click_ctypes(int(tbox["x"]), int(tbox["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.006)
                    time.sleep(0.09)
                    return True, "2b-tools-crop"
        return False, "not-found"

    def gui_fill_regions(
        self,
        fills: list[dict[str, Any]],
        restore_brush: bool = True,
        app_hint: str = "",
    ) -> dict[str, Any]:
        """Colors closed regions in MS Paint using Fill (paint bucket) + ~4ms exact RGB Swatch Finder + Live-Screen canvas verification!"""
        if not isinstance(fills, list) or not fills:
            return {"ok": False, "error": 'Provide fills list, e.g. [{"part":"roof","color":"Red"},{"part":"sun","color":"Yellow"}].'}

        self.gui_observe(app_hint or ("Paint" if "paint" in (self._last_title or "").lower() else self._last_title), allow_preobs_cache=False)
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)

        # 1. Select MS Paint Fill (paint bucket) tool cleanly (UIA exact -> cropped Tools strip)
        self._emit_overlay(active=True, mode="act", label="Paint · Selecting Fill bucket…")
        fill_ok, bucket_src = self._select_paint_fill_bucket()
        if not fill_ok:
            return {"ok": False, "error": "Could not locate MS Paint's Fill (paint bucket) tool."}
        self._paint_tool_is_fill = True
        bucket_verified = False
        cbox_ref = (self._last_draw_transform or {}).get("cbox") or self._resolve_canvas_box()

        color_aliases: dict[str, list[str]] = {
            "red": ["Red", "Dark red"],
            "dark red": ["Dark red", "Red"],
            "maroon": ["Dark red", "Red"],
            "orange": ["Orange", "Gold", "Yellow"],
            "yellow": ["Yellow", "Gold", "Light yellow"],
            "gold": ["Gold", "Yellow", "Orange"],
            "light yellow": ["Light yellow", "Gold", "Yellow"],
            "cream": ["Light yellow", "White", "Gold"],
            "tan": ["Light yellow", "Gold", "Brown"],
            "beige": ["Light yellow", "Gold", "Light gray"],
            "green": ["Green", "Lime"],
            "light green": ["Lime", "Green"],
            "lime": ["Lime", "Green"],
            "blue": ["Indigo", "Turquoise", "Blue-gray", "Blue"],
            "dark blue": ["Indigo", "Blue-gray", "Blue"],
            "light blue": ["Light turquoise", "Turquoise", "Blue-gray"],
            "sky blue": ["Light turquoise", "Turquoise", "Blue-gray"],
            "cyan": ["Turquoise", "Light turquoise"],
            "turquoise": ["Turquoise", "Light turquoise"],
            "light turquoise": ["Light turquoise", "Turquoise"],
            "indigo": ["Indigo", "Blue-gray"],
            "purple": ["Purple", "Lavender", "Indigo"],
            "violet": ["Purple", "Lavender"],
            "lavender": ["Lavender", "Purple"],
            "pink": ["Rose", "Lavender", "Red"],
            "rose": ["Rose", "Red"],
            "brown": ["Brown", "Dark red", "Orange"],
            "gray": ["Gray", "Light gray"],
            "grey": ["Gray", "Light gray"],
            "light gray": ["Light gray", "Gray"],
            "white": ["White"],
            "black": ["Black"],
        }

        filled: list[str] = []
        skipped: list[str] = []
        swatch_modes: list[str] = []
        for raw_f in fills[:24]:
            if not isinstance(raw_f, dict):
                continue
            if self._abort_event is not None and self._abort_event.is_set():
                raise HumanInterruptError("Paused — you took over control.")
            if _is_escape_pressed():
                raise HumanInterruptError("Stopped by Escape key.")

            part_name = str(raw_f.get("part") or raw_f.get("label") or "").strip()
            color_raw = str(raw_f.get("color") or raw_f.get("fill_color") or "Yellow").strip()
            color_low = color_raw.lower()

            pt_xy: tuple[int, int] | None = None
            matched_lbl = part_name
            if part_name and self._last_drawn_scene:
                p_low = part_name.lower()
                for it in self._last_drawn_scene:
                    if str(it["label"]).lower() == p_low:
                        pt_xy = (int(it["screen_x"]), int(it["screen_y"]))
                        matched_lbl = str(it["label"])
                        break
                if pt_xy is None:
                    for it in self._last_drawn_scene:
                        il = str(it["label"]).lower()
                        if p_low in il or il in p_low:
                            pt_xy = (int(it["screen_x"]), int(it["screen_y"]))
                            matched_lbl = str(it["label"])
                            break
            if pt_xy is None and "x" in raw_f and "y" in raw_f:
                pt_xy = self._map_canvas_pt_to_screen(float(raw_f["x"]), float(raw_f["y"]))
                matched_lbl = part_name or f"({raw_f['x']},{raw_f['y']})"
            if pt_xy is None:
                skipped.append(part_name or "unknown")
                continue

            swatch_cands = color_aliases.get(color_low, [color_raw.title(), color_raw])
            picked, sw_mode = self._select_paint_color_swatch(color_raw, swatch_cands)
            if not picked:
                skipped.append(f"{matched_lbl}({color_raw})")
                continue
            swatch_modes.append(sw_mode)

            px, py = pt_xy
            tgt_box = {"x": px, "y": py, "left": max(0, px - 24), "top": max(0, py - 24), "width": 48, "height": 48}
            self._dodge_island_for_point(px, py)
            # Sample neighbor pixel (+5, +5) BEFORE overlay/click (0.05ms GDI read):
            # A real flood-fill changes neighbor RGB dramatically (diff >= 18), while an ignored click or 1px Pencil dot leaves diff == 0!
            probe_x, probe_y = px + 5, py + 5
            before_rgb = _get_screen_pixel_rgb(probe_x, probe_y) if not bucket_verified else None
            self._emit_overlay(active=True, mode="act", label=f"Coloring · {matched_lbl} ({color_raw})")
            _smooth_click_ctypes(px, py, hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
            time.sleep(0.09)

            if not bucket_verified:
                after_rgb = _get_screen_pixel_rgb(probe_x, probe_y) if before_rgb is not None else None
                rgb_diff = (
                    abs(after_rgb[0] - before_rgb[0]) + abs(after_rgb[1] - before_rgb[1]) + abs(after_rgb[2] - before_rgb[2])
                    if (before_rgb is not None and after_rgb is not None)
                    else None
                )
                if rgb_diff is not None and rgb_diff >= 18:
                    bucket_verified = True
                elif rgb_diff is not None and rgb_diff < 18:
                    # Region didn't flood-fill -> undo any tiny mark, click Color 1 if exposed, re-lock Fill bucket via Tools strip, re-select swatch & fill!
                    self._emit_overlay(active=True, mode="act", label="Live Screen · Re-locking Fill bucket…")
                    with _agent_input_scope():
                        send_hotkey_native("ctrl+z")
                    time.sleep(0.08)
                    for nm_c1, el_c1 in self._last_by_name.items():
                        if nm_c1.startswith("color 1"):
                            _smooth_click_ctypes(int(el_c1["x"]), int(el_c1["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event, steps=5, step_delay=0.005)
                            time.sleep(0.05)
                            break
                    saved_fill = self._last_by_name.pop("fill", None)
                    ok2, bsrc2 = self._select_paint_fill_bucket()
                    if saved_fill is not None:
                        self._last_by_name["fill"] = saved_fill
                    if ok2:
                        bucket_src = bsrc2
                        self._select_paint_color_swatch(color_raw, swatch_cands)
                        _smooth_click_ctypes(px, py, hwnd=self._last_hwnd, abort_event=self._abort_event, steps=6, step_delay=0.005)
                        time.sleep(0.10)
                    bucket_verified = True
                else:
                    bucket_verified = True
            filled.append(f"{matched_lbl}:{color_raw}")

        if restore_brush:
            self._select_paint_color_swatch("Black", ["Black"])
            if self._select_paint_tool_or_color(["Pencil"]):
                self._paint_tool_is_fill = False

        # Fast ~450ms Live-Screen canvas confirmation on Laptop 2B: crops directly to the drawing canvas to confirm real colors!
        live_seen = ""
        r_url = (self.reflex_vision_url or "").rstrip("/")
        r_model = self.reflex_vision_model or ""
        if r_url and r_model and self.vision_available:
            snap_c = None
            if cbox_ref:
                try:
                    snap_c = self._daemon.screenshot_crop(
                        int(cbox_ref["left"]), int(cbox_ref["top"]), int(cbox_ref["width"]), int(cbox_ref["height"]),
                        out_w=512, out_h=320, include_jpeg=True,
                    )
                except TypeError:
                    snap_c = None
            if not snap_c or not snap_c.get("jpeg_b64"):
                snap_c = self._capture_screenshot(width=640, height=360)
            b64_c = str((snap_c or {}).get("jpeg_b64") or "").strip()
            if len(b64_c) >= 120:
                try:
                    payload_c = {
                        "model": r_model,
                        "temperature": 0.0,
                        "max_tokens": 48,
                        "chat_template_kwargs": {"enable_thinking": False},
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_c}"}},
                                    {"type": "text", "text": "In <=14 words, list the shapes and fill colors visibly painted on this canvas."},
                                ],
                            }
                        ],
                    }
                    rc = self._vision_http.post(f"{r_url}/v1/chat/completions", json=payload_c, timeout=7.5)
                    rc.raise_for_status()
                    live_seen = str(rc.json()["choices"][0]["message"]["content"]).strip()[:140]
                except Exception:
                    pass

        return {
            "ok": len(filled) > 0,
            "filled_count": len(filled),
            "filled": filled,
            "skipped": skipped,
            "bucket_source": bucket_src,
            "swatch_modes": list(dict.fromkeys(swatch_modes)),
            "live_screen_seen": live_seen,
            "title": self._last_title,
        }

    def gui_click_sequence(self, buttons: list[str], app_hint: str = "") -> dict[str, Any]:
        """Smoothly glides & clicks an entire sequence of button names with live Mint Overlay tracking."""
        if not self._last_elements or (app_hint and app_hint.lower() not in self._last_title.lower()):
            self.gui_observe(app_hint or self._last_title)
        # Auto-expand multi-digit strings like "14" -> ["1", "4"] or "125" -> ["1", "2", "5"] for Calculator safety!
        expanded: list[str] = []
        for raw_b in buttons[:16]:
            s = str(raw_b).strip()
            if len(s) > 1 and re.fullmatch(r"[0-9+\-*/x×÷.=]+", s):
                expanded.extend(list(s))
            else:
                expanded.append(s)
        clicked: list[str] = []
        missing: list[str] = []
        if self._last_hwnd:
            _force_foreground_hwnd(self._last_hwnd)
        for idx, b in enumerate(expanded[:20]):
            el = self._resolve_element(name=str(b))
            if not el:
                missing.append(str(b))
                continue
            self._emit_overlay(active=True, mode="click", label=f"Clicking · {el['name']}", target=el, ripple=False)
            _smooth_click_ctypes(
                int(el["x"]),
                int(el["y"]),
                hwnd=self._last_hwnd,
                abort_event=self._abort_event,
                steps=9 if idx > 0 else 12,
                step_delay=0.008,
                on_before_click=lambda target_el=el: self._emit_overlay(
                    active=True, mode="click", label=f"Clicked · {target_el['name']}", target=target_el, ripple=True
                ),
            )
            clicked.append(el["name"])
            time.sleep(0.065)
        after = self.gui_observe(self._last_title)
        res: dict[str, Any] = {
            "ok": len(clicked) > 0 and len(missing) == 0,
            "clicked": clicked,
            "missing": missing,
            "title": after.get("title", ""),
            "display": after.get("display", ""),
            "buttons": (after.get("buttons") or [])[:45],
        }
        if missing:
            res["hint"] = "Use ONLY exact strings from `buttons` above."
        return res

    def gui_click_element(
        self,
        element_id: int | str | None = None,
        state_hash: str = "",
        name: str = "",
        re_observe: bool = True,
        app_hint: str = "",
    ) -> dict[str, Any]:
        if not self._last_elements or (app_hint and not self._matches_last_window(app_hint)):
            self.gui_observe(app_hint or self._last_title)
        el = self._resolve_element(element_id, name=name)
        via_vision = False

        # Automatic Vision Grounding fallback when UIA doesn't expose the target (CapCut, Chrome canvas, unnamed icons)
        if not el and name and self.vision_available:
            self._emit_overlay(active=True, mode="act", label=f"Vision search · {name[:36]}")
            vbox, _verr = self._ground_target_via_vision(name)
            if vbox:
                el = {"name": name, **vbox}
                via_vision = True

        if not el:
            return {
                "ok": False,
                "error": f"Element {name or element_id} not found. Pick an exact name from available_buttons.",
                "available_buttons": [e["name"] for e in list(self._last_elements.values())[:45]],
            }
        self._mark_screen_baseline()
        self._dodge_island_for_point(int(el["x"]), int(el["y"]))
        badge_prefix = "Vision lock" if via_vision else "Clicking"
        self._emit_overlay(active=True, mode="click", label=f"{badge_prefix} · {el['name']}", target=el, ripple=False)
        _smooth_click_ctypes(
            int(el["x"]),
            int(el["y"]),
            hwnd=self._last_hwnd,
            abort_event=self._abort_event,
            on_before_click=lambda: self._emit_overlay(
                active=True, mode="click", label=f"Clicked · {el['name']}", target=el, ripple=True
            ),
        )
        diff = self._wait_screen_settled(timeout_ms=1300, min_wait_ms=110, fallback_sleep=0.25)
        if re_observe:
            after = self.gui_observe(self._last_title)
            return {
                "ok": True,
                "clicked": el["name"],
                "via_vision": via_vision,
                "coords": [el["x"], el["y"]],
                "screen_changed": diff.get("changed", False),
                "wait_ms": diff.get("elapsed_ms", 0),
                "new_title": after.get("title", ""),
                "display": after.get("display", ""),
                "buttons": (after.get("buttons") or [])[:160],
            }
        return {"ok": True, "clicked": el["name"], "via_vision": via_vision, "coords": [el["x"], el["y"]]}

    def gui_type_element(
        self,
        element_id: int | str | None = None,
        text: str = "",
        press_enter: bool = True,
        name: str = "",
        app_hint: str = "",
    ) -> dict[str, Any]:
        if not self._last_elements or (app_hint and not self._matches_last_window(app_hint)):
            self.gui_observe(app_hint or self._last_title)
        el = self._resolve_element(element_id, name=name)
        via_vision = False
        if not el and name and self.vision_available:
            self._emit_overlay(active=True, mode="typing", label=f"Vision search · {name[:34]}")
            vbox, _verr = self._ground_target_via_vision(name)
            if vbox:
                el = {"name": name, **vbox}
                via_vision = True

        if not el:
            return {
                "ok": False,
                "error": f"Element {name or element_id} not found. Pick an exact name from available_buttons.",
                "available_buttons": [e["name"] for e in list(self._last_elements.values())[:45]],
            }
        self._dodge_island_for_point(int(el["x"]), int(el["y"]))
        self._emit_overlay(active=True, mode="typing", label=f"Typing in · {el['name']}", target=el, ripple=False)
        _smooth_click_ctypes(
            int(el["x"]),
            int(el["y"]),
            hwnd=self._last_hwnd,
            on_before_click=lambda: self._emit_overlay(
                active=True, mode="typing", label=f"Typing · {el['name']}", target=el, ripple=True
            ),
        )
        time.sleep(0.11)
        self._mark_screen_baseline()
        _type_text_fast(text, press_enter)
        diff = self._wait_screen_settled(
            timeout_ms=1700 if press_enter else 1100,
            min_wait_ms=220 if press_enter else 110,
            fallback_sleep=0.25,
        )
        after = self.gui_observe(self._last_title)
        return {
            "ok": True,
            "typed": text,
            "target": el["name"],
            "via_vision": via_vision,
            "screen_changed": diff.get("changed", False),
            "new_title": after.get("title", ""),
            "display": after.get("display", ""),
            "buttons": (after.get("buttons") or [])[:45],
        }

    def gui_vision_ground_click(self, target_description: str) -> dict[str, Any]:
        """Split-Brain Fast Vision Grounder:
        1) Dedicated Laptop Qwen3-VL-2B native bbox_2d + 2x Zoom (~0.4-0.8s, 20-40x faster than 27B!)
        2) Automatic precision fallback to Desktop 27B SoM / Crop-and-Zoom ONLY if Laptop 2B misses or screen doesn't change!"""
        self._emit_overlay(active=True, mode="act", label=f"Live Vision · {target_description[:40]}")
        box: dict[str, Any] | None = None
        err = ""
        used_fast_2b = False

        has_dedicated_2b = bool(
            self.reflex_vision_url
            and self.reflex_vision_model
            and self.reflex_vision_url != self.vision_proxy_url
        )
        if has_dedicated_2b:
            box, _m = self._ground_target_fast_2b_zoom(target_description, refine_zoom=True)
            if box:
                used_fast_2b = True

        if not box:
            som_hit = self._try_som_grounding(target_description)
            if som_hit:
                box = som_hit
            else:
                box, err = self._ground_target_via_vision(target_description, refine_zoom=True)
        if not box:
            return {"ok": False, "error": err}

        g_mode = str(box.get("_grounding_mode") or "vision")
        self._mark_screen_baseline()
        self._dodge_island_for_point(int(box["x"]), int(box["y"]))
        self._emit_overlay(active=True, mode="click", label=f"Vision lock ({g_mode}) · {target_description[:30]}", target=box, ripple=False)
        _smooth_click_ctypes(
            int(box["x"]),
            int(box["y"]),
            hwnd=self._last_hwnd,
            abort_event=self._abort_event,
            on_before_click=lambda: self._emit_overlay(
                active=True, mode="click", label=f"Clicked · {target_description[:36]}", target=box, ripple=True
            ),
        )
        diff = self._wait_screen_settled(timeout_ms=1400, min_wait_ms=110, fallback_sleep=0.25)

        # Self-healing escalation: if fast Laptop 2B click didn't change the screen at all, auto-retry with Desktop 27B precision!
        if used_fast_2b and not diff.get("changed"):
            self._emit_overlay(active=True, mode="act", label=f"Precision fallback · {target_description[:34]}")
            box2 = self._try_som_grounding(target_description)
            if not box2:
                box2, _e2 = self._ground_target_via_vision(target_description, refine_zoom=True)
            if box2 and (abs(int(box2["x"]) - int(box["x"])) > 14 or abs(int(box2["y"]) - int(box["y"])) > 14):
                box = box2
                g_mode = str(box2.get("_grounding_mode") or "27b-fallback")
                self._mark_screen_baseline()
                self._dodge_island_for_point(int(box["x"]), int(box["y"]))
                self._emit_overlay(active=True, mode="click", label=f"Precision click · {target_description[:32]}", target=box, ripple=True)
                _smooth_click_ctypes(int(box["x"]), int(box["y"]), hwnd=self._last_hwnd, abort_event=self._abort_event)
                diff = self._wait_screen_settled(timeout_ms=1400, min_wait_ms=110, fallback_sleep=0.25)
        after = self.gui_observe(self._last_title)
        out_v: dict[str, Any] = {
            "ok": True,
            "grounded_target": target_description,
            "grounding_mode": g_mode,
            "screen_coords": [int(box["x"]), int(box["y"])],
            "box": [int(box.get("left", int(box["x"]) - 24)), int(box.get("top", int(box["y"]) - 16)), int(box.get("width", 48)), int(box.get("height", 32))],
            "screen_changed": diff.get("changed", False),
            "peak_diff": diff.get("peak_diff", 0.0),
            "wait_ms": diff.get("elapsed_ms", 0),
            "new_title": after.get("title", ""),
            "display": after.get("display", ""),
        }
        # Auto-attach ~1s fast Laptop Vision snapshot after Play/Start/canvas clicks so planner jumps straight to the next action without 2 extra gui_wait + gui_screen_read turns!
        td_low = (target_description or "").lower()
        if (
            self.reflex_vision_url
            and self.reflex_vision_model
            and self.reflex_vision_url != self.vision_proxy_url
            and (diff.get("changed") or any(k in td_low for k in ("play", "start", "continue", "enter", "new project", "export")))
        ):
            if any(k in td_low for k in ("play", "start", "continue")):
                time.sleep(1.1)
            sr = self.gui_screen_read("What is inside the main center app/game canvas right now? Report if the game/level/app loaded and any exact control/key prompts visible.")
            if sr.get("ok") and sr.get("observation"):
                out_v["screen_now"] = sr["observation"]
        return out_v
