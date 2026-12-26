#!/usr/bin/env python3
"""
OnionMint 3-Machine Heterogeneous Parallel Swarm Orchestrator & Live Visual Co-Creation Studio.

Every computer contributes something VISIBLE to the SAME finished creation:
  - Preset 1: Living Pixel City (Connected to Live Hardware Telemetry!)
      * Desktop (3x GTX 1070/1070 Ti, 24 GB)   -> District 1: Downtown Skyscrapers & Elevated Rail
      * Laptop  (RTX 3050 Ti, 4 GB)            -> District 2: Neon Harbor, Weather & Nightlife
      * Chromebox (OnionMint OS USB, 15.5 GB)  -> District 3: Power Grid, City Name & Lore
      * LIVE BLACKOUT: Polls real hardware `/api/swarm/ping` every 1.5s — unplug a machine and
        its entire district flickers and goes pitch dark in real time while the others stay lit!
  - Preset 2: 3-Machine Exploded 3D Camera + Instant Pixel Photo
      * Desktop   -> 3D camera body & exploded multi-element lens geometry (JSON)
      * Laptop    -> Instant 16x12 pixel-art photograph & color palette (JSON)
      * Chromebox -> Brand identity, finish material & engraved model code (JSON)
  - Preset 3: Playable Retro Neon Space-Shooter (ONION DEFENDER)

Measures real aggregate output tokens against actual elapsed wall-clock seconds
(never fabricates throughput when token counts are unavailable).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import html
import http.server
import json
from pathlib import Path
import queue
import re
import threading
import time
import urllib.request
from typing import Any, Callable


@dataclass
class SwarmNodeConfig:
    slot: str           # "desktop" | "laptop" | "chromebox"
    label: str          # Display name
    hardware: str       # e.g. "3x GTX 1070/1070 Ti (24 GB)"
    base_url: str       # e.g. "http://10.0.0.212:11492"
    model: str          # OpenAI model id
    role_title: str     # e.g. "District 1 Architect (30B MoE)"
    api_key: str = "onionmint"


SWARM_PRESETS: dict[str, dict[str, Any]] = {
    "living-city": {
        "title": "Living Pixel City (Unplug a Machine -> District Blackout)",
        "mode": "living-city",
        "tagline": "All 3 computers co-design ONE animated pixel city. Every 1.5s the city polls real hardware telemetry — unplug your Chromebox USB and District 3 snaps into a live blackout while Desktop & Laptop stay lit.",
        "tasks": {
            "desktop": {
                "role": "District 1 · Downtown Skyline & Metro (30B MoE)",
                "system": "Output ONLY valid minified JSON with no markdown or prose. /no_think",
                "prompt": (
                    "Design District 1 (Downtown Core) of a retro cyberpunk pixel-art city. "
                    "Return ONLY JSON with keys: "
                    "\"district_name\" (2-3 words), \"accent\" (bright hex like \"#9ef6c6\"), "
                    "\"rail_line\" (short train name), "
                    "\"towers\" (array of 6 objects each with \"name\", \"floors\" integer 7..16, \"width\" integer 24..44, "
                    "\"style\" one of \"spire\"|\"stepped\"|\"cyber\"|\"arch\", \"sign\" short 4-8 char rooftop neon text)."
                ),
                "max_tokens": 520,
            },
            "laptop": {
                "role": "District 2 · Neon Harbor, Weather & Nightlife (4B GPU)",
                "system": "Output ONLY valid minified JSON with no markdown or prose. /no_think",
                "prompt": (
                    "Design District 2 (Neon Waterfront & Nightlife) of a retro pixel-art city. "
                    "Return ONLY JSON with keys: "
                    "\"district_name\" (2-3 words), \"accent\" (neon hex like \"#38bdf8\"), "
                    "\"sky_top\" (dark hex), \"sky_bottom\" (deep twilight hex), "
                    "\"weather\" (one of \"rain\"|\"stars\"|\"neon-fog\"), \"billboard\" (short punchy 2-4 word neon slogan), "
                    "\"buildings\" (array of 5 objects each with \"name\", \"floors\" integer 5..12, \"width\" integer 24..40, \"sign\" 4-8 chars)."
                ),
                "max_tokens": 360,
            },
            "chromebox": {
                "role": "District 3 · Power Grid, City Identity & Lore (1.5B USB)",
                "system": "Output ONLY valid minified JSON. Keep it short. /no_think",
                "prompt": (
                    "Return ONLY minified JSON for District 3 (Power Grid) of a cyberpunk pixel city with keys: "
                    "\"city_name\" (2 words), \"district_name\" (2 words), \"accent\" (warm amber/coral hex like \"#fbbf24\"), "
                    "\"plant_name\" (2 words), \"grid_mw\" (integer 400..990), \"motto\" (4-6 words)."
                ),
                "max_tokens": 110,
            },
        },
    },
    "camera-3d": {
        "title": "3-Machine Co-Designed 3D Camera + Instant Pixel Photo",
        "mode": "camera-3d",
        "tagline": "Desktop engineers the 3D exploded lens & body geometry · Laptop paints the 16x12 instant pixel photograph · Chromebox creates the camera brand, engraving & material finish.",
        "tasks": {
            "desktop": {
                "role": "3D Mechanical & Lens Engineer (30B MoE)",
                "system": "Output ONLY valid minified JSON with no markdown or prose. /no_think",
                "prompt": (
                    "Design the 3D mechanical geometry of a flagship retro-futuristic mirrorless camera. "
                    "Return ONLY JSON with keys: "
                    "\"body_w\" (float 3.2..4.2), \"body_h\" (float 2.0..2.6), \"body_d\" (float 1.1..1.5), "
                    "\"lens_rings\" (array of 4 objects with \"label\", \"radius\" 0.55..0.95, \"depth\" 0.25..0.55, \"color\" hex), "
                    "\"dials\" (array of 3 objects with \"label\", \"radius\" 0.16..0.32, \"height\" 0.16..0.3), "
                    "\"focal_label\" (e.g. \"35mm f/1.4 APO\"), \"shutter_spec\" (e.g. \"1/8000s TITANIUM\")."
                ),
                "max_tokens": 480,
            },
            "laptop": {
                "role": "Visual Designer & Instant Pixel Photo Artist (4B GPU)",
                "system": "Output ONLY valid minified JSON with no markdown or prose. /no_think",
                "prompt": (
                    "Paint a crisp 12-row by 16-column retro pixel-art instant photograph (a glowing neon mountain sunset over water). "
                    "Return ONLY JSON with keys: \"photo_title\" (2-4 words), "
                    "\"palette\" (object mapping characters \".\", \"S\", \"M\", \"N\", \"W\", \"G\" to hex colors), "
                    "\"pixels\" (array of exactly 12 strings, each exactly 16 characters using only . S M N W G)."
                ),
                "max_tokens": 420,
            },
            "chromebox": {
                "role": "Product Identity & Material Director (1.5B USB)",
                "system": "Output ONLY valid minified JSON. Keep it short. /no_think",
                "prompt": (
                    "Return ONLY minified JSON for a luxury retro-cyber camera identity with keys: "
                    "\"brand\" (1 word), \"model_code\" (e.g. \"OM-X1\"), "
                    "\"body_hex\" (dark metallic hex), \"accent_hex\" (bright hex), \"engraving\" (3-5 words)."
                ),
                "max_tokens": 95,
            },
        },
    },
    "playable-game": {
        "title": "Playable Retro Neon Space-Shooter (ONION DEFENDER)",
        "mode": "html-game",
        "tagline": "Desktop builds the complete playable HTML5 game · Laptop writes the viral launch copy & tuning · Chromebox writes the QA checklist — all 3 streaming at once.",
        "tasks": {
            "desktop": {
                "role": "Lead Game Engineer (30B MoE)",
                "system": "You are a senior HTML5 Canvas game engineer. Output ONLY a complete, compact (~110-150 lines), immediately playable single-file HTML5 game inside one ```html ... ``` fenced block. No external assets, no prose outside the code block. Crisp neon mint (#9ef6c6) on obsidian (#090a0c) arcade aesthetic, WASD/Arrows + Spacebar shooting (preventDefault on Arrow/Space), auto-start or click/Space to start, enemy waves, particle explosions, score HUD, instant restart on R/Enter, and ALWAYS finish cleanly with </script></body></html>. /no_think",
                "prompt": "Build a complete playable retro neon space-shooter game called ONION DEFENDER in one compact self-contained HTML file (under 150 lines) with Canvas 2D (800x480), smooth ship movement (WASD/Arrows + Space to shoot), enemy waves, particle explosions, score/lives HUD, and instant restart on R or Enter.",
                "max_tokens": 3200,
            },
            "laptop": {
                "role": "Product & Launch Writer (4B GPU)",
                "system": "You are a sharp indie game marketer and game feel designer. Be punchy, concise, and structured. /no_think",
                "prompt": "For the retro neon HTML5 space-shooter ONION DEFENDER just built in parallel on our Desktop GPU, write: (1) a 1-sentence Hacker News / itch.io hook, (2) 3 game-feel tuning tips (hitstop, screen shake, wave curve), and (3) a 3-bullet README feature list.",
                "max_tokens": 360,
            },
            "chromebox": {
                "role": "QA & Edge-Case Auditor (1.5B–3B Bare-Metal USB)",
                "system": "You are a ruthless QA engineer. Output 4 short bullet points only. /no_think",
                "prompt": "Write 4 short QA test bullets for an HTML5 Canvas space-shooter (ONION DEFENDER): keyboard scroll-locking, hitbox fairness, collision cleanup, and restart reset.",
                "max_tokens": 110,
            },
        },
    },
}


def build_custom_swarm_tasks(goal: str) -> dict[str, dict[str, Any]]:
    """Split any custom user prompt into 3 parallel specialist tracks."""
    clean = str(goal or "").strip() or "Build a local-first developer utility"
    low = clean.lower()
    is_web_or_3d = any(
        kw in low
        for kw in ("site", "website", "webpage", "web app", "html", "3d", "game", "canvas", "model", "visualizer", "dashboard", "animation", "page", "app")
    )
    if is_web_or_3d:
        desktop_sys = (
            "You are a senior creative web/WebGL engineer. Output ONLY one complete, self-contained single-file HTML document "
            "inside a single ```html ... ``` fenced block. Rules: "
            "(1) NEVER use bare ES imports like `import * as THREE from 'three'` and NEVER reference external .glb/.gltf/.obj/image files. "
            "(2) For 3D models/scenes, load classic UMD Three.js via `<script src=\"https://unpkg.com/three@0.146.0/build/three.min.js\"></script>` "
            "and construct the ENTIRE 3D model procedurally out of Three.js primitives (SphereGeometry, ConeGeometry, CylinderGeometry, TorusGeometry, BoxGeometry, etc.) "
            "with studio lighting, vibrant materials, smooth idle animation, and mouse-drag orbit rotation so it renders visibly on frame 1. "
            "(3) Keep it crisp (~140-200 lines) and ALWAYS close cleanly with </script></body></html>. /no_think"
        )
        desktop_prompt = (
            f"Build a complete, interactive, immediately visible single-file HTML site for: {clean}. "
            "Construct any 3D subject procedurally using Three.js primitives (no external asset files), with drag-to-rotate controls and clean dark UI HUD."
        )
        desktop_max = 3200
    else:
        desktop_sys = "You are a principal engineer. Deliver the core technical solution or working code concisely. /no_think"
        desktop_prompt = f"Primary engineering deliverable for: {clean}"
        desktop_max = 1800
    return {
        "desktop": {
            "role": "Lead Engineer (30B MoE)",
            "system": desktop_sys,
            "prompt": desktop_prompt,
            "max_tokens": desktop_max,
        },
        "laptop": {
            "role": "Product & UX Strategist (4B GPU)",
            "system": "You are a crisp product lead. Deliver UX flow, positioning, and quickstart docs concisely. /no_think",
            "prompt": f"Write the user experience outline, sharp 1-sentence pitch, and 3-step quickstart for: {clean}",
            "max_tokens": 320,
        },
        "chromebox": {
            "role": "QA & Security Reviewer (1.5B–3B USB)",
            "system": "You are a pragmatic QA & security auditor. 4 short bullets only. /no_think",
            "prompt": f"List the top 4 edge cases and verification checks for: {clean}",
            "max_tokens": 110,
        },
    }


def extract_html_preview(text: str) -> str:
    """Extract a clean playable HTML document from fenced ```html ... ``` or raw HTML output."""
    raw = str(text or "")
    m = re.search(r"```(?:html)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    cand = m.group(1).strip() if m else raw
    low = cand.lower()
    start = low.find("<!doctype html")
    if start < 0:
        start = low.find("<html")
    if start >= 0:
        cand = cand[start:]
        end = cand.lower().rfind("</html>")
        if end >= 0:
            cand = cand[: end + len("</html>")]
        if "<script" in cand.lower() and "</script>" not in cand.lower():
            return ""
        return cand.strip()
    if m and ("<canvas" in low or "<body" in low or "<div" in low):
        if "<script" in low and "</script>" not in low:
            return ""
        return cand.strip()
    return ""


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Safely parse the first JSON object from model output (tolerating code fences or trailing text)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    if m:
        raw = m.group(1).strip()
    i = raw.find("{")
    j = raw.rfind("}")
    if i < 0 or j <= i:
        return None
    snippet = raw[i : j + 1]
    try:
        parsed = json.loads(snippet)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        # Remove trailing commas before } or ] and retry once
        cleaned = re.sub(r",\s*([}\]])", r"\1", snippet)
        try:
            parsed = json.loads(cleaned)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None


def stream_single_node(
    node: SwarmNodeConfig,
    task: dict[str, Any],
    on_event: Callable[[dict[str, Any]], None] | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Stream one OpenAI `/v1/chat/completions` request against `node`, emitting live token & tok/s events."""
    url = node.base_url.rstrip("/") + "/v1/chat/completions"
    payload = json.dumps(
        {
            "model": node.model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.4,
            "top_p": 0.85,
            "max_tokens": int(task.get("max_tokens") or 400),
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": str(task.get("system") or "Be concise.")},
                {"role": "user", "content": str(task.get("prompt") or "")},
            ],
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {node.api_key or 'onionmint'}",
        "X-OnionMint-Lan-Auth": "lan-public",
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    t0 = time.perf_counter()
    t_first: float | None = None
    sse_tokens = 0
    usage_tokens: int | None = None
    timings_tps: float | None = None
    pieces: list[str] = []

    if on_event:
        on_event(
            {
                "type": "node_start",
                "slot": node.slot,
                "label": node.label,
                "hardware": node.hardware,
                "model": node.model,
                "role": str(task.get("role") or node.role_title),
            }
        )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                if isinstance(obj.get("usage"), dict) and obj["usage"].get("completion_tokens"):
                    usage_tokens = int(obj["usage"]["completion_tokens"])
                if isinstance(obj.get("timings"), dict) and obj["timings"].get("predicted_per_second"):
                    timings_tps = float(obj["timings"]["predicted_per_second"])
                choices = obj.get("choices") or []
                if choices:
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content") or ""
                    if piece:
                        now = time.perf_counter()
                        if t_first is None:
                            t_first = now
                        sse_tokens += 1
                        pieces.append(piece)
                        gen_s = max(0.05, now - t_first)
                        live_tps = sse_tokens / gen_s
                        if on_event:
                            on_event(
                                {
                                    "type": "token",
                                    "slot": node.slot,
                                    "text": piece,
                                    "tokens": sse_tokens,
                                    "tok_s": round(live_tps, 2),
                                }
                            )
    except Exception as exc:
        err_res = {
            "slot": node.slot,
            "label": node.label,
            "hardware": node.hardware,
            "model": node.model,
            "ok": False,
            "error": str(exc),
            "tokens": sse_tokens,
            "tokens_reported": usage_tokens is not None or sse_tokens > 0,
            "decode_tok_s": 0.0,
            "ttft_ms": 0.0,
            "wall_s": round(time.perf_counter() - t0, 3),
            "text": "".join(pieces),
        }
        if on_event:
            on_event({"type": "node_error", **err_res})
        return err_res

    t_end = time.perf_counter()
    full_text = "".join(pieces)
    tokens_reported = (usage_tokens is not None) or (sse_tokens > 0)
    tok_count = usage_tokens if usage_tokens is not None else sse_tokens
    ttft_ms = (t_first - t0) * 1000.0 if t_first else (t_end - t0) * 1000.0
    gen_s = max(0.001, (t_end - t_first) if t_first else (t_end - t0))
    decode_tps = timings_tps if timings_tps is not None else ((tok_count / gen_s) if tokens_reported else 0.0)
    res = {
        "slot": node.slot,
        "label": node.label,
        "hardware": node.hardware,
        "model": node.model,
        "ok": True,
        "tokens": tok_count,
        "tokens_reported": tokens_reported,
        "decode_tok_s": round(decode_tps, 2) if tokens_reported else None,
        "ttft_ms": round(ttft_ms, 1),
        "wall_s": round(t_end - t0, 3),
        "text": full_text,
        "json_data": extract_json_object(full_text),
        "html_preview": extract_html_preview(full_text),
    }
    if on_event:
        on_event({"type": "node_done", **res})
    return res


def run_parallel_swarm(
    nodes: list[SwarmNodeConfig],
    tasks_by_slot: dict[str, dict[str, Any]],
    *,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Execute all configured nodes simultaneously and return exact elapsed cluster throughput."""
    t_start = time.perf_counter()
    active_nodes = [n for n in nodes if n.slot in tasks_by_slot and n.base_url.strip()]
    results: dict[str, dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=max(1, len(active_nodes))) as pool:
        futs = {
            pool.submit(stream_single_node, node, tasks_by_slot[node.slot], on_event, timeout): node.slot
            for node in active_nodes
        }
        for fut in as_completed(futs):
            slot = futs[fut]
            results[slot] = fut.result()

    wall_s = max(0.001, time.perf_counter() - t_start)
    reported_nodes = [r for r in results.values() if r.get("ok") and r.get("tokens_reported")]
    total_tokens = sum(int(r.get("tokens") or 0) for r in reported_nodes)
    sum_decode_tps = sum(float(r.get("decode_tok_s") or 0.0) for r in reported_nodes)
    aggregate_wall_tps = (total_tokens / wall_s) if reported_nodes else None
    summary = {
        "wall_s": round(wall_s, 3),
        "total_tokens": total_tokens,
        "tokens_available": bool(reported_nodes),
        "combined_decode_tok_s": round(sum_decode_tps, 2) if reported_nodes else None,
        "aggregate_wall_tok_s": round(aggregate_wall_tps, 2) if aggregate_wall_tps is not None else None,
        "nodes_ok": sum(1 for r in results.values() if r.get("ok")),
        "nodes_total": len(active_nodes),
        "nodes": results,
    }
    if on_event:
        on_event({"type": "swarm_done", **{k: v for k, v in summary.items() if k != "nodes"}})
    return summary


SWARM_DEMO_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OnionMint · 3-Machine Living Pixel City & Co-Creation Studio</title>
<style>
  :root{--bg:#07090b;--card:#101418;--line:#222830;--ink:#f4f7f5;--muted:#8d99a2;--mint:#9ef6c6;--sky:#38bdf8;--amber:#fbbf24;--err:#f87171;--mono:ui-monospace,SFMono-Regular,Consolas,monospace;--sans:system-ui,-apple-system,Segoe UI,sans-serif}
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--ink);font-family:var(--sans);padding:18px;min-height:100vh}
  .wrap{max-width:1380px;margin:0 auto;display:grid;gap:14px}
  .top{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:14px;padding:16px 20px;background:var(--card);border:1px solid var(--line);border-radius:14px}
  .brand{display:grid;gap:4px}
  .brand small{font:700 11px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--mint)}
  .brand h1{font-size:clamp(1.15rem,2.2vw,1.65rem);letter-spacing:-.03em}
  .meters{display:flex;gap:10px;flex-wrap:wrap}
  .speedo{display:flex;align-items:baseline;gap:10px;padding:9px 15px;background:#0b1712;border:1px solid #2b604b;border-radius:12px}
  .speedo.alt{background:#0c141d;border-color:#264a6b}
  .speedo b{font:800 clamp(1.6rem,2.8vw,2.4rem)/1 var(--mono);color:var(--mint)}
  .speedo.alt b{color:var(--sky)}
  .speedo span{font:600 10.5px/1.25 var(--mono);color:#bfead4;text-transform:uppercase}
  .speedo.alt span{color:#bae6fd}

  /* Main Visual Stage (Opens with the finished creation!) */
  .stage-card{background:var(--card);border:1px solid #2a333c;border-radius:16px;overflow:hidden;display:grid}
  .stage-bar{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;padding:12px 16px;border-bottom:1px solid var(--line);background:#0b0e12}
  .stage-title{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .stage-title strong{font:700 13px var(--mono);color:var(--mint);letter-spacing:.04em}
  .stage-title span{font:12px var(--mono);color:var(--muted)}
  .stage-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
  .stage-viewport{position:relative;background:#05070a;min-height:430px;display:flex;align-items:center;justify-content:center;overflow:hidden}
  .stage-viewport.is-vertical{max-width:430px;margin:14px auto;aspect-ratio:9/16;min-height:680px;border:2px solid #2c3540;border-radius:20px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
  #cityCanvas{width:100%;height:460px;display:block;image-rendering:pixelated;background:#060810}
  .stage-viewport.is-vertical #cityCanvas{height:100%}
  #cameraWrap{display:none;width:100%;height:460px;position:relative}
  .stage-viewport.is-vertical #cameraWrap{height:100%}
  #cameraCanvas{width:100%;height:100%;display:block}
  .cam-hud{position:absolute;left:14px;right:14px;bottom:14px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;background:rgba(8,11,15,.82);backdrop-filter:blur(8px);border:1px solid #27323c;padding:10px 14px;border-radius:12px;font:12px var(--mono)}
  .cam-hud label{display:flex;align-items:center;gap:8px;color:#d6e4de}
  .cam-hud input[type=range]{width:140px;accent-color:var(--mint)}
  .polaroid{position:absolute;top:16px;right:16px;width:196px;background:#f4f4ee;color:#111;padding:10px 10px 18px;border-radius:6px;box-shadow:0 16px 40px rgba(0,0,0,.65);transform:translateY(-140%) rotate(3deg);transition:transform .55s cubic-bezier(.22,1,.36,1);z-index:5}
  .polaroid.is-shown{transform:translateY(0) rotate(2deg)}
  .polaroid canvas{width:100%;aspect-ratio:4/3;image-rendering:pixelated;background:#0b0e14;display:block;border-radius:2px}
  .polaroid small{display:block;margin-top:8px;font:700 11px var(--mono);text-align:center;color:#222}
  .flash{position:absolute;inset:0;background:#fff;opacity:0;pointer-events:none;transition:opacity .28s ease-out;z-index:6}
  .flash.is-on{opacity:.9;transition:none}
  .blackout-banner{position:absolute;top:14px;left:50%;transform:translateX(-50%);background:rgba(153,27,27,.92);border:1px solid #f87171;color:#fff;padding:8px 16px;border-radius:999px;font:700 12px var(--mono);letter-spacing:.05em;display:none;z-index:5;box-shadow:0 0 24px rgba(248,113,113,.45);white-space:nowrap}
  .blackout-banner.is-on{display:block;animation:pulseRed 1.1s infinite}
  @keyframes pulseRed{0%,100%{opacity:1}50%{opacity:.55}}

  .controls{display:grid;gap:11px;padding:14px 18px;background:var(--card);border:1px solid var(--line);border-radius:14px}
  .presets{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  .btn{cursor:pointer;border:1px solid var(--line);background:#181d22;color:var(--ink);padding:8px 13px;border-radius:8px;font:700 12.5px/1 var(--sans);transition:.15s}
  .btn:hover{border-color:var(--mint);color:var(--mint)}
  .btn.primary{background:var(--mint);color:#06150e;border-color:var(--mint)}
  .btn.primary:hover{background:#c5ffdf;color:#06150e}
  .btn.danger{border-color:#7f1d1d;background:#261010;color:#fca5a5}
  .btn.danger.is-active{background:#991b1b;color:#fff;border-color:#f87171}
  .btn.is-active{border-color:var(--mint);background:#10291f;color:var(--mint)}
  .btn:disabled{opacity:.5;cursor:not-allowed}
  .row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
  .cfg{display:grid;gap:4px;font:11px var(--mono);color:var(--muted)}
  .cfg input{background:#07090b;border:1px solid #2b3138;color:var(--ink);padding:6px 8px;border-radius:7px;font:11.5px var(--mono);width:100%}
  .prompt-row{display:flex;gap:10px;flex-wrap:wrap}
  .prompt-row input{flex:1;min-width:260px;background:#07090b;border:1px solid #303740;color:var(--ink);padding:9px 12px;border-radius:8px;font:13.5px var(--sans)}
  .grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
  .pane{background:var(--card);border:1px solid var(--line);border-radius:14px;display:flex;flex-direction:column;min-height:240px;overflow:hidden}
  .pane.is-blackout{border-color:#7f1d1d;box-shadow:inset 0 0 30px rgba(248,113,113,.08)}
  .pane-head{padding:12px 14px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
  .pane-head h2{font-size:14px}
  .pane-head small{display:block;font:11px/1.35 var(--mono);color:var(--muted);margin-top:2px}
  .tps{font:700 17px/1 var(--mono);color:var(--mint);white-space:nowrap;text-align:right}
  .tps span{display:block;font-size:10px;color:var(--muted);margin-top:3px;font-weight:400}
  .pill{display:inline-flex;align-items:center;gap:6px;margin-top:6px;padding:3px 8px;border-radius:999px;font:700 10px/1 var(--mono);letter-spacing:.03em;border:1px solid var(--line);background:#171b1f;color:var(--muted)}
  .pill::before{content:"";width:7px;height:7px;border-radius:50%;background:var(--muted)}
  .pill.is-online{border-color:#2e6650;background:#0d2119;color:var(--mint)}
  .pill.is-online::before{background:var(--mint);box-shadow:0 0 8px var(--mint)}
  .pill.is-offline{border-color:#7f1d1d;background:#261010;color:#fca5a5}
  .pill.is-offline::before{background:#f87171}
  .pane-out{flex:1;padding:11px 14px;font:11.5px/1.5 var(--mono);color:#c7d4ce;white-space:pre-wrap;overflow:auto;max-height:220px;word-break:break-word}
  .status-line{font:12px var(--mono);color:var(--muted)}
  .game-box{display:none;background:var(--card);border:1px solid #2e6650;border-radius:14px;padding:14px;gap:10px}
  .game-box.is-open{display:grid}
  .game-box iframe{width:100%;height:500px;border:1px solid var(--line);border-radius:10px;background:#000}
  @media(max-width:980px){.grid,.row{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <small>OnionMint · 3-Machine Visible Co-Creation Studio</small>
      <h1>3 Old Computers · 1 Prompt · Live Hardware-Powered Creation</h1>
    </div>
    <div class="meters">
      <div class="speedo">
        <b id="wallTps">0.0</b>
        <span>Elapsed Wall<br>Aggregate tok/s</span>
      </div>
      <div class="speedo alt">
        <b id="totalTps">0.0</b>
        <span>Combined<br>Decode tok/s</span>
      </div>
    </div>
  </header>

  <!-- HERO LIVE STAGE: opens straight on the visual creation! -->
  <section class="stage-card" id="stageCard">
    <div class="stage-bar">
      <div class="stage-title">
        <strong id="stageBadge">LIVE PIXEL CITY · REAL HARDWARE POWER GRID</strong>
        <span id="stageSubtitle">Each machine powers a district — unplug any box and its district goes dark in real time</span>
      </div>
      <div class="stage-actions">
        <button class="btn" id="verticalBtn">9:16 TikTok View</button>
        <button class="btn danger" id="simChromeboxBtn" title="Test the blackout effect before physically unplugging the Chromebox USB">Test Unplug: Chromebox</button>
        <button class="btn danger" id="simLaptopBtn" title="Test blackout on Laptop district">Test Unplug: Laptop</button>
      </div>
    </div>
    <div class="stage-viewport" id="stageViewport">
      <div class="blackout-banner" id="blackoutBanner"></div>
      <canvas id="cityCanvas" width="1200" height="460"></canvas>
      <div id="cameraWrap">
        <canvas id="cameraCanvas"></canvas>
        <div class="flash" id="camFlash"></div>
        <div class="polaroid" id="camPolaroid">
          <canvas id="photoCanvas" width="160" height="120"></canvas>
          <small id="photoTitle">ONIONMINT INSTANT</small>
        </div>
        <div class="cam-hud">
          <label>Explode Lens <input id="explodeSlider" type="range" min="0" max="100" value="0"> <span id="explodeVal">0%</span></label>
          <span id="camMeta" style="color:var(--mint)">OM-X1 · 35mm f/1.4</span>
          <button class="btn primary" id="shutterBtn">Snap Shutter (Instant Pixel Photo)</button>
        </div>
      </div>
    </div>
  </section>

  <section class="controls">
    <div class="presets">
      <button class="btn is-active" data-preset="living-city">1. Living Pixel City (Hardware Blackout)</button>
      <button class="btn" data-preset="camera-3d">2. 3D Exploded Camera + Pixel Photo</button>
      <button class="btn" data-preset="playable-game">3. Playable HTML5 Game (ONION DEFENDER)</button>
      <button class="btn primary" id="runBtn">Fire All 3 Machines Simultaneously</button>
      <button class="btn" id="playGameBtn" style="display:none">Play Generated HTML5 Game / Preview</button>
    </div>
    <div class="prompt-row">
      <input id="customGoal" placeholder="Optional custom prompt (leave blank to run selected 3-machine co-creation preset above)">
    </div>
    <div class="row">
      <label class="cfg">Desktop (District 1 / 3D Geometry · 3× GTX 1070/1070 Ti)
        <input id="urlDesktop" value="__DESKTOP_URL__">
        <input id="modDesktop" value="__DESKTOP_MODEL__">
      </label>
      <label class="cfg">Laptop (District 2 / Pixel Art · RTX 3050 Ti 4 GB)
        <input id="urlLaptop" value="__LAPTOP_URL__">
        <input id="modLaptop" value="__LAPTOP_MODEL__">
      </label>
      <label class="cfg">Chromebox (District 3 / Identity · OnionMint OS USB)
        <input id="urlChromebox" value="__CHROMEBOX_URL__">
        <input id="modChromebox" value="__CHROMEBOX_MODEL__">
      </label>
    </div>
    <div class="status-line" id="swarmStatus">Polling real hardware every 1.5s… Click "Fire All 3 Machines Simultaneously" to co-design live.</div>
  </section>

  <section class="grid">
    <article class="pane" id="paneDesktop">
      <div class="pane-head">
        <div><h2>Desktop · District 1 (3× GTX 1070/1070 Ti)</h2><small id="roleDesktop">Downtown Skyline & Transit / 3D Geometry</small><span class="pill" id="pillDesktop">CHECKING…</span></div>
        <div class="tps"><span id="tpsDesktop">—</span><span>tok/s</span></div>
      </div>
      <div class="pane-out" id="outDesktop">Ready to generate District 1…</div>
    </article>
    <article class="pane" id="paneLaptop">
      <div class="pane-head">
        <div><h2>Laptop · District 2 (RTX 3050 Ti)</h2><small id="roleLaptop">Neon Harbor & Weather / Pixel Artwork</small><span class="pill" id="pillLaptop">CHECKING…</span></div>
        <div class="tps"><span id="tpsLaptop">—</span><span>tok/s</span></div>
      </div>
      <div class="pane-out" id="outLaptop">Ready to generate District 2…</div>
    </article>
    <article class="pane" id="paneChromebox">
      <div class="pane-head">
        <div><h2>Chromebox · District 3 (OnionMint OS USB)</h2><small id="roleChromebox">Power Grid, City Name & Lore / Identity</small><span class="pill" id="pillChromebox">CHECKING…</span></div>
        <div class="tps"><span id="tpsChromebox">—</span><span>tok/s</span></div>
      </div>
      <div class="pane-out" id="outChromebox">Ready to generate District 3…</div>
    </article>
  </section>

  <section class="game-box" id="gameBox">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <strong style="font-family:var(--mono);color:var(--mint)">LIVE GENERATED SITE / GAME PREVIEW (CLICK INSIDE FOR CONTROLS)</strong>
      <div style="display:flex;gap:8px">
        <button class="btn" id="openTabGameBtn">Open Fullscreen Tab</button>
        <button class="btn" id="closeGameBtn">Close</button>
      </div>
    </div>
    <iframe id="gameFrame" sandbox="allow-scripts allow-same-origin allow-pointer-lock" tabindex="0"></iframe>
  </section>
</div>

<script src="https://unpkg.com/three@0.146.0/build/three.min.js"></script>
<script>
const $ = s => document.querySelector(s);
let activePreset = 'living-city';
let lastHtmlPreview = '';
let runStartMs = 0;
const liveRates = { desktop: 0, laptop: 0, chromebox: 0 };
const liveToks  = { desktop: 0, laptop: 0, chromebox: 0 };
const realOnline = { desktop: true, laptop: true, chromebox: true };
const simOffline = { desktop: false, laptop: false, chromebox: false };
const powerLevel = { desktop: 1, laptop: 1, chromebox: 1 };
const flickerUntil = { desktop: 0, laptop: 0, chromebox: 0 };
const prevPowered = { desktop: true, laptop: true, chromebox: true };

// Default rich city state (immediately visible on load, live-replaced by your 3 models when fired!)
const cityState = {
  cityName: 'ONIONMINT METRO',
  motto: 'THREE OLD BOXES · ONE LIVING GRID',
  skyTop: '#050814',
  skyBottom: '#141e38',
  weather: 'rain',
  billboard: 'ZERO CLOUD · 100% LOCAL',
  railLine: 'MINT EXPRESS',
  d1: {
    name: 'PASCAL SPIRE CORE',
    accent: '#9ef6c6',
    towers: [
      { name: 'GTX-1070A', floors: 13, width: 38, style: 'spire', sign: 'CUDA-0' },
      { name: 'TENSOR', floors: 16, width: 44, style: 'cyber', sign: '30B-MOE' },
      { name: 'PASCAL', floors: 11, width: 32, style: 'stepped', sign: 'VRAM' },
      { name: 'NEXUS', floors: 15, width: 42, style: 'spire', sign: 'MINT' },
      { name: 'CORE-X', floors: 10, width: 34, style: 'arch', sign: 'LAN' },
      { name: 'APEX', floors: 14, width: 36, style: 'cyber', sign: '24GB' }
    ]
  },
  d2: {
    name: 'NEON HARBOR',
    accent: '#38bdf8',
    buildings: [
      { name: 'PIER-4', floors: 9, width: 36, sign: '3050Ti' },
      { name: 'ARCADE', floors: 12, width: 42, sign: 'PIXEL' },
      { name: 'LOUNGE', floors: 8, width: 34, sign: '4B-GPU' },
      { name: 'DOCK-9', floors: 10, width: 38, sign: '56 TPS' },
      { name: 'BEACON', floors: 13, width: 36, sign: 'PORT' }
    ]
  },
  d3: {
    name: 'USB POWER GRID',
    accent: '#fbbf24',
    plantName: 'AMNESIC REACTOR',
    gridMw: 780
  }
};

// Default 3D Camera state (live-replaced by all 3 models when Preset 2 runs!)
const camState = {
  brand: 'ONIONMINT',
  modelCode: 'OM-X1',
  bodyHex: '#1c2228',
  accentHex: '#9ef6c6',
  engraving: '3-MACHINE CO-DESIGN',
  focalLabel: '35mm f/1.4 APO',
  shutterSpec: '1/8000s TITANIUM',
  bodyW: 3.6, bodyH: 2.2, bodyD: 1.25,
  lensRings: [
    { label: 'Mount', radius: 0.92, depth: 0.30, color: '#2b323b' },
    { label: 'Focus', radius: 0.86, depth: 0.45, color: '#171c22' },
    { label: 'Accent', radius: 0.82, depth: 0.16, color: '#9ef6c6' },
    { label: 'Hood', radius: 0.88, depth: 0.38, color: '#111519' }
  ],
  dials: [
    { label: 'ISO', radius: 0.24, height: 0.22 },
    { label: 'SS', radius: 0.28, height: 0.26 },
    { label: 'EXP', radius: 0.19, height: 0.18 }
  ],
  photoTitle: 'NEON MOUNTAIN DAWN',
  palette: { '.':'#0b1021', 'S':'#fb7185', 'M':'#312e81', 'N':'#9ef6c6', 'W':'#1e3a5f', 'G':'#fbbf24' },
  pixels: [
    '................',
    '......GGGG......',
    '.....GGGGGG.....',
    '....SSGGGGSS....',
    '...SSSSGGSSSS...',
    '..MM..SSSS..MM..',
    '.MMMM..SS..MMMM.',
    'MMMMMMNNNNMMMMMM',
    'WWWWWWNNNNWWWWWW',
    'WWNNNNWWWWNNNNWW',
    'WWWWWWWWWWWWWWWW',
    'NNNNWWWWWWWWNNNN'
  ]
};

function isPowered(slot) {
  return realOnline[slot] && !simOffline[slot];
}

function setStageMode(mode) {
  const showCity = (mode === 'living-city');
  const showCam  = (mode === 'camera-3d');
  $('#cityCanvas').style.display = showCity ? 'block' : 'none';
  $('#cameraWrap').style.display = showCam ? 'block' : 'none';
  $('#stageCard').style.display = (showCity || showCam) ? 'grid' : 'none';
  $('#simChromeboxBtn').style.display = showCity ? 'inline-block' : 'none';
  $('#simLaptopBtn').style.display = showCity ? 'inline-block' : 'none';
  if (showCity) {
    $('#stageBadge').textContent = 'LIVE PIXEL CITY · REAL HARDWARE POWER GRID';
    $('#stageSubtitle').textContent = 'Desktop = District 1 · Laptop = District 2 · Chromebox USB = District 3 (unplug any box -> live blackout)';
  } else if (showCam) {
    $('#stageBadge').textContent = '3-MACHINE EXPLODED 3D CAMERA · LIVE THREE.JS STAGE';
    $('#stageSubtitle').textContent = 'Drag to orbit · Slide to explode lens assembly · Click Shutter for Laptop-designed pixel photo';
    initOrRebuildCamera3D();
  }
}

document.querySelectorAll('[data-preset]').forEach(b => {
  b.addEventListener('click', () => {
    activePreset = b.dataset.preset;
    document.querySelectorAll('[data-preset]').forEach(x => x.classList.toggle('is-active', x === b));
    setStageMode(activePreset);
  });
});

$('#verticalBtn').addEventListener('click', () => {
  $('#stageViewport').classList.toggle('is-vertical');
  $('#verticalBtn').classList.toggle('is-active');
  if (activePreset === 'camera-3d') resizeCamera3D();
});

function toggleSim(slot, btnSel) {
  simOffline[slot] = !simOffline[slot];
  $(btnSel).classList.toggle('is-active', simOffline[slot]);
  updatePowerTransitions();
}
$('#simChromeboxBtn').addEventListener('click', () => toggleSim('chromebox', '#simChromeboxBtn'));
$('#simLaptopBtn').addEventListener('click', () => toggleSim('laptop', '#simLaptopBtn'));

function updatePowerTransitions() {
  const now = performance.now();
  const darkNames = [];
  ['desktop', 'laptop', 'chromebox'].forEach((slot, idx) => {
    const p = isPowered(slot);
    if (p !== prevPowered[slot]) {
      flickerUntil[slot] = now + 900;
      prevPowered[slot] = p;
    }
    const cap = slot[0].toUpperCase() + slot.slice(1);
    $('#pane' + cap).classList.toggle('is-blackout', !p);
    if (!p) {
      const tag = simOffline[slot] ? '(TEST UNPLUG)' : '(HARDWARE OFFLINE)';
      const labels = ['DISTRICT 1 · DESKTOP', 'DISTRICT 2 · LAPTOP', 'DISTRICT 3 · CHROMEBOX USB'];
      darkNames.push(`${labels[idx]} ${tag}`);
    }
  });
  const banner = $('#blackoutBanner');
  if (darkNames.length > 0 && activePreset === 'living-city') {
    banner.textContent = '⚡ POWER LOSS BLACKOUT: ' + darkNames.join('  |  ');
    banner.classList.add('is-on');
  } else {
    banner.classList.remove('is-on');
  }
}

/* ==================== LIVING PIXEL CITY RENDERER ==================== */
const cityCanvas = $('#cityCanvas');
const ctx = cityCanvas.getContext('2d');
const stars = Array.from({length: 90}, () => ({ x: Math.random(), y: Math.random() * 0.45, phase: Math.random() * 6.28, sz: Math.random() < 0.25 ? 2 : 1 }));
const raindrops = Array.from({length: 110}, () => ({ x: Math.random(), y: Math.random(), sp: 0.4 + Math.random() * 0.6 }));
const cars = Array.from({length: 16}, (_, i) => ({ x: (i / 16), dir: i % 2 === 0 ? 1 : -1, sp: 0.03 + Math.random() * 0.04, col: i % 3 === 0 ? '#9ef6c6' : (i % 3 === 1 ? '#38bdf8' : '#fbbf24') }));
let trainX = 0;

function drawLivingCity(ts) {
  requestAnimationFrame(drawLivingCity);
  if (activePreset !== 'living-city') return;

  const W = cityCanvas.width;
  const H = cityCanvas.height;
  const horizon = Math.floor(H * 0.74);
  const roadY = horizon;
  const waterY = Math.floor(H * 0.84);

  // Smooth power transitions with dramatic electrical flicker
  ['desktop', 'laptop', 'chromebox'].forEach(slot => {
    const target = isPowered(slot) ? 1 : 0;
    if (ts < flickerUntil[slot]) {
      powerLevel[slot] = Math.random() < (target ? 0.65 : 0.35) ? 0.9 : 0.05;
    } else {
      powerLevel[slot] += (target - powerLevel[slot]) * 0.14;
    }
  });

  // Sky gradient
  const sky = ctx.createLinearGradient(0, 0, 0, horizon);
  sky.addColorStop(0, cityState.skyTop || '#050814');
  sky.addColorStop(1, cityState.skyBottom || '#141e38');
  ctx.fillStyle = sky;
  ctx.fillRect(0, 0, W, horizon);

  // Moon / glowing orb
  ctx.fillStyle = 'rgba(158, 246, 198, 0.10)';
  ctx.beginPath(); ctx.arc(W * 0.52, H * 0.19, 44, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = '#d9fceb';
  ctx.fillRect(Math.floor(W * 0.52) - 14, Math.floor(H * 0.19) - 14, 28, 28);

  // Stars
  stars.forEach(st => {
    const a = 0.35 + 0.65 * Math.abs(Math.sin(ts * 0.0018 + st.phase));
    ctx.fillStyle = `rgba(220,245,255,${a.toFixed(2)})`;
    ctx.fillRect(Math.floor(st.x * W), Math.floor(st.y * H), st.sz * 2, st.sz * 2);
  });

  // City Title Header in sky
  ctx.font = 'bold 14px ui-monospace, Consolas, monospace';
  ctx.fillStyle = '#e2f7ee';
  ctx.fillText(`${cityState.cityName}  //  ${cityState.motto}`, 18, 24);

  // 3 District Zones: [0..400] Desktop, [400..800] Laptop, [800..1200] Chromebox
  const zones = [
    { slot: 'desktop',   x0: 12,  x1: 392, title: `D1 · ${cityState.d1.name}`, hw: 'DESKTOP · 3× GTX 1070/Ti', accent: cityState.d1.accent || '#9ef6c6' },
    { slot: 'laptop',    x0: 408, x1: 792, title: `D2 · ${cityState.d2.name}`, hw: 'LAPTOP · RTX 3050 Ti', accent: cityState.d2.accent || '#38bdf8' },
    { slot: 'chromebox', x0: 808, x1: 1188, title: `D3 · ${cityState.d3.name}`, hw: 'CHROMEBOX · ONIONMINT OS USB', accent: cityState.d3.accent || '#fbbf24' }
  ];

  // Subtle ambient district sky glow when powered
  zones.forEach(z => {
    const p = powerLevel[z.slot];
    if (p > 0.08) {
      const g = ctx.createRadialGradient((z.x0 + z.x1) / 2, horizon, 20, (z.x0 + z.x1) / 2, horizon, 210);
      g.addColorStop(0, z.accent + '2e');
      g.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.fillStyle = g;
      ctx.fillRect(z.x0 - 20, 40, (z.x1 - z.x0) + 40, horizon - 40);
    }
  });

  // Helper to draw a pixel building
  function drawBuilding(bx, bw, floors, accent, sign, style, p, seed) {
    const bh = Math.min(255, Math.max(64, floors * 15));
    const by = horizon - bh;
    // Silhouette body
    ctx.fillStyle = p > 0.2 ? '#111824' : '#080a0e';
    ctx.fillRect(bx, by, bw, bh);
    ctx.strokeStyle = p > 0.2 ? '#233143' : '#111419';
    ctx.lineWidth = 2;
    ctx.strokeRect(bx + 1, by + 1, bw - 2, bh - 2);

    // Spire or stepped roof
    if (style === 'spire') {
      ctx.fillStyle = p > 0.2 ? '#233143' : '#101318';
      ctx.fillRect(bx + Math.floor(bw / 2) - 2, by - 22, 4, 22);
      // Blinking beacon (accent when lit, RED emergency when blackout!)
      const blink = Math.sin(ts * 0.006 + seed) > 0;
      ctx.fillStyle = p > 0.2 ? (blink ? accent : '#334155') : (blink ? '#ef4444' : '#3b0a0a');
      ctx.fillRect(bx + Math.floor(bw / 2) - 3, by - 26, 6, 6);
    } else if (style === 'stepped') {
      ctx.fillStyle = p > 0.2 ? '#172231' : '#0a0c10';
      ctx.fillRect(bx + 6, by - 12, bw - 12, 12);
    } else if (p <= 0.2) {
      // Emergency red roof pulse during blackout
      if (Math.sin(ts * 0.005 + seed) > 0.2) {
        ctx.fillStyle = '#dc2626';
        ctx.fillRect(bx + bw - 8, by - 5, 5, 5);
      }
    }

    // Pixel windows
    const cols = Math.max(2, Math.floor((bw - 10) / 8));
    const rows = Math.max(3, Math.floor((bh - 16) / 11));
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const h = ((seed * 31 + r * 17 + c * 13) % 100);
        const lit = h < 62;
        if (p > 0.2 && lit) {
          ctx.fillStyle = h < 14 ? accent : (h < 28 ? '#fde68a' : '#dbeafe');
          ctx.globalAlpha = Math.min(1, p * 0.92);
          ctx.fillRect(bx + 6 + c * 8, by + 10 + r * 11, 5, 6);
          ctx.globalAlpha = 1;
        } else {
          ctx.fillStyle = '#0c1118';
          ctx.fillRect(bx + 6 + c * 8, by + 10 + r * 11, 5, 6);
        }
      }
    }

    // Rooftop neon sign
    if (sign && p > 0.25) {
      ctx.font = 'bold 9px ui-monospace, Consolas, monospace';
      const sw = Math.min(bw + 10, sign.length * 6 + 8);
      const sx = bx + Math.floor((bw - sw) / 2);
      ctx.fillStyle = 'rgba(6,10,16,0.9)';
      ctx.fillRect(sx, by - 14, sw, 12);
      ctx.strokeStyle = accent;
      ctx.lineWidth = 1;
      ctx.strokeRect(sx, by - 14, sw, 12);
      ctx.fillStyle = accent;
      ctx.fillText(String(sign).slice(0, 7), sx + 4, by - 5);
    }
  }

  // DISTRICT 1: Desktop Skyscrapers
  const p1 = powerLevel.desktop;
  let curX = 20;
  (cityState.d1.towers || []).slice(0, 6).forEach((t, i) => {
    const bw = Math.max(36, Math.min(56, Number(t.width) || 44));
    drawBuilding(curX, bw, Number(t.floors) || 12, cityState.d1.accent || '#9ef6c6', t.sign || t.name, t.style || 'spire', p1, i + 1);
    curX += bw + 14;
  });

  // DISTRICT 2: Laptop Neon Harbor
  const p2 = powerLevel.laptop;
  curX = 418;
  (cityState.d2.buildings || []).slice(0, 5).forEach((b, i) => {
    const bw = Math.max(46, Math.min(64, Number(b.width) || 54));
    drawBuilding(curX, bw, Number(b.floors) || 9, cityState.d2.accent || '#38bdf8', b.sign || b.name, i % 2 === 0 ? 'cyber' : 'stepped', p2, i + 20);
    curX += bw + 18;
  });
  // Harbor Billboard
  if (p2 > 0.25) {
    ctx.fillStyle = '#0a1420';
    ctx.fillRect(468, 72, 260, 26);
    ctx.strokeStyle = cityState.d2.accent || '#38bdf8';
    ctx.lineWidth = 2;
    ctx.strokeRect(468, 72, 260, 26);
    ctx.font = 'bold 12px ui-monospace, Consolas, monospace';
    ctx.fillStyle = cityState.d2.accent || '#38bdf8';
    ctx.fillText(String(cityState.billboard || 'ONIONMINT HARBOR').slice(0, 28), 482, 89);
  }

  // DISTRICT 3: Chromebox Power Grid & Reactor Towers
  const p3 = powerLevel.chromebox;
  const d3Buildings = [
    { floors: 8,  width: 50, sign: 'USB-OS', style: 'stepped' },
    { floors: 13, width: 66, sign: String(cityState.d3.plantName || 'GRID').slice(0, 7), style: 'spire' },
    { floors: 10, width: 52, sign: `${cityState.d3.gridMw || 780}MW`, style: 'cyber' },
    { floors: 7,  width: 48, sign: '15.5GB', style: 'stepped' },
    { floors: 11, width: 54, sign: 'AMNESIC', style: 'spire' }
  ];
  curX = 820;
  d3Buildings.forEach((b, i) => {
    drawBuilding(curX, b.width, b.floors, cityState.d3.accent || '#fbbf24', b.sign, b.style, p3, i + 50);
    curX += b.width + 16;
  });

  // High-voltage transmission lines linking District 3 -> District 2 -> District 1
  ctx.strokeStyle = (p3 > 0.2 && p2 > 0.2) ? 'rgba(251,191,36,0.55)' : '#231616';
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(860, horizon - 115);
  ctx.quadraticCurveTo(660, horizon - 75, 480, horizon - 110);
  ctx.quadraticCurveTo(320, horizon - 70, 180, horizon - 125);
  ctx.stroke();

  // Energy pulse packets travelling along grid when Chromebox is online
  if (p3 > 0.35) {
    for (let k = 0; k < 4; k++) {
      const t = ((ts * 0.00035 + k * 0.25) % 1);
      const px = 860 - t * 680;
      const py = horizon - 102 + Math.sin(t * Math.PI * 2) * 14;
      ctx.fillStyle = '#fef08a';
      ctx.fillRect(px - 3, py - 3, 6, 6);
    }
  } else if (ts < flickerUntil.chromebox) {
    // Sparks when unplugged!
    for (let s = 0; s < 14; s++) {
      ctx.fillStyle = s % 2 === 0 ? '#fbbf24' : '#f87171';
      ctx.fillRect(830 + Math.random() * 320, horizon - 160 + Math.random() * 140, 4, 4);
    }
  }

  // Elevated Monorail Track + Moving Neon Train
  const railY = horizon - 38;
  ctx.fillStyle = '#18202c';
  ctx.fillRect(0, railY, W, 6);
  for (let x = 20; x < W; x += 68) {
    ctx.fillStyle = '#131922';
    ctx.fillRect(x, railY + 6, 6, 32);
  }
  const railActive = (p1 > 0.2 || p2 > 0.2);
  if (railActive) trainX = (trainX + 2.6) % (W + 160);
  const tx = Math.floor(trainX) - 120;
  ctx.fillStyle = railActive ? '#0f172a' : '#090b0f';
  ctx.fillRect(tx, railY - 12, 92, 12);
  ctx.fillStyle = railActive ? '#9ef6c6' : '#334155';
  for (let w = 6; w < 82; w += 14) ctx.fillRect(tx + w, railY - 9, 9, 5);

  // Street + Streetlamps + Moving Pixel Cars
  ctx.fillStyle = '#0d1117';
  ctx.fillRect(0, roadY, W, waterY - roadY);
  ctx.fillStyle = '#252f3d';
  for (let x = 8; x < W; x += 28) ctx.fillRect(x, roadY + 21, 14, 2);

  cars.forEach(c => {
    const cx = c.x * W;
    const zSlot = cx < 400 ? 'desktop' : (cx < 800 ? 'laptop' : 'chromebox');
    const zp = powerLevel[zSlot];
    c.x = (c.x + c.dir * c.sp * (zp > 0.2 ? 0.016 : 0.003) + 1) % 1;
    const drawX = Math.floor(c.x * W);
    const drawY = c.dir > 0 ? roadY + 9 : roadY + 28;
    ctx.fillStyle = zp > 0.2 ? c.col : '#334155';
    ctx.fillRect(drawX, drawY, 12, 5);
    if (zp > 0.2) {
      ctx.fillStyle = '#fff';
      ctx.fillRect(c.dir > 0 ? drawX + 11 : drawX - 2, drawY + 1, 3, 3);
    }
  });

  // Water reflection strip at bottom
  ctx.fillStyle = '#060c18';
  ctx.fillRect(0, waterY, W, H - waterY);
  zones.forEach(z => {
    const p = powerLevel[z.slot];
    if (p > 0.2) {
      for (let i = 0; i < 18; i++) {
        const rx = z.x0 + 16 + ((i * 23) % (z.x1 - z.x0 - 32));
        const ry = waterY + 8 + ((i * 11) % (H - waterY - 14));
        const rw = 12 + Math.sin(ts * 0.004 + i) * 6;
        ctx.fillStyle = z.accent;
        ctx.globalAlpha = 0.25 * p;
        ctx.fillRect(rx, ry, rw, 3);
        ctx.globalAlpha = 1;
      }
    }
  });

  // Neon rain overlay
  if (cityState.weather === 'rain') {
    ctx.fillStyle = 'rgba(148, 226, 255, 0.22)';
    raindrops.forEach(rd => {
      rd.y = (rd.y + rd.sp * 0.018) % 1;
      ctx.fillRect(Math.floor(rd.x * W), Math.floor(rd.y * horizon), 1, 9);
    });
  }

  // District Bottom Status Badges (Live Power / Blackout Readout)
  zones.forEach(z => {
    const p = powerLevel[z.slot];
    const online = p > 0.25;
    const bx = z.x0 + 4;
    const by = H - 36;
    ctx.fillStyle = online ? 'rgba(9, 19, 15, 0.88)' : 'rgba(48, 10, 10, 0.92)';
    ctx.fillRect(bx, by, 372, 28);
    ctx.strokeStyle = online ? z.accent : '#ef4444';
    ctx.lineWidth = 1.5;
    ctx.strokeRect(bx, by, 372, 28);
    ctx.fillStyle = online ? z.accent : '#ef4444';
    ctx.fillRect(bx + 9, by + 10, 8, 8);
    ctx.font = 'bold 11px ui-monospace, Consolas, monospace';
    ctx.fillStyle = online ? '#f0fdf4' : '#fecaca';
    const stText = online ? `${z.title} · ONLINE` : `${z.title} · ⚡ BLACKOUT`;
    ctx.fillText(stText.slice(0, 34), bx + 24, by + 18);
    ctx.fillStyle = online ? '#94a3b8' : '#fca5a5';
    ctx.font = '10px ui-monospace, Consolas, monospace';
    ctx.fillText(z.hw, bx + 245, by + 18);
  });
}
requestAnimationFrame(drawLivingCity);

/* ==================== 3-MACHINE EXPLODED 3D CAMERA STAGE ==================== */
let camRenderer = null, camScene = null, camCamera = null, camRoot = null;
let lensGroups = [];
let camDrag = false, camPrevX = 0, camPrevY = 0, camRotY = 0.45, camRotX = 0.16;

function renderPixelPolaroid() {
  const pc = $('#photoCanvas');
  const pctx = pc.getContext('2d');
  const rows = camState.pixels || [];
  const pal = camState.palette || {};
  pctx.fillStyle = '#0b1021';
  pctx.fillRect(0, 0, pc.width, pc.height);
  const cw = pc.width / 16;
  const ch = pc.height / Math.max(1, rows.length);
  rows.forEach((row, r) => {
    for (let c = 0; c < Math.min(16, row.length); c++) {
      pctx.fillStyle = pal[row[c]] || '#1e293b';
      pctx.fillRect(c * cw, r * ch, cw + 0.5, ch + 0.5);
    }
  });
  $('#photoTitle').textContent = `${camState.photoTitle || 'INSTANT'} · ${camState.brand}`;
}

function initOrRebuildCamera3D() {
  if (typeof THREE === 'undefined') return;
  const canvas = $('#cameraCanvas');
  if (!camRenderer) {
    camRenderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true });
    camRenderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
    camScene = new THREE.Scene();
    camCamera = new THREE.PerspectiveCamera(42, 16 / 9, 0.1, 100);
    camCamera.position.set(0, 0.6, 6.4);
    const amb = new THREE.AmbientLight(0xffffff, 0.7);
    const key = new THREE.DirectionalLight(0xdffef0, 1.35); key.position.set(5, 6, 7);
    const rim = new THREE.DirectionalLight(0x38bdf8, 0.9); rim.position.set(-5, 3, -5);
    camScene.add(amb, key, rim);

    canvas.addEventListener('pointerdown', e => { camDrag = true; camPrevX = e.clientX; camPrevY = e.clientY; });
    window.addEventListener('pointerup', () => { camDrag = false; });
    window.addEventListener('pointermove', e => {
      if (!camDrag) return;
      camRotY += (e.clientX - camPrevX) * 0.01;
      camRotX = Math.max(-0.8, Math.min(0.8, camRotX + (e.clientY - camPrevY) * 0.01));
      camPrevX = e.clientX; camPrevY = e.clientY;
    });
    const animateCam = () => {
      requestAnimationFrame(animateCam);
      if (activePreset !== 'camera-3d' || !camRoot) return;
      if (!camDrag) camRotY += 0.0055;
      camRoot.rotation.y = camRotY;
      camRoot.rotation.x = camRotX;
      const ex = Number($('#explodeSlider').value || 0) / 100;
      lensGroups.forEach((g, idx) => { g.position.z = g.userData.baseZ + ex * (idx + 1) * 0.62; });
      camRenderer.render(camScene, camCamera);
    };
    animateCam();
  }
  if (camRoot) camScene.remove(camRoot);
  camRoot = new THREE.Group();
  lensGroups = [];

  const bodyMat = new THREE.MeshStandardMaterial({ color: camState.bodyHex || '#1c2228', metalness: 0.55, roughness: 0.35 });
  const accentMat = new THREE.MeshStandardMaterial({ color: camState.accentHex || '#9ef6c6', metalness: 0.7, roughness: 0.25, emissive: camState.accentHex || '#9ef6c6', emissiveIntensity: 0.12 });
  const metalMat = new THREE.MeshStandardMaterial({ color: '#cbd5e1', metalness: 0.85, roughness: 0.2 });

  // Main camera chassis + top prism + grip
  const body = new THREE.Mesh(new THREE.BoxGeometry(camState.bodyW, camState.bodyH, camState.bodyD), bodyMat);
  const topPlate = new THREE.Mesh(new THREE.BoxGeometry(camState.bodyW * 0.96, 0.28, camState.bodyD * 0.96), metalMat);
  topPlate.position.y = camState.bodyH / 2 + 0.14;
  const evf = new THREE.Mesh(new THREE.BoxGeometry(1.05, 0.52, 0.92), bodyMat);
  evf.position.set(0, camState.bodyH / 2 + 0.38, -0.05);
  const grip = new THREE.Mesh(new THREE.CylinderGeometry(0.42, 0.42, camState.bodyH * 0.96, 20), bodyMat);
  grip.position.set(-camState.bodyW / 2 + 0.25, 0, 0.22);
  const shutterBtn = new THREE.Mesh(new THREE.CylinderGeometry(0.18, 0.18, 0.22, 20), accentMat);
  shutterBtn.position.set(-camState.bodyW / 2 + 0.55, camState.bodyH / 2 + 0.36, 0.15);
  camRoot.add(body, topPlate, evf, grip, shutterBtn);

  // Top dials from Desktop JSON
  (camState.dials || []).slice(0, 3).forEach((d, idx) => {
    const dial = new THREE.Mesh(new THREE.CylinderGeometry(d.radius || 0.22, d.radius || 0.22, d.height || 0.2, 24), idx === 1 ? accentMat : metalMat);
    dial.position.set(0.75 + idx * 0.45, camState.bodyH / 2 + 0.35, 0);
    camRoot.add(dial);
  });

  // Explodable Lens Assembly + Optical Glass Elements
  let curZ = camState.bodyD / 2 + 0.12;
  (camState.lensRings || []).forEach((ring, idx) => {
    const g = new THREE.Group();
    const r = Number(ring.radius) || 0.85;
    const d = Number(ring.depth) || 0.32;
    const ringMat = new THREE.MeshStandardMaterial({ color: ring.color || '#222830', metalness: 0.72, roughness: 0.28 });
    const barrel = new THREE.Mesh(new THREE.CylinderGeometry(r, r * 1.03, d, 36, 1, true), ringMat);
    barrel.rotation.x = Math.PI / 2;
    const glass = new THREE.Mesh(
      new THREE.CylinderGeometry(r * 0.82, r * 0.82, 0.08, 32),
      new THREE.MeshPhysicalMaterial({ color: idx % 2 === 0 ? '#67e8f9' : '#a7f3d0', transparent: true, opacity: 0.42, metalness: 0.1, roughness: 0.05 })
    );
    glass.rotation.x = Math.PI / 2;
    g.add(barrel, glass);
    g.position.z = curZ + d / 2;
    g.userData.baseZ = g.position.z;
    curZ += d + 0.04;
    camRoot.add(g);
    lensGroups.push(g);
  });

  camScene.add(camRoot);
  $('#camMeta').textContent = `${camState.brand} ${camState.modelCode} · ${camState.focalLabel} · ${camState.engraving}`;
  renderPixelPolaroid();
  resizeCamera3D();
}

function resizeCamera3D() {
  if (!camRenderer || !camCamera) return;
  const wrap = $('#cameraWrap');
  const w = Math.max(300, wrap.clientWidth);
  const h = Math.max(300, wrap.clientHeight);
  camRenderer.setSize(w, h, false);
  camCamera.aspect = w / h;
  camCamera.updateProjectionMatrix();
}
window.addEventListener('resize', resizeCamera3D);

$('#explodeSlider').addEventListener('input', e => { $('#explodeVal').textContent = e.target.value + '%'; });
$('#shutterBtn').addEventListener('click', () => {
  const fl = $('#camFlash');
  fl.classList.add('is-on');
  setTimeout(() => fl.classList.remove('is-on'), 70);
  renderPixelPolaroid();
  const pol = $('#camPolaroid');
  pol.classList.remove('is-shown');
  setTimeout(() => pol.classList.add('is-shown'), 90);
});

/* ==================== LIVE METERS & HARDWARE POLLING ==================== */
function updateMeters() {
  const sumDecode = liveRates.desktop + liveRates.laptop + liveRates.chromebox;
  $('#totalTps').textContent = sumDecode > 0 ? sumDecode.toFixed(1) : '—';
  if (runStartMs > 0) {
    const elapsed = Math.max(0.1, (performance.now() - runStartMs) / 1000);
    const totalTok = liveToks.desktop + liveToks.laptop + liveToks.chromebox;
    $('#wallTps').textContent = totalTok > 0 ? (totalTok / elapsed).toFixed(1) : '—';
  }
}

async function refreshNodeHealth() {
  const targets = {
    desktop: $('#urlDesktop').value.trim(),
    laptop: $('#urlLaptop').value.trim(),
    chromebox: $('#urlChromebox').value.trim(),
  };
  try {
    const resp = await fetch('/api/swarm/ping', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ targets }),
    });
    if (!resp.ok) return;
    const data = await resp.json();
    let onlineCount = 0;
    ['desktop', 'laptop', 'chromebox'].forEach(slot => {
      const info = data[slot] || {};
      realOnline[slot] = Boolean(info.online);
      const cap = slot[0].toUpperCase() + slot.slice(1);
      const pill = $('#pill' + cap);
      if (info.online) {
        onlineCount++;
        pill.className = 'pill is-online';
        const mod = info.model ? ` · ${info.model}` : '';
        pill.textContent = `ONLINE (${info.latency_ms}ms)${mod}`;
      } else {
        pill.className = 'pill is-offline';
        pill.textContent = 'OFFLINE / UNPLUGGED';
      }
    });
    updatePowerTransitions();
    if (!$('#runBtn').disabled) {
      $('#swarmStatus').textContent = `${onlineCount}/3 real machines online (polling every 1.5s). Unplug any machine to trigger a live district blackout!`;
    }
  } catch {}
}
['#urlDesktop', '#urlLaptop', '#urlChromebox'].forEach(sel => $(sel).addEventListener('change', refreshNodeHealth));
refreshNodeHealth();
setInterval(refreshNodeHealth, 1500);

function applyCoCreationResult(slot, jd) {
  if (!jd || typeof jd !== 'object') return;
  if (activePreset === 'living-city') {
    if (slot === 'desktop') {
      if (jd.district_name) cityState.d1.name = String(jd.district_name).toUpperCase();
      if (jd.accent) cityState.d1.accent = String(jd.accent);
      if (jd.rail_line) cityState.railLine = String(jd.rail_line);
      if (Array.isArray(jd.towers) && jd.towers.length) cityState.d1.towers = jd.towers;
    } else if (slot === 'laptop') {
      if (jd.district_name) cityState.d2.name = String(jd.district_name).toUpperCase();
      if (jd.accent) cityState.d2.accent = String(jd.accent);
      if (jd.sky_top) cityState.skyTop = String(jd.sky_top);
      if (jd.sky_bottom) cityState.skyBottom = String(jd.sky_bottom);
      if (jd.weather) cityState.weather = String(jd.weather);
      if (jd.billboard) cityState.billboard = String(jd.billboard).toUpperCase();
      if (Array.isArray(jd.buildings) && jd.buildings.length) cityState.d2.buildings = jd.buildings;
    } else if (slot === 'chromebox') {
      if (jd.city_name) cityState.cityName = String(jd.city_name).toUpperCase();
      if (jd.district_name) cityState.d3.name = String(jd.district_name).toUpperCase();
      if (jd.accent) cityState.d3.accent = String(jd.accent);
      if (jd.plant_name) cityState.d3.plantName = String(jd.plant_name).toUpperCase();
      if (jd.grid_mw) cityState.d3.gridMw = Number(jd.grid_mw) || 780;
      if (jd.motto) cityState.motto = String(jd.motto).toUpperCase();
    }
  } else if (activePreset === 'camera-3d') {
    if (slot === 'desktop') {
      if (jd.body_w) camState.bodyW = Number(jd.body_w) || 3.6;
      if (jd.body_h) camState.bodyH = Number(jd.body_h) || 2.2;
      if (jd.body_d) camState.bodyD = Number(jd.body_d) || 1.25;
      if (Array.isArray(jd.lens_rings) && jd.lens_rings.length) camState.lensRings = jd.lens_rings;
      if (Array.isArray(jd.dials) && jd.dials.length) camState.dials = jd.dials;
      if (jd.focal_label) camState.focalLabel = String(jd.focal_label);
      if (jd.shutter_spec) camState.shutterSpec = String(jd.shutter_spec);
    } else if (slot === 'laptop') {
      if (jd.photo_title) camState.photoTitle = String(jd.photo_title).toUpperCase();
      if (jd.palette && typeof jd.palette === 'object') camState.palette = jd.palette;
      if (Array.isArray(jd.pixels) && jd.pixels.length >= 6) camState.pixels = jd.pixels;
    } else if (slot === 'chromebox') {
      if (jd.brand) camState.brand = String(jd.brand).toUpperCase();
      if (jd.model_code) camState.modelCode = String(jd.model_code).toUpperCase();
      if (jd.body_hex) camState.bodyHex = String(jd.body_hex);
      if (jd.accent_hex) camState.accentHex = String(jd.accent_hex);
      if (jd.engraving) camState.engraving = String(jd.engraving).toUpperCase();
    }
    initOrRebuildCamera3D();
  }
}

$('#playGameBtn').addEventListener('click', () => {
  if (!lastHtmlPreview) return;
  const frame = $('#gameFrame');
  frame.srcdoc = lastHtmlPreview;
  $('#gameBox').classList.add('is-open');
  $('#gameBox').scrollIntoView({ behavior: 'smooth', block: 'center' });
  frame.onload = () => { try { frame.contentWindow.focus(); } catch {} };
  setTimeout(() => { try { frame.focus(); frame.contentWindow.focus(); } catch {} }, 250);
});
$('#openTabGameBtn').addEventListener('click', () => {
  if (!lastHtmlPreview) return;
  const blob = new Blob([lastHtmlPreview], { type: 'text/html;charset=utf-8' });
  window.open(URL.createObjectURL(blob), '_blank');
});
$('#closeGameBtn').addEventListener('click', () => $('#gameBox').classList.remove('is-open'));

$('#runBtn').addEventListener('click', async () => {
  const btn = $('#runBtn');
  btn.disabled = true;
  lastHtmlPreview = '';
  runStartMs = performance.now();
  $('#playGameBtn').style.display = 'none';
  $('#gameBox').classList.remove('is-open');
  ['desktop','laptop','chromebox'].forEach(k => {
    liveRates[k] = 0;
    liveToks[k] = 0;
    const cap = k[0].toUpperCase() + k.slice(1);
    $('#out' + cap).textContent = '';
    $('#tps' + cap).textContent = '0.0';
  });
  $('#wallTps').textContent = '0.0';
  $('#totalTps').textContent = '0.0';
  $('#swarmStatus').textContent = 'Firing all 3 machines simultaneously — watch the stage update live as each box finishes…';

  const customGoal = $('#customGoal').value.trim();
  const isCameraBrief = activePreset === 'camera-3d' || (customGoal && /\bcamera\b/i.test(customGoal));
  if (isCameraBrief) {
    activePreset = 'camera-3d';
    document.querySelectorAll('[data-preset]').forEach(x => x.classList.toggle('is-active', x.dataset.preset === 'camera-3d'));
    setStageMode('camera-3d');
  } else if (activePreset === 'living-city') {
    setStageMode('living-city');
  } else if (customGoal) {
    setStageMode('custom');
  } else {
    setStageMode(activePreset);
  }

  const body = {
    preset: activePreset,
    custom_goal: customGoal,
    nodes: [
      { slot: 'desktop', label: 'Desktop', hardware: '3x GTX 1070/1070 Ti (24 GB)', base_url: $('#urlDesktop').value.trim(), model: $('#modDesktop').value.trim() },
      { slot: 'laptop', label: 'Laptop', hardware: 'RTX 3050 Ti (4 GB)', base_url: $('#urlLaptop').value.trim(), model: $('#modLaptop').value.trim() },
      { slot: 'chromebox', label: 'Chromebox', hardware: 'OnionMint OS USB (15.5 GB)', base_url: $('#urlChromebox').value.trim(), model: $('#modChromebox').value.trim() }
    ]
  };

  try {
    const resp = await fetch('/api/swarm/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n');
      buf = lines.pop() || '';
      for (const line of lines) {
        if (!line.startsWith('data:')) continue;
        const raw = line.slice(5).trim();
        if (!raw || raw === '[DONE]') continue;
        const evt = JSON.parse(raw);
        if (evt.slot) {
          const cap = evt.slot[0].toUpperCase() + evt.slot.slice(1);
          if (evt.type === 'node_start') {
            $('#role' + cap).textContent = evt.role + ' · ' + evt.model;
          } else if (evt.type === 'token') {
            const box = $('#out' + cap);
            box.textContent += evt.text;
            box.scrollTop = box.scrollHeight;
            liveRates[evt.slot] = Number(evt.tok_s || 0);
            liveToks[evt.slot] = Number(evt.tokens || 0);
            $('#tps' + cap).textContent = liveRates[evt.slot].toFixed(1);
            updateMeters();
          } else if (evt.type === 'node_done') {
            if (evt.tokens_reported && evt.decode_tok_s != null) {
              liveRates[evt.slot] = Number(evt.decode_tok_s);
              liveToks[evt.slot] = Number(evt.tokens || 0);
              $('#tps' + cap).textContent = liveRates[evt.slot].toFixed(1);
            } else {
              $('#tps' + cap).textContent = 'N/A';
            }
            updateMeters();
            if (evt.json_data) applyCoCreationResult(evt.slot, evt.json_data);
            if (evt.html_preview) {
              lastHtmlPreview = evt.html_preview;
              $('#playGameBtn').style.display = 'inline-block';
            }
          } else if (evt.type === 'node_error') {
            $('#out' + cap).textContent = 'ERROR: ' + evt.error;
            $('#tps' + cap).textContent = 'OFF';
          }
        } else if (evt.type === 'camera_kit_ready' && evt.url) {
          const frame = $('#gameFrame');
          frame.removeAttribute('srcdoc');
          frame.src = evt.url;
          $('#gameBox').classList.add('is-open');
          $('#gameBox').scrollIntoView({ behavior: 'smooth', block: 'center' });
          $('#openTabGameBtn').onclick = () => window.open(evt.url, '_blank');
          $('#playGameBtn').style.display = 'inline-block';
          $('#playGameBtn').textContent = 'Open 3-Machine Camera Viewer';
          $('#playGameBtn').onclick = () => window.open(evt.url, '_blank');
          $('#swarmStatus').textContent = `3-Machine Camera built & opened below! (${evt.filename})`;
        } else if (evt.type === 'swarm_done') {
          $('#wallTps').textContent = evt.aggregate_wall_tok_s != null ? Number(evt.aggregate_wall_tok_s).toFixed(1) : 'N/A';
          $('#totalTps').textContent = evt.combined_decode_tok_s != null ? Number(evt.combined_decode_tok_s).toFixed(1) : 'N/A';
          const wallTxt = evt.aggregate_wall_tok_s != null ? `${evt.aggregate_wall_tok_s} aggregate wall tok/s` : 'token usage unavailable';
          $('#swarmStatus').textContent = `Complete in ${evt.wall_s}s · ${evt.total_tokens} output tokens · ${wallTxt} across ${evt.nodes_ok}/${evt.nodes_total} machines.`;
        }
      }
    }
  } catch (e) {
    $('#swarmStatus').textContent = 'Swarm error: ' + e.message;
  } finally {
    btn.disabled = false;
  }
});

setStageMode('living-city');
</script>
</body>
</html>
"""


def build_swarm_web_server(
    host: str,
    port: int,
    *,
    defaults: dict[str, tuple[str, str]],
) -> http.server.ThreadingHTTPServer:
    """Serve the 3-column live Visual Co-Creation Studio, `/api/swarm/ping`, and SSE `/api/swarm/run`."""
    rendered_html = (
        SWARM_DEMO_HTML.replace("__DESKTOP_URL__", html.escape(defaults["desktop"][0]))
        .replace("__DESKTOP_MODEL__", html.escape(defaults["desktop"][1]))
        .replace("__LAPTOP_URL__", html.escape(defaults["laptop"][0]))
        .replace("__LAPTOP_MODEL__", html.escape(defaults["laptop"][1]))
        .replace("__CHROMEBOX_URL__", html.escape(defaults["chromebox"][0]))
        .replace("__CHROMEBOX_MODEL__", html.escape(defaults["chromebox"][1]))
    ).encode("utf-8")

    kit_dir = Path(__file__).resolve().parents[2] / "swarm-kit"
    kit_viewer = kit_dir / "OnionMint-Camera.html"
    kit_results = kit_dir / "results"
    kit_marker = '<script type="application/json" id="batch">null</script>'

    class SwarmWebHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(rendered_html)))
                self.end_headers()
                self.wfile.write(rendered_html)
                return
            if path.startswith("/results/"):
                fname = Path(path[len("/results/"):]).name
                target = kit_results / fname
                if fname.endswith(".html") and target.is_file():
                    data = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            if path == "/health":
                body = json.dumps({"ok": True, "service": "onionmint-parallel-swarm"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            ln = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}
            if path == "/api/swarm/ping":
                targets = body.get("targets") or {}
                out: dict[str, dict[str, Any]] = {}

                def _probe(slot: str, url: str) -> tuple[str, dict[str, Any]]:
                    base = str(url or "").strip().rstrip("/")
                    if not base:
                        return slot, {"online": False}
                    t0 = time.perf_counter()
                    try:
                        req = urllib.request.Request(f"{base}/health", method="GET")
                        health_data: dict[str, Any] = {}
                        with urllib.request.urlopen(req, timeout=1.2) as r:
                            ok = 200 <= r.status < 300
                            try:
                                parsed_h = json.loads(r.read().decode("utf-8", errors="replace"))
                                if isinstance(parsed_h, dict):
                                    health_data = parsed_h
                            except Exception:
                                pass
                        ms = int((time.perf_counter() - t0) * 1000)
                        model_name = ""
                        if ok:
                            try:
                                mreq = urllib.request.Request(
                                    f"{base}/v1/models",
                                    headers={"X-OnionMint-Lan-Auth": "lan-public"},
                                    method="GET",
                                )
                                with urllib.request.urlopen(mreq, timeout=1.0) as mr:
                                    mdata = json.loads(mr.read().decode("utf-8", errors="replace"))
                                    items = mdata.get("data") or mdata.get("models") or []
                                    if items and isinstance(items[0], dict):
                                        raw_id = str(items[0].get("id") or items[0].get("name") or "")
                                        model_name = raw_id.replace("\\", "/").rsplit("/", 1)[-1]
                            except Exception:
                                pass
                            if not model_name and health_data.get("node_name"):
                                model_name = "standby (no model loaded)" if health_data.get("ready") is False else str(health_data.get("active_model") or health_data.get("node_name"))
                        return slot, {"online": ok, "latency_ms": ms, "model": model_name}
                    except Exception:
                        return slot, {"online": False}

                with ThreadPoolExecutor(max_workers=3) as pool:
                    futs = [pool.submit(_probe, k, v) for k, v in targets.items()]
                    for fut in as_completed(futs):
                        slot, info = fut.result()
                        out[slot] = info
                payload = json.dumps(out).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if path != "/api/swarm/run":
                self.send_error(404)
                return
            custom_goal = str(body.get("custom_goal") or "").strip()
            preset_key = str(body.get("preset") or "living-city").strip()
            use_camera_kit = (
                kit_viewer.is_file()
                and (preset_key == "camera-3d" or (custom_goal and re.search(r"\bcamera\b", custom_goal, flags=re.I)))
            )
            kit_spec: dict[str, Any] | None = None
            kit_brief = ""
            if use_camera_kit:
                kit_tpl = kit_viewer.read_text(encoding="utf-8")
                kit_spec = json.loads(kit_tpl.split('<script type="application/json" id="spec">', 1)[1].split("</script>", 1)[0])
                kit_brief = custom_goal or str(kit_spec.get("brief") or "Design a retro camera")
                slots = ("desktop", "laptop", "chromebox")
                roles = (
                    "3D Camera Geometry & Lens Engineer",
                    "Visual Design & Pixel Landscape Print",
                    "Product Identity, Finish & Accent",
                )
                tasks = {
                    slots[i]: {
                        "role": roles[i],
                        "system": "Output ONLY valid JSON matching the requested schema. No prose or markdown.",
                        "prompt": str(kit_spec["jobs"][i]["prompt"]) + "\nShared brief: " + kit_brief,
                        "max_tokens": int(kit_spec["jobs"][i]["tokens"]),
                    }
                    for i in range(3)
                }
            elif preset_key == "living-city":
                base_tasks = SWARM_PRESETS["living-city"]["tasks"]
                if custom_goal:
                    tasks = {
                        k: {**v, "prompt": f"{v['prompt']}\nShared city theme: {custom_goal}"}
                        for k, v in base_tasks.items()
                    }
                else:
                    tasks = base_tasks
            elif custom_goal:
                tasks = build_custom_swarm_tasks(custom_goal)
            else:
                tasks = SWARM_PRESETS.get(preset_key, SWARM_PRESETS["living-city"])["tasks"]

            nodes: list[SwarmNodeConfig] = []
            for item in body.get("nodes") or []:
                nodes.append(
                    SwarmNodeConfig(
                        slot=str(item.get("slot") or ""),
                        label=str(item.get("label") or ""),
                        hardware=str(item.get("hardware") or ""),
                        base_url=str(item.get("base_url") or ""),
                        model=str(item.get("model") or ""),
                        role_title=str(tasks.get(str(item.get("slot") or ""), {}).get("role") or ""),
                    )
                )

            q: queue.Queue[dict[str, Any] | None] = queue.Queue()

            def _worker() -> None:
                try:
                    summary = run_parallel_swarm(nodes, tasks, on_event=q.put)
                    if use_camera_kit and kit_spec is not None:
                        res_nodes = summary.get("nodes") or {}
                        ordered = [res_nodes.get(s) or {} for s in ("desktop", "laptop", "chromebox")]
                        if all(r.get("ok") and isinstance(r.get("json_data"), dict) for r in ordered):
                            sample = kit_spec["sample"]
                            data_list = [
                                {k: r["json_data"].get(k, sample[i][k]) for k in sample[i]}
                                for i, r in enumerate(ordered)
                            ]
                            metrics = [
                                {
                                    "model": str(r.get("model") or "")[:110],
                                    "seconds": float(r.get("wall_s") or 0.0),
                                    "tokens": int(r["tokens"]) if r.get("tokens_reported") and int(r.get("tokens") or 0) > 0 else None,
                                }
                                for r in ordered
                            ]
                            batch = {
                                "data": data_list,
                                "brief": kit_brief,
                                "metrics": metrics,
                                "seconds": float(summary.get("wall_s") or 0.0),
                                "tps": summary.get("aggregate_wall_tok_s"),
                            }
                            encoded = json.dumps(batch, ensure_ascii=True, allow_nan=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
                            tpl = kit_viewer.read_text(encoding="utf-8")
                            if tpl.count(kit_marker) == 1:
                                out_html = tpl.replace(kit_marker, kit_marker.replace(">null<", ">" + encoded + "<"))
                                kit_results.mkdir(parents=True, exist_ok=True)
                                fname = f"Camera-{time.strftime('%Y%m%d-%H%M%S')}.html"
                                (kit_results / fname).write_text(out_html, encoding="utf-8")
                                q.put({"type": "camera_kit_ready", "url": f"/results/{fname}", "filename": fname})
                finally:
                    q.put(None)

            threading.Thread(target=_worker, daemon=True).start()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                evt = q.get()
                if evt is None:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    break
                self.wfile.write(("data: " + json.dumps(evt) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            self.close_connection = True

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    class _QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:
            import sys
            exc = sys.exc_info()[1]
            if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
                return
            super().handle_error(request, client_address)

    return _QuietThreadingHTTPServer((host, int(port)), SwarmWebHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="OnionMint 3-Machine Heterogeneous Parallel Swarm Orchestrator")
    parser.add_argument("--web", action="store_true", help="Launch live 3-column browser studio UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11495)
    parser.add_argument("--preset", choices=sorted(SWARM_PRESETS.keys()), default="living-city")
    parser.add_argument("--goal", default="", help="Custom goal to split across all 3 machines")
    parser.add_argument("--desktop", default="http://10.0.0.212:11492")
    parser.add_argument("--desktop-model", default="Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf")
    parser.add_argument("--laptop", default="http://127.0.0.1:11491")
    parser.add_argument("--laptop-model", default="Qwen3-4B-Instruct-2507-Q4_K_M.gguf")
    parser.add_argument("--chromebox", default="http://10.0.0.16:11490")
    parser.add_argument("--chromebox-model", default="instant-1.5b")
    args = parser.parse_args()

    if args.web:
        defaults = {
            "desktop": (args.desktop, args.desktop_model),
            "laptop": (args.laptop, args.laptop_model),
            "chromebox": (args.chromebox, args.chromebox_model),
        }
        srv = build_swarm_web_server(args.host, args.port, defaults=defaults)
        print(f"[onionmint-swarm] Live 3-Machine Studio running at http://{args.host}:{args.port}", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    tasks = build_custom_swarm_tasks(args.goal) if args.goal.strip() else SWARM_PRESETS[args.preset]["tasks"]
    nodes = [
        SwarmNodeConfig("desktop", "Desktop", "3x GTX 1070/1070 Ti (24 GB)", args.desktop, args.desktop_model, tasks["desktop"]["role"]),
        SwarmNodeConfig("laptop", "Laptop", "RTX 3050 Ti (4 GB)", args.laptop, args.laptop_model, tasks["laptop"]["role"]),
        SwarmNodeConfig("chromebox", "Chromebox", "OnionMint OS USB (15.5 GB)", args.chromebox, args.chromebox_model, tasks["chromebox"]["role"]),
    ]

    def _on_evt(evt: dict[str, Any]) -> None:
        if evt.get("type") == "node_done":
            tps = f"{evt['decode_tok_s']:6.2f}" if evt.get("decode_tok_s") is not None else "   N/A"
            print(
                f"  [{evt['slot']:9s}] {tps} tok/s | {evt['tokens']:4d} toks | "
                f"TTFT {evt['ttft_ms']:.0f}ms | wall {evt['wall_s']:.2f}s | {evt['model']}",
                flush=True,
            )
        elif evt.get("type") == "node_error":
            print(f"  [{evt['slot']:9s}] ERROR: {evt['error']}", flush=True)

    print(f"=== OnionMint 3-Machine Parallel Swarm ({args.preset}) ===", flush=True)
    summary = run_parallel_swarm(nodes, tasks, on_event=_on_evt)
    agg = f"{summary['aggregate_wall_tok_s']:.2f} wall tok/s" if summary.get("aggregate_wall_tok_s") is not None else "unavailable"
    comb = f"{summary['combined_decode_tok_s']:.2f} decode tok/s" if summary.get("combined_decode_tok_s") is not None else "unavailable"
    print(
        f"\n>> CLUSTER THROUGHPUT: {agg} | {comb} | {summary['total_tokens']} tokens in {summary['wall_s']:.2f}s "
        f"({summary['nodes_ok']}/{summary['nodes_total']} machines online)",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
