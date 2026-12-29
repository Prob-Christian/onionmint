"""Unit tests for OnionMint Island @Computer Mint Overlay, Guide Mode, and Fast Native UIA."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from onionmint.copilot_agent.controllers.computer_controller import (
    ComputerController,
    HumanInterruptError,
    parse_vision_grounding_box,
)
from onionmint.copilot_agent.hud_bridge import IslandHudBridge
from onionmint.copilot_agent.planner import ThreeControllerAgent, discover_split_brain_cuda

ROOT_DIR = Path(__file__).resolve().parents[1]
ISLAND_DIR = ROOT_DIR / "island"


def test_island_mint_overlay_wiring_in_rust_and_frontend():
    rs_src = (ISLAND_DIR / "src-tauri" / "src" / "lib.rs").read_text(encoding="utf-8")
    for token in (
        'struct OverlayEvent',
        'struct OverlayTarget',
        'fn ensure_overlay_window',
        'fn push_overlay_event',
        'fn clear_overlay',
        'fn set_overlay_state',
        '"/hook/overlay"',
        'set_ignore_cursor_events(true)',
        'set_focusable(false)',
        'ONIONMINT_ALLOW_DIRECT_CUDA',
    ):
        assert token in rs_src, f"Missing Rust overlay token {token!r}"

    cap = json.loads((ISLAND_DIR / "src-tauri" / "capabilities" / "default.json").read_text(encoding="utf-8"))
    assert "island" in cap["windows"] and "overlay" in cap["windows"]

    overlay_tsx = (ISLAND_DIR / "src" / "components" / "MintOverlay.tsx").read_text(encoding="utf-8")
    for tok in ("island:overlay", "om-edge-aura", "om-arrow-flow", "om-spotlight-inner", "om-click-ripple"):
        assert tok in overlay_tsx, f"Missing MintOverlay token {tok!r}"

    app_tsx = (ISLAND_DIR / "src" / "App.tsx").read_text(encoding="utf-8")
    assert "MintOverlay" in app_tsx and "overlay" in app_tsx


def test_hud_bridge_emit_overlay_and_guide_mode_pointer():
    received: list[tuple[str, dict]] = []

    class HookHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n).decode("utf-8") if n else "{}"
            received.append((self.path, json.loads(raw)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
    port = srv.server_address[1]
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        hud = IslandHudBridge(hook_port=port, run_id="run-test-1")
        cc = ComputerController("http://127.0.0.1:11491", hud=hud)
        fake_obs = {
            "ok": True,
            "title": "Notepad",
            "hwnd": 12345,
            "display": "",
            "screen_w": 1920,
            "screen_h": 1080,
            "count": 2,
            "elements": [
                {"id": 1, "type": "Button", "name": "Don't save", "x": 920, "y": 540, "left": 860, "top": 520, "width": 120, "height": 40},
                {"id": 2, "type": "Button", "name": "Cancel", "x": 1060, "y": 540, "left": 1010, "top": 520, "width": 100, "height": 40},
            ],
        }
        with patch.object(cc._daemon, "observe", return_value=fake_obs):
            res = cc.gui_point_element(name="don't save")
        cc.close()

        assert res["ok"] is True
        assert res["mode"] == "guide"
        assert res["pointed"] == "Don't save"
        assert res["coords"] == [920, 540]
        overlay_hits = [p for path, p in received if path == "/hook/overlay"]
        assert len(overlay_hits) == 1
        assert overlay_hits[0]["active"] is True
        assert overlay_hits[0]["mode"] == "guide"
        assert overlay_hits[0]["run_id"] == "run-test-1"
        assert overlay_hits[0]["target"]["cx"] == 920.0
        assert overlay_hits[0]["target"]["w"] == 120.0
    finally:
        srv.shutdown()
        srv.server_close()


def test_planner_guide_fast_path_and_human_interrupt():
    events: list[tuple[str, dict]] = []

    class FakeProxyAndHook(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/v1/models":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{"id": "qwen3.5-4b", "loaded": True}]}).encode())
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n).decode("utf-8") if n else "{}"
            events.append((self.path, json.loads(raw)))
            if self.path == "/v1/chat/completions":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                reply = {
                    "choices": [
                        {"message": {"content": '{"tool":"gui_click_element","args":{"button_name":"Equals"}}'}}
                    ]
                }
                self.wfile.write(json.dumps(reply).encode())
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeProxyAndHook)
    port = srv.server_address[1]
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        with patch.dict(os.environ, {"ONIONMINT_ALLOW_DIRECT_CUDA": "0"}, clear=False):
            agent = ThreeControllerAgent(proxy_url=f"http://127.0.0.1:{port}", hook_port=port, max_steps=3)
            fake_obs = {
                "ok": True,
                "title": "Calculator",
                "hwnd": 999,
                "display": "",
                "screen_w": 1920,
                "screen_h": 1080,
                "count": 1,
                "elements": [{"id": 1, "type": "Button", "name": "Equals", "x": 500, "y": 400, "left": 470, "top": 380, "width": 60, "height": 40}],
            }
            with patch.object(agent.computer._daemon, "observe", return_value=fake_obs):
                guide_res = agent.run("Show me Equals button")
            assert guide_res.ok is True
            assert guide_res.planner_model == "guide-pointer"
            done_events = [p for path, p in events if path == "/hook/done"]
            assert done_events and done_events[-1]["outcome"] == "guide"

            # Now test HumanInterruptError cleanly aborts and clears overlay
            events.clear()
            def _raise_interrupt(**_kwargs):
                raise HumanInterruptError("Paused — you took over mouse control.")

            with patch.dict(agent._tools, {"gui_click_element": _raise_interrupt}):
                int_res = agent.run("Press equals on calculator")
            assert int_res.ok is False
            assert int_res.error == "human_interrupt"
            ov_events = [p for path, p in events if path == "/hook/overlay"]
            assert any(e.get("active") is True and e.get("mode") == "act" for e in ov_events)
            assert ov_events[-1].get("active") is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_parse_vision_grounding_box_formats():
    # 1. Qwen3-VL normalized 0..1000 bbox JSON
    b1 = parse_vision_grounding_box('{"x1": 500, "y1": 250, "x2": 600, "y2": 350}', 1920, 1080)
    assert b1 is not None
    assert b1["left"] == 960 and b1["top"] == 270
    assert b1["width"] == 192 and b1["height"] == 108
    assert b1["x"] == 1056 and b1["y"] == 324

    # 2. Array bbox with <think> stripped
    b2 = parse_vision_grounding_box('<think>locating icon</think>{"bbox":[100,200,150,250]}', 1000, 1000)
    assert b2 is not None and b2["left"] == 100 and b2["top"] == 200 and b2["x"] == 125 and b2["y"] == 225

    # 3. Simple point fallback
    b3 = parse_vision_grounding_box('{"x": 500, "y": 500}', 1920, 1080)
    assert b3 is not None and b3["x"] == 960 and b3["y"] == 540


def test_split_brain_discovery_and_auto_vision_fallback():
    planner_hits: list[dict] = []
    vision_hits: list[dict] = []

    class PlannerSrv(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "data": [{
                    "id": "smart-planner",
                    "architecture": {"input_modalities": ["text"]},
                    "meta": {"n_params": 14800000000},
                }]
            }).encode())

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            planner_hits.append(json.loads(self.rfile.read(n).decode()))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    class VisionSrv(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "data": [{
                    "id": "vision-grounder",
                    "architecture": {"input_modalities": ["text", "image"]},
                    "meta": {"n_params": 8200000000},
                }]
            }).encode())

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            vision_hits.append(json.loads(self.rfile.read(n).decode()))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            reply = {"choices": [{"message": {"content": '{"x1":400,"y1":500,"x2":460,"y2":560}'}}]}
            self.wfile.write(json.dumps(reply).encode())

    p_srv = ThreadingHTTPServer(("127.0.0.1", 0), PlannerSrv)
    v_srv = ThreadingHTTPServer(("127.0.0.1", 0), VisionSrv)
    p_url = f"http://127.0.0.1:{p_srv.server_address[1]}"
    v_url = f"http://127.0.0.1:{v_srv.server_address[1]}"
    Thread(target=p_srv.serve_forever, daemon=True).start()
    Thread(target=v_srv.serve_forever, daemon=True).start()

    try:
        env = {
            "ONIONMINT_ALLOW_DIRECT_CUDA": "1",
            "ONIONMINT_DIRECT_LLM_URL": p_url,
            "ONIONMINT_VISION_LLM_URL": v_url,
        }
        with patch.dict(os.environ, env, clear=False):
            sb = discover_split_brain_cuda()
            assert sb["planner_url"] == p_url
            assert sb["planner_models"] == ["smart-planner"]
            assert sb["vision_url"] == v_url
            assert sb["vision_model"] == "vision-grounder"

            agent = ThreeControllerAgent(proxy_url=p_url, hook_port=p_srv.server_address[1])
            assert agent.proxy_url == p_url
            assert agent.vision_proxy_url == v_url
            assert agent.vision_model == "vision-grounder"
            assert agent.vision_available is True
            assert "Split-Brain" in agent.hud.agent or "4-GPU" in agent.hud.agent

            # When UIA returns no matching button, gui_point_element falls back to the dedicated Vision GPU!
            empty_obs = {"ok": True, "title": "CapCut", "hwnd": 42, "display": "", "screen_w": 1920, "screen_h": 1080, "count": 0, "elements": []}
            fake_snap = {"ok": True, "width": 1920, "height": 1080, "scaled_w": 1280, "scaled_h": 720, "jpeg_b64": "AAAA"}
            with patch.object(agent.computer._daemon, "observe", return_value=empty_obs), \
                 patch.object(agent.computer._daemon, "screenshot", return_value=fake_snap), \
                 patch.object(agent.computer._daemon, "screenshot_crop", return_value=None):
                res = agent.computer.gui_point_element(name="Razor blade icon")
            agent.computer.close()

            assert res["ok"] is True
            assert res["source"] == "vision"
            assert len(vision_hits) == 1
            assert vision_hits[0]["model"] == "vision-grounder"
            assert res["coords"] == [825, 572]
    finally:
        p_srv.shutdown()
        p_srv.server_close()
        v_srv.shutdown()
        v_srv.server_close()


def test_fast_960_vision_retry_and_rich_gestures_and_live_voice_ui():
    # Verify Live Voice & mid-task steering exist in DynamicIsland.tsx
    di_src = (ISLAND_DIR / "src" / "components" / "DynamicIsland.tsx").read_text(encoding="utf-8")
    for tok in ("liveComputerRef", "Live voice", "Pivoting →"):
        assert tok in di_src, f"Missing Live Voice token {tok!r}"

    # Verify 960x540 default vision capture + 1280x720 high-res retry on not_found
    snap_sizes: list[tuple[int, int]] = []
    call_num = [0]

    class RetryVisionSrv(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(n)
            call_num[0] += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            content = '{"not_found":true}' if call_num[0] == 1 else '{"x1":100,"y1":100,"x2":200,"y2":200}'
            self.wfile.write(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    vsrv = ThreadingHTTPServer(("127.0.0.1", 0), RetryVisionSrv)
    vurl = f"http://127.0.0.1:{vsrv.server_address[1]}"
    Thread(target=vsrv.serve_forever, daemon=True).start()
    try:
        cc = ComputerController(vurl, vision_model="vision-grounder", vision_proxy_url=vurl, vision_available=True)

        def fake_snap(width=960, height=540):
            snap_sizes.append((width, height))
            return {"ok": True, "width": 1920, "height": 1080, "scaled_w": width, "scaled_h": height, "jpeg_b64": "AAAA"}

        with patch.object(cc._daemon, "screenshot", side_effect=fake_snap):
            box, err = cc._ground_target_via_vision("tiny toolbar icon")
        assert err == "" and box is not None
        assert snap_sizes == [(560, 315), (1120, 630)]

        # Verify gui_scroll, gui_right_click, gui_double_click, and gui_drag wire cleanly
        fake_obs = {
            "ok": True,
            "title": "DemoApp",
            "hwnd": 7,
            "display": "",
            "screen_w": 1920,
            "screen_h": 1080,
            "count": 2,
            "elements": [
                {"id": 1, "type": "Button", "name": "Slider", "x": 300, "y": 400, "left": 280, "top": 385, "width": 40, "height": 30},
                {"id": 2, "type": "Button", "name": "DropZone", "x": 600, "y": 400, "left": 560, "top": 385, "width": 80, "height": 30},
            ],
        }
        with patch.object(cc._daemon, "observe", return_value=fake_obs), \
             patch.object(cc._daemon, "mark_frame", return_value={"ok": True}), \
             patch.object(cc._daemon, "wait_change", return_value={"ok": True, "changed": True, "elapsed_ms": 120}), \
             patch("onionmint.copilot_agent.controllers.computer_controller._scroll_ctypes") as m_scroll, \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_click_ctypes") as m_click, \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_drag_ctypes") as m_drag:
            r_sc = cc.gui_scroll(direction="down", clicks=4)
            r_rc = cc.gui_right_click(button_name="Slider")
            r_dc = cc.gui_double_click(button_name="Slider")
            r_dg = cc.gui_drag(from_target="Slider", to_target="DropZone")
        cc.close()

        assert r_sc["ok"] is True and m_scroll.called
        assert r_rc["ok"] is True and r_dc["ok"] is True and m_click.call_count == 2
        assert r_dg["ok"] is True and r_dg["from"] == [300, 400] and r_dg["to"] == [600, 400] and m_drag.called
    finally:
        vsrv.shutdown()
        vsrv.server_close()


def test_speculative_preobserve_cache_hit_and_warm_whisper_wiring():
    cc = ComputerController("http://127.0.0.1:11491")
    calls = [0]

    def fake_obs(hint=""):
        calls[0] += 1
        return {
            "ok": True,
            "title": "Calculator",
            "hwnd": 11,
            "display": "Display is 0",
            "screen_w": 1920,
            "screen_h": 1080,
            "count": 1,
            "elements": [{"id": 1, "type": "Button", "name": "Equals", "x": 1600, "y": 750, "left": 1540, "top": 730, "width": 120, "height": 40}],
        }

    with patch.object(cc._daemon, "observe", side_effect=fake_obs), \
         patch.object(cc._daemon, "mark_frame", return_value={"ok": True}):
        cc.pre_observe("")
        assert calls[0] == 1
        # Immediately consuming gui_observe hits the 0ms speculative cache without calling UIA again!
        res = cc.gui_observe("Calculator")
        assert res["ok"] is True
        assert res["backend"] == "speculative-cache"
        assert res["observe_ms"] == 0
        assert calls[0] == 1
    cc.close()

    wv_src = (ISLAND_DIR / "src-tauri" / "src" / "whisper_voice.rs").read_text(encoding="utf-8")
    for tok in ("whisper-server.exe", "transcribe_via_server", "fire_speculative_preobserve", "prewarm_whisper_server_bg"):
        assert tok in wv_src, f"Missing warm whisper token {tok!r}"


def test_takeover_monitor_mid_llm_and_universal_app_launcher():
    import threading
    import time as _time
    from onionmint.copilot_agent.controllers.terminal_controller import TerminalController

    # 1. Universal Windows app launcher resolves MS Paint -> mspaint.exe and fails honestly on bogus apps without popping error dialogs
    tc = TerminalController(IslandHudBridge())
    with patch("onionmint.copilot_agent.controllers.terminal_controller.subprocess.Popen") as m_popen:
        r_paint = tc.os_open_app("MS Paint")
        assert r_paint["ok"] is True
        assert "mspaint" in str(r_paint.get("launched", "")).lower() or "paint" in str(r_paint.get("launched", "")).lower()
        assert m_popen.called

    with patch.object(TerminalController, "_resolve_start_app", return_value=None):
        r_missing = tc.os_open_app("definitely_not_a_real_windows_app_xyz999")
        assert r_missing["ok"] is False
        assert "not found" in str(r_missing.get("error", "")).lower()

    # 2. Mid-LLM abort_event cancels slow planner call in <300ms (continuous UserTakeoverMonitor path)
    class SlowLLM(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "slow-model", "loaded": True}]}).encode())

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(n)
            if self.path == "/v1/chat/completions":
                _time.sleep(3.0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"{\\"done\\":true,\\"answer\\":\\"late\\"}"}}]}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowLLM)
    port = srv.server_address[1]
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with patch.dict(os.environ, {"ONIONMINT_ALLOW_DIRECT_CUDA": "0"}, clear=False):
            agent = ThreeControllerAgent(proxy_url=f"http://127.0.0.1:{port}", hook_port=port, max_steps=3)
            ev = threading.Event()
            agent._abort_event = ev

            def _fire_takeover():
                _time.sleep(0.18)
                agent._takeover_reason = "Paused — you took over mouse control."
                ev.set()

            Thread(target=_fire_takeover, daemon=True).start()
            t0 = _time.perf_counter()
            with patch.object(agent.computer._daemon, "observe", return_value={"ok": True, "title": "Desktop", "hwnd": 1, "count": 0, "elements": []}):
                res = agent.run("Analyze my desktop layout and summarize")
            dt = _time.perf_counter() - t0
            assert res.ok is False
            assert res.error == "human_interrupt"
            assert "took over" in res.answer.lower()
            assert dt < 1.2, f"Expected <1.2s mid-LLM takeover cancel, took {dt:.2f}s"
    finally:
        srv.shutdown()
        srv.server_close()


def test_gui_draw_strokes_compact_pill_and_smart_routing():
    cc = ComputerController("http://127.0.0.1:11491")
    fake_paint_obs = {
        "ok": True,
        "title": "Untitled - Paint",
        "hwnd": 777,
        "win_rect": {"left": 200, "top": 60, "width": 1400, "height": 900},
        "display": "",
        "screen_w": 1920,
        "screen_h": 1080,
        "count": 2,
        "elements": [{"id": 1, "type": "Button", "name": "Pencil", "x": 380, "y": 150, "left": 360, "top": 135, "width": 40, "height": 30}],
    }
    boat_strokes = [
        [[200, 660], [800, 660], [700, 800], [300, 800], [200, 660]],
        [[500, 660], [500, 220]],
        [[500, 240], [740, 560], [500, 560]],
    ]
    cur_pos = [0, 0]
    down_up_calls = [0]

    def _fake_mouse_event(flags, dx, dy, data, extra):
        if flags & 0x0001:  # MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
            cur_pos[0] = int(round(dx * 1919.0 / 65535.0))
            cur_pos[1] = int(round(dy * 1079.0 / 65535.0))
        elif flags in (0x0002, 0x0004):
            down_up_calls[0] += 1
        return 1

    def _fake_get_cursor(pt_ref):
        pt_ref._obj.x = cur_pos[0]
        pt_ref._obj.y = cur_pos[1]
        return 1

    with patch.object(cc._daemon, "observe", return_value=fake_paint_obs), \
         patch("onionmint.copilot_agent.controllers.computer_controller._smooth_move_ctypes"), \
         patch("onionmint.copilot_agent.controllers.computer_controller._force_foreground_hwnd"), \
         patch("onionmint.copilot_agent.controllers.computer_controller.ctypes.windll.user32.GetSystemMetrics", side_effect=lambda idx: 1920 if idx == 0 else 1080), \
         patch("onionmint.copilot_agent.controllers.computer_controller.ctypes.windll.user32.mouse_event", side_effect=_fake_mouse_event), \
         patch("onionmint.copilot_agent.controllers.computer_controller.ctypes.windll.user32.GetCursorPos", side_effect=_fake_get_cursor):
        res = cc.gui_draw_strokes(strokes=boat_strokes)
    cc.close()
    assert res["ok"] is True
    assert res["strokes_drawn"] == 3
    assert res["points_drawn"] == 7
    assert down_up_calls[0] == 6  # 3 LEFTDOWN + 3 LEFTUP

    # Verify compact running Onion pill exists in DynamicIsland.tsx & styles.css
    di_src = (ISLAND_DIR / "src" / "components" / "DynamicIsland.tsx").read_text(encoding="utf-8")
    css_src = (ISLAND_DIR / "src" / "styles.css").read_text(encoding="utf-8")
    assert "is-compact-tracker" in di_src and "om-compact-run" in di_src and "om-onion-pulse" in css_src
    assert "is-compact-done" in di_src and "om-compact-done" in di_src and "om-done-badge" in css_src


def test_universal_game_pro_app_inputs_auto_vision_and_sse_streaming():
    events: list[tuple[str, dict]] = []

    class SseAndVisionSrv(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "data": [{"id": "smart-planner", "loaded": True, "architecture": {"input_modalities": ["text", "image"]}}]
            }).encode())

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            events.append((self.path, body))
            if self.path == "/v1/chat/completions":
                # Vision screen read call (non-stream)
                if not body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "choices": [{"message": {"content": "Minecraft game world showing trees ahead and wooden pickaxe in hotbar."}}]
                    }).encode())
                    return
                # Streaming SSE planner call!
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    '{"tool":"gui_hold_key",',
                    '"args":{"keys":"w","duration_ms":300},',
                    '"done_after":true,"answer":"Walked forward toward the tree."}',
                ]
                for c in chunks:
                    self.wfile.write(f'data: {json.dumps({"choices":[{"delta":{"content":c}}]})}\n\n'.encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), SseAndVisionSrv)
    port = srv.server_address[1]
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with patch.dict(os.environ, {"ONIONMINT_ALLOW_DIRECT_CUDA": "0"}, clear=False):
            agent = ThreeControllerAgent(proxy_url=f"http://127.0.0.1:{port}", hook_port=port, max_steps=3)
            agent.vision_available = True
            agent.vision_proxy_url = f"http://127.0.0.1:{port}"
            agent.vision_model = "smart-planner"
            agent.computer.vision_available = True
            agent.computer.vision_proxy_url = f"http://127.0.0.1:{port}"
            agent.computer.vision_model = "smart-planner"

            zero_uia_game = {"ok": True, "title": "Minecraft 1.21", "hwnd": 55, "display": "", "screen_w": 1920, "screen_h": 1080, "count": 0, "elements": []}
            fake_snap = {"ok": True, "width": 1920, "height": 1080, "scaled_w": 768, "scaled_h": 432, "jpeg_b64": "AAAA"}
            with patch.object(agent.computer._daemon, "observe", return_value=zero_uia_game), \
                 patch.object(agent.computer._daemon, "screenshot", return_value=fake_snap), \
                 patch.object(agent.computer._daemon, "mark_frame", return_value={"ok": True}), \
                 patch.object(agent.computer._daemon, "wait_change", return_value={"ok": True, "changed": True, "elapsed_ms": 100}), \
                 patch("onionmint.copilot_agent.controllers.computer_controller._force_foreground_hwnd"), \
                 patch("onionmint.copilot_agent.controllers.computer_controller.send_hold_key_native", return_value=[0x57]) as m_hold, \
                 patch("onionmint.copilot_agent.controllers.computer_controller.send_mouse_look_native") as m_look:
                res = agent.run("Walk forward in Minecraft")
                look_r = agent.computer.gui_mouse_look(dx=180, dy=-20)
            assert res.ok is True
            assert m_hold.called
            assert look_r["ok"] is True and m_look.called
            # Verify Auto-Vision saw Minecraft on Turn 1 BEFORE SSE planner ran!
            chat_calls = [b for path, b in events if path == "/v1/chat/completions"]
            assert len(chat_calls) == 2
            assert chat_calls[0].get("stream") is None  # Auto-Vision screen_read
            assert chat_calls[1].get("stream") is True  # SSE planner
            assert "VISUAL SCREEN STATE" in chat_calls[1]["messages"][1]["content"]
            done_evs = [b for path, b in events if path == "/hook/done"]
            assert done_evs and done_evs[-1]["outcome"] == "success"
    finally:
        srv.shutdown()
        srv.server_close()


def test_app_playbooks_and_procedural_memory(tmp_path):
    from onionmint.copilot_agent import app_memory

    mem_file = tmp_path / "copilot_memory.json"
    with patch.object(app_memory, "_memory_file_path", return_value=mem_file):
        pb_cap = app_memory.get_app_playbook_and_memory(process_name="CapCut", title="CapCut", goal="Split clip at 5 seconds")
        assert "Ctrl+B" in pb_cap and "timeline" in pb_cap.lower()

        pb_game = app_memory.get_app_playbook_and_memory(process_name="chrome", title="Run 3", goal="open coolmathgames and play run 3")
        assert "gui_wait" in pb_game and "gui_reflex_loop" in pb_game

        app_memory.record_verified_lesson(
            process_name="CapCut",
            title="CapCut",
            goal="Split clip and delete tail",
            steps_log=[
                {"step": 1, "tool": "gui_vision_ground_click", "args": {"target_description": "timeline clip"}, "result": {"ok": True}},
                {"step": 2, "tool": "gui_hotkey", "args": {"keys": "ctrl+b"}, "result": {"ok": True}},
                {"step": 3, "tool": "gui_hotkey", "args": {"keys": "delete"}, "result": {"ok": True}},
            ],
        )
        recalled = app_memory.get_app_playbook_and_memory(process_name="CapCut", title="CapCut", goal="Split clip")
        assert "Learned from past verified runs" in recalled
        assert "ctrl+b" in recalled


def test_crop_zoom_som_and_system1_reflex_loop():
    calls: list[dict] = []

    class VisionStub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode())
            calls.append(body)
            sys_txt = body["messages"][0]["content"]
            if "numbered green boxes" in sys_txt:
                ans = '{"id": 2}'
            elif "Zoomed-in desktop crop" in sys_txt:
                ans = '{"x1":400,"y1":400,"x2":600,"y2":600}'
            elif "System 1" in sys_txt:
                # 2 active ticks then done:true
                reflex_n = sum(1 for c in calls if "System 1" in c["messages"][0]["content"])
                if reflex_n <= 2:
                    ans = '{"key":"space","ms":160,"mouse_dx":0,"click":"none","done":false,"state":"jumping gap"}'
                else:
                    ans = '{"key":"none","ms":100,"mouse_dx":0,"click":"none","done":true,"state":"level clear"}'
            else:
                ans = '{"x1":200,"y1":300,"x2":260,"y2":350}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": ans}}]}).encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), VisionStub)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        from onionmint.copilot_agent.controllers.computer_controller import ComputerController

        cc = ComputerController(
            url,
            vision_model="qwen4-35b",
            vision_proxy_url=url,
            vision_available=True,
            reflex_vision_url=url,
            reflex_vision_model="qwen3-vl-2b",
        )
        # 1. Test Set-of-Mark exact box lock on big vision model + mismatch guard + 2B skip + TabItem filter
        cc._last_elements = {
            1: {"id": 1, "type": "Button", "name": "Home", "x": 100, "y": 50, "left": 80, "top": 35, "width": 40, "height": 30},
            2: {"id": 2, "type": "Button", "name": "Split", "x": 320, "y": 700, "left": 300, "top": 685, "width": 40, "height": 30},
            3: {"id": 3, "type": "Button", "name": "Numbers", "x": 310, "y": 125, "left": 280, "top": 110, "width": 60, "height": 30},
            4: {"id": 4, "type": "TabItem", "name": "Run 3 - Play Online at Coolmath Games", "x": 80, "y": 18, "left": 10, "top": 4, "width": 160, "height": 28},
        }
        cc._last_by_name = {e["name"].lower(): e for e in cc._last_elements.values()}
        # Browser TabItem is ignored unless caller explicitly asks for a tab
        assert cc._resolve_element(name="Run 3") is None
        assert cc._resolve_element(name="Run 3 tab") is None
        with patch.object(cc._daemon, "screenshot_som", return_value={"ok": True, "jpeg_b64": "AAAA"}):
            som_box = cc._try_som_grounding("Split clip icon")
            assert som_box is not None and som_box["id"] == 2 and som_box["_grounding_mode"] == "som"
            # Mismatched target ('Play' vs returned box 'Split') MUST be rejected!
            assert cc._try_som_grounding("Download archive") is None
            # Tiny 2B model skips SoM completely (goes straight to pixel Crop-and-Zoom)
            cc.vision_model = "qwen3-vl-2b"
            assert cc._try_som_grounding("Split clip icon") is None
            cc.vision_model = "qwen4-35b"

        # 2. Test 2-Pass Crop-and-Zoom coordinate projection
        fake_full = {"ok": True, "width": 1920, "height": 1080, "scaled_w": 672, "scaled_h": 378, "jpeg_b64": "AAAA"}
        fake_crop = {"ok": True, "crop_x": 220, "crop_y": 210, "crop_w": 440, "crop_h": 280, "scaled_w": 560, "scaled_h": 360, "jpeg_b64": "BBBB"}
        with patch.object(cc._daemon, "screenshot", return_value=fake_full), \
             patch.object(cc._daemon, "screenshot_crop", return_value=fake_crop):
            zbox, zerr = cc._ground_target_via_vision("Tiny icon", refine_zoom=True)
        assert zbox is not None and not zerr
        assert zbox["_grounding_mode"] == "crop-zoom"
        # Centered (500/1000) inside crop (220+220=440, 210+140=350)
        assert zbox["x"] == 440 and zbox["y"] == 350

        # 3. Test System 1 Reflex Loop (VLM mode when screenshot_crop unavailable)
        with patch.object(cc._daemon, "screenshot_crop", return_value=None), \
             patch.object(cc._daemon, "screenshot", return_value={"ok": True, "width": 1920, "height": 1080, "jpeg_b64": "CCCC"}), \
             patch("onionmint.copilot_agent.controllers.computer_controller.send_hold_key_native", return_value=[0x20]) as m_hold:
            rr = cc.gui_reflex_loop(objective="Jump over gaps in Run 3", duration_sec=6.0, allowed_keys=["left", "right", "space"])
        assert rr["ok"] is True
        assert rr["ticks"] == 3
        assert rr["ended_early"] is True
        assert rr["last_state"] == "level clear"
        assert m_hold.call_count == 2

        # 4. Test Hybrid 10 Hz Visual-Servo Reflex Loop (starts on frozen frame, steers right away from left void, jumps center gap!)
        servo_frames = iter([
            {"ok": True, "jpeg_b64": "F1", "zone_l": 100, "zone_c": 100, "zone_far_c": 100, "zone_r": 100, "motion_pct": 0.0},
            {"ok": True, "jpeg_b64": "F2", "zone_l": 15, "zone_c": 85, "zone_far_c": 85, "zone_r": 95, "motion_pct": 4.2},
            {"ok": True, "jpeg_b64": "F3", "zone_l": 85, "zone_c": 88, "zone_far_c": 90, "zone_r": 84, "motion_pct": 4.8},
            {"ok": True, "jpeg_b64": "F4", "zone_l": 85, "zone_c": 88, "zone_far_c": 90, "zone_r": 84, "motion_pct": 4.9},
            {"ok": True, "jpeg_b64": "F5", "zone_l": 15, "zone_c": 10, "zone_far_c": 15, "zone_r": 18, "motion_pct": 5.1},
            None,
        ])
        servo_keys: list[str] = []
        with patch.object(cc._daemon, "screenshot_crop", side_effect=lambda *a, **kw: next(servo_frames, None)), \
             patch.object(cc._daemon, "screenshot", return_value=None), \
             patch("onionmint.copilot_agent.controllers.computer_controller.send_hold_key_native", side_effect=lambda k, **kw: servo_keys.append(k) or [0x20]):
            sr = cc.gui_reflex_loop(objective="Play Run 3 and jump gaps", duration_sec=4.0, allowed_keys=["left", "right"])
        assert sr["ok"] is True and sr["ticks"] == 5
        assert servo_keys == ["space", "right", "space"], f"Expected [space, right, space], got {servo_keys}"
        cc.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_live_screen_bbox_and_closed_loop_menu_recovery():
    """Verify Live-Screen Mode uses native bbox_2d, verifies Play menu actually cleared before entering gameplay,
    and recovers mid-stream if a Play/Retry menu appears instead of spamming keyboard inputs."""
    inspect_n = {"n": 0}
    ground_n = {"n": 0}

    class LiveStub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode())
            msgs = body.get("messages") or []
            first_c = msgs[0].get("content", "")
            is_ground = isinstance(first_c, list) and any(
                isinstance(p, dict) and "bbox_2d" in str(p.get("text", "")) for p in first_c
            )
            if is_ground:
                ground_n["n"] += 1
                # Return exact Play/Retry button bbox_2d centered at (500, 680)
                ans = '{"bbox_2d": [380, 620, 620, 740]}'
            else:
                inspect_n["n"] += 1
                # Frame 1: Play menu visible -> click #1
                # Frame 2: Play menu STILL visible (e.g. click #1 absorbed by focus) -> MUST NOT enter gameplay; click #2!
                # Frame 3: In-game prompt ("Press up or space to jump.") -> NOW enter gameplay!
                # Frame 4+: Active gameplay
                if inspect_n["n"] in (1, 2):
                    ans = '{"has_button":true,"button":"Play","in_game":false,"is_blank_or_loading":false,"game_over":false}'
                elif inspect_n["n"] == 3:
                    ans = '{"has_button":true,"button":"Press up or space to jump.","in_game":true,"is_blank_or_loading":false,"game_over":false}'
                else:
                    ans = '{"has_button":false,"button":"none","in_game":true,"is_blank_or_loading":false,"game_over":false}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": ans}}]}).encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), LiveStub)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        from onionmint.copilot_agent.controllers.computer_controller import ComputerController

        cc = ComputerController(
            url,
            vision_model="qwen3.8-27b",
            vision_proxy_url=url,
            vision_available=True,
            reflex_vision_url=url,
            reflex_vision_model="qwen3-vl-2b",
        )
        cc._last_process = "chrome"
        cc._last_title = "coolmathgames.com/0-run-3 - Google Chrome"
        cc._last_win_rect = {"left": 0, "top": 0, "width": 1600, "height": 900}

        clicked_pts: list[tuple[int, int]] = []
        pressed_keys: list[str] = []
        crop_calls = {"n": 0}

        def _fake_crop(cx, cy, cw, ch, out_w=384, out_h=256, include_jpeg=True):
            crop_calls["n"] += 1
            # Phase 1 consumes 4 crop calls (frame 1, frame 2 + 2x zoom crop, frame 3 verify); Phase 2 consumes 3 frames then ends
            if crop_calls["n"] > 7:
                return None
            return {
                "ok": True,
                "jpeg_b64": "AAAA",
                "mean_luma": 80,
                "zone_l": 90,
                "zone_c": 90,
                "zone_r": 90,
                "zone_far_l": 90,
                "zone_far_c": 90,
                "zone_far_r": 90,
                "motion_pct": 4.5,
            }

        with patch.object(cc._daemon, "screenshot_crop", side_effect=_fake_crop), \
             patch.object(cc._daemon, "screenshot", return_value=None), \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_click_ctypes", side_effect=lambda x, y, **kw: clicked_pts.append((x, y))), \
             patch("onionmint.copilot_agent.controllers.computer_controller.send_hold_key_native", side_effect=lambda k, **kw: pressed_keys.append(k) or [0x20]):
            res = cc.gui_live_screen_play(objective="Play Run 3", duration_sec=3.0, max_watch_sec=10.0)

        assert res["ok"] is True and res["live_screen_mode"] is True
        # Strict whole-word menu button filter blocks instruction banners ("Use Stream...", "Press space to jump")
        assert cc._is_clickable_menu_button("Play") is True
        assert cc._is_clickable_menu_button("Retry") is True
        assert cc._is_clickable_menu_button("Skip Ad") is True
        assert cc._is_clickable_menu_button("Use Stream to play") is False
        assert cc._is_clickable_menu_button("Press up or space to jump.") is False
        # Must have clicked Play TWICE (verified frame 2 was still on Play menu -> zoomed retry!) before entering gameplay!
        assert res["play_clicks"] == 2
        assert len(clicked_pts) == 2
        assert ground_n["n"] >= 2
        # Verify bbox_2d (y=680 inside crop [272, 135, 896, 603]) landed at py ≈ 135 + 0.68*603 = 545 (NOT naive 500 -> 436!)
        assert clicked_pts[0][1] > 500
        assert any("2b-bbox" in ev for ev in res["watch_events"])
        assert any("2b-zoom" in ev for ev in res["watch_events"])
        cc.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_universal_live_screen_split_brain_all_apps():
    """Verify Universal Live-Screen Mode across ANY Windows app:
    1) Desktop 27B plans ONCE -> Laptop 2B executes all click/type/verify steps live via bbox_2d
    2) gui_vision_ground_click uses Laptop 2B bbox_2d first (~0.4-0.8s) and only falls back to Desktop 27B if screen didn't change."""
    desktop_calls: list[dict] = []
    laptop_calls: list[dict] = []

    class Desktop27BStub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode())
            desktop_calls.append(body)
            sys_txt = str((body.get("messages") or [{}])[0].get("content", ""))
            if "Plan-Once Strategist" in sys_txt:
                ans = json.dumps({
                    "use_live_screen": True,
                    "steps": [
                        {"op": "type_in", "target": "Search bar", "text": "Lose Yourself Eminem", "enter": True},
                        {"op": "click", "target": "green Play button"},
                    ],
                })
            else:
                # Desktop 27B precision fallback box
                ans = '{"x1":800,"y1":200,"x2":880,"y2":300}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": ans}}]}).encode())

    class Laptop2BStub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode())
            laptop_calls.append(body)
            msgs = body.get("messages") or []
            raw_m = json.dumps(msgs)
            if "bbox_2d" in raw_m:
                if "Search bar" in raw_m:
                    ans = '{"bbox_2d":[419,1,580,64]}'
                else:
                    ans = '{"bbox_2d":[821,210,875,305]}'
            elif "Live-Screen Windows app watcher" in raw_m:
                ans = '{"loading":false,"goal_done":true,"popup_button":"none","what_i_see":"Spotify is playing Lose Yourself by Eminem."}'
            else:
                ans = '{"observation":"Spotify search results for Eminem are visible."}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": ans}}]}).encode())

    srv_d = ThreadingHTTPServer(("127.0.0.1", 0), Desktop27BStub)
    srv_l = ThreadingHTTPServer(("127.0.0.1", 0), Laptop2BStub)
    url_d = f"http://127.0.0.1:{srv_d.server_address[1]}"
    url_l = f"http://127.0.0.1:{srv_l.server_address[1]}"
    Thread(target=srv_d.serve_forever, daemon=True).start()
    Thread(target=srv_l.serve_forever, daemon=True).start()
    try:
        from onionmint.copilot_agent.planner import ThreeControllerAgent

        with patch.dict(os.environ, {"ONIONMINT_ALLOW_DIRECT_CUDA": "0"}, clear=False):
            agent = ThreeControllerAgent(proxy_url=url_d, hook_port=17442, headless_browser=False)
        agent._persistent_mode = True
        agent.proxy_url = url_d
        agent.smart_proxy_url = url_d
        agent.smart_model = "smart-planner"
        agent.planner_model = "smart-planner"
        agent.vision_available = True
        agent.vision_proxy_url = url_d
        agent.vision_model = "smart-planner"
        agent.computer.vision_available = True
        agent.computer.vision_proxy_url = url_d
        agent.computer.vision_model = "smart-planner"
        agent.computer.reflex_vision_url = url_l
        agent.computer.reflex_vision_model = "qwen3-vl-2b"

        clicked: list[tuple[int, int]] = []
        typed: list[str] = []
        hotkeys: list[str] = []
        fake_snap = {"ok": True, "width": 1600, "height": 900, "scaled_w": 640, "scaled_h": 360, "jpeg_b64": "AAAA"}
        fake_obs = {"ok": True, "title": "Spotify", "process": "Spotify", "count": 4, "buttons": []}
        agent.computer._last_title = "Spotify"
        agent.computer._last_process = "Spotify"

        with patch.object(agent.computer, "gui_observe", return_value=fake_obs), \
             patch.object(agent.computer, "_capture_screenshot", return_value=fake_snap), \
             patch.object(agent.computer._daemon, "screenshot_crop", return_value=fake_snap), \
             patch.object(agent.computer, "_wait_screen_settled", return_value={"changed": True, "peak_diff": 8.2, "elapsed_ms": 140}), \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_click_ctypes", side_effect=lambda x, y, **kw: clicked.append((x, y))), \
             patch.object(agent.computer, "gui_hotkey", side_effect=lambda k, **kw: hotkeys.append(str(k)) or {"ok": True}), \
             patch.object(agent.computer, "gui_type_text", side_effect=lambda text, **kw: typed.append(text) or {"ok": True, "typed": text}), \
             patch.object(agent.terminal, "os_set_volume", return_value={"ok": True, "volume_percent": 1}) as m_vol, \
             patch.object(agent.terminal, "os_open_app", return_value={"ok": True, "launched": "capcut"}), \
             patch.object(agent.hud, "emit_overlay"), \
             patch.object(agent.hud, "emit_step"), \
             patch.object(agent.hud, "emit_done"):
            # 0. Simple OS volume ("Turn System Volume to 1.") MUST bypass Live-Screen & ALL LLMs (~3ms fast-path!)
            vol_res = agent.run("Turn System Volume to 1.")
            assert vol_res.ok is True and vol_res.planner_model == "fast-path"
            assert m_vol.called and len(desktop_calls) == 0 and len(laptop_calls) == 0

            # 1a. Common Spotify command uses 0ms instant Live-Screen plan (Ctrl+K + type + Laptop 2B green Play click!)
            res = agent.run("Open Spotify and play Lose Yourself by Eminem")
            assert res.ok is True
            assert res.planner_model == "split-brain-live-screen"
            assert len(desktop_calls) == 0
            assert "ctrl+k" in hotkeys
            assert typed == ["Lose Yourself by Eminem"]
            assert len(clicked) == 1
            assert "Lose Yourself" in res.answer

            # 1b. Hard Window-Focus Guard: NEVER click/type into PowerShell when expected_app is Spotify!
            agent.computer._last_title = "Windows PowerShell"
            agent.computer._last_process = "WindowsTerminal"
            with patch.object(agent.computer, "gui_observe", return_value={"ok": True, "title": "Windows PowerShell", "process": "WindowsTerminal", "count": 4, "buttons": []}), \
                 patch("time.sleep"):
                bad_res = agent.computer.gui_live_screen_act(
                    goal="Open Spotify and play Eminem",
                    plan_steps=[{"op": "click", "target": "green Play button"}],
                    expected_app="Spotify",
                )
            assert bad_res["ok"] is False and bad_res["verified"] is False
            assert "foreground" in bad_res["error"].lower()
            assert len(clicked) == 1  # Zero clicks into PowerShell!

            # 1c. Novel multi-step app command uses Desktop 27B Plan-Once (1 call!) -> Laptop 2B Live-Screen!
            agent.computer._last_title = "CapCut"
            agent.computer._last_process = "CapCut"
            with patch.object(agent.computer, "gui_observe", return_value={"ok": True, "title": "CapCut", "process": "CapCut", "count": 4, "buttons": []}):
                res_novel = agent.run("Open CapCut and export my timeline")
            assert res_novel.ok is True
            assert res_novel.planner_model == "split-brain-live-screen"
            assert len(desktop_calls) == 1

        # 2. Verify gui_vision_ground_click uses Laptop 2B FIRST (zero Desktop 27B calls when click succeeds!)
        d_before = len(desktop_calls)
        with patch.object(agent.computer, "gui_observe", return_value=fake_obs), \
             patch.object(agent.computer, "_capture_screenshot", return_value=fake_snap), \
             patch.object(agent.computer._daemon, "screenshot_crop", return_value=fake_snap), \
             patch.object(agent.computer, "_wait_screen_settled", return_value={"changed": True, "peak_diff": 9.1, "elapsed_ms": 130}), \
             patch.object(agent.hud, "emit_overlay"), \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_click_ctypes"):
            vc = agent.computer.gui_vision_ground_click("green Play button")
        assert vc["ok"] is True
        assert vc["grounding_mode"] in ("laptop-2b-bbox", "laptop-2b-zoom")
        assert len(desktop_calls) == d_before  # ZERO Desktop 27B calls!

        # 3. Verify automatic Desktop 27B precision fallback ONLY when Laptop 2B click didn't change screen
        with patch.object(agent.computer, "gui_observe", return_value=fake_obs), \
             patch.object(agent.computer, "_capture_screenshot", return_value=fake_snap), \
             patch.object(agent.computer._daemon, "screenshot_crop", return_value=fake_snap), \
             patch.object(agent.computer, "_wait_screen_settled", return_value={"changed": False, "peak_diff": 0.1, "elapsed_ms": 900}), \
             patch.object(agent.hud, "emit_overlay"), \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_click_ctypes"):
            vc2 = agent.computer.gui_vision_ground_click("Search bar")
        assert vc2["ok"] is True
        assert len(desktop_calls) > d_before  # Escalated to Desktop 27B!
        agent.computer.close()
    finally:
        srv_d.shutdown()
        srv_d.server_close()
        srv_l.shutdown()
        srv_l.server_close()


