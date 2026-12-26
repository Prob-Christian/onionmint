"""Zero-dependency hardware TEE capability probe for Intel TDX and NVIDIA H100 CC.

Uses Python standard library only so it runs safely in minimal worker environments
(Windows RTX 3050 Ti, GTX 1070, CPU-only Linux VPS, macOS) without crashing or blocking.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any


_TDX_DEVICE_PATHS = (
    "/dev/tdx_guest",
    "/dev/tdx-guest",
)
_TDX_ACPI_TDEL_PATH = "/sys/firmware/acpi/tables/TDEL"
_PROC_CPUINFO_PATH = "/proc/cpuinfo"

_CC_CAPABLE_GPU_TOKENS = ("H100", "H200", "B100", "B200")


def _find_nvidia_smi() -> str | None:
    exe = shutil.which("nvidia-smi")
    if exe:
        return exe
    if os.name == "nt":
        for candidate in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            if os.path.isfile(candidate):
                return candidate
    return None


def _run_quick_cmd(args: list[str], timeout_sec: float = 2.5) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout_sec,
        "check": False,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(args, **kwargs)
        return int(proc.returncode), str(proc.stdout or "").strip(), str(proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return -1, "", str(exc)


def _probe_intel_tdx() -> tuple[bool, list[str]]:
    details: list[str] = []
    tdx_found = False

    if platform.system().lower() == "linux":
        for dev_path in _TDX_DEVICE_PATHS:
            try:
                if os.path.exists(dev_path):
                    tdx_found = True
                    details.append(f"tdx_device:{dev_path}")
            except OSError:
                continue

        try:
            if os.path.exists(_TDX_ACPI_TDEL_PATH):
                tdx_found = True
                details.append("acpi_tdel:present")
        except OSError:
            pass

        try:
            cpuinfo = Path(_PROC_CPUINFO_PATH)
            if cpuinfo.is_file():
                text = cpuinfo.read_text(encoding="utf-8", errors="ignore")
                for line in text.splitlines():
                    low = line.lower()
                    if low.startswith("flags") and "tdx_guest" in low.split():
                        tdx_found = True
                        details.append("cpuinfo:tdx_guest")
                        break
        except OSError:
            pass

    return tdx_found, details


def _probe_nvidia_cc() -> tuple[bool, str, list[str]]:
    details: list[str] = []
    nvidia_smi = _find_nvidia_smi()
    if not nvidia_smi:
        return False, "", ["nvidia_smi:not_found"]

    gpu_name = ""
    cc_enabled = False

    rc, out, err = _run_quick_cmd(
        [nvidia_smi, "--query-gpu=name,cc.mode", "--format=csv,noheader"]
    )
    if rc == 0 and out:
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if parts and parts[0] and not gpu_name:
                gpu_name = parts[0]
            if len(parts) >= 2:
                mode_val = parts[1].upper()
                if mode_val in ("ON", "ENABLED", "1", "TRUE", "ACTIVE"):
                    cc_enabled = True
                    details.append(f"cc_mode:{parts[1]}")
                elif mode_val not in ("[N/A]", "N/A", "NOT SUPPORTED", ""):
                    details.append(f"cc_mode:{parts[1]}")
    else:
        rc_name, out_name, _ = _run_quick_cmd(
            [nvidia_smi, "--query-gpu=name", "--format=csv,noheader"]
        )
        if rc_name == 0 and out_name:
            gpu_name = out_name.splitlines()[0].strip()
        if err:
            details.append("nvidia_cc_query:unsupported")

    # Secondary check via `nvidia-smi conf-compute -f` only when a CC-capable GPU is seen or cc_mode was ambiguous
    upper_gpu = gpu_name.upper()
    if not cc_enabled and any(tok in upper_gpu for tok in _CC_CAPABLE_GPU_TOKENS):
        rc_cc, out_cc, _ = _run_quick_cmd([nvidia_smi, "conf-compute", "-f"])
        if rc_cc == 0 and out_cc:
            upper_cc = out_cc.upper()
            if "CC STATUS: ON" in upper_cc or "ACTIVATED" in upper_cc or "ENABLED" in upper_cc:
                cc_enabled = True
                details.append("conf_compute:on")
            else:
                details.append("conf_compute:off")

    if gpu_name:
        details.append(f"gpu:{gpu_name}")
    return cc_enabled, gpu_name, details


def probe_tee_capabilities() -> dict[str, Any]:
    """Probes host for Intel TDX and NVIDIA Confidential Computing capabilities.

    Always returns a structured dict and never raises or blocks on non-TEE hosts.
    """
    plat = f"{platform.system().lower()}/{platform.machine().lower()}"
    intel_tdx_enabled, tdx_details = _probe_intel_tdx()
    nvidia_cc_enabled, gpu_name, nv_details = _probe_nvidia_cc()

    tee_types: list[str] = []
    if nvidia_cc_enabled:
        tee_types.append("nvidia_h100_cc")
    if intel_tdx_enabled:
        tee_types.append("intel_tdx")

    tee_available = bool(tee_types)
    all_details = tdx_details + nv_details
    if not tee_available:
        all_details.append("tee:none")

    return {
        "tee_available": tee_available,
        "tee_types": tee_types,
        "nvidia_cc_enabled": nvidia_cc_enabled,
        "intel_tdx_enabled": intel_tdx_enabled,
        "gpu_name": gpu_name,
        "platform": plat,
        "probe_detail": "; ".join(all_details),
    }


if __name__ == "__main__":
    print(json.dumps(probe_tee_capabilities(), indent=2))
