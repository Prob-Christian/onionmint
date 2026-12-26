#!/usr/bin/env python3
"""
OnionMint Native C++ llama.cpp Multi-Machine RPC Cluster Runner & Benchmarker.

Pools heterogeneous home LAN machines — e.g.:
  - Desktop (3x GTX 1070 / 1070 Ti CUDA, 24 GB VRAM)
  - Laptop (RTX 3050 Ti CUDA, 4 GB VRAM)
  - Chromebox / Chromebook (OnionMint OS bare-metal RAM, 15.5 GB)
using native C++ `llama-server --rpc <peer1:50052,peer2:50052> --split-mode layer`
with ZERO Python per-token overhead.

Privacy invariant:
- By default strictly allows only private RFC1918 LAN and loopback RPC peers
  (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.1`) so model
  tensors and activations never traverse public WAN links unless explicitly
  overridden (`--allow-wan-rpc`).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any


RPC_DEFAULT_PORT = 50052

PRESET_MODELS: dict[str, dict[str, str]] = {
    "qwen3-next-80b-a3b": {
        "hf_repo": "unsloth/Qwen3-Next-80B-A3B-Instruct-GGUF",
        "hf_file": "Qwen3-Next-80B-A3B-Instruct-UD-Q3_K_XL.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-Next-80B-A3B-Instruct-GGUF/resolve/main/Qwen3-Next-80B-A3B-Instruct-UD-Q3_K_XL.gguf",
        "size_hint": "33.2 GB",
    },
    "qwen3-coder-30b-a3b": {
        "hf_repo": "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF",
        "hf_file": "Qwen3-Coder-30B-A3B-Instruct-Q6_K.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF/resolve/main/Qwen3-Coder-30B-A3B-Instruct-Q6_K.gguf",
        "size_hint": "23.4 GB",
    },
    "qwen3-30b-2507-q8": {
        "hf_repo": "unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF",
        "hf_file": "Qwen3-30B-A3B-Instruct-2507-Q8_0.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF/resolve/main/Qwen3-30B-A3B-Instruct-2507-Q8_0.gguf",
        "size_hint": "30.3 GB",
    },
    "qwen3-coder-30b-a3b-q4": {
        "hf_repo": "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF",
        "hf_file": "Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF/resolve/main/Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf",
        "size_hint": "17.3 GB",
    },
    "qwen3-4b-2507": {
        "hf_repo": "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        "hf_file": "Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/main/Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
        "size_hint": "2.5 GB",
    },
    "qwen3-0.6b-draft": {
        "hf_repo": "unsloth/Qwen3-0.6B-GGUF",
        "hf_file": "Qwen3-0.6B-Q8_0.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-0.6B-GGUF/resolve/main/Qwen3-0.6B-Q8_0.gguf",
        "size_hint": "0.64 GB",
    },
    "qwen2.5-1.5b-chromebox": {
        "hf_repo": "bartowski/Qwen2.5-1.5B-Instruct-GGUF",
        "hf_file": "Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
        "url": "https://huggingface.co/bartowski/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
        "size_hint": "1.0 GB",
    },
    "flagship-35b-moe": {
        "hf_repo": "unsloth/Qwen3-30B-A3B-GGUF",
        "hf_file": "Qwen3-30B-A3B-UD-IQ3_XXS.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3-30B-A3B-GGUF/resolve/main/Qwen3-30B-A3B-UD-IQ3_XXS.gguf",
        "size_hint": "13.5 GB",
    },
}


def is_private_lan_host(host: str) -> bool:
    """Return True strictly for loopback or private RFC1918 LAN IPv4/IPv6 addresses."""
    h = str(host or "").strip().strip("[]")
    if not h:
        return False
    if h.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(ip.is_private or ip.is_loopback)
    except ValueError:
        return False


def parse_rpc_peer(spec: str, *, allow_wan: bool = False) -> tuple[str, int]:
    """Parse `host[:port]` and validate RFC1918/loopback boundary unless allow_wan=True."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Empty RPC peer specification")
    if ":" in raw and not raw.startswith("["):
        host, port_s = raw.rsplit(":", 1)
        port = int(port_s)
    else:
        host, port = raw.strip("[]"), RPC_DEFAULT_PORT
    if port < 1 or port > 65535:
        raise ValueError(f"Invalid RPC port: {port}")
    if not allow_wan and not is_private_lan_host(host):
        raise ValueError(f"Refusing non-LAN RPC peer '{host}' (pass --allow-wan-rpc to override)")
    return host, port


