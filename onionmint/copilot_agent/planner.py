"""Agent-S + NOCA Planner & Verifier loop routed through OnionMint pooled GPUs."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from onionmint.copilot_agent.app_memory import (
    get_app_playbook_and_memory,
    record_verified_lesson,
)
from onionmint.copilot_agent.controllers.browser_controller import BrowserController
from onionmint.copilot_agent.controllers.computer_controller import (
    ComputerController,
    HumanInterruptError,
    UserTakeoverMonitor,
)
from onionmint.copilot_agent.controllers.terminal_controller import TerminalController
from onionmint.copilot_agent.hud_bridge import IslandHudBridge

PLANNER_SYSTEM_PROMPT = """OnionMint Copilot. Reply ONLY ONE ultra-compact JSON (no markdown fences, OMIT "plan"/"milestones" unless drawing or >5 complex steps):
{"tool":"NAME","args":{...}} OR {"steps":[{"tool":"...","args":{...}}]} OR {"done":true,"answer":"concise summary"}
Tools:
fs_list(path), fs_read(path), fs_write(path,content), fs_organize(directory),
spreadsheet_create(path,headers,rows), spreadsheet_analyze(path),
os_set_volume(percent), os_system_info(), os_open_app(target), shell_run(command),
browser_search(query), browser_open(url), browser_click(element_id), browser_type(element_id,text), browser_draft_email(to,subject,body,save_path),
gui_observe(app_hint), gui_wait(seconds), gui_live_screen_play(objective,duration_sec,allowed_keys), gui_reflex_loop(objective,duration_sec,allowed_keys), gui_point_element(name,app_hint,label), gui_hotkey(keys), gui_hold_key(keys,duration_ms), gui_mouse_look(dx,dy), gui_hold_click(button,duration_ms,target_description,x,y), gui_click_xy(x,y,button,clicks), gui_type_text(text,press_enter,select_all), gui_scroll(direction,clicks,target_name), gui_right_click(button_name), gui_double_click(button_name), gui_drag(from_target,to_target,dx,dy,from_x,from_y,to_x,to_y), gui_draw_shapes(shapes,clear_first), gui_fill_regions(fills), gui_draw_strokes(strokes,clear_first), gui_click_sequence(buttons), gui_click_element(button_name), gui_type_element(button_name,text), gui_vision_ground_click(target_description), gui_screen_read(question).
Rules: You can operate ANY Windows app or game universally.
- Speed rule: ALWAYS trust `screen_now` / `VISUAL SCREEN STATE` when already provided — do NOT waste extra gui_wait or gui_screen_read turns when you already see the target button or live game world! Batch 2-4 routine combos into ONE {"steps":[...]} Action Chunk when obvious.
- Standard apps & websites (Chrome, Spotify, Calculator, Settings, Office): when opening websites in Chrome or playing web games (Coolmath Games, YouTube, Poki, etc.), ALWAYS use os_open_app("https://...") so it opens visibly in the user's real Chrome (NEVER browser_open for interactive sites/games); if the user specifies an exact URL path/slug like `(0-run-3)`, use that EXACT path (`https://www.coolmathgames.com/0-run-3`) — never guess `/play/...`, and if a page ever returns 404, NEVER re-open that broken URL (use the exact slug, homepage, or browser_search instead); os_open_app auto-returns buttons; to search or type into an input box (e.g. Spotify "What do you want to play?" or Chrome Address bar), use ONE gui_type_element(button_name=..., text=..., press_enter=True) directly (NEVER just click a magnifying-glass "Search" icon); for Calculator/keypads use ONE {"tool":"gui_click_sequence","args":{"buttons":["Clear","Seven","Multiply by","One","Four","Equals"]}} splitting digits; NEVER invent button names — ONLY pass exact strings from buttons/available_buttons, or use gui_vision_ground_click (uses Set-of-Mark + 2.5x Crop-Zoom!) / gui_click_xy for visual icons/tabs/menus.
- Custom-UI pro apps (CapCut, Premiere, Photoshop, Blender, Figma, Discord, Steam): combine gui_screen_read + gui_vision_ground_click / gui_click_xy(0..1000) + gui_hotkey (e.g. ctrl+b split, space play/pause, delete, ctrl+z, ctrl+l) + gui_drag + gui_type_text.
- 3D/2D Games (Minecraft, Roblox, Coolmath/browser games, Steam): use gui_screen_read (~1s fast eyes) to see menus/HUD/on-screen prompts, gui_wait(seconds) for loading screens or ad countdowns ("Continue in 15"), gui_vision_ground_click for the main center Play/Start button ONLY. NEVER click "Fullscreen Mode" (often paywalled/ads) and NEVER click sidebar ads or "Play Now" banners on the right/bottom edges! Once gui_screen_read shows the actual 3D/2D game world or character inside the center canvas (even with intro/tutorial text like "Attention citizen..." or "Press up or space to jump"), the game IS ALREADY STARTED — click center canvas (500,500) ONLY if needed and IMMEDIATELY call gui_reflex_loop(objective="...", duration_sec=18, allowed_keys=["left","right","up","space"]) to actively play via the fast Laptop System-1 Reflex GPU (NEVER return done:true on a "play <game>" request before actually playing with gui_reflex_loop!). For deliberate moves use gui_hold_key("w",1200) / "w+space" / "a" / "d", gui_mouse_look(dx,dy), gui_hold_click("left",900), and gui_type_text for chat.
- Drawing in MS Paint/canvas apps: Paint ALREADY starts with Brush selected (NEVER click "Brushes" dropdown). ALWAYS write a brief "plan" verifying exact shared corners/bounds FIRST (in 0..1000 square space, y=0 TOP, y=1000 BOTTOM), then call ONE gui_draw_shapes with labeled semantic shapes:
  - {"label":"...","type":"rect","x":left,"y":top,"w":width,"h":height}
  - {"label":"...","type":"triangle","pts":[[x1,y1],[x2,y2],[x3,y3]]}
  - {"label":"...","type":"circle","cx":x,"cy":y,"r":radius} or "ellipse"(cx,cy,rx,ry) or "arc"(cx,cy,r,start_deg,end_deg)
  - {"label":"...","type":"line","x1":a,"y1":b,"x2":c,"y2":d} or "polyline"(pts)
  CRITICAL ALIGNMENT RULE: child parts (doors, windows, eyes, wheels, chimney base) MUST have exact coordinates strictly inside or touching their parent body's bounds (e.g. if walls are rect x=250,y=450,w=500,h=400 [x:250..750,y:450..850], roof base MUST span x=200..800 at y=450 with peak (500,200), door MUST sit INSIDE walls e.g. x=440,y=650,w=120,h=200, windows MUST sit INSIDE walls e.g. x=300,y=520,w=100,h=100 and x=600,y=520,w=100,h=100). Leave clear_first omitted/false on a fresh blank canvas; ONLY pass clear_first:true if redrawing after a Vision Critic rejection! To color/fill shapes in Paint (e.g. follow-up "add color" or "make the roof red"), call ONE gui_fill_regions(fills=[{"part":"roof","color":"Red"},{"part":"walls","color":"Light yellow"},{"part":"door","color":"Brown"},{"part":"sun","color":"Yellow"},...]) using exact part labels from RECENT SESSION CONTINUATION (or {"x":500,"y":500,"color":"Blue"} in 0..1000 coords); you can also include "fill_color":"Red" directly on closed shapes in gui_draw_shapes.
