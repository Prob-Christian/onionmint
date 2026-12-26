#!/usr/bin/env python3
"""
Non-Admin Windows Gaming / Fullscreen-3D Auto-Pause Detector for OnionMint Workers.

Detects active fullscreen games via Win32 user-mode APIs (`SHQueryUserNotificationState`
+ `GetForegroundWindow` / `GetMonitorInfoW` + `QueryFullProcessImageNameW` with
`PROCESS_QUERY_LIMITED_INFORMATION = 0x1000` so elevated/anti-cheat games never fail
with Access Denied), excludes desktop/browser/IDE/media applications, and applies
asymmetric hysteresis (instant pause on 1-2 detections, 15s continuous cooldown before
resuming compute). Gracefully no-ops on non-Windows hosts unless an injected probe
callable is supplied for cross-platform testing.
"""

from __future__ import annotations

import asyncio
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import time
from typing import Any, Awaitable, Callable

QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_QUIET_TIME = 6
QUNS_APP = 7

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MONITOR_DEFAULTTONEAREST = 2

DEFAULT_GAMER_POLL_INTERVAL_SEC = 2.0
DEFAULT_GAMER_RESUME_COOLDOWN_SEC = 15.0

EXCLUDED_PROCESS_NAMES: frozenset[str] = frozenset({
    "explorer",
    "dwm",
    "shellexperiencehost",
    "startmenuexperiencehost",
    "searchhost",
    "searchui",
    "lockapp",
    "applicationframehost",
    "systemsettings",
    "textinputhost",
    "taskmgr",
    "chrome",
    "msedge",
    "firefox",
    "brave",
    "opera",
    "vivaldi",
    "arc",
    "code",
    "cursor",
    "windsurf",
    "devenv",
    "pycharm64",
    "idea64",
    "sublime_text",
    "notepad",
    "notepad++",
    "windowsterminal",
    "powershell",
    "pwsh",
    "cmd",
    "conhost",
    "onionminttray",
    "ergogridtray",
    "vlc",
    "mpv",
    "mpc-hc64",
    "potplayermini64",
    "spotify",
    "discord",
    "slack",
    "teams",
    "obs64",
    "python",
    "pythonw",
})


def normalize_process_stem(process_name: str) -> str:
    raw = str(process_name or "").strip()
    if not raw:
        return ""
    name = Path(raw.replace("\\", "/")).name.lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def is_excluded_process(process_name: str) -> bool:
    stem = normalize_process_stem(process_name)
    return bool(stem and stem in EXCLUDED_PROCESS_NAMES)


def query_user_notification_state() -> int:
    """
    Calls `shell32.SHQueryUserNotificationState` on Windows (non-admin safe).
    Returns `0` on non-Windows or failure.
    """
    if os.name != "nt":
        return 0
    try:
        state = ctypes.c_int(0)
        hr = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))  # type: ignore[attr-defined]
        return int(state.value) if int(hr) == 0 else 0
    except Exception:
        return 0


