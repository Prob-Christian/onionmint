"""Dynamic App Playbooks + lightweight local procedural memory for OnionMint @Computer.

Injects compact, high-signal app-specific UI/hotkey knowledge ONLY when that app is active
or targeted by the user's goal, and records concise verified lessons from successful multi-step
runs into %LOCALAPPDATA%\\OnionMint\\copilot_memory.json so repeated workflows improve over time.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

# Compact high-signal playbooks (<90 tokens each) for popular everyday apps, pro editors, & games.
APP_PLAYBOOKS: dict[str, tuple[tuple[str, ...], str]] = {
    "capcut": (
        ("capcut",),
        (
            "CapCut layout & hotkeys: Media/Audio/Text panel is top-left, video preview is top-center, "
            "inspector properties are top-right, and multi-track timeline spans the bottom ~35%. "
            "Hotkeys: Space=play/pause, Ctrl+B=split clip at playhead, Delete=remove selected clip, "
            "Ctrl+Z=undo, Ctrl+E=export, Left/Right=step frame, Ctrl+Plus/Minus=zoom timeline. "
            "Use gui_vision_ground_click / gui_drag for timeline clips and playhead scrubbing."
        ),
    ),
    "minecraft": (
        ("minecraft", "javaw", "prism", "lunar"),
        (
            "Minecraft controls: Click game window to focus; W/A/S/D move via gui_hold_key, "
            "w+space=sprint-jump, Shift=crouch, E=inventory, Esc=pause menu, 1-9=hotbar slots, T=chat. "
            "Use gui_mouse_look(dx,dy) for 3D camera aim, gui_hold_click('left',900) to mine/break, "
            "gui_hold_click('right',250) to place/interact, and gui_reflex_loop for continuous live movement."
        ),
    ),
    "browser_game": (
        ("coolmath", "run 3", "run3", "poki", "crazygames", "roblox", "itch.io", "friv", "krunker"),
        (
            "Browser game playbook: Always open URLs in real Chrome via os_open_app('https://...'). "
            "If you see a pre-game ad or 'Continue in N' countdown, call gui_wait(seconds=N+2) instead of spamming clicks. "
            "Once Play/Start appears, click it with gui_vision_ground_click, click inside the game canvas to focus keyboard input, "
            "then call gui_reflex_loop(objective=..., duration_sec=10, allowed_keys=[...]) for real-time laptop Vision gameplay."
        ),
    ),
    "spotify": (
        ("spotify",),
        (
            "Spotify playbook: Top-center search input is 'What do you want to play?' (Ctrl+K also focuses search). "
            "Use gui_type_element(button_name='What do you want to play?', text=..., press_enter=True) directly — Island auto-dodges. "
            "To open an artist profile or play a result, use gui_vision_ground_click on the artist/song card. Space toggles play/pause."
        ),
    ),
    "chrome": (
        ("chrome", "msedge", "brave", "firefox"),
        (
            "Browser playbook: Ctrl+L focuses the address bar, Ctrl+T opens a new tab, Ctrl+W closes tab, F5 reloads, Ctrl+F finds text. "
            "For interactive websites or web games, open directly via os_open_app('https://...'). "
            "Use gui_vision_ground_click for web buttons/tabs not listed in UIA buttons."
        ),
    ),
    "blender": (
        ("blender",),
        (
            "Blender 3D playbook: 3D viewport is center, Outliner top-right, Properties bottom-right. "
            "Hotkeys: Shift+A=Add mesh, G=Grab/Move, R=Rotate, S=Scale, X=Delete, Tab=Edit/Object mode, "
            "Ctrl+Z=Undo, Numpad 1/3/7=Front/Right/Top views. Confirm transforms with Enter or Left-click."
        ),
    ),
    "photoshop": (
        ("photoshop", "gimp", "premiere", "davinci", "resolve", "figma"),
        (
            "Creative editor playbook: Toolbar is left edge, canvas/preview center, layers/inspector right, timeline bottom (video). "
            "Use V=Select/Move, B=Brush, T=Text, C=Crop/Cut, Ctrl+Z=Undo, Ctrl+S=Save, Space=Play/Hand. "
            "Prefer gui_vision_ground_click for unlabeled icon buttons and gui_drag for sliders/layers."
        ),
    ),
    "paint": (
        ("mspaint", "paint"),
        (
            "MS Paint playbook: Starts with Brush selected. Write a short 'plan' checking shared corners, then call ONE "
            "gui_draw_shapes(shapes=[...]) with aligned 0..1000 semantic shapes (rect, triangle, circle, ellipse, arc, line, polyline). "
            "Only pass clear_first:true when redrawing after a Vision Critic rejection."
        ),
    ),
    "vscode": (
        ("code", "visual studio code", "vscode", "cursor"),
        (
            "VS Code playbook: Ctrl+P=Quick Open file, Ctrl+Shift+P=Command Palette, Ctrl+`=Toggle terminal, "
            "Ctrl+S=Save, Ctrl+F=Find, Ctrl+Shift+F=Search workspace."
        ),
    ),
    "steam": (
        ("steam",),
        (
            "Steam playbook: Top nav has STORE, LIBRARY, COMMUNITY. Inside Library, game list is on the left sidebar and the "
            "large green PLAY / INSTALL button sits below the game banner. Use gui_vision_ground_click for custom CEF buttons."
        ),
    ),
    "discord": (
        ("discord",),
        (
            "Discord playbook: Ctrl+K opens Quick Switcher to jump to any DM or channel immediately. "
            "Message composer sits at the bottom center; use gui_vision_ground_click or click bottom input before typing."
        ),
    ),
}


def _memory_file_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".onionmint")
    d = Path(base) / "OnionMint"
    d.mkdir(parents=True, exist_ok=True)
    return d / "copilot_memory.json"


def _detect_app_keys(process_name: str = "", title: str = "", goal: str = "") -> list[str]:
    hay = f" {process_name} {title} {goal} ".lower()
    matched: list[str] = []
    for key, (triggers, _text) in APP_PLAYBOOKS.items():
        if any(tok in hay for tok in triggers):
            matched.append(key)
    # Keep browser_game ahead of generic chrome when playing a web game
    if "browser_game" in matched and "chrome" in matched:
        matched.remove("chrome")
    return matched[:2]


def _load_memory_store() -> dict[str, list[dict[str, Any]]]:
    p = _memory_file_path()
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_memory_store(store: dict[str, list[dict[str, Any]]]) -> None:
    p = _memory_file_path()
    try:
        p.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_app_playbook_and_memory(
    process_name: str = "",
    title: str = "",
    goal: str = "",
) -> str:
    """Returns a compact injected playbook + up to 3 learned local lessons for the active app/goal."""
    keys = _detect_app_keys(process_name=process_name, title=title, goal=goal)
    blocks: list[str] = []
    for k in keys:
        _trigs, guide = APP_PLAYBOOKS[k]
        blocks.append(guide)

    store = _load_memory_store()
    proc_key = re.sub(r"[^a-z0-9_]+", "", (process_name or "").lower())
    lookup_keys = list(dict.fromkeys([*keys, *([proc_key] if proc_key else [])]))
    lessons: list[str] = []
    goal_words = set(re.findall(r"[a-z0-9]{3,}", (goal or "").lower()))
    scored: list[tuple[int, float, str]] = []
    for lk in lookup_keys:
        for entry in store.get(lk, []) or []:
            txt = str(entry.get("lesson", "")).strip()
            if not txt:
                continue
            ewords = set(re.findall(r"[a-z0-9]{3,}", str(entry.get("goal", "")).lower()))
            overlap = len(goal_words & ewords)
            scored.append((overlap, float(entry.get("ts", 0)), txt))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for _ov, _ts, txt in scored[:3]:
        if txt not in lessons:
            lessons.append(txt)

    if lessons:
        blocks.append("Learned from past verified runs: " + " | ".join(lessons))

    combined = "\n".join(blocks).strip()
    return combined[:780]


def record_verified_lesson(
    *,
    process_name: str,
    title: str,
    goal: str,
    steps_log: list[dict[str, Any]],
) -> None:
    """Distills a concise 1-line procedural lesson after a verified multi-step run succeeds."""
    good_tools: list[str] = []
    for s in steps_log:
        t = str(s.get("tool", "")).strip()
        r = s.get("result") if isinstance(s.get("result"), dict) else {}
        if not t or t in ("gui_verify_screen", "gui_observe") or not r.get("ok"):
            continue
        args = s.get("args") if isinstance(s.get("args"), dict) else {}
        hint_val = ""
        for k in ("target", "button_name", "name", "target_description", "keys", "objective"):
            if args.get(k):
                hint_val = str(args[k])[:30]
                break
        good_tools.append(f"{t}({hint_val})" if hint_val else t)

    if len(good_tools) < 2:
        return

    keys = _detect_app_keys(process_name=process_name, title=title, goal=goal)
    proc_key = re.sub(r"[^a-z0-9_]+", "", (process_name or "").lower())
    app_key = keys[0] if keys else (proc_key or "general")
    if app_key in ("", "general", "explorer", "antigravity"):
        return

    chain = " -> ".join(good_tools[:5])
    lesson = f"For '{goal[:52]}': {chain}"
    store = _load_memory_store()
    bucket = list(store.get(app_key, []) or [])
    # Deduplicate by chain
    bucket = [e for e in bucket if str(e.get("chain", "")) != chain]
    bucket.append({
        "goal": goal[:80],
        "chain": chain,
        "lesson": lesson[:180],
        "ts": round(time.time(), 1),
    })
    store[app_key] = bucket[-8:]
    # Trim total buckets if needed
    if len(store) > 25:
        oldest = sorted(store.keys(), key=lambda k: (store[k][-1].get("ts", 0) if store[k] else 0))[: len(store) - 25]
        for k in oldest:
            store.pop(k, None)
    _save_memory_store(store)