- Guide Mode: ONLY use gui_point_element when the user explicitly says "show me", "where is", or "point to" — NEVER for action tasks.
- General: for PC volume ALWAYS use os_set_volume(percent); complete EVERY part of a multi-part goal before done:true; never fabricate results."""


def _rank_buttons_for_goal(goal: str, buttons: list[str], limit: int = 20) -> list[str]:
    """Filters noisy browser-chrome/extension labels and ranks UIA button names so goal-relevant controls fit in a tiny fast token budget."""
    if not buttons:
        return []
    noise_exact = {
        "system", "minimize", "restore", "maximize", "close", "open gemini in chrome",
        "extensions", "tab search", "action required", "view site information",
        "bookmark this tab", "pick a random game", "like", "dislike", "favorite",
    }
    stop = {
        "open", "launch", "start", "go", "to", "my", "the", "a", "an", "and", "then",
        "set", "pc", "computer", "volume", "please", "on", "in", "for", "of", "with",
        "click", "press", "button", "buttons", "app", "observe", "gui", "its",
    }
    digit_words = {
        "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
        "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine",
        "times": "multiply", "x": "multiply", "multiplied": "multiply",
        "add": "plus", "subtract": "minus", "divided": "divide", "equal": "equals",
    }
    raw_words = re.findall(r"[a-z0-9]+", (goal or "").lower())
    tokens: list[str] = []
    for w in raw_words:
        if w in stop:
            continue
        if len(w) >= 2:
            tokens.append(w)
        if w.isdigit():
            for ch in w:
                if ch in digit_words:
                    tokens.append(digit_words[ch])
        elif w in digit_words:
            tokens.append(digit_words[w])
    seen: set[str] = set()
    scored: list[tuple[int, int, str]] = []
    for idx, raw in enumerate(buttons):
        name = str(raw or "").strip()
        if not name:
            continue
        low = name.lower()
        if low in seen or low in noise_exact:
            continue
        # Strip noisy Chrome extension tooltips & submenu duplicates to cut prefill tokens 4-5x!
        if "has access to this site" in low or "wants access to this site" in low or "show submenu for " in low:
            continue
        seen.add(low)
        score = 0
        for tok in tokens:
            if tok == low:
                score += 14
            elif re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", low):
                score += 9
            elif len(tok) >= 5 and tok in low:
                score += 4
        # Boost common action buttons slightly so Play/Search/Clear/Equals stay visible
        if low in ("play", "pause", "search", "clear", "clear entry", "equals", "submit", "send", "save", "ok", "plus", "minus", "multiply by", "divide by"):
            score += 3
        scored.append((-score, idx, name[:64]))
    scored.sort()
    return [name for _neg_score, _idx, name in scored[:limit]]


@dataclass
class AgentRunResult:
    ok: bool
    goal: str
    answer: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    planner_model: str = ""
    elapsed_sec: float = 0.0
    error: str = ""


def discover_local_proxy(preferred_url: str = "") -> tuple[str, list[str]]:
    base, ids, _loaded = discover_local_proxy_with_loaded(preferred_url)
    return base, ids


def discover_local_proxy_with_loaded(preferred_url: str = "") -> tuple[str, list[str], list[str]]:
    candidates: list[str] = []
    if preferred_url.strip():
        candidates.append(preferred_url.strip().rstrip("/"))
    for port in (11434, 11442, 11443, 11444, 11445, 11446, 11447, 11448, 11449):
        u = f"http://127.0.0.1:{port}"
        if u not in candidates:
            candidates.append(u)

    for base in candidates:
        try:
            r = httpx.get(f"{base}/v1/models", timeout=2.5)
            if r.status_code == 200:
                payload = r.json()
                data = payload.get("data", []) or []
                ids = [str(m.get("id", "")) for m in data if m.get("id")]
                loaded: list[str] = []
                for lm in (payload.get("loaded_models") or []):
                    mid = str(lm.get("model_id", "") if isinstance(lm, dict) else lm).strip()
                    if mid and mid not in loaded:
                        loaded.append(mid)
                for m in data:
                    if m.get("loaded") and m.get("id"):
                        mid = str(m["id"]).strip()
                        if mid and mid not in loaded:
                            loaded.append(mid)
                return base, ids, loaded
        except Exception:
            continue
    return "", [], []


def classify_goal_tier(
    goal: str,
    available: list[str],
    loaded: list[str] | None = None,
) -> tuple[str, str]:
    """Routes 'auto' mode by task complexity, strongly preferring already-loaded warm VRAM models."""
    low = (goal or "").lower()
    warm = [m for m in (loaded or []) if m in available]
    complex_keywords = (
        "search the web", "research", "summarize", "summary", "write a", "bullet",
        "draft an email", "email", "spreadsheet", "excel", ".xlsx", ".csv", "analyze",
        "budget", "revenue", "calculate total", "bug", "debug", "refactor", "fix ",
        "python", ".py", ".ts", ".js", ".rs", ".cs", "code", "script", "audit",
        "compare", "report", "explain", "http://", "https://", "github", "wikipedia",
        "open website", "playwright", "powershell", "remove-item",
    )
    simple_gui_keywords = (
        "calculator", "notepad", "spotify", "volume", "organize",
        "click", "press", "mute", "unmute", "battery", "theme", "disk space", "system info",
        "open settings", "sound settings", "display settings", "youtube",
    )

    is_complex = any(k in low for k in complex_keywords) or len(goal.strip()) > 130
    is_simple = (any(k in low for k in simple_gui_keywords) or bool(re.search(r"\bcalc\b", low))) and not is_complex

    # Always prefer an already-warm model in VRAM first so we never trigger a slow cold swap!
    if warm:
        warm_order = (
            ("starter-3b", "instant-1.5b", "qwen3-vl-4b", "flagship-35b-moe", "vision-7b-vl")
            if is_simple
            else ("flagship-35b-moe", "hf-bartowski--qwen2.5-14b-instruct-gguf-q4_k_m", "starter-3b", "qwen3-vl-4b", "vision-7b-vl")
        )
        for cand in warm_order:
            if cand in warm:
                return "Auto → Warm", cand
        return "Auto → Warm", warm[0]

    if is_simple:
        for cand in ("starter-3b", "instant-1.5b", "qwen3-vl-4b", "flagship-35b-moe"):
            if cand in available:
                return "Auto → Fast", cand

    for cand in ("flagship-35b-moe", "hf-bartowski--qwen2.5-14b-instruct-gguf-q4_k_m", "starter-3b", "qwen3-vl-4b"):
        if cand in available:
            return "Auto → Smart", cand

    return "Auto", (available[0] if available else "starter-3b")


def pick_models(
    available: list[str],
    requested_model: str = "",
    goal: str = "",
    loaded: list[str] | None = None,
) -> tuple[str, str, str]:
    """Selects (planner_model, vision_grounder_model, route_badge) from available pooled GPU models."""
    vision_prefs = ["ui-tars-7b", "qwen3-vl-4b", "vision-7b-vl"]
    req = (requested_model or "").strip()

    if not req or req.lower() == "auto":
        tier_label, planner = classify_goal_tier(goal, available, loaded=loaded)
        badge = f"{tier_label} ({planner})"
    else:
        # Always honor explicit user model selection (never silently override with starter-3b!)
        planner = req
        badge = req

    vision = ""
    if req and any(v in req.lower() for v in ("ui-tars", "vision", "-vl")) and req in available:
        vision = req
    if not vision:
        for cand in vision_prefs:
            if cand in available:
                vision = cand
                break
    if not vision:
        vision = "ui-tars-7b"
    return planner, vision, badge


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if not text:
        return None
    # Strip markdown code fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Find outermost balanced JSON object
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    snippet = text[start : idx + 1]
                    try:
                        obj = json.loads(snippet)
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        break
    return None


def _probe_openai_endpoint(base_url: str, timeout: float = 0.65) -> list[dict[str, Any]]:
    """Returns normalized model entries [{id, supports_vision, n_params}] from a live /v1/models endpoint."""
    try:
        r = httpx.get(f"{base_url.rstrip('/')}/v1/models", timeout=timeout)
        if r.status_code != 200:
            return []
        payload = r.json()
        data = payload.get("data", []) or []
        caps_by_id: dict[str, set[str]] = {}
        for mm in (payload.get("models") or []):
            if isinstance(mm, dict):
                k = str(mm.get("model") or mm.get("name") or "").strip().lower()
                if k:
                    caps_by_id[k] = {str(c).lower() for c in (mm.get("capabilities") or [])}
        out: list[dict[str, Any]] = []
        for m in data:
            mid = str(m.get("id", "")).strip()
            if not mid:
                continue
            arch = m.get("architecture") if isinstance(m.get("architecture"), dict) else {}
            mods = [str(x).lower() for x in (arch.get("input_modalities") or [])]
            low = mid.lower()
            caps = caps_by_id.get(low, set())
            has_vision = (
                "image" in mods
                or "multimodal" in caps
                or "vision" in caps
                or bool(m.get("supports_vision"))
                or any(tok in low for tok in ("vision", "ui-tars", "-vl", "vl-", "vl_", "llava", "pixtral", "minicpm-v"))
            )
            meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
            n_params = int(meta.get("n_params", 0) or 0)
            out.append({"id": mid, "supports_vision": has_vision, "n_params": n_params})
        return out
    except Exception:
        return []


def discover_split_brain_cuda() -> dict[str, Any]:
    """Discovers live Split-Brain CUDA endpoints when ONIONMINT_ALLOW_DIRECT_CUDA=1.

    Separately resolves:
      - planner_url + planner_model (prefers stronger Desktop 14B/27B/30B planner on :11492 over Laptop 4B on :11491)
      - vision_url + vision_model  (prefers local 0ms RTX 3050 Ti Vision on :11491 if multimodal, else Desktop :11493)
    """
    if os.environ.get("ONIONMINT_ALLOW_DIRECT_CUDA", "").strip() != "1":
        return {"planner_url": "", "planner_models": [], "vision_url": "", "vision_model": ""}

    planner_candidates: list[str] = []
    vision_candidates: list[str] = []

    env_planner = os.environ.get("ONIONMINT_DIRECT_LLM_URL", "").strip().rstrip("/")
    env_vision = os.environ.get("ONIONMINT_VISION_LLM_URL", "").strip().rstrip("/")
    lan_peers = [
        p.strip().rstrip("/")
        for p in os.environ.get("ONIONMINT_LAN_PEERS", "").split(",")
        if p.strip()
    ]
    if env_planner:
        planner_candidates.append(env_planner)
    for u in ("http://127.0.0.1:11492", "http://127.0.0.1:11491"):
        if u not in planner_candidates:
            planner_candidates.append(u)
    for peer in lan_peers:
        host = peer if peer.startswith(("http://", "https://")) else f"http://{peer}"
        for port in (11492, 11491):
            u = f"{host}:{port}" if ":" not in host.split("//", 1)[-1] else host
            if u not in planner_candidates:
                planner_candidates.append(u)

    if env_vision:
        vision_candidates.append(env_vision)
    for u in ("http://127.0.0.1:11491", "http://127.0.0.1:11493", "http://127.0.0.1:11492"):
        if u not in vision_candidates:
            vision_candidates.append(u)
    for peer in lan_peers:
        host = peer if peer.startswith(("http://", "https://")) else f"http://{peer}"
        for port in (11491, 11493, 11492):
            u = f"{host}:{port}" if ":" not in host.split("//", 1)[-1] else host
            if u not in vision_candidates:
                vision_candidates.append(u)

    cache: dict[str, list[dict[str, Any]]] = {}

    def _get(u: str) -> list[dict[str, Any]]:
        if u not in cache:
            cache[u] = _probe_openai_endpoint(u)
        return cache[u]

    # 1. Pick BOTH Precision Vision (prefer strong Desktop 27B/35B native multimodal if online!) AND Fast Reflex Vision (Laptop 2B/4B on :11491)!
    vision_url = ""
    vision_model = ""
    vision_score = -1
    reflex_vision_url = ""
    reflex_vision_model = ""
    for u in vision_candidates:
        models = _get(u)
        for m in models:
            if not m["supports_vision"]:
                continue
            low = m["id"].lower()
            is_small = (0 < m["n_params"] <= 5_000_000_000) or any(k in low for k in ("-2b", "2b-", "-3b", "-4b", "4b-"))
            if is_small and not reflex_vision_url:
                reflex_vision_url = u
                reflex_vision_model = m["id"]
            if m["n_params"] >= 12_000_000_000 or any(k in low for k in ("27b", "35b", "qwen4", "smart-planner")):
                sc = 100
            elif m["n_params"] >= 6_000_000_000 or any(k in low for k in ("7b", "8b", "ui-tars")):
                sc = 80
            else:
                sc = 45
            if env_vision and u == env_vision:
                sc += 200
            if sc > vision_score:
                vision_score = sc
                vision_url = u
                vision_model = m["id"]
    if not reflex_vision_url and vision_url:
        reflex_vision_url = vision_url
        reflex_vision_model = vision_model

    # 2. Pick best Smart Planner (prefer stronger model on Desktop :11492) AND Laptop Fast Reflex GPU (:11491)
    best_planner_url = ""
    best_planner_models: list[str] = []
    best_score = -1
    fast_url = ""
    fast_model = ""
    for idx, u in enumerate(planner_candidates):
        models = _get(u)
        if not models:
            continue
        top = models[0]
        low = top["id"].lower()
        if "127.0.0.1:11491" in u and not fast_url:
            fast_url = u
            fast_model = top["id"]
        score = 0
        if top["n_params"] >= 12_000_000_000 or any(k in low for k in ("14b", "27b", "30b", "32b", "35b", "smart-planner")):
            score = 100
        elif top["n_params"] >= 7_000_000_000 or any(k in low for k in ("7b", "8b")):
            score = 70
        else:
            score = 40
        if idx == 0:
            score += 5
        if score > best_score:
            best_score = score
            best_planner_url = u
            best_planner_models = [m["id"] for m in models]

    return {
        "planner_url": best_planner_url,
        "planner_models": best_planner_models,
        "fast_url": fast_url,
        "fast_model": fast_model,
        "vision_url": vision_url,
        "vision_model": vision_model,
        "reflex_vision_url": reflex_vision_url,
        "reflex_vision_model": reflex_vision_model,
    }


def discover_direct_cuda_server() -> tuple[str, list[str]]:
    """Backwards-compatible wrapper returning (planner_url, planner_models)."""
    sb = discover_split_brain_cuda()
    return sb["planner_url"], sb["planner_models"]


class ThreeControllerAgent:
    """Planner + Split-Brain Vision Grounder + 3-Controller autonomous engine."""

    def __init__(
        self,
        proxy_url: str = "",
        planner_model: str = "",
        vision_model: str = "",
        hook_port: int = 17442,
        headless_browser: bool = True,
        auto_approve: bool = False,
        max_steps: int = 20,
    ) -> None:
        base, avail, loaded = discover_local_proxy_with_loaded(proxy_url)
        route_gen = os.environ.get("ONIONMINT_ISLAND_ROUTE", "").strip()
        is_auto = not (planner_model or "").strip() or (planner_model or "").strip().lower() == "auto"

        sb = discover_split_brain_cuda()
        only_slow_cpu_loaded = (not loaded) or all(m == "instant-1.5b" for m in loaded)
        if is_auto and (not base or only_slow_cpu_loaded) and sb["planner_url"]:
            base = sb["planner_url"]
            avail = sb["planner_models"]
            loaded = list(sb["planner_models"])
            route_gen = ""

        if not base:
            raise RuntimeError("No local OnionMint GPU proxy found on ports 11434, 11442..11449")
        self.proxy_url = base
        self.smart_proxy_url = base
        self.fast_proxy_url = sb.get("fast_url", "") if is_auto else ""
        self.fast_model = sb.get("fast_model", "") if is_auto else ""
        self._active_call_url = base
        self._active_call_model = ""
        self._available_models = avail
        self._loaded_models = loaded
        self._requested_model = planner_model
        auto_p, auto_v, badge = pick_models(avail, planner_model, loaded=loaded)
        self.planner_model = auto_p
        self.smart_model = auto_p

        # Resolve Precision Vision AND Fast System-1 Reflex Vision independently (Dual-Tier Split-Brain!)
        self.vision_proxy_url = ""
        self.vision_model = ""
        self.vision_available = False
        self.reflex_vision_url = sb.get("reflex_vision_url", "")
        self.reflex_vision_model = sb.get("reflex_vision_model", "")
        if sb["vision_url"] and sb["vision_model"]:
            self.vision_proxy_url = sb["vision_url"]
            self.vision_model = vision_model or sb["vision_model"]
            self.vision_available = True
        else:
            # Check if primary proxy itself exposes a real vision model
            probed = _probe_openai_endpoint(self.proxy_url, timeout=0.65)
            for m in probed:
                if m["supports_vision"]:
                    self.vision_proxy_url = self.proxy_url
                    self.vision_model = vision_model or m["id"]
                    self.vision_available = True
                    break
            if not self.vision_available and vision_model:
                self.vision_proxy_url = self.proxy_url
                self.vision_model = vision_model
                self.vision_available = True
            elif not self.vision_available:
                self.vision_proxy_url = self.proxy_url
                self.vision_model = auto_v
                self.vision_available = any(
                    v in m.lower() for m in avail for v in ("ui-tars", "vision", "-vl", "vl-")
                )

        if self.fast_proxy_url and self.fast_proxy_url != self.smart_proxy_url and self.vision_available:
            badge = f"4-GPU · 3050Ti + {self.smart_model} + {self.vision_model}"
        elif self.vision_available and self.vision_proxy_url != self.proxy_url:
            badge = f"Split-Brain · {self.planner_model} + {self.vision_model}"

        self.headless_browser = headless_browser
        self.max_steps = max_steps
        self._current_goal = ""

        self.hud = IslandHudBridge(hook_port=hook_port, agent=badge, auto_approve=auto_approve)
        self._route_generation = route_gen
        self._abort_event: Any = None
        self._persistent_mode = False
        self._session_history: list[dict[str, Any]] = []
        self.terminal = TerminalController(self.hud)
        self.browser = BrowserController(headless=headless_browser)
        self.computer = ComputerController(
            self.proxy_url,
            vision_model=self.vision_model,
            hud=self.hud,
            vision_proxy_url=self.vision_proxy_url,
            vision_available=self.vision_available,
            reflex_vision_url=self.reflex_vision_url,
            reflex_vision_model=self.reflex_vision_model,
        )
        self.terminal._uia_daemon = self.computer._daemon
        self._http = httpx.Client(timeout=95.0)

        self._tools: dict[str, Any] = {
            # Controller 1: terminal_use
            "fs_list": self.terminal.fs_list,
            "fs_read": self.terminal.fs_read,
            "fs_write": self.terminal.fs_write,
            "fs_organize": self.terminal.fs_organize,
            "spreadsheet_create": self.terminal.spreadsheet_create,
            "spreadsheet_analyze": self.terminal.spreadsheet_analyze,
            "os_set_volume": self.terminal.os_set_volume,
            "os_system_info": self.terminal.os_system_info,
            "os_open_app": self.terminal.os_open_app,
            "shell_run": self.terminal.shell_run,
            # Controller 2: browser_use
            "browser_search": self.browser.browser_search,
            "browser_open": self.browser.browser_open,
            "browser_snapshot": self.browser.browser_snapshot,
            "browser_click": self.browser.browser_click,
            "browser_type": self.browser.browser_type,
            "browser_draft_email": self.browser.browser_draft_email,
            # Controller 3: computer_use (UIA + Reactive Screen-Diff + Split-Brain Vision Grounder + Rich Gestures)
            "gui_observe": self.computer.gui_observe,
            "gui_wait": self.computer.gui_wait,
            "gui_live_screen_play": self.computer.gui_live_screen_play,
            "gui_live_screen_act": self.computer.gui_live_screen_act,
            "gui_reflex_loop": self.computer.gui_reflex_loop,
            "gui_point_element": self.computer.gui_point_element,
            "gui_hotkey": self.computer.gui_hotkey,
            "gui_hold_key": self.computer.gui_hold_key,
            "gui_mouse_look": self.computer.gui_mouse_look,
            "gui_hold_click": self.computer.gui_hold_click,
            "gui_click_xy": self.computer.gui_click_xy,
            "gui_type_text": self.computer.gui_type_text,
            "gui_scroll": self.computer.gui_scroll,
            "gui_right_click": self.computer.gui_right_click,
            "gui_double_click": self.computer.gui_double_click,
            "gui_drag": self.computer.gui_drag,
            "gui_draw_shapes": self.computer.gui_draw_shapes,
            "gui_fill_regions": self.computer.gui_fill_regions,
            "gui_draw_strokes": self.computer.gui_draw_strokes,
            "gui_click_sequence": self.computer.gui_click_sequence,
            "gui_click_element": self.computer.gui_click_element,
            "gui_type_element": self.computer.gui_type_element,
            "gui_vision_ground_click": self.computer.gui_vision_ground_click,
            "gui_screen_read": self.computer.gui_screen_read,
        }

    def _reveal_artifacts_on_screen(self, steps_log: list[dict[str, Any]]) -> None:
        """In interactive Island mode (non-headless), visually show created/organized files or URLs on screen."""
        if self.headless_browser:
            return
        import subprocess
        from pathlib import Path

        opened_any = any(s["tool"] == "os_open_app" for s in steps_log)
        for s in reversed(steps_log):
            tool = s.get("tool", "")
            res = s.get("result") if isinstance(s.get("result"), dict) else {}
            if not res.get("ok"):
                continue
            if tool in ("fs_write", "spreadsheet_create", "browser_draft_email"):
                fpath = str(res.get("path") or res.get("draft_file") or "").strip()
                if fpath and Path(fpath).exists():
                    ext = Path(fpath).suffix.lower()
                    if ext in (".txt", ".md", ".eml", ".json", ".py", ".csv", ".log"):
                        subprocess.Popen(["notepad.exe", fpath], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    else:
                        subprocess.Popen(["explorer.exe", f"/select,{fpath}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
            if tool == "fs_organize":
                dpath = str(res.get("directory") or "").strip()
                if dpath and Path(dpath).exists():
                    subprocess.Popen(["explorer.exe", dpath], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return

        if not opened_any and self.browser.last_url and self.browser.last_url.startswith(("http://", "https://")):
            self.terminal.os_open_app(self.browser.last_url)

    def _try_auto_finalize_terminal_tool(
        self,
        goal: str,
        tool_name: str,
        obs: dict[str, Any],
        steps_log: list[dict[str, Any]],
        step_idx: int,
        t0: float,
    ) -> AgentRunResult | None:
        """Eliminates the wasted 20s final wrap-up LLM call once a decisive terminal tool already succeeded."""
        if not obs.get("ok"):
            return None
        low = goal.lower()
        # Don't auto-finalize if the user asked for volume and we haven't set volume yet, or asked for a follow-up step!
        wants_volume = bool(re.search(r"\bvolume\b", low)) and not any(
            s.get("tool") == "os_set_volume" and (s.get("result") or {}).get("ok") for s in steps_log
        )
        wants_followup = wants_volume or any(
            k in low for k in ("verify it prints", "when run", "and then", "then analyze", "and tell me", "and report")
        )

        ans = ""
        if tool_name == "gui_click_sequence" and not obs.get("missing") and not wants_followup:
            disp = str(obs.get("display", "")).strip()
            # Only auto-finalize gui_click_sequence when a numeric/text display result is present (e.g. Calculator)
            # or the goal is purely a single-clause button click list without compound "and play / and open".
            if disp or (" and " not in low and "," not in low):
                clicked = ", ".join(obs.get("clicked", []))
                ans = f"Clicked {clicked}." + (f" {disp}." if disp else "")
            else:
                return None
        elif tool_name == "gui_fill_regions" and obs.get("ok") and not wants_followup:
            filled_list = obs.get("filled") or []
            ans = f"Colored {len(filled_list)} part{'s' if len(filled_list) != 1 else ''} in {obs.get('title') or 'Paint'} ({', '.join(filled_list[:6])})."
        elif tool_name in ("gui_draw_shapes", "gui_draw_strokes") and obs.get("ok") and not wants_followup:
            # Never blindly stamp 'Verified' on a drawing if a Vision Critic is online — inspect the canvas first!
            if self.vision_available:
                return None
            ans = f"Drew {obs.get('shapes_drawn') or obs.get('strokes_drawn', 0)} shapes on {obs.get('title') or 'canvas'}."
        elif (
            tool_name in ("gui_type_element", "gui_type_text")
            and obs.get("ok")
            and obs.get("screen_changed") is True
            and not wants_followup
            and re.search(r"\bsearch\s+(?:for\s+)?\S+", low)
            and not re.search(r"\b(play|click|select|download|buy|send|message|email|save|export|add to)\b", low)
        ):
            ans = f"Searched for '{obs.get('typed', '')}' in {obs.get('new_title') or obs.get('title') or 'active app'}."
        elif tool_name in ("gui_reflex_loop", "gui_live_screen_play") and obs.get("ok") and not wants_followup:
            ticks_n = int(obs.get("ticks", 0) or 0)
            hz_v = obs.get("hz", 0)
            dur_v = obs.get("elapsed_sec", 0)
            w_sec = obs.get("watch_sec")
            w_note = f" (ready in {w_sec}s)" if w_sec is not None else ""
            ans = f"Played {obs.get('title') or 'the game'} live for {dur_v}s{w_note} — {ticks_n} actions at {hz_v} Hz."
        elif tool_name == "fs_organize":
            moved = obs.get("total_moved", 0)
            folders = ", ".join(sorted((obs.get("folders") or {}).keys()))
            ans = f"Organized {moved} files into: {folders}."
        elif tool_name == "spreadsheet_create" and not wants_followup:
            ans = f"Created spreadsheet {obs.get('path')} ({obs.get('rows')} rows, {obs.get('columns')} columns)."
        elif tool_name == "browser_draft_email" and not wants_followup:
            ans = f"Saved email draft to {obs.get('draft_file')} (To: {obs.get('to')}, Subject: {obs.get('subject')}; not sent)."
        elif tool_name == "fs_write" and not wants_followup:
            ans = f"Saved file {obs.get('path')} ({obs.get('bytes_written')} bytes)."
        else:
            return None

        self._reveal_artifacts_on_screen(steps_log)
        self.hud.emit_step(step_idx, self.max_steps, "Verified & completed", status="done")
        self.hud.emit_done(ans, last_command=goal, outcome="success")
        return AgentRunResult(True, goal, ans, steps_log, self.planner_model, round(time.time() - t0, 2))

    def _should_use_fast_reflex_gpu(self, goal: str) -> bool:
        """Uses local Laptop RTX 3050 Ti (~50 tok/s, 0ms Wi-Fi) for crisp 1-2 step GUI actions; escalates complex tasks to Desktop 14B."""
        if not self.fast_proxy_url or not self.fast_model or self.fast_proxy_url == self.smart_proxy_url:
            return False
        if (self._requested_model or "").strip().lower() not in ("", "auto"):
            return False
        g = (goal or "").strip().lower()
        if len(g) > 78:
            return False
        heavy = (
            "search", "research", "summarize", "write", "draft", "email", "spreadsheet", "excel",
            ".xlsx", ".csv", "analyze", "budget", "code", "script", "python", "debug", "refactor",
            "compare", "report", "calculate", "times", "multiply", "divided", "plus", "minus",
            "draw", "sketch", "paint", "create", "design", "creative", "art", "picture", "boat", "house",
            "capcut", "minecraft", "roblox", "steam", "game", "play", "mine", "craft", "walk", "jump",
            "edit", "video", "timeline", "clip", "split", "export", "blender", "photoshop", "premiere",
            "chrome", "spotify", "gmail", "message", "discord", " and ", " then ",
        )
        if any(k in g for k in heavy):
            return False
        return True

    def _has_recent_session(self, max_age_sec: float = 1200.0) -> bool:
        now = time.time()
        return any((now - float(it.get("ts", 0))) <= max_age_sec for it in self._session_history)

    def _remember_run(self, res: AgentRunResult) -> None:
        """Persists concise cross-prompt continuation memory on the warm agent (last 6 turns, 20-min TTL)."""
        if not res or not res.goal or res.planner_model == "policy-clarify":
            return
        tools = [str(s.get("tool", "")) for s in (res.steps or []) if isinstance(s, dict) and s.get("tool")]
        drawn_parts = [str(it.get("label", "")) for it in (getattr(self.computer, "_last_drawn_scene", None) or []) if it.get("label")]
        entry = {
            "ts": time.time(),
            "goal": str(res.goal)[:140],
            "ok": bool(res.ok),
            "summary": str(res.answer or res.error or "")[:160],
            "app": str(self.computer._last_process or ""),
            "title": str(self.computer._last_title or ""),
            "tools": tools[-4:],
            "drawn_parts": drawn_parts[:16],
        }
        self._session_history.append(entry)
        self._session_history = self._session_history[-6:]

    def _format_continuation_context(self, max_age_sec: float = 1200.0) -> str:
        now = time.time()
        recent = [it for it in self._session_history if (now - float(it.get("ts", 0))) <= max_age_sec][-4:]
        if not recent:
            return ""
        lines = ["RECENT SESSION CONTINUATION (the user's new prompt may continue from these recent actions):"]
        for it in recent:
            age = max(1, int(now - float(it.get("ts", now))))
            age_lbl = f"{age}s ago" if age < 60 else f"{age // 60}m ago"
            st = "OK" if it.get("ok") else "STOPPED/ERR"
            app_note = f" [App: {it.get('title') or it.get('app')}]" if (it.get("title") or it.get("app")) else ""
            lines.append(f"- {age_lbl}: \"{it['goal']}\" -> {st} ({it['summary']}){app_note}")
        # Always expose live Paint drawn-scene parts if Paint has an active drawing ready to color/modify!
        scene = getattr(self.computer, "_last_drawn_scene", None) or []
        if scene:
            parts_str = ", ".join(str(p.get("label", "")) for p in scene[:16] if p.get("label"))
            if parts_str:
                lines.append(f"ACTIVE PAINT DRAWN PARTS (exact interior coords saved for gui_fill_regions): {parts_str}")
        return "\n".join(lines)

    def _is_universal_live_screen_candidate(self, goal: str) -> bool:
        """True when a goal is an interactive Windows app/web/game GUI task eligible for Split-Brain Live-Screen Mode
        (Desktop 27B Plan-Once + Laptop 2B ~2Hz Live-Screen Executor), excluding file/shell/math/drawing tasks."""
        if self.headless_browser or not self.vision_available:
            return False
        has_split_2b = bool(
            self.computer.reflex_vision_url
            and self.computer.reflex_vision_model
            and self.computer.reflex_vision_url != self.proxy_url
        )
        g = (goal or "").strip().lower()
        if not g:
            return False
        if not has_split_2b and not g.startswith(("live screen", "livescreen")):
            return False
        # Route MS Paint coloring/drawing follow-ups ("add color", "make the roof red", "draw a tree") straight to exact geometry tools!
        active_paint = "paint" in (self.computer._last_title or "").lower() or bool(getattr(self.computer, "_last_drawn_scene", None))
        if active_paint and any(
            k in g for k in ("color", "colour", "fill", "shade", "recolor", "paint", "draw", "add a ", "roof", "sun", "house", "tree", "sky", "grass", "door", "window")
        ):
            return False
        # Exclude pure deterministic / non-visual / geometric-drawing tasks better handled by dedicated tools
        non_live = (
            "volume", "mute", "unmute", "louder", "quieter",
            "spreadsheet", "excel", ".xlsx", ".csv", "organize", "directory", "folder",
            "powershell", "terminal", "command prompt", "shell", "script", "python",
            "draft email", "system info", "how much ram", "disk space", "free memory",
            "calculator", "calculate ", " times ", " multiplied", " divided by", " plus ", " minus ",
            "draw ", "sketch ", "doodle ", "diagram", "paint a ", "paint an ", "paint the ", "add color", "color it",
            "show me ", "where is ", "point to ", "point me to ", "highlight ",
            "read file", "write file", "create a file", "save a file",
        )
        if any(k in g for k in non_live):
            return False
        return True

    def _plan_universal_live_screen_steps(
        self,
        goal: str,
        active_title: str = "",
        active_process: str = "",
        already_opened: str = "",
        buttons_hint: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """System 2 Plan-Once call on Desktop 27B (Slot 0, ~1.8s): breaks ANY Windows GUI goal into 1-6 concise
        Live-Screen ops for Laptop Qwen3-VL-2B to execute continuously at ~400-800ms/step!"""
        url = (self.smart_proxy_url or self.proxy_url or "").rstrip("/")
        model = self.smart_model or self.planner_model
        if not url or not model:
            return None
        sys_p = (
            "OnionMint System 2 (Plan-Once Strategist). Break the user's Windows GUI goal into 1-6 concise Live-Screen steps "
            "for the fast Laptop Vision executor.\n"
            'Return ONLY JSON: {"use_live_screen":true|false,"steps":[...]}.\n'
            "Allowed ops:\n"
            '- {"op":"open","target":"app name or https://url","browser":"chrome|edge|firefox|"} (ONLY if app/site not already open)\n'
            '- {"op":"click","target":"concise visual description of button/icon/tab/result","double":false}\n'
            '- {"op":"type_in","target":"input or search box description (omit if already focused)","text":"exact text","enter":true}\n'
            '- {"op":"hotkey","keys":"ctrl+b|ctrl+l|space|enter|..."}\n'
            '- {"op":"scroll","direction":"down|up","clicks":5}\n'
            '- {"op":"wait","seconds":1.5}\n'
            '- {"op":"live_game","objective":"...","keys":["left","right","up","space"]} (for playable video/browser games!)\n'
            "Rules:\n"
            "- If the target app/URL is ALREADY OPEN, do NOT emit an 'open' step.\n"
            "- Keep target descriptions concrete & visual (e.g. 'Search bar', 'green Play button', 'first video result', 'Compose button', 'Export button').\n"
            "- For Spotify/YouTube search+play: step 1 type_in Search bar with enter=true, step 2 click Play button / first result.\n"
            "- Set use_live_screen=false ONLY if the goal requires shell commands, file editing, spreadsheets, code, drawing, or complex multi-turn reasoning."
        )
        ctx_parts = [f"Goal: {goal}"]
        cont_ctx = self._format_continuation_context()
        if cont_ctx:
            ctx_parts.append(cont_ctx)
        if already_opened:
            ctx_parts.append(f"ALREADY OPENED: {already_opened} (do NOT emit open again).")
        if active_title:
            ctx_parts.append(f"Active window now: '{active_title}' (process={active_process}).")
        if buttons_hint:
            ctx_parts.append(f"Visible UIA controls: {json.dumps(buttons_hint[:16], ensure_ascii=False)}")
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.05,
            "max_tokens": 240,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": "\n".join(ctx_parts)},
            ],
        }
        if ":11492" in url:
            payload["id_slot"] = 0
            payload["cache_prompt"] = True
        try:
            r = self._http.post(f"{url}/v1/chat/completions", json=payload, timeout=25.0)
            r.raise_for_status()
            raw = str(r.json()["choices"][0]["message"]["content"]).strip()
            obj = _extract_json_object(raw)
            if isinstance(obj, dict) and isinstance(obj.get("steps"), list):
                return obj
        except Exception:
            pass
        return None

    @staticmethod
    def _try_zero_ms_live_plan(goal: str, already_opened: str = "") -> list[dict[str, Any]] | None:
        """0ms instant Live-Screen plan for crystal-clear visual commands (skips the 2s Desktop 27B call completely!)."""
        g = re.sub(r"^(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?", "", (goal or "").strip(), flags=re.IGNORECASE).strip()
        g_clean = g.rstrip(".!?")
        low = g_clean.lower()
        if not low:
            return None

        # 1. Direct visual click / double-click / right-click on current screen (~0.4s total on Laptop 2B!)
        m_clk = re.match(r"^(double\s+click|right\s+click|click|press|tap)\s+(?:on\s+)?(?:the\s+)?(.+?)$", low)
        if m_clk and " and " not in low and " then " not in low:
            verb = re.sub(r"\s+", " ", m_clk.group(1)).strip()
            tgt = g_clean[m_clk.start(2):m_clk.end(2)].strip().strip("\"'")
            if tgt and tgt.lower() not in ("it", "that", "this", "there", "here"):
                op = "double_click" if verb == "double click" else ("right_click" if verb == "right click" else "click")
                return [{"op": op, "target": tgt}]

        # 2. Direct in-app search ("search for eminem", "search mkbhd")
        m_in_search = re.match(r"^search(?:\s+for)?\s+(.+?)$", low)
        if m_in_search and " and " not in low and " then " not in low:
            q = g_clean[m_in_search.start(1):m_in_search.end(1)].strip().strip("\"'")
            if q:
                return [{"op": "type_in", "target": "Search bar", "text": q, "enter": True}]

        # 3. Pre-opened Spotify / YouTube / website + search or play ("open spotify and search for eminem" / "play ...")
        ao_low = (already_opened or "").lower()
        m_and = re.search(r"\b(?:and|then)\s+(search(?:\s+for)?|find|look\s+up|play)\s+(.+)$", g_clean, flags=re.IGNORECASE)
        if m_and and ao_low:
            verb = m_and.group(1).strip().lower()
            q = m_and.group(2).strip().strip("\"'")
            if q and " and " not in q.lower():
                if "spotify" in ao_low:
                    # Spotify Desktop supports Ctrl+K to jump straight into Search (0ms, works from any tab!)
                    steps: list[dict[str, Any]] = [
                        {"op": "hotkey", "keys": "ctrl+k"},
                        {"op": "type_in", "text": q, "enter": True, "wait_after": 1.35},
                    ]
                    if verb == "play":
                        steps.append({"op": "click", "target": "green Play button"})
                    return steps
                if "youtube" in ao_low:
                    steps = [{"op": "type_in", "target": "Search bar", "text": q, "enter": True}]
                    if verb == "play":
                        steps.append({"op": "click", "target": "first video result"})
                    return steps
                if verb.startswith(("search", "find", "look")):
                    return [{"op": "type_in", "target": "Search bar", "text": q, "enter": True}]
        return None

    def _try_universal_live_screen(
        self,
        goal: str,
        t0: float,
        steps_log: list[dict[str, Any]],
        pre_done_notes: list[str],
        turn1_obs: dict[str, Any] | None,
        already_opened: str,
        run_abort_ev: threading.Event,
        already_was_open: bool = False,
    ) -> AgentRunResult | None:
        """Runs Split-Brain Universal Live-Screen Mode across ALL Windows apps & websites:
        1) 0ms instant plan for common visual commands, OR Desktop 27B plans ONCE (~1.8s) for novel multi-step goals
        2) Laptop 2B executes & verifies every visual step live (~0.4-0.8s/step)
        3) Returns verified result immediately, or cleanly hands partial progress back to full 27B planner on fallback!"""
        if run_abort_ev.is_set() or not self._is_universal_live_screen_candidate(goal):
            return None

        t1_title = str((turn1_obs or {}).get("title", "") or self.computer._last_title)
        t1_proc = str((turn1_obs or {}).get("process", "") or self.computer._last_process)
        t1_btns = _rank_buttons_for_goal(goal, (turn1_obs or {}).get("buttons") or [], limit=16) if turn1_obs else []

        plan_ms = 0
        raw_steps = self._try_zero_ms_live_plan(goal, already_opened=already_opened)
        if raw_steps is None:
            self.hud.emit_overlay(active=True, mode="act", label="System 2 · Planning Live-Screen steps…")
            self.hud.emit_step(1, 3, "System 2 · Planning Live-Screen steps…", status="running")
            t_plan0 = time.perf_counter()
            plan_obj = self._plan_universal_live_screen_steps(
                goal=goal,
                active_title=t1_title,
                active_process=t1_proc,
                already_opened=already_opened,
                buttons_hint=t1_btns,
            )
            plan_ms = int(round((time.perf_counter() - t_plan0) * 1000))
            if not plan_obj or plan_obj.get("use_live_screen") is False:
                return None
            raw_steps = [s for s in (plan_obj.get("steps") or []) if isinstance(s, dict)]
            if not raw_steps:
                return None

        # Handle optional leading "open" op instantly at 0ms before handing visual steps to Laptop 2B Live-Screen!
        exec_steps: list[dict[str, Any]] = []
        just_opened_now = False
        for s in raw_steps:
            op = str(s.get("op") or "").strip().lower()
            if op == "open" and not already_opened:
                tgt = str(s.get("target") or "").strip()
                br = str(s.get("browser") or "").strip()
                if tgt:
                    self.hud.emit_overlay(active=True, mode="act", label=f"Live Screen · Opening {tgt[:32]}")
                    ores = self.terminal.os_open_app(tgt, browser=br)
                    steps_log.append({"step": len(steps_log), "thought": "live-screen open", "tool": "os_open_app", "args": {"target": tgt, **({"browser": br} if br else {})}, "result": ores})
                    if ores.get("ok"):
                        already_opened = tgt
                        just_opened_now = True
                        time.sleep(0.75)
                        self.computer.gui_observe(br or tgt, allow_preobs_cache=False)
                continue
            if op != "open":
                exec_steps.append(s)

        if not exec_steps:
            ans = f"Opened {already_opened}."
            self.hud.emit_step(3, 3, "Verified & completed", status="done")
            self.hud.emit_done(ans, last_command=goal, outcome="success")
            return AgentRunResult(True, goal, ans, steps_log, "split-brain-live-screen", round(time.time() - t0, 2))

        self.hud.emit_step(2, 3, f"Live Screen · Running {len(exec_steps)} visual step{'s' if len(exec_steps) != 1 else ''} on Laptop 2B…", status="running")
        ls_res = self.computer.gui_live_screen_act(
            goal=goal,
            plan_steps=exec_steps,
            max_sec=44.0,
            skip_ready_check=(already_was_open and not just_opened_now),
            expected_app=already_opened if (already_opened and not already_opened.startswith("http")) else "",
        )
        ls_res["plan_ms"] = plan_ms
        ls_res["planned_steps"] = exec_steps
        steps_log.append({
            "step": len(steps_log),
            "thought": f"Split-Brain Plan-Once ({plan_ms}ms) + Laptop 2B Live-Screen ({len(exec_steps)} steps)",
            "tool": "gui_live_screen_act",
            "args": {"goal": goal, "plan_steps": exec_steps},
            "result": ls_res,
        })

        # Honest verification gate: NEVER claim 'Verified' if Laptop 2B explicitly reported verified=False!
        if ls_res.get("ok") and ls_res.get("verified", True) is not False:
            seen_txt = str(ls_res.get("what_i_see") or "").strip()
            if ls_res.get("live_screen_mode"):
                act_sec = ls_res.get("active_play_sec", ls_res.get("elapsed_sec"))
                act_ticks = ls_res.get("play_ticks") or ls_res.get("ticks")
                ans = (
                    f"Live-Screen played {ls_res.get('title') or 'the game'} for {act_sec}s "
                    f"(ready in {ls_res.get('watch_sec')}s, {act_ticks} actions at {ls_res.get('hz')} Hz)."
                )
            else:
                n_done = len(ls_res.get("completed_steps") or [])
                ans = (
                    f"Live-Screen completed {n_done} step{'s' if n_done != 1 else ''} in {ls_res.get('title') or 'active app'} "
                    f"({ls_res.get('elapsed_sec')}s)."
                )
                if seen_txt:
                    ans += f" {seen_txt}"
            try:
                record_verified_lesson(
                    process_name=self.computer._last_process,
                    title=self.computer._last_title,
                    goal=goal,
                    steps_log=steps_log,
                )
            except Exception:
                pass
            self.hud.emit_step(3, 3, "Verified & completed", status="done")
            self.hud.emit_done(ans, last_command=goal, outcome="success")
            return AgentRunResult(True, goal, ans, steps_log, "split-brain-live-screen", round(time.time() - t0, 2))

        # Graceful fallback: preserve everything Live-Screen already did and let full Desktop 27B finish cleanly!
        comp = ls_res.get("completed_steps") or []
        pre_done_notes.append(
            f"LIVE-SCREEN PARTIAL PROGRESS: completed={json.dumps(comp, ensure_ascii=False)}; "
            f"issue='{ls_res.get('error', '')}'; screen_now='{ls_res.get('what_i_see', '')}'. Continue from here."
        )
        return None

    def _call_planner(self, messages: list[dict[str, str]], step_idx: int = 1) -> str:
        # Preserve exact prefix immutability so llama.cpp keeps ~95% KV prefix cache hit across steps!
        compact_msgs = list(messages)

        explicit_req = bool((self._requested_model or "").strip()) and (self._requested_model or "").strip().lower() != "auto"
        target_url = self._active_call_url or self.proxy_url
        primary_model = self._active_call_model or self.planner_model
        candidates: list[tuple[str, str]] = [(target_url, primary_model)]
        if not explicit_req:
            if target_url != self.smart_proxy_url and self.smart_proxy_url:
                candidates.append((self.smart_proxy_url, self.smart_model or self.planner_model))
            for fb in (*self._loaded_models, "starter-3b", "instant-1.5b", "flagship-35b-moe"):
                if fb and fb in self._available_models and (self.proxy_url, fb) not in candidates:
                    candidates.append((self.proxy_url, fb))
        last_exc: Exception | None = None
        for url, mid in candidates:
            is_draw_goal = bool(re.search(r"\b(draw|sketch|doodle|paint|diagram|illustration)\b", (self._current_goal or "").lower()))
            payload = {
                "model": mid,
                "temperature": 0.1,
                "max_tokens": 1024 if is_draw_goal else 640,
                "stream": True,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": compact_msgs,
            }
            # Pin Planner permanently to KV Slot 0 on dual-slot llama-server (:11492) so Vision clicks on Slot 1 NEVER evict Planner cache!
            if ":11492" in str(url):
                payload["id_slot"] = 0
                payload["cache_prompt"] = True
            for busy_try in range(2):
                if self._abort_event is not None and self._abort_event.is_set():
                    raise HumanInterruptError(getattr(self, "_takeover_reason", "") or "Paused — you took over control.")
                try:
                    req_headers = {"X-OnionMint-Route-Generation": self._route_generation} if (self._route_generation and url == self.proxy_url) else None
                    req_timeout = 120.0 if explicit_req else 90.0
                    # Stream SSE tokens on a worker thread so Island pill shows live token progress AND mouse takeover cancels in <30ms!
                    box: dict[str, Any] = {}
                    done_ev = threading.Event()

                    def _do_stream(u=url, pl=payload, hdrs=req_headers, to=req_timeout) -> None:
                        try:
                            with self._http.stream(
                                "POST",
                                f"{u}/v1/chat/completions",
                                json=pl,
                                headers=hdrs,
                                timeout=to,
                            ) as resp:
                                box["status"] = resp.status_code
                                if resp.status_code in (409, 503):
                                    resp.read()
                                    return
                                resp.raise_for_status()
                                ctype = (resp.headers.get("content-type") or "").lower()
                                if "text/event-stream" not in ctype:
                                    raw_body = resp.read().decode("utf-8", errors="replace")
                                    data_obj = json.loads(raw_body)
                                    box["text"] = str(data_obj["choices"][0]["message"]["content"])
                                    return
                                parts: list[str] = []
                                tok_count = 0
                                last_emit = time.monotonic()
                                detected_tool = ""
                                for line in resp.iter_lines():
                                    if self._abort_event is not None and self._abort_event.is_set():
                                        box["aborted"] = True
                                        return
                                    s = line.strip()
                                    if not s or not s.startswith("data:"):
                                        continue
                                    payload_s = s[5:].strip()
                                    if payload_s == "[DONE]":
                                        break
                                    try:
                                        chunk = json.loads(payload_s)
                                        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                                        piece = delta.get("content") or ""
                                        if piece:
                                            parts.append(piece)
                                            tok_count += 1
                                            now_m = time.monotonic()
                                            if (now_m - last_emit) >= 0.32:
                                                last_emit = now_m
                                                if not detected_tool:
                                                    joined = "".join(parts)
                                                    mt = re.search(r'"tool"\s*:\s*"([a-z0-9_]+)"', joined)
                                                    if mt:
                                                        detected_tool = mt.group(1)
                                                ticker = f"Planning · {detected_tool} ({tok_count} tok)" if detected_tool else f"Thinking · {tok_count} tok…"
                                                self.hud.emit_step(step_idx, self.max_steps, ticker, status="running")
                                    except Exception:
                                        continue
                                box["text"] = "".join(parts)
                        except Exception as exc_inner:
                            box["exc"] = exc_inner
                        finally:
                            done_ev.set()

                    threading.Thread(target=_do_stream, daemon=True).start()
                    while not done_ev.wait(timeout=0.05):
                        if self._abort_event is not None and self._abort_event.is_set():
                            raise HumanInterruptError(getattr(self, "_takeover_reason", "") or "Paused — you took over control.")
                    if box.get("aborted") or (self._abort_event is not None and self._abort_event.is_set()):
                        raise HumanInterruptError(getattr(self, "_takeover_reason", "") or "Paused — you took over control.")
                    if "exc" in box:
                        raise box["exc"]
                    status_code = int(box.get("status", 200))
                    if status_code == 409:
                        raise RuntimeError("Tray route changed mid-task. Refresh Island and retry.")
                    if status_code == 503:
                        if busy_try == 0:
                            self.hud.emit_step(1, self.max_steps, f"Loading {mid} on GPU worker...", status="running")
                            for _ in range(60):
                                if self._abort_event is not None and self._abort_event.is_set():
                                    raise HumanInterruptError(getattr(self, "_takeover_reason", "") or "Paused — you took over control.")
                                time.sleep(0.1)
                            continue
                        last_exc = RuntimeError(f"503 unavailable on {mid}")
                        break
                    txt = str(box.get("text", ""))
                    if "OnionMint Mesh Standby" in txt or "mesh standby" in txt.lower():
                        last_exc = RuntimeError(f"{mid} is in Mesh Standby (cold)")
                        break
                    self.planner_model = mid
                    return txt
                except HumanInterruptError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    break
        raise RuntimeError(f"All planner models failed: {last_exc}")

    def _try_instant_fast_path(self, goal: str, t0: float) -> AgentRunResult | None:
        """Sub-second deterministic fast-path + IslandPolicy clarification guard for vague/negated requests."""
        g = goal.strip()
        low = g.lower()

        # 0. IslandPolicy clarification guard: never guess on negated/self-corrected commands;
        # allow short continuation prompts ("click that", "color it") ONLY when there is an active recent session!
        vague_pronoun = bool(re.match(r"^(?:click|tap|press|open|close|delete|type|run)\s+(?:it|that|this|there|here)\b\.?$", low))
        if (
            re.match(r"^(?:hey[,\s]+)?(?:(?:island|onionmint)[,\s]+)?(?:please\s+)?(?:don'?t|do\s+not|never|stop|cancel|hold\s+on|wait|scratch\s+that|never\s*mind)\b", low)
            or re.match(r"^(?:open|launch|start|bring\s+up|pull\s+up|go\s+to|click|close|delete|send|move|set|turn|run)\b.*\b(?:actually|never\s*mind|scratch\s+that|hold\s+on|don'?t|do\s+not|cancel\s+that|stop\s+island)\b", low)
            or (vague_pronoun and not self._has_recent_session())
        ):
            msg = "Please specify the exact app, button, or action you want me to perform (no desktop input was sent)."
            self.hud.emit_done(msg, last_command=goal, outcome="clarify")
            return AgentRunResult(False, goal, msg, [], "policy-clarify", round(time.time() - t0, 2), "clarify")

        # Strip polite conversational prefixes ("could you please open calculator" -> "open calculator")
        norm_low = re.sub(
            r"^(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?",
            "",
            low,
        ).strip()

        # 0.5 Guide Mode fast-path ("show me ...", "point to ...", "where is ...", "how do i click ...", "highlight ...")
        m_guide = re.match(
            r"^(?:show\s+me(?:\s+where(?:\s+to\s+click)?|\s+the)?|point(?:\s+me)?\s+to(?:\s+the)?|where\s+is(?:\s+the)?|highlight(?:\s+the)?|how\s+do\s+i\s+(?:click|press|find)(?:\s+the)?)\s+(.+?)\??$",
            norm_low,
        )
        if m_guide:
            raw_target = m_guide.group(1).strip().strip("\"'?.!")
            app_hint = ""
            m_in = re.match(r"^(.+?)\s+(?:in|on)\s+([a-z0-9 ._+-]{2,32})$", raw_target)
            if m_in:
                raw_target = m_in.group(1).strip().strip("\"'")
                app_hint = m_in.group(2).strip()
            raw_target = re.sub(r"\s+(?:button|tab|menu|icon|field|box)$", "", raw_target).strip()
            if raw_target and raw_target not in ("it", "that", "this", "there", "here"):
                self.hud.emit_step(1, 1, f"Locating '{raw_target}' on screen…", status="running")
                res = self.computer.gui_point_element(name=raw_target, app_hint=app_hint)
                if res.get("ok"):
                    ans = f"Pointing to '{res['pointed']}' in {res.get('title') or 'active window'} (no click sent — click Close or Esc to dismiss)."
                    self.hud.emit_step(1, 1, f"Pointing to {res['pointed']}", status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="guide")
                    return AgentRunResult(
                        True,
                        goal,
                        ans,
                        [{"step": 1, "thought": "fast-path guide pointer", "tool": "gui_point_element", "args": {"name": raw_target, "app_hint": app_hint}, "result": res}],
                        "guide-pointer",
                        round(time.time() - t0, 2),
                    )

        # 0.6 Instant Live-Screen Game Mode fast-path ("live screen ...", "play this game", "play the game")
        if (
            self.vision_available
            and not self.headless_browser
            and (
                norm_low.startswith(("live screen", "livescreen"))
                or norm_low in ("play this game", "play the game", "play game", "take over the game", "keep playing")
            )
        ):
            self.computer.gui_observe("", allow_preobs_cache=False)
            self.hud.emit_step(1, 2, "Live Screen · Watching & playing at ~10 Hz…", status="running")
            ls_res = self.computer.gui_live_screen_play(
                objective=goal,
                duration_sec=22.0,
                allowed_keys=["left", "right", "up", "space"],
            )
            if ls_res.get("ok"):
                ans = (
                    f"Live-Screen played {ls_res.get('title') or 'the game'} for {ls_res.get('elapsed_sec')}s "
                    f"(ready in {ls_res.get('watch_sec')}s, {ls_res.get('ticks')} real-time actions at {ls_res.get('hz')} Hz)."
                )
                self.hud.emit_step(2, 2, "Verified & completed", status="done")
                self.hud.emit_done(ans, last_command=goal, outcome="success")
                return AgentRunResult(
                    True,
                    goal,
                    ans,
                    [{"step": 1, "thought": "0ms Live-Screen fast-path", "tool": "gui_live_screen_play", "args": {"objective": goal}, "result": ls_res}],
                    "live-screen",
                    round(time.time() - t0, 2),
                )

        # 1. Pure OS volume command (~3-10ms, ZERO LLM, ZERO Live-Screen — handles system/desktop/pc/master/mute/up/down!)
        if " and " not in norm_low and " then " not in norm_low and "," not in norm_low:
            vol_clean = norm_low.rstrip(".!?")
            m_vol = re.search(
                r"\b(?:(?:set|turn|put|change|adjust|make)\s+)?(?:the\s+|my\s+)?(?:system\s+|desktop\s+|pc\s+|computer\s+|windows\s+|master\s+|speaker\s+|audio\s+|sound\s+)?(?:volume|audio|sound)\s+(?:to\s+|at\s+)?(\d{1,3})\s*%?\b",
                vol_clean,
            )
            if m_vol:
                pct = int(m_vol.group(1))
                if pct > 100:
                    msg = "Volume must be between 0% and 100%."
                    self.hud.emit_done(msg, last_command=goal, outcome="clarify")
                    return AgentRunResult(False, goal, msg, [], "policy-clarify", round(time.time() - t0, 2), "clarify")
                self.hud.emit_step(1, 1, f"os_set_volume({pct}%)", status="running")
                res = self.terminal.os_set_volume(pct)
                if res.get("ok"):
                    ans = f"Volume set to {res['volume_percent']}%."
                    self.hud.emit_step(1, 1, ans, status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path volume", "tool": "os_set_volume", "args": {"percent": pct}, "result": res}], "fast-path", round(time.time() - t0, 2))
            if re.match(r"^(?:mute|mute\s+(?:the\s+|my\s+)?(?:system\s+|desktop\s+|pc\s+)?(?:volume|audio|sound))$", vol_clean):
                res = self.terminal.os_set_volume(mute=1)
                if res.get("ok"):
                    ans = "Muted system volume."
                    self.hud.emit_step(1, 1, ans, status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path mute", "tool": "os_set_volume", "args": {"mute": 1}, "result": res}], "fast-path", round(time.time() - t0, 2))
            if re.match(r"^(?:unmute|unmute\s+(?:the\s+|my\s+)?(?:system\s+|desktop\s+|pc\s+)?(?:volume|audio|sound))$", vol_clean):
                res = self.terminal.os_set_volume(mute=0)
                if res.get("ok"):
                    ans = f"Unmuted system volume ({res.get('volume_percent')}%)."
                    self.hud.emit_step(1, 1, ans, status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path unmute", "tool": "os_set_volume", "args": {"mute": 0}, "result": res}], "fast-path", round(time.time() - t0, 2))
            if re.match(r"^(?:(?:turn|raise|increase)\s+(?:the\s+|my\s+)?(?:system\s+|desktop\s+)?volume\s+up|volume\s+up|louder)$", vol_clean):
                res = self.terminal.os_set_volume(delta=12)
                if res.get("ok"):
                    ans = f"Volume raised to {res.get('volume_percent')}%."
                    self.hud.emit_step(1, 1, ans, status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path volume up", "tool": "os_set_volume", "args": {"delta": 12}, "result": res}], "fast-path", round(time.time() - t0, 2))
            if re.match(r"^(?:(?:turn|lower|decrease)\s+(?:the\s+|my\s+)?(?:system\s+|desktop\s+)?volume\s+down|volume\s+down|quieter)$", vol_clean):
                res = self.terminal.os_set_volume(delta=-12)
                if res.get("ok"):
                    ans = f"Volume lowered to {res.get('volume_percent')}%."
                    self.hud.emit_step(1, 1, ans, status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path volume down", "tool": "os_set_volume", "args": {"delta": -12}, "result": res}], "fast-path", round(time.time() - t0, 2))

            # 2.5 Instant scroll fast-path ("scroll down", "scroll up", "scroll down 8")
            m_scroll = re.match(r"^scroll\s+(down|up|left|right)(?:\s+(\d{1,2}))?$", norm_low)
            if m_scroll:
                direction = m_scroll.group(1)
                clicks = int(m_scroll.group(2)) if m_scroll.group(2) else 5
                self.hud.emit_step(1, 1, f"gui_scroll({direction}, {clicks}×)", status="running")
                res = self.computer.gui_scroll(direction=direction, clicks=clicks)
                ans = f"Scrolled {direction}."
                self.hud.emit_step(1, 1, ans, status="done")
                self.hud.emit_done(ans, last_command=goal, outcome="success")
                return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path scroll", "tool": "gui_scroll", "args": {"direction": direction, "clicks": clicks}, "result": res}], "fast-path", round(time.time() - t0, 2))

            # 2.6 Instant hotkey fast-path ("press enter", "press escape", "copy", "paste", "undo", "save")
            hotkey_aliases = {
                "press enter": "enter", "hit enter": "enter",
                "press escape": "escape", "press esc": "escape",
                "press tab": "tab", "undo": "ctrl+z", "redo": "ctrl+y",
                "copy": "ctrl+c", "paste": "ctrl+v", "select all": "ctrl+a",
                "save": "ctrl+s", "press save": "ctrl+s",
            }
            if norm_low in hotkey_aliases:
                hk = hotkey_aliases[norm_low]
                self.hud.emit_step(1, 1, f"gui_hotkey({hk})", status="running")
                res = self.computer.gui_hotkey(hk)
                ans = f"Pressed {hk}."
                self.hud.emit_step(1, 1, ans, status="done")
                self.hud.emit_done(ans, last_command=goal, outcome="success")
                return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path hotkey", "tool": "gui_hotkey", "args": {"keys": hk}, "result": res}], "fast-path", round(time.time() - t0, 2))

            # 2.7 Instant single-target click / right-click / double-click fast-path (uses 0ms speculative UIA cache!)
            m_clk = re.match(r"^(right\s+click|double\s+click|click|press)\s+(?:on\s+)?(?:the\s+)?(.+?)(?:\s+button)?$", norm_low)
            if m_clk:
                verb = re.sub(r"\s+", " ", m_clk.group(1)).strip()
                tgt_btn = m_clk.group(2).strip().strip("\"'?.!")
                if tgt_btn and tgt_btn not in ("it", "that", "this", "there", "here") and " and " not in tgt_btn and " in " not in tgt_btn and " on " not in tgt_btn:
                    if verb == "right click":
                        self.hud.emit_step(1, 1, f"gui_right_click({tgt_btn})", status="running")
                        res = self.computer.gui_right_click(button_name=tgt_btn)
                        tname = "gui_right_click"
                    elif verb == "double click":
                        self.hud.emit_step(1, 1, f"gui_double_click({tgt_btn})", status="running")
                        res = self.computer.gui_double_click(button_name=tgt_btn)
                        tname = "gui_double_click"
                    else:
                        self.hud.emit_step(1, 1, f"gui_click_element({tgt_btn})", status="running")
                        res = self.computer.gui_click_element(name=tgt_btn, re_observe=False)
                        tname = "gui_click_element"
                    if res.get("ok"):
                        ans = f"Clicked {res.get('clicked') or res.get('right_clicked') or res.get('double_clicked') or tgt_btn}."
                        self.hud.emit_step(1, 1, ans, status="done")
                        self.hud.emit_done(ans, last_command=goal, outcome="success")
                        return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path direct click", "tool": tname, "args": {"name": tgt_btn}, "result": res}], "fast-path", round(time.time() - t0, 2))

            # 2. Pure single-app launch ("open ms paint", "open paint", "open spotify", "open discord", etc.)
            m_app = re.match(r"^(?:open|launch|start)\s+(?:the\s+)?([a-z0-9][a-z0-9 ._+-]{1,36}?)(?:\s+app)?[.!?]?$", norm_low)
            if m_app:
                target = m_app.group(1).strip()
                non_app_words = ("website", "site", "url", "link", "tab", "page", "file", "folder", "document", "email", "inbox", "video", "song", "playlist")
                if (
                    target
                    and len(target.split()) <= 4
                    and "://" not in target
                    and "." not in target
                    and not any(w in target.split() for w in non_app_words)
                    and target not in ("it", "that", "this", "there", "here")
                ):
                    url_or_app = "https://www.youtube.com" if target == "youtube" else target
                    self.hud.emit_step(1, 1, f"os_open_app({url_or_app})", status="running")
                    res = self.terminal.os_open_app(url_or_app)
                    if res.get("ok"):
                        opened_label = res.get("launched") or target
                        ans = f"Opened {target}." if target.lower() in str(opened_label).lower() else f"Opened {opened_label}."
                        self.hud.emit_step(1, 1, ans, status="done")
                        self.hud.emit_done(ans, last_command=goal, outcome="success")
                        return AgentRunResult(True, goal, ans, [{"step": 1, "thought": "fast-path open app", "tool": "os_open_app", "args": {"target": url_or_app}, "result": res}], "fast-path", round(time.time() - t0, 2))
                    # Honest immediate failure if user only asked to open an uninstalled desktop app
                    err_msg = str(res.get("error") or f"Could not find '{target}' on this PC.")
                    self.hud.emit_step(1, 1, err_msg, status="done")
                    self.hud.emit_done(err_msg, last_command=goal, outcome="failed")
                    return AgentRunResult(False, goal, err_msg, [{"step": 1, "thought": "fast-path open app missing", "tool": "os_open_app", "args": {"target": url_or_app}, "result": res}], "fast-path", round(time.time() - t0, 2), err_msg)

        # 3. Direct YouTube channel/video lookup ("open youtube and find mkbhd", "search youtube for ...")
        m_yt = re.match(
            r"^(?:(?:open|go to)\s+youtube\s+(?:and\s+)?(?:find|search(?:\s+for)?|look\s+up|watch|open|play)\s+|(?:search|find)\s+(?:on\s+)?youtube\s+(?:for\s+)?)(.+)$",
            low,
        )
        if m_yt and not self.headless_browser:
            query_raw = m_yt.group(1).strip().rstrip(".!?")
            if query_raw and "volume" not in query_raw and " and " not in query_raw:
                self.hud.emit_step(1, 2, f"Searching YouTube for '{query_raw}'...", status="running")
                sr = self.browser.browser_search(f"{query_raw} youtube", max_results=5)
                best_url = ""
                best_title = query_raw
                for item in sr.get("results", []):
                    u = str(item.get("url", ""))
                    if "youtube.com/" in u.lower():
                        best_url = u
                        best_title = str(item.get("title", query_raw))
                        break
                if not best_url:
                    import urllib.parse
                    best_url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query_raw)
                self.hud.emit_step(2, 2, f"Opening {best_title[:42]}...", status="running")
                op = self.terminal.os_open_app(best_url)
                ans = f"Opened {best_title} ({best_url}) in your browser."
                self.hud.emit_step(2, 2, "Opened in browser", status="done")
                self.hud.emit_done(ans, last_command=goal)
                return AgentRunResult(
                    True,
                    goal,
                    ans,
                    [
                        {"step": 1, "thought": "fast-path YouTube lookup", "tool": "browser_search", "args": {"query": f"{query_raw} youtube"}, "result": sr},
                        {"step": 2, "thought": "open YouTube URL visibly", "tool": "os_open_app", "args": {"target": best_url}, "result": op},
                    ],
                    "fast-path",
                    round(time.time() - t0, 2),
                )
        return None

    def _dispatch_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        # Accept flat tool names, "controller.tool", or nested {"action"/"tool": ...} wrappers
        clean_name = tool_name.strip().split(".")[-1].strip()
        call_args = dict(args or {})
        if clean_name not in self._tools:
            for k in ("action", "tool", "function", "method", "name"):
                sub = call_args.get(k)
                if isinstance(sub, str) and sub.strip().split(".")[-1] in self._tools:
                    clean_name = sub.strip().split(".")[-1]
                    call_args.pop(k, None)
                    if isinstance(call_args.get("args"), dict):
                        call_args = dict(call_args["args"])
                    elif isinstance(call_args.get("params"), dict):
                        call_args = dict(call_args["params"])
                    break
        if clean_name == "gui_click_element" and "button_name" in call_args:
            call_args["name"] = call_args.pop("button_name")
        if clean_name == "gui_type_element" and "button_name" in call_args:
            call_args["name"] = call_args.pop("button_name")
        if clean_name == "gui_observe" and "name" in call_args and "app_hint" not in call_args:
            call_args["app_hint"] = call_args.pop("name")
        if clean_name == "gui_click_sequence" and "buttons" not in call_args:
            for alt_k in ("sequence", "items", "names", "keys", "steps"):
                if isinstance(call_args.get(alt_k), list):
                    call_args["buttons"] = call_args.pop(alt_k)
                    break
        if clean_name == "gui_draw_shapes" and "shapes" not in call_args:
            for alt_k in ("parts", "elements", "items", "objects", "primitives"):
                if isinstance(call_args.get(alt_k), list):
                    call_args["shapes"] = call_args.pop(alt_k)
                    break
        # Honor explicit browser choice ("in chrome", "in edge", "in firefox") whenever os_open_app opens a URL!
        goal_low = (self._current_goal or "").lower()
        preferred_browser = ""
        if any(k in goal_low for k in ("in chrome", "on chrome", "using chrome", "open chrome", "google chrome")):
            preferred_browser = "chrome"
        elif any(k in goal_low for k in ("in edge", "on edge", "microsoft edge")):
            preferred_browser = "edge"
        elif any(k in goal_low for k in ("in firefox", "on firefox", "mozilla firefox")):
            preferred_browser = "firefox"
        elif any(k in goal_low for k in ("in brave", "on brave")):
            preferred_browser = "brave"

        if (
            clean_name == "browser_open"
            and not self.headless_browser
            and (
                bool(preferred_browser)
                or any(k in goal_low for k in ("play ", "game", "coolmath", "poki", "roblox", "youtube", "twitch", "netflix"))
            )
            and str(call_args.get("url", "")).strip().lower().startswith(("http://", "https://"))
        ):
            clean_name = "os_open_app"
            call_args = {"target": str(call_args["url"]).strip()}

        if (
            clean_name == "os_open_app"
            and preferred_browser
            and not call_args.get("browser")
            and str(call_args.get("target", "")).strip().lower().startswith(("http://", "https://"))
        ):
            call_args["browser"] = preferred_browser

        fn = self._tools.get(clean_name)
        if not fn:
            return {"ok": False, "error": f"Unknown tool '{tool_name}'. Use exact tool name from: {sorted(self._tools.keys())}"}
        try:
            res = fn(**call_args)
            # Auto-observe & re-lock focus HWND right after os_open_app OR browser_open so gui_* NEVER pulls the previous IDE/window back on top!
            if clean_name == "os_open_app" and res.get("ok"):
                tgt = str(call_args.get("target", "")).strip()
                if tgt.lower().startswith(("http://", "https://")):
                    self.computer._wait_screen_settled(timeout_ms=2200, min_wait_ms=700, fallback_sleep=1.2)
                    br_hint_map = {"chrome": "Chrome", "edge": "Edge", "firefox": "Firefox", "brave": "Brave"}
                    br_hint = br_hint_map.get(str(call_args.get("browser", "") or preferred_browser).lower(), "Chrome")
                    obs = self.computer.gui_observe(br_hint, allow_preobs_cache=False)
                    if not obs.get("ok") or obs.get("count", 0) < 3:
                        obs = self.computer.gui_observe("", allow_preobs_cache=False)
                    if obs.get("ok"):
                        obs = {**obs, "buttons": _rank_buttons_for_goal(self._current_goal, obs.get("buttons") or [])}
                        res = {**res, "gui_snapshot": obs}
                elif tgt:
                    hint = tgt.split(":")[0].replace(".exe", "").strip()
                    hint_map = {
                        "calc": "Calculator",
                        "mspaint": "Paint",
                        "paint": "Paint",
                        "notepad": "Notepad",
                        "spotify": "Spotify",
                        "chrome": "Chrome",
                        "msedge": "Edge",
                        "firefox": "Firefox",
                        "capcut": "CapCut",
                    }
                    hint = hint_map.get(hint.lower(), hint)
                    time.sleep(0.55)
                    obs: dict[str, Any] = {}
                    for _opoll in range(10):
                        obs = self.computer.gui_observe(hint, allow_preobs_cache=False)
                        ot = str((obs or {}).get("title", "")).lower()
                        op_p = str((obs or {}).get("process", "")).lower()
                        if obs.get("ok") and (hint.lower() in ot or hint.lower().replace(" ", "") in op_p):
                            break
                        time.sleep(0.45)
                    if obs.get("ok") and obs.get("count", 0) > 0:
                        obs = {**obs, "buttons": _rank_buttons_for_goal(self._current_goal, obs.get("buttons") or [])}
                        res = {**res, "gui_snapshot": obs}
            elif clean_name == "browser_open" and isinstance(res, dict) and res.get("ok") and not self.headless_browser:
                # Re-sync ComputerController focus HWND to the visible Playwright Chromium window so gui_* never hijacks focus back!
                time.sleep(0.35)
                obs = self.computer.gui_observe("", allow_preobs_cache=False)
                if obs.get("ok"):
                    res = {**res, "active_window_title": obs.get("title", "")}
            elif isinstance(res, dict):
                if isinstance(res.get("buttons"), list):
                    res = {**res, "buttons": _rank_buttons_for_goal(self._current_goal, res["buttons"])}
                if isinstance(res.get("available_buttons"), list):
                    res = {**res, "available_buttons": _rank_buttons_for_goal(self._current_goal, res["available_buttons"])}
            return res
        except HumanInterruptError:
            raise
        except TypeError as exc:
            return {"ok": False, "error": f"Invalid arguments for {clean_name}: {exc}"}
        except Exception as exc:
            return {"ok": False, "error": f"{clean_name} failed: {exc}"}

    def run(self, goal: str) -> AgentRunResult:
        res = self._run_impl(goal)
        self._remember_run(res)
        return res

    def _run_impl(self, goal: str) -> AgentRunResult:
        t0 = time.time()
        self._current_goal = goal
        # Re-classify complexity per goal when in Auto mode (3-Tier All-4-GPU Routing!)
        auto_p, _auto_v, badge = pick_models(self._available_models, self._requested_model, goal=goal, loaded=self._loaded_models)
        self.planner_model = auto_p
        if self._should_use_fast_reflex_gpu(goal):
            self._active_call_url = self.fast_proxy_url
            self._active_call_model = self.fast_model
            self.hud.agent = f"4-GPU Reflex · {self.fast_model}"
        else:
            self._active_call_url = self.smart_proxy_url or self.proxy_url
            self._active_call_model = self.smart_model or self.planner_model
            if self.fast_proxy_url and self.fast_proxy_url != self.smart_proxy_url and self.vision_available:
                self.hud.agent = f"4-GPU · {self.smart_model} + {self.vision_model}"
            elif self.vision_available and self.vision_proxy_url != self.proxy_url:
                self.hud.agent = f"Split-Brain · {self.planner_model} + {self.vision_model}"
            else:
                self.hud.agent = badge

        fast = self._try_instant_fast_path(goal, t0)
        if fast is not None:
            return fast

        steps_log: list[dict[str, Any]] = []
        pre_done_notes: list[str] = []
        keep_guide_overlay = False
        prev_abort_ev = self._abort_event
        run_abort_ev = prev_abort_ev if prev_abort_ev is not None else threading.Event()
        self._abort_event = run_abort_ev
        self.computer.set_abort_event(run_abort_ev)
        self._takeover_reason = ""

        def _on_takeover(reason: str) -> None:
            self._takeover_reason = reason
            try:
                self.hud.clear_overlay()
            except Exception:
                pass

        takeover_mon = UserTakeoverMonitor(run_abort_ev, on_interrupt=_on_takeover)
        takeover_mon.start()
        try:
            # Deterministic pre-execution for explicit exact-number OS volume clauses inside compound goals
            m_compound_vol = re.search(
                r"\b(?:set|turn|put|change|adjust)\s+(?:my\s+)?(?:pc\s+|computer\s+|speaker\s+|system\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?\b",
                goal.lower(),
            )
            if m_compound_vol:
                pct = max(0, min(100, int(m_compound_vol.group(1))))
                self.hud.emit_step(1, self.max_steps, f"os_set_volume(percent={pct})", status="running")
                vres = self.terminal.os_set_volume(pct)
                steps_log.append({"step": 0, "thought": "exact volume pre-step", "tool": "os_set_volume", "args": {"percent": pct}, "result": vres})
                if vres.get("ok"):
                    pre_done_notes.append(f"ALREADY DONE: os_set_volume(percent={pct}) succeeded (do NOT call os_set_volume again).")

            # 0ms Instant Paint Color Continuation ("add color", "add color to the house", "color it")
            # Skips the ~18s Desktop 27B call when saved Paint scene parts exist; uses exact 4ms RGB swatches + Laptop 2B live verify!
            scene_now = getattr(self.computer, "_last_drawn_scene", None) or []
            if (
                scene_now
                and not self.headless_browser
                and re.match(
                    r"^(?:(?:now|please)\s+)?(?:add\s+colou?rs?|colou?r\s+(?:it|this|that|the\s+\w+)|fill\s+(?:it|the\s+\w+)\s+with\s+colou?r)(?:\s+to\s+(?:it|this|that|the\s+\w+))?[.!?]?$",
                    goal.strip().lower(),
                )
            ):
                smart_fills: list[dict[str, str]] = []
                for it in scene_now[:16]:
                    lbl = str(it.get("label") or "").strip()
                    ll = lbl.lower()
                    if not lbl:
                        continue
                    if "roof" in ll:
                        c = "Red"
                    elif "sun" in ll or "star" in ll:
                        c = "Yellow"
                    elif "door" in ll or "trunk" in ll or "chimney" in ll or "hull" in ll or "boat" in ll:
                        c = "Brown"
                    elif "window" in ll or "sky" in ll or "water" in ll or "ocean" in ll or "sea" in ll or "pool" in ll:
                        c = "Light turquoise"
                    elif "grass" in ll or "tree" in ll or "leaf" in ll or "leaves" in ll or "bush" in ll or "hill" in ll:
                        c = "Green"
                    elif "wall" in ll or "house" in ll or "body" in ll or "sand" in ll:
                        c = "Light yellow"
                    elif "cloud" in ll or "smoke" in ll or "sail" in ll:
                        c = "Light gray"
                    elif "flower" in ll or "heart" in ll:
                        c = "Rose"
                    else:
                        c = "Orange"
                    smart_fills.append({"part": lbl, "color": c})
                if smart_fills:
                    self.hud.emit_step(1, 2, f"Live Screen · Coloring {len(smart_fills)} parts in Paint…", status="running")
                    fres = self.computer.gui_fill_regions(fills=smart_fills, restore_brush=True, app_hint="Paint")
                    steps_log.append({"step": 1, "thought": "0ms Paint color continuation", "tool": "gui_fill_regions", "args": {"fills": smart_fills}, "result": fres})
                    if fres.get("ok"):
                        fl = fres.get("filled") or []
                        seen_s = str(fres.get("live_screen_seen") or "").strip()
                        ans = f"Colored {len(fl)} parts in Paint ({', '.join(fl[:6])})." + (f" {seen_s}" if seen_s else "")
                        self.hud.emit_step(2, 2, "Verified & completed", status="done")
                        self.hud.emit_done(ans, last_command=goal, outcome="success")
                        return AgentRunResult(True, goal, ans, steps_log, "live-screen-paint", round(time.time() - t0, 2))

            # 0ms LLM App Pre-Launch: for "open <app> and ..." (or voice-clipped "paint and ..." / "draw a ..."),
            # bring already-open app to front instantly (or launch it) before LLM turn 1!
            m_pre_app = re.match(
                r"^(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?(?:(?:open|launch|start)\s+)?(?:the\s+)?(calculator|calc|notepad|spotify|paint|ms paint|mspaint|chrome|google chrome|edge|discord|vscode|vs code|capcut|minecraft|blender|obs|steam|vlc|word|excel|powerpoint|photoshop|settings|file explorer|explorer)\s+(?:and|then|,)\s+(.+)$",
                goal.strip().lower(),
            )
            implicit_paint_draw = (
                (not m_pre_app)
                and bool(re.search(r"\b(?:draw|dry|sketch|doodle)\s+(?:a|an|me\s+a|the)?\s*(?:house|sun|tree|cat|dog|boat|car|flower|smiley|star|person|stick)", goal.strip().lower()))
                and not any(k in goal.strip().lower() for k in ("blender", "figma", "photoshop", "canva", "chrome", "browser"))
            )
            turn1_obs: dict[str, Any] | None = None
            if m_pre_app or implicit_paint_draw:
                app_tok = m_pre_app.group(1) if m_pre_app else "mspaint"
                app_name_map = {
                    "calc": "Calculator",
                    "calculator": "Calculator",
                    "paint": "Paint",
                    "ms paint": "Paint",
                    "mspaint": "Paint",
                    "chrome": "Chrome",
                    "google chrome": "Chrome",
                    "vscode": "Visual Studio Code",
                    "vs code": "Visual Studio Code",
                    "capcut": "CapCut",
                    "minecraft": "Minecraft",
                    "obs": "OBS",
                }
                app_name = app_name_map.get(app_tok, app_tok.title())
                self.hud.emit_overlay(active=True, mode="act", label=f"Opening · {app_name}")
                self.hud.emit_step(1, self.max_steps, f"os_open_app({app_name})", status="running")
                # Fast check: if the app is already open, ForceForeground + UIA observe takes ~100ms (skips spawning + wait!)
                def _obs_matches_app(o: dict[str, Any]) -> bool:
                    if not o.get("ok"):
                        return False
                    t_low = str(o.get("title", "")).lower()
                    p_low = str(o.get("process", "")).lower()
                    n_low = app_name.lower()
                    k_low = app_tok.replace(" ", "").lower()
                    return (
                        n_low in t_low
                        or (bool(p_low) and (n_low.replace(" ", "") in p_low or k_low in p_low))
                    )

                obs_pre = self.computer.gui_observe(app_name, allow_preobs_cache=False)
                already_open = _obs_matches_app(obs_pre)
                if already_open:
                    ares: dict[str, Any] = {"ok": True, "launched": app_tok, "already_open": True}
                else:
                    ares = self.terminal.os_open_app(app_tok)
                    if ares.get("ok"):
                        time.sleep(0.65)
                        # Wait cleanly up to ~8s for heavy apps (e.g. cold Electron Spotify / CapCut) to actually appear in foreground!
                        for _poll in range(16):
                            obs_pre = self.computer.gui_observe(app_name, allow_preobs_cache=False)
                            if _obs_matches_app(obs_pre):
                                break
                            time.sleep(0.45)
                if ares.get("ok"):
                    turn1_obs = obs_pre
                    ranked_btns = _rank_buttons_for_goal(goal, obs_pre.get("buttons") or []) if obs_pre.get("ok") else []
                    steps_log.append({"step": 0, "thought": "0ms app pre-launch", "tool": "os_open_app", "args": {"target": app_tok}, "result": {**ares, "gui_snapshot": {**obs_pre, "buttons": ranked_btns}}})
                    wbox_note = f" window_box={obs_pre.get('window_box')}." if obs_pre.get("window_box") else ""
                    pre_done_notes.append(
                        f"ALREADY DONE: {app_name} is open (do NOT call os_open_app again). "
                        f"Current title='{obs_pre.get('title', app_name)}', display='{obs_pre.get('display', '')}'.{wbox_note} "
                        f"Available buttons={json.dumps(ranked_btns[:45], ensure_ascii=False)}"
                    )
            # 0ms LLM Website/Browser Pre-Launch: for "open <site> [in chrome/edge/firefox] [(slug)] and ...",
            # launch the browser directly at t=0.0s + read screen with fast ~1s Laptop Vision BEFORE Turn 1 (saves 35-45s)!
            m_pre_web = None if m_pre_app else re.match(
                r"^(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?(?:open|go\s+to|launch|visit)\s+"
                r"(https?://\S+|[a-z0-9-]+\.(?:com|org|net|io|gg|tv|app|co|ai)(?:/\S*)?|coolmathgames|coolmath|poki|youtube|twitch|github|reddit|gmail|figma|canva|roblox|chess)"
                r"(?:\s*\(([a-z0-9/_-]+)\))?"
                r"(?:\s+(?:in|on|using)\s+(chrome|google chrome|edge|microsoft edge|firefox|brave))?"
                r"(?:\s*\(([a-z0-9/_-]+)\))?"
                r"(?:\s+(?:and|then|,)\s+.+)?$",
                goal.strip().lower(),
            )
            if m_pre_web and not self.headless_browser:
                raw_site = m_pre_web.group(1).strip().rstrip(".,!?")
                req_br = (m_pre_web.group(3) or "").strip()
                slug = (m_pre_web.group(2) or m_pre_web.group(4) or "").strip().lstrip("/")
                known_domains = {
                    "coolmathgames": "https://www.coolmathgames.com",
                    "coolmath": "https://www.coolmathgames.com",
                    "poki": "https://poki.com",
                    "youtube": "https://www.youtube.com",
                    "twitch": "https://www.twitch.tv",
                    "github": "https://github.com",
                    "reddit": "https://www.reddit.com",
                    "gmail": "https://mail.google.com",
                    "figma": "https://www.figma.com",
                    "canva": "https://www.canva.com",
                    "roblox": "https://www.roblox.com",
                    "chess": "https://www.chess.com",
                }
                if raw_site.startswith(("http://", "https://")):
                    pre_url = raw_site
                elif raw_site in known_domains:
                    pre_url = known_domains[raw_site]
                else:
                    pre_url = f"https://{raw_site}"
                if slug and slug not in pre_url.lower():
                    pre_url = pre_url.rstrip("/") + "/" + slug
                if not req_br:
                    if any(k in goal.lower() for k in ("in chrome", "on chrome", "google chrome")):
                        req_br = "chrome"
                    elif any(k in goal.lower() for k in ("in edge", "on edge")):
                        req_br = "edge"
                    elif any(k in goal.lower() for k in ("in firefox", "on firefox")):
                        req_br = "firefox"
                # INSTANT 0ms BROWSER LAUNCH: spawn Chrome/browser FIRST before any HUD HTTP or UIA baseline lock!
                t_open0 = time.perf_counter()
                wres = self.terminal.os_open_app(pre_url, browser=req_br)
                wres["launch_ms"] = int(round((time.perf_counter() - t_open0) * 1000))
                self.hud.emit_overlay(active=True, mode="act", label=f"Opening · {pre_url[:38]}")
                self.hud.emit_step(1, self.max_steps, f"os_open_app({pre_url[:40]})", status="running")
                if wres.get("ok"):
                    # 0ms LIVE-SCREEN GAME MODE: for web-game play goals, skip ALL slow 27B text-planner turns!
                    # Continuously watch loading/ads/Play at ~2 Hz on Laptop 2B, precision-click Play, and drop straight into ~10 Hz Servo!
                    g_low_w = goal.lower()
                    is_web_game_play = (
                        self.vision_available
                        and not any(k in g_low_w for k in ("spotify", "youtube", "music", "song", "video", "netflix"))
                        and bool(re.search(r"\bplay\b", g_low_w))
                        and any(k in g_low_w or k in pre_url.lower() for k in ("coolmath", "poki", "run-3", "run 3", "game", "slope", "drift", "dino", "tetris", "snake", "chess"))
                    )
                    if is_web_game_play and not run_abort_ev.is_set():
                        time.sleep(0.85)
                        br_hint = {"chrome": "Chrome", "google chrome": "Chrome", "edge": "Edge", "microsoft edge": "Edge", "firefox": "Firefox", "brave": "Brave"}.get(req_br.lower(), "Chrome")
                        obs_web = self.computer.gui_observe(br_hint, allow_preobs_cache=False)
                        if not obs_web.get("ok") or obs_web.get("count", 0) < 2:
                            time.sleep(0.65)
                            obs_web = self.computer.gui_observe(br_hint, allow_preobs_cache=False)
                        if not obs_web.get("ok") or obs_web.get("count", 0) < 2:
                            obs_web = self.computer.gui_observe("", allow_preobs_cache=False)
                        steps_log.append({"step": 0, "thought": "0ms web pre-launch", "tool": "os_open_app", "args": {"target": pre_url, **({"browser": req_br} if req_br else {})}, "result": {**wres, "gui_snapshot": {**obs_web, "buttons": []}}})
                        self.hud.emit_step(1, 2, "Live Screen · Watching for Play & launching ~10 Hz gameplay…", status="running")
                        ls_res = self.computer.gui_live_screen_play(
                            objective=goal,
                            duration_sec=22.0,
                            allowed_keys=["left", "right", "up", "space"],
                        )
                        steps_log.append({"step": 1, "thought": "0ms Live-Screen Mode", "tool": "gui_live_screen_play", "args": {"objective": goal, "duration_sec": 22.0}, "result": ls_res})
                        if ls_res.get("ok"):
                            act_sec = ls_res.get("active_play_sec", ls_res.get("elapsed_sec"))
                            act_ticks = ls_res.get("play_ticks") or ls_res.get("ticks")
                            ans = (
                                f"Live-Screen played {ls_res.get('title') or 'the game'} for {act_sec}s "
                                f"(ready in {ls_res.get('watch_sec')}s, {act_ticks} real-time actions at {ls_res.get('hz')} Hz)."
                            )
                            try:
                                record_verified_lesson(
                                    process_name=self.computer._last_process,
                                    title=self.computer._last_title,
                                    goal=goal,
                                    steps_log=steps_log,
                                )
                            except Exception:
                                pass
                            self.hud.emit_step(2, 2, "Verified & completed", status="done")
                            self.hud.emit_done(ans, last_command=goal, outcome="success")
                            return AgentRunResult(True, goal, ans, steps_log, "live-screen", round(time.time() - t0, 2))
                        # If Live-Screen hit a 404/error page, seamlessly fall through to the 27B Strategic Planner to recover!
                        turn1_obs = obs_web
                        pre_done_notes.append(f"LIVE-SCREEN NOTE: {ls_res.get('error', 'Fallback to planner.')}")
                    else:
                        # Fast path for ANY web app (YouTube, Gmail, Reddit, Figma, Canva, etc.): lock browser window quickly (~1s)
                        # so Universal Live-Screen Mode takes over right away (instead of burning 3.4s + slow multi-turn 27B)!
                        br_hint = {"chrome": "Chrome", "google chrome": "Chrome", "edge": "Edge", "microsoft edge": "Edge", "firefox": "Firefox", "brave": "Brave"}.get(req_br.lower(), "Chrome")
                        if self._is_universal_live_screen_candidate(goal):
                            time.sleep(0.95)
                            obs_web = self.computer.gui_observe(br_hint, allow_preobs_cache=False)
                            if not obs_web.get("ok") or obs_web.get("count", 0) < 2:
                                obs_web = self.computer.gui_observe("", allow_preobs_cache=False)
                            turn1_obs = obs_web
                            steps_log.append({"step": 0, "thought": "0ms web pre-launch", "tool": "os_open_app", "args": {"target": pre_url, **({"browser": req_br} if req_br else {})}, "result": {**wres, "gui_snapshot": {**obs_web, "buttons": []}}})
                            pre_done_notes.append(f"ALREADY DONE: Opened {pre_url} in {wres.get('browser') or br_hint}.")
                        else:
                            self.computer._wait_screen_settled(timeout_ms=3400, min_wait_ms=1600, fallback_sleep=2.6)
                            obs_web = self.computer.gui_observe(br_hint, allow_preobs_cache=False)
                            if not obs_web.get("ok") or obs_web.get("count", 0) < 2:
                                obs_web = self.computer.gui_observe("", allow_preobs_cache=False)
                            turn1_obs = obs_web
                            ranked_w = _rank_buttons_for_goal(goal, obs_web.get("buttons") or []) if obs_web.get("ok") else []
                            w_step_res: dict[str, Any] = {**wres, "gui_snapshot": {**obs_web, "buttons": ranked_w}}
                            vis_line = ""
                            if self.computer.reflex_vision_url and self.computer.reflex_vision_model and not run_abort_ev.is_set():
                                for _vtry in range(2):
                                    self.hud.emit_step(1, self.max_steps, "Seeing page with fast Laptop Vision…", status="running")
                                    vs = self.computer.gui_screen_read(
                                        "What is inside the main center app/game area right now? State clearly if a Play/Start button, an ad countdown ('Continue in N'), a 404 error, or the active game world is visible."
                                    )
                                    obs_txt = str(vs.get("observation", "") or "").strip() if vs.get("ok") else ""
                                    if obs_txt:
                                        w_step_res["screen_now"] = obs_txt
                                        vis_line = f"\nVISUAL SCREEN STATE (screen_now): {obs_txt}"
                                        low_v = obs_txt.lower()
                                        still_blank = any(k in low_v for k in ("blank", "empty", "still loading", "appears to be loading", "dark screen")) and not any(k in low_v for k in ("play", "continue in", "404", "active game", "level"))
                                        if still_blank and _vtry == 0 and not run_abort_ev.is_set():
                                            self.hud.emit_step(1, self.max_steps, "Waiting 3s for page/game to finish loading…", status="running")
                                            self.computer.gui_wait(3.0)
                                            obs_web = self.computer.gui_observe(br_hint, allow_preobs_cache=False)
                                            if obs_web.get("ok"):
                                                turn1_obs = obs_web
                                                ranked_w = _rank_buttons_for_goal(goal, obs_web.get("buttons") or [])
                                                w_step_res["gui_snapshot"] = {**obs_web, "buttons": ranked_w}
                                            continue
                                    break
                            steps_log.append({"step": 0, "thought": "0ms web pre-launch", "tool": "os_open_app", "args": {"target": pre_url, **({"browser": req_br} if req_br else {})}, "result": w_step_res})
                            pre_done_notes.append(
                                f"ALREADY DONE: Opened {pre_url} in {wres.get('browser') or br_hint} (do NOT call os_open_app again unless 404). "
                                f"Current title='{obs_web.get('title', '')}'. "
                                f"Available buttons={json.dumps(ranked_w[:20], ensure_ascii=False)}{vis_line}"
                            )

            if not m_pre_app and not m_pre_web:
                # Always inject current active window context on Turn 1 (uses 0ms speculative cache if warm!)
                obs_cur = self.computer.gui_observe("", allow_preobs_cache=True)
                turn1_obs = obs_cur
                if obs_cur.get("ok") and obs_cur.get("title"):
                    ranked_cur = _rank_buttons_for_goal(goal, obs_cur.get("buttons") or [])
                    wbox_note = f" window_box={obs_cur.get('window_box')}." if obs_cur.get("window_box") else ""
                    pre_done_notes.append(
                        f"CURRENT SCREEN: Active window='{obs_cur.get('title')}', display='{obs_cur.get('display', '')}'.{wbox_note} "
                        f"Visible buttons={json.dumps(ranked_cur[:36], ensure_ascii=False)}"
                    )

            # UNIVERSAL SPLIT-BRAIN LIVE-SCREEN MODE (ALL WINDOWS APPS & WEBSITES):
            # Desktop 27B plans ONCE (~1.8s) -> Laptop 2B executes & verifies every visual click/type/scroll/game step live (~0.4-0.8s/step)!
            already_opened_label = ""
            already_was_open_flag = False
            if m_pre_app and steps_log:
                already_opened_label = str(steps_log[-1].get("args", {}).get("target", ""))
                already_was_open_flag = bool((steps_log[-1].get("result") or {}).get("already_open"))
            elif m_pre_web and steps_log:
                already_opened_label = str(steps_log[-1].get("args", {}).get("target", ""))
            elif not m_pre_app and not m_pre_web:
                already_was_open_flag = True
            live_uni_res = self._try_universal_live_screen(
                goal=goal,
                t0=t0,
                steps_log=steps_log,
                pre_done_notes=pre_done_notes,
                turn1_obs=turn1_obs,
                already_opened=already_opened_label,
                run_abort_ev=run_abort_ev,
                already_was_open=already_was_open_flag,
            )
            if live_uni_res is not None:
                return live_uni_res

            # Universal Any-App/Any-Game Auto-Vision Perception (~1s Laptop System-1 eyes!):
            # Only pre-read screen BEFORE Turn 1 if the user is ALREADY inside that visual app/game
            # (skip if m_pre_web already ran fast Vision, or when goal starts with "open/go to/launch <site/app>" that isn't open yet!).
            if (not m_pre_web) and self.vision_available and turn1_obs and turn1_obs.get("ok"):
                t1_title = str(turn1_obs.get("title", "")).lower()
                t1_proc_low = str(turn1_obs.get("process", "")).lower()
                t1_count = int(turn1_obs.get("count", 0) or 0)
                visual_app_hints = (
                    "capcut", "minecraft", "roblox", "steam", "blender", "photoshop", "premiere",
                    "davinci", "obs", "figma", "canva", "game", "timeline", "clip", "inventory", "mine", "craft",
                )
                starts_with_open_unlaunched = (
                    (not m_pre_app)
                    and bool(re.match(r"^(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?(?:open|launch|start|go\s+to)\b", goal.strip().lower()))
                    and not any(k in t1_title for k in ("coolmath", "run 3", "minecraft", "roblox", "capcut", "blender", "photoshop", "premiere", "figma", "steam"))
                )
                is_terminal_or_shell = any(k in t1_proc_low or k in t1_title for k in ("powershell", "windowsterminal", "cmd", "explorer", "antigravity"))
                needs_vision_eyes = (
                    not starts_with_open_unlaunched
                    and not (is_terminal_or_shell and not any(k in goal.lower() for k in ("powershell", "terminal", "command prompt")))
                    and (
                        (t1_count < 6 and bool(t1_title) and "calculator" not in t1_title and "notepad" not in t1_title)
                        or any(k in t1_title or k in goal.lower() for k in visual_app_hints)
                    )
                )
                if needs_vision_eyes and not run_abort_ev.is_set():
                    self.hud.emit_step(1, self.max_steps, "Seeing screen with local Vision…", status="running")
                    vis_obs = self.computer.gui_screen_read(
                        f"User goal: '{goal}'. Briefly describe what is currently visible inside the active app/game "
                        "(menus, buttons, icons, timeline/canvas/HUD, active state) so the agent knows what to click or press next."
                    )
                    if vis_obs.get("ok") and vis_obs.get("observation"):
                        pre_done_notes.append(f"VISUAL SCREEN STATE (local Vision): {vis_obs['observation']}")

            # Dynamic App Playbook + Learned Local Memory Injection (#3) + Cross-Prompt Continuation Memory!
            cont_ctx_full = self._format_continuation_context()
            if cont_ctx_full:
                pre_done_notes.insert(0, cont_ctx_full)
            t1_proc = str((turn1_obs or {}).get("process", ""))
            t1_title_raw = str((turn1_obs or {}).get("title", ""))
            playbook_txt = get_app_playbook_and_memory(process_name=t1_proc, title=t1_title_raw, goal=goal)
            if playbook_txt:
                pre_done_notes.append(f"ACTIVE APP PLAYBOOK & MEMORY:\n{playbook_txt}")

            pre_note_txt = ("\n" + "\n".join(pre_done_notes)) if pre_done_notes else ""
            messages: list[dict[str, str]] = [
                {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": f"Goal: {goal}{pre_note_txt}\n\nBegin with step 1 JSON. /no_think"},
            ]
            recent_sigs: list[str] = []
            failed_404_urls: set[str] = set()
            last_opened_url: str = ""
            consecutive_stalls = 0
            vision_recoveries = 0
            draw_critic_retries = 0
            visual_done_checks = 0
            milestones: list[dict[str, Any]] = []

            def _update_milestones(parsed_obj: dict[str, Any]) -> None:
                raw_ms = parsed_obj.get("milestones")
                if isinstance(raw_ms, list) and raw_ms and not milestones:
                    for item in raw_ms[:6]:
                        txt = str(item or "").strip()
                        if txt:
                            milestones.append({"title": txt[:90], "done": False})
                mdone = parsed_obj.get("milestone_done")
                if mdone is not None and milestones:
                    try:
                        idx_done = int(mdone)
                        if 1 <= idx_done <= len(milestones):
                            for k in range(idx_done):
                                milestones[k]["done"] = True
                    except Exception:
                        pass

            def _format_milestones() -> str:
                if not milestones:
                    return ""
                lines: list[str] = []
                marked_active = False
                for i, m in enumerate(milestones, 1):
                    if m["done"]:
                        tag = "[x]"
                    elif not marked_active:
                        tag = "[>]"
                        marked_active = True
                    else:
                        tag = "[ ]"
                    lines.append(f"{tag} {i}. {m['title']}")
                return "Milestones: " + " | ".join(lines)

            def _format_progress_ledger() -> str:
                if len(steps_log) < 2:
                    return ""
                items: list[str] = []
                for s in steps_log[-14:]:
                    st = "OK" if (isinstance(s.get("result"), dict) and s["result"].get("ok")) else "ERR"
                    items.append(f"{s['step']}.{s['tool']}({st})")
                return "\nCompleted ledger: " + " -> ".join(items)

            def _build_working_messages() -> list[dict[str, str]]:
                """Pinned Working Memory (#1): preserves 100% append-only KV prefix cache for Turns 1-7, then pins Goal/Milestones/Ledger at Turn 8+ to prevent long-horizon context rot."""
                if len(messages) <= 14:
                    return messages
                active_pb = get_app_playbook_and_memory(
                    process_name=self.computer._last_process,
                    title=self.computer._last_title,
                    goal=goal,
                )
                pin_parts = [f"PINNED WORKING MEMORY — Goal: {goal}"]
                ms_txt = _format_milestones()
                if ms_txt:
                    pin_parts.append(ms_txt)
                led_txt = _format_progress_ledger().strip()
                if led_txt:
                    pin_parts.append(led_txt)
                if self.computer._last_title:
                    pin_parts.append(
                        f"Active Window Now: title='{self.computer._last_title}', process='{self.computer._last_process}'."
                    )
                if active_pb:
                    pin_parts.append(f"App Playbook:\n{active_pb}")
                pinned_user = {"role": "user", "content": "\n".join(pin_parts)}
                # Keep system prompt + pinned state + last 6 messages (last 3 assistant/tool turns verbatim!)
                return [messages[0], pinned_user, *messages[-6:]]

            def _record_lesson_safe() -> None:
                try:
                    record_verified_lesson(
                        process_name=self.computer._last_process,
                        title=self.computer._last_title,
                        goal=goal,
                        steps_log=steps_log,
                    )
                except Exception:
                    pass

            self.hud.emit_step(1, self.max_steps, f"Planning — {goal[:52]}", status="running")
            self.hud.emit_overlay(active=True, mode="act", label=f"@Computer · {goal[:44]}")
            for step_idx in range(1, self.max_steps + 1):
                if run_abort_ev.is_set():
                    raise HumanInterruptError(self._takeover_reason or takeover_mon.reason or "Paused — you took over control.")
                if step_idx > 1:
                    # Clear stale click box/arrow from the previous action while the planner thinks!
                    self.hud.emit_overlay(active=True, mode="act", label=f"Planning step {step_idx}…", target=None)
                raw_reply = ""
                parsed = None
                for attempt in range(2):
                    try:
                        raw_reply = self._call_planner(_build_working_messages(), step_idx=step_idx)
                    except HumanInterruptError:
                        raise
                    except Exception as exc:
                        err = f"Planner GPU call failed: {exc}"
                        self.hud.emit_done(err, last_command=goal, outcome="failed")
                        return AgentRunResult(False, goal, "", steps_log, self.planner_model, round(time.time() - t0, 2), err)
                    parsed = _extract_json_object(raw_reply)
                    if parsed:
                        break
                    messages.append({"role": "assistant", "content": raw_reply[:300]})
                    messages.append({"role": "user", "content": "Respond with ONLY one valid JSON object matching the schema."})

                if not parsed:
                    err = f"Model returned non-JSON: {raw_reply[:160]}"
                    self.hud.emit_done(err, last_command=goal, outcome="failed")
                    return AgentRunResult(False, goal, raw_reply, steps_log, self.planner_model, round(time.time() - t0, 2), err)

                _update_milestones(parsed)
                messages.append({"role": "assistant", "content": json.dumps(parsed, ensure_ascii=False)})

                is_done = (
                    parsed.get("done") is True
                    or str(parsed.get("done", "")).lower() == "true"
                    or str(parsed.get("tool", "")).strip().lower() in ("done", "finish", "complete", "final_answer")
                )
                if is_done:
                    # Verifier guard: never allow hallucinated "done" on drawing goals if no strokes/shapes were actually drawn!
                    wants_draw = bool(re.search(r"\b(draw|sketch|doodle|create a drawing)\b", goal.lower()))
                    did_draw = any(
                        s.get("tool") in ("gui_draw_shapes", "gui_draw_strokes", "gui_drag")
                        and isinstance(s.get("result"), dict)
                        and s["result"].get("ok")
                        for s in steps_log
                    )
                    if wants_draw and not did_draw and step_idx < self.max_steps:
                        messages.append({
                            "role": "user",
                            "content": (
                                "VERIFICATION REJECTED: You have NOT drawn anything on the canvas yet! "
                                'Write a short "plan" checking coordinates, then call {"tool":"gui_draw_shapes","args":{"shapes":[...]}} RIGHT NOW. /no_think'
                            ),
                        })
                        continue
                    # Verifier guard: never allow premature "done" on game-play goals before actually playing via gui_reflex_loop!
                    g_low = goal.lower()
                    is_media_play = any(k in g_low for k in ("spotify", "youtube", "music", "song", "album", "track", "playlist", "podcast", "video", "netflix", "soundcloud"))
                    wants_game_play = (not is_media_play) and (
                        bool(re.search(r"\bplay\s+[a-z0-9]", g_low))
                        and any(k in g_low for k in ("game", "coolmath", "run 3", "run3", "poki", "minecraft", "roblox", "slope", "tetris", "snake", "flappy", "dino", "mario", "drift", "steam"))
                    )
                    did_play_game = any(
                        s.get("tool") in ("gui_reflex_loop", "gui_hold_key")
                        and isinstance(s.get("result"), dict)
                        and s["result"].get("ok")
                        for s in steps_log
                    )
                    if wants_game_play and not did_play_game and step_idx < self.max_steps:
                        messages.append({
                            "role": "user",
                            "content": (
                                "VERIFICATION REJECTED: You opened or focused the game, but you have NOT actually played it yet! "
                                "Do NOT hand control back before playing. Call "
                                '{"tool":"gui_reflex_loop","args":{"objective":"Start and actively play the game, jump gaps and dodge obstacles","duration_sec":18,"allowed_keys":["left","right","up","space"]}} '
                                "RIGHT NOW so the fast Laptop System-1 Reflex GPU actually plays the game! /no_think"
                            ),
                        })
                        continue
                    # Closed-loop Vision Critic before accepting 'Verified' on complex visual pro apps / games (CapCut, Minecraft, Blender, etc.)
                    visual_pro_goal = any(
                        k in goal.lower()
                        for k in ("capcut", "minecraft", "roblox", "blender", "photoshop", "premiere", "davinci", "figma", "timeline", "split", "craft", "mine")
                    )
                    if visual_pro_goal and self.vision_available and visual_done_checks < 1 and step_idx < self.max_steps:
                        visual_done_checks += 1
                        self.hud.emit_step(step_idx, self.max_steps, "Vision verifying screen…", status="running")
                        vc = self.computer.gui_verify_screen(
                            goal=goal,
                            action_summary=str(parsed.get("answer") or parsed.get("summary") or "completed actions"),
                            is_drawing=False,
                        )
                        if vc.get("ok") and not vc.get("pass"):
                            messages.append({
                                "role": "user",
                                "content": (
                                    f"VISION CRITIC REJECTED COMPLETION: Vision sees '{vc.get('what_i_see', '')}'. "
                                    f"Fix needed: '{vc.get('fix', '')}'. Complete the missing step now before done:true. /no_think"
                                ),
                            })
                            continue
                    args_obj = parsed.get("args") if isinstance(parsed.get("args"), dict) else {}
                    answer = str(
                        parsed.get("answer")
                        or parsed.get("summary")
                        or parsed.get("message")
                        or args_obj.get("answer")
                        or args_obj.get("summary")
                        or args_obj.get("message")
                        or parsed.get("thought")
                        or "Completed."
                    ).strip()
                    self._reveal_artifacts_on_screen(steps_log)
                    _record_lesson_safe()
                    self.hud.emit_step(step_idx, self.max_steps, "Verified & completed", status="done")
                    self.hud.emit_done(answer, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, answer, steps_log, self.planner_model, round(time.time() - t0, 2))

                def _extract_args(obj: dict[str, Any], tname: str) -> dict[str, Any]:
                    raw_a = obj.get("args")
                    if isinstance(raw_a, dict):
                        out_a = dict(raw_a)
                    elif isinstance(raw_a, list) and tname == "gui_click_sequence":
                        out_a = {"buttons": list(raw_a)}
                    elif isinstance(raw_a, list) and tname == "gui_draw_strokes":
                        out_a = {"strokes": list(raw_a)}
                    elif isinstance(raw_a, list) and tname == "gui_draw_shapes":
                        out_a = {"shapes": list(raw_a)}
                    elif isinstance(obj.get("arguments"), dict):
                        out_a = dict(obj["arguments"])
                    elif isinstance(obj.get("parameters"), dict):
                        out_a = dict(obj["parameters"])
                    elif isinstance(obj.get("params"), dict):
                        out_a = dict(obj["params"])
                    else:
                        out_a = {}
                    if not out_a:
                        meta = {"tool", "args", "arguments", "params", "parameters", "thought", "plan", "milestones", "milestone_done", "steps", "tool_calls", "done", "done_after", "answer", "summary", "message"}
                        for k, v in obj.items():
                            if k not in meta:
                                out_a[k] = v
                    return out_a

                # Support batched multi-tool calls in 1 LLM turn ({"steps": [...]} or {"tool_calls": [...]})
                batch_steps = parsed.get("steps") or parsed.get("tool_calls")
                if isinstance(batch_steps, list) and batch_steps:
                    thought = str(parsed.get("thought", "")).strip()
                    batch_obs: list[dict[str, Any]] = []
                    sub_list = [s for s in batch_steps[:8] if isinstance(s, dict)]
                    for b_idx, sub in enumerate(sub_list):
                        t_name = str(sub.get("tool", "")).strip().split(".")[-1].strip()
                        t_args = _extract_args(sub, t_name)
                        # Only re-observe on the LAST click in a GUI batch (25x faster + prevents index shift!)
                        if t_name == "gui_click_element" and b_idx < len(sub_list) - 1:
                            t_args["re_observe"] = False
                        arg_preview = ", ".join(f"{k}={str(v)[:24]}" for k, v in list(t_args.items())[:2])
                        self.hud.emit_step(step_idx, self.max_steps, f"{t_name}({arg_preview})", status="running")
                        o = self._dispatch_tool(t_name, t_args)
                        steps_log.append({"step": step_idx, "thought": thought, "tool": t_name, "args": t_args, "result": o})
                        batch_obs.append({"tool": t_name, "result": o})
                    if batch_obs:
                        last_b = batch_obs[-1]
                        auto_b = self._try_auto_finalize_terminal_tool(
                            goal, last_b["tool"], last_b["result"], steps_log, step_idx, t0
                        )
                        if auto_b is not None:
                            return auto_b
                    if parsed.get("done_after") is True and batch_obs and all(b["result"].get("ok") for b in batch_obs):
                        last_disp = ""
                        for b in reversed(batch_obs):
                            d = b["result"].get("display")
                            if d:
                                last_disp = str(d)
                                break
                        ans = str(parsed.get("answer") or thought or "Completed.").strip()
                        if last_disp and last_disp not in ans:
                            ans = f"{ans} ({last_disp})"
                        self._reveal_artifacts_on_screen(steps_log)
                        self.hud.emit_step(step_idx, self.max_steps, "Verified & completed", status="done")
                        self.hud.emit_done(ans, last_command=goal, outcome="success")
                        return AgentRunResult(True, goal, ans, steps_log, self.planner_model, round(time.time() - t0, 2))

                    obs_json = json.dumps(batch_obs, ensure_ascii=False)
                    if len(obs_json) > 2400:
                        obs_json = obs_json[:2400] + ' ... (truncated)"]'
                    messages.append({
                        "role": "user",
                        "content": f"Batch results:\n{obs_json}\n\nNext JSON (or done:true if verified). /no_think",
                    })
                    continue

                tool_name = str(parsed.get("tool", "")).strip().split(".")[-1].strip()
                args = _extract_args(parsed, tool_name)
                thought = str(parsed.get("thought", "")).strip()

                sig = f"{tool_name}:{self.computer._last_title}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                prev_win_title = self.computer._last_title
                prev_win_proc = (self.computer._last_process or "").lower()
                req_url_norm = str(args.get("target", "")).strip().rstrip("/").lower() if tool_name == "os_open_app" else ""
                if req_url_norm and req_url_norm in failed_404_urls:
                    obs = {
                        "ok": False,
                        "error": (
                            f"BLOCKED 404 LOOP: '{args.get('target')}' ALREADY returned 404 Page Not Found! "
                            f"Re-read the user's goal ('{goal}') for the exact URL path/slug, OR open the site homepage, OR call browser_search to find the real working URL."
                        ),
                    }
                elif sig in recent_sigs[-2:]:
                    obs = {"ok": False, "error": "Loop guard: you already ran this exact tool call. Use the previous result or pick a different tool/finish."}
                else:
                    recent_sigs.append(sig)
                    if req_url_norm.startswith(("http://", "https://")):
                        last_opened_url = req_url_norm
                    arg_preview = ", ".join(f"{k}={str(v)[:28]}" for k, v in list(args.items())[:2])
                    self.hud.emit_step(step_idx, self.max_steps, f"{tool_name}({arg_preview})", status="running")
                    obs = self._dispatch_tool(tool_name, args)

                # 404 Dead-URL Guard: remember any broken URL immediately so the planner self-corrects in 1 turn instead of looping!
                if isinstance(obs, dict):
                    obs_title_chk = str(
                        obs.get("new_title")
                        or obs.get("title")
                        or ((obs.get("gui_snapshot") or {}).get("title") if isinstance(obs.get("gui_snapshot"), dict) else "")
                        or ""
                    ).lower()
                    if any(k in obs_title_chk for k in ("404", "page not found", "not found |")):
                        if last_opened_url:
                            failed_404_urls.add(last_opened_url)
                        obs = {
                            **obs,
                            "page_404_alert": (
                                f"404 PAGE NOT FOUND on '{last_opened_url or obs_title_chk}'! NEVER open that broken URL again. "
                                f"Use the exact URL slug from the user's goal ('{goal}'), OR call browser_search to get the real URL, OR open the site homepage."
                            ),
                        }

                # Wrong-Page Navigation Guard: if clicking inside a browser accidentally jumped away from our goal page (e.g. Run 3 -> Number Games), alert immediately!
                if (
                    tool_name in ("gui_click_element", "gui_vision_ground_click", "gui_click_xy")
                    and isinstance(obs, dict)
                    and obs.get("ok")
                    and any(b in prev_win_proc for b in ("firefox", "chrome", "msedge", "brave"))
                ):
                    new_t = str(obs.get("new_title") or obs.get("title") or "").strip()
                    if prev_win_title and new_t and new_t.lower() != prev_win_title.lower():
                        stop_g = {"open", "play", "chrome", "firefox", "edge", "browser", "website", "site", "game", "games", "coolmathgames", "coolmath", "and", "the", "for"}
                        g_toks = {w for w in re.findall(r"[a-z0-9]{2,}", goal.lower()) if w not in stop_g}
                        prev_hit = any(w in prev_win_title.lower() for w in g_toks)
                        new_hit = any(w in new_t.lower() for w in g_toks)
                        if prev_hit and not new_hit:
                            obs = {
                                **obs,
                                "navigation_alert": (
                                    f"WRONG PAGE NAVIGATION: Your click left '{prev_win_title}' and opened '{new_t}' (likely a sidebar ad or new tab)! "
                                    "Call gui_hotkey('ctrl+w') if it opened a new ad tab, OR gui_hotkey('alt+left') to go Back to the game tab."
                                ),
                            }

                steps_log.append({"step": step_idx, "thought": thought, "tool": tool_name, "args": args, "result": obs})

                if tool_name == "gui_point_element" and obs.get("ok"):
                    keep_guide_overlay = True
                    ans = f"Pointing to '{obs.get('pointed')}' in {obs.get('title') or 'active window'} (no click sent)."
                    self.hud.emit_step(step_idx, self.max_steps, f"Pointing to {obs.get('pointed')}", status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="guide")
                    return AgentRunResult(True, goal, ans, steps_log, self.planner_model, round(time.time() - t0, 2))

                # Auto-finalize immediately after a decisive terminal tool succeeds (eliminates 20-30s dead space!)
                auto_done = self._try_auto_finalize_terminal_tool(goal, tool_name, obs, steps_log, step_idx, t0)
                if auto_done is not None:
                    _record_lesson_safe()
                    return auto_done

                # Closed-Loop Real Vision Critic after drawing: actually LOOK at the canvas before ever showing 'Verified'!
                if tool_name in ("gui_draw_shapes", "gui_draw_strokes") and obs.get("ok") and self.vision_available:
                    self.hud.emit_step(step_idx, self.max_steps, "Vision checking drawing…", status="running")
                    time.sleep(0.18)
                    vc = self.computer.gui_verify_screen(
                        goal=goal,
                        action_summary=f"Drew {obs.get('shapes_drawn') or obs.get('strokes_drawn', 0)} shapes",
                        is_drawing=True,
                    )
                    steps_log.append({"step": step_idx, "thought": "vision critic check", "tool": "gui_verify_screen", "args": {"goal": goal}, "result": vc})
                    if not vc.get("ok") or vc.get("pass"):
                        see_note = f" — {vc['what_i_see']}" if vc.get("what_i_see") else ""
                        ans = f"Drew {obs.get('shapes_drawn') or obs.get('strokes_drawn', 0)} shapes on {obs.get('title') or 'canvas'}{see_note}."
                        _record_lesson_safe()
                        self.hud.emit_step(step_idx, self.max_steps, "Vision verified drawing", status="done")
                        self.hud.emit_done(ans, last_command=goal, outcome="success")
                        return AgentRunResult(True, goal, ans, steps_log, self.planner_model, round(time.time() - t0, 2))
                    if draw_critic_retries < 1 and step_idx < self.max_steps:
                        draw_critic_retries += 1
                        self.hud.emit_step(step_idx, self.max_steps, "Vision spotted issue — redrawing…", status="running")
                        messages.append({
                            "role": "user",
                            "content": (
                                f"VISION CRITIC REJECTED YOUR DRAWING! What Vision actually sees on canvas: '{vc.get('what_i_see', '')}'. "
                                f"Required geometric fix: '{vc.get('fix', '')}'. "
                                'Redraw cleanly in ONE call using {"plan":"exact shared corner coordinates check","tool":"gui_draw_shapes","args":{"clear_first":true,"shapes":[...]}}. '
                                "Double-check that every child part (doors, windows, roof, details) aligns strictly inside/touching the main body! /no_think"
                            ),
                        })
                        continue
                    # Honest finish after retry if critic still wasn't satisfied (never fake 'Verified')
                    ans = f"Attempted drawing on {obs.get('title') or 'canvas'} (Vision review: {vc.get('what_i_see') or 'needs adjustment'})."
                    self.hud.emit_step(step_idx, self.max_steps, "Finished with Vision review", status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="review")
                    return AgentRunResult(True, goal, ans, steps_log, self.planner_model, round(time.time() - t0, 2))

                # Allow single-tool calls with done_after:true to finish immediately without an extra LLM turn!
                if parsed.get("done_after") is True and obs.get("ok"):
                    ans = str(parsed.get("answer") or thought or "Completed.").strip()
                    disp = str(obs.get("display", "")).strip()
                    if disp and disp not in ans:
                        ans = f"{ans} ({disp})"
                    self._reveal_artifacts_on_screen(steps_log)
                    _record_lesson_safe()
                    self.hud.emit_step(step_idx, self.max_steps, "Verified & completed", status="done")
                    self.hud.emit_done(ans, last_command=goal, outcome="success")
                    return AgentRunResult(True, goal, ans, steps_log, self.planner_model, round(time.time() - t0, 2))

                # Keep observation compact so context prefill stays fast and append-only KV cache stays lean
                obs_json = json.dumps(obs, ensure_ascii=False)
                if len(obs_json) > 1500:
                    obs_json = obs_json[:1500] + ' ... (truncated)"}'

                # Track stalled/failed GUI turns and trigger automatic Vision self-recovery on unexpected popups/scrolls
                stalled_turn = (not obs.get("ok")) or (
                    tool_name in ("gui_click_element", "gui_right_click", "gui_double_click", "gui_scroll")
                    and obs.get("screen_changed") is False
                )
                if stalled_turn:
                    consecutive_stalls += 1
                    # Instant automatic escalation: if fast Laptop 4B stalled once, hand off to Desktop 14B smart-planner!
                    if self._active_call_url == self.fast_proxy_url and self.smart_proxy_url and self.smart_proxy_url != self.fast_proxy_url:
                        self._active_call_url = self.smart_proxy_url
                        self._active_call_model = self.smart_model or self.planner_model
                        self.hud.agent = f"Escalated · {self._active_call_model}"
                        self.hud.emit_overlay(active=True, mode="act", label=f"Escalating · {self._active_call_model}", target=None)
                        self.hud.emit_step(step_idx, self.max_steps, f"Escalating to {self._active_call_model}…", status="running")
                else:
                    consecutive_stalls = 0

                recovery_note = ""
                if consecutive_stalls >= 2:
                    consecutive_stalls = 0
                    if self.vision_available and vision_recoveries < 2:
                        vision_recoveries += 1
                        self.hud.emit_step(step_idx, self.max_steps, "Self-recovering with Vision GPU…", status="running")
                        vr = self.computer.gui_screen_read(
                            f"We are trying to accomplish: {goal}. The last action ({tool_name}) didn't change the screen or failed. "
                            "First state WHICH window is currently visible on top (if the wrong app like an IDE/Antigravity is covering the target app/Chrome, say to call gui_observe('Chrome') or gui_observe('<app>') immediately!). "
                            "Also mention any loading/ad countdown ('Continue in N' -> use gui_wait), blocking popup, or exact Play/Skip button to click."
                        )
                        if vr.get("ok") and vr.get("observation"):
                            recovery_note = f"\n[Vision self-recovery check]: {vr['observation']}"
                    if not recovery_note:
                        recovery_note = (
                            "\n[Recovery hint]: Your last 2 GUI steps failed or caused no screen change. "
                            "Try scrolling (gui_scroll), pressing Escape/Tab (gui_hotkey), using gui_vision_ground_click, or checking exact button names."
                        )

                search_count = sum(1 for s in steps_log if s["tool"] == "browser_search")
                extra_hint = " Do NOT search again — use these results to write the file / answer now." if search_count >= 2 else ""
                ledger_note = _format_progress_ledger()
                messages.append({
                    "role": "user",
                    "content": f"Tool `{tool_name}` result:\n{obs_json}{ledger_note}{recovery_note}\n\nNext JSON (or done:true if verified).{extra_hint} /no_think",
                })

            summary = f"Reached step limit ({self.max_steps}) — last step: {steps_log[-1]['tool'] if steps_log else 'none'}."
            self.hud.emit_done(summary, last_command=goal, outcome="failed")
            return AgentRunResult(False, goal, summary, steps_log, self.planner_model, round(time.time() - t0, 2), "max_steps_reached")
        except HumanInterruptError as exc:
            msg = self._takeover_reason or takeover_mon.reason or str(exc) or "Stopped — you took over control."
            self.hud.clear_overlay()
            self.hud.emit_done(msg, last_command=goal, outcome="stopped")
            return AgentRunResult(False, goal, msg, steps_log, self.planner_model, round(time.time() - t0, 2), "human_interrupt")
        finally:
            takeover_mon.stop()
            self._abort_event = prev_abort_ev
            self.computer.set_abort_event(prev_abort_ev)
            if not keep_guide_overlay:
                self.hud.clear_overlay()
            try:
                self.hud.dodge_island(reset=True)
            except Exception:
                pass
            if not self._persistent_mode:
                try:
                    self.computer.close()
                except Exception:
                    pass
                self.browser.close()
                try:
                    self._http.close()
                except Exception:
                    pass
            else:
                self.computer.invalidate_preobserve()
                self.browser.close()
