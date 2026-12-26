#!/usr/bin/env python3
"""
OnionMint 3-Machine Heterogeneous Parallel Swarm Orchestrator & Live Demo UI.

Fires 3 specialized AI sub-agents SIMULTANEOUSLY across heterogeneous home hardware:
  1. Desktop (3x GTX 1070/1070 Ti, --split-mode row)  -> Qwen3-Coder-30B-A3B  (Heavy code & architecture)
  2. Laptop  (RTX 3050 Ti 4 GB)                       -> Qwen3-4B / VL-4B     (UX polish, pitch & docs)
  3. Chromebox (OnionMint OS Bare-Metal USB, 15.5 GB) -> Qwen2.5-1.5B / 3B    (QA tests, edge-case audit)

Streams all 3 machines concurrently over SSE with live per-machine tok/s gauges,
a combined cluster aggregate tok/s speedometer, and one-click "Play Generated Game"
preview when running the flagship HTML5 game prompt!

Usage (CLI benchmark):
  python -m onionmint.worker.parallel_swarm --preset playable-game \
    --desktop http://10.0.0.212:11490 --desktop-model qwen3-coder-30b-a3b \
    --laptop  http://127.0.0.1:11491  --laptop-model  qwen3-4b \
    --chromebox http://10.0.0.71:11490 --chromebox-model instant-1.5b

Usage (Live 3-Column Visual Demo UI for screen-recording / Show HN):
  python -m onionmint.worker.parallel_swarm --web --port 11495
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import html
import http.server
import json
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
    base_url: str       # e.g. "http://10.0.0.212:11490"
    model: str          # OpenAI model id
    role_title: str     # e.g. "Lead Coder (30B MoE)"
    api_key: str = "onionmint"


SWARM_PRESETS: dict[str, dict[str, Any]] = {
    "playable-game": {
        "title": "Build a Playable Retro Neon Space-Shooter in One Shot",
        "tagline": "Desktop builds the complete playable HTML5 game · Laptop writes the viral launch copy & audio/difficulty tuning · Chromebox writes the QA bug & 60 FPS test checklist — all 3 streaming at once.",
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
    "startup-in-10s": {
        "title": "Ship a Local-First Private AI Micro-App in 10 Seconds",
        "tagline": "Desktop writes the working Python/HTML app · Laptop drafts the pricing, landing hero & Show HN post · Chromebox writes the privacy threat model & firewall audit.",
        "tasks": {
            "desktop": {
                "role": "Systems Architect (30B MoE)",
                "system": "You are a principal full-stack engineer. Write clean, compact, zero-dependency code and always close </html> cleanly. /no_think",
                "prompt": "Write a complete, compact single-file local-only encrypted scratchpad web app in pure HTML+JS using Web Crypto API (AES-GCM with PBKDF2 passphrase) so notes never leave the browser. Wrap the code in ```html ... ```.",
                "max_tokens": 2400,
            },
            "laptop": {
                "role": "Growth & Docs Lead (4B GPU)",
                "system": "You are a technical founder writing a crisp, zero-hype Show HN launch. /no_think",
                "prompt": "Draft a 120-word Show HN launch blurb and a 3-tier open-core pricing breakdown for a zero-knowledge browser-encrypted local AI scratchpad.",
                "max_tokens": 320,
            },
            "chromebox": {
                "role": "Security Auditor (1.5B–3B Bare-Metal USB)",
                "system": "You are a security engineer. Bullet points only. /no_think",
                "prompt": "List the top 6 cryptographic & browser security invariants to audit in a Web Crypto AES-GCM PBKDF2 scratchpad (IV reuse, iteration count, clipboard/DOM clearing, XSS/CSP headers).",
                "max_tokens": 240,
            },
        },
    },
    "rust-ringbuf": {
        "title": "Design, Test & Audit a Lock-Free Rust Ring Buffer",
        "tagline": "Desktop writes the lock-free Rust implementation · Laptop writes unit + concurrency tests · Chromebox audits Acquire/Release memory ordering & UB.",
        "tasks": {
            "desktop": {
                "role": "Systems Coder (30B MoE)",
                "system": "You are a Rust systems engineer. Output idiomatic, safe-wrapped Rust code. /no_think",
                "prompt": "Write a clean single-producer single-consumer (SPSC) lock-free ring buffer in Rust using AtomicUsize with explicit Acquire/Release ordering, bounded capacity, try_push, and try_pop.",
                "max_tokens": 650,
            },
            "laptop": {
                "role": "Test & Bench Engineer (4B GPU)",
                "system": "You are a Rust QA engineer. Write crisp test code. /no_think",
                "prompt": "Write 4 Rust unit & multi-threaded stress tests for an SPSC lock-free ring buffer covering wraparound, full/empty boundaries, and 100k-item cross-thread FIFO integrity.",
                "max_tokens": 350,
            },
            "chromebox": {
                "role": "Memory-Model Auditor (1.5B–3B Bare-Metal USB)",
                "system": "You are a formal concurrency reviewer. Short bullet points only. /no_think",
                "prompt": "Audit a Rust SPSC ring buffer for the top 5 subtle bugs: Relaxed vs Acquire/Release loads, false sharing cache-line padding, Drop safety on uninitialized slots, and Send/Sync bounds.",
                "max_tokens": 240,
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
            "temperature": 0.3,
            "max_tokens": int(task.get("max_tokens") or 400),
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
    tok_count = usage_tokens if usage_tokens else max(sse_tokens, int(round(len(full_text) / 4.0)))
    ttft_ms = (t_first - t0) * 1000.0 if t_first else (t_end - t0) * 1000.0
    gen_s = max(0.001, (t_end - t_first) if t_first else (t_end - t0))
    decode_tps = timings_tps if timings_tps else (tok_count / gen_s)
    res = {
        "slot": node.slot,
        "label": node.label,
        "hardware": node.hardware,
        "model": node.model,
        "ok": True,
        "tokens": tok_count,
        "decode_tok_s": round(decode_tps, 2),
        "ttft_ms": round(ttft_ms, 1),
        "wall_s": round(t_end - t0, 3),
        "text": full_text,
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
    """Execute all configured nodes simultaneously and return exact combined cluster throughput."""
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
    total_tokens = sum(int(r.get("tokens") or 0) for r in results.values())
    sum_decode_tps = sum(float(r.get("decode_tok_s") or 0.0) for r in results.values() if r.get("ok"))
    aggregate_wall_tps = total_tokens / wall_s
    summary = {
        "wall_s": round(wall_s, 3),
        "total_tokens": total_tokens,
        "combined_decode_tok_s": round(sum_decode_tps, 2),
        "aggregate_wall_tok_s": round(aggregate_wall_tps, 2),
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
<title>OnionMint Parallel 3-Machine Swarm · Live Speedometer</title>
<style>
  :root{--bg:#090b0c;--card:#121518;--line:#262b30;--ink:#f4f7f5;--muted:#97a2a8;--mint:#9ef6c6;--mint2:#45bb9a;--warn:#fbbf24;--err:#f87171;--mono:ui-monospace,SFMono-Regular,Consolas,monospace;--sans:system-ui,-apple-system,Segoe UI,sans-serif}
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--ink);font-family:var(--sans);padding:20px;min-height:100vh}
  .wrap{max-width:1360px;margin:0 auto;display:grid;gap:16px}
  .top{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:16px;padding:18px 22px;background:var(--card);border:1px solid var(--line);border-radius:14px}
  .brand{display:grid;gap:4px}
  .brand small{font:700 11px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--mint)}
  .brand h1{font-size:clamp(1.25rem,2.4vw,1.8rem);letter-spacing:-.03em}
  .speedo{display:flex;align-items:baseline;gap:12px;padding:10px 18px;background:#0b1712;border:1px solid #2e6650;border-radius:12px}
  .speedo b{font:800 clamp(2rem,3.6vw,3rem)/1 var(--mono);color:var(--mint)}
  .speedo span{font:600 12px/1.3 var(--mono);color:#bfead4;text-transform:uppercase}
  .controls{display:grid;gap:12px;padding:16px 20px;background:var(--card);border:1px solid var(--line);border-radius:14px}
  .presets{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  .btn{cursor:pointer;border:1px solid var(--line);background:#1b2024;color:var(--ink);padding:9px 14px;border-radius:8px;font:700 13px/1 var(--sans);transition:.15s}
  .btn:hover{border-color:var(--mint);color:var(--mint)}
  .btn.primary{background:var(--mint);color:#081610;border-color:var(--mint)}
  .btn.primary:hover{background:#c2ffdd;color:#081610}
  .btn.is-active{border-color:var(--mint);background:#122920;color:var(--mint)}
  .btn:disabled{opacity:.5;cursor:not-allowed}
  .row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
  .cfg{display:grid;gap:4px;font:11px var(--mono);color:var(--muted)}
  .cfg input{background:#090b0c;border:1px solid #30363d;color:var(--ink);padding:7px 9px;border-radius:7px;font:12px var(--mono);width:100%}
  .prompt-row{display:flex;gap:10px;flex-wrap:wrap}
  .prompt-row input{flex:1;min-width:260px;background:#090b0c;border:1px solid #353c44;color:var(--ink);padding:10px 12px;border-radius:8px;font:14px var(--sans)}
  .grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
  .pane{background:var(--card);border:1px solid var(--line);border-radius:14px;display:flex;flex-direction:column;min-height:420px;overflow:hidden}
  .pane-head{padding:14px 16px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
  .pane-head h2{font-size:15px}
  .pane-head small{display:block;font:11px/1.4 var(--mono);color:var(--muted);margin-top:2px}
  .tps{font:700 18px/1 var(--mono);color:var(--mint);white-space:nowrap;text-align:right}
  .tps span{display:block;font-size:10px;color:var(--muted);margin-top:3px;font-weight:400}
  .pill{display:inline-flex;align-items:center;gap:6px;margin-top:6px;padding:3px 8px;border-radius:999px;font:700 10.5px/1 var(--mono);letter-spacing:.03em;border:1px solid var(--line);background:#171b1f;color:var(--muted)}
  .pill::before{content:"";width:7px;height:7px;border-radius:50%;background:var(--muted)}
  .pill.is-online{border-color:#2e6650;background:#0d2119;color:var(--mint)}
  .pill.is-online::before{background:var(--mint);box-shadow:0 0 8px var(--mint)}
  .pill.is-offline{border-color:#5a3b1b;background:#21170c;color:var(--warn)}
  .pill.is-offline::before{background:var(--warn)}
  .pane-out{flex:1;padding:14px 16px;font:12.5px/1.55 var(--mono);color:#d7e2dc;white-space:pre-wrap;overflow:auto;max-height:460px;word-break:break-word}
  .status-line{font:12px var(--mono);color:var(--muted)}
  .game-box{display:none;background:var(--card);border:1px solid var(--mint2);border-radius:14px;padding:14px;gap:10px}
  .game-box.is-open{display:grid}
  .game-box iframe{width:100%;height:500px;border:1px solid var(--line);border-radius:10px;background:#000}
  @media(max-width:980px){.grid,.row{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <small>OnionMint · Heterogeneous 3-Machine Parallel Swarm</small>
      <h1>Desktop 3× GTX 1070/1070 Ti + Laptop RTX 3050 Ti + Chromebox USB</h1>
    </div>
    <div class="speedo">
      <b id="totalTps">0.0</b>
      <span>Combined<br>tok/s</span>
    </div>
  </header>

  <section class="controls">
    <div class="presets">
      <button class="btn is-active" data-preset="playable-game">1. Playable Neon HTML5 Game</button>
      <button class="btn" data-preset="startup-in-10s">2. Encrypted Local App + Pitch</button>
      <button class="btn" data-preset="rust-ringbuf">3. Lock-Free Rust Ring Buffer</button>
      <button class="btn primary" id="runBtn">Fire All 3 Machines Simultaneously</button>
      <button class="btn" id="playGameBtn" style="display:none">Play Generated HTML5 Game / Preview</button>
    </div>
    <div class="prompt-row">
      <input id="customGoal" placeholder="Optional custom prompt (leave blank to run selected showstopper preset above)">
    </div>
    <div class="row">
      <label class="cfg">Desktop Endpoint (3× GTX 1070/1070 Ti · 30B Coder)
        <input id="urlDesktop" value="__DESKTOP_URL__">
        <input id="modDesktop" value="__DESKTOP_MODEL__">
      </label>
      <label class="cfg">Laptop Endpoint (RTX 3050 Ti · 4B GPU)
        <input id="urlLaptop" value="__LAPTOP_URL__">
        <input id="modLaptop" value="__LAPTOP_MODEL__">
      </label>
      <label class="cfg">Chromebox Endpoint (OnionMint OS USB · 1.5B/3B)
        <input id="urlChromebox" value="__CHROMEBOX_URL__">
        <input id="modChromebox" value="__CHROMEBOX_MODEL__">
      </label>
    </div>
    <div class="status-line" id="swarmStatus">Ready. Click "Fire All 3 Machines Simultaneously" to benchmark parallel multi-agent throughput.</div>
  </section>

  <section class="grid">
    <article class="pane">
      <div class="pane-head">
        <div><h2>Desktop · 3× GTX 1070/1070 Ti</h2><small id="roleDesktop">Lead Engineer (Qwen3-Coder-30B-A3B)</small><span class="pill" id="pillDesktop">CHECKING…</span></div>
        <div class="tps"><span id="tpsDesktop">0.0</span><span>tok/s</span></div>
      </div>
      <div class="pane-out" id="outDesktop">Waiting for launch…</div>
    </article>
    <article class="pane">
      <div class="pane-head">
        <div><h2>Laptop · RTX 3050 Ti (4 GB)</h2><small id="roleLaptop">Product & UX Lead (Qwen3-4B)</small><span class="pill" id="pillLaptop">CHECKING…</span></div>
        <div class="tps"><span id="tpsLaptop">0.0</span><span>tok/s</span></div>
      </div>
      <div class="pane-out" id="outLaptop">Waiting for launch…</div>
    </article>
    <article class="pane">
      <div class="pane-head">
        <div><h2>Chromebox · OnionMint OS USB</h2><small id="roleChromebox">QA & Security Auditor (1.5B–3B)</small><span class="pill" id="pillChromebox">CHECKING…</span></div>
        <div class="tps"><span id="tpsChromebox">0.0</span><span>tok/s</span></div>
      </div>
      <div class="pane-out" id="outChromebox">Waiting for launch…</div>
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
<script>
const $ = s => document.querySelector(s);
let activePreset = 'playable-game';
let lastHtmlPreview = '';
const liveRates = { desktop: 0, laptop: 0, chromebox: 0 };

document.querySelectorAll('[data-preset]').forEach(b => {
  b.addEventListener('click', () => {
    activePreset = b.dataset.preset;
    document.querySelectorAll('[data-preset]').forEach(x => x.classList.toggle('is-active', x === b));
  });
});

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

function updateTotal(){
  const sum = liveRates.desktop + liveRates.laptop + liveRates.chromebox;
  $('#totalTps').textContent = sum.toFixed(1);
}

async function refreshNodeHealth(){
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
      const cap = slot[0].toUpperCase() + slot.slice(1);
      const pill = $('#pill' + cap);
      if (info.online) {
        onlineCount++;
        pill.className = 'pill is-online';
        const mod = info.model ? ` · ${info.model}` : '';
        pill.textContent = `ONLINE (${info.latency_ms}ms)${mod}`;
      } else {
        pill.className = 'pill is-offline';
        pill.textContent = 'WAITING / OFFLINE';
      }
    });
    if (!$('#runBtn').disabled) {
      $('#swarmStatus').textContent = `${onlineCount}/3 machines online. Click "Fire All 3 Machines Simultaneously" to test live parallel throughput.`;
    }
  } catch {}
}
['#urlDesktop', '#urlLaptop', '#urlChromebox'].forEach(sel => {
  $(sel).addEventListener('change', refreshNodeHealth);
});
refreshNodeHealth();
setInterval(refreshNodeHealth, 5000);

$('#runBtn').addEventListener('click', async () => {
  const btn = $('#runBtn');
  btn.disabled = true;
  lastHtmlPreview = '';
  $('#playGameBtn').style.display = 'none';
  $('#gameBox').classList.remove('is-open');
  ['desktop','laptop','chromebox'].forEach(k => {
    liveRates[k] = 0;
    const cap = k[0].toUpperCase() + k.slice(1);
    $('#out' + cap).textContent = '';
    $('#tps' + cap).textContent = '0.0';
  });
  updateTotal();
  $('#swarmStatus').textContent = 'Launching all 3 machines simultaneously…';

  const body = {
    preset: activePreset,
    custom_goal: $('#customGoal').value.trim(),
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
            $('#tps' + cap).textContent = liveRates[evt.slot].toFixed(1);
            updateTotal();
          } else if (evt.type === 'node_done') {
            liveRates[evt.slot] = Number(evt.decode_tok_s || 0);
            $('#tps' + cap).textContent = liveRates[evt.slot].toFixed(1);
            updateTotal();
            if (evt.html_preview) {
              lastHtmlPreview = evt.html_preview;
              $('#playGameBtn').style.display = 'inline-block';
            }
          } else if (evt.type === 'node_error') {
            $('#out' + cap).textContent = 'ERROR: ' + evt.error;
          }
        } else if (evt.type === 'swarm_done') {
          $('#totalTps').textContent = Number(evt.combined_decode_tok_s || 0).toFixed(1);
          $('#swarmStatus').textContent = `Complete in ${evt.wall_s}s · ${evt.total_tokens} total tokens · ${evt.combined_decode_tok_s} combined decode tok/s (${evt.aggregate_wall_tok_s} wall tok/s across ${evt.nodes_ok}/${evt.nodes_total} machines).`;
        }
      }
    }
  } catch (e) {
    $('#swarmStatus').textContent = 'Swarm error: ' + e.message;
  } finally {
    btn.disabled = false;
  }
});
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
    """Serve the 3-column live Parallel Swarm Visualizer & SSE `/api/swarm/run` endpoint."""
    rendered_html = (
        SWARM_DEMO_HTML.replace("__DESKTOP_URL__", html.escape(defaults["desktop"][0]))
        .replace("__DESKTOP_MODEL__", html.escape(defaults["desktop"][1]))
        .replace("__LAPTOP_URL__", html.escape(defaults["laptop"][0]))
        .replace("__LAPTOP_MODEL__", html.escape(defaults["laptop"][1]))
        .replace("__CHROMEBOX_URL__", html.escape(defaults["chromebox"][0]))
        .replace("__CHROMEBOX_MODEL__", html.escape(defaults["chromebox"][1]))
    ).encode("utf-8")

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
                        with urllib.request.urlopen(req, timeout=1.5) as r:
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
                                with urllib.request.urlopen(mreq, timeout=1.2) as mr:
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
            preset_key = str(body.get("preset") or "playable-game").strip()
            tasks = build_custom_swarm_tasks(custom_goal) if custom_goal else SWARM_PRESETS.get(preset_key, SWARM_PRESETS["playable-game"])["tasks"]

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
                    run_parallel_swarm(nodes, tasks, on_event=q.put)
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
    parser.add_argument("--web", action="store_true", help="Launch live 3-column browser demo UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11495)
    parser.add_argument("--preset", choices=sorted(SWARM_PRESETS.keys()), default="playable-game")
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
        print(f"[onionmint-swarm] Live 3-Column Parallel Swarm UI running at http://{args.host}:{args.port}", flush=True)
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
            print(
                f"  [{evt['slot']:9s}] {evt['decode_tok_s']:6.2f} tok/s | {evt['tokens']:4d} toks | "
                f"TTFT {evt['ttft_ms']:.0f}ms | wall {evt['wall_s']:.2f}s | {evt['model']}",
                flush=True,
            )
        elif evt.get("type") == "node_error":
            print(f"  [{evt['slot']:9s}] ERROR: {evt['error']}", flush=True)

    print(f"=== OnionMint 3-Machine Parallel Swarm ({args.preset}) ===", flush=True)
    summary = run_parallel_swarm(nodes, tasks, on_event=_on_evt)
    print(
        f"\n>> COMBINED CLUSTER THROUGHPUT: {summary['combined_decode_tok_s']:.2f} decode tok/s "
        f"({summary['aggregate_wall_tok_s']:.2f} wall tok/s | {summary['total_tokens']} tokens in {summary['wall_s']:.2f}s | "
        f"{summary['nodes_ok']}/{summary['nodes_total']} machines online)",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
