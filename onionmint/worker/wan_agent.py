#!/usr/bin/env python3
"""
ErgoGrid Outbound Internet (WAN) Native C++ RPC Worker Bridge.

Allows friends & contributors in OTHER households (behind residential NAT/routers)
to pool full native C++ `ggml-rpc-server` RAM over an encrypted outbound WebSocket
(`wss://.../ws/wan-rpc-tunnel`) with ZERO router port-forwarding:
  - Binds `ggml-rpc-server` strictly to `127.0.0.1` (never exposed to public internet)
  - Authenticates with the pool's Invite Token
  - Multiplexes live TCP tensor streams between Coordinator and local `127.0.0.1:50052`
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import websockets

from onionmint.worker.agent import (
    compute_canary_activation,
    compute_reconnect_backoff,
    detect_compute_backend,
    detect_device_type,
    ensure_tier1_models_pulled,
    exchange_enroll_token,
    is_onion_url,
    open_socks5_tcp_socket,
    probe_ac_power,
    probe_memory_and_disk,
    quick_benchmark_gflops,
    resolve_tor_socks5_proxy,
)


def to_ws_url(http_url: str, invite_token: str, enroll_token: str = "") -> str:
    clean = http_url.strip().rstrip("/")
    if clean.startswith("https://"):
        ws_base = "wss://" + clean[len("https://"):]
    elif clean.startswith("http://"):
        ws_base = "ws://" + clean[len("http://"):]
    elif "://" not in clean:
        scheme = "ws://" if is_onion_url(clean) else "wss://"
        ws_base = scheme + clean
    else:
        ws_base = clean
    params: dict[str, str] = {}
    if invite_token:
        params["invite"] = invite_token
    if enroll_token:
        params["enroll_token"] = enroll_token
    if not invite_token and not enroll_token:
        params["client"] = "native"
    q = urllib.parse.urlencode(params) if params else ""
    suffix = f"?{q}" if q else ""
    return f"{ws_base}/ws/wan-rpc-tunnel{suffix}"


def _is_local_port_in_use(port: int) -> bool:
    """Passively check whether 127.0.0.1:<port> is already bound without opening a TCP connection."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        try:
            sock.close()
        except OSError:
            pass


def find_local_rpc_binary(explicit: str = "") -> str | None:
    exe_suffix = ".exe" if os.name == "nt" else ""
    search_roots = [
        Path.cwd() / "bin",
        Path.home() / ".onionmint-worker" / "bin",
        Path.home() / ".onionmint-worker" / "bin",
    ]
    if explicit and Path(explicit).exists():
        return explicit
    for root in search_roots:
        if root.exists():
            for name in (f"ggml-rpc-server{exe_suffix}", f"rpc-server{exe_suffix}"):
                hit = next(root.rglob(name), None)
                if hit:
                    return str(hit)
    return shutil.which("ggml-rpc-server") or shutil.which("rpc-server")


