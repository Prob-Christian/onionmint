"""Tests for OnionMint's 3-machine Heterogeneous Parallel Swarm orchestrator & web visualizer."""

from __future__ import annotations

import http.server
import json
import threading
import time
import urllib.request

from onionmint.worker.llama_rpc_cluster import build_llama_rpc_command
from onionmint.worker.parallel_swarm import (
    SWARM_PRESETS,
    SwarmNodeConfig,
    build_swarm_web_server,
    extract_html_preview,
    run_parallel_swarm,
)


def _start_mock_openai_sse(tokens: list[str], delay_s: float, reported_tps: float) -> tuple[http.server.ThreadingHTTPServer, int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(ln)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for tok in tokens:
                time.sleep(delay_s)
                chunk = {"choices": [{"delta": {"content": tok}}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            final = {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": len(tokens)},
                "timings": {"predicted_per_second": reported_tps},
            }
            self.wfile.write(("data: " + json.dumps(final) + "\n\n").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def test_row_split_and_speculative_draft_command():
    cmd = build_llama_rpc_command(
        llama_server_bin="llama-server.exe",
        model_path="D:/models/Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf",
        rpc_peers=[],
        split_mode="row",
        draft_model_path="D:/models/Qwen3-0.6B-Q8_0.gguf",
        draft_max=8,
        parallel_slots=4,
    )
    assert "--split-mode" in cmd and "row" in cmd
    assert "--spec-draft-model" in cmd and "D:/models/Qwen3-0.6B-Q8_0.gguf" in cmd
    assert "--spec-draft-n-max" in cmd and "8" in cmd
    assert "-np" in cmd and "4" in cmd


def test_three_machine_parallel_swarm_true_concurrency_and_web_ui():
    s1, p1 = _start_mock_openai_sse(["```html\n<html><canvas></canvas></html>\n```"], 0.03, 128.4)
    s2, p2 = _start_mock_openai_sse(["Pitch ", "ready."], 0.03, 66.2)
    s3, p3 = _start_mock_openai_sse(["QA ", "pass."], 0.03, 19.5)
    try:
        nodes = [
            SwarmNodeConfig("desktop", "Desktop", "3x GTX 1070/1070 Ti", f"http://127.0.0.1:{p1}", "qwen3-coder-30b-a3b", "Lead"),
            SwarmNodeConfig("laptop", "Laptop", "RTX 3050 Ti", f"http://127.0.0.1:{p2}", "qwen3-4b-2507", "Product"),
            SwarmNodeConfig("chromebox", "Chromebox", "OnionMint OS USB", f"http://127.0.0.1:{p3}", "instant-1.5b", "QA"),
        ]
        summary = run_parallel_swarm(nodes, SWARM_PRESETS["playable-game"]["tasks"])
        assert summary["nodes_ok"] == 3
        assert summary["combined_decode_tok_s"] == round(128.4 + 66.2 + 19.5, 2)
        assert "<canvas>" in summary["nodes"]["desktop"]["html_preview"]

        # Verify web visualizer HTML + SSE /api/swarm/run
        web = build_swarm_web_server(
            "127.0.0.1",
            0,
            defaults={
                "desktop": (f"http://127.0.0.1:{p1}", "qwen3-coder-30b-a3b"),
                "laptop": (f"http://127.0.0.1:{p2}", "qwen3-4b-2507"),
                "chromebox": (f"http://127.0.0.1:{p3}", "instant-1.5b"),
            },
        )
        wport = web.server_address[1]
        threading.Thread(target=web.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{wport}/", timeout=5) as r:
                body = r.read().decode("utf-8")
                assert "Combined" in body and "Play Generated HTML5 Game" in body
            req = urllib.request.Request(
                f"http://127.0.0.1:{wport}/api/swarm/run",
                data=json.dumps(
                    {
                        "preset": "playable-game",
                        "nodes": [
                            {"slot": "desktop", "label": "Desktop", "hardware": "3x 1070", "base_url": f"http://127.0.0.1:{p1}", "model": "qwen3-coder-30b-a3b"},
                            {"slot": "laptop", "label": "Laptop", "hardware": "3050 Ti", "base_url": f"http://127.0.0.1:{p2}", "model": "qwen3-4b-2507"},
                            {"slot": "chromebox", "label": "Chromebox", "hardware": "OnionMint OS", "base_url": f"http://127.0.0.1:{p3}", "model": "instant-1.5b"},
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                sse = r.read().decode("utf-8")
                assert "swarm_done" in sse
                assert "214.1" in sse
                assert "data: [DONE]" in sse
        finally:
            web.shutdown()
            web.server_close()
    finally:
        for s in (s1, s2, s3):
            s.shutdown()
            s.server_close()


def test_extract_html_preview():
    assert extract_html_preview("Here:\n```html\n<html><canvas/></html>\n```") == "<html><canvas/></html>"