def test_prompt_continuation_and_paint_fill_regions():
    """Verify multi-prompt continuation memory ('draw a house with a sun' -> follow-up 'add color')
    and exact Paint interior fill-point calculation that dodges child shapes (door/windows inside walls)."""
    seen_prompts: list[str] = []

    class PaintStub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode())
            user_txt = "\n".join(str(m.get("content", "")) for m in (body.get("messages") or []) if m.get("role") == "user")
            seen_prompts.append(user_txt)
            if "make the roof" in user_txt.lower() or "add color" in user_txt.lower():
                ans = json.dumps({
                    "tool": "gui_fill_regions",
                    "args": {
                        "fills": [
                            {"part": "roof", "color": "Red"},
                            {"part": "sun", "color": "Yellow"},
                        ]
                    },
                })
            else:
                ans = json.dumps({
                    "tool": "gui_draw_shapes",
                    "args": {
                        "shapes": [
                            {"label": "walls", "type": "rect", "x": 250, "y": 450, "w": 500, "h": 400},
                            {"label": "roof", "type": "triangle", "pts": [[200, 450], [500, 200], [800, 450]]},
                            {"label": "door", "type": "rect", "x": 440, "y": 650, "w": 120, "h": 200},
                            {"label": "left window", "type": "rect", "x": 300, "y": 520, "w": 100, "h": 100},
                            {"label": "sun", "type": "circle", "cx": 820, "cy": 160, "r": 70},
                        ]
                    },
                })
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": ans}}]}).encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), PaintStub)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        from onionmint.copilot_agent.planner import ThreeControllerAgent

        with patch.dict(os.environ, {"ONIONMINT_ALLOW_DIRECT_CUDA": "0"}, clear=False):
            agent = ThreeControllerAgent(proxy_url=url, hook_port=17442, headless_browser=False)
        agent._persistent_mode = True
        agent.proxy_url = url
        agent.smart_proxy_url = url
        agent.smart_model = "test-paint"
        agent.planner_model = "test-paint"
        agent.vision_available = False
        agent.computer.vision_available = False
        agent.computer._last_title = "Untitled - Paint"
        agent.computer._last_process = "mspaint"
        agent.computer._last_win_rect = {"left": 100, "top": 60, "width": 1200, "height": 760}

        paint_els = {
            1: {"id": 1, "type": "Button", "name": "Fill", "x": 310, "y": 140, "left": 295, "top": 125, "width": 30, "height": 30},
            2: {"id": 2, "type": "Button", "name": "Pencil", "x": 280, "y": 140, "left": 265, "top": 125, "width": 30, "height": 30},
            3: {"id": 3, "type": "Button", "name": "Red", "x": 760, "y": 130, "left": 750, "top": 120, "width": 20, "height": 20},
            4: {"id": 4, "type": "Button", "name": "Light yellow", "x": 800, "y": 155, "left": 790, "top": 145, "width": 20, "height": 20},
            5: {"id": 5, "type": "Button", "name": "Brown", "x": 740, "y": 155, "left": 730, "top": 145, "width": 20, "height": 20},
            6: {"id": 6, "type": "Button", "name": "Yellow", "x": 800, "y": 130, "left": 790, "top": 120, "width": 20, "height": 20},
            7: {"id": 7, "type": "Button", "name": "Black", "x": 700, "y": 130, "left": 690, "top": 120, "width": 20, "height": 20},
            8: {"id": 8, "type": "Button", "name": "Light turquoise", "x": 840, "y": 155, "left": 830, "top": 145, "width": 20, "height": 20},
        }
        agent.computer._last_elements = paint_els
        agent.computer._last_by_name = {e["name"].lower(): e for e in paint_els.values()}
        fake_obs = {"ok": True, "title": "Untitled - Paint", "process": "mspaint", "count": len(paint_els), "buttons": [e["name"] for e in paint_els.values()]}
        fake_cbox = {"left": 220, "top": 230, "width": 960, "height": 520, "x": 700, "y": 490}

        clicks_seen: list[tuple[int, int]] = []
        last_abs = {"x": 0, "y": 0}

        def _fake_mouse_event(flags, dx, dy, data, extra):
            if flags & 0x8000:
                last_abs["x"] = int(round(dx * 1920 / 65535.0))
                last_abs["y"] = int(round(dy * 1080 / 65535.0))

        def _fake_get_cursor(pt_ref):
            pt_ref._obj.x = last_abs["x"]
            pt_ref._obj.y = last_abs["y"]
            return 1

        with patch.object(agent.computer, "gui_observe", return_value=fake_obs), \
             patch.object(agent.computer, "_resolve_canvas_box", return_value=fake_cbox), \
             patch("onionmint.copilot_agent.planner.UserTakeoverMonitor.start"), \
             patch("onionmint.copilot_agent.planner.UserTakeoverMonitor.stop"), \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_click_ctypes", side_effect=lambda x, y, **kw: clicks_seen.append((x, y))), \
             patch("onionmint.copilot_agent.controllers.computer_controller._smooth_move_ctypes"), \
             patch("onionmint.copilot_agent.controllers.computer_controller._force_foreground_hwnd"), \
             patch("ctypes.windll.user32.GetSystemMetrics", side_effect=lambda i: 1920 if i == 0 else 1080), \
             patch("ctypes.windll.user32.mouse_event", side_effect=_fake_mouse_event), \
             patch("ctypes.windll.user32.GetCursorPos", side_effect=_fake_get_cursor), \
             patch.object(agent.hud, "emit_overlay"), \
             patch.object(agent.hud, "emit_step"), \
             patch.object(agent.hud, "emit_done"):
            # Prompt 1: draw a house with a sun
            r1 = agent.run("Draw a house with a sun")
            assert r1.ok is True
            scene = {it["label"]: it for it in agent.computer._last_drawn_scene}
            assert {"walls", "roof", "door", "left window", "sun"}.issubset(set(scene.keys()))
            # Verify walls interior fill point strictly dodges door [440..560, 650..850] and left window [300..400, 520..620]!
            wx, wy = scene["walls"]["norm_x"], scene["walls"]["norm_y"]
            assert not (440 <= wx <= 560 and 650 <= wy <= 850), f"Walls fill point landed inside door: ({wx},{wy})"
            assert not (300 <= wx <= 400 and 520 <= wy <= 620), f"Walls fill point landed inside window: ({wx},{wy})"

            # Prompt 2a: 0ms instant Paint color continuation ("add color") -> colors ALL 5 saved parts at 0ms LLM cost!
            r2 = agent.run("add color")
            assert r2.ok is True
            assert r2.planner_model == "live-screen-paint"
            assert "Colored 5 parts" in r2.answer
            assert len(clicks_seen) >= 12

            # Prompt 2b: custom follow-up ("make the roof red and the sun yellow") -> injects RECENT SESSION CONTINUATION + ACTIVE PAINT DRAWN PARTS!
            r3 = agent.run("make the roof red and the sun yellow")
            assert r3.ok is True
            assert "Colored 2 parts" in r3.answer
            assert any("RECENT SESSION CONTINUATION" in p and "ACTIVE PAINT DRAWN PARTS" in p for p in seen_prompts)
        agent.computer.close()
    finally:
        srv.shutdown()
        srv.server_close()