async def run_wan_bridge(
    coordinator_url: str,
    invite_token: str,
    household_id: str,
    name: str,
    local_rpc_port: int = 50052,
    limit_pct: int = 100,
    rpc_bin: str = "",
    enroll_token: str = "",
    tor_socks5: str = "",
    auto_pull_models: bool = False,
    pull_sd_turbo: bool = False,
    models_dir: str = "",
) -> None:
    dev_type = detect_device_type()
    backend_info = detect_compute_backend()
    hostname = platform.node() or socket.gethostname() or "remote-pc"
    node_id = f"wan-{dev_type}-{hostname.lower()}-{local_rpc_port}"
    friendly_name = name or f"{hostname} ({household_id} • WAN)"
    cpu_cores = os.cpu_count() or 4
    clamped_pct = max(10, min(100, limit_pct))
    threads = max(1, round(cpu_cores * (clamped_pct / 100.0)))
    gflops = quick_benchmark_gflops()

    socks5_proxy = resolve_tor_socks5_proxy(coordinator_url, tor_socks5 or None)
    clean_enroll = (enroll_token or os.environ.get("ONIONMINT_ENROLL_TOKEN") or os.environ.get("ERGOGRID_ENROLL_TOKEN") or "").strip()
    if clean_enroll:
        creds = await asyncio.to_thread(
            exchange_enroll_token,
            coordinator_url,
            clean_enroll,
            node_id,
            household_id,
            8.0,
            socks5_proxy,
        )
        if creds.get("invite_token") and not invite_token:
            invite_token = str(creds["invite_token"])
        if creds.get("account_key") or creds.get("owner_wallet"):
            household_id = str(creds.get("account_key") or creds.get("owner_wallet"))

    if auto_pull_models:
        pulled = await asyncio.to_thread(
            ensure_tier1_models_pulled,
            None,
            models_dir or None,
            bool(pull_sd_turbo),
            False,
            None,
            None,
            socks5_proxy,
        )
        print(f"[OnionMint WAN] Tier-1 model cache: { {k: v.get('status') for k, v in pulled.items()} }")

    resolved_rpc = find_local_rpc_binary(rpc_bin)
    rpc_proc: subprocess.Popen | None = None
    reused_existing_rpc = False
    if _is_local_port_in_use(local_rpc_port):
        reused_existing_rpc = True
        print(f"[OnionMint WAN] Reusing already-running local C++ RPC engine on 127.0.0.1:{local_rpc_port}")
    elif resolved_rpc:
        # Bind strictly to 127.0.0.1 for maximum security!
        cmd = [resolved_rpc, "-H", "127.0.0.1", "-p", str(local_rpc_port), "-c", "-t", str(threads)]
        print(f"[OnionMint WAN] Starting local-only C++ RPC engine: {' '.join(cmd)}")
        rpc_proc = subprocess.Popen(cmd, cwd=str(Path(resolved_rpc).parent))
    else:
        print("[OnionMint WAN] Warning: ggml-rpc-server not found locally; connecting telemetry only.")

    ws_url = to_ws_url(coordinator_url, invite_token, clean_enroll)
    via_tor = f" via Tor SOCKS5 {socks5_proxy[0]}:{socks5_proxy[1]}" if socks5_proxy else ""
    print(f"[OnionMint WAN] Connecting outbound tunnel{via_tor} -> {ws_url}")

    reconnect_attempt = 0
    try:
        while True:
            local_streams: dict[str, asyncio.StreamWriter] = {}
            send_lock = asyncio.Lock()
            socks_sock: socket.socket | None = None
            try:
                connect_kwargs: dict[str, Any] = {"max_size": 32 * 1024 * 1024}
                if socks5_proxy is not None:
                    parsed_ws = urllib.parse.urlparse(ws_url)
                    t_host = parsed_ws.hostname or ""
                    t_port = parsed_ws.port or (443 if parsed_ws.scheme == "wss" else 80)
                    socks_sock = await asyncio.to_thread(
                        open_socks5_tcp_socket,
                        socks5_proxy[0],
                        socks5_proxy[1],
                        t_host,
                        t_port,
                        15.0,
                    )
                    connect_kwargs["sock"] = socks_sock
                    connect_kwargs["proxy"] = None
                    if parsed_ws.scheme == "wss":
                        connect_kwargs["ssl"] = ssl.create_default_context()
                        connect_kwargs["server_hostname"] = t_host

                async with websockets.connect(ws_url, **connect_kwargs) as ws:

                    async def send_heartbeat_loop() -> None:
                        cycle = 0
                        while True:
                            total_mb, free_mb, disk_mb = probe_memory_and_disk()
                            payload: dict[str, Any] = {
                                "type": "hello" if cycle == 0 else "heartbeat",
                                "binary_mux": True,
                                "node_id": node_id,
                                "owner_wallet": household_id,
                                "name": friendly_name,
                                "device_type": dev_type,
                                "total_ram_mb": total_mb,
                                "free_ram_mb": free_mb,
                                "disk_free_mb": disk_mb,
                                "compute_gflops": gflops,
                                "on_ac_power": probe_ac_power(),
                                "cpu_cores": cpu_cores,
                                "compute_limit_pct": clamped_pct,
                                "override_limit": (cycle == 0 and limit_pct != 100),
                                "rpc_alive": (
                                    (rpc_proc is not None and rpc_proc.poll() is None)
                                    or (reused_existing_rpc and _is_local_port_in_use(local_rpc_port))
                                ),
                                "compute_backend": backend_info["backend"],
                                "gpu_name": backend_info["gpu_name"],
                                "vram_mb": backend_info["vram_mb"],
                            }
                            if clean_enroll:
                                payload["enroll_token"] = clean_enroll
                            async with send_lock:
                                await ws.send(json.dumps(payload))
                            cycle += 1
                            await asyncio.sleep(5.0)

                    async def pump_local_to_ws(stream_id: str, reader: asyncio.StreamReader) -> None:
                        hdr = stream_id.encode("ascii")
                        try:
                            while True:
                                data = await reader.read(131072)
                                if not data:
                                    break
                                if len(hdr) == 8:
                                    async with send_lock:
                                        await ws.send(hdr + data)
                                else:
                                    b64 = base64.b64encode(data).decode("ascii")
                                    async with send_lock:
                                        await ws.send(json.dumps({
                                            "type": "tcp_data",
                                            "stream_id": stream_id,
                                            "b64": b64,
                                        }))
                        except Exception:
                            pass
                        finally:
                            local_streams.pop(stream_id, None)
                            try:
                                async with send_lock:
                                    await ws.send(json.dumps({"type": "tcp_close", "stream_id": stream_id}))
                            except Exception:
                                pass

                    async def drop_local_stream(stream_id: str) -> None:
                        dead = local_streams.pop(stream_id, None)
                        if dead is not None:
                            try:
                                dead.close()
                            except Exception:
                                pass
                        try:
                            async with send_lock:
                                await ws.send(json.dumps({"type": "tcp_close", "stream_id": stream_id}))
                        except Exception:
                            pass

                    hb_task = asyncio.create_task(send_heartbeat_loop())
                    try:
                        async for raw_msg in ws:
                            if isinstance(raw_msg, bytes):
                                if len(raw_msg) > 8:
                                    sid = raw_msg[:8].decode("ascii", errors="ignore")
                                    w = local_streams.get(sid)
                                    if w:
                                        try:
                                            w.write(raw_msg[8:])
                                            await w.drain()
                                        except (OSError, ConnectionError, RuntimeError):
                                            await drop_local_stream(sid)
                                continue
                            msg: dict[str, Any] = json.loads(raw_msg)
                            mtype = msg.get("type")
                            if mtype == "ack":
                                reconnect_attempt = 0
                                print(
                                    f"[WAN Connected] Household: {household_id} | Tunnel Port: :{msg.get('tunnel_port')} | "
                                    f"Cap: {msg.get('compute_limit_pct')}% | Earned: {msg.get('credits_earned', 0):.2f} cr"
                                )
                            elif mtype == "tcp_open":
                                sid = str(msg["stream_id"])
                                try:
                                    r, w = await asyncio.open_connection("127.0.0.1", local_rpc_port)
                                    local_streams[sid] = w
                                    asyncio.create_task(pump_local_to_ws(sid, r))
                                except OSError:
                                    async with send_lock:
                                        await ws.send(json.dumps({"type": "tcp_close", "stream_id": sid}))
                            elif mtype == "tcp_data":
                                sid = str(msg["stream_id"])
                                w = local_streams.get(sid)
                                if w:
                                    try:
                                        w.write(base64.b64decode(msg["b64"]))
                                        await w.drain()
                                    except (OSError, ConnectionError, RuntimeError):
                                        await drop_local_stream(sid)
                            elif mtype == "tcp_close":
                                sid = str(msg["stream_id"])
                                w = local_streams.pop(sid, None)
                                if w:
                                    w.close()
                            elif mtype == "canary_compute":
                                act, _ = compute_canary_activation(msg["vector_a"], msg["vector_b"])
                                async with send_lock:
                                    await ws.send(json.dumps({
                                        "type": "canary_result",
                                        "req_id": msg["req_id"],
                                        "challenge_id": msg["challenge_id"],
                                        "activation": act,
                                    }))
                    finally:
                        hb_task.cancel()
                        for w in list(local_streams.values()):
                            w.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                delay = compute_reconnect_backoff(reconnect_attempt)
                reconnect_attempt += 1
                print(f"[OnionMint WAN] Tunnel disconnected ({exc}); reconnecting in {delay:.0f}s...")
                await asyncio.sleep(delay)
            finally:
                if socks_sock is not None:
                    try:
                        socks_sock.close()
                    except OSError:
                        pass
    finally:
        if rpc_proc and rpc_proc.poll() is None:
            rpc_proc.terminate()