def probe_rpc_peer(host: str, port: int = RPC_DEFAULT_PORT, timeout: float = 1.5) -> bool:
    """TCP reachability check for a llama.cpp rpc-server peer."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def discover_live_rpc_peers(
    specs: list[str],
    *,
    allow_wan: bool = False,
    timeout: float = 1.5,
) -> list[str]:
    """Validate and filter RPC peers to those currently reachable on TCP."""
    live: list[str] = []
    seen: set[str] = set()
    for s in specs:
        host, port = parse_rpc_peer(s, allow_wan=allow_wan)
        addr = f"{host}:{port}"
        if addr in seen:
            continue
        seen.add(addr)
        if probe_rpc_peer(host, port, timeout=timeout):
            live.append(addr)
    return live


def resolve_llama_server_binary(explicit: str = "") -> str:
    """Find a native llama-server binary on Windows, Linux, or macOS."""
    if explicit and Path(explicit).is_file():
        return str(Path(explicit))
    names = ("llama-server.exe", "llama-server") if os.name == "nt" else ("llama-server",)
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    search_roots = [
        Path.cwd() / "bin",
        Path("/usr/local/bin"),
        Path("/opt/onionmint/bin"),
    ]
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        search_roots.extend(
            [
                Path(local_app) / "OnionMint",
                Path(local_app) / "OnionMint Island",
                Path(local_app) / "ErgoGrid",
            ]
        )
    for root in search_roots:
        if not root.exists():
            continue
        for name in names:
            for cand in root.rglob(name):
                if cand.is_file():
                    return str(cand)
    return ""


def build_llama_rpc_command(
    *,
    llama_server_bin: str,
    model_path: str | Path,
    rpc_peers: list[str],
    host: str = "0.0.0.0",
    port: int = 11490,
    ctx_size: int = 8192,
    n_gpu_layers: int = 999,
    threads: int | None = None,
    flash_attn: bool = True,
    split_mode: str = "layer",
    draft_model_path: str | Path | None = None,
    draft_max: int = 8,
    parallel_slots: int = 1,
) -> list[str]:
    """Construct the native C++ llama-server command for row-split multi-GPU, speculative decoding, or LAN RPC pooling."""
    cmd = [
        str(llama_server_bin),
        "-m",
        str(model_path),
        "--host",
        str(host),
        "--port",
        str(int(port)),
        "-c",
        str(max(512, int(ctx_size))),
        "-ngl",
        str(int(n_gpu_layers)),
        "--split-mode",
        str(split_mode),
        "--no-webui",
        "--cache-ram",
        "0",
        "--no-cache-idle-slots",
        "--slot-prompt-similarity",
        "0.0",
    ]
    if parallel_slots and int(parallel_slots) > 1:
        cmd.extend(["-np", str(int(parallel_slots))])
    if flash_attn:
        cmd.extend(["-fa", "on"])
    if threads and int(threads) > 0:
        cmd.extend(["-t", str(int(threads))])
    if draft_model_path:
        cmd.extend(["--spec-draft-model", str(draft_model_path), "--spec-draft-ngl", "99", "--spec-draft-n-max", str(max(2, int(draft_max)))])
    clean_peers = [p.strip() for p in rpc_peers if p.strip()]
    if clean_peers:
        cmd.extend(["--rpc", ",".join(clean_peers)])
    return cmd


def run_live_benchmark(
    base_url: str,
    *,
    model_name: str,
    max_tokens: int = 128,
    runs: int = 3,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Run consecutive real requests against an OpenAI /v1/chat/completions endpoint and return exact timings."""
    url = base_url.rstrip("/") + "/v1/chat/completions"
    prompt = "Explain how distributed pipeline parallelism and llama.cpp RPC pool heterogeneous GPUs and RAM in 4 crisp bullet points."
    trials: list[dict[str, Any]] = []
    for i in range(1, max(1, int(runs)) + 1):
        body = json.dumps(
            {
                "model": model_name,
                "stream": False,
                "temperature": 0.2,
                "max_tokens": int(max_tokens),
                "messages": [
                    {"role": "system", "content": "Be concise and technical. /no_think"},
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        wall_s = time.perf_counter() - t0
        tim = data.get("timings") or {}
        usg = data.get("usage") or {}
        comp_toks = int(usg.get("completion_tokens") or 0)
        decode_tps = float(tim.get("predicted_per_second") or (comp_toks / max(0.001, wall_s)))
        prompt_ms = float(tim.get("prompt_ms") or 0.0)
        trial = {
            "run": i,
            "wall_s": round(wall_s, 3),
            "completion_tokens": comp_toks,
            "prompt_ms": round(prompt_ms, 1),
            "decode_tok_s": round(decode_tps, 2),
        }
        trials.append(trial)
        print(
            f"[onionmint-rpc-bench] Run {i}: decode={trial['decode_tok_s']:.2f} tok/s | "
            f"prompt={trial['prompt_ms']:.0f}ms | tokens={comp_toks} | wall={wall_s:.2f}s",
            flush=True,
        )

    avg_tps = sum(t["decode_tok_s"] for t in trials) / len(trials)
    best_tps = max(t["decode_tok_s"] for t in trials)
    return {
        "model": model_name,
        "runs": trials,
        "avg_decode_tok_s": round(avg_tps, 2),
        "best_decode_tok_s": round(best_tps, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="OnionMint Native llama.cpp Multi-Machine RPC Cluster Runner")
    parser.add_argument("--model-path", default="", help="Path to local .gguf model file")
    parser.add_argument("--preset", choices=sorted(PRESET_MODELS.keys()), default="", help="Print preset download URL/info")
    parser.add_argument("--rpc", default="", help="Comma-separated LAN rpc-server peers (e.g. 10.0.0.212:50052,10.0.0.71:50052)")
    parser.add_argument("--allow-wan-rpc", action="store_true", help="Allow non-RFC1918 RPC peers (not recommended)")
    parser.add_argument("--llama-bin", default="", help="Explicit path to llama-server binary")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11490)
    parser.add_argument("--ctx-size", type=int, default=8192)
    parser.add_argument("--threads", type=int, default=0)
    parser.add_argument("--split-mode", choices=["layer", "row", "none"], default="layer", help="Use 'row' for 3x multi-GPU Tensor Parallel speed on a single desktop")
    parser.add_argument("--draft-model", default="", help="Optional small GGUF draft model for zero-loss speculative decoding (e.g. Qwen3-0.6B-Q8_0.gguf)")
    parser.add_argument("--draft-max", type=int, default=8)
    parser.add_argument("--parallel-slots", type=int, default=1, help="Concurrent request batching slots (-np)")
    parser.add_argument("--bench", action="store_true", help="Run 3-trial tok/s benchmark against a running server or started cluster")
    parser.add_argument("--bench-url", default="", help="Benchmark an already-running OpenAI server URL instead of spawning llama-server")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved RPC peers and llama-server command without starting")
    args = parser.parse_args()

    if args.preset and not args.model_path and not args.bench_url:
        print(json.dumps({"preset": args.preset, **PRESET_MODELS[args.preset]}, indent=2))
        return 0

    if args.bench and args.bench_url:
        res = run_live_benchmark(args.bench_url, model_name=args.preset or "cluster-model")
        print(json.dumps(res, indent=2))
        return 0

    raw_peers = [p.strip() for p in args.rpc.split(",") if p.strip()]
    validated_peers = [f"{h}:{p}" for h, p in (parse_rpc_peer(x, allow_wan=args.allow_wan_rpc) for x in raw_peers)]
    live_peers = discover_live_rpc_peers(validated_peers, allow_wan=args.allow_wan_rpc) if validated_peers else []

    llama_bin = resolve_llama_server_binary(args.llama_bin)
    if args.dry_run:
        cmd = build_llama_rpc_command(
            llama_server_bin=llama_bin or "llama-server",
            model_path=args.model_path or "<model.gguf>",
            rpc_peers=live_peers or validated_peers,
            host=args.host,
            port=args.port,
            ctx_size=args.ctx_size,
            threads=args.threads or None,
            split_mode=args.split_mode,
            draft_model_path=args.draft_model or None,
            draft_max=args.draft_max,
            parallel_slots=args.parallel_slots,
        )
        print(json.dumps({"llama_bin": llama_bin, "validated_peers": validated_peers, "live_peers": live_peers, "cmd": cmd}, indent=2))
        return 0

    if not llama_bin:
        print("ERROR: llama-server binary not found (pass --llama-bin or install OnionMint Tray).", file=sys.stderr)
        return 2
    if not args.model_path or not Path(args.model_path).is_file():
        print(f"ERROR: model GGUF not found: {args.model_path}", file=sys.stderr)
        return 2

    cmd = build_llama_rpc_command(
        llama_server_bin=llama_bin,
        model_path=args.model_path,
        rpc_peers=live_peers,
        host=args.host,
        port=args.port,
        ctx_size=args.ctx_size,
        threads=args.threads or None,
        split_mode=args.split_mode,
        draft_model_path=args.draft_model or None,
        draft_max=args.draft_max,
        parallel_slots=args.parallel_slots,
    )
    print(f"[onionmint-rpc] Starting native C++ llama.cpp cluster ({len(live_peers)} live RPC peers): {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(cmd)
    try:
        if args.bench:
            base = f"http://127.0.0.1:{args.port}"
            deadline = time.monotonic() + 180.0
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"llama-server exited early with code {proc.poll()}")
                try:
                    with urllib.request.urlopen(base + "/health", timeout=2) as r:
                        if r.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(1.0)
            if not ready:
                raise TimeoutError("Timed out waiting for llama-server /health")
            res = run_live_benchmark(base, model_name=Path(args.model_path).name)
            print(json.dumps(res, indent=2))
            return 0
        return proc.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
