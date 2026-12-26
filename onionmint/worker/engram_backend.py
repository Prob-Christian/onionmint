#!/usr/bin/env python3
"""
OnionMint Adapter for marcin-titkin/dynamic-engram-engine (Apache-2.0).

Wraps `dynamic_engram_cli --native --json-chat` (the Gate-G1-verified native
AVX-VNNI path, avoiding the retired tiered-v2 cache) as a zero-log,
amnesic OpenAI-compatible HTTP server (`GET /health`, `GET /v1/models`,
`POST /v1/chat/completions`) for Linux x86_64 edge CPUs (Intel N100 / 12th-gen+
/ AMD Zen 5 with AVX2 + FMA3 + F16C + AVX-VNNI and NVMe storage).

Privacy guarantees:
- Strictly enforces `RESET` before and after every independent API request so
  no KV or DeltaNet state can leak across users/requests.
- Never writes prompts or replies to disk.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator


MODEL_ID = "qwen4-35b-a3b-engram"
REQUIRED_CPU_FLAGS = ("avx2", "fma", "f16c", "avx_vnni")


def escape_msg_line(text: str) -> str:
    """Exact inverse of `unescape_msg_line` in tools/dynamic_engram_cli.cpp."""
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace('"', '\\"')
    )


def format_messages_for_engram(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """Flatten OpenAI chat messages into (system_prompt, user_turn_text)."""
    sys_parts: list[str] = []
    conv_parts: list[str] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content", "")
        if isinstance(content, list):
            chunks = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    chunks.append(str(item.get("text") or ""))
            text = "\n".join(chunks).strip()
        else:
            text = str(content or "").strip()
        if not text:
            continue
        if role == "system":
            sys_parts.append(text)
        elif role == "assistant":
            conv_parts.append(f"Assistant: {text}")
        else:
            conv_parts.append(f"User: {text}")

    if len(conv_parts) == 1 and conv_parts[0].startswith("User: "):
        prompt_text = conv_parts[0][6:]
    else:
        prompt_text = "\n\n".join(conv_parts)
    return "\n\n".join(sys_parts), prompt_text


def parse_cpuinfo_flags(cpuinfo_text: str) -> set[str]:
    flags: set[str] = set()
    for line in (cpuinfo_text or "").splitlines():
        if line.lower().startswith("flags") and ":" in line:
            _, rhs = line.split(":", 1)
            flags.update(tok.strip().lower() for tok in rhs.split() if tok.strip())
            break
    return flags


def probe_engram_hardware(
    *,
    cpuinfo_path: Path | None = None,
    binary_path: str | None = None,
    system_override: str | None = None,
) -> dict[str, Any]:
    """Check whether this host supports dynamic_engram_cli (Linux x86_64 + AVX-VNNI)."""
    sys_name = system_override if system_override is not None else platform.system()
    is_linux = sys_name.lower() == "linux"
    found_flags: set[str] = set()
    if is_linux:
        p = cpuinfo_path or Path("/proc/cpuinfo")
        if p.is_file():
            try:
                found_flags = parse_cpuinfo_flags(p.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                found_flags = set()
    missing = [f for f in REQUIRED_CPU_FLAGS if f not in found_flags]

    resolved_bin = ""
    if binary_path and Path(binary_path).is_file():
        resolved_bin = str(binary_path)
    else:
        for cand in ("/usr/local/bin/dynamic_engram_cli", shutil.which("dynamic_engram_cli") or ""):
            if cand and Path(cand).is_file():
                resolved_bin = cand
                break

    ram_total_mb = 0
    if is_linux and Path("/proc/meminfo").is_file():
        try:
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ln.startswith("MemTotal:"):
                    ram_total_mb = int(ln.split(":", 1)[1].strip().split()[0]) // 1024
                    break
        except Exception:
            ram_total_mb = 0

    return {
        "os": sys_name,
        "is_linux": is_linux,
        "cpu_supported": is_linux and len(missing) == 0,
        "missing_cpu_flags": missing,
        "binary_path": resolved_bin,
        "binary_available": bool(resolved_bin),
        "ram_total_mb": ram_total_mb,
        "recommended_min_ram_mb": 12288,
        "engine": "dynamic-engram-engine",
        "license": "Apache-2.0",
        "verified_mode": "native",
    }


def discover_engram_model_files(model_dir: str | Path) -> tuple[Path | None, Path | None]:
    """Locate (core_gguf, optional_engram_file) under `model_dir`."""
    root = Path(model_dir)
    if not root.exists():
        return None, None
    gguf_candidates: list[Path] = []
    engram_candidates: list[Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        low = p.name.lower()
        if "engram" in low and (low.endswith(".gguf_file") or low.endswith(".gguf")):
            engram_candidates.append(p)
        elif low.endswith(".gguf") and "engram" not in low:
            gguf_candidates.append(p)

    core: Path | None = None
    for cand in gguf_candidates:
        if "00001" in cand.name.lower():
            core = cand
            break
    if core is None and gguf_candidates:
        core = gguf_candidates[0]
    engram = engram_candidates[0] if engram_candidates else None
    return core, engram


class DynamicEngramProcess:
    """Manages a persistent `dynamic_engram_cli --native --json-chat` worker process."""

    def __init__(
        self,
        *,
        cmd: list[str],
        startup_timeout_s: float = 180.0,
        env_extra: dict[str, str] | None = None,
    ) -> None:
        self.cmd = list(cmd)
        self.startup_timeout_s = float(startup_timeout_s)
        self.env_extra = dict(env_extra or {})
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self.ready_info: dict[str, Any] = {}

    @classmethod
    def for_model(
        cls,
        *,
        binary_path: str,
        model_gguf: Path,
        engram_file: Path | None = None,
        threads: int = 4,
        no_igpu: bool = True,
        no_think: bool = True,
        sam_only: bool = True,
    ) -> "DynamicEngramProcess":
        cmd = [
            str(binary_path),
            str(model_gguf),
            "--native",
            "--json-chat",
            "--threads",
            str(max(1, int(threads))),
        ]
        if engram_file is not None:
            cmd.extend(["--engram", str(engram_file)])
        if no_think:
            cmd.append("--no-think")
        if sam_only:
            cmd.append("--sam-only")
        if no_igpu:
            cmd.append("--no-igpu")
        # Recommended 4T_PASSIVE OpenMP profile from dynamic-engram-engine README
        env_extra = {
            "OMP_WAIT_POLICY": "PASSIVE",
            "GOMP_SPINCOUNT": "0",
            "OMP_PROC_BIND": "false",
        }
        return cls(cmd=cmd, env_extra=env_extra)

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return dict(self.ready_info)
            env = os.environ.copy()
            env.update(self.env_extra)
            self._proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
            deadline = time.monotonic() + self.startup_timeout_s
            assert self._proc.stdout is not None
            while time.monotonic() < deadline:
                line = self._proc.stdout.readline()
                if not line:
                    err = ""
                    if self._proc.stderr is not None:
                        try:
                            err = self._proc.stderr.read().strip()
                        except Exception:
                            err = ""
                    raise RuntimeError(f"dynamic_engram_cli exited before ready (code={self._proc.poll()}): {err}")
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    evt = json.loads(line)
                except Exception:
                    continue
                if evt.get("type") == "ready":
                    self.ready_info = evt
                    return dict(evt)
            self.stop()
            raise TimeoutError("Timed out waiting for dynamic_engram_cli ready event")

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                    proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def _send_line(self, text: str) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(text + "\n")
        self._proc.stdin.flush()

    def _read_event(self) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError(f"dynamic_engram_cli terminated unexpectedly (code={self._proc.poll()})")
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except Exception:
                continue

    def _reset_unlocked(self) -> None:
        self._send_line("RESET")
        while True:
            evt = self._read_event()
            if evt.get("type") == "reset_ok":
                return

    def stream_completion(
        self,
        prompt: str,
        *,
        temperature: float = 0.7,
        max_tokens: int = 512,
        no_think: bool = True,
    ) -> Iterator[dict[str, Any]]:
        """Run one stateless amnesic generation turn, resetting KV state before & after."""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                raise RuntimeError("dynamic_engram_cli process is not running")
            self._reset_unlocked()
            temp_val = max(0.0, min(2.0, float(temperature)))
            gen_val = max(32, min(2048, int(max_tokens or 512)))
            nt_val = "1" if no_think else "0"
            self._send_line(f"SET temp={temp_val:.2f} gen={gen_val} no_think={nt_val}")
            while True:
                evt = self._read_event()
                if evt.get("type") == "set_ok":
                    break
            self._send_line("MSG " + escape_msg_line(prompt))
            try:
                while True:
                    evt = self._read_event()
                    etype = evt.get("type")
                    if etype == "tok":
                        yield evt
                    elif etype == "done":
                        yield evt
                        break
            finally:
                # Immediately wipe volatile KV/DeltaNet state after every request
                try:
                    if self._proc is not None and self._proc.poll() is None:
                        self._reset_unlocked()
                except Exception:
                    pass


def build_engram_http_server(
    host: str,
    port: int,
    *,
    engine: DynamicEngramProcess | None,
    hw_info: dict[str, Any],
    model_dir: str = "",
) -> http.server.ThreadingHTTPServer:
    """Create an OpenAI-compatible HTTP server backed by `DynamicEngramProcess`."""

    class EngramHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                ready = engine is not None and bool(engine.ready_info)
                self._send_json(
                    200,
                    {
                        "status": "ready" if ready else "standby_needs_model",
                        "service": "onionmint-engram",
                        "engine": "dynamic-engram-engine",
                        "mode": "native",
                        "model_id": MODEL_ID,
                        "model_dir": model_dir,
                        "amnesic_reset_per_request": True,
                        "hardware": hw_info,
                        "runtime": dict(engine.ready_info) if engine is not None else {},
                    },
                )
                return
            if path == "/v1/models":
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": MODEL_ID,
                                "object": "model",
                                "owned_by": "onionmint-dynamic-engram",
                                "ready": engine is not None and bool(engine.ready_info),
                            }
                        ],
                    },
                )
                return
            self._send_json(404, {"error": {"message": "Not found"}})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != "/v1/chat/completions":
                self._send_json(404, {"error": {"message": "Not found"}})
                return
            if engine is None or not engine.ready_info:
                self._send_json(
                    503,
                    {
                        "error": {
                            "message": "dynamic-engram-engine model not loaded (place Qwen4-35B-A3B GGUF + Engram files in ONIONMINT_ENGRAM_MODEL_DIR)"
                        }
                    },
                )
                return
            try:
                clen = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(clen).decode("utf-8")) if clen > 0 else {}
            except Exception:
                self._send_json(400, {"error": {"message": "Invalid JSON body"}})
                return

            messages = body.get("messages") or []
            sys_txt, user_txt = format_messages_for_engram(messages)
            full_prompt = f"{sys_txt}\n\n{user_txt}".strip() if sys_txt else user_txt
            if not full_prompt:
                self._send_json(400, {"error": {"message": "Empty prompt"}})
                return

            stream = bool(body.get("stream", False))
            temperature = float(body.get("temperature", 0.7))
            max_tokens = int(body.get("max_tokens", 512) or 512)
            no_think = bool(body.get("no_think", True))
            cid = "chatcmpl-" + uuid.uuid4().hex[:12]
            created = int(time.time())

            try:
                if stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for evt in engine.stream_completion(
                        full_prompt, temperature=temperature, max_tokens=max_tokens, no_think=no_think
                    ):
                        if evt.get("type") == "tok":
                            chunk = {
                                "id": cid,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": MODEL_ID,
                                "choices": [{"index": 0, "delta": {"content": str(evt.get("text") or "")}, "finish_reason": None}],
                            }
                            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode("utf-8"))
                            self.wfile.flush()
                        elif evt.get("type") == "done":
                            done_chunk = {
                                "id": cid,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": MODEL_ID,
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            }
                            self.wfile.write(("data: " + json.dumps(done_chunk) + "\n\n").encode("utf-8"))
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                    self.close_connection = True
                    return

                pieces: list[str] = []
                done_meta: dict[str, Any] = {}
                for evt in engine.stream_completion(
                    full_prompt, temperature=temperature, max_tokens=max_tokens, no_think=no_think
                ):
                    if evt.get("type") == "tok":
                        pieces.append(str(evt.get("text") or ""))
                    elif evt.get("type") == "done":
                        done_meta = evt
                self._send_json(
                    200,
                    {
                        "id": cid,
                        "object": "chat.completion",
                        "created": created,
                        "model": MODEL_ID,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "".join(pieces)},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "completion_tokens": int(done_meta.get("gen") or len(pieces)),
                            "tok_s": float(done_meta.get("tok_s") or 0.0),
                        },
                    },
                )
            except Exception as exc:
                self._send_json(500, {"error": {"message": f"Engram runtime error: {exc}"}})

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    return http.server.ThreadingHTTPServer((host, int(port)), EngramHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="OnionMint OpenAI Adapter for dynamic-engram-engine (--native)")
    parser.add_argument("--check", action="store_true", help="Print hardware & binary compatibility JSON and exit")
    parser.add_argument("--binary", default="", help="Path to dynamic_engram_cli binary")
    parser.add_argument("--model-dir", default=os.environ.get("ONIONMINT_ENGRAM_MODEL_DIR", ""), help="Directory containing Qwen4-35B-A3B GGUF + Engram files")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=11490)
    parser.add_argument("--threads", type=int, default=max(1, min(4, os.cpu_count() or 4)))
    args = parser.parse_args()

    hw = probe_engram_hardware(binary_path=args.binary or None)
    if args.check:
        print(json.dumps(hw, indent=2))
        return 0 if hw["cpu_supported"] and hw["binary_available"] else 1

    engine: DynamicEngramProcess | None = None
    if hw["cpu_supported"] and hw["binary_available"] and args.model_dir:
        core_gguf, engram_file = discover_engram_model_files(args.model_dir)
        if core_gguf is not None:
            print(
                f"[onionmint-engram] Starting dynamic_engram_cli (--native) with {core_gguf.name}"
                + (f" + {engram_file.name}" if engram_file else "")
                + f" on {args.threads} threads...",
                flush=True,
            )
            engine = DynamicEngramProcess.for_model(
                binary_path=hw["binary_path"],
                model_gguf=core_gguf,
                engram_file=engram_file,
                threads=args.threads,
            )
            ready = engine.start()
            print(f"[onionmint-engram] Ready: {json.dumps(ready)}", flush=True)
        else:
            print(f"[onionmint-engram] Standby: no Qwen4-35B-A3B .gguf found under {args.model_dir}", flush=True)
    else:
        print(f"[onionmint-engram] Standby mode (hw={json.dumps(hw)})", flush=True)

    srv = build_engram_http_server(args.host, args.port, engine=engine, hw_info=hw, model_dir=args.model_dir)
    print(f"[onionmint-engram] Listening on http://{args.host}:{args.port} (/health, /v1/models, /v1/chat/completions)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if engine is not None:
            engine.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