def main() -> None:
    parser = argparse.ArgumentParser(description="OnionMint Outbound Internet Multi-Household RPC Worker")
    parser.add_argument("--url", required=True, help="Public Coordinator HTTPS or .onion URL (e.g. https://onionmint.com)")
    parser.add_argument("--invite", default="", help="Pool Join Invite Token (eg_net_...)")
    parser.add_argument("--enroll-token", default="", help="Optional worker enrollment token")
    parser.add_argument("--tor-socks5", default="", help="Optional Tor SOCKS5 proxy (e.g. socks5://127.0.0.1:9050)")
    parser.add_argument("--auto-pull-models", action="store_true", help="Auto-pull Tier-1 GGUF weights to local cache")
    parser.add_argument("--pull-sd-turbo", action="store_true", help="Also pull SD-Turbo weights when auto-pulling")
    parser.add_argument("--models-dir", default="", help="Optional local model cache directory")
    parser.add_argument("--household", default="remote-household-1", help="Your Household / Wallet Name")
    parser.add_argument("--name", default="", help="Friendly device name")
    parser.add_argument("--rpc-port", type=int, default=50052, help="Local 127.0.0.1 ggml-rpc-server port")
    parser.add_argument("--limit", type=int, default=100, help="Compute power cap percent (10-100)")
    parser.add_argument("--rpc-bin", default="", help="Optional path to ggml-rpc-server binary")
    args = parser.parse_args()

    try:
        asyncio.run(
            run_wan_bridge(
                coordinator_url=args.url,
                invite_token=args.invite,
                household_id=args.household,
                name=args.name,
                local_rpc_port=args.rpc_port,
                limit_pct=args.limit,
                rpc_bin=args.rpc_bin,
                enroll_token=args.enroll_token,
                tor_socks5=args.tor_socks5,
                auto_pull_models=args.auto_pull_models,
                pull_sd_turbo=args.pull_sd_turbo,
                models_dir=args.models_dir,
            )
        )
    except KeyboardInterrupt:
        print("\n[OnionMint WAN] Disconnected cleanly.")


if __name__ == "__main__":
    main()
