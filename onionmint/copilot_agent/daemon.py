"""Warm persistent localhost daemon (127.0.0.1:17443) for OnionMint Island @Computer.

Eliminates the ~1.2-1.8s cold-start delay of spawning Python + re-probing Split-Brain GPUs +
starting the Win32 UIA daemon on every voice/typed command, and exposes POST /preobserve so
OnionMint Island can speculatively scan the active window while the user is still speaking!
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from onionmint.copilot_agent.planner import (
    ThreeControllerAgent,
    discover_local_proxy_with_loaded,
    discover_split_brain_cuda,
    pick_models,
)


class WarmCopilotDaemon:
    def __init__(self, hook_port: int = 17442, defer_init: bool = True) -> None:
        self.hook_port = hook_port
        self._run_lock = threading.Lock()
        self._preobs_lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._init_done = threading.Event()
        self._agent: ThreeControllerAgent | None = None
        self._last_discovery: float = 0.0
        self._active_run_id: str = ""
        self._abort_event = threading.Event()
        self._recent_runs: list[dict[str, Any]] = []
        if defer_init:
            threading.Thread(target=self._init_bg, daemon=True, name="onionmint-daemon-init").start()
        else:
            self._ensure_agent()
            self._init_done.set()

    def _init_bg(self) -> None:
        # Retry automatically if Desktop llama-server is still loading when Island starts!
        for delay in (0.0, 3.0, 5.0, 8.0, 12.0, 15.0):
            if delay > 0:
                time.sleep(delay)
            try:
                self._ensure_agent()
                break
            except Exception:
                pass
        self._init_done.set()

    def _ensure_agent(self, proxy_url: str = "", force_refresh: bool = False) -> ThreeControllerAgent:
        now = time.monotonic()
        if self._agent is None:
            with self._init_lock:
                if self._agent is None:
                    os.environ.setdefault("ONIONMINT_ALLOW_DIRECT_CUDA", "1")
                    agent = ThreeControllerAgent(
                        proxy_url=proxy_url,
                        hook_port=self.hook_port,
                        headless_browser=False,
                        max_steps=24,
                    )
                    agent._persistent_mode = True
                    self._agent = agent
                    self._last_discovery = now
                    self._init_done.set()

                    # Warm up persistent Win32 UIA helper + StartApps index right at daemon startup (non-blocking)!
                    def _warmup_bg() -> None:
                        try:
                            agent.computer.gui_observe("", allow_preobs_cache=False)
                        except Exception:
                            pass
                        try:
                            agent.terminal._get_windows_start_apps()
                        except Exception:
                            pass
                        # If Desktop Qwen4 / Vision GPU was still booting when daemon started, keep re-probing automatically!
                        for delay in (4.0, 6.0, 10.0, 15.0):
                            if self._agent is None:
                                break
                            has_planner = bool(self._agent.proxy_url)
                            has_strong_vision = bool(
                                self._agent.vision_available
                                and self._agent.vision_proxy_url
                                and (
                                    self._agent.vision_proxy_url == self._agent.proxy_url
                                    or "11492" in self._agent.vision_proxy_url
                                )
                            )
                            if has_planner and has_strong_vision:
                                break
                            time.sleep(delay)
                            try:
                                self._ensure_agent(force_refresh=True)
                            except Exception:
                                pass

                    threading.Thread(target=_warmup_bg, daemon=True).start()
                    return agent

        # Non-blocking background Split-Brain GPU refresh (fast 5s retry if Vision isn't online yet, 25s otherwise)
        refresh_interval = 5.0 if not self._agent.vision_available else 25.0
        if force_refresh or (now - self._last_discovery >= refresh_interval):
            self._last_discovery = now

            def _refresh_bg() -> None:
                try:
                    sb = discover_split_brain_cuda()
                    if self._agent is None:
                        return
                    if sb["planner_url"]:
                        self._agent.proxy_url = sb["planner_url"]
                        self._agent.smart_proxy_url = sb["planner_url"]
                        self._agent._available_models = sb["planner_models"]
                        self._agent._loaded_models = list(sb["planner_models"])
                        if sb["planner_models"]:
                            self._agent.smart_model = sb["planner_models"][0]
                        self._agent._route_generation = ""
                    if sb.get("fast_url") and sb.get("fast_model"):
                        self._agent.fast_proxy_url = sb["fast_url"]
                        self._agent.fast_model = sb["fast_model"]
                    else:
                        self._agent.fast_proxy_url = ""
                        self._agent.fast_model = ""
                    if sb["vision_url"] and sb["vision_model"]:
                        self._agent.vision_proxy_url = sb["vision_url"]
                        self._agent.vision_model = sb["vision_model"]
                        self._agent.vision_available = True
                        self._agent.computer.vision_proxy_url = sb["vision_url"]
                        self._agent.computer.vision_model = sb["vision_model"]
                        self._agent.computer.vision_available = True
                    else:
                        self._agent.vision_proxy_url = ""
                        self._agent.vision_model = ""
                        self._agent.vision_available = False
                        self._agent.computer.vision_proxy_url = ""
                        self._agent.computer.vision_model = ""
                        self._agent.computer.vision_available = False
                    r_url = sb.get("reflex_vision_url") or sb.get("vision_url") or ""
                    r_mod = sb.get("reflex_vision_model") or sb.get("vision_model") or ""
                    self._agent.reflex_vision_url = r_url
                    self._agent.reflex_vision_model = r_mod
                    self._agent.computer.reflex_vision_url = r_url
                    self._agent.computer.reflex_vision_model = r_mod
                except Exception:
                    pass

            threading.Thread(target=_refresh_bg, daemon=True).start()
        return self._agent

    def health(self) -> dict[str, Any]:
        agent = self._agent
        return {
            "ok": True,
            "service": "onionmint-copilot-daemon",
            "initializing": agent is None,
            "busy": self._run_lock.locked(),
            "planner_url": agent.proxy_url if agent else "",
            "planner_model": agent.planner_model if agent else "",
            "fast_url": agent.fast_proxy_url if agent else "",
            "fast_model": agent.fast_model if agent else "",
            "vision_url": agent.vision_proxy_url if agent else "",
            "vision_model": agent.vision_model if agent else "",
            "vision_available": bool(agent.vision_available) if agent else False,
            "reflex_url": getattr(agent, "reflex_vision_url", "") if agent else "",
            "reflex_model": getattr(agent, "reflex_vision_model", "") if agent else "",
        }

    def recent_runs(self) -> dict[str, Any]:
        return {
            "ok": True,
            "busy": self._run_lock.locked(),
            "count": len(self._recent_runs),
            "runs": list(self._recent_runs),
        }

    def preobserve_async(self) -> None:
        if self._run_lock.locked() or self._agent is None:
            return

        def _worker() -> None:
            if self._run_lock.locked() or not self._preobs_lock.acquire(blocking=False):
                return
            try:
                if self._agent is not None and not self._run_lock.locked():
                    self._agent.computer.pre_observe("")
            except Exception:
                pass
            finally:
                self._preobs_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def cancel(self, run_id: str = "") -> bool:
        if run_id and self._active_run_id and run_id != self._active_run_id:
            return False
        self._abort_event.set()
        if self._agent is not None:
            try:
                self._agent.hud.clear_overlay()
            except Exception:
                pass
        return True

    def run_goal(self, req: dict[str, Any]) -> dict[str, Any]:
        goal = str(req.get("goal", "")).strip()
        if not goal:
            return {"ok": False, "outcome": "failed", "summary": "Empty goal."}
        run_id = str(req.get("run_id", "")).strip() or None
        requested_model = str(req.get("model", "")).strip()
        proxy_url = str(req.get("proxy_url", "")).strip()
        route_gen = str(req.get("route_generation", "")).strip()
        auto_approve = bool(req.get("auto_approve", False))
        max_steps = int(req.get("max_steps", 20) or 20)

        with self._run_lock:
            self._active_run_id = run_id or ""
            self._abort_event.clear()
            try:
                if not self._init_done.is_set():
                    self._init_done.wait(timeout=8.0)
                agent = self._ensure_agent(proxy_url=proxy_url)
                # Respect explicit non-auto model selection against Tray if requested
                if requested_model and requested_model.lower() != "auto" and proxy_url:
                    base, avail, loaded = discover_local_proxy_with_loaded(proxy_url)
                    if base:
                        agent.proxy_url = base
                        agent._available_models = avail
                        agent._loaded_models = loaded
                        agent._route_generation = route_gen
                agent._requested_model = requested_model
                agent.max_steps = max_steps
                agent.hud.run_id = run_id
                agent.hud.auto_approve = auto_approve
                agent._abort_event = self._abort_event
                agent.computer.set_abort_event(self._abort_event)

                # Refresh badge cleanly
                auto_p, _v, badge = pick_models(
                    agent._available_models, requested_model, goal=goal, loaded=agent._loaded_models
                )
                agent.planner_model = auto_p
                if agent.vision_available and agent.vision_proxy_url != agent.proxy_url:
                    agent.hud.agent = f"Split-Brain · {agent.planner_model} + {agent.vision_model}"
                else:
                    agent.hud.agent = badge

                res = agent.run(goal)
                outcome = "success" if res.ok else ("stopped" if res.error == "human_interrupt" else "failed")
                if res.planner_model == "guide-pointer" or (res.steps and res.steps[-1].get("tool") == "gui_point_element" and res.ok):
                    outcome = "guide"
                elif res.error == "clarify":
                    outcome = "clarify"
                out_payload = {
                    "ok": res.ok,
                    "run_id": run_id,
                    "project": "OnionMint",
                    "agent": agent.hud.agent,
                    "outcome": outcome,
                    "summary": res.answer or res.error or "Completed.",
                    "last_command": goal,
                    "planner_model": res.planner_model,
                    "elapsed_sec": res.elapsed_sec,
                    "steps": res.steps,
                }
                self._recent_runs.append({**out_payload, "ts": round(time.time(), 1)})
                self._recent_runs = self._recent_runs[-5:]
                return out_payload
            except Exception as exc:
                err_payload = {
                    "ok": False,
                    "run_id": run_id,
                    "project": "OnionMint",
                    "agent": "@Computer",
                    "outcome": "failed",
                    "summary": str(exc),
                    "last_command": goal,
                }
                self._recent_runs.append({**err_payload, "ts": round(time.time(), 1)})
                self._recent_runs = self._recent_runs[-5:]
                return err_payload
            finally:
                self._active_run_id = ""
                if self._agent is not None:
                    self._agent._abort_event = None
                    self._agent.computer.set_abort_event(None)


def serve(port: int = 17443, hook_port: int = 17442, host: str = "127.0.0.1") -> int:
    daemon = WarmCopilotDaemon(hook_port=hook_port, defer_init=True)
    stop_flag = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _is_loopback(self) -> bool:
            ip = str((self.client_address or ("", 0))[0] or "")
            return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, daemon.health())
                return
            if self.path in ("/last_run", "/runs"):
                self._send_json(200, daemon.recent_runs())
                return
            self._send_json(404, {"ok": False})

        def do_POST(self) -> None:
            # Strict security boundary: all mutating/execution endpoints remain loopback-only even if --host 0.0.0.0 is used for read-only LAN logs!
            if not self._is_loopback():
                self._send_json(403, {"ok": False, "error": "Mutating endpoints are loopback-only."})
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(min(length, 65536)).decode("utf-8", errors="replace") if length > 0 else "{}"
            try:
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                data = {}

            if self.path == "/preobserve":
                daemon.preobserve_async()
                self._send_json(200, {"ok": True})
                return
            if self.path == "/cancel":
                ok = daemon.cancel(str(data.get("run_id", "")))
                self._send_json(200, {"ok": ok})
                return
            if self.path == "/run":
                result = daemon.run_goal(data)
                self._send_json(200, result)
                return
            if self.path == "/shutdown":
                self._send_json(200, {"ok": True})
                stop_flag.set()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._send_json(404, {"ok": False})

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if daemon._agent is not None:
            try:
                daemon._agent.computer.close()
            except Exception:
                pass
        srv.server_close()
    return 0


def main() -> int:
    default_host = os.environ.get("ONIONMINT_DAEMON_HOST", "").strip() or "127.0.0.1"
    ap = argparse.ArgumentParser(description="OnionMint Warm Persistent Copilot Daemon")
    ap.add_argument("--host", type=str, default=default_host)
    ap.add_argument("--port", type=int, default=17443)
    ap.add_argument("--hook-port", type=int, default=17442)
    args = ap.parse_args()
    return serve(port=args.port, hook_port=args.hook_port, host=args.host)


if __name__ == "__main__":
    sys.exit(main())