def get_foreground_window_info() -> dict[str, Any]:
    """
    Inspects the active foreground window rect vs its monitor rect and resolves the
    owning executable name via `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`.
    """
    if os.name != "nt":
        return {
            "hwnd": 0,
            "pid": 0,
            "process_name": "",
            "fullscreen": False,
            "window_rect": None,
            "monitor_rect": None,
        }

    from ctypes import wintypes

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    hwnd = int(user32.GetForegroundWindow() or 0)
    if hwnd == 0:
        return {
            "hwnd": 0,
            "pid": 0,
            "process_name": "",
            "fullscreen": False,
            "window_rect": None,
            "monitor_rect": None,
        }

    try:
        if hasattr(user32, "IsWindowVisible") and not user32.IsWindowVisible(hwnd):
            return {
                "hwnd": hwnd,
                "pid": 0,
                "process_name": "",
                "fullscreen": False,
                "window_rect": None,
                "monitor_rect": None,
            }
    except Exception:
        pass

    wrect = RECT()
    m_rect_tuple: tuple[int, int, int, int] | None = None
    w_rect_tuple: tuple[int, int, int, int] | None = None
    fullscreen = False

    if user32.GetWindowRect(hwnd, ctypes.byref(wrect)):
        w_rect_tuple = (int(wrect.left), int(wrect.top), int(wrect.right), int(wrect.bottom))
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if hmon:
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                mr = mi.rcMonitor
                m_rect_tuple = (int(mr.left), int(mr.top), int(mr.right), int(mr.bottom))
                win_w = max(0, wrect.right - wrect.left)
                win_h = max(0, wrect.bottom - wrect.top)
                mon_w = max(0, mr.right - mr.left)
                mon_h = max(0, mr.bottom - mr.top)
                if mon_w > 0 and mon_h > 0:
                    fullscreen = (win_w >= mon_w * 0.99) and (win_h >= mon_h * 0.99)

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name = ""
    if pid.value:
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if hproc:
            try:
                buf_len = 1024
                buf = ctypes.create_unicode_buffer(buf_len)
                size = wintypes.DWORD(buf_len)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                    proc_name = Path(buf.value).name
            finally:
                kernel32.CloseHandle(hproc)

    return {
        "hwnd": hwnd,
        "pid": int(pid.value or 0),
        "process_name": proc_name,
        "fullscreen": fullscreen,
        "window_rect": w_rect_tuple,
        "monitor_rect": m_rect_tuple,
    }


def _rect_covers_monitor(window_rect: Any, monitor_rect: Any) -> bool:
    if not (isinstance(window_rect, (list, tuple)) and len(window_rect) == 4):
        return False
    if not (isinstance(monitor_rect, (list, tuple)) and len(monitor_rect) == 4):
        return False
    wl, wt, wr, wb = (float(x) for x in window_rect)
    ml, mt, mr, mb = (float(x) for x in monitor_rect)
    win_w = max(0.0, wr - wl)
    win_h = max(0.0, wb - wt)
    mon_w = max(0.0, mr - ml)
    mon_h = max(0.0, mb - mt)
    if mon_w <= 0.0 or mon_h <= 0.0:
        return False
    return (win_w >= mon_w * 0.99) and (win_h >= mon_h * 0.99)


