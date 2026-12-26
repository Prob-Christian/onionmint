"""Tests for OnionMint's dynamic-engram-engine (--native --json-chat) adapter."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

from onionmint.worker.engram_backend import (
    MODEL_ID,
    DynamicEngramProcess,
    build_engram_http_server,
    discover_engram_model_files,
    escape_msg_line,
    format_messages_for_engram,
    probe_engram_hardware,
)


MOCK_CLI_SCRIPT = r"""
import json, sys

print(json.dumps({
    "type": "ready",
    "startup_s": 0.12,
    "rss_mib": 7100.0,
    "threads": 4,
    "engram": True,
    "io_uring": True,
    "no_think": True,
}), flush=True)

resets = 0
for raw in sys.stdin:
    line = raw.rstrip("\r\n")
    if line == "QUIT":
        break
    if line == "RESET":
        resets += 1
        print(json.dumps({"type": "reset_ok", "resets": resets}), flush=True)
        continue
    if line.startswith("SET "):
        print(json.dumps({"type": "set_ok", "no_think": True, "temp": 0.7}), flush=True)
        continue
    if line.startswith("MSG "):
        msg = line[4:]
        for piece in ["Echo:", " ", msg]:
            print(json.dumps({"type": "tok", "text": piece}), flush=True)
        print(json.dumps({"type": "done", "stopped": False, "tok_s": 5.42, "gen": 3}), flush=True)
"""


def test_escape_and_message_formatting():
    s = 'Line 1\nLine 2\t"quoted"\\slash'
    esc = escape_msg_line(s)
    assert "\n" not in esc and "\r" not in esc and "\t" not in esc
    assert r"\n" in esc and r"\t" in esc and r'\"' in esc and r"\\" in esc

    sys_p, user_p = format_messages_for_engram(
        [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hello"},
        ]
    )
    assert sys_p == "Be brief."
    assert user_p == "Hello"


def test_hardware_probe_and_model_discovery(tmp_path: Path):
    n100_cpu = tmp_path / "n100_cpuinfo"
    n100_cpu.write_text("processor\t: 0\nflags\t\t: fpu sse4_2 avx2 fma f16c avx_vnni\n", encoding="utf-8")
    fake_bin = tmp_path / "dynamic_engram_cli"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    hw_ok = probe_engram_hardware(cpuinfo_path=n100_cpu, binary_path=str(fake_bin), system_override="Linux")
    assert hw_ok["cpu_supported"] is True
    assert hw_ok["missing_cpu_flags"] == []
    assert hw_ok["binary_available"] is True

    n4020_cpu = tmp_path / "n4020_cpuinfo"
    n4020_cpu.write_text("processor\t: 0\nflags\t\t: fpu sse4_1 sse4_2\n", encoding="utf-8")
    hw_old = probe_engram_hardware(cpuinfo_path=n4020_cpu, binary_path=str(fake_bin), system_override="Linux")
    assert hw_old["cpu_supported"] is False
    assert "avx_vnni" in hw_old["missing_cpu_flags"]

    (tmp_path / "UD-Q4_K_M").mkdir()
    (tmp_path / "engram").mkdir()
    core_p = tmp_path / "UD-Q4_K_M" / "Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf"
    eng_p = tmp_path / "engram" / "Qwen4-35B-A3B-engram-Q8_0.gguf_file"
    core_p.write_bytes(b"GGUF")
    eng_p.write_bytes(b"ENGR")
    found_core, found_eng = discover_engram_model_files(tmp_path)
    assert found_core == core_p
    assert found_eng == eng_p


def test_engram_http_server_streaming_and_non_streaming(tmp_path: Path):
    mock_script = tmp_path / "mock_engram_cli.py"
    mock_script.write_text(MOCK_CLI_SCRIPT, encoding="utf-8")

    proc = DynamicEngramProcess(cmd=[sys.executable, "-u", str(mock_script)], startup_timeout_s=10.0)
    ready = proc.start()
    assert ready["type"] == "ready"
    assert ready["engram"] is True

    hw_info = {"os": "Linux", "cpu_supported": True, "binary_available": True, "engine": "dynamic-engram-engine"}
    srv = build_engram_http_server("127.0.0.1", 0, engine=proc, hw_info=hw_info, model_dir=str(tmp_path))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. /health
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
            assert health["status"] == "ready"
            assert health["amnesic_reset_per_request"] is True
            assert health["mode"] == "native"

        # 2. /v1/models
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as resp:
            models = json.loads(resp.read().decode("utf-8"))
            assert models["data"][0]["id"] == MODEL_ID
            assert models["data"][0]["ready"] is True

        # 3. Non-streaming /v1/chat/completions
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps({"model": MODEL_ID, "messages": [{"role": "user", "content": "hi there"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            assert out["choices"][0]["message"]["content"] == "Echo: hi there"
            assert out["usage"]["tok_s"] == 5.42

        # 4. Streaming SSE /v1/chat/completions
        sreq = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps(
                {"model": MODEL_ID, "stream": True, "messages": [{"role": "user", "content": "stream me"}]}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(sreq, timeout=5) as resp:
            raw_sse = resp.read().decode("utf-8")
            assert "data: [DONE]" in raw_sse
            assert "stream me" in raw_sse
    finally:
        srv.shutdown()
        srv.server_close()
        proc.stop()
