"""Tests for OnionMint's native C++ llama.cpp multi-machine RPC cluster runner."""

from __future__ import annotations

import http.server
import json
import socket
import threading
import pytest

from onionmint.worker.llama_rpc_cluster import (
    PRESET_MODELS,
    build_llama_rpc_command,
    discover_live_rpc_peers,
    is_private_lan_host,
    parse_rpc_peer,
    run_live_benchmark,
)


def test_private_lan_validation_blocks_wan_by_default():
    assert is_private_lan_host("10.0.0.212") is True
    assert is_private_lan_host("10.0.0.71") is True
    assert is_private_lan_host("192.168.1.50") is True
    assert is_private_lan_host("127.0.0.1") is True
    assert is_private_lan_host("8.8.8.8") is False
    assert is_private_lan_host("74.208.46.98") is False

    assert parse_rpc_peer("10.0.0.212:50052") == ("10.0.0.212", 50052)
    assert parse_rpc_peer("10.0.0.71") == ("10.0.0.71", 50052)
    with pytest.raises(ValueError, match="non-LAN"):
        parse_rpc_peer("74.208.46.98:50052")
    assert parse_rpc_peer("74.208.46.98:50052", allow_wan=True) == ("74.208.46.98", 50052)


def test_discover_live_rpc_peers_and_command_builder():
    # Spin up a dummy local TCP listener simulating a live rpc-server
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    try:
        live = discover_live_rpc_peers([f"127.0.0.1:{port}", "127.0.0.1:1"], timeout=0.3)
        assert live == [f"127.0.0.1:{port}"]
    finally:
        srv.close()

    cmd = build_llama_rpc_command(
        llama_server_bin="/usr/local/bin/llama-server",
        model_path="/models/Qwen3-Next-80B-A3B-Instruct-UD-Q3_K_XL.gguf",
        rpc_peers=["10.0.0.212:50052", "10.0.0.71:50052"],
        host="0.0.0.0",
        port=11490,
        ctx_size=8192,
    )
    assert "--rpc" in cmd
    assert "10.0.0.212:50052,10.0.0.71:50052" in cmd
    assert "--split-mode" in cmd and "layer" in cmd
    assert "-fa" in cmd and "on" in cmd
    assert "qwen3-next-80b-a3b" in PRESET_MODELS
    assert "qwen3-coder-30b-a3b" in PRESET_MODELS


def test_live_benchmark_runner_parses_llama_timings():
    class MockHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(ln)
            payload = json.dumps(
                {
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"completion_tokens": 120},
                    "timings": {"predicted_per_second": 48.5, "prompt_ms": 142.3},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        res = run_live_benchmark(f"http://127.0.0.1:{port}", model_name="qwen3-next-80b-a3b", runs=2)
        assert res["avg_decode_tok_s"] == 48.5
        assert res["best_decode_tok_s"] == 48.5
        assert len(res["runs"]) == 2
    finally:
        srv.shutdown()
        srv.server_close()