def detect_gaming_activity(
    probe: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Evaluates whether a fullscreen 3D / gaming application is currently active.

    Optional `probe` callable can return a dict with any of:
      `{"quns": int, "fullscreen": bool, "window_rect": (l,t,r,b),
        "monitor_rect": (l,t,r,b), "process_name": str, "gpu_3d_busy": bool}`
    for deterministic unit testing on any OS.
    """
    if probe is not None:
        raw = dict(probe() or {})
        quns = int(raw.get("quns", raw.get("notification_state", 0)) or 0)
        proc_name = str(raw.get("process_name", raw.get("foreground_process", "")) or "").strip()
        if "fullscreen" in raw and raw["fullscreen"] is not None:
            fullscreen = bool(raw["fullscreen"])
        else:
            fullscreen = _rect_covers_monitor(raw.get("window_rect"), raw.get("monitor_rect"))
        gpu_3d_busy = bool(raw.get("gpu_3d_busy", False))
    else:
        if os.name != "nt":
            return {
                "gaming_detected": False,
                "reason": "",
                "process_name": "",
                "quns": 0,
                "fullscreen": False,
                "excluded": False,
            }
        quns = query_user_notification_state()
        fg = get_foreground_window_info()
        proc_name = str(fg.get("process_name") or "").strip()
        fullscreen = bool(fg.get("fullscreen", False))
        gpu_3d_busy = False

    excluded = is_excluded_process(proc_name)
    is_d3d_fs = quns == QUNS_RUNNING_D3D_FULL_SCREEN

    gaming_detected = False
    if not excluded:
        if is_d3d_fs or fullscreen or (gpu_3d_busy and bool(proc_name)):
            gaming_detected = True

    reason = ""
    if gaming_detected:
        label = proc_name or "Fullscreen 3D"
        reason = f"{label} (Fullscreen Game)"

    return {
        "gaming_detected": gaming_detected,
        "reason": reason,
        "process_name": proc_name,
        "quns": quns,
        "fullscreen": fullscreen,
        "excluded": excluded,
    }


@dataclass
class GamerPauseTransition:
    event: str | None  # "paused" | "resumed" | None
    paused: bool
    reason: str
    process_name: str
    gaming_detected: bool


class GamerAutoPauseMonitor:
    """
    Stateful gamer auto-pause monitor with hysteresis:
      - `pause_confirm_count` consecutive positive detections (default 1 -> immediate on 2s poll)
      - `gamer_resume_cooldown_sec` (default 15.0s) continuous non-gaming before auto-resume
    """

    def __init__(
        self,
        *,
        poll_interval_sec: float = DEFAULT_GAMER_POLL_INTERVAL_SEC,
        pause_confirm_count: int = 1,
        gamer_resume_cooldown_sec: float = DEFAULT_GAMER_RESUME_COOLDOWN_SEC,
        probe: Callable[[], dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))
        self.pause_confirm_count = max(1, int(pause_confirm_count))
        self.gamer_resume_cooldown_sec = max(0.0, float(gamer_resume_cooldown_sec))
        self.probe = probe
        self.clock = clock or time.monotonic

        self.paused: bool = False
        self.pause_reason: str = ""
        self.last_process_name: str = ""
        self._positive_streak: int = 0
        self._non_gaming_since: float | None = None

    def evaluate_once(self) -> GamerPauseTransition:
        res = detect_gaming_activity(probe=self.probe)
        detected = bool(res["gaming_detected"])
        proc = str(res["process_name"] or "")
        reason = str(res["reason"] or "")

        if detected:
            self._non_gaming_since = None
            self._positive_streak += 1
            if proc:
                self.last_process_name = proc
            if not self.paused and self._positive_streak >= self.pause_confirm_count:
                self.paused = True
                self.pause_reason = reason or "Fullscreen Game"
                return GamerPauseTransition(
                    event="paused",
                    paused=True,
                    reason=self.pause_reason,
                    process_name=proc,
                    gaming_detected=True,
                )
            if self.paused and reason:
                self.pause_reason = reason
            return GamerPauseTransition(
                event=None,
                paused=self.paused,
                reason=self.pause_reason,
                process_name=proc,
                gaming_detected=True,
            )

        self._positive_streak = 0
        if self.paused:
            now = float(self.clock())
            if self._non_gaming_since is None:
                self._non_gaming_since = now
                return GamerPauseTransition(
                    event=None,
                    paused=True,
                    reason=self.pause_reason,
                    process_name=proc,
                    gaming_detected=False,
                )
            if (now - self._non_gaming_since) >= self.gamer_resume_cooldown_sec:
                self.paused = False
                self.pause_reason = ""
                self._non_gaming_since = None
                return GamerPauseTransition(
                    event="resumed",
                    paused=False,
                    reason="",
                    process_name=proc,
                    gaming_detected=False,
                )
            return GamerPauseTransition(
                event=None,
                paused=True,
                reason=self.pause_reason,
                process_name=proc,
                gaming_detected=False,
            )

        return GamerPauseTransition(
            event=None,
            paused=False,
            reason="",
            process_name=proc,
            gaming_detected=False,
        )

    async def run_loop(
        self,
        *,
        on_pause: Callable[[str], Awaitable[None]] | None = None,
        on_resume: Callable[[], Awaitable[None]] | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        ev = stop_event or asyncio.Event()
        while not ev.is_set():
            tr = self.evaluate_once()
            if tr.event == "paused" and on_pause is not None:
                await on_pause(tr.reason)
            elif tr.event == "resumed" and on_resume is not None:
                await on_resume()
            try:
                await asyncio.wait_for(ev.wait(), timeout=self.poll_interval_sec)
            except asyncio.TimeoutError:
                pass
