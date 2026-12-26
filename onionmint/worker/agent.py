#!/usr/bin/env python3
"""
Zero-dependency ErgoGrid Native RPC Worker Agent (runs on Python 3.9+ stdlib only).
Supports ChromeOS (Crostini Linux x86_64/ARM64), Chromeboxes, Windows, Linux, and Android Termux.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import http.client
import json
import math
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def detect_device_type() -> str:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    # Crostini Linux on Chromebooks/Chromeboxes exposes /dev/.cros_milestone or penguin hostname
    if Path("/dev/.cros_milestone").exists() or platform.node().lower() == "penguin":
        return "chromeos_linux"
    if "ANDROID_ROOT" in os.environ or "PREFIX" in os.environ and "com.termux" in os.environ.get("PREFIX", ""):
        return "android_termux"
    return "linux"


def _run_probe_cmd(cmd: list[str], timeout: float = 2.5) -> str:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0 or proc.stdout:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def detect_compute_backend() -> dict[str, Any]:
    """
    Auto-detects hardware compute backend:
      - metal (Apple Silicon macOS arm64/aarch64)
      - cuda (NVIDIA GPU via nvidia-smi)
      - vulkan (AMD / Intel GPU via vulkaninfo or Vulkan runtime + DRI)
      - cpu (fallback)
    """
    sys_name = sys.platform.lower()
    arch = platform.machine().lower()
    total_mb, _, _ = probe_memory_and_disk()

    # 1. Apple Silicon Metal (macOS arm64)
    if sys_name == "darwin" and arch in ("arm64", "aarch64"):
        chip_name = _run_probe_cmd(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=1.5) or "Apple Silicon"
        mem_raw = _run_probe_cmd(["sysctl", "-n", "hw.memsize"], timeout=1.5)
        if mem_raw.isdigit():
            total_mb = max(total_mb, int(mem_raw) // (1024 * 1024))
        return {
            "backend": "metal",
            "gpu_name": f"{chip_name} (Metal)",
            "vram_mb": int(total_mb * 0.75),
            "arch": arch,
            "os": "darwin",
        }

    # 2. NVIDIA CUDA via nvidia-smi
    nv_smi = shutil.which("nvidia-smi")
    if not nv_smi and os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        cand = Path(pf) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
        if cand.exists():
            nv_smi = str(cand)
    if nv_smi:
        out = _run_probe_cmd(
            [nv_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            timeout=2.5,
        )
        best_name = ""
        best_vram = -1
        total_vram = 0
        gpu_count = 0
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0]:
                try:
                    vram = int(float(parts[1]))
                except ValueError:
                    vram = 0
                gpu_count += 1
                total_vram += max(0, vram)
                if vram > best_vram:
                    best_vram = vram
                    best_name = parts[0]
        if best_name:
            display_name = (
                f"{gpu_count}x NVIDIA GPU ({best_name} + {gpu_count - 1} more)"
                if gpu_count > 1
                else best_name
            )
            return {
                "backend": "cuda",
                "gpu_name": display_name,
                "vram_mb": max(0, total_vram),
                "gpu_count": max(1, gpu_count),
                "arch": arch,
                "os": sys_name,
            }

    # 3. AMD / Intel Vulkan via vulkaninfo or Vulkan runtime + GPU device node
    vk_info = shutil.which("vulkaninfo")
    if vk_info:
        vk_out = _run_probe_cmd([vk_info, "--summary"], timeout=3.0)
        best_vk_name = ""
        cur_discrete = False
        best_score = -1
        for raw_line in vk_out.splitlines():
            line = raw_line.strip()
            if line.startswith("deviceType"):
                cur_discrete = "DISCRETE_GPU" in line
            elif line.startswith("deviceName"):
                _, _, dname = line.partition("=")
                dname = dname.strip()
                low = dname.lower()
                if not dname or "llvmpipe" in low or "swiftshader" in low or "microsoft basic" in low:
                    continue
                score = 20 if cur_discrete else 10
                if any(k in low for k in ("amd", "radeon", "intel", "arc")):
                    score += 5
                if score > best_score:
                    best_score = score
                    best_vk_name = dname
        if best_vk_name:
            return {
                "backend": "vulkan",
                "gpu_name": best_vk_name,
                "vram_mb": 0,
                "arch": arch,
                "os": sys_name,
            }

    if sys_name.startswith("linux"):
        has_dri = any(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").exists() else False
        has_vulkan_lib = any(
            Path(p).exists()
            for p in (
                "/usr/lib/x86_64-linux-gnu/libvulkan.so.1",
                "/usr/lib/aarch64-linux-gnu/libvulkan.so.1",
                "/usr/lib/libvulkan.so.1",
            )
        )
        if has_dri and has_vulkan_lib:
            return {
                "backend": "vulkan",
                "gpu_name": "Linux Vulkan GPU",
                "vram_mb": 0,
                "arch": arch,
                "os": sys_name,
            }
    elif os.name == "nt":
        sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        if (sys32 / "vulkan-1.dll").exists():
            # Only claim Vulkan if a discrete/integrated GPU driver is likely present alongside vulkan-1.dll
            roc_or_amd = (sys32 / "amdvlk64.dll").exists() or (sys32 / "igvk64.dll").exists()
            if roc_or_amd:
                return {
                    "backend": "vulkan",
                    "gpu_name": "Windows Vulkan GPU",
                    "vram_mb": 0,
                    "arch": arch,
                    "os": sys_name,
                }

    return {
        "backend": "cpu",
        "gpu_name": platform.processor() or f"CPU ({arch})",
        "vram_mb": 0,
        "arch": arch,
        "os": sys_name,
    }


def probe_memory_and_disk() -> tuple[int, int, int]:
    total_mb, free_mb = 4096, 2048
    if os.name == "nt":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
            total_mb = int(stat.ullTotalPhys // (1024 * 1024))
            free_mb = int(stat.ullAvailPhys // (1024 * 1024))
    elif Path("/proc/meminfo").exists():
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                info[parts[0].rstrip(":")] = int(parts[1]) // 1024
        total_mb = info.get("MemTotal", 4096)
        free_mb = info.get("MemAvailable", info.get("MemFree", 2048))

    try:
        disk_mb = int(shutil.disk_usage(Path.cwd()).free // (1024 * 1024))
    except OSError:
        disk_mb = 8192
    return total_mb, free_mb, disk_mb


def detect_link_type(rtt_ms: float = 5.0) -> str:
    """Detects wired Ethernet vs Wi-Fi on Linux/Ubuntu and Windows."""
    net_dir = Path("/sys/class/net")
    if net_dir.exists():
        for iface in net_dir.iterdir():
            name = iface.name
            if name.startswith(("eth", "enp", "eno", "ens")) and not (iface / "wireless").exists():
                oper = iface / "operstate"
                try:
                    if oper.exists() and oper.read_text(encoding="utf-8").strip() == "up":
                        return "ethernet"
                except OSError:
                    pass
    return "ethernet" if rtt_ms <= 2.0 else "wifi"


def probe_ac_power() -> bool:
    if os.name == "nt":
        class SYSTEM_POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_byte),
                ("BatteryFlag", ctypes.c_byte),
                ("BatteryLifePercent", ctypes.c_byte),
                ("SystemStatusFlag", ctypes.c_byte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):  # type: ignore[attr-defined]
            return status.ACLineStatus != 0
        return True

    power_dir = Path("/sys/class/power_supply")
    if power_dir.exists():
        for online_file in power_dir.glob("*/online"):
            try:
                if online_file.read_text(encoding="utf-8").strip() == "1":
                    return True
            except OSError:
                pass
    return True


def quick_benchmark_gflops() -> float:
    """Runs a quick 30ms dot-product loop to estimate relative CPU/SIMD throughput."""
    n = 20_000
    a = [0.125 * ((i % 17) - 8) for i in range(n)]
    b = [0.0625 * ((i % 13) - 6) for i in range(n)]
    t0 = time.perf_counter()
    acc = 0.0
    iters = 8
    for _ in range(iters):
        acc += sum(x * y for x, y in zip(a, b))
    elapsed = max(1e-5, time.perf_counter() - t0)
    # Scale Python loop FLOPs to approximate native C++ SIMD/AVX2/NEON GFLOPS (~45x factor)
    est = ((2.0 * n * iters) / elapsed) * 45.0 / 1e7
    return round(max(25.0, min(950.0, est + (0.0 if acc else 0.0))), 1)


def compute_canary_activation(vec_a: list[float], vec_b: list[float]) -> tuple[float, str]:
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    clamped = max(-20.0, min(20.0, dot))
    silu = clamped / (1.0 + math.exp(-clamped))
    rounded = round(silu, 6)
    token_hash = hashlib.sha256(f"ergogrid-canary:{rounded:.6f}".encode("utf-8")).hexdigest()[:16]
    return rounded, token_hash


TIER1_MODEL_MANIFEST: dict[str, dict[str, Any]] = {
    "qwen2.5-0.5b": {
        "filename": "qwen2.5-0.5b-instruct-q4_k_m.gguf",
        "subdir": "gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf",
        "sha256": None,
        "min_ram_mb": 1024,
    },
    "qwen2.5-1.5b": {
        "filename": "qwen2.5-1.5b-instruct-q4_k_m.gguf",
        "subdir": "gguf",
        "url": "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf",
        "sha256": None,
        "min_ram_mb": 2048,
    },
    "llama-3.2-3b": {
        "filename": "Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        "subdir": "gguf",
        "url": "https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        "sha256": None,
        "min_ram_mb": 4096,
    },
    "sd-turbo": {
        "filename": "sd_turbo.safetensors",
        "subdir": "images",
        "url": "https://huggingface.co/stabilityai/sd-turbo/resolve/main/sd_turbo.safetensors",
        "sha256": None,
        "min_ram_mb": 4096,
    },
}


def resolve_model_cache_dir(cache_dir: str | Path | None = None) -> Path:
    if cache_dir is not None and str(cache_dir).strip():
        return Path(cache_dir).expanduser().resolve()
    env_dir = os.environ.get("ONIONMINT_MODELS_DIR") or os.environ.get("ERGOGRID_MODELS_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".onionmint-worker" / "models").resolve()


def compute_file_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_model_checksum(file_path: Path, expected_sha256: str | None = None) -> bool:
    if not file_path.exists() or not file_path.is_file() or file_path.stat().st_size <= 0:
        return False
    if not expected_sha256:
        return True
    actual = compute_file_sha256(file_path)
    return actual.lower() == expected_sha256.strip().lower()


def is_safe_model_download_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http" and (host in ("127.0.0.1", "localhost", "::1") or host.endswith(".onion")):
        return True
    return False


def is_onion_url(url: str) -> bool:
    if not url:
        return False
    raw = url.strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    return host.endswith(".onion")


def parse_socks5_proxy_url(proxy_spec: str) -> tuple[str, int]:
    clean = proxy_spec.strip()
    if "://" not in clean:
        clean = f"socks5://{clean}"
    parsed = urllib.parse.urlparse(clean)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9050
    return host, int(port)


def resolve_tor_socks5_proxy(
    hub_url: str,
    explicit_proxy: tuple[str, int] | str | None = None,
) -> tuple[str, int] | None:
    if isinstance(explicit_proxy, tuple) and len(explicit_proxy) == 2:
        return str(explicit_proxy[0]), int(explicit_proxy[1])
    if isinstance(explicit_proxy, str) and explicit_proxy.strip():
        return parse_socks5_proxy_url(explicit_proxy)
    env_proxy = os.environ.get("ERGOGRID_TOR_SOCKS5") or os.environ.get("ONIONMINT_TOR_SOCKS5") or ""
    if env_proxy.strip():
        return parse_socks5_proxy_url(env_proxy)
    if is_onion_url(hub_url):
        return ("127.0.0.1", 9050)
    return None


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        data = sock.recv(remaining)
        if not data:
            raise OSError("SOCKS5 proxy closed connection unexpectedly")
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks)


def open_socks5_tcp_socket(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    timeout: float = 10.0,
) -> socket.socket:
    """Connects to target_host:target_port through a SOCKS5 proxy using remote DNS (ATYP=0x03)."""
    sock = socket.create_connection((proxy_host, int(proxy_port)), timeout=timeout)
    try:
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x00")
        greeting = _recv_exact(sock, 2)
        if greeting != b"\x05\x00":
            raise OSError("Tor SOCKS5 proxy rejected no-auth greeting")

        host_bytes = target_host.encode("ascii")
        if len(host_bytes) > 255:
            raise ValueError("Hostname exceeds SOCKS5 domain length limit")
        req = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + int(target_port).to_bytes(2, "big")
        sock.sendall(req)

        hdr = _recv_exact(sock, 4)
        if hdr[1] != 0:
            raise OSError(f"Tor SOCKS5 CONNECT failed with reply code {hdr[1]}")
        atyp = hdr[3]
        if atyp == 1:
            _recv_exact(sock, 6)
        elif atyp == 3:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen + 2)
        elif atyp == 4:
            _recv_exact(sock, 18)
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _open_http_over_socks5(
    url: str,
    method: str,
    body: bytes | None,
    headers: dict[str, str],
    proxy: tuple[str, int] | str | None,
    timeout: float,
    max_redirects: int = 5,
    raise_for_status: bool = True,
    url_validator: Any = None,
) -> tuple[int, bytes]:
    current_url = url
    current_method = method.upper()
    current_body = body
    current_headers = dict(headers)

    for hop in range(max_redirects + 1):
        if url_validator is not None and not url_validator(current_url):
            raise RuntimeError(f"Unsafe redirect URL blocked: {current_url}")

        parsed = urllib.parse.urlparse(current_url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise RuntimeError(f"Unsupported URL scheme: {scheme or '<empty>'}")
        host = parsed.hostname or ""
        if not host:
            raise RuntimeError(f"Missing hostname in URL: {current_url}")
        use_tls = scheme == "https"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        hop_proxy = resolve_tor_socks5_proxy(current_url, proxy)
        conn: http.client.HTTPConnection
        if hop_proxy is not None:
            raw_sock = open_socks5_tcp_socket(hop_proxy[0], hop_proxy[1], host, port, timeout=timeout)
            try:
                if use_tls:
                    ctx = ssl.create_default_context()
                    raw_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            except Exception:
                try:
                    raw_sock.close()
                except OSError:
                    pass
                raise
            conn = (
                http.client.HTTPSConnection(host, port, timeout=timeout)
                if use_tls
                else http.client.HTTPConnection(host, port, timeout=timeout)
            )
            conn.sock = raw_sock
        elif use_tls:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)

        resp: http.client.HTTPResponse | None = None
        try:
            conn.request(current_method, path, body=current_body, headers=current_headers)
            resp = conn.getresponse()
            status = int(resp.status)

            if status in _REDIRECT_STATUSES:
                location = (resp.getheader("Location") or "").strip()
                if not location:
                    raise RuntimeError(f"HTTP {status} redirect missing Location header from {current_url}")
                if hop >= max_redirects:
                    raise RuntimeError(f"Exceeded maximum HTTP redirects ({max_redirects}) at {current_url}")

                next_url = urllib.parse.urljoin(current_url, location)
                next_parsed = urllib.parse.urlparse(next_url)
                next_scheme = (next_parsed.scheme or "").lower()
                next_port = next_parsed.port or (443 if next_scheme == "https" else 80)
                is_cross_origin = (next_scheme, (next_parsed.hostname or "").lower(), next_port) != (
                    scheme,
                    host.lower(),
                    port,
                )
                for hkey in list(current_headers.keys()):
                    low_k = hkey.lower()
                    if low_k == "host" or (
                        is_cross_origin and low_k in ("authorization", "cookie", "proxy-authorization")
                    ):
                        del current_headers[hkey]

                if status == 303 or (status in (301, 302) and current_method not in ("GET", "HEAD")):
                    if current_method != "HEAD":
                        current_method = "GET"
                    current_body = None
                    for hkey in list(current_headers.keys()):
                        if hkey.lower() in ("content-type", "content-length"):
                            del current_headers[hkey]

                current_url = next_url
                continue

            if 300 <= status < 400 and status != 304:
                location = (resp.getheader("Location") or "").strip()
                if not location:
                    raise RuntimeError(f"HTTP {status} redirect missing Location header from {current_url}")
                raise RuntimeError(f"Unsupported HTTP {status} redirect from {current_url}")

            raw_bytes = resp.read()
            if raise_for_status and status >= 400:
                raise RuntimeError(f"HTTP {status} from {current_url}")
            return status, raw_bytes
        finally:
            if resp is not None:
                try:
                    resp.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    raise RuntimeError(f"Exceeded maximum HTTP redirects ({max_redirects})")


def ensure_tier1_models_pulled(
    model_ids: list[str] | None = None,
    cache_dir: str | Path | None = None,
    include_sd_turbo: bool = False,
    skip_download: bool = False,
    url_overrides: dict[str, str] | None = None,
    checksum_overrides: dict[str, str] | None = None,
    socks5_proxy: tuple[str, int] | str | None = None,
    timeout: float = 60.0,
) -> dict[str, dict[str, Any]]:
    """
    Ensures Tier-1 GGUF models (and optionally SD-Turbo) exist in the local cache directory.
    Verifies non-empty cache and optional SHA-256 checksums, downloading atomically via .part.
    """
    root = resolve_model_cache_dir(cache_dir)
    selected = list(model_ids) if model_ids is not None else ["qwen2.5-0.5b", "qwen2.5-1.5b"]
    if include_sd_turbo and "sd-turbo" not in selected:
        selected.append("sd-turbo")

    results: dict[str, dict[str, Any]] = {}
    for mid in selected:
        spec = TIER1_MODEL_MANIFEST.get(mid)
        if not spec:
            results[mid] = {"status": "unknown_model", "path": "", "bytes": 0}
            continue
        target_dir = root / str(spec["subdir"])
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_path = target_dir / str(spec["filename"])
        expected_sha = (checksum_overrides or {}).get(mid) or spec.get("sha256")
        dl_url = (url_overrides or {}).get(mid) or str(spec["url"])

        if dest_path.exists() and verify_model_checksum(dest_path, expected_sha):
            results[mid] = {
                "status": "cached",
                "path": str(dest_path),
                "bytes": int(dest_path.stat().st_size),
                "sha256": compute_file_sha256(dest_path) if expected_sha else None,
            }
            continue

        if skip_download:
            results[mid] = {"status": "missing", "path": str(dest_path), "bytes": 0}
            continue

        if not is_safe_model_download_url(dl_url):
            results[mid] = {"status": "error", "path": str(dest_path), "error": "unsafe_download_url"}
            continue

        part_path = dest_path.with_name(dest_path.name + ".part")
        try:
            proxy = resolve_tor_socks5_proxy(dl_url, socks5_proxy)
            if proxy is not None:
                status, raw_bytes = _open_http_over_socks5(
                    dl_url,
                    "GET",
                    None,
                    {"User-Agent": "OnionMintWorker/2.0"},
                    socks5_proxy,
                    timeout,
                    url_validator=is_safe_model_download_url,
                )
                if status < 200 or status >= 300:
                    raise RuntimeError(f"HTTP {status}")
                part_path.write_bytes(raw_bytes)
            else:
                req = urllib.request.Request(dl_url, headers={"User-Agent": "OnionMintWorker/2.0"})
                with urllib.request.urlopen(req, timeout=timeout) as resp, part_path.open("wb") as out:
                    shutil.copyfileobj(resp, out, length=1024 * 1024)

            if not verify_model_checksum(part_path, expected_sha):
                part_path.unlink(missing_ok=True)
                results[mid] = {"status": "error", "path": str(dest_path), "error": "checksum_mismatch"}
                continue

            os.replace(part_path, dest_path)
            results[mid] = {
                "status": "downloaded",
                "path": str(dest_path),
                "bytes": int(dest_path.stat().st_size),
                "sha256": compute_file_sha256(dest_path) if expected_sha else None,
            }
        except Exception as exc:
            part_path.unlink(missing_ok=True)
            results[mid] = {"status": "error", "path": str(dest_path), "error": str(exc)}
    return results


def http_json(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
    socks5_proxy: tuple[str, int] | str | None = None,
) -> tuple[dict, float]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers: dict[str, str] = {"User-Agent": "OnionMintWorker/2.0"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    proxy = resolve_tor_socks5_proxy(url, socks5_proxy)
    t0 = time.perf_counter()
    if proxy is not None:
        status, raw_bytes = _open_http_over_socks5(
            url,
            method,
            data,
            req_headers,
            socks5_proxy,
            timeout,
            raise_for_status=False,
        )
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        if status >= 400:
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", hdrs=None, fp=None)  # type: ignore[arg-type]
        return json.loads(raw_bytes.decode("utf-8")), round(rtt_ms, 2)

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        return json.loads(raw), round(rtt_ms, 2)


def exchange_enroll_token(
    coordinator_url: str,
    enroll_token: str,
    node_id: str = "",
    wallet: str = "default-household",
    timeout: float = 8.0,
    socks5_proxy: tuple[str, int] | str | None = None,
) -> dict[str, Any]:
    clean_tok = (enroll_token or "").strip()
    if not clean_tok:
        return {}
    coord = coordinator_url.rstrip("/")
    body = {"enroll_token": clean_tok, "node_id": node_id, "owner_wallet": wallet}
    for ep in ("/api/workers/enroll-token", "/api/workers/credentials"):
        try:
            resp, _ = http_json(f"{coord}{ep}", method="POST", payload=body, timeout=timeout, socks5_proxy=socks5_proxy)
            creds = resp.get("credentials") if isinstance(resp.get("credentials"), dict) else resp
            if isinstance(creds, dict):
                return dict(creds)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            return {}
        except Exception:
            return {}
    return {}


def compute_reconnect_backoff(attempt: int, base_sec: float = 2.0, max_sec: float = 30.0) -> float:
    exp = min(max(0, attempt), 6)
    return float(min(max_sec, base_sec * (2 ** exp)))


def start_rpc_server_if_available(
    rpc_bin: str | None,
    port: int,
    safe_ram_mb: int,
    threads: int = 4,
    host: str = "0.0.0.0",
) -> subprocess.Popen | None:
    if not rpc_bin or not Path(rpc_bin).exists():
        return None
    cmd = [rpc_bin, "-H", host, "-p", str(port), "-c", "-t", str(max(1, threads))]
    print(f"[OnionMint Worker] Starting native llama.cpp rpc-server: {' '.join(cmd)} (Safe RAM cap: {safe_ram_mb} MB)")
    return subprocess.Popen(cmd, cwd=str(Path(rpc_bin).parent))


def main() -> None:
    parser = argparse.ArgumentParser(description="OnionMint Native RPC Worker Agent")
    parser.add_argument("--coordinator", default="http://127.0.0.1:8000", help="Coordinator base URL (HTTPS, .onion, or LAN)")
    parser.add_argument("--name", default="", help="Human-readable device label")
    parser.add_argument("--wallet", default="default-household", help="Owner payout wallet/account ID")
    parser.add_argument("--invite", default="", help="Optional pool invite token (eg_net_...)")
    parser.add_argument("--enroll-token", default="", help="Optional worker enrollment token")
    parser.add_argument("--tor-socks5", default="", help="Optional Tor SOCKS5 proxy (e.g. socks5://127.0.0.1:9050)")
    parser.add_argument("--auto-pull-models", action="store_true", help="Auto-pull Tier-1 GGUF weights to local cache")
    parser.add_argument("--pull-sd-turbo", action="store_true", help="Also pull SD-Turbo weights when auto-pulling")
    parser.add_argument("--models-dir", default="", help="Optional local model cache directory")
    parser.add_argument("--rpc-port", type=int, default=50052, help="Local llama.cpp rpc-server TCP port")
    parser.add_argument("--rpc-bin", default="", help="Optional path to llama.cpp rpc-server binary")
    parser.add_argument("--limit", type=int, default=0, help="Optional initial compute usage limit percentage (10-100)")
    parser.add_argument("--smart-idle", action="store_true", help="Auto-ramp 20%% Eco while active -> 100%% when idle")
    parser.add_argument("--idle-seconds", type=int, default=180, help="Seconds of inactivity before Smart-Idle boost")
    parser.add_argument("--once", action="store_true", help="Run one registration + canary cycle and exit")
    args = parser.parse_args()

    coord = args.coordinator.rstrip("/")
    socks5_proxy = resolve_tor_socks5_proxy(coord, args.tor_socks5 or None)
    dev_type = detect_device_type()
    backend_info = detect_compute_backend()
    hostname = platform.node() or socket.gethostname() or "worker"
    node_id = f"{dev_type}-{hostname.lower()}-{args.rpc_port}"
    friendly_name = args.name or f"{hostname} ({dev_type}/{backend_info['backend']})"
    enroll_tok = (args.enroll_token or os.environ.get("ONIONMINT_ENROLL_TOKEN") or os.environ.get("ERGOGRID_ENROLL_TOKEN") or "").strip()
    wallet = args.wallet

    if enroll_tok:
        creds = exchange_enroll_token(coord, enroll_tok, node_id=node_id, wallet=wallet, socks5_proxy=socks5_proxy)
        if creds.get("account_key") or creds.get("owner_wallet"):
            wallet = str(creds.get("account_key") or creds.get("owner_wallet"))

    if args.auto_pull_models:
        pulled = ensure_tier1_models_pulled(
            cache_dir=args.models_dir or None,
            include_sd_turbo=bool(args.pull_sd_turbo),
            socks5_proxy=socks5_proxy,
        )
        print(f"[OnionMint Worker] Tier-1 model cache: { {k: v.get('status') for k, v in pulled.items()} }")

    exe_suffix = ".exe" if os.name == "nt" else ""
    rpc_candidates = [
        args.rpc_bin,
        str(Path.cwd() / "bin" / f"ggml-rpc-server{exe_suffix}"),
        str(Path.cwd() / "bin" / f"rpc-server{exe_suffix}"),
        shutil.which("ggml-rpc-server") or "",
        shutil.which("rpc-server") or "",
    ]
    resolved_rpc = next((p for p in rpc_candidates if p and Path(p).exists()), None)

    cpu_cores = os.cpu_count() or 4
    init_pct = max(10, min(100, args.limit)) if args.limit > 0 else 100
    init_threads = max(1, round(cpu_cores * (init_pct / 100.0)))
    total_mb, free_mb, _ = probe_memory_and_disk()
    safe_mb = int(free_mb * 0.82 * (init_pct / 100.0))
    gflops = quick_benchmark_gflops()
    bind_host = "127.0.0.1" if is_onion_url(coord) or coord.startswith("https://") else "0.0.0.0"
    rpc_proc = start_rpc_server_if_available(resolved_rpc, args.rpc_port, safe_mb, threads=init_threads, host=bind_host)

    print(
        f"[OnionMint Worker] Node ID: {node_id} | Backend: {backend_info['backend']} ({backend_info['gpu_name']}) | "
        f"Benchmark: {gflops} GFLOPS | Coordinator: {coord}"
    )
    cycle = 0
    consecutive_failures = 0
    last_pushed_pct = init_pct
    try:
        while True:
            total_mb, free_mb, disk_mb = probe_memory_and_disk()
            on_ac = probe_ac_power()
            do_override = (cycle == 0 and args.limit > 0)
            current_pct = last_pushed_pct
            if args.smart_idle:
                from onionmint.worker.smart_idle import evaluate_smart_idle_target, probe_user_idle_seconds
                idle_s = probe_user_idle_seconds()
                pol = evaluate_smart_idle_target(
                    mode="smart_idle",
                    idle_seconds=idle_s,
                    on_ac_power=on_ac,
                    idle_threshold_sec=float(args.idle_seconds),
                )
                current_pct = int(pol["target_pct"])
                if current_pct != last_pushed_pct or cycle == 0:
                    do_override = True
                    last_pushed_pct = current_pct
            sleep_sec = 5.0
            try:
                # Measure live RTT while fetching or pinging canary endpoint
                _, ping_ms = http_json(f"{coord}/api/canary/challenge", socks5_proxy=socks5_proxy)
                reg_payload: dict[str, Any] = {
                    "node_id": node_id,
                    "owner_wallet": wallet,
                    "name": friendly_name,
                    "device_type": dev_type,
                    "mode": "native_rpc",
                    "rpc_port": args.rpc_port,
                    "total_ram_mb": total_mb,
                    "free_ram_mb": free_mb,
                    "disk_free_mb": disk_mb,
                    "mem_bw_gbps": 28.0 if dev_type != "windows" else 36.0,
                    "compute_gflops": gflops,
                    "wifi_rtt_ms": ping_ms,
                    "on_ac_power": on_ac,
                    "link_type": "tor_onion" if is_onion_url(coord) else detect_link_type(ping_ms),
                    "cpu_cores": cpu_cores,
                    "compute_limit_pct": current_pct,
                    "override_limit": do_override,
                    "compute_backend": backend_info["backend"],
                    "gpu_name": backend_info["gpu_name"],
                    "vram_mb": backend_info["vram_mb"],
                }
                if enroll_tok:
                    reg_payload["enroll_token"] = enroll_tok
                reg_resp, _ = http_json(
                    f"{coord}/api/nodes/register",
                    method="POST",
                    payload=reg_payload,
                    socks5_proxy=socks5_proxy,
                )
                worker_state = reg_resp.get("worker", {})
                if cycle % 3 == 0:
                    ch, _ = http_json(f"{coord}/api/canary/challenge", socks5_proxy=socks5_proxy)
                    act, thash = compute_canary_activation(ch["vector_a"], ch["vector_b"])
                    http_json(
                        f"{coord}/api/canary/verify",
                        method="POST",
                        payload={
                            "node_id": node_id,
                            "challenge_id": ch["challenge_id"],
                            "seed": ch["seed"],
                            "reported_activation": act,
                            "reported_token_hash": thash,
                        },
                        socks5_proxy=socks5_proxy,
                    )
                consecutive_failures = 0
                print(
                    f"[Heartbeat #{cycle}] Free RAM: {free_mb} MB | RTT: {ping_ms} ms | "
                    f"Earned: {worker_state.get('credits_earned', 0):.2f} cr (${worker_state.get('usd_earned', 0):.4f})"
                )
            except (urllib.error.URLError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                sleep_sec = compute_reconnect_backoff(consecutive_failures)
                consecutive_failures += 1
                print(f"[OnionMint Worker] Coordinator unreachable at {coord} ({exc}); retrying in {sleep_sec:.0f}s...")

            cycle += 1
            if args.once:
                break
            time.sleep(sleep_sec)
    except KeyboardInterrupt:
        print("\n[OnionMint Worker] Shutting down cleanly...")
    finally:
        if rpc_proc and rpc_proc.poll() is None:
            rpc_proc.terminate()


if __name__ == "__main__":
    main()
