"""
Cross-platform Smart-Idle Detector & Auto-Boost Policy Engine.

Automatically keeps compute usage at a whisper-quiet Eco cap (e.g. 20%) while a person
is using their mouse/keyboard, and ramps to 100% Max Earning when the device goes idle
(with automatic battery-drain protection on unplugged laptops/phones).
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


def probe_user_idle_seconds() -> float:
    """Returns seconds since last physical mouse/keyboard input (or system idle proxy on headless Linux)."""
    if os.name == "nt":
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("dwTime", ctypes.c_uint),
            ]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):  # type: ignore[attr-defined]
            tick_now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF  # type: ignore[attr-defined]
            elapsed_ms = (tick_now - (lii.dwTime & 0xFFFFFFFF)) & 0xFFFFFFFF
            return round(elapsed_ms / 1000.0, 2)
        return 0.0

    # Linux X11 desktop check via xprintidle if installed
    xprint = shutil.which("xprintidle")
    if xprint and os.environ.get("DISPLAY"):
        try:
            out = subprocess.check_output([xprint], text=True, timeout=1.0).strip()
            if out.isdigit():
                return round(int(out) / 1000.0, 2)
        except Exception:
            pass

    # Headless Linux / Ubuntu Server (e.g. Chromebox CN60): treat low 1-min load average as idle
    loadavg_path = Path("/proc/loadavg")
    if loadavg_path.exists():
        try:
            load1 = float(loadavg_path.read_text(encoding="utf-8").split()[0])
            cores = max(1, os.cpu_count() or 2)
            return 600.0 if (load1 / cores) < 0.35 else 5.0
        except Exception:
            pass
    return 0.0


def evaluate_smart_idle_target(
    mode: str = "smart_idle",
    idle_seconds: float = 0.0,
    on_ac_power: bool = True,
    battery_pct: int | None = None,
    idle_threshold_sec: float = 180.0,
    eco_pct: int = 20,
    boost_pct: int = 100,
) -> dict[str, Any]:
    """
    Determines the optimal compute power cap (%) and human-readable state.
    Modes: 'smart_idle', 'always_eco', 'always_turbo', 'paused'.
    """
    if mode == "paused":
        return {"state": "paused", "active": False, "target_pct": 10, "reason": "user_paused"}

    # Critical low-battery guard (< 25% while unplugged)
    if not on_ac_power and battery_pct is not None and battery_pct < 25:
        return {
            "state": "battery_saver_paused",
            "active": False,
            "target_pct": 10,
            "reason": f"low_battery_{battery_pct}pct",
        }

    if mode == "always_eco":
        return {"state": "always_eco", "active": True, "target_pct": eco_pct, "reason": "manual_eco"}

    if mode == "always_turbo":
        cap = boost_pct if on_ac_power else min(boost_pct, 60)
        return {"state": "always_turbo", "active": True, "target_pct": cap, "reason": "manual_turbo"}

    # Default: 'smart_idle'
    if idle_seconds >= idle_threshold_sec:
        cap = boost_pct if on_ac_power else min(boost_pct, 50)
        return {
            "state": "idle_boost",
            "active": True,
            "target_pct": cap,
            "reason": f"idle_{int(idle_seconds)}s_gte_{int(idle_threshold_sec)}s",
        }

    return {
        "state": "active_eco",
        "active": True,
        "target_pct": eco_pct,
        "reason": f"user_active_idle_{round(idle_seconds, 1)}s",
    }
