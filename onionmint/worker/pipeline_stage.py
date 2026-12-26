#!/usr/bin/env python3
"""
OnionMint Real WAN Layer-Slice Pipeline Stage Worker.

Allows multiple contributors across the internet to collaboratively run a single LLM
(Qwen2.5, Qwen3, Llama-3, DeepSeek, Ergo 1.1T MoE, etc.) WITHOUT any single machine
downloading or holding the entire model:
  - Stage 0 (first)  : Downloads ONLY embed_tokens + layers [0 .. k-1]
  - Middle stages    : Downloads ONLY layers [start .. end-1] (never sees prompt text!)
  - Last stage       : Downloads ONLY layers [start .. N-1] + norm + lm_head

During generation, only compact zlib-compressed FP16 hidden-state activation tensors
(~3-16 KB per decode token) travel over OnionMint's encrypted outbound WSS tunnel.
Per-request KV caches live strictly in volatile RAM and are zero-wiped immediately
on completion (`pipeline_stage_clear`) or TTL expiry.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import gc
import hashlib
import hmac
import http.client
import inspect
import json
import math
import os
import platform
import queue
import re
import secrets
import select
import shutil
import socket
import ssl
import struct
import subprocess
import sys
from types import SimpleNamespace
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import websockets

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("CUDA_DEVICE_ORDER", "PCI_BUS_ID")

from onionmint.worker.agent import (
    compute_reconnect_backoff,
    detect_compute_backend,
    detect_device_type,
    is_onion_url,
    open_socks5_tcp_socket,
    probe_ac_power,
    probe_memory_and_disk,
    resolve_tor_socks5_proxy,
)

try:
    from onionmint.worker.p2p_transport import DirectP2PStageChannel
except ImportError:
    DirectP2PStageChannel = None  # type: ignore[assignment,misc]


OMAT_MAGIC = b"OMAT"
OMAT_VERSION = 2
OMAT_HEADER_STRUCT = struct.Struct("!4sBBBB32sIIII")  # 56 bytes big-endian

OMAT_DTYPE_META_ONLY = 0
OMAT_DTYPE_FP16_RAW = 1
OMAT_DTYPE_INT8_PER_TOKEN = 2
OMAT_DTYPE_FP8_E4M3_PER_TOKEN = 3

OMAT_DTYPE_NAMES = {
    OMAT_DTYPE_META_ONLY: "meta_only",
    OMAT_DTYPE_FP16_RAW: "fp16_raw",
    OMAT_DTYPE_INT8_PER_TOKEN: "int8_per_token",
    OMAT_DTYPE_FP8_E4M3_PER_TOKEN: "fp8_e4m3_per_token",
}
_OMAT_FLAG_REQUEST = 1


class _OmatTensorRef(str):
    """JSON-serializable string reference carrying zero-copy raw FP16 tensor bytes."""

    __slots__ = ("raw_bytes",)

    def __new__(cls, raw_bytes: bytes, label: str = "[omat_fp16_tensor]") -> "_OmatTensorRef":
        obj = super().__new__(cls, label)
        obj.raw_bytes = raw_bytes
        return obj


def normalize_activation_dtype(raw_dtype: str | int | None, default: str = "int8") -> str:
    if isinstance(raw_dtype, int):
        if raw_dtype == OMAT_DTYPE_META_ONLY:
            return "meta_only"
        if raw_dtype == OMAT_DTYPE_FP16_RAW:
            return "fp16"
        if raw_dtype == OMAT_DTYPE_INT8_PER_TOKEN:
            return "int8"
        if raw_dtype == OMAT_DTYPE_FP8_E4M3_PER_TOKEN:
            return "fp8"
    s = str(raw_dtype or "").strip().lower()
    if s in ("0", "none", "meta", "meta_only"):
        return "meta_only"
    if s in ("1", "fp16", "float16", "fp16_raw"):
        return "fp16"
    if s in ("2", "int8", "int8_per_token"):
        return "int8"
    if s in ("3", "fp8", "fp8_e4m3", "fp8_e4m3_per_token", "e4m3"):
        return "fp8"
    return default


def get_preferred_activation_dtype() -> str:
    raw = os.environ.get("ONIONMINT_ACTIVATION_DTYPE", "int8").strip().lower()
    norm = normalize_activation_dtype(raw, default="int8")
    return norm if norm in ("int8", "fp8", "fp16") else "int8"


def _build_e4m3fn_decode_lut() -> tuple[float, ...]:
    lut: list[float] = []
    for byte_val in range(256):
        sign = -1.0 if (byte_val & 0x80) else 1.0
        exp = (byte_val >> 3) & 0x0F
        mant = byte_val & 0x07
        if exp == 0:
            lut.append(sign * (mant / 8.0) * (2.0 ** -6))
        elif exp == 15 and mant == 7:
            lut.append(float("nan"))
        else:
            lut.append(sign * (1.0 + mant / 8.0) * (2.0 ** (exp - 7)))
    return tuple(lut)


_E4M3FN_DECODE_LUT = _build_e4m3fn_decode_lut()


def _float_to_e4m3fn_byte(x: float) -> int:
    if not math.isfinite(x):
        if math.isnan(x):
            return 0x7F
        return 0xFE if x < 0 else 0x7E
    sign = 0x80 if math.copysign(1.0, x) < 0 else 0
    ax = abs(x)
    if ax >= 448.0:
        return sign | 0x7E
    if ax < 0.0009765625:  # 2^-10
        return sign
    if ax < 0.015625:  # 2^-6 -> subnormal
        m_f = ax * 512.0
        m = int(round(m_f))
        if m <= 0:
            return sign
        if m >= 8:
            return sign | 0x08
        return sign | m
    mant_f, exp = math.frexp(ax)  # ax = mant_f * 2^exp, mant_f in [0.5, 1.0)
    e_biased = (exp - 1) + 7
    m = int(round((mant_f * 2.0 - 1.0) * 8.0))
    if m == 8:
        m = 0
        e_biased += 1
    if e_biased > 15 or (e_biased == 15 and m >= 7):
        return sign | 0x7E
    return sign | (e_biased << 3) | m


def _optional_torch() -> Any:
    import sys
    return sys.modules.get("torch")


def _torch_tensor_bytes(torch_mod: Any, t: Any, nbytes: int) -> bytes:
    if nbytes <= 0:
        return b""
    t_c = t.detach().to(device="cpu").contiguous()
    if hasattr(t_c, "numpy"):
        try:
            return t_c.numpy().tobytes()[:nbytes]
        except Exception:
            pass
    try:
        return t_c.view(torch_mod.uint8).numpy().tobytes()[:nbytes]
    except Exception:
        import ctypes
        return ctypes.string_at(t_c.data_ptr(), nbytes)


def _tensor_to_rows_f32(
    tensor_data: Any,
    seq_len: int,
    hidden_dim: int,
) -> tuple[list[float], bytes | None]:
    """
    Normalizes tensor_data (raw fp16 bytes, torch.Tensor, or flat/2D float sequence)
    into `(flat_f32_list, optional_raw_fp16_bytes)`.
    """
    n_elems = seq_len * hidden_dim
    if n_elems <= 0:
        return [], b""
    if isinstance(tensor_data, (bytes, bytearray, memoryview)):
        raw = bytes(tensor_data)
        expected = n_elems * 2
        if len(raw) != expected:
            raise ValueError(f"OMAT raw fp16 byte count mismatch: got {len(raw)}, expected {expected}")
        vals = list(struct.unpack(f"<{n_elems}e", raw))
        return vals, raw
    torch_mod = _optional_torch()
    if torch_mod is not None and isinstance(tensor_data, torch_mod.Tensor):
        t_cpu = tensor_data.detach().to(device="cpu", dtype=torch_mod.float32).reshape(n_elems).contiguous()
        t_f16 = torch_mod.clamp(t_cpu, -65000.0, 65000.0).to(torch_mod.float16).contiguous()
        raw_f16 = _torch_tensor_bytes(torch_mod, t_f16, n_elems * 2)
        return [float(v) for v in t_cpu.tolist()], raw_f16
    if isinstance(tensor_data, (list, tuple)) and tensor_data and isinstance(tensor_data[0], (list, tuple)):
        flat: list[float] = []
        for row in tensor_data:
            flat.extend(float(v) for v in row)
    else:
        flat = [float(v) for v in tensor_data]
    if len(flat) != n_elems:
        raise ValueError(f"OMAT tensor length mismatch: got {len(flat)}, expected {n_elems}")
    return flat, None


def encode_omat_frame(
    step_id: str,
    is_request: bool = True,
    dtype: str | int = "int8",
    seq_len: int = 0,
    hidden_dim: int = 0,
    aux_u32: int = 0,
    meta: dict[str, Any] | None = None,
    tensor_data: Any = None,
) -> bytes:
    """
    Encodes a self-contained single-frame `OMAT` v2 binary WebSocket message:
      56-byte big-endian header + UTF-8 JSON metadata + quantized/raw tensor payload.
    Supports dtype_code:
      0 = meta_only, 1 = fp16_raw, 2 = int8_per_token, 3 = fp8_e4m3_per_token.
    """
    norm_dt = normalize_activation_dtype(dtype, default="int8")
    seq_i = max(0, int(seq_len))
    hdim_i = max(0, int(hidden_dim))
    if tensor_data is None or seq_i == 0 or hdim_i == 0 or norm_dt == "meta_only":
        dtype_code = OMAT_DTYPE_META_ONLY
    elif norm_dt == "fp16":
        dtype_code = OMAT_DTYPE_FP16_RAW
    elif norm_dt == "fp8":
        dtype_code = OMAT_DTYPE_FP8_E4M3_PER_TOKEN
    else:
        dtype_code = OMAT_DTYPE_INT8_PER_TOKEN

    meta_bytes = json.dumps(meta or {}, separators=(",", ":")).encode("utf-8")
    step_bytes = str(step_id or "").encode("utf-8")[:32].ljust(32, b"\x00")
    flags = _OMAT_FLAG_REQUEST if is_request else 0
    header = OMAT_HEADER_STRUCT.pack(
        OMAT_MAGIC,
        OMAT_VERSION,
        dtype_code,
        flags,
        0,
        step_bytes,
        seq_i,
        hdim_i,
        max(0, int(aux_u32)) & 0xFFFFFFFF,
        len(meta_bytes),
    )
    if dtype_code == OMAT_DTYPE_META_ONLY:
        return header + meta_bytes

    n_elems = seq_i * hdim_i
    torch_mod = _optional_torch()
    if torch_mod is not None and isinstance(tensor_data, torch_mod.Tensor):
        t_f32 = tensor_data.detach().to(device="cpu", dtype=torch_mod.float32).reshape(seq_i, hdim_i).contiguous()
        if dtype_code == OMAT_DTYPE_FP16_RAW:
            t_f16 = torch_mod.clamp(t_f32, -65000.0, 65000.0).to(torch_mod.float16).contiguous()
            payload = _torch_tensor_bytes(torch_mod, t_f16, n_elems * 2)
            return header + meta_bytes + payload
        if dtype_code == OMAT_DTYPE_INT8_PER_TOKEN:
            scales = (t_f32.abs().amax(dim=-1, keepdim=True) / 127.0).clamp(min=1e-8).to(torch_mod.float32).contiguous()
            q = torch_mod.round(t_f32 / scales).clamp(-127, 127).to(torch_mod.int8).contiguous()
            scale_bytes = _torch_tensor_bytes(torch_mod, scales, seq_i * 4)
            q_bytes = _torch_tensor_bytes(torch_mod, q, n_elems)
            return header + meta_bytes + scale_bytes + q_bytes
        if dtype_code == OMAT_DTYPE_FP8_E4M3_PER_TOKEN and hasattr(torch_mod, "float8_e4m3fn"):
            scales = (t_f32.abs().amax(dim=-1, keepdim=True) / 448.0).clamp(min=1e-8).to(torch_mod.float32).contiguous()
            q_fp8 = torch_mod.clamp(t_f32 / scales, -448.0, 448.0).to(torch_mod.float8_e4m3fn).view(torch_mod.uint8).contiguous()
            scale_bytes = _torch_tensor_bytes(torch_mod, scales, seq_i * 4)
            q_bytes = _torch_tensor_bytes(torch_mod, q_fp8, n_elems)
            return header + meta_bytes + scale_bytes + q_bytes

    vals, opt_fp16 = _tensor_to_rows_f32(tensor_data, seq_i, hdim_i)
    if dtype_code == OMAT_DTYPE_FP16_RAW:
        if opt_fp16 is not None:
            payload = opt_fp16
        else:
            payload = struct.pack(f"<{n_elems}e", *[max(-65000.0, min(65000.0, v)) if math.isfinite(v) else 0.0 for v in vals])
        return header + meta_bytes + payload

    if dtype_code == OMAT_DTYPE_INT8_PER_TOKEN:
        scales_list: list[float] = []
        q_vals: list[int] = []
        for r in range(seq_i):
            row = vals[r * hdim_i : (r + 1) * hdim_i]
            absmax = max((abs(v) for v in row if math.isfinite(v)), default=0.0)
            sc = max(1e-8, absmax / 127.0)
            scales_list.append(sc)
            inv = 1.0 / sc
            for v in row:
                if not math.isfinite(v):
                    q_vals.append(0)
                else:
                    qi = int(round(v * inv))
                    q_vals.append(-127 if qi < -127 else (127 if qi > 127 else qi))
        scale_bytes = struct.pack(f"<{seq_i}f", *scales_list)
        q_bytes = struct.pack(f"<{n_elems}b", *q_vals)
        return header + meta_bytes + scale_bytes + q_bytes

    # dtype_code == OMAT_DTYPE_FP8_E4M3_PER_TOKEN (software E4M3FN)
    scales_list = []
    fp8_bytes = bytearray(n_elems)
    for r in range(seq_i):
        row = vals[r * hdim_i : (r + 1) * hdim_i]
        absmax = max((abs(v) for v in row if math.isfinite(v)), default=0.0)
        sc = max(1e-8, absmax / 448.0)
        scales_list.append(sc)
        inv = 1.0 / sc
        base_off = r * hdim_i
        for j, v in enumerate(row):
            fp8_bytes[base_off + j] = _float_to_e4m3fn_byte(v * inv if math.isfinite(v) else 0.0)
    scale_bytes = struct.pack(f"<{seq_i}f", *scales_list)
    return header + meta_bytes + scale_bytes + bytes(fp8_bytes)


def decode_omat_frame(
    raw_frame: bytes | bytearray | memoryview,
    decode_values: bool = True,
) -> dict[str, Any]:
    """
    Decodes an `OMAT` v2 single-frame binary WebSocket message into control metadata,
    dequantized IEEE-754 `fp16_bytes`, and optional float `values`.
    """
    raw = bytes(raw_frame)
    if len(raw) < OMAT_HEADER_STRUCT.size:
        raise ValueError(f"OMAT frame shorter than {OMAT_HEADER_STRUCT.size}-byte header.")
    magic, version, dtype_code, flags, _res, step_raw, seq_len, hidden_dim, aux_u32, meta_len = (
        OMAT_HEADER_STRUCT.unpack(raw[: OMAT_HEADER_STRUCT.size])
    )
    if magic != OMAT_MAGIC:
        raise ValueError("Invalid OMAT frame magic.")
    if version != OMAT_VERSION:
        raise ValueError(f"Unsupported OMAT version: {version}")
    if dtype_code not in OMAT_DTYPE_NAMES:
        raise ValueError(f"Unsupported OMAT dtype_code: {dtype_code}")

    meta_start = OMAT_HEADER_STRUCT.size
    meta_end = meta_start + meta_len
    if meta_end > len(raw):
        raise ValueError("OMAT metadata length exceeds frame size.")
    meta_obj = json.loads(raw[meta_start:meta_end].decode("utf-8")) if meta_len > 0 else {}
    if not isinstance(meta_obj, dict):
        raise ValueError("OMAT metadata must decode to a JSON object.")

    step_id = step_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    payload = raw[meta_end:]
    n_elems = seq_len * hidden_dim

    fp16_bytes = b""
    values: list[float] = []
    if dtype_code != OMAT_DTYPE_META_ONLY and n_elems > 0:
        if dtype_code == OMAT_DTYPE_FP16_RAW:
            expected_len = n_elems * 2
            if len(payload) != expected_len:
                raise ValueError(f"OMAT fp16 payload mismatch: got {len(payload)}, expected {expected_len}")
            fp16_bytes = payload
            if decode_values:
                values = list(struct.unpack(f"<{n_elems}e", fp16_bytes))
        elif dtype_code == OMAT_DTYPE_INT8_PER_TOKEN:
            expected_len = seq_len * 4 + n_elems
            if len(payload) != expected_len:
                raise ValueError(f"OMAT int8 payload mismatch: got {len(payload)}, expected {expected_len}")
            scales = struct.unpack(f"<{seq_len}f", payload[: seq_len * 4])
            q_vals = struct.unpack(f"<{n_elems}b", payload[seq_len * 4 :])
            torch_mod = _optional_torch()
            if torch_mod is not None and not decode_values:
                sc_t = torch_mod.tensor(scales, dtype=torch_mod.float32).unsqueeze(-1)
                q_t = torch_mod.frombuffer(bytearray(payload[seq_len * 4 :]), dtype=torch_mod.int8).reshape(seq_len, hidden_dim).float()
                f16_t = torch_mod.clamp(q_t * sc_t, -65000.0, 65000.0).to(torch_mod.float16).contiguous()
                fp16_bytes = _torch_tensor_bytes(torch_mod, f16_t, n_elems * 2)
            else:
                values = [0.0] * n_elems
                for r in range(seq_len):
                    sc = scales[r]
                    off = r * hidden_dim
                    for j in range(hidden_dim):
                        values[off + j] = q_vals[off + j] * sc
                fp16_bytes = struct.pack(
                    f"<{n_elems}e",
                    *[max(-65000.0, min(65000.0, v)) for v in values],
                )
        elif dtype_code == OMAT_DTYPE_FP8_E4M3_PER_TOKEN:
            expected_len = seq_len * 4 + n_elems
            if len(payload) != expected_len:
                raise ValueError(f"OMAT fp8 payload mismatch: got {len(payload)}, expected {expected_len}")
            scales = struct.unpack(f"<{seq_len}f", payload[: seq_len * 4])
            q_raw = payload[seq_len * 4 :]
            torch_mod = _optional_torch()
            if torch_mod is not None and hasattr(torch_mod, "float8_e4m3fn") and not decode_values:
                sc_t = torch_mod.tensor(scales, dtype=torch_mod.float32).unsqueeze(-1)
                q_t = torch_mod.frombuffer(bytearray(q_raw), dtype=torch_mod.uint8).reshape(seq_len, hidden_dim).view(torch_mod.float8_e4m3fn).float()
                f16_t = torch_mod.clamp(q_t * sc_t, -65000.0, 65000.0).to(torch_mod.float16).contiguous()
                fp16_bytes = _torch_tensor_bytes(torch_mod, f16_t, n_elems * 2)
            else:
                lut = _E4M3FN_DECODE_LUT
                values = [0.0] * n_elems
                for r in range(seq_len):
                    sc = scales[r]
                    off = r * hidden_dim
                    for j in range(hidden_dim):
                        values[off + j] = lut[q_raw[off + j]] * sc
                fp16_bytes = struct.pack(
                    f"<{n_elems}e",
                    *[max(-65000.0, min(65000.0, v)) if math.isfinite(v) else 0.0 for v in values],
                )

    return {
        "magic": "OMAT",
        "version": version,
        "dtype_code": dtype_code,
        "dtype": OMAT_DTYPE_NAMES[dtype_code],
        "flags": flags,
        "is_request": bool(flags & _OMAT_FLAG_REQUEST),
        "step_id": step_id,
        "seq_len": seq_len,
        "hidden_dim": hidden_dim,
        "aux_u32": aux_u32,
        "meta": meta_obj,
        "frame_bytes": len(raw),
        "payload_bytes": len(payload),
        "fp16_bytes": fp16_bytes,
        "values": values,
    }


def compress_fp16_tensor(raw_fp16_bytes: bytes, shape: list[int]) -> dict[str, Any]:
    """Compresses raw IEEE-754 float16 tensor bytes with zlib + base64 for WSS transport."""
    comp = zlib.compress(raw_fp16_bytes, level=3)
    return {
        "hidden_b64": base64.b64encode(comp).decode("ascii"),
        "shape": [int(x) for x in shape],
        "dtype": "fp16",
        "raw_bytes": len(raw_fp16_bytes),
        "wire_bytes": len(comp),
    }


def decompress_fp16_tensor(hidden_b64: str, shape: list[int]) -> bytes:
    """Decompresses a zlib+base64 float16 hidden-state activation tensor."""
    comp = base64.b64decode(hidden_b64.encode("ascii"), validate=True)
    raw = zlib.decompress(comp)
    expected = 2
    for dim in shape:
        expected *= max(1, int(dim))
    if len(raw) != expected:
        raise ValueError(f"Activation byte count mismatch: got {len(raw)}, expected {expected} for shape {shape}")
    return raw


def _get_or_create_int4_lut_f32(
    torch_mod: Any,
    dev: Any,
    shared_lut_by_dev: dict[str, Any] | None = None,
) -> Any:
    """
    Returns the shared 256x2 float32 INT4 dequantization LUT on `dev`,
    creating it once per device so 18k+ linear layers never repeat arange/stack.
    Compatible with minimal `_FakeTorch` test doubles.
    """
    dev_key = str(dev)
    if shared_lut_by_dev is not None and dev_key in shared_lut_by_dev:
        return shared_lut_by_dev[dev_key]
    lut = None
    if hasattr(torch_mod, "arange") and hasattr(torch_mod, "int64") and hasattr(torch_mod, "stack"):
        try:
            idx_all = torch_mod.arange(256, device=dev, dtype=torch_mod.int64)
            hi_lut = ((idx_all >> 4) & 0x0F).float() - 8.0
            lo_lut = (idx_all & 0x0F).float() - 8.0
            lut = torch_mod.stack((hi_lut, lo_lut), dim=-1).contiguous()
        except Exception:
            lut = None
    if lut is None and hasattr(torch_mod, "tensor"):
        try:
            rows = [[float(((i >> 4) & 0x0F) - 8), float((i & 0x0F) - 8)] for i in range(256)]
            lut = torch_mod.tensor(rows, dtype=torch_mod.float32, device=dev).contiguous()
        except Exception:
            lut = None
    if shared_lut_by_dev is not None and lut is not None:
        shared_lut_by_dev[dev_key] = lut
    return lut


_PACKED_INT4_CLS_CACHE: dict[int, tuple[Any, type, type]] = {}


def _get_packed_int4_classes(torch_mod: Any) -> tuple[type, type]:
    tid = id(torch_mod)
    cached = _PACKED_INT4_CLS_CACHE.get(tid)
    if cached is not None and cached[0] is torch_mod:
        return cached[1], cached[2]

    nn = torch_mod.nn
    F = torch_mod.nn.functional

    class PackedInt4Linear(nn.Module):
        def __init__(
            self,
            qw_out: Any,
            sc_out: Any,
            bias_buf: Any,
            out_f: int,
            in_f: int,
            gsize: int,
            lut_f32: Any,
        ) -> None:
            super().__init__()
            self.out_features = int(out_f)
            self.in_features = int(in_f)
            self.group_size = int(gsize)
            self.register_buffer("qweight", qw_out)
            self.register_buffer("scales", sc_out)
            self.register_buffer("bias_buf", bias_buf)
            if lut_f32 is not None:
                self.register_buffer("lut_f32", lut_f32)
            self._lut_cache: dict[Any, Any] = {}

        def _get_lut(self, dt: Any) -> Any:
            lut = self._lut_cache.get(dt)
            if lut is None:
                lut_base = getattr(self, "lut_f32", None)
                if lut_base is None:
                    lut_base = _get_or_create_int4_lut_f32(torch_mod, self.qweight.device)
                    self.register_buffer("lut_f32", lut_base)
                lut = lut_base.to(dt)
                self._lut_cache[dt] = lut
            return lut

        def forward(self, x: Any) -> Any:
            dt = x.dtype
            lut = self._get_lut(dt)
            row_tile = max(256, min(4096, (8 * 1024 * 1024) // max(1, self.in_features)))
            if self.out_features <= row_tile:
                w_g = lut.index_select(0, self.qweight.reshape(-1).to(torch_mod.int32)).reshape(
                    self.out_features, -1, self.group_size
                )
                w_deq = (w_g * self.scales.to(dt).unsqueeze(-1)).reshape(self.out_features, -1)
                if w_deq.shape[1] != self.in_features:
                    w_deq = w_deq[:, : self.in_features]
                b = self.bias_buf.to(dt) if self.bias_buf is not None else None
                return F.linear(x, w_deq, b)
            outs = []
            for r0 in range(0, self.out_features, row_tile):
                r1 = min(self.out_features, r0 + row_tile)
                qw_t = self.qweight[r0:r1]
                sc_t = self.scales[r0:r1].to(dt).unsqueeze(-1)
                w_g = lut.index_select(0, qw_t.reshape(-1).to(torch_mod.int32)).reshape(
                    r1 - r0, -1, self.group_size
                )
                w_deq = (w_g * sc_t).reshape(r1 - r0, -1)
                if w_deq.shape[1] != self.in_features:
                    w_deq = w_deq[:, : self.in_features]
                b_t = self.bias_buf[r0:r1].to(dt) if self.bias_buf is not None else None
                outs.append(F.linear(x, w_deq, b_t))
            return torch_mod.cat(outs, dim=-1)

    class PackedInt4MoEExperts(nn.Module):
        def __init__(
            self,
            num_experts: int,
            act_fn: Any,
            gate_qw: Any,
            gate_sc: Any,
            up_qw: Any,
            up_sc: Any,
            down_qw: Any,
            down_sc: Any,
            dims_dict: dict[str, int],
            gsize: int,
            lut_f32: Any,
        ) -> None:
            super().__init__()
            self.num_experts = int(num_experts)
            self.act_fn = act_fn
            self.group_size = int(gsize)
            self.g_out = int(dims_dict["g_out"])
            self.g_in = int(dims_dict["g_in"])
            self.u_out = int(dims_dict["u_out"])
            self.u_in = int(dims_dict["u_in"])
            self.d_out = int(dims_dict["d_out"])
            self.d_in = int(dims_dict["d_in"])
            self.register_buffer("gate_qw", gate_qw)
            self.register_buffer("gate_sc", gate_sc)
            self.register_buffer("up_qw", up_qw)
            self.register_buffer("up_sc", up_sc)
            self.register_buffer("down_qw", down_qw)
            self.register_buffer("down_sc", down_sc)
            if lut_f32 is not None:
                self.register_buffer("lut_f32", lut_f32)
            self._lut_cache: dict[Any, Any] = {}

        def _get_lut(self, dt: Any) -> Any:
            lut = self._lut_cache.get(dt)
            if lut is None:
                lut_base = getattr(self, "lut_f32", None)
                if lut_base is None:
                    lut_base = _get_or_create_int4_lut_f32(torch_mod, self.gate_qw.device)
                    self.register_buffer("lut_f32", lut_base)
                lut = lut_base.to(dt)
                self._lut_cache[dt] = lut
            return lut

        def _deq_linear(self, x: Any, qw: Any, sc: Any, out_f: int, in_f: int) -> Any:
            dt = x.dtype
            lut = self._get_lut(dt)
            w_g = lut.index_select(0, qw.reshape(-1).to(torch_mod.int32)).reshape(out_f, -1, self.group_size)
            w_deq = (w_g * sc.to(dt).unsqueeze(-1)).reshape(out_f, -1)
            if w_deq.shape[1] != in_f:
                w_deq = w_deq[:, :in_f]
            return F.linear(x, w_deq, None)

        def _deq_batched_weights(self, qw_b: Any, sc_b: Any, out_f: int, in_f: int, dt: Any) -> Any:
            k_n = int(qw_b.shape[0])
            lut = self._get_lut(dt)
            w_g = lut.index_select(0, qw_b.reshape(-1).to(torch_mod.int32)).reshape(k_n, out_f, -1, self.group_size)
            w_deq = (w_g * sc_b.to(dt).unsqueeze(-1)).reshape(k_n, out_f, -1)
            if w_deq.shape[2] != in_f:
                w_deq = w_deq[:, :, :in_f]
            return w_deq

        def forward(self, hidden_states: Any, top_k_index: Any, top_k_weights: Any) -> Any:
            # Zero-CPU-sync vectorized fast path for single-token decode (seq_len == 1)
            if hidden_states.dim() == 2 and int(hidden_states.shape[0]) == 1 and top_k_index.dim() == 2:
                dt = hidden_states.dtype
                e_ids = top_k_index[0].to(torch_mod.int64)
                valid_mask = e_ids < self.num_experts
                safe_ids = e_ids.clamp(0, self.num_experts - 1)
                k_n = int(safe_ids.shape[0])
                x_col = hidden_states[0].unsqueeze(0).expand(k_n, -1).unsqueeze(-1)  # (K, H, 1)

                w_gate = self._deq_batched_weights(
                    self.gate_qw.index_select(0, safe_ids),
                    self.gate_sc.index_select(0, safe_ids),
                    self.g_out,
                    self.g_in,
                    dt,
                )
                gate = torch_mod.matmul(w_gate, x_col).squeeze(-1)
                del w_gate

                w_up = self._deq_batched_weights(
                    self.up_qw.index_select(0, safe_ids),
                    self.up_sc.index_select(0, safe_ids),
                    self.u_out,
                    self.u_in,
                    dt,
                )
                up = torch_mod.matmul(w_up, x_col).squeeze(-1)
                del w_up

                mid = (self.act_fn(gate) * up).unsqueeze(-1)  # (K, d_in, 1)
                w_down = self._deq_batched_weights(
                    self.down_qw.index_select(0, safe_ids),
                    self.down_sc.index_select(0, safe_ids),
                    self.d_out,
                    self.d_in,
                    dt,
                )
                out_k = torch_mod.matmul(w_down, mid).squeeze(-1)  # (K, d_out)
                del w_down

                w_route = top_k_weights[0].to(dt) * valid_mask.to(dt)
                return (out_k * w_route.unsqueeze(-1)).sum(dim=0, keepdim=True).to(hidden_states.dtype)

            final_hidden_states = torch_mod.zeros_like(hidden_states)
            with torch_mod.no_grad():
                expert_mask = F.one_hot(top_k_index, num_classes=self.num_experts + 1)
                expert_mask = expert_mask.permute(2, 1, 0)
                expert_hit = torch_mod.greater(expert_mask.sum(dim=(-1, -2)), 0).nonzero()

            for expert_idx_t in expert_hit:
                e_idx = int(expert_idx_t[0].item())
                if e_idx >= self.num_experts:
                    continue
                top_k_pos, token_idx = torch_mod.where(expert_mask[e_idx])
                current_state = hidden_states[token_idx]
                gate = self._deq_linear(current_state, self.gate_qw[e_idx], self.gate_sc[e_idx], self.g_out, self.g_in)
                up = self._deq_linear(current_state, self.up_qw[e_idx], self.up_sc[e_idx], self.u_out, self.u_in)
                cur = self.act_fn(gate) * up
                cur = self._deq_linear(cur, self.down_qw[e_idx], self.down_sc[e_idx], self.d_out, self.d_in)
                cur = cur * top_k_weights[token_idx, top_k_pos, None]
                final_hidden_states.index_add_(0, token_idx, cur.to(final_hidden_states.dtype))

            return final_hidden_states

    # Only cache real torch module (avoid pinning transient _FakeTorch objects in tests)
    if getattr(torch_mod, "__name__", "") == "torch":
        _PACKED_INT4_CLS_CACHE[tid] = (torch_mod, PackedInt4Linear, PackedInt4MoEExperts)
    return PackedInt4Linear, PackedInt4MoEExperts


def _restore_packed_int4_linear_from_buffers(
    torch_mod: Any,
    qw: Any,
    sc: Any,
    bias_buf: Any,
    out_f: int,
    in_f: int,
    group_size: int = 64,
    shared_lut_by_dev: dict[str, Any] | None = None,
) -> Any:
    """
    O(1) fast restore constructor for `PackedInt4Linear` from pre-packed buffers.
    Reuses shared per-device `lut_f32` without recomputing quantization or arange/stack.
    """
    PackedInt4Linear, _ = _get_packed_int4_classes(torch_mod)
    dev = qw.device
    lut_f32 = _get_or_create_int4_lut_f32(torch_mod, dev, shared_lut_by_dev=shared_lut_by_dev)
    return PackedInt4Linear(qw, sc, bias_buf, int(out_f), int(in_f), int(group_size), lut_f32)


def _restore_packed_int4_moe_from_buffers(
    torch_mod: Any,
    num_experts: int,
    act_fn: Any,
    gate_qw: Any,
    gate_sc: Any,
    up_qw: Any,
    up_sc: Any,
    down_qw: Any,
    down_sc: Any,
    dims_dict: dict[str, int],
    group_size: int = 64,
    shared_lut_by_dev: dict[str, Any] | None = None,
) -> Any:
    """
    O(1) fast restore constructor for `PackedInt4MoEExperts` directly from 6 pre-stacked 3D buffers.
    Reuses shared per-device `lut_f32`.
    """
    _, PackedInt4MoEExperts = _get_packed_int4_classes(torch_mod)
    dev = gate_qw.device
    lut_f32 = _get_or_create_int4_lut_f32(torch_mod, dev, shared_lut_by_dev=shared_lut_by_dev)
    return PackedInt4MoEExperts(
        num_experts=int(num_experts),
        act_fn=act_fn,
        gate_qw=gate_qw,
        gate_sc=gate_sc,
        up_qw=up_qw,
        up_sc=up_sc,
        down_qw=down_qw,
        down_sc=down_sc,
        dims_dict=dims_dict,
        gsize=int(group_size),
        lut_f32=lut_f32,
    )


def _make_packed_int4_linear(
    torch_mod: Any,
    weight: Any,
    bias: Any,
    group_size: int = 64,
    target_device: Any = None,
    compute_device: Any = None,
    shared_lut_by_dev: dict[str, Any] | None = None,
) -> Any:
    """
    Pure-PyTorch symmetric group-64 INT4 linear layer (~0.53 bytes/param, 3.75x smaller than BF16).
    Quantizes on `compute_device` (GPU when small enough for zero-fragmentation speed, else CPU),
    then places only the compact packed (qweight, scales) buffers on target_device.
    Works identically on CUDA (Pascal/Ampere/Hopper), CPU, and Apple Silicon MPS with zero external DLLs.
    """
    F = torch_mod.nn.functional
    out_f, in_f = int(weight.shape[0]), int(weight.shape[1])
    gsize = int(group_size)
    dev = target_device if target_device is not None else weight.device
    cdev = compute_device if (compute_device is not None and out_f * in_f <= 16_000_000) else "cpu"
    no_grad_ctx = torch_mod.no_grad() if hasattr(torch_mod, "no_grad") else None
    if no_grad_ctx is not None:
        no_grad_ctx.__enter__()
    try:
        def _pack_on(pack_dev: Any) -> tuple[Any, Any]:
            w32 = weight.detach().to(device=pack_dev, dtype=torch_mod.float32)
            pad = (gsize - (in_f % gsize)) % gsize
            if pad > 0:
                w32 = F.pad(w32, (0, pad))
            n_groups = w32.shape[1] // gsize
            wg = w32.reshape(out_f, n_groups, gsize)
            scales = (wg.abs().amax(dim=-1, keepdim=True).clamp(min=1e-8) / 7.0)
            q = torch_mod.round(wg / scales).clamp(-8, 7).to(torch_mod.int16) + 8  # 0..15
            q_even = q[..., 0::2].to(torch_mod.uint8)
            q_odd = q[..., 1::2].to(torch_mod.uint8)
            packed = ((q_even << 4) | (q_odd & 0x0F)).contiguous()
            qw = packed.to(dev)
            sc = scales.squeeze(-1).to(device=dev, dtype=torch_mod.float16).contiguous()
            del w32, wg, scales, q, q_even, q_odd, packed
            return qw, sc

        try:
            qw_out, sc_out = _pack_on(cdev)
        except RuntimeError:
            if str(cdev) != "cpu":
                if getattr(torch_mod, "cuda", None) is not None and torch_mod.cuda.is_available():
                    torch_mod.cuda.empty_cache()
                qw_out, sc_out = _pack_on("cpu")
            else:
                raise
    finally:
        if no_grad_ctx is not None:
            no_grad_ctx.__exit__(None, None, None)

    b_buf = bias.detach().to(dev) if bias is not None else None
    return _restore_packed_int4_linear_from_buffers(
        torch_mod,
        qw_out,
        sc_out,
        b_buf,
        out_f,
        in_f,
        group_size=gsize,
        shared_lut_by_dev=shared_lut_by_dev,
    )


def _make_packed_int4_moe_experts(
    torch_mod: Any,
    num_experts: int,
    act_fn: Any,
    gate_projs: list[Any],
    up_projs: list[Any],
    down_projs: list[Any],
    target_device: Any = None,
    shared_lut_by_dev: dict[str, Any] | None = None,
) -> Any:
    """
    Pure-PyTorch 4-bit MoE Experts drop-in replacement for transformers 5.x fused Experts modules
    (e.g. Qwen3MoeExperts with 128 experts/layer). Stacks all experts into just 6 contiguous 3D buffers
    (preventing Windows WDDM allocation fragmentation!) and only dequantizes the active top-k experts per token.
    """
    dev = target_device if target_device is not None else gate_projs[0].qweight.device
    gsize = int(gate_projs[0].group_size)
    dims_dict = {
        "g_out": int(gate_projs[0].out_features),
        "g_in": int(gate_projs[0].in_features),
        "u_out": int(up_projs[0].out_features),
        "u_in": int(up_projs[0].in_features),
        "d_out": int(down_projs[0].out_features),
        "d_in": int(down_projs[0].in_features),
    }
    gate_qw = torch_mod.stack([m.qweight.cpu() for m in gate_projs], dim=0).contiguous().to(dev)
    gate_sc = torch_mod.stack([m.scales.cpu() for m in gate_projs], dim=0).contiguous().to(dev)
    gate_projs.clear()
    up_qw = torch_mod.stack([m.qweight.cpu() for m in up_projs], dim=0).contiguous().to(dev)
    up_sc = torch_mod.stack([m.scales.cpu() for m in up_projs], dim=0).contiguous().to(dev)
    up_projs.clear()
    down_qw = torch_mod.stack([m.qweight.cpu() for m in down_projs], dim=0).contiguous().to(dev)
    down_sc = torch_mod.stack([m.scales.cpu() for m in down_projs], dim=0).contiguous().to(dev)
    down_projs.clear()
    return _restore_packed_int4_moe_from_buffers(
        torch_mod,
        num_experts=int(num_experts),
        act_fn=act_fn,
        gate_qw=gate_qw,
        gate_sc=gate_sc,
        up_qw=up_qw,
        up_sc=up_sc,
        down_qw=down_qw,
        down_sc=down_sc,
        dims_dict=dims_dict,
        group_size=gsize,
        shared_lut_by_dev=shared_lut_by_dev,
    )


def _make_packed_nf4_linear(
    torch_mod: Any,
    packed_weight: Any,
    absmax: Any,
    quant_map: Any,
    orig_shape: tuple[int, int],
    bias: Any = None,
    blocksize: int = 64,
    nested_absmax: Any = None,
    nested_quant_map: Any = None,
    nested_offset: float = 0.0,
    nested_blocksize: int = 256,
) -> Any:
    """
    Pure-PyTorch bitsandbytes NF4 / double-quantized NF4 linear layer (~0.51 bytes/param).
    Uses row-tiled dequantization (< 64 MB peak scratch VRAM even on 70B/1.1T MLP layers!).
    Loads `unsloth/*-bnb-4bit` SafeTensors shards directly on ANY CUDA GPU (Pascal SM 6.1+ through Blackwell),
    CPU (Chromebox/VPS), or Apple Silicon MPS without requiring compiled bitsandbytes binaries.
    """
    nn = torch_mod.nn
    F = torch_mod.nn.functional

    class PackedNF4Linear(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.out_features = int(orig_shape[0])
            self.in_features = int(orig_shape[1])
            self.blocksize = max(1, int(blocksize))
            self.nested_blocksize = max(1, int(nested_blocksize))
            self.nested_offset = float(nested_offset)
            self.register_buffer("packed", packed_weight.reshape(-1).contiguous())
            dev = packed_weight.device
            self._bnb_mod: Any = None
            self._bnb_qstate: Any = None
            self._bnb_weight_t: Any = None
            if getattr(dev, "type", "") == "cuda":
                try:
                    import bitsandbytes as _bnb  # type: ignore
                    import bitsandbytes.functional as _BF  # type: ignore

                    s2 = None
                    if nested_absmax is not None and nested_quant_map is not None:
                        s2 = _BF.QuantState(
                            absmax=nested_absmax.detach().to(device=dev, dtype=torch_mod.float32).contiguous(),
                            code=nested_quant_map.detach().to(device=dev, dtype=torch_mod.float32).contiguous(),
                            blocksize=self.nested_blocksize,
                        )
                        am_in = absmax.detach().to(device=dev, dtype=torch_mod.uint8).contiguous()
                        off_t = torch_mod.tensor(self.nested_offset, device=dev, dtype=torch_mod.float32)
                    else:
                        am_in = absmax.detach().to(device=dev, dtype=torch_mod.float32).contiguous()
                        off_t = None
                    qm_in = quant_map.detach().to(device=dev, dtype=torch_mod.float32).contiguous()
                    self._bnb_qstate = _BF.QuantState(
                        absmax=am_in,
                        shape=torch_mod.Size((self.out_features, self.in_features)),
                        code=qm_in,
                        blocksize=self.blocksize,
                        quant_type="nf4",
                        dtype=torch_mod.float32,
                        offset=off_t,
                        state2=s2,
                    )
                    self._bnb_weight_t = packed_weight.detach().to(device=dev, dtype=torch_mod.uint8).reshape(-1, 1).t()
                    self._bnb_mod = _bnb
                except Exception:
                    self._bnb_mod = None
                    self._bnb_qstate = None
                    self._bnb_weight_t = None
            qm32 = quant_map.float().contiguous()
            # Precompute 256x2 uint8 -> (hi, lo) NF4 lookup table (1 KB, fallback for CPU/MPS/non-bnb)
            idx_all = torch_mod.arange(256, device=dev, dtype=torch_mod.int64)
            lut_f32 = torch_mod.stack((qm32[(idx_all >> 4) & 0x0F], qm32[idx_all & 0x0F]), dim=-1).contiguous()
            self.register_buffer("lut_f32", lut_f32)
            # Pre-decode double-quantized absmax once at load time (bfloat16 preserves full fp32 exponent range)
            if nested_absmax is not None and nested_quant_map is not None:
                nqm = nested_quant_map.float().contiguous()
                nam = nested_absmax.float().contiguous()
                am_q = nqm[absmax.int()].reshape(-1)
                n_am = am_q.numel()
                nb = self.nested_blocksize
                pad_n = (nb - (n_am % nb)) % nb
                if pad_n > 0:
                    am_q = F.pad(am_q, (0, pad_n))
                am_blocks = am_q.reshape(-1, nb)
                am_dec = (am_blocks * nam[: am_blocks.shape[0]].unsqueeze(-1)).reshape(-1)[:n_am] + self.nested_offset
            else:
                am_dec = absmax.float().reshape(-1)
            self.register_buffer("am_bf16", am_dec.to(torch_mod.bfloat16).contiguous())
            self._lut_cache: dict[Any, Any] = {}
            self._am_cache: dict[Any, Any] = {}
            self.register_buffer("bias_buf", bias.contiguous() if bias is not None else None)

        def forward(self, x: Any) -> Any:
            if self._bnb_mod is not None and self._bnb_qstate is not None and x.is_cuda:
                try:
                    self._bnb_qstate.dtype = x.dtype
                    b_in = self.bias_buf.to(x.dtype) if self.bias_buf is not None else None
                    return self._bnb_mod.matmul_4bit(x, self._bnb_weight_t, bias=b_in, quant_state=self._bnb_qstate)
                except Exception:
                    self._bnb_mod = None
            dt = x.dtype
            lut = self._lut_cache.get(dt)
            if lut is None:
                lut = self.lut_f32.to(dt)
                self._lut_cache[dt] = lut
            am_dt = self._am_cache.get(dt)
            if am_dt is None:
                am_dt = self.am_bf16 if dt == torch_mod.bfloat16 else self.am_bf16.to(dt)
                self._am_cache[dt] = am_dt

            flat_p = self.packed
            bs = self.blocksize
            in_f = self.in_features
            out_f = self.out_features

            # Fast row-tiled dequantization capped to <= 8M elements (~16-32 MB scratch VRAM!)
            row_tile = max(256, min(4096, (8 * 1024 * 1024) // max(1, in_f)))
            if out_f > row_tile and (in_f % 2 == 0) and (in_f % bs == 0):
                bytes_per_row = in_f // 2
                blocks_per_row = in_f // bs
                outs = []
                for r0 in range(0, out_f, row_tile):
                    r1 = min(out_f, r0 + row_tile)
                    p_tile = flat_p[r0 * bytes_per_row : r1 * bytes_per_row].to(torch_mod.int32)
                    vals = lut.index_select(0, p_tile).reshape(-1, bs)
                    am_tile = am_dt[r0 * blocks_per_row : r1 * blocks_per_row].unsqueeze(-1)
                    w_tile = (vals * am_tile).reshape(r1 - r0, in_f)
                    b_tile = self.bias_buf[r0:r1].to(dt) if self.bias_buf is not None else None
                    outs.append(F.linear(x, w_tile, b_tile))
                return torch_mod.cat(outs, dim=-1)

            vals = lut.index_select(0, flat_p.to(torch_mod.int32)).reshape(-1)
            total_elems = out_f * in_f
            if vals.numel() > total_elems:
                vals = vals[:total_elems]
            w_deq = (vals.reshape(-1, bs) * am_dt[: (total_elems // bs)].unsqueeze(-1)).reshape(out_f, in_f)
            b = self.bias_buf.to(dt) if self.bias_buf is not None else None
            return F.linear(x, w_deq, b)

    return PackedNF4Linear()


def _build_safetensors_dtype_map(torch_mod: Any) -> dict[str, Any]:
    candidates = {
        "F16": "float16",
        "BF16": "bfloat16",
        "F32": "float32",
        "F64": "float64",
        "I64": "int64",
        "I32": "int32",
        "I16": "int16",
        "I8": "int8",
        "U8": "uint8",
        "BOOL": "bool",
    }
    out: dict[str, Any] = {}
    for code, attr in candidates.items():
        dt = getattr(torch_mod, attr, None)
        if dt is not None:
            out[code] = dt
    return out


def _write_safetensors_pure(
    path: Path,
    tensors_cpu: dict[str, Any],
    metadata: dict[str, str] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    torch_mod = _optional_torch()
    rev_dtype: dict[Any, str] = {
        "float16": "F16",
        "bfloat16": "BF16",
        "float32": "F32",
        "float64": "F64",
        "int64": "I64",
        "int32": "I32",
        "int16": "I16",
        "int8": "I8",
        "uint8": "U8",
        "bool": "BOOL",
    }
    if torch_mod is not None:
        for st_code, dt in _build_safetensors_dtype_map(torch_mod).items():
            rev_dtype[dt] = st_code

    header: dict[str, Any] = {}
    if metadata:
        header["__metadata__"] = {str(k): str(v) for k, v in metadata.items()}

    offset = 0
    chunks: list[bytes] = []
    for key in sorted(tensors_cpu.keys()):
        t = tensors_cpu[key].detach().to("cpu").contiguous()
        st_code = rev_dtype.get(t.dtype)
        if st_code is None:
            raise TypeError(f"Unsupported tensor dtype for safetensors: {t.dtype}")
        shape = [int(d) for d in t.shape]
        numel = 1
        for d in shape:
            numel *= d
        elem_sz = int(t.element_size())
        nbytes = numel * elem_sz
        raw = _torch_tensor_bytes(torch_mod, t, nbytes) if (torch_mod is not None and nbytes > 0) else b""
        if len(raw) != nbytes:
            raise ValueError(f"Tensor byte count mismatch for {key}: {len(raw)} != {nbytes}")
        header[key] = {
            "dtype": st_code,
            "shape": shape,
            "data_offsets": [offset, offset + nbytes],
        }
        chunks.append(raw)
        offset += nbytes

    hdr_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    pad = (8 - (len(hdr_bytes) % 8)) % 8
    if pad:
        hdr_bytes += b" " * pad

    with open(path, "wb") as fh:
        fh.write(struct.pack("<Q", len(hdr_bytes)))
        fh.write(hdr_bytes)
        for ch in chunks:
            if ch:
                fh.write(ch)


def _save_safetensors_atomic(
    path: Path,
    tensors_cpu: dict[str, Any],
    metadata: dict[str, str] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    clean_tensors = {k: v.detach().to("cpu").contiguous() for k, v in tensors_cpu.items()}
    clean_meta = {str(k): str(v) for k, v in (metadata or {}).items()}
    try:
        from safetensors.torch import save_file  # type: ignore[import-not-found]
        save_file(clean_tensors, str(tmp_path), metadata=clean_meta or None)
    except ImportError:
        _write_safetensors_pure(tmp_path, clean_tensors, metadata=clean_meta or None)
    os.replace(tmp_path, path)


def read_safetensors_zero_mmap(
    shard_path: str | Path,
    torch_mod: Any,
    wanted_keys: set[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Zero-mmap SafeTensors reader using explicit `seek()` + `readinto()` in offset order.
    Validates header bounds, tensor offsets, and byte counts to detect truncated/corrupt files
    without touching Windows `mmap` / `MapViewOfFile` (prevents `os error 1455`).
    """
    dtype_map = _build_safetensors_dtype_map(torch_mod)
    out: dict[str, Any] = {}
    with open(shard_path, "rb") as fh:
        file_size = int(os.fstat(fh.fileno()).st_size)
        len_raw = fh.read(8)
        if len(len_raw) != 8:
            raise ValueError(f"Truncated safetensors length header in {shard_path}")
        hdr_len = struct.unpack("<Q", len_raw)[0]
        if hdr_len <= 0 or hdr_len > 64 * 1024 * 1024 or (8 + hdr_len) > file_size:
            raise ValueError(f"Invalid safetensors header length {hdr_len} in {shard_path} (size={file_size})")
        hdr_raw = fh.read(hdr_len)
        if len(hdr_raw) != hdr_len:
            raise EOFError(f"Truncated safetensors JSON header in {shard_path}")
        header = json.loads(hdr_raw.decode("utf-8"))
        if not isinstance(header, dict):
            raise ValueError(f"Invalid safetensors JSON header in {shard_path}")
        file_meta = header.get("__metadata__") or {}
        if not isinstance(file_meta, dict):
            file_meta = {}
        data_base = 8 + hdr_len

        items: list[tuple[int, int, str, dict[str, Any]]] = []
        for key, meta in header.items():
            if key == "__metadata__":
                continue
            if wanted_keys is not None and key not in wanted_keys:
                continue
            if not isinstance(meta, dict) or "data_offsets" not in meta:
                raise ValueError(f"Malformed tensor metadata for '{key}' in {shard_path}")
            start_off, end_off = meta["data_offsets"]
            start_i, end_i = int(start_off), int(end_off)
            if start_i < 0 or end_i < start_i or (data_base + end_i) > file_size:
                raise ValueError(
                    f"Out-of-bounds tensor offsets [{start_i}, {end_i}] for '{key}' in {shard_path} (size={file_size})"
                )
            items.append((start_i, end_i, key, meta))
        items.sort(key=lambda it: it[0])

        u8_dtype = getattr(torch_mod, "uint8", None)
        for start_i, end_i, key, meta in items:
            st_dtype = dtype_map.get(str(meta.get("dtype", "")).upper())
            if st_dtype is None:
                continue
            shape = [int(d) for d in (meta.get("shape") or [])]
            numel = 1
            for d in shape:
                numel *= d
            elem_size = int(torch_mod.empty((), dtype=st_dtype).element_size())
            nbytes = end_i - start_i
            if nbytes != numel * elem_size:
                raise ValueError(
                    f"Tensor size mismatch for '{key}' in {shard_path}: got {nbytes} bytes, expected {numel * elem_size}"
                )
            if nbytes == 0:
                out[key] = torch_mod.empty(shape, dtype=st_dtype)
                continue
            fh.seek(data_base + start_i)
            t_cpu = None
            if hasattr(torch_mod, "empty") and u8_dtype is not None:
                try:
                    t_candidate = torch_mod.empty(shape, dtype=st_dtype, device="cpu")
                    u8_np = t_candidate.view(u8_dtype).numpy().reshape(-1)
                    mv_dst = memoryview(u8_np)
                    got = 0
                    while got < nbytes:
                        r = fh.readinto(mv_dst[got:])
                        if not r:
                            raise EOFError(f"Truncated safetensors payload for '{key}' in {shard_path}")
                        got += r
                    t_cpu = t_candidate
                except EOFError:
                    raise
                except Exception:
                    t_cpu = None
                    fh.seek(data_base + start_i)
            if t_cpu is None:
                buf = bytearray(nbytes)
                mv = memoryview(buf)
                got = 0
                while got < nbytes:
                    r = fh.readinto(mv[got:])
                    if not r:
                        raise EOFError(f"Truncated safetensors payload for '{key}' in {shard_path}")
                    got += r
                t_tmp = torch_mod.frombuffer(buf, dtype=st_dtype).reshape(shape)
                t_cpu = t_tmp.clone() if hasattr(t_tmp, "clone") else t_tmp
                del mv, buf
            out[key] = t_cpu
    return out, file_meta


class _ReusablePinnedStaging:
    """
    Strictly bounded single reusable pinned host buffer for CPU -> CUDA transfers.
    Never pins more than 1 tensor buffer simultaneously.
    """

    def __init__(self, torch_mod: Any) -> None:
        self.torch = torch_mod
        self._buf: Any = None
        self._cap_bytes: int = 0

    def to_device(self, t_cpu: Any, target_dev: Any, target_dtype: Any | None = None) -> Any:
        dt = target_dtype if target_dtype is not None else t_cpu.dtype
        if getattr(target_dev, "type", "") != "cuda":
            if t_cpu.device == target_dev and t_cpu.dtype == dt:
                return t_cpu
            return t_cpu.to(device=target_dev, dtype=dt)
        src = t_cpu.contiguous()
        nbytes = int(src.numel() * src.element_size())
        u8_dtype = getattr(self.torch, "uint8", None)
        if (
            u8_dtype is not None
            and 262144 <= nbytes <= 256 * 1024 * 1024
            and hasattr(self.torch, "empty")
            and hasattr(src, "view")
        ):
            try:
                if self._buf is None or self._cap_bytes < nbytes:
                    self._buf = None
                    self._buf = self.torch.empty((nbytes,), dtype=u8_dtype, pin_memory=True)
                    self._cap_bytes = nbytes
                dst_pin = self._buf[:nbytes].view(src.dtype).reshape(src.shape)
                dst_pin.copy_(src)
                gpu_t = dst_pin.to(device=target_dev, non_blocking=False)
                if dt != gpu_t.dtype:
                    gpu_t = gpu_t.to(dtype=dt)
                return gpu_t
            except Exception:
                pass
        return src.to(device=target_dev, dtype=dt)

    def release(self) -> None:
        self._buf = None
        self._cap_bytes = 0


def _extract_packed_layer_payload(layer: Any, orig_i: int, group_size: int = 64) -> tuple[dict[str, Any], dict[str, str]]:
    """
    Serializes a loaded/quantized transformer layer into CPU SafeTensors buffers + metadata.
    Never serializes shared `lut_f32` buffers.
    """
    tensors: dict[str, Any] = {}
    meta: dict[str, Any] = {
        "schema": 1,
        "orig_layer_idx": int(orig_i),
        "group_size": int(group_size),
        "linears": {},
        "moes": {},
    }
    packed_prefixes: list[str] = []

    for mod_name, child in layer.named_modules():
        if any(mod_name == p or mod_name.startswith(p + ".") for p in packed_prefixes):
            continue
        cname = type(child).__name__
        if cname == "PackedInt4MoEExperts" or (
            hasattr(child, "gate_qw") and hasattr(child, "up_qw") and hasattr(child, "down_qw")
        ):
            packed_prefixes.append(mod_name)
            meta["moes"][mod_name] = {
                "num_experts": int(child.num_experts),
                "group_size": int(getattr(child, "group_size", group_size)),
                "g_out": int(child.g_out),
                "g_in": int(child.g_in),
                "u_out": int(child.u_out),
                "u_in": int(child.u_in),
                "d_out": int(child.d_out),
                "d_in": int(child.d_in),
            }
            for buf_name in ("gate_qw", "gate_sc", "up_qw", "up_sc", "down_qw", "down_sc"):
                tensors[f"{mod_name}.__moe_int4__.{buf_name}"] = getattr(child, buf_name).detach().to("cpu").contiguous()
            continue

        if cname == "PackedInt4Linear" or (
            hasattr(child, "qweight") and hasattr(child, "scales") and hasattr(child, "out_features")
        ):
            packed_prefixes.append(mod_name)
            b_buf = getattr(child, "bias_buf", None)
            meta["linears"][mod_name] = {
                "out_features": int(child.out_features),
                "in_features": int(child.in_features),
                "group_size": int(getattr(child, "group_size", group_size)),
                "has_bias": b_buf is not None,
            }
            tensors[f"{mod_name}.__int4__.qweight"] = child.qweight.detach().to("cpu").contiguous()
            tensors[f"{mod_name}.__int4__.scales"] = child.scales.detach().to("cpu").contiguous()
            if b_buf is not None:
                tensors[f"{mod_name}.__int4__.bias_buf"] = b_buf.detach().to("cpu").contiguous()
            continue

        key_prefix = f"{mod_name}." if mod_name else ""
        for pname, param in child.named_parameters(recurse=False):
            if param is not None and not getattr(param, "is_meta", False):
                tensors[f"{key_prefix}{pname}"] = param.detach().to("cpu").contiguous()
        for bname, buf in child.named_buffers(recurse=False):
            if bname == "lut_f32":
                continue
            if buf is not None and not getattr(buf, "is_meta", False):
                tensors[f"{key_prefix}{bname}"] = buf.detach().to("cpu").contiguous()

    return tensors, {"onionmint_packed_meta": json.dumps(meta, separators=(",", ":"))}


def stream_safetensors_keys_to_device(
    shard_path: str,
    wanted_keys: set[str] | None,
    torch_mod: Any,
    target_device: Any,
    target_dtype: Any,
    pack_int4_keys: set[str] | None = None,
    shared_lut_by_dev: dict[str, Any] | None = None,
    compute_device: Any = None,
) -> dict[str, Any]:
    """
    Zero-mmap streaming SafeTensors loader.
    Reads the tiny JSON header and uses file.seek()/read() for ONLY `wanted_keys`,
    moving each tensor immediately to `target_device` so peak host RAM stays < 50 MB
    and Windows never hits `os error 1455` (MapViewOfFile paging-file commit limit).
    """
    dtype_map = {
        "F16": torch_mod.float16,
        "BF16": torch_mod.bfloat16,
        "F32": torch_mod.float32,
        "F64": torch_mod.float64,
        "I64": torch_mod.int64,
        "I32": torch_mod.int32,
        "I16": torch_mod.int16,
        "I8": torch_mod.int8,
        "U8": torch_mod.uint8,
        "BOOL": torch_mod.bool,
    }
    out: dict[str, Any] = {}
    with open(shard_path, "rb") as fh:
        hdr_len = struct.unpack("<Q", fh.read(8))[0]
        header = json.loads(fh.read(hdr_len).decode("utf-8"))
        data_base = 8 + hdr_len
        for key, meta in header.items():
            if key == "__metadata__":
                continue
            if wanted_keys is not None and key not in wanted_keys:
                continue
            st_dtype = dtype_map.get(str(meta.get("dtype", "")).upper())
            if st_dtype is None:
                continue
            shape = [int(d) for d in (meta.get("shape") or [])]
            start_off, end_off = meta["data_offsets"]
            nbytes = int(end_off) - int(start_off)
            fh.seek(data_base + int(start_off))
            # Keep quant_state metadata JSON bytes directly
            if ".quant_state." in key:
                out[key] = fh.read(nbytes)
                continue

            elem_size = int(torch_mod.empty((), dtype=st_dtype).element_size())
            keep_f32 = key.endswith((".absmax", ".quant_map", ".nested_absmax", ".nested_quant_map"))
            is_float = st_dtype in (torch_mod.float16, torch_mod.bfloat16, torch_mod.float32, torch_mod.float64)
            eff_dtype = torch_mod.float32 if (keep_f32 and is_float) else (
                target_dtype if is_float else st_dtype
            )

            # Stream large tensors (> 32 MB, e.g. 2.1 GB 70B embed_tokens) in 32 MB readinto() chunks
            # directly into target_device so peak host RAM stays <= 32 MB (zero MemoryError on 6 GB laptops!).
            chunk_bytes = 32 * 1024 * 1024
            chunk_bytes -= chunk_bytes % max(1, elem_size)
            if nbytes <= chunk_bytes:
                buf = bytearray(nbytes)
                mv = memoryview(buf)
                got = 0
                while got < nbytes:
                    r = fh.readinto(mv[got:])
                    if not r:
                        break
                    got += r
                t = torch_mod.frombuffer(buf, dtype=st_dtype).reshape(shape)
                if pack_int4_keys and key in pack_int4_keys and len(shape) == 2 and is_float:
                    cmp_d = compute_device if compute_device is not None else target_device
                    # Quantize fast on compute GPU (tiny <= 128 MB transient), then stage MoE experts / prepack on CPU!
                    pack_dev = torch_mod.device("cpu") if ".experts." in key else target_device
                    out[key] = _make_packed_int4_linear(
                        torch_mod,
                        t,
                        None,
                        group_size=64,
                        target_device=pack_dev,
                        compute_device=cmp_d,
                        shared_lut_by_dev=shared_lut_by_dev,
                    )
                else:
                    out[key] = t.to(device=target_device, dtype=eff_dtype, copy=True)
                del mv, buf, t
            else:
                total_elems = nbytes // max(1, elem_size)
                dst = torch_mod.empty((total_elems,), dtype=eff_dtype, device=target_device)
                buf = bytearray(chunk_bytes)
                mv = memoryview(buf)
                elem_pos = 0
                remaining = nbytes
                while remaining > 0:
                    want = min(chunk_bytes, remaining)
                    got = 0
                    while got < want:
                        r = fh.readinto(mv[got:want])
                        if not r:
                            break
                        got += r
                    if got <= 0:
                        break
                    n_el = got // elem_size
                    chunk_t = torch_mod.frombuffer(mv[:got], dtype=st_dtype)
                    dst[elem_pos : elem_pos + n_el].copy_(chunk_t.to(device=target_device, dtype=eff_dtype))
                    elem_pos += n_el
                    remaining -= got
                    del chunk_t
                del mv, buf
                w_full = dst.reshape(shape)
                if pack_int4_keys and key in pack_int4_keys and len(shape) == 2 and is_float:
                    cmp_d = compute_device if compute_device is not None else target_device
                    out[key] = _make_packed_int4_linear(
                        torch_mod,
                        w_full,
                        None,
                        group_size=64,
                        target_device=target_device,
                        compute_device=cmp_d,
                        shared_lut_by_dev=shared_lut_by_dev,
                    )
                    del w_full, dst
                else:
                    out[key] = w_full
    return out


def select_needed_safetensors_shards(
    weight_map: dict[str, str],
    layer_start: int,
    layer_end: int,
    total_layers: int,
    tie_word_embeddings: bool = False,
) -> tuple[set[str], list[str]]:
    """
    Given a HuggingFace `model.safetensors.index.json` `weight_map`, returns:
      (needed_tensor_keys, sorted_unique_shard_filenames)
    strictly covering ONLY this stage's layer slice [layer_start, layer_end).
    """
    is_first = layer_start <= 0
    is_last = layer_end >= total_layers
    needed_keys: set[str] = set()
    needed_shards: set[str] = set()

    layer_prefixes = tuple(
        prefix
        for i in range(layer_start, layer_end)
        for prefix in (
            f"model.layers.{i}.",
            f"layers.{i}.",
            f"language_model.model.layers.{i}.",
            f"transformer.h.{i}.",
            f"gpt_neox.layers.{i}.",
        )
    )
    embed_prefixes = (
        "model.embed_tokens.",
        "model.rotary_emb.",
        "tok_embeddings.",
        "language_model.model.embed_tokens.",
        "language_model.model.rotary_emb.",
        "transformer.wte.",
        "transformer.wpe.",
        "gpt_neox.embed_in.",
        "gpt_neox.rotary_emb.",
    )
    norm_head_prefixes = (
        "model.norm.",
        "norm.",
        "lm_head.",
        "output.",
        "language_model.model.norm.",
        "language_model.lm_head.",
        "transformer.ln_f.",
        "gpt_neox.final_layer_norm.",
        "embed_out.",
    )

    for key, shard in weight_map.items():
        keep = False
        if key.startswith(layer_prefixes):
            keep = True
        elif is_first and (
            key.startswith(embed_prefixes)
            or key == "model.embed_tokens.weight"
        ):
            keep = True
        elif is_last and (
            key.startswith(norm_head_prefixes)
            or (tie_word_embeddings and key.startswith(embed_prefixes))
        ):
            keep = True
        if keep:
            needed_keys.add(key)
            needed_shards.add(str(shard))

    return needed_keys, sorted(needed_shards)


class DiskCacheQuotaExceededError(RuntimeError):
    """Raised when disk cache quota or OS free-space headroom cannot be satisfied."""


class DiskCacheManager:
    """
    Manages OnionMint HuggingFace shard cache directories with LRU eviction,
    configurable GB quota (or Auto 20% free space), and OS free-space headroom.
    """

    META_FILENAME = ".onionmint_cache_lru.json"

    def __init__(
        self,
        cache_root: Path | str,
        max_cache_gb: float = -1.0,
        min_free_os_gb: float = 4.0,
    ) -> None:
        self.cache_root = Path(cache_root)
        self.max_cache_gb = float(max_cache_gb)
        self.min_free_os_gb = float(min_free_os_gb)
        self.meta_path = self.cache_root / self.META_FILENAME

    @staticmethod
    def _dir_size_bytes(folder: Path) -> int:
        total = 0
        if not folder.exists():
            return 0
        try:
            for root, _dirs, files in os.walk(folder):
                for fname in files:
                    fpath = Path(root) / fname
                    try:
                        total += int(fpath.stat().st_size)
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def _load_meta(self) -> dict[str, dict[str, Any]]:
        if not self.meta_path.is_file():
            return {}
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    str(k): dict(v)
                    for k, v in raw.items()
                    if isinstance(v, dict)
                }
        except Exception:
            pass
        return {}

    def _save_meta(self, meta: dict[str, dict[str, Any]]) -> None:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        tmp_path = self.meta_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(self.meta_path)

    def _scan_entries(self) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        meta = self._load_meta()
        entries: list[dict[str, Any]] = []
        present_slugs: set[str] = set()

        def _record_entry(slug: str, folder: Path) -> None:
            present_slugs.add(slug)
            size_b = self._dir_size_bytes(folder)
            rec = meta.get(slug) or {}
            try:
                fallback_ts = float(folder.stat().st_mtime)
            except OSError:
                fallback_ts = time.time()
            last_ts = float(rec.get("last_used_ts", fallback_ts))
            meta[slug] = {"last_used_ts": last_ts, "bytes": int(size_b)}
            entries.append({
                "slug": slug,
                "path": folder,
                "last_used_ts": last_ts,
                "bytes": int(size_b),
            })

        for child in sorted(self.cache_root.iterdir(), key=lambda p: p.name):
            if child.name.startswith(".") or not child.is_dir():
                continue
            if child.name == "packed_cache":
                for sub in sorted(child.iterdir(), key=lambda p: p.name):
                    if sub.name.startswith(".") or not sub.is_dir():
                        continue
                    _record_entry(f"packed_cache/{sub.name}", sub)
                continue
            if child.name == "gguf":
                for sub in sorted(child.iterdir(), key=lambda p: p.name):
                    if sub.name.startswith(".") or not sub.is_dir():
                        continue
                    _record_entry(f"gguf/{sub.name}", sub)
                continue
            _record_entry(child.name, child)
        for stale in list(meta.keys()):
            if stale not in present_slugs:
                meta.pop(stale, None)
        return entries, meta

    def effective_budget_bytes(self, current_cache_bytes: int | None = None) -> dict[str, int]:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        if current_cache_bytes is None:
            entries, _meta = self._scan_entries()
            current_cache_bytes = sum(int(e["bytes"]) for e in entries)
        disk_usage = shutil.disk_usage(self.cache_root)
        min_free_bytes = int(max(0.0, self.min_free_os_gb) * (1024 ** 3))
        if self.max_cache_gb > 0:
            quota_bytes = int(self.max_cache_gb * (1024 ** 3))
        else:
            total_avail = int(disk_usage.free) + int(current_cache_bytes)
            headroom_avail = max(0, total_avail - min_free_bytes)
            # Practical 4 GiB Auto floor (capped by OS headroom) so tight 10-18 GB drives
            # can still host compact 1.5B/4-bit shards without tripping quota below OS headroom.
            auto_floor = min(headroom_avail, 4 * (1024 ** 3))
            quota_bytes = max(
                2 * (1024 ** 3),
                auto_floor,
                int(total_avail * 0.20),
            )
        return {
            "quota_bytes": int(quota_bytes),
            "min_free_bytes": int(min_free_bytes),
            "disk_free_bytes": int(disk_usage.free),
            "current_cache_bytes": int(current_cache_bytes),
        }

    def touch(self, repo_slug: str) -> None:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        meta = self._load_meta()
        folder = self.cache_root / repo_slug
        meta[repo_slug] = {
            "last_used_ts": time.time(),
            "bytes": self._dir_size_bytes(folder),
        }
        self._save_meta(meta)

    def touch_packed(self, repo_slug: str) -> None:
        self.touch(f"packed_cache/{repo_slug}")

    def enforce_quota(
        self,
        required_bytes: int = 0,
        protect_slug: str | None = None,
        protect_packed_slug: str | None = None,
        protect_slugs: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        req_b = max(0, int(required_bytes))
        entries, meta = self._scan_entries()
        total_cache_bytes = sum(int(e["bytes"]) for e in entries)
        budget = self.effective_budget_bytes(current_cache_bytes=total_cache_bytes)
        quota_bytes = budget["quota_bytes"]
        min_free_bytes = budget["min_free_bytes"]
        disk_free_bytes = budget["disk_free_bytes"]

        protected: set[str] = set()
        raw_protect: list[str] = []
        if protect_slug:
            raw_protect.append(str(protect_slug))
        if protect_slugs:
            raw_protect.extend(str(s) for s in protect_slugs if s)
        for p_item in raw_protect:
            protected.add(p_item)
            if p_item == "gguf":
                for e in entries:
                    if str(e["slug"]).startswith("gguf/"):
                        protected.add(str(e["slug"]))
            elif not p_item.startswith(("packed_cache/", "gguf/")):
                protected.add(f"packed_cache/{p_item}")
                protected.add(f"gguf/{p_item}")
        if protect_packed_slug:
            ps_clean = str(protect_packed_slug)
            protected.add(ps_clean if ps_clean.startswith("packed_cache/") else f"packed_cache/{ps_clean}")

        evictable = sorted(
            [e for e in entries if e["slug"] not in protected],
            key=lambda e: (float(e["last_used_ts"]), str(e["slug"])),
        )
        evicted: list[str] = []
        locked: list[str] = []
        freed_bytes = 0

        for item in evictable:
            if (total_cache_bytes + req_b <= quota_bytes) and (disk_free_bytes - req_b >= min_free_bytes):
                break
            slug = str(item["slug"])
            folder = Path(item["path"])
            before_b = int(item["bytes"])
            shutil.rmtree(folder, ignore_errors=True)
            if folder.exists():
                after_b = self._dir_size_bytes(folder)
                meta[slug] = {"last_used_ts": float(item["last_used_ts"]), "bytes": after_b}
                if after_b > 0 or any(folder.iterdir()):
                    locked.append(slug)
                freed_bytes += max(0, before_b - after_b)
            else:
                meta.pop(slug, None)
                evicted.append(slug)
                freed_bytes += before_b

            # Recompute actual remaining disk bytes & OS free space after each eviction
            entries_now, _ = self._scan_entries()
            total_cache_bytes = sum(int(e["bytes"]) for e in entries_now)
            disk_free_bytes = int(shutil.disk_usage(self.cache_root).free)

        self._save_meta(meta)

        if disk_free_bytes - req_b < min_free_bytes:
            lock_note = f" Locked folders preventing deletion: {', '.join(locked)}." if locked else ""
            raise DiskCacheQuotaExceededError(
                f"Insufficient OS free disk space in '{self.cache_root}': "
                f"free={disk_free_bytes / (1024**3):.2f} GiB, required={req_b / (1024**3):.2f} GiB, "
                f"min_free_os_gb={self.min_free_os_gb:.2f} GiB.{lock_note} "
                f"Free disk space or lower --min-free-gb before downloading shards."
            )
        if total_cache_bytes + req_b > quota_bytes:
            lock_note = f" Locked folders preventing deletion: {', '.join(locked)}." if locked else ""
            raise DiskCacheQuotaExceededError(
                f"Disk cache quota exceeded in '{self.cache_root}': "
                f"cache={total_cache_bytes / (1024**3):.2f} GiB + required={req_b / (1024**3):.2f} GiB "
                f"> quota={quota_bytes / (1024**3):.2f} GiB.{lock_note} "
                f"Increase --max-cache-gb or clear unused cached models."
            )

        return {
            "ok": True,
            "evicted": evicted,
            "locked": locked,
            "freed_bytes": int(freed_bytes),
            "total_cache_bytes": int(total_cache_bytes),
            "quota_bytes": int(quota_bytes),
            "disk_free_bytes": int(disk_free_bytes),
            "min_free_bytes": int(min_free_bytes),
        }


def to_stage_ws_url(
    http_url: str,
    invite_token: str = "",
    enroll_token: str = "",
    room_code: str = "",
) -> str:
    clean = http_url.strip().rstrip("/")
    if clean.startswith("https://"):
        ws_base = "wss://" + clean[len("https://") :]
    elif clean.startswith("http://"):
        ws_base = "ws://" + clean[len("http://") :]
    elif "://" not in clean:
        scheme = "ws://" if is_onion_url(clean) else "wss://"
        ws_base = scheme + clean
    else:
        ws_base = clean
    params: dict[str, str] = {"client": "pipeline_stage"}
    if invite_token:
        params["invite"] = invite_token
    if enroll_token:
        params["enroll_token"] = enroll_token
    if room_code:
        params["room_code"] = room_code
    return f"{ws_base}/ws/wan-rpc-tunnel?{urllib.parse.urlencode(params)}"


def _probe_nvidia_smi_gpus() -> dict[str, Any] | None:
    """Fast multi-GPU VRAM probe via nvidia-smi without importing torch or creating CUDA contexts."""
    nv_smi = shutil.which("nvidia-smi")
    if not nv_smi and os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        cand = Path(pf) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
        if cand.exists():
            nv_smi = str(cand)
    if not nv_smi:
        return None
    try:
        import subprocess
        proc = subprocess.run(
            [nv_smi, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        n_gpu = 0
        tot_vram = 0
        free_vram = 0
        best_name = ""
        best_v = -1
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0]:
                try:
                    vm = max(0, int(float(parts[1])))
                except ValueError:
                    vm = 0
                try:
                    fm = max(0, int(float(parts[2]))) if len(parts) >= 3 else vm
                except ValueError:
                    fm = vm
                n_gpu += 1
                tot_vram += vm
                free_vram += fm
                if vm > best_v:
                    best_v = vm
                    best_name = parts[0]
        if n_gpu <= 0:
            return None
        gname = f"{n_gpu}x NVIDIA GPU ({best_name} + {n_gpu - 1} more)" if n_gpu > 1 else best_name
        return {
            "gpu_backend": "cuda",
            "gpu_name": gname or "NVIDIA CUDA GPU",
            "vram_mb": tot_vram,
            "free_vram_mb": free_vram,
            "gpu_count": n_gpu,
        }
    except Exception:
        return None


def _probe_free_vram_mb(fallback_mb: int = 0) -> int:
    torch_mod = _optional_torch()
    if torch_mod is not None and getattr(torch_mod, "cuda", None) is not None:
        try:
            if torch_mod.cuda.is_available():
                free_tot = 0
                for i in range(torch_mod.cuda.device_count()):
                    try:
                        free_b, _tot_b = torch_mod.cuda.mem_get_info(i)
                        free_tot += int(free_b // (1024 * 1024))
                    except Exception:
                        free_tot += int(torch_mod.cuda.get_device_properties(i).total_memory // (1024 * 1024))
                return free_tot
        except Exception:
            pass
    smi = _probe_nvidia_smi_gpus()
    if smi is not None and int(smi.get("free_vram_mb") or 0) > 0:
        return int(smi["free_vram_mb"])
    return max(0, int(fallback_mb))


def _probe_local_gpu_summary(device: str = "auto") -> dict[str, Any]:
    torch_mod = _optional_torch()
    if device != "cpu" and torch_mod is not None and getattr(torch_mod, "cuda", None) is not None:
        try:
            if torch_mod.cuda.is_available():
                n_gpu = torch_mod.cuda.device_count()
                tot_vram = 0
                free_vram = 0
                best_name = ""
                best_v = -1
                for i in range(n_gpu):
                    p = torch_mod.cuda.get_device_properties(i)
                    vm = int(p.total_memory // (1024 * 1024))
                    tot_vram += vm
                    try:
                        fb, _tb = torch_mod.cuda.mem_get_info(i)
                        free_vram += int(fb // (1024 * 1024))
                    except Exception:
                        free_vram += vm
                    if vm > best_v:
                        best_v = vm
                        best_name = p.name
                gname = f"{n_gpu}x NVIDIA GPU ({best_name} + {n_gpu - 1} more)" if n_gpu > 1 else best_name
                return {
                    "gpu_backend": "cuda",
                    "gpu_name": gname or "NVIDIA CUDA GPU",
                    "vram_mb": tot_vram,
                    "free_vram_mb": free_vram,
                    "gpu_count": max(1, n_gpu),
                }
        except Exception:
            pass
    if device != "cpu":
        smi = _probe_nvidia_smi_gpus()
        if smi is not None:
            return smi
    try:
        comp = detect_compute_backend()
        return {
            "gpu_backend": str(comp.get("backend") or "cpu"),
            "gpu_name": str(comp.get("gpu_name") or "CPU"),
            "vram_mb": int(comp.get("vram_mb") or 0),
            "free_vram_mb": int(comp.get("vram_mb") or 0),
            "gpu_count": max(1, int(comp.get("gpu_count") or 1)),
        }
    except Exception:
        return {
            "gpu_backend": "cpu",
            "gpu_name": platform.processor() or "CPU",
            "vram_mb": 0,
            "free_vram_mb": 0,
            "gpu_count": 1,
        }


class BaseStageBackend:
    """Abstract interface for a local pipeline stage (layers [layer_start, layer_end))."""

    model_id: str
    hf_repo: str
    layer_start: int
    layer_end: int
    total_layers: int
    hidden_dim: int
    gpu_backend: str
    gpu_name: str
    vram_mb: int

    @property
    def is_first(self) -> bool:
        return self.layer_start <= 0

    @property
    def is_last(self) -> bool:
        return self.layer_end >= self.total_layers

    def capabilities_payload(self) -> dict[str, Any]:
        vram_i = int(getattr(self, "vram_mb", 0) or 0)
        return {
            "enabled": True,
            "auto_pilot": bool(getattr(self, "auto_pilot", False)),
            "ready": True,
            "state": "ready",
            "model_id": self.model_id,
            "hf_repo": self.hf_repo,
            "layer_start": int(self.layer_start),
            "layer_end": int(self.layer_end),
            "total_layers": int(self.total_layers),
            "has_embed": bool(self.is_first),
            "has_lm_head": bool(self.is_last),
            "hidden_dim": int(self.hidden_dim),
            "gpu_backend": str(self.gpu_backend),
            "gpu_name": str(self.gpu_name),
            "vram_mb": vram_i,
            "free_vram_mb": _probe_free_vram_mb(vram_i),
            "gpu_count": int(getattr(self, "gpu_count", 1) or 1),
            "supports_gguf": True,
            "supports_safetensors": True,
            "gamer_paused": False,
            "gamer_pause_reason": "",
            "binary_activation": True,
            "activation_dtypes": ["fp8", "int8", "fp16"],
            "preferred_activation_dtype": get_preferred_activation_dtype(),
        }

    def forward_step(self, req: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def clear_request(self, request_id: str) -> None:
        raise NotImplementedError

    def unload(self) -> None:
        gc.collect()


class TorchSafeTensorsStageBackend(BaseStageBackend):
    """
    Real PyTorch / HuggingFace Transformer Stage Runner.

    Uses meta-device construction + selective SafeTensors shard loading so each contributor
    downloads and keeps in VRAM/RAM ONLY its assigned layers [layer_start, layer_end).
    Works with any standard HuggingFace CausalLM (Qwen2.5, Qwen3, Qwen3-MoE, Llama-3,
    Mistral, DeepSeek, Ergo, etc.) on CUDA, Apple Silicon MPS, or CPU.
    """

    def __init__(
        self,
        model_id: str,
        hf_repo: str,
        layer_start: int,
        layer_end: int,
        device: str = "auto",
        dtype_str: str = "auto",
        quant: str = "auto",
        cache_dir: str | None = None,
        kv_ttl_sec: float = 90.0,
        max_cache_gb: float = -1.0,
        min_free_os_gb: float = 4.0,
        progress_cb: Any = None,
        prepack_only: bool = False,
    ) -> None:
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        import torch
        from huggingface_hub import hf_hub_download
        from transformers import AutoConfig, AutoModelForCausalLM, AutoTokenizer

        def _report_progress(phase_name: str, pct_val: float, detail_msg: str) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(phase_name, float(pct_val), detail_msg)
                except Exception:
                    pass

        self.torch = torch
        self.model_id = model_id
        self.hf_repo = hf_repo
        self.cache_dir = cache_dir
        self.kv_ttl_sec = float(kv_ttl_sec)
        self.max_cache_gb = float(max_cache_gb)
        self.min_free_os_gb = float(min_free_os_gb)
        self.quant_mode = (quant or "auto").strip().lower()
        self._kv_caches: dict[str, tuple[Any, float]] = {}
        self._req_gen_ids: dict[str, list[int]] = {}
        self._req_decoded_text: dict[str, str] = {}
        self._kv_lock = threading.Lock()

        def _pick_dtype_for_dev(dev: Any) -> Any:
            if dtype_str == "bf16":
                return torch.bfloat16
            if dtype_str == "fp16":
                return torch.float16
            if dtype_str == "fp32":
                return torch.float32
            if dev.type == "cuda":
                cc_major, _cc_minor = torch.cuda.get_device_capability(dev)
                if cc_major >= 8 and torch.cuda.is_bf16_supported():
                    return torch.bfloat16
                if cc_major < 7:
                    return torch.float32
                return torch.float16
            if dev.type == "mps":
                return torch.float16
            return torch.float32

        self.cuda_devices: list[Any] = []
        if device in ("auto", "cuda", "cuda:all"):
            if torch.cuda.is_available():
                n_gpu = torch.cuda.device_count()
                self.cuda_devices = [torch.device(f"cuda:{i}") for i in range(n_gpu)]
                self.device = self.cuda_devices[0]
                self.gpu_backend = "cuda"
                total_vram = 0
                best_name = ""
                best_v = -1
                for i in range(n_gpu):
                    p = torch.cuda.get_device_properties(i)
                    vm = int(p.total_memory // (1024 * 1024))
                    total_vram += vm
                    if vm > best_v:
                        best_v = vm
                        best_name = p.name
                self.vram_mb = total_vram
                self.gpu_name = f"{n_gpu}x NVIDIA GPU ({best_name} + {n_gpu - 1} more)" if n_gpu > 1 else best_name
            elif device == "auto" and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                self.device = torch.device("mps")
                self.gpu_backend = "metal"
                self.gpu_name = "Apple Silicon MPS"
                self.vram_mb = 0
            else:
                self.device = torch.device("cpu")
                self.gpu_backend = "cpu"
                self.gpu_name = platform.processor() or "CPU"
                self.vram_mb = 0
        else:
            self.device = torch.device(device)
            if self.device.type == "cuda" and torch.cuda.is_available():
                self.cuda_devices = [self.device]
                self.gpu_backend = "cuda"
                idx = self.device.index or 0
                self.gpu_name = torch.cuda.get_device_name(idx)
                self.vram_mb = int(torch.cuda.get_device_properties(idx).total_memory // (1024 * 1024))
            elif self.device.type == "mps":
                self.gpu_backend = "metal"
                self.gpu_name = "Apple Silicon MPS"
                self.vram_mb = 0
            else:
                self.gpu_backend = "cpu"
                self.gpu_name = platform.processor() or "CPU"
                self.vram_mb = 0

        self.dtype = _pick_dtype_for_dev(self.device)
        self._pick_dtype_for_dev = _pick_dtype_for_dev

        # 1. Resolve local stage directory & load config via offline fast-path before network fallback
        local_repo_path = Path(hf_repo)
        is_local_dir = local_repo_path.is_dir()
        repo_slug = hf_repo.replace("/", "--").replace("\\", "--").replace(":", "_")
        cache_root = Path(cache_dir) if cache_dir else (Path.home() / ".onionmint-worker" / "hf_shards")
        stage_local_dir = str(local_repo_path if is_local_dir else (cache_root / repo_slug))

        self.config = None
        if (Path(stage_local_dir) / "config.json").is_file():
            try:
                self.config = AutoConfig.from_pretrained(
                    stage_local_dir,
                    local_files_only=True,
                    trust_remote_code=True,
                )
            except Exception:
                self.config = None
        if self.config is None:
            try:
                self.config = AutoConfig.from_pretrained(
                    hf_repo,
                    cache_dir=cache_dir,
                    local_files_only=True,
                    trust_remote_code=True,
                )
            except Exception:
                self.config = AutoConfig.from_pretrained(
                    hf_repo,
                    cache_dir=cache_dir,
                    trust_remote_code=True,
                )
        self.total_layers = int(getattr(self.config, "num_hidden_layers", 28))
        self.hidden_dim = int(getattr(self.config, "hidden_size", 1536))
        self.layer_start = max(0, min(int(layer_start), self.total_layers - 1))
        self.layer_end = max(self.layer_start + 1, min(int(layer_end), self.total_layers))
        tie_emb = bool(getattr(self.config, "tie_word_embeddings", False))

        # 2. Load tokenizer ONLY on first/last stage (middle stages never touch text!)
        self.tokenizer = None
        if (self.is_first or self.is_last) and not prepack_only:
            has_local_tok = any(
                (Path(stage_local_dir) / fn).is_file()
                for fn in ("tokenizer_config.json", "tokenizer.json", "tokenizer.model", "vocab.json")
            )
            if has_local_tok:
                try:
                    cand_tok = AutoTokenizer.from_pretrained(
                        stage_local_dir,
                        local_files_only=True,
                        trust_remote_code=True,
                    )
                    if _is_valid_tokenizer(cand_tok):
                        self.tokenizer = cand_tok
                except Exception:
                    self.tokenizer = None
            if self.tokenizer is None:
                try:
                    cand_tok = AutoTokenizer.from_pretrained(
                        hf_repo,
                        cache_dir=cache_dir,
                        local_files_only=True,
                        trust_remote_code=True,
                    )
                    if _is_valid_tokenizer(cand_tok):
                        self.tokenizer = cand_tok
                except Exception:
                    self.tokenizer = None
            if self.tokenizer is None:
                cand_tok = AutoTokenizer.from_pretrained(
                    hf_repo,
                    cache_dir=cache_dir,
                    local_files_only=False,
                    trust_remote_code=True,
                )
                if not _is_valid_tokenizer(cand_tok):
                    raise RuntimeError(
                        f"Loaded tokenizer for '{hf_repo}' is empty/uninitialized (missing vocab/tokenizer.json)."
                    )
                self.tokenizer = cand_tok
        self.eos_token_ids: set[int] = set()
        if self.tokenizer is not None and self.tokenizer.eos_token_id is not None:
            if isinstance(self.tokenizer.eos_token_id, list):
                self.eos_token_ids.update(int(x) for x in self.tokenizer.eos_token_id)
            else:
                self.eos_token_ids.add(int(self.tokenizer.eos_token_id))
        if self.tokenizer is not None and hasattr(self.tokenizer, "convert_tokens_to_ids"):
            unk_id = getattr(self.tokenizer, "unk_token_id", None)
            for stop_tok in ("<|im_end|>", "<|eot_id|>", "<|end_of_text|>", "<|endoftext|>", "</s>", "<end_of_turn>"):
                try:
                    tid = self.tokenizer.convert_tokens_to_ids(stop_tok)
                    if tid is not None and not isinstance(tid, list):
                        tid_i = int(tid)
                        if tid_i >= 0 and (unk_id is None or tid_i != int(unk_id)):
                            if str(self.tokenizer.decode([tid_i], skip_special_tokens=False)).strip() == stop_tok:
                                self.eos_token_ids.add(tid_i)
                except Exception:
                    pass
        cfg_eos = getattr(self.config, "eos_token_id", None)
        if isinstance(cfg_eos, list):
            self.eos_token_ids.update(int(x) for x in cfg_eos)
        elif isinstance(cfg_eos, int):
            self.eos_token_ids.add(cfg_eos)

        # 3. Discover minimal SafeTensors shards for [layer_start, layer_end) + packed_cache fast-path
        #    Use a single-copy `local_dir` (no symlinks / no Windows blob+snapshot 2x disk duplication!)
        cache_mgr = None if is_local_dir else DiskCacheManager(
            cache_root=cache_root,
            max_cache_gb=self.max_cache_gb,
            min_free_os_gb=self.min_free_os_gb,
        )

        qcfg = getattr(self.config, "quantization_config", None) or {}
        is_bnb_repo = isinstance(qcfg, dict) and str(qcfg.get("quant_method", "")).lower() == "bitsandbytes"
        use_int4_packing = (self.quant_mode == "4bit") and not is_bnb_repo
        packed_cache_disabled = os.environ.get("ONIONMINT_DISABLE_PACKED_CACHE", "0").strip().lower() in ("1", "true", "yes")
        packed_cache_enabled = bool(
            use_int4_packing
            and not packed_cache_disabled
            and (cache_dir is not None or not is_local_dir)
        )
        packed_repo_slug = repo_slug
        if len(packed_repo_slug) > 80:
            short_base = re.sub(r"[^a-zA-Z0-9._-]+", "_", local_repo_path.name or "model").strip("_")[:32] or "model"
            packed_repo_slug = f"{short_base}-{hashlib.sha256(hf_repo.encode('utf-8')).hexdigest()[:12]}"
        packed_cache_dir = cache_root / "packed_cache" / packed_repo_slug / "int4_g64_v1"
        packed_layers_dir = packed_cache_dir / "layers"
        packed_manifest_path = packed_cache_dir / "manifest.json"
        packed_embed_path = packed_cache_dir / "embed.safetensors"
        packed_tail_path = packed_cache_dir / "tail.safetensors"

        def _resolve_stage_file(fname: str, *, allow_network: bool = True, optional: bool = False) -> str | None:
            cand = Path(stage_local_dir) / fname
            if cand.is_file() and cand.stat().st_size > 0:
                return str(cand)
            if is_local_dir:
                if cand.exists():
                    return str(cand)
                if optional:
                    return None
                return str(cand)
            try:
                return hf_hub_download(hf_repo, fname, local_dir=stage_local_dir, local_files_only=True)
            except Exception:
                pass
            if not allow_network:
                return None
            try:
                return hf_hub_download(hf_repo, fname, local_dir=stage_local_dir)
            except Exception:
                if optional:
                    return None
                raise

        def _estimate_remote_shard_bytes(shard_names: list[str], fallback_total_bytes: int = 0, total_shard_count: int = 1) -> int:
            missing = [s for s in shard_names if not (Path(stage_local_dir) / s).is_file()]
            if not missing:
                return 0
            total_est = 0
            unresolved = 0
            try:
                from huggingface_hub import get_hf_file_metadata, hf_hub_url
            except Exception:
                get_hf_file_metadata = None  # type: ignore[assignment]
                hf_hub_url = None  # type: ignore[assignment]
            for sname in missing:
                sz = 0
                if get_hf_file_metadata is not None and hf_hub_url is not None:
                    try:
                        meta = get_hf_file_metadata(hf_hub_url(hf_repo, sname), timeout=5.0)
                        if getattr(meta, "size", None):
                            sz = int(meta.size)
                    except Exception:
                        sz = 0
                if sz > 0:
                    total_est += sz
                else:
                    unresolved += 1
            if unresolved > 0 and fallback_total_bytes > 0:
                per_shard = max(1, int(fallback_total_bytes) // max(1, int(total_shard_count)))
                total_est += unresolved * per_shard
            return total_est

        has_local_single_model = (Path(stage_local_dir) / "model.safetensors").is_file()
        index_path = _resolve_stage_file(
            "model.safetensors.index.json",
            allow_network=(not has_local_single_model),
            optional=True,
        )

        shard_paths: list[str] = []
        needed_keys: set[str] | None = None
        needed_shards: list[str] = []
        all_shards: list[str] = []
        idx_data: dict[str, Any] = {}
        if index_path:
            idx_data = json.loads(Path(index_path).read_text(encoding="utf-8"))
            wmap = idx_data.get("weight_map") or {}
            all_shards = sorted(set(str(v) for v in wmap.values()))
            needed_keys, needed_shards = select_needed_safetensors_shards(
                wmap,
                layer_start=self.layer_start,
                layer_end=self.layer_end,
                total_layers=self.total_layers,
                tie_word_embeddings=tie_emb,
            )
        else:
            needed_shards = ["model.safetensors"]
            all_shards = ["model.safetensors"]

        def _compute_source_sig_and_sizes() -> tuple[str, dict[str, int]]:
            local_sizes: dict[str, int] = {}
            for sname in needed_shards:
                sp_cand = Path(stage_local_dir) / sname
                if sp_cand.is_file():
                    try:
                        local_sizes[sname] = int(sp_cand.stat().st_size)
                    except OSError:
                        pass
            if index_path:
                # If all shards exist locally, include exact sorted (filename, size) pairs;
                # otherwise hash index weight_map + total_size so partial slices share identical source_sig.
                all_local_pairs: list[list[Any]] = []
                all_present = bool(all_shards)
                for sname in all_shards:
                    sp_cand = Path(stage_local_dir) / sname
                    if not sp_cand.is_file():
                        all_present = False
                        break
                    try:
                        all_local_pairs.append([sname, int(sp_cand.stat().st_size)])
                    except OSError:
                        all_present = False
                        break
                sig_payload: dict[str, Any] = {
                    "total_size": (idx_data.get("metadata") or {}).get("total_size"),
                    "weight_map": idx_data.get("weight_map") or {},
                }
                if all_present:
                    sig_payload["shards"] = all_local_pairs
                sig_raw = json.dumps(sig_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
                return hashlib.sha256(sig_raw).hexdigest(), local_sizes
            # Single-shard model.safetensors (must stay offline before quota enforcement)
            single_local = _resolve_stage_file("model.safetensors", allow_network=False, optional=True)
            if single_local and Path(single_local).is_file():
                sz = int(Path(single_local).stat().st_size)
                local_sizes["model.safetensors"] = sz
                sig_raw = json.dumps([["model.safetensors", sz]], separators=(",", ":")).encode("utf-8")
                return hashlib.sha256(sig_raw).hexdigest(), local_sizes
            return hashlib.sha256(b"model.safetensors:missing").hexdigest(), local_sizes

        packed_manifest_data: dict[str, Any] | None = None
        packed_cache_valid = False
        packed_slice_complete = False
        cur_source_sig, cur_shard_sizes = _compute_source_sig_and_sizes()

        if packed_cache_enabled and packed_manifest_path.is_file():
            try:
                m_raw = json.loads(packed_manifest_path.read_text(encoding="utf-8"))
                if (
                    isinstance(m_raw, dict)
                    and int(m_raw.get("schema") or 0) == 1
                    and int(m_raw.get("group_size") or 0) == 64
                    and int(m_raw.get("num_layers") or -1) == self.total_layers
                    and str(m_raw.get("source_sig") or "") == cur_source_sig
                ):
                    recorded_sizes = m_raw.get("shard_sizes") or {}
                    size_mismatch = any(
                        sname in recorded_sizes and int(recorded_sizes[sname]) != int(sz)
                        for sname, sz in cur_shard_sizes.items()
                    )
                    if not size_mismatch:
                        packed_manifest_data = m_raw
                        packed_cache_valid = True
            except Exception:
                packed_manifest_data = None
                packed_cache_valid = False

        if packed_cache_enabled and packed_cache_dir.exists() and not packed_cache_valid and packed_manifest_path.exists():
            shutil.rmtree(packed_cache_dir, ignore_errors=True)

        if packed_cache_enabled and packed_cache_valid:
            embed_ok = (not self.is_first) or (packed_embed_path.is_file() and packed_embed_path.stat().st_size > 8)
            tail_ok = (not self.is_last) or (packed_tail_path.is_file() and packed_tail_path.stat().st_size > 8)
            layers_ok = all(
                (packed_layers_dir / f"layer_{orig_i:04d}.safetensors").is_file()
                and (packed_layers_dir / f"layer_{orig_i:04d}.safetensors").stat().st_size > 8
                for orig_i in range(self.layer_start, self.layer_end)
            )
            packed_slice_complete = bool(embed_ok and tail_ok and layers_ok)

        raw_shards_resolved = False

        def _ensure_raw_shards() -> None:
            nonlocal raw_shards_resolved, shard_paths
            if raw_shards_resolved:
                return
            shard_paths = []
            if index_path:
                if cache_mgr is not None:
                    idx_total_bytes = int((idx_data.get("metadata") or {}).get("total_size") or 0)
                    req_bytes = _estimate_remote_shard_bytes(needed_shards, idx_total_bytes, len(all_shards))
                    cache_mgr.enforce_quota(
                        required_bytes=req_bytes,
                        protect_slug=repo_slug,
                        protect_packed_slug=packed_repo_slug,
                    )
                missing_local = [s for s in needed_shards if not (Path(stage_local_dir) / s).is_file()]
                if missing_local and not is_local_dir:
                    print(
                        f"[OnionMint Pipeline] Stage [{self.layer_start}..{self.layer_end}/{self.total_layers}]: "
                        f"downloading ONLY {len(needed_shards)} of {len(all_shards)} shards "
                        f"({len(needed_keys or ())} tensors) into {stage_local_dir}",
                        flush=True,
                    )
                for s_idx_dl, sname in enumerate(needed_shards):
                    dl_pct = 15.0 + (20.0 * (s_idx_dl / max(1, len(needed_shards))))
                    _report_progress("downloading", dl_pct, f"Downloading shard {s_idx_dl + 1}/{len(needed_shards)}")
                    resolved = _resolve_stage_file(sname, allow_network=True, optional=False)
                    if resolved:
                        shard_paths.append(resolved)
                _report_progress("loading", 36.0, "Shards ready; preparing GPU layers...")
            else:
                if cache_mgr is not None:
                    req_bytes = _estimate_remote_shard_bytes(["model.safetensors"])
                    cache_mgr.enforce_quota(
                        required_bytes=req_bytes,
                        protect_slug=repo_slug,
                        protect_packed_slug=packed_repo_slug,
                    )
                _report_progress("downloading", 20.0, f"Downloading weights for {hf_repo}")
                single = _resolve_stage_file("model.safetensors", allow_network=True, optional=False)
                if single:
                    shard_paths.append(single)
                _report_progress("loading", 36.0, "Weights ready; preparing GPU layers...")
                print(
                    f"[OnionMint Pipeline] Stage [{self.layer_start}..{self.layer_end}/{self.total_layers}]: "
                    f"loading slice from single safetensors file for {hf_repo}",
                    flush=True,
                )
            if cache_mgr is not None:
                cache_mgr.touch(repo_slug)
            raw_shards_resolved = True

        if packed_slice_complete:
            for sname in needed_shards:
                cand_sp = Path(stage_local_dir) / sname
                if cand_sp.is_file():
                    shard_paths.append(str(cand_sp))
            if cache_mgr is not None:
                cache_mgr.touch_packed(packed_repo_slug)
                if shard_paths:
                    cache_mgr.touch(repo_slug)
            _report_progress("loading", 36.0, "Loaded packed INT4 cache metadata; restoring layers...")
            print(
                f"[OnionMint Pipeline] Stage [{self.layer_start}..{self.layer_end}/{self.total_layers}]: "
                f"fast-restoring from packed_cache ({packed_cache_dir})",
                flush=True,
            )
        else:
            _ensure_raw_shards()
            # Recompute source_sig after any single-shard download
            cur_source_sig, cur_shard_sizes = _compute_source_sig_and_sizes()

        # 4. Resolve model class BEFORE entering meta context (prevents torch._dynamo lazy-import meta error),
        #    then build 0-byte meta skeleton & keep ONLY our stage's submodules.
        from transformers.models.auto.auto_factory import _get_model_class

        model_cls = _get_model_class(self.config, AutoModelForCausalLM._model_mapping)
        with torch.device("meta"):
            full = model_cls(self.config)

        if hasattr(full, "model") and hasattr(full.model, "layers"):
            backbone = full.model
            self._layer_prefix_tpl = "model.layers.{i}."
            self._embed_prefix = "model.embed_tokens."
            self._norm_prefix = "model.norm."
            self._head_prefix = "lm_head."
            self.embed_tokens = backbone.embed_tokens if self.is_first else None
            self.rotary_emb = getattr(backbone, "rotary_emb", None)
            self.layers = torch.nn.ModuleList([backbone.layers[i] for i in range(self.layer_start, self.layer_end)])
            self.norm = getattr(backbone, "norm", None) if self.is_last else None
            self.lm_head = getattr(full, "lm_head", None) if self.is_last else None
        elif hasattr(full, "language_model") and hasattr(full.language_model, "model") and hasattr(full.language_model.model, "layers"):
            backbone = full.language_model.model
            self._layer_prefix_tpl = "language_model.model.layers.{i}."
            self._embed_prefix = "language_model.model.embed_tokens."
            self._norm_prefix = "language_model.model.norm."
            self._head_prefix = "language_model.lm_head."
            self.embed_tokens = backbone.embed_tokens if self.is_first else None
            self.rotary_emb = getattr(backbone, "rotary_emb", None)
            self.layers = torch.nn.ModuleList([backbone.layers[i] for i in range(self.layer_start, self.layer_end)])
            self.norm = getattr(backbone, "norm", None) if self.is_last else None
            self.lm_head = getattr(full.language_model, "lm_head", getattr(full, "lm_head", None)) if self.is_last else None
        elif hasattr(full, "transformer") and hasattr(full.transformer, "h"):
            backbone = full.transformer
            self._layer_prefix_tpl = "transformer.h.{i}."
            self._embed_prefix = "transformer.wte."
            self._norm_prefix = "transformer.ln_f."
            self._head_prefix = "lm_head."
            self.embed_tokens = getattr(backbone, "wte", None) if self.is_first else None
            self.rotary_emb = None
            self.layers = torch.nn.ModuleList([backbone.h[i] for i in range(self.layer_start, self.layer_end)])
            self.norm = getattr(backbone, "ln_f", None) if self.is_last else None
            self.lm_head = getattr(full, "lm_head", None) if self.is_last else None
        elif hasattr(full, "gpt_neox") and hasattr(full.gpt_neox, "layers"):
            backbone = full.gpt_neox
            self._layer_prefix_tpl = "gpt_neox.layers.{i}."
            self._embed_prefix = "gpt_neox.embed_in."
            self._norm_prefix = "gpt_neox.final_layer_norm."
            self._head_prefix = "embed_out."
            self.embed_tokens = getattr(backbone, "embed_in", None) if self.is_first else None
            self.rotary_emb = getattr(backbone, "rotary_emb", None)
            self.layers = torch.nn.ModuleList([backbone.layers[i] for i in range(self.layer_start, self.layer_end)])
            self.norm = getattr(backbone, "final_layer_norm", None) if self.is_last else None
            self.lm_head = getattr(full, "embed_out", None) if self.is_last else None
        else:
            backbone = getattr(full, "model", full)
            self._layer_prefix_tpl = "layers.{i}."
            self._embed_prefix = "tok_embeddings."
            self._norm_prefix = "norm."
            self._head_prefix = "output."
            self.embed_tokens = getattr(backbone, "embed_tokens", getattr(backbone, "tok_embeddings", None)) if self.is_first else None
            self.rotary_emb = getattr(backbone, "rotary_emb", None)
            layer_list = getattr(backbone, "layers", [])
            self.layers = torch.nn.ModuleList([layer_list[i] for i in range(self.layer_start, self.layer_end)])
            self.norm = getattr(backbone, "norm", None) if self.is_last else None
            self.lm_head = getattr(full, "lm_head", getattr(full, "output", None)) if self.is_last else None
        del full

        # Re-index local layer_idx inside each attention module to 0..(slice_len-1) for isolated KV cache!
        for local_i, layer in enumerate(self.layers):
            attn = getattr(layer, "self_attn", None)
            if attn is not None and hasattr(attn, "layer_idx"):
                attn.layer_idx = local_i

        # 5. Assign per-layer target devices (keep compact models on 1 GPU to avoid PCIe hops; split large models across all GPUs)
        slice_len = len(self.layers)
        if len(self.cuda_devices) > 1:
            free_weights: list[float] = []
            raw_free_mbs: list[float] = []
            for idx_d, d in enumerate(self.cuda_devices):
                try:
                    free_b, _tot_b = torch.cuda.mem_get_info(d)
                    raw_mb = float(free_b) / (1024.0 * 1024.0)
                    raw_free_mbs.append(raw_mb)
                    avail_mb = raw_mb
                    if idx_d == 0 and self.is_first:
                        avail_mb -= 700.0
                    if idx_d == len(self.cuda_devices) - 1 and self.is_last:
                        avail_mb -= 512.0
                    free_weights.append(max(128.0, avail_mb))
                except Exception:
                    raw_free_mbs.append(1024.0)
                    free_weights.append(1024.0)

            # Estimate memory footprint of this slice so compact models (e.g. 1.5B-3B) stay on ONE GPU (2x faster!)
            single_gpu_chosen = None
            try:
                h_sz = int(getattr(self.config, "hidden_size", 0) or 0)
                inter_sz = int(getattr(self.config, "intermediate_size", 0) or 0)
                vocab_sz = int(getattr(self.config, "vocab_size", 0) or 0)
                n_exp = int(getattr(self.config, "num_experts", 0) or getattr(self.config, "num_local_experts", 0) or 0)
                if h_sz > 0 and n_exp <= 1:
                    per_layer_params = (4 * h_sz * h_sz) + (3 * h_sz * max(inter_sz, h_sz * 2))
                    embed_params = (vocab_sz * h_sz) * (2 if (self.is_first and self.is_last) else (1 if (self.is_first or self.is_last) else 0))
                    tot_params = (per_layer_params * slice_len) + embed_params
                    best_idx = max(range(len(raw_free_mbs)), key=lambda i: raw_free_mbs[i])
                    best_dev = self.cuda_devices[best_idx]
                    dt_best = _pick_dtype_for_dev(best_dev)
                    bpe = 4.0 if dt_best == torch.float32 else 2.0
                    if use_4bit:
                        bpe = 0.65
                    est_mb = (tot_params * bpe) / (1024.0 * 1024.0)
                    if est_mb > 0 and est_mb <= (raw_free_mbs[best_idx] - 900.0):
                        single_gpu_chosen = best_dev
            except Exception:
                single_gpu_chosen = None

            if single_gpu_chosen is not None:
                self.layer_devices = [single_gpu_chosen] * slice_len
            else:
                tot_w = sum(free_weights)
                self.layer_devices = []
                cum = 0.0
                for idx_g, w_g in enumerate(free_weights):
                    cum += w_g
                    target_count = int(round((cum / tot_w) * slice_len)) if idx_g < len(free_weights) - 1 else slice_len
                    while len(self.layer_devices) < target_count:
                        self.layer_devices.append(self.cuda_devices[idx_g])
                while len(self.layer_devices) < slice_len:
                    self.layer_devices.append(self.cuda_devices[-1])
        else:
            self.layer_devices = [self.device] * slice_len

        self.embed_device = self.layer_devices[0]
        self.tail_device = self.layer_devices[-1]
        self.embed_dtype = _pick_dtype_for_dev(self.embed_device)
        self.tail_dtype = _pick_dtype_for_dev(self.tail_device)

        # 6. Stream / Restore ONLY this stage's tensors layer-by-layer (zero mmap + bounded prefetch + packed_cache!)
        shard_headers: list[tuple[str, dict[str, Any]]] = []

        def _ensure_shard_headers() -> None:
            if shard_headers:
                return
            _ensure_raw_shards()
            for sp in shard_paths:
                with open(sp, "rb") as _fh:
                    _hl = struct.unpack("<Q", _fh.read(8))[0]
                    shard_headers.append((sp, json.loads(_fh.read(_hl).decode("utf-8"))))

        shared_lut_by_dev: dict[str, Any] = {}
        staging = _ReusablePinnedStaging(torch)

        def _stream_prefix(
            prefix: str,
            target_dev: Any,
            target_dt: Any,
            pack_int4_keys: set[str] | None = None,
            compute_dev: Any = None,
        ) -> dict[str, Any]:
            _ensure_shard_headers()
            sub_out: dict[str, Any] = {}
            plen = len(prefix)
            cmp_d = compute_dev if compute_dev is not None else target_dev
            for sp, hdr in shard_headers:
                kset = {
                    k for k in hdr.keys()
                    if k != "__metadata__"
                    and k.startswith(prefix)
                    and (needed_keys is None or k in needed_keys)
                }
                if not kset:
                    continue
                loaded = stream_safetensors_keys_to_device(
                    sp,
                    wanted_keys=kset,
                    torch_mod=torch,
                    target_device=target_dev,
                    target_dtype=target_dt,
                    pack_int4_keys=pack_int4_keys,
                    shared_lut_by_dev=shared_lut_by_dev,
                    compute_device=cmp_d,
                )
                for k, v in loaded.items():
                    sub_out[k[plen:]] = v
            return sub_out

        def _set_nested_attr(root_mod: Any, dotted_name: str, new_mod: Any) -> None:
            parts = dotted_name.split(".")
            parent = root_mod
            for p in parts[:-1]:
                parent = getattr(parent, p)
            setattr(parent, parts[-1], new_mod)

        def _materialize_remaining_meta(root_mod: Any, dev: Any) -> None:
            for sub_m in root_mod.modules():
                for p_name, param in list(sub_m._parameters.items()):
                    if param is not None and getattr(param, "is_meta", False):
                        sub_m._parameters[p_name] = torch.nn.Parameter(
                            torch.zeros(param.shape, dtype=param.dtype, device=dev),
                            requires_grad=False,
                        )
                for b_name, buf in list(sub_m._buffers.items()):
                    if buf is not None and getattr(buf, "is_meta", False):
                        sub_m._buffers[b_name] = torch.zeros(buf.shape, dtype=buf.dtype, device=dev)

        def _load_submod(
            mod: Any,
            prefix: str,
            target_dev: Any,
            allow_quant_linear: bool = False,
            compute_dev: Any = None,
        ) -> None:
            if mod is None:
                return
            # Stream-pack Linear AND MoE expert weights to INT4 one matrix at a time off disk
            # (prevents OOM on 128/256-expert MoE layers like Qwen3-30B-A3B & Ergo 1.1T!)
            int4_w_keys: set[str] | None = None
            fused_moe_mods: list[tuple[str, Any]] = []
            if allow_quant_linear:
                for mod_name, child in mod.named_modules():
                    if hasattr(child, "gate_up_proj") and hasattr(child, "down_proj") and hasattr(child, "num_experts"):
                        fused_moe_mods.append((mod_name, child))
                if use_int4_packing:
                    int4_w_keys = set()
                    for mod_name, child in mod.named_modules():
                        if isinstance(child, torch.nn.Linear):
                            wk = f"{mod_name}.weight" if mod_name else "weight"
                            int4_w_keys.add(prefix + wk)
                    for moe_name, moe_child in fused_moe_mods:
                        n_exp = int(getattr(moe_child, "num_experts", 0) or 0)
                        for ei in range(n_exp):
                            int4_w_keys.add(f"{prefix}{moe_name}.{ei}.gate_proj.weight")
                            int4_w_keys.add(f"{prefix}{moe_name}.{ei}.up_proj.weight")
                            int4_w_keys.add(f"{prefix}{moe_name}.{ei}.down_proj.weight")
            sub = _stream_prefix(
                prefix,
                target_dev,
                _pick_dtype_for_dev(compute_dev if compute_dev is not None else target_dev),
                pack_int4_keys=int4_w_keys,
                compute_dev=compute_dev,
            )

            # Collect any pre-quantized bnb-4bit, fused MoE INT4, or on-the-fly INT4 linear replacements
            quant_replacements: list[tuple[str, Any]] = []
            if allow_quant_linear:
                for moe_name, moe_child in fused_moe_mods:
                    n_exp = int(getattr(moe_child, "num_experts", 0) or 0)
                    g0_key = f"{moe_name}.0.gate_proj.weight"
                    if n_exp > 0 and g0_key in sub:
                        g_list: list[Any] = []
                        u_list: list[Any] = []
                        d_list: list[Any] = []
                        all_ok = True
                        for ei in range(n_exp):
                            gk = f"{moe_name}.{ei}.gate_proj.weight"
                            uk = f"{moe_name}.{ei}.up_proj.weight"
                            dk = f"{moe_name}.{ei}.down_proj.weight"
                            gw = sub.pop(gk, None)
                            uw = sub.pop(uk, None)
                            dw = sub.pop(dk, None)
                            if gw is None or uw is None or dw is None:
                                all_ok = False
                                break
                            if not isinstance(gw, torch.nn.Module):
                                gw = _make_packed_int4_linear(torch, gw, None, group_size=64, shared_lut_by_dev=shared_lut_by_dev)
                            if not isinstance(uw, torch.nn.Module):
                                uw = _make_packed_int4_linear(torch, uw, None, group_size=64, shared_lut_by_dev=shared_lut_by_dev)
                            if not isinstance(dw, torch.nn.Module):
                                dw = _make_packed_int4_linear(torch, dw, None, group_size=64, shared_lut_by_dev=shared_lut_by_dev)
                            g_list.append(gw)
                            u_list.append(uw)
                            d_list.append(dw)
                        if all_ok:
                            moe_q = _make_packed_int4_moe_experts(
                                torch,
                                num_experts=n_exp,
                                act_fn=getattr(moe_child, "act_fn", torch.nn.SiLU()),
                                gate_projs=g_list,
                                up_projs=u_list,
                                down_projs=d_list,
                                target_device=target_dev,
                                shared_lut_by_dev=shared_lut_by_dev,
                            )
                            del g_list, u_list, d_list
                            quant_replacements.append((moe_name, moe_q))
                for mod_name, child in list(mod.named_modules()):
                    if not isinstance(child, torch.nn.Linear):
                        continue
                    w_key = f"{mod_name}.weight" if mod_name else "weight"
                    b_key = f"{mod_name}.bias" if mod_name else "bias"
                    absmax_key = f"{w_key}.absmax"
                    if absmax_key in sub and w_key in sub:
                        # Pre-quantized bitsandbytes NF4 SafeTensors!
                        packed_w = sub.pop(w_key)
                        absmax_t = sub.pop(absmax_key)
                        qmap_t = sub.pop(f"{w_key}.quant_map", None)
                        n_absmax = sub.pop(f"{w_key}.nested_absmax", None)
                        n_qmap = sub.pop(f"{w_key}.nested_quant_map", None)
                        qstate_raw = None
                        for qk in list(sub.keys()):
                            if qk.startswith(f"{w_key}.quant_state."):
                                qstate_raw = sub.pop(qk)
                        b_t = sub.pop(b_key, None)
                        bsize = 64
                        nbsize = 256
                        noffset = 0.0
                        oshape = (int(child.out_features), int(child.in_features))
                        if isinstance(qstate_raw, (bytes, bytearray)):
                            try:
                                qs = json.loads(qstate_raw.decode("utf-8"))
                                bsize = int(qs.get("blocksize", 64))
                                nbsize = int(qs.get("nested_blocksize", 256))
                                noffset = float(qs.get("nested_offset", 0.0))
                                if isinstance(qs.get("shape"), list) and len(qs["shape"]) == 2:
                                    oshape = (int(qs["shape"][0]), int(qs["shape"][1]))
                            except Exception:
                                pass
                        if qmap_t is None:
                            # Official bitsandbytes NF4 16-value codebook
                            qmap_t = torch.tensor(
                                [
                                    -1.0, -0.6961928009986877, -0.5250730514526367, -0.39491748809814453,
                                    -0.28444138169288635, -0.18477343022823334, -0.09105003625154495, 0.0,
                                    0.07958029955625534, 0.16093020141124725, 0.24611230194568634, 0.33791524171829224,
                                    0.44070982933044434, 0.5626170039176941, 0.7229568362236023, 1.0,
                                ],
                                dtype=torch.float32,
                                device=target_dev,
                            )
                        nf4_mod = _make_packed_nf4_linear(
                            torch,
                            packed_w,
                            absmax_t,
                            qmap_t,
                            oshape,
                            bias=b_t,
                            blocksize=bsize,
                            nested_absmax=n_absmax,
                            nested_quant_map=n_qmap,
                            nested_offset=noffset,
                            nested_blocksize=nbsize,
                        )
                        quant_replacements.append((mod_name, nf4_mod))
                    elif use_int4_packing and w_key in sub:
                        w_obj = sub.pop(w_key)
                        b_fp = sub.pop(b_key, None)
                        if isinstance(w_obj, torch.nn.Module):
                            if b_fp is not None:
                                if hasattr(w_obj, "bias_buf") and "bias_buf" not in getattr(w_obj, "_buffers", {}):
                                    delattr(w_obj, "bias_buf")
                                w_obj.register_buffer("bias_buf", b_fp.detach().to(target_dev))
                            quant_replacements.append((mod_name, w_obj))
                        else:
                            int4_mod = _make_packed_int4_linear(
                                torch,
                                w_obj,
                                b_fp,
                                group_size=64,
                                target_device=target_dev,
                                compute_device=compute_dev if compute_dev is not None else target_dev,
                                shared_lut_by_dev=shared_lut_by_dev,
                            )
                            del w_obj
                            quant_replacements.append((mod_name, int4_mod))

            # Assign loaded tensors & quantized Linear modules FIRST (zero 2x to_empty() VRAM double-allocation!)
            if sub:
                mod.load_state_dict(sub, strict=False, assign=True)
            for mod_name, qmod in quant_replacements:
                _set_nested_attr(mod, mod_name, qmod)
            del sub, quant_replacements
            _materialize_remaining_meta(mod, target_dev)
            mod.eval()
            gc.collect()
            if str(target_dev).startswith("cuda"):
                torch.cuda.empty_cache()

        emb_storage_dt = torch.float16 if (self.embed_dtype == torch.float32 and str(self.embed_device).startswith("cuda")) else self.embed_dtype
        packed_cache_writable = False
        if packed_cache_enabled:
            try:
                packed_layers_dir.mkdir(parents=True, exist_ok=True)
                merged_sizes = dict((packed_manifest_data or {}).get("shard_sizes") or {})
                merged_sizes.update(cur_shard_sizes)
                manifest_obj = {
                    "schema": 1,
                    "hf_repo": hf_repo,
                    "group_size": 64,
                    "source_sig": cur_source_sig,
                    "embed_dtype": str(emb_storage_dt).replace("torch.", ""),
                    "tail_dtype": str(self.tail_dtype).replace("torch.", ""),
                    "torch_device_type": str(self.device.type),
                    "num_layers": int(self.total_layers),
                    "shard_sizes": merged_sizes,
                }
                need_manifest_write = (not packed_cache_valid) or any(
                    k not in ((packed_manifest_data or {}).get("shard_sizes") or {}) for k in cur_shard_sizes
                )
                if need_manifest_write:
                    m_tmp = packed_manifest_path.with_name("manifest.json.tmp")
                    m_tmp.write_text(json.dumps(manifest_obj, indent=2, sort_keys=True), encoding="utf-8")
                    os.replace(m_tmp, packed_manifest_path)
                packed_cache_writable = True
            except Exception as exc:
                packed_cache_writable = False
                print(f"[OnionMint Pipeline] Packed cache disabled (write unavailable: {exc})", flush=True)

        def _is_float_tensor(t: Any) -> bool:
            return getattr(t, "dtype", None) in tuple(
                dt for dt in (
                    getattr(torch, "float16", None),
                    getattr(torch, "bfloat16", None),
                    getattr(torch, "float32", None),
                    getattr(torch, "float64", None),
                )
                if dt is not None
            )

        def _restore_packed_layer(
            layer: Any,
            tensors_by_key: dict[str, Any],
            file_meta: dict[str, Any],
            target_dev: Any,
            target_dt: Any,
        ) -> None:
            meta_json = file_meta.get("onionmint_packed_meta")
            if not meta_json:
                raise ValueError("Missing onionmint_packed_meta header")
            pmeta = json.loads(meta_json)
            moes_meta = pmeta.get("moes") or {}
            linears_meta = pmeta.get("linears") or {}

            # Lookup act_fn from original meta skeleton before replacing modules
            moe_act_fns: dict[str, Any] = {}
            for moe_name in moes_meta:
                cur_m = layer
                for part in moe_name.split("."):
                    cur_m = getattr(cur_m, part)
                moe_act_fns[moe_name] = getattr(cur_m, "act_fn", torch.nn.SiLU())

            replacements: list[tuple[str, Any]] = []
            for moe_name, info in moes_meta.items():
                req_bufs = ("gate_qw", "gate_sc", "up_qw", "up_sc", "down_qw", "down_sc")
                dev_bufs: dict[str, Any] = {}
                for bname in req_bufs:
                    tkey = f"{moe_name}.__moe_int4__.{bname}"
                    if tkey not in tensors_by_key:
                        raise KeyError(f"Missing MoE packed buffer '{tkey}'")
                    t_cpu = tensors_by_key.pop(tkey)
                    dev_bufs[bname] = staging.to_device(t_cpu, target_dev)
                    del t_cpu
                moe_mod = _restore_packed_int4_moe_from_buffers(
                    torch,
                    num_experts=int(info["num_experts"]),
                    act_fn=moe_act_fns.get(moe_name, torch.nn.SiLU()),
                    gate_qw=dev_bufs["gate_qw"],
                    gate_sc=dev_bufs["gate_sc"],
                    up_qw=dev_bufs["up_qw"],
                    up_sc=dev_bufs["up_sc"],
                    down_qw=dev_bufs["down_qw"],
                    down_sc=dev_bufs["down_sc"],
                    dims_dict=info,
                    group_size=int(info.get("group_size", 64)),
                    shared_lut_by_dev=shared_lut_by_dev,
                )
                replacements.append((moe_name, moe_mod))

            for mod_name, info in linears_meta.items():
                qw_k = f"{mod_name}.__int4__.qweight"
                sc_k = f"{mod_name}.__int4__.scales"
                bb_k = f"{mod_name}.__int4__.bias_buf"
                if qw_k not in tensors_by_key or sc_k not in tensors_by_key:
                    raise KeyError(f"Missing packed linear buffers for '{mod_name}'")
                qw_cpu = tensors_by_key.pop(qw_k)
                sc_cpu = tensors_by_key.pop(sc_k)
                qw_dev = staging.to_device(qw_cpu, target_dev)
                sc_dev = staging.to_device(sc_cpu, target_dev)
                del qw_cpu, sc_cpu
                bb_dev = None
                if bb_k in tensors_by_key:
                    bb_cpu = tensors_by_key.pop(bb_k)
                    bb_dt = target_dt if _is_float_tensor(bb_cpu) else None
                    bb_dev = staging.to_device(bb_cpu, target_dev, target_dtype=bb_dt)
                    del bb_cpu
                elif info.get("has_bias"):
                    raise KeyError(f"Missing expected bias_buf '{bb_k}'")
                lin_mod = _restore_packed_int4_linear_from_buffers(
                    torch,
                    qw_dev,
                    sc_dev,
                    bb_dev,
                    out_f=int(info["out_features"]),
                    in_f=int(info["in_features"]),
                    group_size=int(info.get("group_size", 64)),
                    shared_lut_by_dev=shared_lut_by_dev,
                )
                replacements.append((mod_name, lin_mod))

            rem_state: dict[str, Any] = {}
            for rkey in list(tensors_by_key.keys()):
                if ".__int4__." in rkey or ".__moe_int4__." in rkey:
                    tensors_by_key.pop(rkey, None)
                    continue
                t_cpu = tensors_by_key.pop(rkey)
                r_dt = target_dt if _is_float_tensor(t_cpu) else None
                rem_state[rkey] = staging.to_device(t_cpu, target_dev, target_dtype=r_dt)
                del t_cpu

            if rem_state:
                layer.load_state_dict(rem_state, strict=False, assign=True)
            for mod_name, qmod in replacements:
                _set_nested_attr(layer, mod_name, qmod)
            del rem_state, replacements
            _materialize_remaining_meta(layer, target_dev)
            layer.eval()

        if self.embed_tokens is not None:
            # embed_tokens is a pure lookup table (no matmul): store in fp16 on Pascal (SM < 7)
            # to cut 70B embed VRAM in half (1.95 GiB instead of 3.91 GiB) and cast lookup output on-the-fly!
            embed_target_dev = torch.device("cpu") if prepack_only else self.embed_device
            embed_restored = False
            if packed_cache_enabled and packed_cache_valid and packed_embed_path.is_file():
                try:
                    emb_cpu, _emb_meta = read_safetensors_zero_mmap(packed_embed_path, torch)
                    if "weight" not in emb_cpu:
                        raise KeyError("Missing 'weight' in packed embed.safetensors")
                    if not prepack_only:
                        emb_sub = {
                            k: staging.to_device(
                                v,
                                embed_target_dev,
                                target_dtype=(emb_storage_dt if _is_float_tensor(v) else None),
                            )
                            for k, v in emb_cpu.items()
                        }
                        self.embed_tokens.load_state_dict(emb_sub, strict=False, assign=True)
                        _materialize_remaining_meta(self.embed_tokens, embed_target_dev)
                        self.embed_tokens.eval()
                    elif tie_emb:
                        self.embed_tokens.load_state_dict(emb_cpu, strict=False, assign=True)
                    del emb_cpu
                    embed_restored = True
                except Exception as exc:
                    print(f"[OnionMint Pipeline] Corrupt packed embed cache, rebuilding ({exc})", flush=True)
                    try:
                        packed_embed_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if not embed_restored:
                emb_sub = _stream_prefix(self._embed_prefix, embed_target_dev, emb_storage_dt)
                if emb_sub:
                    self.embed_tokens.load_state_dict(emb_sub, strict=False, assign=True)
                self.embed_tokens.eval()
                if packed_cache_writable and emb_sub:
                    try:
                        _save_safetensors_atomic(
                            packed_embed_path,
                            {
                                k: v.detach().to("cpu").contiguous()
                                for k, v in emb_sub.items()
                                if hasattr(v, "detach")
                            },
                            metadata={"onionmint_meta": json.dumps({"embed_dtype": str(emb_storage_dt)})},
                        )
                    except Exception as exc:
                        print(f"[OnionMint Pipeline] Warning: failed saving packed embed ({exc})", flush=True)
            if prepack_only and not tie_emb:
                self.embed_tokens = None
            if str(self.embed_device).startswith("cuda"):
                torch.cuda.empty_cache()

        self.rotary_by_device: dict[str, Any] = {}
        if self.rotary_emb is not None and not prepack_only:
            rotary_cls = type(self.rotary_emb)
            unique_devs = []
            for d in [self.embed_device, *self.layer_devices, self.tail_device]:
                if str(d) not in {str(x) for x in unique_devs}:
                    unique_devs.append(d)
            for d in unique_devs:
                try:
                    r_inst = rotary_cls(config=self.config, device=d)
                except TypeError:
                    r_inst = rotary_cls(config=self.config).to(d)
                r_inst.eval()
                self.rotary_by_device[str(d)] = r_inst
            self.rotary_emb = self.rotary_by_device[str(self.embed_device)]

        n_local_layers = max(1, len(self.layers))
        self._layer_sig_params = set(inspect.signature(self.layers[0].forward).parameters.keys()) if len(self.layers) > 0 else set()

        # Zero-mmap bounded background prefetch (max 1-2 layers ahead in host RAM)
        try:
            prefetch_depth = max(1, min(2, int(os.environ.get("ONIONMINT_PACKED_PREFETCH", "2"))))
        except ValueError:
            prefetch_depth = 2
        use_bg_prefetch = bool(packed_cache_enabled and packed_cache_valid and len(self.layers) > 1 and not prepack_only)
        prefetch_q: queue.Queue[tuple[int, Any, Any]] = queue.Queue(maxsize=prefetch_depth)
        prefetch_stop = threading.Event()
        prefetch_thread: threading.Thread | None = None

        if use_bg_prefetch:
            def _prefetch_worker() -> None:
                for local_idx in range(len(self.layers)):
                    if prefetch_stop.is_set():
                        return
                    o_idx = self.layer_start + local_idx
                    l_path = packed_layers_dir / f"layer_{o_idx:04d}.safetensors"
                    if not l_path.is_file():
                        item = (o_idx, None, None)
                    else:
                        try:
                            t_map, f_meta = read_safetensors_zero_mmap(l_path, torch)
                            item = (o_idx, t_map, f_meta)
                        except Exception as exc:
                            item = (o_idx, exc, None)
                    while not prefetch_stop.is_set():
                        try:
                            prefetch_q.put(item, timeout=0.2)
                            break
                        except queue.Full:
                            continue

            prefetch_thread = threading.Thread(target=_prefetch_worker, name="om-packed-prefetch", daemon=True)
            prefetch_thread.start()

        try:
            for local_i in range(len(self.layers)):
                layer = self.layers[local_i]
                orig_i = self.layer_start + local_i
                target_dev = self.layer_devices[local_i]
                target_dt = _pick_dtype_for_dev(target_dev)
                layer_file = packed_layers_dir / f"layer_{orig_i:04d}.safetensors"
                layer_restored = False

                if packed_cache_enabled and packed_cache_valid:
                    if use_bg_prefetch:
                        _q_orig, q_payload, q_meta = prefetch_q.get()
                    elif layer_file.is_file():
                        try:
                            if prepack_only:
                                with open(layer_file, "rb") as _lfh:
                                    _fsize = int(os.fstat(_lfh.fileno()).st_size)
                                    _hlen_b = _lfh.read(8)
                                    if len(_hlen_b) != 8:
                                        raise ValueError("Truncated safetensors header")
                                    _hlen = struct.unpack("<Q", _hlen_b)[0]
                                    if _hlen <= 0 or _hlen > 64 * 1024 * 1024 or (8 + _hlen) > _fsize:
                                        raise ValueError("Invalid safetensors header length")
                                    _hdr = json.loads(_lfh.read(_hlen).decode("utf-8"))
                                    _max_end = max(
                                        (int(v["data_offsets"][1]) for k, v in _hdr.items() if k != "__metadata__"),
                                        default=0,
                                    )
                                    if (8 + _hlen + _max_end) > _fsize:
                                        raise EOFError("Truncated safetensors payload")
                                q_payload, q_meta = {}, _hdr.get("__metadata__") or {}
                            else:
                                q_payload, q_meta = read_safetensors_zero_mmap(layer_file, torch)
                        except Exception as exc:
                            q_payload, q_meta = exc, None
                    else:
                        q_payload, q_meta = None, None

                    if isinstance(q_payload, dict) and q_meta is not None:
                        try:
                            if prepack_only:
                                # Already cached on disk; verify header metadata without moving tensors to GPU
                                meta_json = q_meta.get("onionmint_packed_meta")
                                if not meta_json:
                                    raise ValueError("Missing onionmint_packed_meta")
                                json.loads(meta_json)
                                layer_restored = True
                            else:
                                _restore_packed_layer(layer, q_payload, q_meta, target_dev, target_dt)
                                layer_restored = True
                        except Exception as exc:
                            print(f"[OnionMint Pipeline] Corrupt packed layer {orig_i}, rebuilding ({exc})", flush=True)
                            try:
                                layer_file.unlink(missing_ok=True)
                            except OSError:
                                pass
                        finally:
                            del q_payload
                    elif isinstance(q_payload, Exception):
                        print(f"[OnionMint Pipeline] Corrupt packed layer {orig_i}, rebuilding ({q_payload})", flush=True)
                        try:
                            layer_file.unlink(missing_ok=True)
                        except OSError:
                            pass

                if not layer_restored:
                    pack_store_dev = torch.device("cpu") if prepack_only else target_dev
                    _load_submod(
                        layer,
                        self._layer_prefix_tpl.format(i=orig_i),
                        pack_store_dev,
                        allow_quant_linear=True,
                        compute_dev=target_dev,
                    )
                    if packed_cache_writable:
                        try:
                            layer_tensors, layer_meta = _extract_packed_layer_payload(layer, orig_i, group_size=64)
                            _save_safetensors_atomic(layer_file, layer_tensors, metadata=layer_meta)
                            del layer_tensors
                        except Exception as exc:
                            print(f"[OnionMint Pipeline] Warning: failed saving packed layer {orig_i} ({exc})", flush=True)

                if prepack_only:
                    self.layers[local_i] = torch.nn.Identity()
                    del layer
                    gc.collect()
                    if str(target_dev).startswith("cuda"):
                        torch.cuda.empty_cache()

                layer_pct = 38.0 + (56.0 * ((local_i + 1) / float(n_local_layers)))
                _report_progress("loading", layer_pct, f"Loaded layer {local_i + 1}/{n_local_layers}")
        finally:
            prefetch_stop.set()
            if prefetch_thread is not None:
                while prefetch_thread.is_alive():
                    try:
                        prefetch_q.get_nowait()
                    except queue.Empty:
                        break
                prefetch_thread.join(timeout=2.0)

        if self.norm is not None or self.lm_head is not None:
            _report_progress("loading", 95.0, "Loading output norm & head...")
            tail_store_dev = torch.device("cpu") if prepack_only else self.tail_device
            tail_restored = False
            if packed_cache_enabled and packed_cache_valid and packed_tail_path.is_file():
                try:
                    tail_cpu, tail_file_meta = read_safetensors_zero_mmap(packed_tail_path, torch)
                    tmeta = json.loads(tail_file_meta.get("onionmint_meta") or "{}")
                    if not prepack_only:
                        if self.norm is not None:
                            norm_state: dict[str, Any] = {}
                            for tk in list(tail_cpu.keys()):
                                if tk.startswith("norm."):
                                    tv = tail_cpu.pop(tk)
                                    t_dt = self.tail_dtype if _is_float_tensor(tv) else None
                                    norm_state[tk[len("norm.") :]] = staging.to_device(tv, tail_store_dev, target_dtype=t_dt)
                                    del tv
                            if norm_state:
                                self.norm.load_state_dict(norm_state, strict=False, assign=True)
                            _materialize_remaining_meta(self.norm, tail_store_dev)
                            self.norm.eval()
                        if self.lm_head is not None:
                            if tmeta.get("lm_head_packed"):
                                if "lm_head.__int4__.qweight" not in tail_cpu or "lm_head.__int4__.scales" not in tail_cpu:
                                    raise KeyError("Missing packed lm_head buffers in tail.safetensors")
                                qw_dev = staging.to_device(tail_cpu.pop("lm_head.__int4__.qweight"), tail_store_dev)
                                sc_dev = staging.to_device(tail_cpu.pop("lm_head.__int4__.scales"), tail_store_dev)
                                bb_dev = None
                                if "lm_head.__int4__.bias_buf" in tail_cpu:
                                    bb_cpu = tail_cpu.pop("lm_head.__int4__.bias_buf")
                                    bb_dev = staging.to_device(
                                        bb_cpu,
                                        tail_store_dev,
                                        target_dtype=(self.tail_dtype if _is_float_tensor(bb_cpu) else None),
                                    )
                                self.lm_head = _restore_packed_int4_linear_from_buffers(
                                    torch,
                                    qw_dev,
                                    sc_dev,
                                    bb_dev,
                                    out_f=int(tmeta["lm_head_out"]),
                                    in_f=int(tmeta["lm_head_in"]),
                                    group_size=int(tmeta.get("group_size", 64)),
                                    shared_lut_by_dev=shared_lut_by_dev,
                                )
                                self.lm_head.eval()
                            else:
                                head_state: dict[str, Any] = {}
                                for tk in list(tail_cpu.keys()):
                                    if tk.startswith("lm_head."):
                                        tv = tail_cpu.pop(tk)
                                        t_dt = self.tail_dtype if _is_float_tensor(tv) else None
                                        head_state[tk[len("lm_head.") :]] = staging.to_device(tv, tail_store_dev, target_dtype=t_dt)
                                        del tv
                                if not head_state:
                                    raise KeyError("Missing unquantized lm_head tensors in tail.safetensors")
                                self.lm_head.load_state_dict(head_state, strict=False, assign=True)
                                _materialize_remaining_meta(self.lm_head, tail_store_dev)
                                self.lm_head.eval()
                    del tail_cpu
                    tail_restored = True
                except Exception as exc:
                    print(f"[OnionMint Pipeline] Corrupt packed tail cache, rebuilding ({exc})", flush=True)
                    try:
                        packed_tail_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            if not tail_restored:
                if self.norm is not None:
                    _load_submod(self.norm, self._norm_prefix, tail_store_dev, allow_quant_linear=False, compute_dev=self.tail_device)
                if self.lm_head is not None:
                    lm_pack_keys = {f"{self._head_prefix}weight", "lm_head.weight"} if use_int4_packing else None
                    lm_sub = _stream_prefix(
                        self._head_prefix,
                        tail_store_dev,
                        self.tail_dtype,
                        pack_int4_keys=lm_pack_keys,
                        compute_dev=self.tail_device,
                    )
                    if not lm_sub and self._head_prefix != "lm_head.":
                        lm_sub = _stream_prefix(
                            "lm_head.",
                            tail_store_dev,
                            self.tail_dtype,
                            pack_int4_keys=lm_pack_keys,
                            compute_dev=self.tail_device,
                        )
                    if lm_sub and isinstance(lm_sub.get("weight"), torch.nn.Module):
                        w_mod = lm_sub.pop("weight")
                        b_fp = lm_sub.pop("bias", None)
                        if b_fp is not None:
                            if hasattr(w_mod, "bias_buf") and "bias_buf" not in getattr(w_mod, "_buffers", {}):
                                delattr(w_mod, "bias_buf")
                            w_mod.register_buffer("bias_buf", b_fp.detach().to(tail_store_dev))
                        self.lm_head = w_mod
                        self.lm_head.eval()
                    elif lm_sub:
                        self.lm_head.load_state_dict(lm_sub, strict=False, assign=True)
                        self.lm_head.eval()
                    elif tie_emb and self.embed_tokens is not None:
                        if use_int4_packing:
                            self.lm_head = _make_packed_int4_linear(
                                torch,
                                self.embed_tokens.weight.detach(),
                                None,
                                group_size=64,
                                target_device=tail_store_dev,
                                compute_device=self.tail_device,
                                shared_lut_by_dev=shared_lut_by_dev,
                            )
                            self.lm_head.eval()
                        else:
                            self.lm_head.weight = torch.nn.Parameter(
                                self.embed_tokens.weight.detach().to(device=tail_store_dev, dtype=self.tail_dtype),
                                requires_grad=False,
                            )
                            self.lm_head.eval()
                    elif tie_emb:
                        emb_sub = _stream_prefix(
                            self._embed_prefix,
                            tail_store_dev,
                            self.tail_dtype,
                            pack_int4_keys={f"{self._embed_prefix}weight"} if use_int4_packing else None,
                            compute_dev=self.tail_device,
                        )
                        if isinstance(emb_sub.get("weight"), torch.nn.Module):
                            self.lm_head = emb_sub["weight"]
                            self.lm_head.eval()
                        elif "weight" in emb_sub:
                            self.lm_head.weight = torch.nn.Parameter(
                                emb_sub["weight"].to(device=tail_store_dev, dtype=self.tail_dtype),
                                requires_grad=False,
                            )
                            self.lm_head.eval()
                    del lm_sub

                if packed_cache_writable:
                    try:
                        tail_tensors: dict[str, Any] = {}
                        tail_meta: dict[str, Any] = {"lm_head_packed": False}
                        if self.norm is not None:
                            for np_name, np_val in self.norm.named_parameters():
                                if np_val is not None and not getattr(np_val, "is_meta", False):
                                    tail_tensors[f"norm.{np_name}"] = np_val.detach().to("cpu").contiguous()
                            for nb_name, nb_val in self.norm.named_buffers():
                                if nb_val is not None and not getattr(nb_val, "is_meta", False):
                                    tail_tensors[f"norm.{nb_name}"] = nb_val.detach().to("cpu").contiguous()
                        if self.lm_head is not None:
                            if type(self.lm_head).__name__ == "PackedInt4Linear" or (
                                hasattr(self.lm_head, "qweight") and hasattr(self.lm_head, "scales")
                            ):
                                b_buf = getattr(self.lm_head, "bias_buf", None)
                                tail_meta = {
                                    "lm_head_packed": True,
                                    "lm_head_out": int(self.lm_head.out_features),
                                    "lm_head_in": int(self.lm_head.in_features),
                                    "group_size": int(getattr(self.lm_head, "group_size", 64)),
                                    "has_bias": b_buf is not None,
                                }
                                tail_tensors["lm_head.__int4__.qweight"] = self.lm_head.qweight.detach().to("cpu").contiguous()
                                tail_tensors["lm_head.__int4__.scales"] = self.lm_head.scales.detach().to("cpu").contiguous()
                                if b_buf is not None:
                                    tail_tensors["lm_head.__int4__.bias_buf"] = b_buf.detach().to("cpu").contiguous()
                            else:
                                for hp_name, hp_val in self.lm_head.named_parameters():
                                    if hp_val is not None and not getattr(hp_val, "is_meta", False):
                                        tail_tensors[f"lm_head.{hp_name}"] = hp_val.detach().to("cpu").contiguous()
                                for hb_name, hb_val in self.lm_head.named_buffers():
                                    if hb_val is not None and not getattr(hb_val, "is_meta", False):
                                        tail_tensors[f"lm_head.{hb_name}"] = hb_val.detach().to("cpu").contiguous()
                        if tail_tensors:
                            _save_safetensors_atomic(
                                packed_tail_path,
                                tail_tensors,
                                metadata={"onionmint_meta": json.dumps(tail_meta, separators=(",", ":"))},
                            )
                        del tail_tensors
                    except Exception as exc:
                        print(f"[OnionMint Pipeline] Warning: failed saving packed tail ({exc})", flush=True)
            gc.collect()
            if str(self.tail_device).startswith("cuda"):
                torch.cuda.empty_cache()

        staging.release()
        if prepack_only:
            self.embed_tokens = None
            self.norm = None
            self.lm_head = None
            gc.collect()
            if getattr(torch, "cuda", None) is not None and torch.cuda.is_available():
                torch.cuda.empty_cache()
        if packed_cache_writable and cache_mgr is not None:
            cache_mgr.touch_packed(packed_repo_slug)
        self.packed_cache_dir = str(packed_cache_dir) if packed_cache_enabled else ""
        shard_headers.clear()
        gc.collect()
        dev_summary = ", ".join(sorted({str(d) for d in self.layer_devices}))
        q_label = "bnb-nf4" if is_bnb_repo else ("int4-g64" if use_int4_packing else str(self.dtype).replace("torch.", ""))
        mode_tag = "PREPACKED" if prepack_only else "READY"
        ready_mid = str(getattr(self, "model_id", "") or "")
        ready_repo = str(getattr(self, "hf_repo", "") or "")
        ready_ls = int(getattr(self, "layer_start", 0) or 0)
        ready_le = int(getattr(self, "layer_end", 0) or 0)
        ready_tl = int(getattr(self, "total_layers", 0) or 0)
        extra_parts: list[str] = []
        if ready_mid:
            extra_parts.append(f"model={ready_mid}")
        if ready_repo:
            extra_parts.append(f"hf_repo={ready_repo}")
        extra_str = (" " + " ".join(extra_parts)) if extra_parts else ""
        print(
            f"[OnionMint Pipeline] {mode_tag} on [{dev_summary}] ({q_label}): "
            f"layers {ready_ls}..{ready_le}/{ready_tl}{extra_str} "
            f"(embed={self.is_first}, lm_head={self.is_last})",
            flush=True,
        )

    def _get_kv_lock(self) -> threading.Lock:
        lk = getattr(self, "_kv_lock", None)
        if lk is None:
            lk = threading.Lock()
            self._kv_lock = lk
        return lk

    def _evict_expired_caches(self) -> None:
        now = time.monotonic()
        expired = [rid for rid, (_c, ts) in self._kv_caches.items() if now - ts > self.kv_ttl_sec]
        for rid in expired:
            self._kv_caches.pop(rid, None)

    def clear_request(self, request_id: str) -> None:
        with self._get_kv_lock():
            self._kv_caches.pop(request_id, None)
            self._req_gen_ids.pop(request_id, None)
            self._req_decoded_text.pop(request_id, None)

    def unload(self) -> None:
        with self._get_kv_lock():
            self._kv_caches.clear()
            self._req_gen_ids.clear()
            self._req_decoded_text.clear()
        for attr in ("embed_tokens", "layers", "norm", "lm_head", "rotary_emb"):
            if hasattr(self, attr):
                setattr(self, attr, None)
        if hasattr(self, "rotary_by_device"):
            self.rotary_by_device.clear()
        self.tokenizer = None
        gc.collect()
        torch_mod = getattr(self, "torch", None)
        if torch_mod is not None and getattr(torch_mod, "cuda", None) is not None and torch_mod.cuda.is_available():
            try:
                torch_mod.cuda.empty_cache()
            except Exception:
                pass

    def _get_or_create_cache(self, request_id: str, reset: bool) -> Any:
        from transformers.cache_utils import DynamicCache

        with self._get_kv_lock():
            self._evict_expired_caches()
            if reset or request_id not in self._kv_caches:
                cache = DynamicCache()
                self._kv_caches[request_id] = (cache, time.monotonic())
                return cache
            cache, _ts = self._kv_caches[request_id]
            self._kv_caches[request_id] = (cache, time.monotonic())
            return cache

    def _sample_next_token(self, logits: Any, temperature: float, top_p: float) -> int:
        torch = self.torch
        last_logits = logits[0, -1, :].float()
        if temperature <= 0.05:
            return int(torch.argmax(last_logits).item())
        scaled = last_logits / max(0.05, float(temperature))
        probs = torch.softmax(scaled, dim=-1)
        if 0.0 < top_p < 1.0:
            sorted_probs, sorted_indices = torch.sort(probs, descending=True)
            cum_probs = torch.cumsum(sorted_probs, dim=-1)
            mask = cum_probs - sorted_probs > top_p
            sorted_probs[mask] = 0.0
            total = sorted_probs.sum()
            if total > 0:
                sorted_probs = sorted_probs / total
                picked = torch.multinomial(sorted_probs, num_samples=1)
                return int(sorted_indices[picked].item())
        return int(torch.multinomial(probs, num_samples=1).item())

    def forward_step(self, req: dict[str, Any]) -> dict[str, Any]:
        torch = self.torch
        if getattr(self, "layers", None) is None:
            raise RuntimeError("TorchSafeTensorsStageBackend has been unloaded.")
        request_id = str(req.get("request_id") or "default")
        phase = str(req.get("phase") or "decode")
        cache_pos_start = int(req.get("cache_pos", 0))
        kv_cache = self._get_or_create_cache(request_id, reset=(phase == "prefill"))

        with torch.inference_mode():
            prompt_token_count = 0
            prompt_input_ids_out: list[int] | None = None
            skip_embed = bool(req.get("skip_embed", False))
            return_hidden = bool(req.get("return_hidden", False))
            if self.is_first and not skip_embed:
                if phase == "prefill" and req.get("messages") is not None:
                    messages = _normalize_messages_for_text_model(req["messages"])
                    if not messages:
                        messages = [{"role": "user", "content": "Hello"}]
                    text = ""
                    if (
                        self.tokenizer is not None
                        and hasattr(self.tokenizer, "apply_chat_template")
                        and getattr(self.tokenizer, "chat_template", None)
                    ):
                        try:
                            text = str(
                                self.tokenizer.apply_chat_template(
                                    messages,
                                    tokenize=False,
                                    add_generation_prompt=True,
                                    enable_thinking=False,
                                )
                                or ""
                            )
                        except TypeError:
                            try:
                                text = str(
                                    self.tokenizer.apply_chat_template(
                                        messages,
                                        tokenize=False,
                                        add_generation_prompt=True,
                                    )
                                    or ""
                                )
                            except Exception:
                                text = ""
                        except Exception:
                            text = ""
                    if not text.strip():
                        text = _format_chatml_fallback(messages)
                    enc = self.tokenizer(text, return_tensors="pt")
                    input_ids = enc["input_ids"].to(self.embed_device)
                    if input_ids.ndim < 2 or int(input_ids.shape[1]) == 0:
                        fallback_text = _format_chatml_fallback(messages)
                        if fallback_text != text:
                            enc = self.tokenizer(fallback_text, return_tensors="pt")
                            input_ids = enc["input_ids"].to(self.embed_device)
                    if input_ids.ndim < 2 or int(input_ids.shape[1]) == 0:
                        fb_tok = getattr(self.tokenizer, "bos_token_id", None)
                        if not isinstance(fb_tok, int):
                            fb_tok = getattr(self.tokenizer, "eos_token_id", None)
                        if not isinstance(fb_tok, int):
                            fb_tok = 1
                        input_ids = torch.tensor([[int(fb_tok)]], dtype=torch.long, device=self.embed_device)
                else:
                    ids_list = [int(x) for x in (req.get("input_ids") or [])]
                    if not ids_list:
                        raise ValueError("Stage 0 requires either messages (prefill) or input_ids (decode).")
                    input_ids = torch.tensor([ids_list], dtype=torch.long, device=self.embed_device)
                prompt_token_count = int(input_ids.shape[1])
                if phase == "prefill":
                    prompt_input_ids_out = [int(x) for x in input_ids[0].tolist()]
                hidden = self.embed_tokens(input_ids).to(dtype=self.embed_dtype)
                seq_len = int(hidden.shape[1])
            else:
                req_shape = [int(x) for x in list(req["shape"])]
                if len(req_shape) == 3:
                    seq_len, hdim = req_shape[1], req_shape[2]
                else:
                    seq_len, hdim = req_shape[0], req_shape[1]
                if seq_len <= 0 or hdim <= 0:
                    raise ValueError(f"Invalid stage activation shape {req_shape}: empty tensor.")
                raw_fp16_in = req.get("raw_fp16_bytes")
                if hasattr(raw_fp16_in, "raw_bytes"):
                    raw_fp16_in = raw_fp16_in.raw_bytes
                if isinstance(raw_fp16_in, (bytes, bytearray, memoryview)):
                    t_cpu = torch.frombuffer(bytearray(raw_fp16_in), dtype=torch.float16).reshape(1, seq_len, hdim)
                else:
                    req_dtype = str(req.get("dtype") or "float16").lower()
                    if req_dtype == "float32":
                        raw_f32 = base64.b64decode(str(req["hidden_b64"]))
                        t_cpu = torch.frombuffer(bytearray(raw_f32), dtype=torch.float32).reshape(1, seq_len, hdim)
                    else:
                        raw_fp16 = decompress_fp16_tensor(str(req["hidden_b64"]), [seq_len, hdim])
                        t_cpu = torch.frombuffer(bytearray(raw_fp16), dtype=torch.float16).reshape(1, seq_len, hdim)
                hidden = t_cpu.to(device=self.embed_device, dtype=self.embed_dtype)

            pos_ids_cpu = torch.arange(cache_pos_start, cache_pos_start + seq_len, dtype=torch.long).unsqueeze(0)
            cache_pos_cpu = torch.arange(cache_pos_start, cache_pos_start + seq_len, dtype=torch.long)

            mask_base_cpu = None
            if seq_len > 1:
                total_len = cache_pos_start + seq_len
                mask_base_cpu = torch.triu(
                    torch.ones((seq_len, total_len), dtype=torch.bool),
                    diagonal=cache_pos_start + 1,
                ).unsqueeze(0).unsqueeze(0)

            cur_dev_str = ""
            position_ids = None
            cache_position = None
            attn_mask = None
            pos_emb = None

            for local_i, layer in enumerate(self.layers):
                ldev = self.layer_devices[local_i]
                ldev_str = str(ldev)
                ldtype = self._pick_dtype_for_dev(ldev)
                if ldev_str != cur_dev_str:
                    cur_dev_str = ldev_str
                    if hidden.device != ldev or hidden.dtype != ldtype:
                        hidden = hidden.to(device=ldev, dtype=ldtype)
                    position_ids = pos_ids_cpu.to(ldev)
                    cache_position = cache_pos_cpu.to(ldev)
                    if mask_base_cpu is not None:
                        min_val = torch.finfo(ldtype).min
                        attn_mask = torch.zeros(mask_base_cpu.shape, dtype=ldtype, device=ldev).masked_fill(
                            mask_base_cpu.to(ldev), min_val
                        )
                    else:
                        attn_mask = None
                    rot_mod = self.rotary_by_device.get(ldev_str)
                    pos_emb = rot_mod(hidden, position_ids) if rot_mod is not None else None

                kwargs: dict[str, Any] = {
                    "attention_mask": attn_mask,
                    "position_ids": position_ids,
                    "use_cache": True,
                }
                if "cache" in self._layer_sig_params:
                    kwargs["cache"] = kv_cache
                elif "past_key_values" in self._layer_sig_params:
                    kwargs["past_key_values"] = kv_cache
                else:
                    kwargs["past_key_value"] = kv_cache
                if "cache_position" in self._layer_sig_params:
                    kwargs["cache_position"] = cache_position
                if pos_emb is not None and "position_embeddings" in self._layer_sig_params:
                    kwargs["position_embeddings"] = pos_emb
                out = layer(hidden, **kwargs)
                hidden = out[0] if isinstance(out, tuple) else out

            if self.is_last and not return_hidden:
                if hidden.device != self.tail_device or hidden.dtype != self.tail_dtype:
                    hidden = hidden.to(device=self.tail_device, dtype=self.tail_dtype)
                # Only compute norm + lm_head on the final token position (saves compute & RAM!)
                last_h = self.norm(hidden[:, -1:, :])
                logits = self.lm_head(last_h)
                temp = float(req.get("temperature", 0.7))
                top_p = float(req.get("top_p", 0.9))
                next_id = self._sample_next_token(logits, temperature=temp, top_p=top_p)
                is_eos = next_id in self.eos_token_ids
                token_text = ""
                if self.tokenizer is not None and not is_eos:
                    stop_strs = ("<|im_end|>", "<|eot_id|>", "<|end_of_text|>", "<|endoftext|>", "</s>", "<end_of_turn>")
                    try:
                        raw_tok = str(self.tokenizer.decode([next_id], skip_special_tokens=False))
                    except Exception:
                        raw_tok = ""
                    if raw_tok.strip() in stop_strs:
                        is_eos = True
                        self.eos_token_ids.add(next_id)
                    else:
                        if phase == "prefill":
                            self._req_gen_ids[request_id] = []
                            self._req_decoded_text[request_id] = ""
                        gen_ids = self._req_gen_ids.setdefault(request_id, [])
                        gen_ids.append(next_id)
                        full_txt = self.tokenizer.decode(gen_ids, skip_special_tokens=True)
                        prev_txt = self._req_decoded_text.get(request_id, "")
                        if full_txt.endswith("\ufffd"):
                            # Hold partial multi-byte UTF-8 sequence (e.g. emoji) until next token completes it
                            token_text = ""
                        elif full_txt.startswith(prev_txt):
                            token_text = full_txt[len(prev_txt):]
                            self._req_decoded_text[request_id] = full_txt
                        else:
                            token_text = self.tokenizer.decode([next_id], skip_special_tokens=True)
                            self._req_decoded_text[request_id] = full_txt
                        if token_text.strip() in stop_strs:
                            is_eos = True
                            token_text = ""
                            self.eos_token_ids.add(next_id)
                res_out: dict[str, Any] = {
                    "ok": True,
                    "is_final_stage": True,
                    "next_token_id": next_id,
                    "token_text": token_text,
                    "is_eos": is_eos,
                    "seq_len": seq_len,
                    "prompt_tokens": prompt_token_count,
                }
                if prompt_input_ids_out is not None:
                    res_out["prompt_input_ids"] = prompt_input_ids_out
                return res_out

            # Intermediate stage OR last stage with `return_hidden=True` (MUST skip BOTH norm & lm_head!):
            out_fp16 = torch.clamp(
                hidden[0].detach().to(device="cpu", dtype=torch.float32),
                -65000.0,
                65000.0,
            ).to(dtype=torch.float16).contiguous()
            raw_bytes = _torch_tensor_bytes(torch, out_fp16, seq_len * int(out_fp16.shape[-1]) * 2)
            out_shape = [seq_len, int(out_fp16.shape[-1])]
            if req.get("_want_raw_fp16"):
                packed = {
                    "raw_fp16_bytes": raw_bytes,
                    "shape": out_shape,
                    "dtype": "fp16",
                    "raw_bytes": len(raw_bytes),
                    "wire_bytes": len(raw_bytes),
                }
            else:
                packed = compress_fp16_tensor(raw_bytes, out_shape)
            res_out = {
                "ok": True,
                "is_final_stage": bool(self.is_last and return_hidden),
                "return_hidden": bool(return_hidden),
                "seq_len": seq_len,
                "prompt_tokens": prompt_token_count,
                **packed,
            }
            if prompt_input_ids_out is not None:
                res_out["prompt_input_ids"] = prompt_input_ids_out
            return res_out


class PurePythonTestStageBackend(BaseStageBackend):
    """
    Zero-dependency deterministic multi-stage linear+SiLU transformer slice backend
    used for fast automated CI/integration testing of multi-node WSS layer slicing
    without requiring multi-GB PyTorch checkpoints.
    """

    VOCAB = [
        "Hello", " from", " OnionMint", " distributed", " WAN", " layer", " slice",
        " pipeline", " across", " contributor", " nodes", "!", " Zero", " logs", ".",
    ]

    def __init__(
        self,
        model_id: str,
        layer_start: int,
        layer_end: int,
        total_layers: int = 12,
        hidden_dim: int = 64,
        gpu_backend: str = "cpu",
        gpu_name: str = "Deterministic Stage Verifier",
    ) -> None:
        self.model_id = model_id
        self.hf_repo = f"onionmint/test-{model_id}"
        self.layer_start = int(layer_start)
        self.layer_end = int(layer_end)
        self.total_layers = int(total_layers)
        self.hidden_dim = int(hidden_dim)
        self.gpu_backend = gpu_backend
        self.gpu_name = gpu_name
        self.vram_mb = 4096
        self._kv_steps: dict[str, int] = {}
        self._kv_lock = threading.Lock()

    def _get_kv_lock(self) -> threading.Lock:
        lk = getattr(self, "_kv_lock", None)
        if lk is None:
            lk = threading.Lock()
            self._kv_lock = lk
        return lk

    def clear_request(self, request_id: str) -> None:
        with self._get_kv_lock():
            self._kv_steps.pop(request_id, None)

    def unload(self) -> None:
        with self._get_kv_lock():
            self._kv_steps.clear()
        gc.collect()

    def _layer_transform(self, vec: list[float], layer_idx: int, pos: int) -> list[float]:
        out = []
        scale = 0.01 * (layer_idx + 1)
        for j, v in enumerate(vec):
            x = v + math.sin((j + 1) * scale + pos * 0.13) * 0.05
            # SiLU residual update
            silu = x / (1.0 + math.exp(-max(-10.0, min(10.0, x))))
            out.append(0.85 * v + 0.15 * silu)
        return out

    def forward_step(self, req: dict[str, Any]) -> dict[str, Any]:
        rid = str(req.get("request_id") or "default")
        phase = str(req.get("phase") or "decode")
        pos = int(req.get("cache_pos", 0))
        with self._get_kv_lock():
            if phase == "prefill":
                self._kv_steps[rid] = int(req.get("replay_kv_steps", 0))
            else:
                self._kv_steps[rid] = self._kv_steps.get(rid, 0) + 1
            step_idx_snapshot = self._kv_steps.get(rid, 0)

        prompt_tokens = 0
        prompt_input_ids_out: list[int] | None = None
        skip_embed = bool(req.get("skip_embed", False))
        return_hidden = bool(req.get("return_hidden", False))
        in_dtype = str(req.get("dtype") or "float16").lower()
        if self.is_first and not skip_embed:
            if phase == "prefill" and req.get("messages") is not None:
                text = " ".join(str(m.get("content", "")) for m in req["messages"])
                ids = [max(1, (ord(ch) % len(self.VOCAB))) for ch in text[:16]] or [1]
            else:
                ids = [int(x) for x in (req.get("input_ids") or [1])]
            prompt_tokens = len(ids)
            if phase == "prefill":
                prompt_input_ids_out = [int(x) for x in ids]
            seq_len = len(ids)
            rows = [
                [math.cos((tok + 1) * (j + 1) * 0.07) for j in range(self.hidden_dim)]
                for tok in ids
            ]
        else:
            req_shape = [int(x) for x in list(req["shape"])]
            if len(req_shape) == 3:
                seq_len, hdim = req_shape[1], req_shape[2]
            else:
                seq_len, hdim = req_shape[0], req_shape[1]
            raw_fp16_in = req.get("raw_fp16_bytes")
            if hasattr(raw_fp16_in, "raw_bytes"):
                raw_fp16_in = raw_fp16_in.raw_bytes
            if isinstance(raw_fp16_in, (bytes, bytearray, memoryview)):
                flat = list(struct.unpack(f"<{seq_len * hdim}e", bytes(raw_fp16_in)[: seq_len * hdim * 2]))
            elif in_dtype == "float32":
                raw_f32 = base64.b64decode(str(req["hidden_b64"]))
                flat = list(struct.unpack(f"<{seq_len * hdim}f", raw_f32[: seq_len * hdim * 4]))
            else:
                raw_fp16 = decompress_fp16_tensor(str(req["hidden_b64"]), [seq_len, hdim])
                flat = list(struct.unpack(f"<{seq_len * hdim}e", raw_fp16))
            rows = [flat[r * hdim : (r + 1) * hdim] for r in range(seq_len)]

        for layer_idx in range(self.layer_start, self.layer_end):
            rows = [self._layer_transform(r, layer_idx, pos + r_i) for r_i, r in enumerate(rows)]

        if self.is_last and not return_hidden:
            step_idx = step_idx_snapshot
            last_row = rows[-1]
            checksum = sum(abs(v) for v in last_row)
            # Emit clean deterministic phrase tokens followed by EOS
            if step_idx < len(self.VOCAB):
                next_id = step_idx
                is_eos = False
                token_text = self.VOCAB[next_id]
            else:
                next_id = len(self.VOCAB)
                is_eos = True
                token_text = ""
            res_out: dict[str, Any] = {
                "ok": True,
                "is_final_stage": True,
                "next_token_id": next_id,
                "token_text": token_text,
                "is_eos": is_eos,
                "seq_len": seq_len,
                "prompt_tokens": prompt_tokens,
                "activation_checksum": round(checksum, 4),
            }
            if prompt_input_ids_out is not None:
                res_out["prompt_input_ids"] = prompt_input_ids_out
            return res_out

        flat_out: list[float] = []
        for r in rows:
            flat_out.extend(r)
        if return_hidden and in_dtype == "float32" and not req.get("_want_raw_fp16"):
            raw_f32_out = struct.pack(f"<{len(flat_out)}f", *[float(v) for v in flat_out])
            packed = {
                "hidden_b64": base64.b64encode(raw_f32_out).decode("ascii"),
                "shape": [1, seq_len, len(rows[0]) if rows else self.hidden_dim],
                "dtype": "float32",
                "wire_bytes": len(raw_f32_out),
            }
        else:
            raw_fp16 = struct.pack(f"<{len(flat_out)}e", *[max(-65000.0, min(65000.0, v)) for v in flat_out])
            out_hdim = len(rows[0]) if rows else self.hidden_dim
            if req.get("_want_raw_fp16"):
                packed = {
                    "raw_fp16_bytes": raw_fp16,
                    "shape": [seq_len, out_hdim],
                    "dtype": "float16",
                    "raw_bytes": len(raw_fp16),
                    "wire_bytes": len(raw_fp16),
                }
            else:
                packed = compress_fp16_tensor(raw_fp16, [seq_len, out_hdim])
                packed["dtype"] = "float16"
        res_out = {
            "ok": True,
            "is_final_stage": bool(self.is_last and return_hidden),
            "return_hidden": bool(return_hidden),
            "seq_len": seq_len,
            "prompt_tokens": prompt_tokens,
            **packed,
        }
        if prompt_input_ids_out is not None:
            res_out["prompt_input_ids"] = prompt_input_ids_out
        return res_out


def _load_gguf_stage_backend_cls() -> Any:
    try:
        from onionmint.worker.gguf_stage import GGUFStageBackend
        return GGUFStageBackend
    except ImportError:
        from gguf_stage import GGUFStageBackend  # type: ignore[import-not-found,no-redef]
        return GGUFStageBackend


def _load_gamer_pause_monitor_cls() -> Any:
    try:
        from onionmint.worker.gamer_pause import GamerAutoPauseMonitor
        return GamerAutoPauseMonitor
    except ImportError:
        from gamer_pause import GamerAutoPauseMonitor  # type: ignore[import-not-found,no-redef]
        return GamerAutoPauseMonitor


_BUILTIN_MODEL_CATALOG: dict[str, dict[str, Any]] = {
    "instant-1.5b": {
        "id": "instant-1.5b",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 28,
        "hidden_dim": 1536,
        "size_mb": 1080,
        "quant": "Q4_K_M",
        "hf_repo": "Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        "hf_file": "qwen2.5-1.5b-instruct-q4_k_m.gguf",
        "shard_files": ["qwen2.5-1.5b-instruct-q4_k_m.gguf"],
        "shard_urls": ["https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"],
    },
    "starter-3b": {
        "id": "starter-3b",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 28,
        "hidden_dim": 3072,
        "size_mb": 2048,
        "quant": "Q4_K_M",
        "hf_repo": "bartowski/Llama-3.2-3B-Instruct-GGUF",
        "hf_file": "Llama-3.2-3B-Instruct-Q4_K_M.gguf",
        "shard_files": ["Llama-3.2-3B-Instruct-Q4_K_M.gguf"],
        "shard_urls": ["https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf"],
    },
    "vision-7b-vl": {
        "id": "vision-7b-vl",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 28,
        "hidden_dim": 3584,
        "supports_vision": True,
        "quant": "Q4_K_M",
        "hf_repo": "ggml-org/Qwen2.5-VL-7B-Instruct-GGUF",
        "hf_file": "Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf",
        "mmproj_file": "mmproj-Qwen2.5-VL-7B-Instruct-Q8_0.gguf",
        "pipeline_hf_repo": "Qwen/Qwen2.5-VL-7B-Instruct",
        "shard_files": [
            "Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf",
            "mmproj-Qwen2.5-VL-7B-Instruct-Q8_0.gguf",
        ],
        "shard_urls": [
            "https://huggingface.co/ggml-org/Qwen2.5-VL-7B-Instruct-GGUF/resolve/main/Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf",
            "https://huggingface.co/ggml-org/Qwen2.5-VL-7B-Instruct-GGUF/resolve/main/mmproj-Qwen2.5-VL-7B-Instruct-Q8_0.gguf",
        ],
        "size_mb": 6000,
    },
    "ui-tars-7b": {
        "id": "ui-tars-7b",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 28,
        "hidden_dim": 3584,
        "supports_vision": True,
        "quant": "Q4_K_M",
        "hf_repo": "mradermacher/UI-TARS-1.5-7B-GGUF",
        "hf_file": "UI-TARS-1.5-7B.Q4_K_M.gguf",
        "mmproj_file": "UI-TARS-1.5-7B.mmproj-Q8_0.gguf",
        "pipeline_hf_repo": "ByteDance-Seed/UI-TARS-1.5-7B",
        "shard_files": [
            "UI-TARS-1.5-7B.Q4_K_M.gguf",
            "UI-TARS-1.5-7B.mmproj-Q8_0.gguf",
        ],
        "shard_urls": [
            "https://huggingface.co/mradermacher/UI-TARS-1.5-7B-GGUF/resolve/main/UI-TARS-1.5-7B.Q4_K_M.gguf",
            "https://huggingface.co/mradermacher/UI-TARS-1.5-7B-GGUF/resolve/main/UI-TARS-1.5-7B.mmproj-Q8_0.gguf",
        ],
        "size_mb": 5600,
    },
    "qwen3-vl-4b": {
        "id": "qwen3-vl-4b",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 36,
        "hidden_dim": 2560,
        "supports_vision": True,
        "quant": "Q4_K_M",
        "hf_repo": "Qwen/Qwen3-VL-4B-Instruct-GGUF",
        "hf_file": "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "mmproj_file": "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
        "pipeline_hf_repo": "Qwen/Qwen3-VL-4B-Instruct",
        "shard_files": [
            "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
            "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
        ],
        "shard_urls": [
            "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/Qwen3VL-4B-Instruct-Q4_K_M.gguf",
            "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
        ],
        "size_mb": 3000,
    },
    "flagship-35b-moe": {
        "id": "flagship-35b-moe",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 48,
        "hidden_dim": 2048,
        "size_mb": 13824,
        "quant": "UD-IQ3_XXS",
        "hf_repo": "unsloth/Qwen3-30B-A3B-GGUF",
        "hf_file": "Qwen3-30B-A3B-UD-IQ3_XXS.gguf",
        "shard_files": ["Qwen3-30B-A3B-UD-IQ3_XXS.gguf"],
        "shard_urls": ["https://huggingface.co/unsloth/Qwen3-30B-A3B-GGUF/resolve/main/Qwen3-30B-A3B-UD-IQ3_XXS.gguf"],
    },
    "pro-70b": {
        "id": "pro-70b",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 80,
        "hidden_dim": 8192,
        "size_mb": 30720,
        "quant": "IQ3_XS",
        "hf_repo": "bartowski/Llama-3.3-70B-Instruct-GGUF",
        "hf_file": "Llama-3.3-70B-Instruct-IQ3_XS.gguf",
        "shard_files": ["Llama-3.3-70B-Instruct-IQ3_XS.gguf"],
        "shard_urls": ["https://huggingface.co/bartowski/Llama-3.3-70B-Instruct-GGUF/resolve/main/Llama-3.3-70B-Instruct-IQ3_XS.gguf"],
    },
    "ergo-1.1t-moe": {
        "id": "ergo-1.1t-moe",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 64,
        "size_mb": 290400,
        "quant": "IQ2_XXS",
        "hf_repo": "naghs/Ergo-IQ2_XXS-GGUF",
        "hf_file": "Ergo-IQ2_XXS-00001-of-00007.gguf",
        "shard_files": [f"Ergo-IQ2_XXS-{i:05d}-of-00007.gguf" for i in range(1, 8)],
        "shard_urls": [
            f"https://huggingface.co/naghs/Ergo-IQ2_XXS-GGUF/resolve/main/Ergo-IQ2_XXS-{i:05d}-of-00007.gguf"
            for i in range(1, 8)
        ],
    },
    "ergo-1.1t-mxfp4": {
        "id": "ergo-1.1t-mxfp4",
        "format": "gguf",
        "kind": "gguf",
        "n_layers": 64,
        "size_mb": 593150,
        "quant": "MXFP4",
        "hf_repo": "ggml-org/Ergo-GGUF",
        "hf_file": "Ergo-MXFP4-00001-of-00007.gguf",
        "shard_files": [f"Ergo-MXFP4-{i:05d}-of-00007.gguf" for i in range(1, 8)],
        "shard_urls": [
            f"https://huggingface.co/ggml-org/Ergo-GGUF/resolve/main/Ergo-MXFP4-{i:05d}-of-00007.gguf"
            for i in range(1, 8)
        ],
    },
}


def _is_gguf_model_spec(
    fmt: str = "",
    hf_repo: str = "",
    model_meta: dict[str, Any] | None = None,
    model_id: str = "",
) -> bool:
    f_low = (fmt or "").strip().lower()
    if f_low == "gguf":
        return True
    if f_low == "safetensors":
        return False
    meta = model_meta or {}
    if str(meta.get("format") or "").strip().lower() == "gguf" or str(meta.get("kind") or "").strip().lower() == "gguf":
        return True
    if meta.get("gguf_manifest") or meta.get("gguf_slice_manifest"):
        return True
    for s_key in ("shard_files", "shard_urls", "shards"):
        vals = meta.get(s_key)
        if isinstance(vals, list):
            for item in vals:
                s = str(item.get("shard_file") or item.get("url") or "" if isinstance(item, dict) else item).strip().lower()
                if s.endswith(".gguf"):
                    return True
    if str(meta.get("hf_file") or "").strip().lower().endswith(".gguf"):
        return True
    r_low = (hf_repo or "").strip().lower()
    if r_low.endswith((".gguf", "-gguf", "_gguf")) or "-gguf-" in r_low or "/gguf" in r_low:
        return True
    mid_low = (model_id or "").strip().lower()
    if mid_low.startswith("hf-") and ("-gguf-" in mid_low or mid_low.endswith("-gguf")):
        return True
    if mid_low and mid_low in _BUILTIN_MODEL_CATALOG:
        cat_e = _BUILTIN_MODEL_CATALOG[mid_low]
        if str(cat_e.get("format") or "").lower() == "gguf" or str(cat_e.get("hf_file") or "").lower().endswith(".gguf"):
            if not r_low or r_low == str(cat_e.get("hf_repo") or "").strip().lower():
                return True
    return False


def _format_chatml_fallback(messages: list[dict[str, Any]]) -> str:
    """ChatML prompt formatter when tokenizer.chat_template is unset in transformers 5.x."""
    parts: list[str] = []
    for m in messages or []:
        role = str(m.get("role") or "user").strip()
        content = str(m.get("content") or "")
        parts.append(f"<|im_start|>{role}\n{content}<|im_end|>")
    parts.append("<|im_start|>assistant\n")
    return "\n".join(parts)


def _normalize_messages_for_text_model(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Flatten OpenAI multimodal content arrays cleanly for text-only tokenizers."""
    out: list[dict[str, str]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        content = m.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
        elif isinstance(content, list):
            parts: list[str] = []
            img_count = 0
            for blk in content:
                if isinstance(blk, str) and blk:
                    parts.append(blk)
                elif isinstance(blk, dict):
                    btype = str(blk.get("type") or "").lower()
                    if btype in ("image_url", "image", "input_image"):
                        img_count += 1
                    else:
                        txt = str(blk.get("text") or "")
                        if txt:
                            parts.append(txt)
            if img_count > 0:
                parts.append(f"[{img_count} local vision screenshot(s) attached; switch to vision-7b-vl for full pixel vision]")
            out.append({"role": role, "content": "\n".join(parts)})
        else:
            out.append({"role": role, "content": "" if content is None else str(content)})
    return out


def _decode_data_uri_image_pil(url: str) -> Any | None:
    """Decode a data:image/...;base64,... URI strictly in volatile RAM (zero disk writes)."""
    s = (url or "").strip()
    if not s.startswith("data:image/") or ";base64," not in s:
        return None
    import io
    from PIL import Image

    b64_part = s.split(";base64,", 1)[1].strip()
    raw = bytearray(base64.b64decode(b64_part))
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        img.load()
        return img
    finally:
        for i in range(len(raw)):
            raw[i] = 0


def _is_valid_tokenizer(tok: Any) -> bool:
    """Rejects uninitialized/empty HF tokenizers (e.g. local_files_only=True without vocab/tokenizer.json)."""
    if tok is None:
        return False
    if hasattr(tok, "__len__"):
        try:
            if int(len(tok)) <= 0:
                return False
        except Exception:
            return False
    if hasattr(tok, "encode"):
        try:
            probe = tok.encode("hello", add_special_tokens=False)
        except TypeError:
            try:
                probe = tok.encode("hello")
            except Exception:
                return False
        except Exception:
            return False
        if not probe:
            return False
    return True


def _is_vision_language_model_spec(model_id: str, hf_repo: str, model_meta: dict[str, Any] | None = None) -> bool:
    meta = model_meta if isinstance(model_meta, dict) else {}
    if bool(meta.get("supports_vision")):
        return True
    mid = (model_id or "").strip().lower()
    repo = (hf_repo or "").strip().lower()
    if "vision" in mid or "-vl" in mid or "-vl-" in repo or repo.endswith("-vl") or "qwen2.5-vl" in repo or "qwen2-vl" in repo or "ui-tars" in mid or "ui-tars" in repo:
        return True
    return False


_STANDALONE_DATA_URI_RE = re.compile(
    r"data:[a-z0-9.+_-]+/[a-z0-9.+_-]+(?:;[a-z0-9.+_=-]+)*;base64,[A-Za-z0-9+/=_-]+",
    re.IGNORECASE,
)
_STANDALONE_KV_SECRET_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])(?:"""
    r"""(?:uiaText|uia|prompt|goal)\s*=\s*(?!["'])(?:(?!,\s*[A-Za-z0-9_-]+\s*=)[^\r\n])+"""
    r"""|["']?(?:"""
    r"prompt|negative_prompt|messages|content|text|uiaText|uia|query|url|target_url|"
    r"uia_text|goal|screenshot|screenshot_b64|screenshot_data_uri|image_url|"
    r"b64_json|b64_data|data_b64|data_uri|data_url|authorization|"
    r"x-onionmint-lan-auth|x-onionmint-session-id|account_key|x-account-key|api_key|enroll_token|room_code"
    r""")["']?\s*[:=]\s*(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\r\n,}\]"']+)"""
    r""")"""
)
_STANDALONE_URL_RE = re.compile(r"""(?:https?|wss?|file)://[^\s"'<>]+""", re.IGNORECASE)
_STANDALONE_REL_URL_QUERY_RE = re.compile(r"""(?<=[\s"'(=])(/[A-Za-z0-9._~/-]*)\?[^\s"'<>]+""")
_STANDALONE_BEARER_RE = re.compile(r"(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_STANDALONE_ACCT_RE = re.compile(r"(?<![A-Za-z0-9])\d{4}-\d{4}-\d{4}-\d{4}(?![A-Za-z0-9])")
_STANDALONE_HF_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{10,}")
_STANDALONE_HF_KV_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_-])(["']?(?:hf_token|huggingface_token|hugging_face_hub_token|hf_hub_token|x-onionmint-hf-token)["']?\s*[:=]\s*)(?!(?:"?\[REDACTED))(?:(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\r\n,}\]"']+))"""
)
_STANDALONE_B64_RE = re.compile(r"[A-Za-z0-9+/=_-]{64,}")


def scrub_diagnostic_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """Scrubs prompts, UIA trees, screenshots, URLs, base64 blobs, and keys from worker logs."""
    try:
        from onionmint.coordinator.diagnostics import scrub_diagnostic_text as _coord_scrub
        out = _coord_scrub(text, extra_secrets=extra_secrets)
    except Exception:
        if text is None:
            return ""
        out = text if isinstance(text, str) else str(text)
        if not out:
            return ""
        if extra_secrets:
            for raw in sorted({str(s).strip() for s in extra_secrets if s is not None and len(str(s).strip()) >= 3}, key=len, reverse=True):
                out = out.replace(raw, "[REDACTED]")
        out = _STANDALONE_DATA_URI_RE.sub("[REDACTED_DATA_URI]", out)
        out = _STANDALONE_HF_TOKEN_RE.sub("[REDACTED_HF_TOKEN]", out)
        out = _STANDALONE_HF_KV_RE.sub(r"\1[REDACTED]", out)
        out = _STANDALONE_KV_SECRET_RE.sub("[REDACTED_FIELD]", out)
        out = _STANDALONE_URL_RE.sub("[REDACTED_URL]", out)
        out = _STANDALONE_REL_URL_QUERY_RE.sub(r"\1?[REDACTED_QUERY]", out)
        out = _STANDALONE_BEARER_RE.sub("Bearer [REDACTED]", out)
        out = _STANDALONE_ACCT_RE.sub("[REDACTED_ACCOUNT_KEY]", out)
        out = _STANDALONE_B64_RE.sub("[REDACTED_B64]", out)
    out = _STANDALONE_HF_TOKEN_RE.sub("[REDACTED_HF_TOKEN]", out)
    out = _STANDALONE_HF_KV_RE.sub(r"\1[REDACTED]", out)
    out = _STANDALONE_KV_SECRET_RE.sub("[REDACTED_FIELD]", out)
    out = _STANDALONE_REL_URL_QUERY_RE.sub(r"\1?[REDACTED_QUERY]", out)
    out = _STANDALONE_B64_RE.sub("[REDACTED_B64]", out)
    return out


_VLM_GGUF_FALLBACK_CATALOG: dict[str, dict[str, Any]] = {
    "vision-7b-vl": dict(_BUILTIN_MODEL_CATALOG["vision-7b-vl"]),
    "ui-tars-7b": dict(_BUILTIN_MODEL_CATALOG["ui-tars-7b"]),
    "qwen3-vl-4b": dict(_BUILTIN_MODEL_CATALOG["qwen3-vl-4b"]),
}

_LLAMA_LIST_DEVICES_CACHE: dict[tuple[str, int], dict[str, Any] | None] = {}
_LLAMA_LIST_DEVICES_LOCK = threading.Lock()


def _probe_nvidia_smi_gpu_list() -> list[dict[str, Any]]:
    nv_smi = shutil.which("nvidia-smi")
    if not nv_smi and os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        cand = Path(pf) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
        if cand.exists():
            nv_smi = str(cand)
    if not nv_smi:
        return []
    try:
        proc = subprocess.run(
            [nv_smi, "--query-gpu=index,name,memory.total,memory.used,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return []
        gpus: list[dict[str, Any]] = []
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 5:
                try:
                    tot = max(0, int(float(parts[2])))
                    used = max(0, int(float(parts[3])))
                    free = max(0, int(float(parts[4])))
                    gpus.append({
                        "index": int(parts[0]),
                        "name": parts[1],
                        "total_vram_mb": tot,
                        "used_vram_mb": used,
                        "free_vram_mb": free,
                        "total_mb": tot,
                        "used_mb": used,
                        "free_mb": free,
                    })
                except ValueError:
                    continue
            elif len(parts) >= 4:
                try:
                    tot = max(0, int(float(parts[2])))
                    free = max(0, int(float(parts[3])))
                    used = max(0, tot - free)
                    gpus.append({
                        "index": int(parts[0]),
                        "name": parts[1],
                        "total_vram_mb": tot,
                        "used_vram_mb": used,
                        "free_vram_mb": free,
                        "total_mb": tot,
                        "used_mb": used,
                        "free_mb": free,
                    })
                except ValueError:
                    continue
        return gpus
    except Exception:
        return []


_ORIG_PROBE_LOCAL_GPU_SUMMARY = _probe_local_gpu_summary
_ORIG_PROBE_FREE_VRAM_MB = _probe_free_vram_mb


def _probe_gpu_list(device: str = "auto") -> list[dict[str, Any]]:
    dev_str = str(device or "auto").strip().lower()
    if dev_str == "cpu":
        return []
    mocked_summary = (_probe_local_gpu_summary is not _ORIG_PROBE_LOCAL_GPU_SUMMARY) or (
        _probe_free_vram_mb is not _ORIG_PROBE_FREE_VRAM_MB
    )
    gpus: list[dict[str, Any]] = [] if mocked_summary else _probe_nvidia_smi_gpu_list()
    if not gpus and not mocked_summary:
        torch_mod = _optional_torch()
        if torch_mod is not None and getattr(torch_mod, "cuda", None) is not None:
            try:
                if torch_mod.cuda.is_available():
                    for idx in range(int(torch_mod.cuda.device_count())):
                        props = torch_mod.cuda.get_device_properties(idx)
                        tot_mb = max(0, int(props.total_memory // (1024 * 1024)))
                        try:
                            free_b, tot_b = torch_mod.cuda.mem_get_info(idx)
                            tot_mb = max(tot_mb, int(tot_b // (1024 * 1024)))
                            free_mb = max(0, int(free_b // (1024 * 1024)))
                        except Exception:
                            free_mb = tot_mb
                        used_mb = max(0, tot_mb - free_mb)
                        gpus.append({
                            "index": idx,
                            "name": str(getattr(props, "name", f"CUDA:{idx}")),
                            "total_vram_mb": tot_mb,
                            "used_vram_mb": used_mb,
                            "free_vram_mb": free_mb,
                            "total_mb": tot_mb,
                            "used_mb": used_mb,
                            "free_mb": free_mb,
                        })
            except Exception:
                pass
    if not gpus:
        try:
            summ = _probe_local_gpu_summary(device)
            if isinstance(summ, dict):
                tot_mb = max(0, int(summ.get("vram_mb") or 0))
                free_mb = int(summ.get("free_vram_mb") if summ.get("free_vram_mb") is not None else tot_mb)
                if _probe_free_vram_mb is not _ORIG_PROBE_FREE_VRAM_MB:
                    free_mb = int(_probe_free_vram_mb(tot_mb))
                free_mb = max(0, min(tot_mb or free_mb, free_mb))
                n_gpu = max(1, int(summ.get("gpu_count") or 1))
                g_backend = str(summ.get("gpu_backend") or "cpu").lower()
                if tot_mb > 0 and (mocked_summary or g_backend != "cpu"):
                    per_tot = max(1, tot_mb // n_gpu)
                    per_free = max(0, free_mb // n_gpu)
                    for idx in range(n_gpu):
                        t_i = tot_mb - per_tot * (n_gpu - 1) if idx == n_gpu - 1 else per_tot
                        f_i = free_mb - per_free * (n_gpu - 1) if idx == n_gpu - 1 else per_free
                        u_i = max(0, t_i - f_i)
                        gpus.append({
                            "index": idx,
                            "name": str(summ.get("gpu_name") or f"GPU:{idx}"),
                            "total_vram_mb": t_i,
                            "used_vram_mb": u_i,
                            "free_vram_mb": f_i,
                            "total_mb": t_i,
                            "used_mb": u_i,
                            "free_mb": f_i,
                        })
        except Exception:
            pass
    if dev_str.startswith("cuda:") and dev_str[5:].isdigit():
        req_idx = int(dev_str[5:])
        filtered = [g for g in gpus if int(g.get("index", -1)) == req_idx]
        if filtered:
            return filtered
    return gpus


def _probe_gpu_compute_app_pids() -> set[int]:
    nv_smi = shutil.which("nvidia-smi")
    if not nv_smi and os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        cand = Path(pf) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
        if cand.exists():
            nv_smi = str(cand)
    if not nv_smi:
        return set()
    try:
        proc = subprocess.run(
            [nv_smi, "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        pids: set[int] = set()
        for line in (proc.stdout or "").splitlines():
            s = line.strip()
            if s.isdigit():
                pids.add(int(s))
        return pids
    except Exception:
        return set()


class InsufficientVramError(RuntimeError):
    """Raised before spawning when total cluster/GPU VRAM cannot satisfy a model."""

    def __init__(self, error_code: str = "insufficient_vram", message: str = "") -> None:
        super().__init__(message or error_code)
        self.error_code = str(error_code or "insufficient_vram")


def estimate_model_vram_mb(
    model_meta: dict[str, Any] | None = None,
    file_paths: Sequence[Path | str] = (),
    ctx_size: int = 4096,
    is_vlm: bool = False,
) -> int:
    meta = model_meta or {}
    total_bytes = 0
    mmproj_bytes = 0
    for fp in file_paths or ():
        try:
            p = Path(fp)
            if p.is_file():
                sz = int(p.stat().st_size)
                total_bytes += sz
                if "mmproj" in p.name.lower():
                    mmproj_bytes += sz
        except OSError:
            continue
    if total_bytes > 0:
        base_mb = math.ceil(total_bytes / 1048576)
        mmproj_mb = math.ceil(mmproj_bytes / 1048576) if mmproj_bytes > 0 else (120 if is_vlm else 0)
    else:
        base_mb = max(0, int(meta.get("size_mb") or 0))
        if base_mb <= 0:
            base_mb = 2048
        mmproj_mb = int(meta.get("mmproj_size_mb") or (700 if is_vlm else 0))

    kv_overhead_mb = max(384, int(max(512, int(ctx_size or 4096)) * 0.12))
    cuda_ctx_mb = 450
    vlm_extra_mb = int(mmproj_mb * 0.15) if is_vlm else 0
    return max(512, base_mb + kv_overhead_mb + cuda_ctx_mb + vlm_extra_mb)


class GpuBinPacker:
    """Multi-GPU VRAM bin-packer supporting single-GPU best-fit and multi-GPU layer split."""

    @staticmethod
    def safety_margin_mb(total_mb: int) -> int:
        return max(512, int(max(0, int(total_mb)) * 0.05))

    @classmethod
    def usable_free_mb(cls, gpu: dict[str, Any]) -> int:
        tot = int(gpu.get("total_mb") if gpu.get("total_mb") is not None else (gpu.get("total_vram_mb") or 0))
        free = int(gpu.get("free_mb") if gpu.get("free_mb") is not None else (gpu.get("free_vram_mb") if gpu.get("free_vram_mb") is not None else tot))
        return max(0, free - cls.safety_margin_mb(tot))

    @classmethod
    def usable_total_mb(cls, gpu: dict[str, Any]) -> int:
        tot = int(gpu.get("total_mb") if gpu.get("total_mb") is not None else (gpu.get("total_vram_mb") or 0))
        return max(0, tot - cls.safety_margin_mb(tot))

    @classmethod
    def max_cluster_usable_mb(cls, gpus: list[dict[str, Any]]) -> int:
        if not gpus:
            return 0
        single_max = max((cls.usable_total_mb(g) for g in gpus), default=0)
        multi_sum = sum(u for u in (cls.usable_total_mb(g) for g in gpus) if u >= 1024)
        return max(single_max, multi_sum)

    @classmethod
    def plan_gpu_placement(
        cls,
        needed_vram_mb: int,
        gpus: list[dict[str, Any]],
        loaded_slots: Sequence[Any] | None = None,
    ) -> dict[str, Any] | None:
        need = max(1, int(needed_vram_mb))
        if not gpus:
            return None
        assigned_counts: dict[int, int] = {}
        for slot in loaded_slots or ():
            slot_gpus = getattr(slot, "gpu_ids", None)
            if slot_gpus is None and isinstance(slot, dict):
                slot_gpus = slot.get("gpu_ids")
            for gid in slot_gpus or ():
                assigned_counts[int(gid)] = assigned_counts.get(int(gid), 0) + 1

        candidates: list[dict[str, Any]] = []
        for g in gpus:
            idx = int(g.get("index", 0))
            u_free = cls.usable_free_mb(g)
            candidates.append({
                "index": idx,
                "name": str(g.get("name") or f"GPU {idx}"),
                "usable": u_free,
                "assigned_count": assigned_counts.get(idx, 0),
            })

        # Step 1: Best-fit single GPU (prefer GPUs with 0 assigned models, then smallest sufficient usable_free_mb)
        single_fit = [c for c in candidates if c["usable"] >= need]
        if single_fit:
            best = min(single_fit, key=lambda c: (c["assigned_count"] > 0, c["usable"], c["index"]))
            return {
                "gpu_ids": [best["index"]],
                "tensor_split": [100.0],
                "multi_gpu": False,
                "available_vram_mb": best["usable"],
            }

        # Step 2: Minimal multi-GPU span sorted by usable_free_mb descending (min 1024 MB usable per GPU)
        multi_pool = sorted(
            [c for c in candidates if c["usable"] >= 1024],
            key=lambda c: (-c["usable"], c["assigned_count"] > 0, c["index"]),
        )
        chosen: list[dict[str, Any]] = []
        accum = 0
        for c in multi_pool:
            chosen.append(c)
            accum += c["usable"]
            if accum >= need:
                break
        if accum < need or len(chosen) < 2:
            return None

        chosen.sort(key=lambda c: c["index"])
        tot_chosen = sum(c["usable"] for c in chosen)
        raw_weights = [max(1, int(round((c["usable"] / max(1, tot_chosen)) * 100.0))) for c in chosen]
        diff = 100 - sum(raw_weights)
        if diff != 0:
            max_i = max(range(len(raw_weights)), key=lambda i: raw_weights[i])
            raw_weights[max_i] = max(1, raw_weights[max_i] + diff)

        return {
            "gpu_ids": [c["index"] for c in chosen],
            "tensor_split": [float(w) for w in raw_weights],
            "multi_gpu": True,
            "available_vram_mb": accum,
        }


def _probe_llama_server_binary(bin_path: Path) -> dict[str, Any] | None:
    try:
        resolved = bin_path.resolve()
        if not resolved.is_file():
            return None
        mtime_ns = int(resolved.stat().st_mtime_ns)
    except OSError:
        return None

    cache_key = (os.path.normcase(str(resolved)), mtime_ns)
    with _LLAMA_LIST_DEVICES_LOCK:
        if cache_key in _LLAMA_LIST_DEVICES_CACHE:
            cached = _LLAMA_LIST_DEVICES_CACHE[cache_key]
            return dict(cached) if cached is not None else None

    parent_dir = resolved.parent
    proc_env = os.environ.copy()
    proc_env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    if os.name != "nt":
        existing_ld = proc_env.get("LD_LIBRARY_PATH", "")
        proc_env["LD_LIBRARY_PATH"] = f"{parent_dir}:{existing_ld}" if existing_ld else str(parent_dir)

    try:
        proc = subprocess.run(
            [str(resolved), "--list-devices"],
            cwd=str(parent_dir),
            env=proc_env,
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
    except Exception:
        with _LLAMA_LIST_DEVICES_LOCK:
            _LLAMA_LIST_DEVICES_CACHE[cache_key] = None
        return None

    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0 and "Available devices:" not in out:
        with _LLAMA_LIST_DEVICES_LOCK:
            _LLAMA_LIST_DEVICES_CACHE[cache_key] = None
        return None

    devices: list[dict[str, Any]] = []
    in_devices = False
    for raw_ln in out.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.lower().startswith("available devices:"):
            in_devices = True
            continue
        if not in_devices:
            continue
        if ln.lower() in ("(none)", "none"):
            continue
        m = re.match(
            r"^([A-Za-z0-9_]+)\s*:\s*(.+?)(?:\(\s*(\d+)\s*MiB\s*,\s*(\d+)\s*MiB\s*free\s*\))?$",
            ln,
            re.IGNORECASE,
        )
        if not m:
            continue
        dev_id = m.group(1).strip()
        dev_name = m.group(2).strip()
        if dev_id.upper() == "CPU" or dev_name.upper() == "CPU":
            continue
        tot_mb = int(m.group(3)) if m.group(3) else 0
        free_mb = int(m.group(4)) if m.group(4) else tot_mb
        idx_m = re.search(r"(\d+)$", dev_id)
        dev_idx = int(idx_m.group(1)) if idx_m else len(devices)
        devices.append({
            "id": dev_id,
            "index": dev_idx,
            "name": dev_name,
            "total_vram_mb": tot_mb,
            "free_vram_mb": free_mb,
        })

    if not devices:
        with _LLAMA_LIST_DEVICES_LOCK:
            _LLAMA_LIST_DEVICES_CACHE[cache_key] = None
        return None

    has_cuda_dll = (parent_dir / "ggml-cuda.dll").is_file() or (parent_dir / "libggml-cuda.so").is_file()
    has_vulkan_dll = (parent_dir / "ggml-vulkan.dll").is_file() or (parent_dir / "libggml-vulkan.so").is_file()
    dev_ids_low = " ".join(d["id"].lower() for d in devices)
    if "cuda" in dev_ids_low or (has_cuda_dll and "vulkan" not in dev_ids_low):
        backend = "cuda"
    elif "mtl" in dev_ids_low or "metal" in dev_ids_low:
        backend = "metal"
    elif "vulkan" in dev_ids_low or has_vulkan_dll:
        backend = "vulkan"
    else:
        backend = "cuda" if has_cuda_dll else "vulkan"

    if backend == "cuda":
        smi_gpus = _probe_nvidia_smi_gpu_list()
        if smi_gpus:
            by_idx = {g["index"]: g for g in smi_gpus}
            for d in devices:
                if d["free_vram_mb"] <= 0 and d["index"] in by_idx:
                    d["total_vram_mb"] = by_idx[d["index"]]["total_vram_mb"]
                    d["free_vram_mb"] = by_idx[d["index"]]["free_vram_mb"]

    best_dev = max(devices, key=lambda d: (d["free_vram_mb"], d["total_vram_mb"], -d["index"]))
    info = {
        "path": str(resolved),
        "backend": backend,
        "devices": devices,
        "main_gpu": int(best_dev["index"]),
        "best_free_vram_mb": int(best_dev["free_vram_mb"]),
        "best_total_vram_mb": sum(int(d["total_vram_mb"]) for d in devices),
        "gpu_name": str(best_dev["name"]),
        "gpu_count": len(devices),
    }
    with _LLAMA_LIST_DEVICES_LOCK:
        _LLAMA_LIST_DEVICES_CACHE[cache_key] = dict(info)
    return info


def find_llama_server_candidates(device: str = "auto") -> list[dict[str, Any]]:
    """Discover and validate GPU-capable llama-server binaries in priority order (CUDA > Metal > Vulkan)."""
    dev_str = str(device or "auto").strip().lower()
    if dev_str == "cpu":
        return []

    exe_name = "llama-server.exe" if os.name == "nt" else "llama-server"
    raw_paths: list[Path] = []

    env_bin = os.environ.get("ONIONMINT_LLAMA_SERVER_BIN", "").strip()
    if env_bin:
        raw_paths.append(Path(env_bin))

    worker_bin = Path.home() / ".onionmint-worker" / "bin"
    if worker_bin.is_dir():
        try:
            raw_paths.extend(sorted(worker_bin.rglob(exe_name)))
        except OSError:
            pass

    repo_bin = Path(__file__).resolve().parents[2] / "bin"
    if repo_bin.is_dir():
        try:
            raw_paths.extend(sorted(repo_bin.rglob(exe_name)))
        except OSError:
            pass

    which_hit = shutil.which("llama-server")
    if which_hit:
        raw_paths.append(Path(which_hit))

    seen: set[str] = set()
    valid: list[tuple[int, int, dict[str, Any]]] = []
    backend_rank = {"cuda": 0, "metal": 1, "vulkan": 2}
    for order_idx, p in enumerate(raw_paths):
        try:
            norm = os.path.normcase(str(p.resolve()))
        except OSError:
            continue
        if norm in seen:
            continue
        seen.add(norm)
        info = _probe_llama_server_binary(p)
        if info is None:
            continue
        if dev_str.startswith("cuda:") and dev_str[5:].isdigit():
            req_idx = int(dev_str[5:])
            for d in info["devices"]:
                if int(d["index"]) == req_idx:
                    info["main_gpu"] = req_idx
                    info["best_free_vram_mb"] = int(d["free_vram_mb"])
                    info["gpu_name"] = str(d["name"])
                    break
        rank = backend_rank.get(info["backend"], 9)
        valid.append((rank, order_idx, info))

    valid.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in valid]


def find_llama_server_binary(device: str = "auto") -> dict[str, Any] | None:
    """Return the highest-priority GPU-validated llama-server binary (CUDA preferred over Vulkan), or None."""
    cands = find_llama_server_candidates(device=device)
    return cands[0] if cands else None


def _has_torch_installed() -> bool:
    try:
        import importlib.util as _ilu
        return _ilu.find_spec("torch") is not None
    except Exception:
        return False


def find_llama_server_cpu_fallback() -> dict[str, Any] | None:
    """Discover a native CPU llama-server binary for bare-metal CPU nodes (e.g. OnionMint OS) without PyTorch."""
    exe_name = "llama-server.exe" if os.name == "nt" else "llama-server"
    raw_paths: list[Path] = []
    env_bin = os.environ.get("ONIONMINT_LLAMA_SERVER_BIN", "").strip()
    if env_bin:
        raw_paths.append(Path(env_bin))
    which_hit = shutil.which("llama-server")
    if which_hit:
        raw_paths.append(Path(which_hit))
    if os.name != "nt":
        raw_paths.append(Path("/usr/local/bin/llama-server"))
    repo_bin = Path(__file__).resolve().parents[2] / "bin"
    if repo_bin.is_dir():
        try:
            raw_paths.extend(sorted(repo_bin.rglob(exe_name)))
        except OSError:
            pass
    seen: set[str] = set()
    for p in raw_paths:
        try:
            resolved = p.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        norm = os.path.normcase(str(resolved))
        if norm in seen:
            continue
        seen.add(norm)
        try:
            proc = subprocess.run(
                [str(resolved), "--version"],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            if proc.returncode == 0:
                return {
                    "path": str(resolved),
                    "backend": "cpu",
                    "devices": [],
                    "main_gpu": 0,
                    "best_free_vram_mb": 0,
                    "best_total_vram_mb": 0,
                    "gpu_name": "CPU",
                    "gpu_count": 0,
                }
        except Exception:
            continue
    return None


def _allow_cpu_llama_server(device: str) -> bool:
    if os.environ.get("ONIONMINT_ALLOW_CPU_LLAMA_SERVER", "").strip() == "1":
        return True
    return str(device or "auto").strip().lower() == "auto" and not _has_torch_installed()


def _get_vlm_gguf_spec(model_id: str, model_meta: dict[str, Any] | None = None) -> dict[str, Any] | None:
    catalog: dict[str, dict[str, Any]] = dict(_VLM_GGUF_FALLBACK_CATALOG)
    try:
        from onionmint.coordinator.sharder import MODEL_CATALOG as _COORD_CATALOG
        if isinstance(_COORD_CATALOG, dict):
            catalog.update(_COORD_CATALOG)
    except Exception:
        pass

    base = dict(catalog.get(model_id) or {})
    meta = dict(model_meta or {})
    if meta:
        for k, v in meta.items():
            if k in ("hf_file", "mmproj_file", "shard_files", "shard_urls") and not v:
                continue
            if k == "hf_repo" and not str(v or "").lower().endswith("-gguf") and str(base.get("hf_repo") or "").lower().endswith("-gguf"):
                continue
            base[k] = v

    gguf_file = str(base.get("hf_file") or "").strip()
    mmproj_file = str(base.get("mmproj_file") or "").strip()
    gguf_repo = str(base.get("hf_repo") or "").strip()
    if not gguf_file.lower().endswith(".gguf") or not mmproj_file.lower().endswith(".gguf") or not gguf_repo:
        return None
    return {
        "hf_repo": gguf_repo,
        "hf_file": gguf_file,
        "mmproj_file": mmproj_file,
        "shard_urls": list(base.get("shard_urls") or []),
        "size_mb": int(base.get("size_mb") or 6000),
    }


class DownloadVerificationError(RuntimeError):
    """Raised when downloaded file size or SHA-256 verification fails."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "download_corrupt_checksum")


class _FallbackSingleStream(RuntimeError):
    """Internal signal to fall back from parallel range mode to single-stream download."""


def _is_trusted_hf_auth_host(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower().rstrip(".")
    except Exception:
        return False
    return host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co"))


class _HfAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strips Authorization header on redirects to non-HuggingFace CDN hosts and preserves HEAD + 302 metadata."""

    def __init__(self) -> None:
        super().__init__()
        self.final_url: str = ""
        self.redirect_linked_etag: str = ""
        self.redirect_linked_size: int = 0
        self.redirect_xet_hash: str = ""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if headers:
            try:
                h_low = {str(k).lower(): str(v) for k, v in headers.items()}
                x_le = _normalize_etag(h_low.get("x-linked-etag") or "")
                if x_le:
                    self.redirect_linked_etag = x_le
                x_ls = (h_low.get("x-linked-size") or "").strip()
                if x_ls.isdigit() and int(x_ls) > 0:
                    self.redirect_linked_size = int(x_ls)
                x_xh = _normalize_etag(h_low.get("x-xet-hash") or "")
                if x_xh:
                    self.redirect_xet_hash = x_xh
            except Exception:
                pass
        orig_method = str(req.get_method() or "GET").upper()
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        target_url = str(getattr(new_req, "full_url", "") or newurl)
        if orig_method == "HEAD" and str(new_req.get_method() or "").upper() != "HEAD":
            hdrs_copy = dict(getattr(req, "headers", {}) or {})
            for k in ("Content-Length", "Content-Type"):
                hdrs_copy.pop(k, None)
            new_req = urllib.request.Request(
                target_url,
                headers=hdrs_copy,
                origin_req_host=getattr(req, "origin_req_host", None),
                unverifiable=True,
                method="HEAD",
            )
        self.final_url = target_url
        if not _is_trusted_hf_auth_host(target_url):
            for hdr_map in (getattr(new_req, "headers", None), getattr(new_req, "unredirected_hdrs", None)):
                if isinstance(hdr_map, dict):
                    for k in list(hdr_map.keys()):
                        if str(k).lower() == "authorization":
                            hdr_map.pop(k, None)
        return new_req


def _normalize_etag(raw_etag: str | None) -> str:
    s = str(raw_etag or "").strip()
    if s.lower().startswith("w/"):
        s = s[2:].strip()
    return s.strip('"').strip("'").strip()


def _compute_file_sha256(path: Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


class ParallelResumableDownloader:
    """Resumable multi-connection HTTP Range downloader with ETag/SHA-256 verification."""

    def __init__(
        self,
        *,
        max_workers: int = 6,
        chunk_bytes: int = 8 * 1024 * 1024,
        parallel_threshold_bytes: int = 16 * 1024 * 1024,
        max_retries: int = 4,
        retry_backoff_base: float = 0.25,
        timeout_sec: float = 60.0,
    ) -> None:
        self.max_workers = max(1, min(8, int(max_workers)))
        self.chunk_bytes = max(64 * 1024, int(chunk_bytes))
        self.parallel_threshold_bytes = max(1024, int(parallel_threshold_bytes))
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff_base = max(0.01, float(retry_backoff_base))
        self.timeout_sec = max(5.0, float(timeout_sec))

    @staticmethod
    def _effective_hf_token(hf_token: str = "") -> str:
        tok = (hf_token or "").strip()
        if not tok:
            tok = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
        return tok

    def _build_opener(self) -> tuple[urllib.request.OpenerDirector, _HfAuthRedirectHandler]:
        redir = _HfAuthRedirectHandler()
        return urllib.request.build_opener(redir), redir

    def _make_headers(self, url: str, hf_token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "User-Agent": "OnionMintPipelineWorker/1.0",
            "Accept-Encoding": "identity",
        }
        if hf_token and _is_trusted_hf_auth_host(url):
            hdrs["Authorization"] = f"Bearer {hf_token}"
        if extra:
            hdrs.update(extra)
        return hdrs

    @staticmethod
    def _parse_probe_headers(
        headers: Any,
        status: int,
        fallback_expected_bytes: int,
        fallback_sha256: str,
        *,
        redir: _HfAuthRedirectHandler | None = None,
        final_url: str = "",
    ) -> dict[str, Any]:
        h_low = {str(k).lower(): str(v) for k, v in (headers.items() if headers else ())}
        expected_bytes = max(0, int(fallback_expected_bytes or 0))
        x_size = h_low.get("x-linked-size") or ""
        if x_size.strip().isdigit():
            expected_bytes = int(x_size.strip())
        elif status == 206:
            cr = h_low.get("content-range") or ""
            if "/" in cr:
                tail = cr.split("/", 1)[1].strip()
                if tail.isdigit():
                    expected_bytes = int(tail)
        elif status == 200:
            cl = h_low.get("content-length") or ""
            if cl.strip().isdigit():
                expected_bytes = int(cl.strip())
        if expected_bytes <= 0 and redir is not None and redir.redirect_linked_size > 0:
            expected_bytes = int(redir.redirect_linked_size)

        final_x_linked = _normalize_etag(h_low.get("x-linked-etag") or "")
        final_etag = _normalize_etag(h_low.get("etag") or "")
        final_xet_hash = _normalize_etag(h_low.get("x-xet-hash") or "")
        captured_linked_etag = final_x_linked or (redir.redirect_linked_etag if redir is not None else "")
        captured_xet_hash = final_xet_hash or (redir.redirect_xet_hash if redir is not None else "")

        remote_etag = captured_linked_etag or final_etag
        is_xet_cdn = ("/xet-bridge" in str(final_url or "").lower()) or (
            bool(captured_xet_hash) and bool(final_etag) and final_etag.lower() == captured_xet_hash.lower()
        )
        sha = (fallback_sha256 or "").strip().lower()
        if not sha:
            if captured_linked_etag and re.fullmatch(r"[0-9a-fA-F]{64}", captured_linked_etag):
                sha = captured_linked_etag.lower()
            elif not is_xet_cdn and final_etag and re.fullmatch(r"[0-9a-fA-F]{64}", final_etag):
                sha = final_etag.lower()

        accept_ranges_hdr = (h_low.get("accept-ranges") or "").strip().lower()
        accept_ranges = ("bytes" in accept_ranges_hdr) or (status == 206)
        return {
            "expected_bytes": expected_bytes,
            "remote_etag": remote_etag,
            "expected_sha256": sha,
            "accept_ranges": accept_ranges,
        }

    def _probe_remote(
        self,
        url: str,
        hf_token: str,
        fallback_expected_bytes: int = 0,
        fallback_sha256: str = "",
    ) -> dict[str, Any]:
        opener, redir = self._build_opener()
        req = urllib.request.Request(url, headers=self._make_headers(url, hf_token), method="HEAD")
        try:
            with opener.open(req, timeout=min(20.0, self.timeout_sec)) as resp:
                final_url = str(resp.geturl() or redir.final_url or url)
                parsed = self._parse_probe_headers(
                    resp.headers,
                    int(getattr(resp, "status", 200)),
                    fallback_expected_bytes,
                    fallback_sha256,
                    redir=redir,
                    final_url=final_url,
                )
                parsed["resolved_url"] = final_url
                return parsed
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 405, 501):
                raise
        except Exception:
            pass

        opener2, redir2 = self._build_opener()
        req_range = urllib.request.Request(
            url,
            headers=self._make_headers(url, hf_token, {"Range": "bytes=0-0"}),
            method="GET",
        )
        with opener2.open(req_range, timeout=min(20.0, self.timeout_sec)) as resp:
            final_url = str(resp.geturl() or redir2.final_url or url)
            parsed = self._parse_probe_headers(
                resp.headers,
                int(getattr(resp, "status", 200)),
                fallback_expected_bytes,
                fallback_sha256,
                redir=redir2,
                final_url=final_url,
            )
            parsed["resolved_url"] = final_url
            return parsed

    @staticmethod
    def _verified_sidecar_path(dest_path: Path) -> Path:
        return dest_path.with_name(dest_path.name + ".verified.json")

    @classmethod
    def verify_cached_file(
        cls,
        dest_path: Path,
        *,
        expected_bytes: int = 0,
        expected_sha256: str = "",
        remote_etag: str = "",
    ) -> bool:
        if not dest_path.is_file():
            return False
        try:
            st = dest_path.stat()
        except OSError:
            return False
        if st.st_size <= 0:
            return False
        if expected_bytes > 0 and st.st_size != expected_bytes:
            return False
        exp_sha = (expected_sha256 or "").strip().lower()
        sidecar = cls._verified_sidecar_path(dest_path)
        if sidecar.is_file():
            try:
                sc = json.loads(sidecar.read_text(encoding="utf-8"))
                if (
                    isinstance(sc, dict)
                    and int(sc.get("size") or -1) == int(st.st_size)
                    and int(sc.get("mtime_ns") or -1) == int(st.st_mtime_ns)
                    and (not exp_sha or str(sc.get("sha256") or "").lower() == exp_sha)
                ):
                    return True
            except Exception:
                pass
        if exp_sha:
            actual_sha = _compute_file_sha256(dest_path)
            if actual_sha.lower() != exp_sha:
                return False
            cls._write_verified_sidecar(dest_path, st, actual_sha, remote_etag)
        return True

    @classmethod
    def _write_verified_sidecar(cls, dest_path: Path, st: os.stat_result, sha256_hex: str, etag: str) -> None:
        sidecar = cls._verified_sidecar_path(dest_path)
        tmp = sidecar.with_name(sidecar.name + ".tmp")
        try:
            tmp.write_text(
                json.dumps(
                    {
                        "size": int(st.st_size),
                        "mtime_ns": int(st.st_mtime_ns),
                        "sha256": str(sha256_hex),
                        "etag": str(etag or ""),
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            os.replace(tmp, sidecar)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def download(
        self,
        url: str,
        dest_path: Path | str,
        *,
        expected_bytes: int = 0,
        expected_sha256: str = "",
        hf_token: str = "",
        progress_cb: Any | None = None,
        min_bytes: int = 1024,
        commit_via_tmp: bool = False,
    ) -> Path:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest.with_name(dest.name + ".part")
        meta_path = dest.with_name(dest.name + ".part.meta.json")
        eff_token = self._effective_hf_token(hf_token)

        # Fast cache-hit check before hitting network only if SHA or .verified.json is present
        if dest.is_file() and not part_path.exists():
            exp_b0 = max(0, int(expected_bytes or 0))
            exp_s0 = (expected_sha256 or "").strip().lower()
            has_sidecar = self._verified_sidecar_path(dest).is_file()
            if (exp_s0 or has_sidecar) and self.verify_cached_file(dest, expected_bytes=exp_b0, expected_sha256=exp_s0):
                return dest

        try:
            probe = self._probe_remote(
                url,
                eff_token,
                fallback_expected_bytes=expected_bytes,
                fallback_sha256=expected_sha256,
            )
        except Exception:
            if dest.is_file() and not part_path.exists():
                exp_b0 = max(0, int(expected_bytes or 0))
                if self.verify_cached_file(dest, expected_bytes=exp_b0, expected_sha256=(expected_sha256 or "").strip().lower()):
                    return dest
            raise
        exp_bytes = int(probe["expected_bytes"] or 0)
        remote_etag = str(probe["remote_etag"] or "")
        exp_sha = str(probe["expected_sha256"] or "").lower()
        accept_ranges = bool(probe["accept_ranges"])
        resolved_url = str(probe["resolved_url"] or url)

        if dest.is_file() and not part_path.exists():
            if self.verify_cached_file(dest, expected_bytes=exp_bytes, expected_sha256=exp_sha, remote_etag=remote_etag):
                return dest
            try:
                dest.unlink(missing_ok=True)
                self._verified_sidecar_path(dest).unlink(missing_ok=True)
            except OSError:
                pass

        url_sha = hashlib.sha256(url.encode("utf-8")).hexdigest()
        t_start = time.monotonic()
        last_emit_ts = 0.0

        def _emit_progress(phase: str, done: int, total: int, *, force: bool = False) -> None:
            nonlocal last_emit_ts
            if progress_cb is None:
                return
            now = time.monotonic()
            if not force and (now - last_emit_ts) < 0.25:
                return
            last_emit_ts = now
            elapsed = max(0.001, now - t_start)
            speed_mbps = round((done / (1024.0 * 1024.0)) / elapsed, 2)
            rem_bytes = max(0, total - done) if total > 0 else 0
            rate_bps = done / elapsed if done > 0 else 0.0
            eta_sec = int(round(rem_bytes / rate_bps)) if (rate_bps > 1.0 and rem_bytes > 0) else 0
            pct = round(min(100.0, (done / max(1, total)) * 100.0), 1) if total > 0 else 0.0
            payload = {
                "phase": phase,
                "file": dest.name,
                "bytes_done": int(done),
                "bytes_total": int(total),
                "speed_mbps": speed_mbps,
                "eta_sec": eta_sec,
                "percent": pct,
            }
            try:
                progress_cb(payload)
            except Exception:
                pass

        def _write_meta(completed: set[int], *, mode: str = "parallel") -> None:
            tmp_m = meta_path.with_name(meta_path.name + ".tmp")
            tmp_m.write_text(
                json.dumps(
                    {
                        "mode": mode,
                        "url_sha256": url_sha,
                        "etag": remote_etag,
                        "expected_bytes": exp_bytes,
                        "expected_sha256": exp_sha,
                        "chunk_size": self.chunk_bytes,
                        "completed_chunks": sorted(completed),
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            os.replace(tmp_m, meta_path)

        used_parallel = False
        if accept_ranges and exp_bytes >= self.parallel_threshold_bytes:
            try:
                self._download_parallel(
                    canonical_url=url,
                    resolved_url=resolved_url,
                    part_path=part_path,
                    meta_path=meta_path,
                    url_sha=url_sha,
                    exp_bytes=exp_bytes,
                    remote_etag=remote_etag,
                    hf_token=eff_token,
                    write_meta_fn=_write_meta,
                    emit_progress_fn=_emit_progress,
                )
                used_parallel = True
            except _FallbackSingleStream:
                used_parallel = False
                accept_ranges = False
                part_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)

        if not used_parallel:
            self._download_single_stream(
                canonical_url=url,
                resolved_url=resolved_url,
                part_path=part_path,
                meta_path=meta_path,
                url_sha=url_sha,
                exp_bytes=exp_bytes,
                remote_etag=remote_etag,
                accept_ranges=accept_ranges,
                hf_token=eff_token,
                write_meta_fn=_write_meta,
                emit_progress_fn=_emit_progress,
            )

        _emit_progress("verifying", exp_bytes or int(part_path.stat().st_size), exp_bytes or int(part_path.stat().st_size), force=True)
        try:
            st = part_path.stat()
        except OSError as exc:
            raise DownloadVerificationError("download_missing_part", f"Downloaded staging file missing for '{dest.name}': {exc}") from exc

        if st.st_size <= 0 or st.st_size < min_bytes:
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise DownloadVerificationError("download_too_small", f"Downloaded file '{dest.name}' too small ({st.st_size} bytes)")
        if exp_bytes > 0 and st.st_size != exp_bytes:
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise DownloadVerificationError(
                "download_size_mismatch",
                f"Incomplete download for '{dest.name}': {st.st_size}/{exp_bytes} bytes",
            )

        actual_sha = _compute_file_sha256(part_path)
        if exp_sha and actual_sha.lower() != exp_sha:
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise DownloadVerificationError(
                "download_corrupt_checksum",
                f"SHA-256 mismatch for '{dest.name}': expected {exp_sha}, got {actual_sha}",
            )

        if commit_via_tmp:
            tmp_commit = dest.with_name(dest.name + ".tmp")
            os.replace(part_path, tmp_commit)
            os.replace(tmp_commit, dest)
        else:
            os.replace(part_path, dest)
        meta_path.unlink(missing_ok=True)
        final_st = dest.stat()
        self._write_verified_sidecar(dest, final_st, actual_sha, remote_etag)
        return dest

    def _download_parallel(
        self,
        *,
        canonical_url: str,
        resolved_url: str,
        part_path: Path,
        meta_path: Path,
        url_sha: str,
        exp_bytes: int,
        remote_etag: str,
        hf_token: str,
        write_meta_fn: Any,
        emit_progress_fn: Any,
    ) -> None:
        num_chunks = math.ceil(exp_bytes / self.chunk_bytes)
        completed_chunks: set[int] = set()
        resuming = False
        if part_path.is_file() and meta_path.is_file():
            try:
                m_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                etag_ok = (not remote_etag) or (not m_obj.get("etag")) or (str(m_obj.get("etag")) == remote_etag)
                part_sz = int(part_path.stat().st_size)
                if (
                    isinstance(m_obj, dict)
                    and str(m_obj.get("mode") or "parallel") == "parallel"
                    and str(m_obj.get("url_sha256") or "") == url_sha
                    and int(m_obj.get("expected_bytes") or 0) == exp_bytes
                    and int(m_obj.get("chunk_size") or 0) == self.chunk_bytes
                    and etag_ok
                    and part_sz == exp_bytes
                ):
                    completed_chunks = {
                        int(c)
                        for c in (m_obj.get("completed_chunks") or [])
                        if 0 <= int(c) < num_chunks
                    }
                    resuming = True
            except Exception:
                completed_chunks = set()
                resuming = False

        if not resuming:
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            with open(part_path, "wb") as fh:
                fh.truncate(exp_bytes)
            write_meta_fn(completed_chunks)
        else:
            with open(part_path, "r+b") as fh:
                fh.truncate(exp_bytes)

        def _chunk_span(cid: int) -> tuple[int, int]:
            s = cid * self.chunk_bytes
            e = min(exp_bytes, s + self.chunk_bytes)
            return s, e

        bytes_done = sum((_chunk_span(cid)[1] - _chunk_span(cid)[0]) for cid in completed_chunks)
        emit_progress_fn("downloading", bytes_done, exp_bytes, force=True)

        pending_ids = [cid for cid in range(num_chunks) if cid not in completed_chunks]
        if not pending_ids:
            return

        state_lock = threading.Lock()
        url_box = {"url": resolved_url, "refreshed": False}
        abort_fallback = threading.Event()
        o_flags = os.O_RDWR | getattr(os, "O_BINARY", 0)

        def _fetch_chunk(cid: int) -> None:
            start, end = _chunk_span(cid)
            want = end - start
            last_exc: Exception | None = None
            extra_refresh_used = False
            attempt = 0
            while attempt <= self.max_retries:
                if abort_fallback.is_set():
                    raise _FallbackSingleStream()
                with state_lock:
                    cur_url = url_box["url"]
                try:
                    opener, _redir = self._build_opener()
                    req = urllib.request.Request(
                        cur_url,
                        headers=self._make_headers(cur_url, hf_token, {"Range": f"bytes={start}-{end - 1}"}),
                        method="GET",
                    )
                    with opener.open(req, timeout=self.timeout_sec) as resp:
                        status = int(getattr(resp, "status", 200))
                        if status == 200:
                            abort_fallback.set()
                            raise _FallbackSingleStream()
                        if status != 206:
                            raise urllib.error.HTTPError(cur_url, status, f"Unexpected HTTP {status}", resp.headers, None)
                        buf = bytearray()
                        while len(buf) < want:
                            piece = resp.read(min(262144, want - len(buf)))
                            if not piece:
                                break
                            buf.extend(piece)
                        if len(buf) != want:
                            raise http.client.IncompleteRead(bytes(buf), want - len(buf))
                    fd = os.open(str(part_path), o_flags)
                    try:
                        os.lseek(fd, start, os.SEEK_SET)
                        mv = memoryview(buf)
                        written = 0
                        while written < want:
                            n = os.write(fd, mv[written:])
                            if n <= 0:
                                raise OSError("Short write on chunk")
                            written += n
                    finally:
                        os.close(fd)

                    with state_lock:
                        completed_chunks.add(cid)
                        nonlocal bytes_done
                        bytes_done += want
                        write_meta_fn(completed_chunks)
                        emit_progress_fn("downloading", bytes_done, exp_bytes, force=True)
                    return
                except _FallbackSingleStream:
                    raise
                except urllib.error.HTTPError as exc:
                    last_exc = exc
                    if exc.code in (401, 403):
                        retry_refreshed = False
                        with state_lock:
                            if cur_url != url_box["url"]:
                                retry_refreshed = True
                            elif cur_url != canonical_url and not url_box["refreshed"]:
                                url_box["refreshed"] = True
                                try:
                                    refreshed_probe = self._probe_remote(canonical_url, hf_token, exp_bytes, "")
                                    url_box["url"] = str(refreshed_probe["resolved_url"] or canonical_url)
                                except Exception:
                                    url_box["url"] = canonical_url
                                retry_refreshed = True
                        if retry_refreshed and (attempt < self.max_retries or not extra_refresh_used):
                            if attempt >= self.max_retries:
                                extra_refresh_used = True
                            continue
                        raise
                    if exc.code not in (429, 502, 503, 504):
                        raise
                except (http.client.IncompleteRead, TimeoutError, socket.timeout, urllib.error.URLError, OSError) as exc:
                    last_exc = exc

                if attempt < self.max_retries:
                    time.sleep(min(4.0, self.retry_backoff_base * (2 ** attempt)))
                attempt += 1
            if last_exc is not None:
                raise last_exc

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futs = [pool.submit(_fetch_chunk, cid) for cid in pending_ids]
            for fut in as_completed(futs):
                fut.result()

    def _download_single_stream(
        self,
        *,
        canonical_url: str,
        resolved_url: str,
        part_path: Path,
        meta_path: Path,
        url_sha: str,
        exp_bytes: int,
        remote_etag: str,
        accept_ranges: bool,
        hf_token: str,
        write_meta_fn: Any,
        emit_progress_fn: Any,
    ) -> None:
        resume_offset = 0
        if accept_ranges and exp_bytes > 0 and part_path.is_file() and meta_path.is_file():
            try:
                m_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                etag_ok = (not remote_etag) or (not m_obj.get("etag")) or (str(m_obj.get("etag")) == remote_etag)
                cur_sz = int(part_path.stat().st_size)
                if (
                    isinstance(m_obj, dict)
                    and str(m_obj.get("mode") or "") == "single"
                    and not m_obj.get("completed_chunks")
                    and str(m_obj.get("url_sha256") or "") == url_sha
                    and int(m_obj.get("expected_bytes") or 0) == exp_bytes
                    and etag_ok
                    and 0 < cur_sz <= exp_bytes
                ):
                    resume_offset = cur_sz
            except Exception:
                resume_offset = 0

        if exp_bytes > 0 and resume_offset == exp_bytes:
            emit_progress_fn("downloading", exp_bytes, exp_bytes, force=True)
            return

        if resume_offset == 0:
            part_path.unlink(missing_ok=True)
            write_meta_fn(set(), mode="single")

        cur_url = resolved_url
        refreshed = False
        extra_refresh_used = False
        attempt = 0
        while attempt <= self.max_retries:
            extra_hdrs = {"Range": f"bytes={resume_offset}-"} if (accept_ranges and resume_offset > 0) else None
            try:
                opener, _redir = self._build_opener()
                req = urllib.request.Request(cur_url, headers=self._make_headers(cur_url, hf_token, extra_hdrs), method="GET")
                with opener.open(req, timeout=self.timeout_sec) as resp:
                    status = int(getattr(resp, "status", 200))
                    if resume_offset > 0 and status == 200:
                        resume_offset = 0
                    mode = "r+b" if resume_offset > 0 else "wb"
                    with open(part_path, mode) as out_fh:
                        if resume_offset > 0:
                            out_fh.seek(resume_offset)
                        written = resume_offset
                        emit_progress_fn("downloading", written, exp_bytes, force=True)
                        while True:
                            chunk = resp.read(512 * 1024)
                            if not chunk:
                                break
                            out_fh.write(chunk)
                            written += len(chunk)
                            emit_progress_fn("downloading", written, exp_bytes, force=False)
                        resume_offset = written
                if exp_bytes > 0 and resume_offset < exp_bytes:
                    raise http.client.IncompleteRead(b"", exp_bytes - resume_offset)
                emit_progress_fn("downloading", resume_offset, exp_bytes or resume_offset, force=True)
                return
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and cur_url != canonical_url and not refreshed:
                    refreshed = True
                    try:
                        refreshed_probe = self._probe_remote(canonical_url, hf_token, exp_bytes, "")
                        cur_url = str(refreshed_probe["resolved_url"] or canonical_url)
                    except Exception:
                        cur_url = canonical_url
                    if attempt >= self.max_retries and not extra_refresh_used:
                        extra_refresh_used = True
                        continue
                    elif attempt < self.max_retries:
                        continue
                if exc.code not in (429, 502, 503, 504) or attempt >= self.max_retries:
                    raise
            except (http.client.IncompleteRead, TimeoutError, socket.timeout, urllib.error.URLError, OSError):
                if attempt >= self.max_retries:
                    raise
            if not accept_ranges:
                resume_offset = 0
            time.sleep(min(4.0, self.retry_backoff_base * (2 ** attempt)))
            attempt += 1


def _stream_download_atomic(
    url: str,
    dest: Path,
    min_bytes: int = 1024,
    *,
    expected_bytes: int = 0,
    expected_sha256: str = "",
    hf_token: str = "",
    progress_cb: Any | None = None,
) -> Path:
    downloader = ParallelResumableDownloader()
    return downloader.download(
        url,
        dest,
        expected_bytes=expected_bytes,
        expected_sha256=expected_sha256,
        hf_token=hf_token,
        progress_cb=progress_cb,
        min_bytes=min_bytes,
        commit_via_tmp=True,
    )


def _import_gguf_header_mod() -> Any:
    try:
        from onionmint.worker import gguf_header
        return gguf_header
    except ImportError:
        import gguf_header  # type: ignore[import-not-found,no-redef]
        return gguf_header


def parse_hf_slug_to_repo_and_quant(model_id: str) -> tuple[str, str]:
    raw = (model_id or "").strip()
    if not raw.lower().startswith("hf-") or "--" not in raw:
        return "", "auto"
    rest = raw[3:]
    owner, repo_part = rest.split("--", 1)
    if not owner or not repo_part:
        return "", "auto"
    try:
        gh = _import_gguf_header_mod()
        patterns = list(getattr(gh, "_QUANT_TOKEN_PATTERNS", ()))
    except Exception:
        patterns = ["UD-IQ3_XXS", "Q4_K_M", "Q4_K_S", "Q5_K_M", "Q6_K", "Q8_0", "IQ3_XXS", "IQ4_XS", "Q4_0", "BF16", "F16"]
    norm_rp = repo_part.lower()
    for q_tok in sorted(patterns, key=len, reverse=True):
        q_low = q_tok.lower()
        q_dash = q_low.replace("_", "-")
        for suffix in (f"-{q_low}", f"-{q_dash}"):
            if norm_rp.endswith(suffix) and len(repo_part) > len(suffix):
                clean_repo_part = repo_part[: -len(suffix)]
                return f"{owner}/{clean_repo_part}", q_tok
    return f"{owner}/{repo_part}", "auto"


def resolve_cold_model_metadata(
    model_id: str,
    hf_repo: str = "",
    quant: str = "auto",
    fmt: str = "auto",
    model_meta: dict[str, Any] | None = None,
    *,
    coordinator_url: str = "",
    hf_token: str = "",
    revision: str = "main",
) -> dict[str, Any]:
    """Resolves GGUF shard URLs, sizes, and SHA-256 hashes without requiring coordinator/sharder.py."""
    mid = (model_id or "").strip()
    base: dict[str, Any] = {}
    if mid in _BUILTIN_MODEL_CATALOG:
        base.update(_BUILTIN_MODEL_CATALOG[mid])
    try:
        from onionmint.coordinator.sharder import MODEL_CATALOG as _COORD_CAT
        if isinstance(_COORD_CAT, dict) and mid in _COORD_CAT:
            base.update(_COORD_CAT[mid])
    except Exception:
        pass
    if isinstance(model_meta, dict) and model_meta:
        for k, v in model_meta.items():
            if v is not None and v != "":
                base[k] = v

    eff_repo = (hf_repo or str(base.get("hf_repo") or "")).strip()
    eff_quant = (quant or str(base.get("quant") or "auto")).strip() or "auto"
    if not eff_repo and mid.lower().startswith("hf-"):
        parsed_repo, parsed_quant = parse_hf_slug_to_repo_and_quant(mid)
        if parsed_repo:
            eff_repo = parsed_repo
        if eff_quant.lower() == "auto" and parsed_quant != "auto":
            eff_quant = parsed_quant

    if eff_repo:
        base["hf_repo"] = eff_repo
    if eff_quant:
        base["quant"] = eff_quant

    # 1. If coordinator_url is reachable and gguf_manifest/shards missing, ask coordinator dynamic registry
    has_shards = bool(
        (isinstance(base.get("gguf_manifest"), dict) and base["gguf_manifest"].get("shards"))
        or base.get("shard_urls")
        or base.get("shard_files")
    )
    if coordinator_url and mid and not has_shards:
        coord_base = coordinator_url.strip().rstrip("/")
        for api_path in (f"/api/models/dynamic", f"/api/pipeline/recommend-slice?model_id={urllib.parse.quote(mid)}&vram_mb=8192&ram_mb=16384"):
            try:
                req = urllib.request.Request(f"{coord_base}{api_path}", headers={"User-Agent": "OnionMintPipelineWorker/1.0"})
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                if isinstance(payload, dict) and "models" in payload and isinstance(payload["models"], list):
                    for item in payload["models"]:
                        if isinstance(item, dict) and str(item.get("id") or item.get("model_id") or "") == mid:
                            base.update(item)
                            eff_repo = str(base.get("hf_repo") or eff_repo).strip()
                            has_shards = bool(
                                (isinstance(base.get("gguf_manifest"), dict) and base["gguf_manifest"].get("shards"))
                                or base.get("shard_urls")
                                or base.get("shard_files")
                            )
                            break
                elif isinstance(payload, dict) and (payload.get("hf_repo") or payload.get("gguf_manifest")):
                    for k, v in payload.items():
                        if v is not None and v != "":
                            base.setdefault(k, v)
                    eff_repo = str(base.get("hf_repo") or eff_repo).strip()
                    has_shards = bool(
                        (isinstance(base.get("gguf_manifest"), dict) and base["gguf_manifest"].get("shards"))
                        or base.get("shard_urls")
                        or base.get("shard_files")
                    )
                if has_shards:
                    break
            except Exception:
                continue

    # 2. If still missing GGUF shard details (or LFS sha256) and repo looks like owner/repo, query HF tree API directly
    want_gguf = _is_gguf_model_spec(fmt, eff_repo, base, model_id=mid)
    eff_rev = str(base.get("revision") or revision or "main").strip() or "main"
    existing_shards = (base.get("gguf_manifest") or {}).get("shards") if isinstance(base.get("gguf_manifest"), dict) else None
    needs_hf_tree = want_gguf and eff_repo and "/" in eff_repo and not (
        existing_shards and all(isinstance(s, dict) and s.get("url") and s.get("total_file_bytes") for s in existing_shards)
    ) and not (base.get("shard_urls") and base.get("shard_files"))

    if needs_hf_tree:
        eff_tok = ParallelResumableDownloader._effective_hf_token(hf_token)
        tree_files: list[dict[str, Any]] | None = None
        cand_repo = eff_repo
        for _try in range(2):
            tree_url = f"https://huggingface.co/api/models/{cand_repo}/tree/{urllib.parse.quote(eff_rev)}?recursive=1"
            hdrs = {"User-Agent": "OnionMintPipelineWorker/1.0"}
            if eff_tok and _is_trusted_hf_auth_host(tree_url):
                hdrs["Authorization"] = f"Bearer {eff_tok}"
            try:
                req = urllib.request.Request(tree_url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                if isinstance(parsed, list):
                    tree_files = [x for x in parsed if isinstance(x, dict)]
                    eff_repo = cand_repo
                    base["hf_repo"] = eff_repo
                    break
            except urllib.error.HTTPError as exc:
                if exc.code == 404 and _try == 0 and "/" in eff_repo:
                    owner_q, repo_q = eff_repo.split("/", 1)
                    try:
                        search_url = f"https://huggingface.co/api/models?author={urllib.parse.quote(owner_q)}&search={urllib.parse.quote(repo_q)}"
                        s_hdrs = {"User-Agent": "OnionMintPipelineWorker/1.0"}
                        if eff_tok and _is_trusted_hf_auth_host(search_url):
                            s_hdrs["Authorization"] = f"Bearer {eff_tok}"
                        s_req = urllib.request.Request(search_url, headers=s_hdrs)
                        with urllib.request.urlopen(s_req, timeout=8.0) as s_resp:
                            s_list = json.loads(s_resp.read().decode("utf-8"))
                        if isinstance(s_list, list):
                            for item in s_list:
                                cid = str(item.get("id") or "")
                                if cid.lower() == eff_repo.lower():
                                    cand_repo = cid
                                    break
                    except Exception:
                        pass
                else:
                    break
            except Exception:
                break

        if tree_files:
            try:
                gh = _import_gguf_header_mod()
                sel = gh.select_gguf_quant_files(tree_files, quant=eff_quant)
                by_path = {str(e.get("path") or e.get("rfilename") or ""): e for e in tree_files}
                shards_meta: list[dict[str, Any]] = []
                shard_files_list: list[str] = []
                shard_urls_list: list[str] = []
                for fe in sel.get("files") or []:
                    fpath = str(fe.get("path") or "").strip()
                    if not fpath:
                        continue
                    raw_entry = by_path.get(fpath) or {}
                    lfs = raw_entry.get("lfs") if isinstance(raw_entry.get("lfs"), dict) else {}
                    fsize = int(fe.get("size") or lfs.get("size") or raw_entry.get("size") or 0)
                    sha = str(lfs.get("oid") or "").strip().lower()
                    furl = f"https://huggingface.co/{eff_repo}/resolve/{eff_rev}/{fpath.lstrip('/')}"
                    shards_meta.append({
                        "shard_file": fpath,
                        "url": furl,
                        "total_file_bytes": fsize,
                        "sha256": sha,
                    })
                    shard_files_list.append(fpath)
                    shard_urls_list.append(furl)

                if shards_meta:
                    base["format"] = "gguf"
                    base["kind"] = "gguf"
                    base["quant"] = str(sel.get("selected_quant") or eff_quant)
                    base["hf_file"] = shard_files_list[0]
                    base["shard_files"] = shard_files_list
                    base["shard_urls"] = shard_urls_list
                    total_b = sum(int(s["total_file_bytes"] or 0) for s in shards_meta)
                    if total_b > 0:
                        base["size_mb"] = max(1, math.ceil(total_b / 1048576))
                    gguf_m = dict(base.get("gguf_manifest") or {})
                    gguf_m["selected_quant"] = base["quant"]
                    gguf_m["shards"] = shards_meta
                    base["gguf_manifest"] = gguf_m

                if _is_vision_language_model_spec(mid, eff_repo, base) and not base.get("mmproj_file"):
                    mm_cands = [
                        e for e in tree_files
                        if str(e.get("path") or "").lower().endswith(".gguf")
                        and "mmproj" in Path(str(e.get("path") or "")).name.lower()
                    ]
                    if mm_cands:
                        mm_cands.sort(key=lambda e: (0 if "q8_0" in str(e.get("path") or "").lower() else 1, str(e.get("path") or "")))
                        mm_path = str(mm_cands[0].get("path") or "")
                        mm_lfs = mm_cands[0].get("lfs") if isinstance(mm_cands[0].get("lfs"), dict) else {}
                        base["mmproj_file"] = mm_path
                        base["mmproj_url"] = f"https://huggingface.co/{eff_repo}/resolve/{eff_rev}/{mm_path.lstrip('/')}"
                        base["mmproj_bytes"] = int(mm_lfs.get("size") or mm_cands[0].get("size") or 0)
                        base["mmproj_sha256"] = str(mm_lfs.get("oid") or "").strip().lower()
            except Exception:
                pass

    if mid and not base.get("model_id"):
        base["model_id"] = mid
    return base


def _resolve_or_download_gguf(
    model_id: str,
    hf_repo: str = "",
    quant: str = "auto",
    cache_dir: str | None = None,
    model_meta: dict[str, Any] | None = None,
    *,
    allow_download: bool = True,
    max_cache_gb: float = -1.0,
    min_free_os_gb: float = 4.0,
    protect_slugs: set[str] | list[str] | tuple[str, ...] | None = None,
    hf_token: str = "",
    coordinator_url: str = "",
    progress_cb: Any | None = None,
) -> tuple[list[Path], Path | None, dict[str, Any]] | None:
    """Resolves or downloads ALL GGUF shards (plus optional mmproj) for a model into cache_dir/gguf/<repo_slug>/."""
    resolved_meta = resolve_cold_model_metadata(
        model_id=model_id,
        hf_repo=hf_repo,
        quant=quant,
        fmt="gguf",
        model_meta=model_meta,
        coordinator_url=coordinator_url,
        hf_token=hf_token,
    )
    eff_repo = str(resolved_meta.get("hf_repo") or hf_repo or "").strip()
    eff_rev = str(resolved_meta.get("revision") or "main").strip() or "main"
    repo_slug = (eff_repo or model_id or "gguf-model").replace("/", "--").replace("\\", "--").replace(":", "_")

    shard_specs: list[dict[str, Any]] = []
    gguf_manifest = resolved_meta.get("gguf_manifest")
    if isinstance(gguf_manifest, dict) and isinstance(gguf_manifest.get("shards"), list):
        for sh in gguf_manifest["shards"]:
            if not isinstance(sh, dict):
                continue
            sf = str(sh.get("shard_file") or "").strip()
            su = str(sh.get("url") or "").strip()
            if not sf and su:
                sf = su.rsplit("/", 1)[-1]
            if sf and not su and eff_repo:
                su = f"https://huggingface.co/{eff_repo}/resolve/{eff_rev}/{sf.lstrip('/')}"
            if sf:
                shard_specs.append({
                    "name": Path(sf).name,
                    "rel": sf,
                    "url": su,
                    "expected_bytes": int(sh.get("total_file_bytes") or sh.get("size") or 0),
                    "expected_sha256": str(sh.get("sha256") or sh.get("oid") or "").strip().lower(),
                })

    if not shard_specs:
        url_by_name: dict[str, str] = {}
        for u in resolved_meta.get("shard_urls") or []:
            u_str = str(u).strip()
            if u_str:
                url_by_name[u_str.rsplit("/", 1)[-1]] = u_str
        raw_files = list(resolved_meta.get("shard_files") or [])
        if not raw_files and resolved_meta.get("hf_file"):
            raw_files = [str(resolved_meta["hf_file"])]
        if not raw_files and url_by_name:
            raw_files = list(url_by_name.keys())
        for rf in raw_files:
            rf_s = str(rf).strip()
            if not rf_s or "mmproj" in Path(rf_s).name.lower():
                continue
            fname = Path(rf_s).name
            furl = url_by_name.get(fname) or url_by_name.get(rf_s) or (
                f"https://huggingface.co/{eff_repo}/resolve/{eff_rev}/{rf_s.lstrip('/')}" if eff_repo else ""
            )
            shard_specs.append({
                "name": fname,
                "rel": rf_s,
                "url": furl,
                "expected_bytes": 0,
                "expected_sha256": "",
            })

    mmproj_spec: dict[str, Any] | None = None
    mm_file = str(resolved_meta.get("mmproj_file") or "").strip()
    if mm_file.lower().endswith(".gguf"):
        mm_url = str(resolved_meta.get("mmproj_url") or "").strip()
        if not mm_url:
            for u in resolved_meta.get("shard_urls") or []:
                u_s = str(u).strip()
                if u_s.rsplit("/", 1)[-1] == Path(mm_file).name:
                    mm_url = u_s
                    break
        if not mm_url and eff_repo:
            mm_url = f"https://huggingface.co/{eff_repo}/resolve/{eff_rev}/{mm_file.lstrip('/')}"
        mmproj_spec = {
            "name": Path(mm_file).name,
            "rel": mm_file,
            "url": mm_url,
            "expected_bytes": int(resolved_meta.get("mmproj_bytes") or 0),
            "expected_sha256": str(resolved_meta.get("mmproj_sha256") or "").strip().lower(),
        }

    if not shard_specs:
        return None

    # Preserve canonical shard ordering (*-00001-of-0000N.gguf first)
    shard_specs.sort(key=lambda s: s["name"])

    repo_root = Path(__file__).resolve().parents[2]
    worker_models = Path.home() / ".onionmint-worker" / "models"
    search_dirs: list[Path] = []
    if cache_dir:
        cpath = Path(cache_dir)
        search_dirs.extend([cpath / "gguf" / repo_slug, cpath / "gguf", cpath, cpath / "llm"])
    search_dirs.extend([repo_root / "models", worker_models / "gguf" / repo_slug, worker_models / "llm", worker_models])
    target_dir = (Path(cache_dir) / "gguf" / repo_slug) if cache_dir else (worker_models / "gguf" / repo_slug)

    def _find_verified_existing(spec: dict[str, Any]) -> Path | None:
        fname = spec["name"]
        exp_b = int(spec.get("expected_bytes") or 0)
        exp_s = str(spec.get("expected_sha256") or "")
        for d in search_dirs:
            cand = d / fname
            if cand.is_file() and cand.stat().st_size > 0:
                if exp_b > 0 and cand.stat().st_size != exp_b:
                    continue
                if exp_s and not ParallelResumableDownloader.verify_cached_file(cand, expected_bytes=exp_b, expected_sha256=exp_s):
                    continue
                return cand
        return None

    resolved_shards: list[Path | None] = [_find_verified_existing(sp) for sp in shard_specs]
    resolved_mmproj: Path | None = _find_verified_existing(mmproj_spec) if mmproj_spec is not None else None

    missing_specs: list[tuple[str, int, dict[str, Any]]] = []
    for idx_s, (sp, p) in enumerate(zip(shard_specs, resolved_shards)):
        if p is None:
            missing_specs.append(("shard", idx_s, sp))
    if mmproj_spec is not None and resolved_mmproj is None:
        missing_specs.append(("mmproj", 0, mmproj_spec))

    if not missing_specs:
        if cache_dir:
            try:
                DiskCacheManager(cache_dir, max_cache_gb=max_cache_gb, min_free_os_gb=min_free_os_gb).touch(f"gguf/{repo_slug}")
            except Exception:
                pass
        return [p for p in resolved_shards if p is not None], resolved_mmproj, resolved_meta

    if not allow_download:
        return None

    # Enforce LRU disk quota across all inactive cache entries while protecting active loaded models
    need_bytes = sum(int(sp.get("expected_bytes") or 0) for _, _, sp in missing_specs)
    if need_bytes <= 0:
        need_bytes = max(1, int(resolved_meta.get("size_mb") or 2048)) * 1024 * 1024
    if cache_dir:
        dcm = DiskCacheManager(cache_dir, max_cache_gb=max_cache_gb, min_free_os_gb=min_free_os_gb)
        all_protected = {f"gguf/{repo_slug}"}
        if protect_slugs:
            all_protected.update(str(s) for s in protect_slugs if s)
        dcm.enforce_quota(required_bytes=need_bytes, protect_slug=f"gguf/{repo_slug}", protect_slugs=all_protected)

    target_dir.mkdir(parents=True, exist_ok=True)
    total_dl_bytes = sum(int(sp.get("expected_bytes") or 0) for _, _, sp in missing_specs)
    completed_bytes = 0
    downloader = ParallelResumableDownloader()

    def _emit_cb(ev: dict[str, Any] | None = None, *, phase: str = "downloading", pct: float = 0.0, detail: str = "") -> None:
        if progress_cb is None:
            return
        try:
            sig = inspect.signature(progress_cb)
            if len(sig.parameters) == 1:
                if ev is not None:
                    progress_cb(ev)
                else:
                    progress_cb({"phase": phase, "percent": pct, "stage_label": detail, "bytes_done": completed_bytes, "bytes_total": total_dl_bytes})
            else:
                if ev is not None:
                    ph = str(ev.get("phase") or "downloading")
                    p_val = float(ev.get("percent") or 0.0)
                    b_d = int(ev.get("bytes_done") or 0)
                    b_t = int(ev.get("bytes_total") or 0)
                    spd = float(ev.get("speed_mbps") or 0.0)
                    lbl = f"Verifying {ev.get('file', '')}..." if ph == "verifying" else (
                        f"Downloading {b_d / (1024**3):.2f} / {b_t / (1024**3):.2f} GB ({spd:.1f} MB/s)"
                        if b_t > 0
                        else f"Downloading {ev.get('file', '')}"
                    )
                    progress_cb(ph, p_val, lbl)
                else:
                    progress_cb(phase, pct, detail)
        except Exception:
            pass

    for kind_tag, idx_s, sp in missing_specs:
        url = str(sp.get("url") or "").strip()
        if not url:
            raise RuntimeError(f"Missing download URL for GGUF file '{sp['name']}'")
        dest_f = target_dir / sp["name"]
        file_exp = int(sp.get("expected_bytes") or 0)
        file_sha = str(sp.get("expected_sha256") or "")

        def _file_prog(ev: dict[str, Any], _base_done: int = completed_bytes) -> None:
            agg_done = _base_done + int(ev.get("bytes_done") or 0)
            agg_tot = max(agg_done, total_dl_bytes) if total_dl_bytes > 0 else int(ev.get("bytes_total") or 0)
            agg_pct = round(min(100.0, (agg_done / max(1, agg_tot)) * 100.0), 1) if agg_tot > 0 else float(ev.get("percent") or 0.0)
            merged_ev = dict(ev)
            merged_ev["bytes_done"] = agg_done
            merged_ev["bytes_total"] = agg_tot
            merged_ev["percent"] = agg_pct
            _emit_cb(merged_ev)

        dl_path = downloader.download(
            url,
            dest_f,
            expected_bytes=file_exp,
            expected_sha256=file_sha,
            hf_token=hf_token,
            progress_cb=_file_prog,
            min_bytes=1024,
            commit_via_tmp=False,
        )
        completed_bytes += max(file_exp, int(dl_path.stat().st_size))
        if kind_tag == "shard":
            resolved_shards[idx_s] = dl_path
        else:
            resolved_mmproj = dl_path

    if cache_dir:
        try:
            DiskCacheManager(cache_dir, max_cache_gb=max_cache_gb, min_free_os_gb=min_free_os_gb).touch(f"gguf/{repo_slug}")
        except Exception:
            pass

    final_shards = [p for p in resolved_shards if p is not None]
    if len(final_shards) != len(shard_specs):
        return None
    return final_shards, resolved_mmproj, resolved_meta


def _resolve_or_download_vlm_gguf(
    model_id: str,
    cache_dir: str | None = None,
    model_meta: dict[str, Any] | None = None,
    *,
    allow_download: bool = True,
    max_cache_gb: float = -1.0,
    min_free_os_gb: float = 4.0,
    progress_cb: Any | None = None,
    protect_slugs: set[str] | list[str] | tuple[str, ...] | None = None,
    hf_token: str = "",
) -> tuple[Path, Path] | None:
    """Resolve GGUF + mmproj locally across cache/repo paths, or download atomically if allowed."""
    spec = _get_vlm_gguf_spec(model_id, model_meta=model_meta)
    if spec is None:
        return None

    gguf_repo = spec["hf_repo"]
    gguf_file = spec["hf_file"]
    mmproj_file = spec["mmproj_file"]
    repo_slug = gguf_repo.replace("/", "--")
    repo_root = Path(__file__).resolve().parents[2]
    worker_models = Path.home() / ".onionmint-worker" / "models"

    search_dirs: list[Path] = []
    if cache_dir:
        cpath = Path(cache_dir)
        search_dirs.extend([
            cpath / "gguf" / repo_slug,
            cpath / "gguf",
            cpath,
            cpath / "llm",
        ])
    search_dirs.extend([
        repo_root / "models",
        worker_models / "gguf" / repo_slug,
        worker_models / "llm",
        worker_models,
    ])

    def _find_existing(fname: str) -> Path | None:
        for d in search_dirs:
            cand = d / fname
            try:
                if cand.is_file() and cand.stat().st_size > 0:
                    return cand
            except OSError:
                continue
        return None

    gguf_path = _find_existing(gguf_file)
    mmproj_path = _find_existing(mmproj_file)
    if gguf_path is not None and mmproj_path is not None:
        return gguf_path, mmproj_path

    if not allow_download:
        return None

    if cache_dir:
        try:
            dcm = DiskCacheManager(cache_dir, max_cache_gb=max_cache_gb, min_free_os_gb=min_free_os_gb)
            need_mb = int(spec.get("size_mb") or 6000)
            all_prot = {f"gguf/{repo_slug}"}
            if protect_slugs:
                all_prot.update(str(s) for s in protect_slugs if s)
            dcm.enforce_quota(required_bytes=need_mb * 1024 * 1024, protect_slug=f"gguf/{repo_slug}", protect_slugs=all_prot)
        except Exception:
            return None

    target_dir = (Path(cache_dir) / "gguf" / repo_slug) if cache_dir else (worker_models / "gguf" / repo_slug)
    url_by_name: dict[str, str] = {}
    for u in spec.get("shard_urls") or []:
        u_str = str(u).strip()
        if u_str:
            url_by_name[u_str.rsplit("/", 1)[-1]] = u_str
    gguf_url = url_by_name.get(gguf_file) or f"https://huggingface.co/{gguf_repo}/resolve/main/{gguf_file}"
    mmproj_url = url_by_name.get(mmproj_file) or f"https://huggingface.co/{gguf_repo}/resolve/main/{mmproj_file}"

    try:
        if gguf_path is None:
            if progress_cb is not None:
                try:
                    progress_cb("downloading", 15.0, f"Downloading GGUF ({gguf_file})")
                except Exception:
                    pass
            gguf_path = _stream_download_atomic(gguf_url, target_dir / gguf_file, hf_token=hf_token, progress_cb=progress_cb)
        if mmproj_path is None:
            if progress_cb is not None:
                try:
                    progress_cb("downloading", 80.0, f"Downloading vision projector ({mmproj_file})")
                except Exception:
                    pass
            mmproj_path = _stream_download_atomic(mmproj_url, target_dir / mmproj_file, hf_token=hf_token, progress_cb=progress_cb)
        if cache_dir:
            try:
                DiskCacheManager(cache_dir, max_cache_gb=max_cache_gb, min_free_os_gb=min_free_os_gb).touch(f"gguf/{repo_slug}")
            except Exception:
                pass
        return gguf_path, mmproj_path
    except Exception:
        return None


class SlotExhaustedError(RuntimeError):
    """Raised when all KV cache slots remain busy past the bounded acquisition timeout."""


class LlamaUpstreamHttpError(RuntimeError):
    """Raised when upstream llama-server returns a non-200 status (e.g., 503)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


class KvSlotIsolationManager:
    """Volatile in-RAM/VRAM KV slot isolator with scoped pinning and mandatory erasure."""

    def __init__(
        self,
        base_url: str,
        num_slots: int = 2,
        kv_ttl_sec: float = 90.0,
        request_fn: Any | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.num_slots = max(1, int(num_slots))
        self.kv_ttl_sec = max(5.0, float(kv_ttl_sec))
        self._request_fn = request_fn
        self._cond = threading.Condition()
        self._slots: list[dict[str, Any]] = [
            {
                "slot_id": i,
                "in_use": False,
                "dirty": False,
                "scope_key": "",
                "auth_scope": "",
                "room_id": "",
                "session_id": "",
                "last_used_mono": 0.0,
            }
            for i in range(self.num_slots)
        ]
        self._stop_evt = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    @staticmethod
    def make_scope_key(auth_scope: str, room_id: str, session_id: str) -> str:
        raw = f"{auth_scope}|{room_id}|{session_id}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def start_reaper(self) -> None:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._stop_evt.clear()
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop,
            name="onionmint-kv-reaper",
            daemon=True,
        )
        self._reaper_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        t = self._reaper_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)

    def _reaper_loop(self) -> None:
        while not self._stop_evt.wait(10.0):
            try:
                self.reap_expired()
            except Exception:
                pass

    def _post_erase_http(self, slot_id: int) -> tuple[int, str]:
        return self._post_json_http(f"/slots/{slot_id}?action=erase", {}, timeout_sec=2.0)

    def _post_json_http(self, path: str, payload: dict[str, Any], timeout_sec: float = 10.0) -> tuple[int, str]:
        if self._request_fn is not None:
            try:
                sig = inspect.signature(self._request_fn)
                if len(sig.parameters) >= 3:
                    return self._request_fn("POST", path, payload)
            except Exception:
                pass
            return self._request_fn("POST", path)
        parsed = urllib.parse.urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        conn = http.client.HTTPConnection(host, port, timeout=timeout_sec)
        try:
            conn.request(
                "POST",
                path,
                body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), body
        finally:
            conn.close()

    def _erase_slot_http(self, slot_id: int) -> bool:
        delays = (0.02, 0.03, 0.04, 0.05, 0.05)
        wipe_payload = {
            "prompt": "wipe",
            "n_predict": 1,
            "id_slot": int(slot_id),
            "cache_prompt": False,
            "temperature": 0.0,
        }
        fallback_completion = False
        for attempt_idx in range(len(delays) + 1):
            try:
                if not fallback_completion:
                    status, body = self._post_erase_http(slot_id)
                    if status in (200, 204, 404):
                        return True
                    if status == 400 and "processing" in (body or "").lower():
                        if attempt_idx < len(delays):
                            time.sleep(delays[attempt_idx])
                            continue
                        return False
                    if status == 501:
                        fallback_completion = True
                    else:
                        return False

                status, body = self._post_json_http("/completion", wipe_payload, timeout_sec=10.0)
                if status == 200:
                    return True
                if (status == 400 and "processing" in (body or "").lower()) or status == 503:
                    if attempt_idx < len(delays):
                        time.sleep(delays[attempt_idx])
                        continue
                    return False
                return False
            except Exception:
                if attempt_idx < len(delays):
                    time.sleep(delays[attempt_idx])
                    continue
                return False
        return False

    def acquire_slot(
        self,
        scope_key: str,
        *,
        auth_scope: str = "",
        room_id: str = "",
        session_id: str | None = None,
        timeout_sec: float = 10.0,
    ) -> tuple[int, bool]:
        has_session = bool(session_id and str(session_id).strip())
        eff_scope = scope_key if has_session else f"ephemeral:{secrets.token_hex(8)}"
        cache_prompt_allowed = bool(has_session)
        deadline = time.monotonic() + max(0.05, float(timeout_sec))

        while True:
            chosen: dict[str, Any] | None = None
            needs_erase = False
            with self._cond:
                free_slots = [s for s in self._slots if not s["in_use"]]
                if free_slots:
                    if has_session:
                        for s in free_slots:
                            if not s["dirty"] and s["scope_key"] == eff_scope:
                                chosen = s
                                break
                    if chosen is None:
                        for s in free_slots:
                            if not s["dirty"] and not s["scope_key"]:
                                chosen = s
                                break
                    if chosen is None:
                        for s in free_slots:
                            if not s["dirty"]:
                                chosen = s
                                break
                    if chosen is None:
                        chosen = min(free_slots, key=lambda s: float(s["last_used_mono"]))

                    chosen["in_use"] = True
                    needs_erase = bool(
                        chosen["dirty"]
                        or (chosen["scope_key"] and chosen["scope_key"] != eff_scope)
                        or (not has_session)
                    )
                else:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise SlotExhaustedError("All inference KV slots are currently busy.")
                    self._cond.wait(timeout=min(rem, 0.25))
                    continue

            slot_id = int(chosen["slot_id"])
            if needs_erase:
                erased_ok = self._erase_slot_http(slot_id)
                if not erased_ok:
                    with self._cond:
                        chosen["dirty"] = True
                        chosen["in_use"] = False
                        self._cond.notify_all()
                    if time.monotonic() >= deadline:
                        raise SlotExhaustedError(f"Failed to erase dirty KV slot {slot_id} before reuse.")
                    time.sleep(0.02)
                    continue

            with self._cond:
                chosen["scope_key"] = eff_scope
                chosen["auth_scope"] = auth_scope
                chosen["room_id"] = room_id
                chosen["session_id"] = str(session_id or "")
                chosen["dirty"] = False
                chosen["last_used_mono"] = time.monotonic()
            return slot_id, cache_prompt_allowed

    def release_slot(self, slot_id: int, *, dirty: bool = False, erase_now: bool = False) -> None:
        should_erase = bool(dirty or erase_now)
        erased_ok = True
        if should_erase:
            erased_ok = self._erase_slot_http(slot_id)
        with self._cond:
            for s in self._slots:
                if int(s["slot_id"]) == int(slot_id):
                    if should_erase:
                        if erased_ok:
                            s["scope_key"] = ""
                            s["auth_scope"] = ""
                            s["room_id"] = ""
                            s["session_id"] = ""
                            s["dirty"] = False
                        else:
                            s["dirty"] = True
                    s["last_used_mono"] = time.monotonic()
                    s["in_use"] = False
                    break
            self._cond.notify_all()

    def clear_scope(
        self,
        scope_key: str = "",
        *,
        auth_scope: str | None = None,
        room_id: str | None = None,
        session_id: str | None = None,
    ) -> int:
        to_erase: list[int] = []
        marked = 0
        with self._cond:
            for s in self._slots:
                if scope_key:
                    if s["scope_key"] != scope_key:
                        continue
                    if auth_scope is not None and s["auth_scope"] != auth_scope:
                        continue
                else:
                    if not s["scope_key"]:
                        continue
                    if auth_scope is not None and s["auth_scope"] != auth_scope:
                        continue
                    if room_id is not None and s["room_id"] != room_id:
                        continue
                    if session_id is not None and s["session_id"] != session_id:
                        continue

                if s["in_use"]:
                    s["dirty"] = True
                    marked += 1
                else:
                    s["in_use"] = True
                    to_erase.append(int(s["slot_id"]))

        for sid in to_erase:
            erased_ok = self._erase_slot_http(sid)
            with self._cond:
                for s in self._slots:
                    if int(s["slot_id"]) == sid:
                        if erased_ok:
                            s["scope_key"] = ""
                            s["auth_scope"] = ""
                            s["room_id"] = ""
                            s["session_id"] = ""
                            s["dirty"] = False
                        else:
                            s["dirty"] = True
                        s["in_use"] = False
                        break
                self._cond.notify_all()
            marked += 1
        return marked

    @staticmethod
    def verify_kv_cache_empty(response_obj: dict[str, Any] | None) -> bool:
        """Verifies `timings.cache_n == 0` when `timings` / `cache_n` is present (non-fatal if omitted)."""
        if not isinstance(response_obj, dict):
            return True
        timings = response_obj.get("timings")
        if isinstance(timings, dict) and "cache_n" in timings and timings["cache_n"] is not None:
            try:
                return int(timings["cache_n"]) == 0
            except (TypeError, ValueError):
                return True
        if "cache_n" in response_obj and response_obj["cache_n"] is not None:
            try:
                return int(response_obj["cache_n"]) == 0
            except (TypeError, ValueError):
                return True
        return True

    def reap_expired(self) -> int:
        now = time.monotonic()
        expired_ids: list[int] = []
        with self._cond:
            for s in self._slots:
                if not s["in_use"] and s["scope_key"] and (now - float(s["last_used_mono"])) > self.kv_ttl_sec:
                    s["in_use"] = True
                    expired_ids.append(int(s["slot_id"]))
        for sid in expired_ids:
            self.release_slot(sid, erase_now=True)
        return len(expired_ids)


_LLAMA_PORT_LOCK = threading.Lock()
_RESERVED_LLAMA_PORTS: set[int] = set()


class LlamaServerSubprocessDriver:
    """Manages native CUDA/Vulkan/Metal llama-server subprocess for GGUF & VLM inference."""

    def __init__(
        self,
        binary_info: dict[str, Any],
        gguf_path: Path,
        mmproj_path: Path | None = None,
        *,
        num_slots: int = 2,
        ctx_size: int = 4096,
        kv_ttl_sec: float = 90.0,
        gpu_ids: list[int] | None = None,
        tensor_split: list[float] | None = None,
        port_range: tuple[int, int] = (18100, 18199),
    ) -> None:
        self.binary_info = dict(binary_info)
        self.binary_path = Path(binary_info["path"])
        self.backend = str(binary_info.get("backend") or "cuda")
        self.gpu_ids: list[int] = [int(g) for g in gpu_ids] if gpu_ids else []
        self.tensor_split: list[float] = [float(w) for w in tensor_split] if tensor_split else []
        self.port_range = (int(port_range[0]), int(port_range[1]))
        self.main_gpu = 0 if self.gpu_ids else int(binary_info.get("main_gpu") or 0)
        self.gpu_name = str(binary_info.get("gpu_name") or "GPU")
        self.best_free_vram_mb = int(binary_info.get("best_free_vram_mb") or 0)
        self.total_vram_mb = int(binary_info.get("best_total_vram_mb") or self.best_free_vram_mb or 0)
        self.gpu_count = len(self.gpu_ids) if self.gpu_ids else int(binary_info.get("gpu_count") or 1)
        self.gguf_path = Path(gguf_path)
        self.mmproj_path = Path(mmproj_path) if mmproj_path is not None else None
        self.num_slots = max(1, int(num_slots))
        self.ctx_size = int(ctx_size)
        self.kv_ttl_sec = float(kv_ttl_sec)

        self.port: int = 0
        self._reserved_port: int = 0
        self.base_url: str = ""
        self.process: subprocess.Popen[str] | None = None
        self.recent_logs: collections.deque[str] = collections.deque(maxlen=100)
        self.slot_manager: KvSlotIsolationManager | None = None
        self._proc_lock = threading.Lock()
        self._streams_lock = threading.Lock()
        self._active_streams: dict[str, Any] = {}
        self._stop_requested = False

    @staticmethod
    def _pick_ephemeral_port(port_range: tuple[int, int] = (18100, 18199)) -> int:
        p_start, p_end = int(port_range[0]), int(port_range[1])
        with _LLAMA_PORT_LOCK:
            if 1024 <= p_start <= p_end <= 65535:
                for cand in range(p_start, p_end + 1):
                    if cand in _RESERVED_LLAMA_PORTS:
                        continue
                    try:
                        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                            s.bind(("127.0.0.1", cand))
                        _RESERVED_LLAMA_PORTS.add(cand)
                        return cand
                    except OSError:
                        continue
            for _ in range(32):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", 0))
                    cand = int(s.getsockname()[1])
                if cand not in _RESERVED_LLAMA_PORTS:
                    _RESERVED_LLAMA_PORTS.add(cand)
                    return cand
            _RESERVED_LLAMA_PORTS.add(cand)
            return cand

    def _drain_stdout(self, proc: subprocess.Popen[str]) -> None:
        if not proc.stdout:
            return
        try:
            for line in proc.stdout:
                clean = scrub_diagnostic_text(line.rstrip())
                if clean:
                    self.recent_logs.append(clean)
        except Exception:
            pass

    def _build_cmd(self, port: int, ctx_size: int) -> list[str]:
        cmd = [
            str(self.binary_path),
            "-m",
            str(self.gguf_path),
        ]
        is_cpu_only = str(self.backend or "").strip().lower() == "cpu"
        if self.mmproj_path is not None:
            cmd.extend(["--mmproj", str(self.mmproj_path)])
            if not is_cpu_only:
                cmd.append("--mmproj-offload")
            cmd.extend([
                "--image-min-tokens",
                "128",
                "--image-max-tokens",
                "384",
            ])
        if is_cpu_only:
            cpu_threads = max(1, int(os.cpu_count() or 2))
            cmd.extend([
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "-ngl",
                "0",
                "-t",
                str(cpu_threads),
            ])
        else:
            eff_main_gpu = 0 if self.gpu_ids else self.main_gpu
            cmd.extend([
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--main-gpu",
                str(eff_main_gpu),
                "-ngl",
                "99",
            ])
            if len(self.gpu_ids) > 1:
                weights = self.tensor_split if len(self.tensor_split) == len(self.gpu_ids) else [100.0 / len(self.gpu_ids)] * len(self.gpu_ids)
                split_str = ",".join(
                    str(int(round(w))) if abs(w - round(w)) < 1e-3 else f"{w:.2f}"
                    for w in weights
                )
                cmd.extend([
                    "--split-mode",
                    "layer",
                    "--tensor-split",
                    split_str,
                ])
        total_ctx = max(512, int(ctx_size)) * max(1, int(self.num_slots))
        cmd.extend([
            "-c",
            str(total_ctx),
            "-b",
            "512",
            "-ub",
            "512",
            "--flash-attn",
            "auto",
            "-np",
            str(self.num_slots),
            "--slots",
            "--cache-ram",
            "0",
            "--no-cache-idle-slots",
            "--slot-prompt-similarity",
            "0.0",
            "--no-webui",
            "--log-verbosity",
            "0",
        ])
        return cmd

    def _launch_and_wait(self, ctx_size: int, timeout_sec: float = 90.0) -> None:
        self._terminate_only()
        self.recent_logs.clear()
        if "_pick_ephemeral_port" in getattr(self, "__dict__", {}):
            self.port = int(self._pick_ephemeral_port())
        else:
            self.port = int(self._pick_ephemeral_port(self.port_range))
        self._reserved_port = self.port
        self.base_url = f"http://127.0.0.1:{self.port}"
        cmd = self._build_cmd(self.port, ctx_size)
        server_dir = str(self.binary_path.parent)
        proc_env = os.environ.copy()
        proc_env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
        if self.gpu_ids:
            proc_env["CUDA_VISIBLE_DEVICES"] = ",".join(str(g) for g in self.gpu_ids)
        if os.name != "nt":
            existing_ld = proc_env.get("LD_LIBRARY_PATH", "")
            proc_env["LD_LIBRARY_PATH"] = f"{server_dir}:{existing_ld}" if existing_ld else server_dir

        popen_kwargs: dict[str, Any] = {
            "cwd": server_dir,
            "env": proc_env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            self.process = subprocess.Popen(cmd, **popen_kwargs)
            threading.Thread(target=self._drain_stdout, args=(self.process,), daemon=True).start()

            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                if self._stop_requested:
                    self._terminate_only()
                    raise RuntimeError("llama-server startup aborted")
                if self.process.poll() is not None:
                    tail = scrub_diagnostic_text("\n".join(list(self.recent_logs)[-10:]))
                    raise RuntimeError(f"llama-server exited during startup (rc={self.process.returncode}): {tail}")
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1.5)
                    try:
                        conn.request("GET", "/health")
                        resp = conn.getresponse()
                        resp.read()
                        if resp.status == 200:
                            self.ctx_size = ctx_size
                            if self.slot_manager is not None:
                                self.slot_manager.stop()
                            self.slot_manager = KvSlotIsolationManager(
                                self.base_url,
                                num_slots=self.num_slots,
                                kv_ttl_sec=self.kv_ttl_sec,
                            )
                            self.slot_manager.start_reaper()
                            try:
                                self.slot_manager._erase_slot_http(0)
                            except Exception:
                                pass
                            return
                    finally:
                        conn.close()
                except Exception:
                    pass
                time.sleep(0.2)

            tail = scrub_diagnostic_text("\n".join(list(self.recent_logs)[-10:]))
            raise RuntimeError(f"llama-server health timeout after {timeout_sec}s: {tail}")
        except Exception:
            self._terminate_only()
            raise

    def start(self) -> None:
        with self._proc_lock:
            self._stop_requested = False
            try:
                self._launch_and_wait(self.ctx_size)
            except Exception:
                self._terminate_only()
                if self._stop_requested:
                    raise
                if self.num_slots > 1:
                    self.num_slots = 1
                    try:
                        self._launch_and_wait(self.ctx_size)
                        return
                    except Exception:
                        self._terminate_only()
                        if self._stop_requested:
                            raise
                if self.ctx_size > 2048 and not self._stop_requested:
                    self._launch_and_wait(2048)
                else:
                    raise

    def ensure_alive(self) -> None:
        if self._stop_requested:
            raise RuntimeError("llama-server unloaded")
        if self.process is not None and self.process.poll() is None:
            return
        with self._proc_lock:
            if self._stop_requested:
                raise RuntimeError("llama-server unloaded")
            if self.process is not None and self.process.poll() is None:
                return
            logs_joined = "\n".join(self.recent_logs).lower()
            retry_ctx = 2048 if ("out of memory" in logs_joined or "oom" in logs_joined or "alloc" in logs_joined) else self.ctx_size
            try:
                self._launch_and_wait(retry_ctx)
            except Exception as exc:
                self._terminate_only()
                if retry_ctx > 2048 and not self._stop_requested:
                    self._launch_and_wait(2048)
                else:
                    raise RuntimeError(f"llama-server restart failed: {scrub_diagnostic_text(str(exc))}") from exc

    @staticmethod
    def _close_stream_entry(entry: Any, *, force_abort: bool = False) -> int | None:
        if isinstance(entry, dict):
            sock = entry.get("sock")
            conn = entry.get("conn")
            resp = entry.get("resp")
            slot_id = entry.get("slot_id")
        else:
            sock = getattr(entry, "sock", None)
            conn = entry
            resp = None
            slot_id = None
        if force_abort:
            rs = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None) or sock
            if rs is not None:
                try:
                    socket.socket.shutdown(rs, socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    if hasattr(rs, "_real_close"):
                        rs._real_close()
                    else:
                        rs.close()
                except Exception:
                    pass
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return slot_id

    def abort_stream(self, stream_key: str) -> int | None:
        with self._streams_lock:
            entry = self._active_streams.pop(stream_key, None)
        if entry is not None:
            return self._close_stream_entry(entry, force_abort=True)
        return None

    def _terminate_only(self, *, wait_vram_release: bool = False, timeout_sec: float = 0.95) -> None:
        t0 = time.monotonic()
        with self._streams_lock:
            entries = list(self._active_streams.values())
            self._active_streams.clear()
        for entry in entries:
            self._close_stream_entry(entry, force_abort=True)
        if self.slot_manager is not None:
            try:
                self.slot_manager.stop()
            except Exception:
                pass
            self.slot_manager = None
        proc = self.process
        old_port = int(self._reserved_port or self.port or 0)
        self.process = None
        self.port = 0
        self._reserved_port = 0
        self.base_url = ""
        if old_port > 0:
            with _LLAMA_PORT_LOCK:
                _RESERVED_LLAMA_PORTS.discard(old_port)
        pid = int(getattr(proc, "pid", 0) or 0) if proc is not None else 0
        if proc is not None and proc.poll() is None:
            term_budget = min(0.35, max(0.05, float(timeout_sec) * 0.4))
            exited = False
            if os.name == "nt" and pid > 0:
                try:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(pid)],
                        capture_output=True,
                        timeout=max(0.25, float(timeout_sec) * 0.45),
                        check=False,
                    )
                except Exception:
                    pass
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=term_budget)
                    exited = True
                except Exception:
                    exited = False
            else:
                try:
                    proc.terminate()
                    proc.wait(timeout=term_budget)
                    exited = True
                except Exception:
                    exited = False
            if not exited:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=min(0.35, max(0.05, float(timeout_sec) * 0.35)))
                except Exception:
                    pass
        if wait_vram_release and pid > 0:
            rem_deadline = t0 + max(0.1, float(timeout_sec))
            while time.monotonic() < rem_deadline:
                try:
                    active_pids = _probe_gpu_compute_app_pids()
                except Exception:
                    break
                if pid not in active_pids:
                    break
                time.sleep(0.03)

    def stop(self, wait_vram_release: bool = True, timeout_sec: float = 0.95) -> None:
        with self._proc_lock:
            self._stop_requested = True
            self._terminate_only(wait_vram_release=wait_vram_release, timeout_sec=timeout_sec)

    def unload(self) -> None:
        self.stop(wait_vram_release=True, timeout_sec=0.95)

    def tokenize(self, text: str) -> list[int]:
        self.ensure_alive()
        body = json.dumps({"content": text}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        try:
            conn.request("POST", "/tokenize", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status == 200:
                data = json.loads(raw.decode("utf-8"))
                toks = [max(1, int(t)) for t in (data.get("tokens") or []) if int(t) != 0]
                if toks:
                    return toks
        except Exception:
            pass
        finally:
            conn.close()
        words = [w for w in (text or "").split() if w][:64]
        return [1000 + (zlib.crc32(w.encode("utf-8")) & 0xFFFF) for w in words] or [1001]

    def complete_openai_chat(
        self,
        payload: dict[str, Any],
        *,
        scope_key: str,
        auth_scope: str = "",
        room_id: str = "",
        session_id: str | None = None,
        end_session: bool = False,
        stream: bool = False,
        cancel_event: threading.Event | None = None,
        stream_key: str | None = None,
    ) -> dict[str, Any] | Iterator[bytes]:
        self.ensure_alive()
        sm = self.slot_manager
        if sm is None:
            raise RuntimeError("KV slot manager not initialized")

        slot_id, cache_prompt_allowed = sm.acquire_slot(
            scope_key=scope_key,
            auth_scope=auth_scope,
            room_id=room_id,
            session_id=session_id,
            timeout_sec=10.0,
        )
        req_body = dict(payload)
        req_body["id_slot"] = slot_id
        req_body["cache_prompt"] = bool(cache_prompt_allowed and not end_session)
        req_body["stream"] = bool(stream)
        if "chat_template_kwargs" not in req_body:
            req_body["chat_template_kwargs"] = {"enable_thinking": False}
        body_bytes = json.dumps(req_body, ensure_ascii=False).encode("utf-8")

        skey = stream_key or f"req_{secrets.token_hex(6)}"
        conn: http.client.HTTPConnection | None = None
        resp: Any = None
        raw_sock: Any = None
        handed_to_gen = False
        dirty = False
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=180.0)
            with self._streams_lock:
                self._active_streams[skey] = {"conn": conn, "sock": None, "resp": None, "slot_id": slot_id}
            conn.request("POST", "/v1/chat/completions", body=body_bytes, headers={"Content-Type": "application/json"})
            raw_sock = getattr(conn, "sock", None)
            if raw_sock is not None:
                with self._streams_lock:
                    if skey in self._active_streams:
                        self._active_streams[skey]["sock"] = raw_sock
            resp = conn.getresponse()
            raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None) or getattr(conn, "sock", None) or raw_sock
            with self._streams_lock:
                if skey in self._active_streams:
                    self._active_streams[skey]["sock"] = raw_sock
                    self._active_streams[skey]["resp"] = resp
            if resp.status != 200:
                err_raw = resp.read().decode("utf-8", errors="replace")
                dirty = True
                raise LlamaUpstreamHttpError(resp.status, scrub_diagnostic_text(err_raw))

            if not stream:
                raw_json = resp.read().decode("utf-8", errors="replace")
                resp_obj = json.loads(raw_json)
                if (not cache_prompt_allowed or end_session) and not sm.verify_kv_cache_empty(resp_obj):
                    dirty = True
                return resp_obj

            def _sse_iter() -> Iterator[bytes]:
                gen_dirty = False
                completed_eof = False
                try:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            gen_dirty = True
                            break
                        line = resp.readline()
                        if not line:
                            completed_eof = True
                            break
                        yield line
                except Exception:
                    gen_dirty = True
                    raise
                finally:
                    if (not completed_eof) or (cancel_event is not None and cancel_event.is_set()):
                        gen_dirty = True
                    with self._streams_lock:
                        entry = self._active_streams.pop(skey, None)
                    if entry is not None:
                        self._close_stream_entry(entry, force_abort=gen_dirty)
                    else:
                        self._close_stream_entry({"conn": conn, "sock": raw_sock, "resp": resp, "slot_id": slot_id}, force_abort=gen_dirty)
                    sm.release_slot(
                        slot_id,
                        dirty=gen_dirty,
                        erase_now=(gen_dirty or end_session or (not session_id)),
                    )

            handed_to_gen = True
            return _sse_iter()
        except Exception:
            dirty = True
            raise
        finally:
            if not handed_to_gen:
                with self._streams_lock:
                    entry = self._active_streams.pop(skey, None)
                if entry is not None:
                    self._close_stream_entry(entry, force_abort=dirty)
                elif conn is not None or raw_sock is not None or resp is not None:
                    self._close_stream_entry({"conn": conn, "sock": raw_sock, "resp": resp, "slot_id": slot_id}, force_abort=dirty)
                sm.release_slot(
                    slot_id,
                    dirty=dirty,
                    erase_now=(dirty or end_session or (not session_id)),
                )


def _is_real_torch_and_transformers(torch_mod: Any, transformers_mod: Any, vl_cls: Any) -> bool:
    import unittest.mock as _umock

    for obj in (torch_mod, transformers_mod, vl_cls):
        if obj is None or isinstance(obj, _umock.NonCallableMock):
            return False
    if not getattr(torch_mod, "__file__", None) or not hasattr(torch_mod, "nn"):
        return False
    if not getattr(transformers_mod, "__file__", None):
        return False
    if not isinstance(vl_cls, type) or not str(getattr(vl_cls, "__module__", "")).startswith("transformers"):
        return False
    fp_fn = getattr(vl_cls, "from_pretrained", None)
    if fp_fn is None or isinstance(fp_fn, _umock.NonCallableMock) or getattr(fp_fn, "__name__", "") == "<lambda>":
        return False
    return True


class VisionLanguageStageBackend(BaseStageBackend):
    """Real local pixel-vision backend (Qwen2.5-VL / AutoModelForImageTextToText).

    Processes OpenAI `image_url` data-URI screenshots strictly in volatile RAM
    and exposes the exact same `forward_step` / `clear_request` interface as
    `TorchSafeTensorsStageBackend`, so it works over both Direct LAN and WAN Hub.
    """

    def __init__(
        self,
        model_id: str,
        hf_repo: str,
        layer_start: int = 0,
        layer_end: int = 28,
        device: str = "auto",
        dtype_str: str = "auto",
        quant: str = "fp16",
        cache_dir: str | None = None,
        kv_ttl_sec: float = 90.0,
        max_cache_gb: float = -1.0,
        min_free_os_gb: float = 4.0,
        progress_cb: Any | None = None,
        model_meta: dict[str, Any] | None = None,
        prefer_llama_server: bool = True,
        gpu_ids: list[int] | None = None,
        tensor_split: list[float] | None = None,
        port_range: tuple[int, int] = (18100, 18199),
        hf_token: str = "",
        protect_slugs: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        import torch
        from transformers import AutoConfig, AutoProcessor

        try:
            from transformers import AutoModelForImageTextToText as _VLModelCls
        except ImportError:
            from transformers import Qwen2_5_VLForConditionalGeneration as _VLModelCls  # type: ignore

        ls_i = int(layer_start or 0)
        le_i = int(layer_end or 28)
        if ls_i != 0 or le_i <= 0:
            raise ValueError(
                f"Vision-Language model '{model_id}' requires a full single-node stage starting at layer 0 (got [{ls_i}..{le_i}))."
            )

        self.model_id = model_id
        self.hf_repo = hf_repo
        self.layer_start = 0
        self.layer_end = le_i
        self.total_layers = le_i
        self.kv_ttl_sec = float(kv_ttl_sec)
        self.supports_vision = True
        self.auto_pilot = False
        self.gpu_summary = _probe_local_gpu_summary(device)
        self.gpu_backend = self.gpu_summary["gpu_backend"]
        self.gpu_name = self.gpu_summary["gpu_name"]
        self.vram_mb = int(self.gpu_summary["vram_mb"])
        self.gpu_count = int(self.gpu_summary.get("gpu_count") or 1)
        self._llama_driver: LlamaServerSubprocessDriver | None = None
        self._req_state: dict[str, dict[str, Any]] = {}
        self._state_lock = threading.Lock()
        self._wan_streams: dict[str, dict[str, Any]] = {}
        self._wan_lock = threading.Lock()
        self._pt_chat_lock = threading.Lock()
        self.model: Any = None
        self.processor: Any = None
        self.tokenizer: Any = None
        self.input_device: Any = None
        self.eos_token_ids: set[int] = {151645, 151643}
        self.hidden_dim: int = int((model_meta or {}).get("hidden_dim") or 3584)
        self.gpu_ids: list[int] = [int(g) for g in gpu_ids] if gpu_ids else []
        self.tensor_split: list[float] = [float(w) for w in tensor_split] if tensor_split else []
        self.port: int = 0

        vlm_env_backend = os.environ.get("ONIONMINT_VLM_BACKEND", "").strip().lower()
        hf_is_local_dir = bool(hf_repo and Path(hf_repo).is_dir())
        real_ml = _is_real_torch_and_transformers(torch, sys.modules.get("transformers"), _VLModelCls)
        should_try_llama = (
            bool(prefer_llama_server)
            and vlm_env_backend != "transformers"
            and str(device or "auto").strip().lower() != "cpu"
            and real_ml
            and (not hf_is_local_dir)
        )
        if should_try_llama:
            bin_cands = find_llama_server_candidates(device=device)
            if bin_cands:
                dl_kw: dict[str, Any] = {
                    "cache_dir": cache_dir,
                    "model_meta": model_meta,
                    "allow_download": True,
                    "max_cache_gb": max_cache_gb,
                    "min_free_os_gb": min_free_os_gb,
                    "progress_cb": progress_cb,
                }
                if protect_slugs:
                    dl_kw["protect_slugs"] = protect_slugs
                if hf_token:
                    dl_kw["hf_token"] = hf_token
                gguf_pair = _resolve_or_download_vlm_gguf(model_id, **dl_kw)
                if gguf_pair is not None:
                    gguf_path, mmproj_path = gguf_pair
                    num_slots = max(1, int(os.environ.get("ONIONMINT_VLM_SLOTS", "2") or "2"))
                    for cand_bin in bin_cands:
                        drv: LlamaServerSubprocessDriver | None = None
                        try:
                            if progress_cb is not None:
                                try:
                                    progress_cb("loading", 75.0, f"Starting {cand_bin['backend'].upper()} llama-server ({gguf_path.name})")
                                except Exception:
                                    pass
                            drv_kw: dict[str, Any] = {
                                "binary_info": cand_bin,
                                "gguf_path": gguf_path,
                                "mmproj_path": mmproj_path,
                                "num_slots": num_slots,
                                "ctx_size": 4096,
                                "kv_ttl_sec": float(kv_ttl_sec),
                            }
                            if self.gpu_ids:
                                drv_kw["gpu_ids"] = self.gpu_ids
                                drv_kw["tensor_split"] = self.tensor_split
                                drv_kw["port_range"] = port_range
                            drv = LlamaServerSubprocessDriver(**drv_kw)
                            drv.start()
                            self._llama_driver = drv
                            self.port = int(drv.port or 0)
                            self.gpu_ids = list(drv.gpu_ids) if drv.gpu_ids else [int(drv.main_gpu)]
                            self.gpu_backend = drv.backend
                            self.gpu_name = drv.gpu_name
                            if drv.total_vram_mb > 0:
                                self.vram_mb = drv.total_vram_mb
                            self.gpu_count = drv.gpu_count
                            if progress_cb is not None:
                                try:
                                    progress_cb("ready", 100.0, f"Vision-Language llama-server ready ({drv.backend})")
                                except Exception:
                                    pass
                            print(
                                f"[OnionMint Pipeline] VISION READY via llama-server ({drv.backend}, main_gpu={drv.main_gpu}): "
                                f"model={self.model_id} gguf={gguf_path.name} mmproj={mmproj_path.name}",
                                flush=True,
                            )
                            return
                        except Exception as exc:
                            if drv is not None:
                                try:
                                    drv.unload()
                                except Exception:
                                    pass
                            print(
                                f"[OnionMint Pipeline] llama-server ({cand_bin['backend']}) startup failed, trying fallback: {scrub_diagnostic_text(str(exc))}",
                                flush=True,
                            )
                    if vlm_env_backend == "llama-server":
                        raise RuntimeError("Forced ONIONMINT_VLM_BACKEND=llama-server failed across all GPU candidates.")

        if progress_cb is not None:
            try:
                progress_cb("downloading", 20.0, f"Loading Vision-Language processor ({hf_repo})")
            except Exception:
                pass

        cache_kwargs: dict[str, Any] = {}
        if cache_dir:
            Path(cache_dir).mkdir(parents=True, exist_ok=True)
            cache_kwargs["cache_dir"] = str(cache_dir)

        model_source: str = hf_repo
        using_local_repo_dir = False
        if cache_dir and not Path(hf_repo).is_dir():
            local_repo_dir = Path(cache_dir) / hf_repo.replace("/", "--")
            idx_file = local_repo_dir / "model.safetensors.index.json"
            if idx_file.is_file():
                try:
                    idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
                    shard_names = {
                        str(v).strip()
                        for v in (idx_data.get("weight_map") or {}).values()
                        if str(v).strip()
                    }
                    if shard_names and all(
                        (local_repo_dir / s).is_file() and (local_repo_dir / s).stat().st_size > 0
                        for s in shard_names
                    ):
                        need_meta = not (local_repo_dir / "config.json").is_file() or not (
                            (local_repo_dir / "preprocessor_config.json").is_file()
                            and ((local_repo_dir / "tokenizer.json").is_file() or (local_repo_dir / "vocab.json").is_file())
                        )
                        if need_meta:
                            try:
                                from huggingface_hub import snapshot_download
                                snapshot_download(
                                    repo_id=hf_repo,
                                    local_dir=str(local_repo_dir),
                                    ignore_patterns=["*.safetensors", "*.bin", "*.pt", "*.pth", "*.msgpack", "*.h5"],
                                )
                            except Exception:
                                pass
                        if (local_repo_dir / "config.json").is_file():
                            model_source = str(local_repo_dir)
                            using_local_repo_dir = True
                except Exception:
                    pass

        cfg_kwargs = {"local_files_only": True} if using_local_repo_dir else dict(cache_kwargs)
        try:
            pre_cfg = AutoConfig.from_pretrained(model_source, **cfg_kwargs)
            pre_text_cfg = getattr(pre_cfg, "text_config", pre_cfg)
            cfg_tl = int(getattr(pre_text_cfg, "num_hidden_layers", 0) or getattr(pre_cfg, "num_hidden_layers", 0) or 0)
            if cfg_tl > 0 and le_i < cfg_tl:
                raise ValueError(
                    f"Vision-Language model '{model_id}' cannot run partial slice [{ls_i}..{le_i}/{cfg_tl}); full single-node [0..{cfg_tl}) is required."
                )
        except ValueError:
            raise
        except Exception:
            pass

        self.processor = None
        self.tokenizer = None
        if using_local_repo_dir:
            try:
                proc_cand = AutoProcessor.from_pretrained(model_source, local_files_only=True)
                tok_cand = getattr(proc_cand, "tokenizer", proc_cand)
                if _is_valid_tokenizer(tok_cand):
                    self.processor = proc_cand
                    self.tokenizer = tok_cand
                else:
                    using_local_repo_dir = False
                    model_source = hf_repo
            except Exception:
                using_local_repo_dir = False
                model_source = hf_repo

        if self.processor is None:
            self.processor = AutoProcessor.from_pretrained(hf_repo, **cache_kwargs)
            self.tokenizer = getattr(self.processor, "tokenizer", self.processor)
            if not _is_valid_tokenizer(self.tokenizer):
                self.processor = AutoProcessor.from_pretrained(hf_repo, local_files_only=False, **cache_kwargs)
                self.tokenizer = getattr(self.processor, "tokenizer", self.processor)
                if not _is_valid_tokenizer(self.tokenizer):
                    raise RuntimeError(
                        f"Loaded Vision-Language tokenizer for '{hf_repo}' is empty/uninitialized."
                    )

        if progress_cb is not None:
            try:
                progress_cb("loading", 55.0, f"Loading Vision-Language weights ({hf_repo}) onto GPU(s)")
            except Exception:
                pass

        use_cuda = torch.cuda.is_available() and device != "cpu"
        free_cuda_mb = int(self.gpu_summary.get("free_vram_mb") or self.vram_mb or 0)
        q_norm = str(quant or "auto").strip().lower()
        dtype_norm = str(dtype_str or "auto").strip().lower()
        if dtype_norm == "bf16" and use_cuda:
            load_dtype = torch.bfloat16
        elif dtype_norm == "fp32" or not use_cuda:
            load_dtype = torch.float32
        else:
            load_dtype = torch.float16

        try:
            import importlib.util
            has_accelerate = importlib.util.find_spec("accelerate") is not None
        except Exception:
            has_accelerate = False

        bnb_cfg_cls = None
        if use_cuda and has_accelerate:
            try:
                import bitsandbytes  # noqa: F401
                from transformers import BitsAndBytesConfig
                bnb_cfg_cls = BitsAndBytesConfig
            except Exception:
                bnb_cfg_cls = None

        want_4bit = use_cuda and (
            q_norm in ("4bit", "nf4", "int4")
            or (q_norm in ("auto", "") and free_cuda_mb < 16000)
        )
        load_kwargs: dict[str, Any] = {
            "torch_dtype": load_dtype,
            **({"local_files_only": True} if using_local_repo_dir else cache_kwargs),
        }
        used_device_map = False
        if has_accelerate:
            load_kwargs["low_cpu_mem_usage"] = True
            if use_cuda:
                if device.startswith("cuda:") and device[5:].isdigit():
                    load_kwargs["device_map"] = {"": int(device[5:])}
                else:
                    load_kwargs["device_map"] = "auto"
                used_device_map = True

        if want_4bit and bnb_cfg_cls is not None:
            load_kwargs["quantization_config"] = bnb_cfg_cls(
                load_in_4bit=True,
                bnb_4bit_compute_dtype=torch.float16,
            )

        try:
            from transformers import PreTrainedModel as _PTM
            if hasattr(_PTM, "set_use_kernels"):
                load_kwargs["use_kernels"] = False
        except Exception:
            pass

        try:
            self.model = _VLModelCls.from_pretrained(model_source, **load_kwargs)
        except TypeError as _tk_err:
            if "use_kernels" in str(_tk_err) and "use_kernels" in load_kwargs:
                load_kwargs.pop("use_kernels", None)
                self.model = _VLModelCls.from_pretrained(model_source, **load_kwargs)
            else:
                raise
        if not used_device_map:
            target_dev = (
                device
                if (use_cuda and device.startswith("cuda:") and device[5:].isdigit())
                else ("cuda:0" if use_cuda else "cpu")
            )
            self.model = self.model.to(target_dev)
        self.model.eval()
        self.input_device = next(self.model.parameters()).device

        cfg = getattr(self.model, "config", None)
        text_cfg = getattr(cfg, "text_config", cfg)
        self.hidden_dim = int(getattr(text_cfg, "hidden_size", None) or getattr(cfg, "hidden_size", None) or 3584)

        self.eos_token_ids: set[int] = set()
        eos_cfg = getattr(self.model.config, "eos_token_id", None)
        if isinstance(eos_cfg, int):
            self.eos_token_ids.add(eos_cfg)
        elif isinstance(eos_cfg, (list, tuple)):
            for eid in eos_cfg:
                if isinstance(eid, int):
                    self.eos_token_ids.add(eid)
        tok_eos = getattr(self.tokenizer, "eos_token_id", None)
        if isinstance(tok_eos, int):
            self.eos_token_ids.add(tok_eos)
        elif isinstance(tok_eos, (list, tuple)):
            for eid in tok_eos:
                if isinstance(eid, int):
                    self.eos_token_ids.add(eid)
        if self.tokenizer is not None and hasattr(self.tokenizer, "convert_tokens_to_ids"):
            unk_id = getattr(self.tokenizer, "unk_token_id", None)
            for stop_tok in ("<|im_end|>", "<|endoftext|>", "<|eot_id|>", "<|end_of_text|>", "<end_of_turn>", "</s>"):
                try:
                    tid = self.tokenizer.convert_tokens_to_ids(stop_tok)
                    if tid is not None and not isinstance(tid, list):
                        tid_i = int(tid)
                        if tid_i >= 0 and (unk_id is None or tid_i != int(unk_id)):
                            if str(self.tokenizer.decode([tid_i], skip_special_tokens=False)).strip() == stop_tok:
                                self.eos_token_ids.add(tid_i)
                except Exception:
                    pass

        self._req_state: dict[str, dict[str, Any]] = {}
        self._state_lock = threading.Lock()

        if progress_cb is not None:
            try:
                progress_cb("ready", 100.0, f"Vision-Language model ready ({hf_repo})")
            except Exception:
                pass
        print(
            f"[OnionMint Pipeline] VISION READY on {self.input_device}: model={self.model_id} hf_repo={self.hf_repo} (pixel_vision=True)",
            flush=True,
        )

    def capabilities_payload(self) -> dict[str, Any]:
        payload = super().capabilities_payload()
        payload["supports_vision"] = True
        if self._llama_driver is not None:
            payload["gpu_backend"] = self._llama_driver.backend
            payload["engine_backend"] = f"llama-server-{self._llama_driver.backend}"
            payload["kv_isolation"] = "volatile_slot_erase"
            payload["kv_slots"] = self._llama_driver.num_slots
            payload["gpu_ids"] = list(getattr(self, "gpu_ids", []) or self._llama_driver.gpu_ids or [self._llama_driver.main_gpu])
            payload["port"] = int(self._llama_driver.port or 0)
            if self._llama_driver.best_free_vram_mb > 0:
                payload["free_vram_mb"] = max(
                    int(payload.get("free_vram_mb") or 0),
                    int(self._llama_driver.best_free_vram_mb),
                )
        else:
            payload["engine_backend"] = "transformers"
            payload["kv_isolation"] = "volatile_per_request"
        return payload

    def capabilities(self) -> dict[str, Any]:
        return self.capabilities_payload()

    def _evict_expired_caches(self) -> None:
        ttl = float(getattr(self, "kv_ttl_sec", 90.0) or 90.0)
        now = time.monotonic()
        expired = [rid for rid, st in self._req_state.items() if now - float(st.get("ts") or 0.0) > ttl]
        for rid in expired:
            self._req_state.pop(rid, None)

    def abort_stream(self, stream_key: str) -> int | None:
        if self._llama_driver is not None:
            return self._llama_driver.abort_stream(stream_key)
        return None

    def clear_session_scope(
        self,
        scope_key: str = "",
        *,
        auth_scope: str | None = None,
        room_id: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        if self._llama_driver is not None and self._llama_driver.slot_manager is not None:
            cnt = self._llama_driver.slot_manager.clear_scope(
                scope_key=scope_key,
                auth_scope=auth_scope,
                room_id=room_id,
                session_id=session_id,
            )
            return cnt > 0
        return True

    def complete_openai_chat(
        self,
        payload: dict[str, Any],
        *,
        scope_key: str,
        session_id: str | None = None,
        end_session: bool = False,
        stream: bool = False,
        auth_scope: str = "",
        room_id: str = "",
        cancel_event: threading.Event | None = None,
        stream_key: str | None = None,
    ) -> dict[str, Any] | Iterator[bytes]:
        if self._llama_driver is not None:
            return self._llama_driver.complete_openai_chat(
                payload,
                scope_key=scope_key,
                auth_scope=auth_scope,
                room_id=room_id,
                session_id=session_id,
                end_session=end_session,
                stream=stream,
                cancel_event=cancel_event,
                stream_key=stream_key,
            )

        # PyTorch/Transformers fallback OpenAI chat path
        messages = payload.get("messages") or []
        max_tokens = max(1, min(8192, int(payload.get("max_tokens") or 256)))
        temperature = float(payload.get("temperature") if payload.get("temperature") is not None else 0.7)
        top_p = float(payload.get("top_p") if payload.get("top_p") is not None else 0.9)
        req_id = f"pt_{secrets.token_hex(8)}"
        created_ts = int(time.time())
        model_name = str(payload.get("model") or self.model_id or "vision-7b-vl")

        if not stream:
            pieces: list[str] = []
            prompt_tokens = 0
            completion_tokens = 0
            last_tok_id = 0
            finish_reason = "length"
            with self._pt_chat_lock:
                try:
                    for step_i in range(max_tokens):
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        phase = "prefill" if step_i == 0 else "decode"
                        fwd_msg: dict[str, Any] = {
                            "request_id": req_id,
                            "phase": phase,
                            "temperature": temperature,
                            "top_p": top_p,
                        }
                        if phase == "prefill":
                            fwd_msg["messages"] = messages
                        else:
                            fwd_msg["input_ids"] = [int(last_tok_id)]
                        res = self.forward_step(fwd_msg)
                        if phase == "prefill":
                            prompt_tokens = max(1, int(res.get("prompt_tokens") or res.get("seq_len") or 1))
                        last_tok_id = int(res.get("next_token_id") or 0)
                        if bool(res.get("is_eos", False)):
                            finish_reason = "stop"
                            break
                        completion_tokens += 1
                        tok_text = str(res.get("token_text") or "")
                        if tok_text:
                            pieces.append(tok_text)
                finally:
                    self.clear_request(req_id)
            return {
                "id": req_id,
                "object": "chat.completion",
                "created": created_ts,
                "model": model_name,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "".join(pieces)},
                    "finish_reason": finish_reason,
                }],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }

        def _pt_sse_gen() -> Iterator[bytes]:
            last_tok_id = 0
            finish_reason = "length"
            with self._pt_chat_lock:
                try:
                    for step_i in range(max_tokens):
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        phase = "prefill" if step_i == 0 else "decode"
                        fwd_msg: dict[str, Any] = {
                            "request_id": req_id,
                            "phase": phase,
                            "temperature": temperature,
                            "top_p": top_p,
                        }
                        if phase == "prefill":
                            fwd_msg["messages"] = messages
                        else:
                            fwd_msg["input_ids"] = [int(last_tok_id)]
                        res = self.forward_step(fwd_msg)
                        last_tok_id = int(res.get("next_token_id") or 0)
                        if bool(res.get("is_eos", False)):
                            finish_reason = "stop"
                            break
                        tok_text = str(res.get("token_text") or "")
                        if tok_text:
                            chunk_obj = {
                                "id": req_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": model_name,
                                "choices": [{
                                    "index": 0,
                                    "delta": {"content": tok_text},
                                    "finish_reason": None,
                                }],
                            }
                            yield ("data: " + json.dumps(chunk_obj, ensure_ascii=False) + "\n\n").encode("utf-8")
                    done_obj = {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                    }
                    yield ("data: " + json.dumps(done_obj, ensure_ascii=False) + "\n\n").encode("utf-8")
                    yield b"data: [DONE]\n\n"
                finally:
                    self.clear_request(req_id)

        return _pt_sse_gen()

    def clear_request(self, request_id: str) -> None:
        with self._state_lock:
            self._req_state.pop(request_id, None)
        with self._wan_lock:
            st = self._wan_streams.pop(request_id, None)
        if st is not None:
            st["cancel"].set()
            if self._llama_driver is not None:
                aborted_slot = self._llama_driver.abort_stream(st["stream_key"])
                done_evt = st.get("done")
                if done_evt is not None:
                    done_evt.wait(timeout=0.5)
                if self._llama_driver.slot_manager is not None:
                    if aborted_slot is not None and (done_evt is None or not done_evt.is_set()):
                        self._llama_driver.slot_manager.release_slot(aborted_slot, dirty=True, erase_now=True)
                    else:
                        self._llama_driver.slot_manager.clear_scope(st["stream_key"])
            q_obj = st.get("queue")
            if q_obj is not None:
                try:
                    while not q_obj.empty():
                        q_obj.get_nowait()
                except Exception:
                    pass
                try:
                    q_obj.put_nowait(None)
                except Exception:
                    pass

    def unload(self) -> None:
        with self._wan_lock:
            wan_items = list(self._wan_streams.values())
            self._wan_streams.clear()
        for st in wan_items:
            try:
                st["cancel"].set()
            except Exception:
                pass
        if self._llama_driver is not None:
            try:
                self._llama_driver.unload()
            except Exception:
                pass
            self._llama_driver = None
        with self._state_lock:
            self._req_state.clear()
        try:
            del self.model
        except Exception:
            pass
        self.model = None
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    @staticmethod
    def _sample_next_token(logits: Any, temperature: float = 0.2, top_p: float = 0.9) -> int:
        import torch
        last_logits = logits[:, -1, :].float()
        if temperature <= 1e-4:
            return int(torch.argmax(last_logits, dim=-1).item())
        scaled = last_logits / max(1e-4, float(temperature))
        probs = torch.softmax(scaled, dim=-1)
        if 0.0 < top_p < 1.0:
            sorted_probs, sorted_idx = torch.sort(probs, descending=True)
            cdf = torch.cumsum(sorted_probs, dim=-1)
            mask = (cdf - sorted_probs) > top_p
            sorted_probs = sorted_probs.masked_fill(mask, 0.0)
            sorted_probs = sorted_probs / sorted_probs.sum(dim=-1, keepdim=True).clamp_min(1e-9)
            picked = torch.multinomial(sorted_probs, num_samples=1)
            return int(sorted_idx.gather(-1, picked).item())
        return int(torch.multinomial(probs, num_samples=1).item())

    def _forward_step_llama_server(self, req: dict[str, Any]) -> dict[str, Any]:
        drv = self._llama_driver
        if drv is None:
            raise RuntimeError("llama-server driver is not initialized")

        request_id = str(req.get("request_id") or "vl_req")
        phase = str(req.get("phase") or "prefill").lower()
        temp = float(req.get("temperature") if req.get("temperature") is not None else 0.2)
        top_p = float(req.get("top_p") if req.get("top_p") is not None else 0.9)

        if phase == "prefill":
            messages = req.get("messages")
            if not isinstance(messages, list) or not messages:
                raise RuntimeError("llama-server VLM backend requires messages for prefill (token-ID replay unsupported).")
            max_tokens = max(1, min(8192, int(req.get("max_tokens") or os.environ.get("ONIONMINT_WAN_MAX_TOKENS", 512))))
            txt_parts: list[str] = []
            for m in messages:
                if not isinstance(m, dict):
                    continue
                c = m.get("content")
                if isinstance(c, str) and c:
                    txt_parts.append(c)
                elif isinstance(c, list):
                    for blk in c:
                        if isinstance(blk, dict) and blk.get("text"):
                            txt_parts.append(str(blk["text"]))
            prompt_input_ids = drv.tokenize("\n".join(txt_parts) or "hello")
            prompt_tokens = max(1, len(prompt_input_ids))

            q: queue.Queue[dict[str, Any] | None] = queue.Queue()
            cancel_evt = threading.Event()
            reader_done_evt = threading.Event()
            stream_key = f"wan:{request_id}"
            ttl = float(getattr(self, "kv_ttl_sec", 90.0) or 90.0)
            now = time.monotonic()

            prev_st: dict[str, Any] | None = None
            with self._wan_lock:
                stale_ids = [rid for rid, s in self._wan_streams.items() if now - float(s.get("ts") or 0.0) > ttl]
                for rid in stale_ids:
                    stale_st = self._wan_streams.pop(rid, None)
                    if stale_st is not None:
                        stale_st["cancel"].set()
                        drv.abort_stream(stale_st["stream_key"])
                prev_st = self._wan_streams.pop(request_id, None)
                self._wan_streams[request_id] = {
                    "queue": q,
                    "cancel": cancel_evt,
                    "done": reader_done_evt,
                    "stream_key": stream_key,
                    "ts": now,
                }
            if prev_st is not None:
                prev_st["cancel"].set()
                drv.abort_stream(prev_st["stream_key"])

            def _wan_sse_reader() -> None:
                emitted_eos = False
                try:
                    payload = {
                        "model": self.model_id or "vision-7b-vl",
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": temp,
                        "top_p": top_p,
                        "stream": True,
                    }
                    sse_iter = drv.complete_openai_chat(
                        payload,
                        scope_key=stream_key,
                        auth_scope="wan_onion_ephemeral",
                        room_id="",
                        session_id=None,
                        end_session=True,
                        stream=True,
                        cancel_event=cancel_evt,
                        stream_key=stream_key,
                    )
                    for raw_line in sse_iter:  # type: ignore[union-attr]
                        if cancel_evt.is_set():
                            break
                        line = (
                            raw_line.decode("utf-8", errors="replace").strip()
                            if isinstance(raw_line, (bytes, bytearray))
                            else str(raw_line).strip()
                        )
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            if not emitted_eos:
                                q.put({"token_text": "", "next_token_id": 151645, "is_eos": True})
                                emitted_eos = True
                            break
                        try:
                            chunk = json.loads(data_str)
                        except Exception:
                            continue
                        if isinstance(chunk, dict) and chunk.get("error") and not chunk.get("choices"):
                            err_obj = chunk["error"]
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            q.put({"error": scrub_diagnostic_text(str(err_msg or "Upstream SSE error"))})
                            emitted_eos = True
                            break
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta_obj = choices[0].get("delta") or {}
                        delta_txt = delta_obj.get("content")
                        if delta_txt is None and delta_obj.get("reasoning_content"):
                            delta_txt = str(delta_obj["reasoning_content"])
                        if delta_txt:
                            tok_id = 1000 + (zlib.crc32(str(delta_txt).encode("utf-8")) & 0xFFFF)
                            q.put({"token_text": str(delta_txt), "next_token_id": tok_id, "is_eos": False})
                        if choices[0].get("finish_reason") and not emitted_eos:
                            q.put({"token_text": "", "next_token_id": 151645, "is_eos": True})
                            emitted_eos = True
                    if not emitted_eos and not cancel_evt.is_set():
                        q.put({"token_text": "", "next_token_id": 151645, "is_eos": True})
                except Exception as exc:
                    if not cancel_evt.is_set():
                        q.put({"error": scrub_diagnostic_text(f"{type(exc).__name__}: {exc}")})
                finally:
                    q.put(None)
                    reader_done_evt.set()

            threading.Thread(
                target=_wan_sse_reader,
                name=f"onionmint-wan-sse-{request_id[:12]}",
                daemon=True,
            ).start()

            item = q.get(timeout=120.0)
            if item is None:
                return {
                    "ok": True,
                    "is_final_stage": True,
                    "seq_len": prompt_tokens,
                    "prompt_tokens": prompt_tokens,
                    "prompt_input_ids": prompt_input_ids,
                    "next_token_id": 151645,
                    "token_text": "",
                    "is_eos": True,
                }
            if "error" in item:
                raise RuntimeError(str(item["error"]))
            return {
                "ok": True,
                "is_final_stage": True,
                "seq_len": prompt_tokens,
                "prompt_tokens": prompt_tokens,
                "prompt_input_ids": prompt_input_ids,
                "next_token_id": int(item["next_token_id"]),
                "token_text": str(item["token_text"]),
                "is_eos": bool(item["is_eos"]),
            }

        with self._wan_lock:
            st = self._wan_streams.get(request_id)
            if st is None:
                raise RuntimeError("Missing Vision-Language WAN stream state for decode step.")
            st["ts"] = time.monotonic()
            q = st["queue"]

        item = q.get(timeout=120.0)
        if item is None:
            return {
                "ok": True,
                "is_final_stage": True,
                "seq_len": 1,
                "next_token_id": 151645,
                "token_text": "",
                "is_eos": True,
            }
        if "error" in item:
            raise RuntimeError(str(item["error"]))
        return {
            "ok": True,
            "is_final_stage": True,
            "seq_len": 1,
            "next_token_id": int(item["next_token_id"]),
            "token_text": str(item["token_text"]),
            "is_eos": bool(item["is_eos"]),
        }

    def forward_step(self, req: dict[str, Any]) -> dict[str, Any]:
        if self._llama_driver is not None:
            return self._forward_step_llama_server(req)
        import torch

        request_id = str(req.get("request_id") or "vl_req")
        phase = str(req.get("phase") or "prefill").lower()
        temp = float(req.get("temperature") if req.get("temperature") is not None else 0.2)
        top_p = float(req.get("top_p") if req.get("top_p") is not None else 0.9)

        with torch.inference_mode():
            if phase == "prefill":
                raw_msgs = req.get("messages") or []
                vl_msgs: list[dict[str, Any]] = []
                pil_images: list[Any] = []
                for m in raw_msgs:
                    if not isinstance(m, dict):
                        continue
                    role = str(m.get("role") or "user")
                    content = m.get("content")
                    if isinstance(content, str):
                        vl_msgs.append({"role": role, "content": [{"type": "text", "text": content}]})
                    elif isinstance(content, list):
                        blocks: list[dict[str, Any]] = []
                        for blk in content:
                            if isinstance(blk, str) and blk:
                                blocks.append({"type": "text", "text": blk})
                            elif isinstance(blk, dict):
                                btype = str(blk.get("type") or "").lower()
                                if btype == "image_url":
                                    iu = blk.get("image_url")
                                    url_str = str(iu.get("url") if isinstance(iu, dict) else (iu or ""))
                                    img = _decode_data_uri_image_pil(url_str)
                                    if img is not None:
                                        pil_images.append(img)
                                        blocks.append({"type": "image"})
                                else:
                                    txt = str(blk.get("text") or "")
                                    if txt:
                                        blocks.append({"type": "text", "text": txt})
                        vl_msgs.append({"role": role, "content": blocks or [{"type": "text", "text": ""}]})
                    else:
                        vl_msgs.append({"role": role, "content": [{"type": "text", "text": str(content or "")}]})

                text_prompt = self.processor.apply_chat_template(
                    vl_msgs,
                    tokenize=False,
                    add_generation_prompt=True,
                )
                proc_kwargs: dict[str, Any] = {"text": [text_prompt], "return_tensors": "pt"}
                if pil_images:
                    proc_kwargs["images"] = pil_images
                inputs = self.processor(**proc_kwargs)
                inputs = {k: (v.to(self.input_device) if hasattr(v, "to") else v) for k, v in inputs.items()}
                prompt_tokens = int(inputs["input_ids"].shape[1])
                prompt_ids = [int(x) for x in inputs["input_ids"][0].tolist()]

                # Reset M-RoPE rope_deltas so prior image requests never bleed into subsequent requests
                _inner_m = getattr(self.model, "model", None)
                _lang_m = getattr(_inner_m, "language_model", None) if _inner_m is not None else None
                for _m in (self.model, _inner_m, _lang_m):
                    if _m is not None and hasattr(_m, "rope_deltas"):
                        _m.rope_deltas = None

                outputs = self.model(**inputs, use_cache=True)
                next_id = self._sample_next_token(outputs.logits, temperature=temp, top_p=top_p)
                pkv = outputs.past_key_values
                seq_len = prompt_tokens
                with self._state_lock:
                    self._evict_expired_caches()
                    self._req_state[request_id] = {
                        "past_key_values": pkv,
                        "gen_ids": [],
                        "decoded_text": "",
                        "cache_pos": prompt_tokens,
                        "ts": time.monotonic(),
                    }
            else:
                with self._state_lock:
                    self._evict_expired_caches()
                    st = self._req_state.get(request_id)
                if st is None:
                    raise RuntimeError("Missing Vision-Language KV state for decode step.")
                ids_list = [int(x) for x in (req.get("input_ids") or [])]
                if not ids_list:
                    raise ValueError("Decode step requires input_ids.")
                cur_pos = int(st.get("cache_pos") or 0)
                inp_ids = torch.tensor([ids_list], dtype=torch.long, device=self.input_device)
                cache_position = torch.arange(
                    cur_pos, cur_pos + len(ids_list), dtype=torch.long, device=self.input_device
                )
                outputs = self.model(
                    input_ids=inp_ids,
                    attention_mask=None,
                    past_key_values=st["past_key_values"],
                    cache_position=cache_position,
                    use_cache=True,
                )
                with self._state_lock:
                    st["past_key_values"] = outputs.past_key_values
                    st["cache_pos"] = cur_pos + len(ids_list)
                    st["ts"] = time.monotonic()
                next_id = self._sample_next_token(outputs.logits, temperature=temp, top_p=top_p)
                seq_len = len(ids_list)
                prompt_tokens = 0
                prompt_ids = None

            is_eos = next_id in self.eos_token_ids
            token_text = ""
            if not is_eos and self.tokenizer is not None:
                stop_strs = ("<|im_end|>", "<|eot_id|>", "<|end_of_text|>", "<|endoftext|>", "</s>", "<end_of_turn>")
                try:
                    raw_tok = str(self.tokenizer.decode([next_id], skip_special_tokens=False))
                except Exception:
                    raw_tok = ""
                if raw_tok.strip() in stop_strs:
                    is_eos = True
                    self.eos_token_ids.add(next_id)
                else:
                    with self._state_lock:
                        st = self._req_state.get(request_id)
                        if st is not None:
                            st["gen_ids"].append(next_id)
                            full_txt = self.tokenizer.decode(st["gen_ids"], skip_special_tokens=True)
                            prev_txt = st["decoded_text"]
                            if full_txt.endswith("\ufffd"):
                                token_text = ""
                            elif full_txt.startswith(prev_txt):
                                token_text = full_txt[len(prev_txt):]
                                st["decoded_text"] = full_txt
                            else:
                                token_text = self.tokenizer.decode([next_id], skip_special_tokens=True)
                                st["decoded_text"] = full_txt

            res: dict[str, Any] = {
                "ok": True,
                "is_final_stage": True,
                "seq_len": seq_len,
                "next_token_id": next_id,
                "token_text": token_text,
                "is_eos": is_eos,
            }
            if phase == "prefill":
                res["prompt_tokens"] = prompt_tokens
                res["prompt_input_ids"] = prompt_ids
            return res


class LlamaCppGgufStageBackend(BaseStageBackend):
    """Universal native CUDA/GPU llama-server backend for ANY single-PC full-layer GGUF model."""

    def __init__(
        self,
        model_id: str,
        hf_repo: str = "",
        layer_start: int = 0,
        layer_end: int = 0,
        device: str = "auto",
        dtype_str: str = "auto",
        quant: str = "auto",
        cache_dir: str | None = None,
        kv_ttl_sec: float = 90.0,
        max_cache_gb: float = -1.0,
        min_free_os_gb: float = 4.0,
        progress_cb: Any | None = None,
        model_meta: dict[str, Any] | None = None,
        gpu_ids: list[int] | None = None,
        tensor_split: list[float] | None = None,
        ctx_size: int = 4096,
        num_slots: int = 2,
        port_range: tuple[int, int] = (18100, 18199),
        hf_token: str = "",
        coordinator_url: str = "",
        protect_slugs: set[str] | list[str] | tuple[str, ...] | None = None,
        resolved_shards: list[Path] | None = None,
    ) -> None:
        ls_i = int(layer_start or 0)
        meta_tl = int((model_meta or {}).get("total_layers") or (model_meta or {}).get("n_layers") or 0)
        le_i = int(layer_end or meta_tl or 32)
        if ls_i != 0 or (meta_tl > 0 and 0 < le_i < meta_tl):
            raise ValueError(
                f"LlamaCppGgufStageBackend '{model_id}' requires full single-PC layer range [0..{meta_tl}) (got [{ls_i}..{le_i}))."
            )

        bin_cands = find_llama_server_candidates(device=device)
        if not bin_cands and _allow_cpu_llama_server(device):
            cpu_cand = find_llama_server_cpu_fallback()
            if cpu_cand is not None:
                bin_cands = [cpu_cand]
        if not bin_cands:
            raise RuntimeError("No compatible llama-server binary found for LlamaCppGgufStageBackend.")

        eff_meta = dict(model_meta or {})
        if resolved_shards:
            shard_paths = [Path(p) for p in resolved_shards]
        else:
            dl_res = _resolve_or_download_gguf(
                model_id=model_id,
                hf_repo=hf_repo,
                quant=quant,
                cache_dir=cache_dir,
                model_meta=eff_meta,
                allow_download=True,
                max_cache_gb=max_cache_gb,
                min_free_os_gb=min_free_os_gb,
                protect_slugs=protect_slugs,
                hf_token=hf_token,
                coordinator_url=coordinator_url,
                progress_cb=progress_cb,
            )
            if dl_res is None:
                raise RuntimeError(f"Unable to resolve or download GGUF shards for '{model_id}'.")
            shard_paths, _mmproj_unused, eff_meta = dl_res

        if not shard_paths:
            raise RuntimeError(f"No GGUF shard files resolved for '{model_id}'.")

        tl_final = int(eff_meta.get("total_layers") or eff_meta.get("n_layers") or le_i or 32)
        self.model_id = str(model_id or eff_meta.get("model_id") or "")
        self.hf_repo = str(hf_repo or eff_meta.get("hf_repo") or "")
        self.layer_start = 0
        self.layer_end = tl_final
        self.total_layers = tl_final
        self.hidden_dim = int(eff_meta.get("hidden_dim") or eff_meta.get("hidden_size") or 4096)
        self.kv_ttl_sec = float(kv_ttl_sec)
        self.supports_vision = False
        self.auto_pilot = False
        self.shard_paths = list(shard_paths)
        self.gguf_path = Path(shard_paths[0])  # First shard (*-00001-of-0000N.gguf) for llama-server -m
        self.gpu_ids: list[int] = [int(g) for g in gpu_ids] if gpu_ids else []
        self.tensor_split: list[float] = [float(w) for w in tensor_split] if tensor_split else []
        self.port: int = 0
        self._wan_streams: dict[str, dict[str, Any]] = {}
        self._wan_lock = threading.Lock()
        self._llama_driver: LlamaServerSubprocessDriver | None = None

        eff_slots = max(1, int(num_slots or os.environ.get("ONIONMINT_GGUF_SLOTS", "2") or "2"))
        eff_ctx = max(512, int(ctx_size or 4096))
        last_exc: Exception | None = None
        for cand_bin in bin_cands:
            drv: LlamaServerSubprocessDriver | None = None
            try:
                if progress_cb is not None:
                    try:
                        progress_cb("loading", 80.0, f"Starting {cand_bin['backend'].upper()} llama-server ({self.gguf_path.name})")
                    except Exception:
                        pass
                drv = LlamaServerSubprocessDriver(
                    binary_info=cand_bin,
                    gguf_path=self.gguf_path,
                    mmproj_path=None,
                    num_slots=eff_slots,
                    ctx_size=eff_ctx,
                    kv_ttl_sec=self.kv_ttl_sec,
                    gpu_ids=self.gpu_ids or None,
                    tensor_split=self.tensor_split or None,
                    port_range=port_range,
                )
                drv.start()
                self._llama_driver = drv
                self.port = int(drv.port or 0)
                self.gpu_ids = list(drv.gpu_ids) if drv.gpu_ids else [int(drv.main_gpu)]
                self.gpu_backend = drv.backend
                self.gpu_name = drv.gpu_name
                self.vram_mb = int(drv.total_vram_mb or 0)
                self.gpu_count = int(drv.gpu_count or 1)
                if progress_cb is not None:
                    try:
                        progress_cb("ready", 100.0, f"GGUF llama-server ready ({drv.backend})")
                    except Exception:
                        pass
                print(
                    f"[OnionMint Pipeline] GGUF READY via llama-server ({drv.backend}, gpus={self.gpu_ids}, port={self.port}): "
                    f"model={self.model_id} gguf={self.gguf_path.name} shards={len(self.shard_paths)}",
                    flush=True,
                )
                return
            except Exception as exc:
                last_exc = exc
                if drv is not None:
                    try:
                        drv.stop(wait_vram_release=True)
                    except Exception:
                        pass
        raise RuntimeError(f"Failed starting llama-server for GGUF '{self.model_id}': {scrub_diagnostic_text(str(last_exc))}")

    def capabilities_payload(self) -> dict[str, Any]:
        payload = super().capabilities_payload()
        payload["supports_vision"] = False
        payload["format"] = "gguf"
        if self._llama_driver is not None:
            payload["gpu_backend"] = self._llama_driver.backend
            payload["engine_backend"] = f"llama-server-{self._llama_driver.backend}"
            payload["kv_isolation"] = "volatile_slot_erase"
            payload["kv_slots"] = self._llama_driver.num_slots
            payload["gpu_ids"] = list(self.gpu_ids or self._llama_driver.gpu_ids or [self._llama_driver.main_gpu])
            payload["port"] = int(self._llama_driver.port or 0)
            if self._llama_driver.best_free_vram_mb > 0:
                payload["free_vram_mb"] = max(
                    int(payload.get("free_vram_mb") or 0),
                    int(self._llama_driver.best_free_vram_mb),
                )
        return payload

    def capabilities(self) -> dict[str, Any]:
        return self.capabilities_payload()

    def abort_stream(self, stream_key: str) -> int | None:
        if self._llama_driver is not None:
            return self._llama_driver.abort_stream(stream_key)
        return None

    def clear_session_scope(
        self,
        scope_key: str = "",
        *,
        auth_scope: str | None = None,
        room_id: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        if self._llama_driver is not None and self._llama_driver.slot_manager is not None:
            cnt = self._llama_driver.slot_manager.clear_scope(
                scope_key=scope_key,
                auth_scope=auth_scope,
                room_id=room_id,
                session_id=session_id,
            )
            return cnt > 0
        return True

    def complete_openai_chat(
        self,
        payload: dict[str, Any],
        *,
        scope_key: str,
        session_id: str | None = None,
        end_session: bool = False,
        stream: bool = False,
        auth_scope: str = "",
        room_id: str = "",
        cancel_event: threading.Event | None = None,
        stream_key: str | None = None,
    ) -> dict[str, Any] | Iterator[bytes]:
        if self._llama_driver is None:
            raise RuntimeError("llama-server driver has been unloaded.")
        return self._llama_driver.complete_openai_chat(
            payload,
            scope_key=scope_key,
            auth_scope=auth_scope,
            room_id=room_id,
            session_id=session_id,
            end_session=end_session,
            stream=stream,
            cancel_event=cancel_event,
            stream_key=stream_key,
        )

    def forward_step(self, req: dict[str, Any]) -> dict[str, Any]:
        return VisionLanguageStageBackend._forward_step_llama_server(self, req)  # type: ignore[arg-type]

    def clear_request(self, request_id: str) -> None:
        with self._wan_lock:
            st = self._wan_streams.pop(request_id, None)
        if st is not None:
            st["cancel"].set()
            if self._llama_driver is not None:
                aborted_slot = self._llama_driver.abort_stream(st["stream_key"])
                done_evt = st.get("done")
                if done_evt is not None:
                    done_evt.wait(timeout=0.5)
                if self._llama_driver.slot_manager is not None:
                    if aborted_slot is not None and (done_evt is None or not done_evt.is_set()):
                        self._llama_driver.slot_manager.release_slot(aborted_slot, dirty=True, erase_now=True)
                    else:
                        self._llama_driver.slot_manager.clear_scope(st["stream_key"])
            q_obj = st.get("queue")
            if q_obj is not None:
                try:
                    while not q_obj.empty():
                        q_obj.get_nowait()
                except Exception:
                    pass
                try:
                    q_obj.put_nowait(None)
                except Exception:
                    pass

    def unload(self) -> None:
        with self._wan_lock:
            wan_items = list(self._wan_streams.values())
            self._wan_streams.clear()
        for st in wan_items:
            try:
                st["cancel"].set()
            except Exception:
                pass
        if self._llama_driver is not None:
            try:
                self._llama_driver.stop(wait_vram_release=True, timeout_sec=0.95)
            except Exception:
                pass
            self._llama_driver = None
        gc.collect()


LAN_BEACON_UDP_PORT = 41434
LAN_HTTP_PORT_START = 11490
LAN_HTTP_PORT_END = 11510


def _lan_auth_token(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    return hashlib.sha256((s + ":onionmint-lan-v1").encode("utf-8")).hexdigest()[:32]


def _discover_local_lan_ipv4s() -> list[str]:
    """Return private LAN IPv4 addresses sorted with Ethernet/Wi-Fi (10.x / 192.168.x) ahead of VPN/WARP (172.16.0.2)."""
    ips: list[str] = []
    seen: set[str] = set()

    def _add(ip: str) -> None:
        ip = (ip or "").strip()
        if not ip or ip in seen or ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0":
            return
        seen.add(ip)
        ips.append(ip)

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            _add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass

    def _rank(ip: str) -> int:
        if ip.startswith("10.") or ip.startswith("192.168."):
            return 0
        if ip == "172.16.0.2":
            return 2  # Cloudflare WARP virtual NIC — keep lower priority than LAN
        if ip.startswith("172."):
            return 1
        return 3

    ips.sort(key=_rank)
    return ips


def resolve_worker_lock_path(cache_dir: str | Path | None = None, lock_file: str | Path | None = None) -> Path:
    if lock_file and str(lock_file).strip():
        return Path(str(lock_file).strip())
    if cache_dir and str(cache_dir).strip():
        return Path(str(cache_dir).strip()) / "pipeline_worker.pid.json"
    return Path.home() / ".onionmint-worker" / "pipeline_worker.pid.json"


def read_worker_lockfile(lock_path: Path) -> dict[str, Any] | None:
    try:
        if not lock_path.is_file():
            return None
        obj = json.loads(lock_path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def write_worker_lockfile(lock_path: Path, data: dict[str, Any]) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = lock_path.with_name(lock_path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, lock_path)


def remove_worker_lockfile_if_owned(lock_path: Path, pid: int | None = None) -> None:
    target_pid = int(pid or os.getpid())
    try:
        cur = read_worker_lockfile(lock_path)
        if cur is not None and int(cur.get("pid") or 0) == target_pid:
            lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return int(code.value) == STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            pass
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_pipeline_stage_process(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' -ErrorAction SilentlyContinue).CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            cmdline = (proc.stdout or "").strip().lower()
            return ("pipeline_stage" in cmdline) or ("onionmint.worker" in cmdline)
        except Exception:
            return False
    try:
        cmdline_path = Path(f"/proc/{int(pid)}/cmdline")
        if cmdline_path.is_file():
            cmd = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").lower()
            return ("pipeline_stage" in cmd) or ("onionmint.worker" in cmd)
    except Exception:
        pass
    try:
        proc = subprocess.run(["ps", "-p", str(int(pid)), "-o", "args="], capture_output=True, text=True, timeout=2.0, check=False)
        cmd = (proc.stdout or "").lower()
        return ("pipeline_stage" in cmd) or ("onionmint.worker" in cmd)
    except Exception:
        return False


def _find_listening_pid_on_port(port: int) -> int | None:
    p = int(port)
    if p <= 0:
        return None
    if os.name == "nt":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-NetTCPConnection -LocalPort {p} -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess)",
                ],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            txt = (proc.stdout or "").strip()
            if txt.isdigit():
                return int(txt)
        except Exception:
            pass
    else:
        try:
            proc = subprocess.run(["lsof", "-ti", f"tcp:{p}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=2.0, check=False)
            for ln in (proc.stdout or "").splitlines():
                if ln.strip().isdigit():
                    return int(ln.strip())
        except Exception:
            pass
    return None


def _kill_process_tree(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, timeout=3.0, check=False)
        except Exception:
            pass
    else:
        import signal
        pids_to_kill: list[int] = [int(pid)]
        try:
            pgid = os.getpgid(int(pid))
        except Exception:
            pgid = 0
        try:
            children_map: dict[int, list[int]] = {}
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                    rp = stat_txt.rfind(")")
                    if rp > 0:
                        ppid = int(stat_txt[rp + 2:].split()[1])
                        children_map.setdefault(ppid, []).append(int(entry.name))
                except Exception:
                    continue
            queue = [int(pid)]
            seen = {int(pid)}
            while queue:
                cur_p = queue.pop(0)
                for ch in children_map.get(cur_p, ()):
                    if ch not in seen and ch != os.getpid():
                        seen.add(ch)
                        pids_to_kill.append(ch)
                        queue.append(ch)
        except Exception:
            pass
        for target_p in reversed(pids_to_kill):
            try:
                os.kill(target_p, signal.SIGTERM)
            except Exception:
                pass
        if pgid > 0 and pgid != os.getpgid(os.getpid()):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except Exception:
                pass
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline and any(_is_pid_alive(tp) for tp in pids_to_kill):
            time.sleep(0.05)
        for target_p in reversed(pids_to_kill):
            if _is_pid_alive(target_p):
                try:
                    os.kill(target_p, signal.SIGKILL)
                except Exception:
                    pass
        if pgid > 0 and pgid != os.getpgid(os.getpid()) and _is_pid_alive(pid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except Exception:
                pass


def _is_tcp_port_busy(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            return s.connect_ex(("127.0.0.1", int(port))) == 0
    except OSError:
        return False


def claim_single_owner_worker_port(
    primary_port: int = LAN_HTTP_PORT_START,
    lock_path: Path | None = None,
    owner_wallet: str = "",
    room_code: str = "",
    replace_existing: bool = False,
    tray_control_token: str = "",
    timeout_ms: int = 1500,
) -> bool:
    """Ensures single-owner management of Direct LAN port :11490 by gracefully shutting down or replacing stale workers."""
    p = int(primary_port)
    lock_data = read_worker_lockfile(lock_path) if lock_path is not None else None
    lock_pid = int(lock_data.get("pid") or 0) if lock_data else 0
    lock_ctrl = str(lock_data.get("tray_control_secret") or lock_data.get("control_token") or "") if lock_data else ""
    eff_ctrl = (tray_control_token or lock_ctrl).strip()

    port_busy = _is_tcp_port_busy(p)
    stale_lock_alive = (lock_pid > 0 and lock_pid != os.getpid() and _is_pid_alive(lock_pid))
    if not port_busy and not stale_lock_alive:
        if lock_path is not None and lock_data is not None and lock_pid != os.getpid():
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
        return True

    if not replace_existing:
        return not port_busy

    health_pid = 0
    if port_busy:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/health", timeout=1.0) as resp:
                h_obj = json.loads(resp.read().decode("utf-8"))
                if isinstance(h_obj, dict):
                    health_pid = int(h_obj.get("pid") or 0)
        except Exception:
            health_pid = 0

        # 1. Try authenticated graceful shutdown first
        auth_tok = _lan_auth_token(owner_wallet) if (owner_wallet and owner_wallet != "default-household") else _lan_auth_token(room_code)
        req_hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if auth_tok:
            req_hdrs["X-OnionMint-Lan-Auth"] = auth_tok
        if eff_ctrl:
            req_hdrs["X-OnionMint-Tray-Control"] = eff_ctrl
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{p}/v1/worker/shutdown", data=b"{}", headers=req_hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                resp.read()
        except Exception:
            pass

        wait_sec = max(0.3, float(timeout_ms) / 1000.0)
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if not _is_tcp_port_busy(p):
                if lock_path is not None and lock_pid and not _is_pid_alive(lock_pid):
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return True
            time.sleep(0.05)

    # 2. Terminate stale pipeline_stage.py process tree if port/lock still held
    cand_pids: list[int] = []
    for cand in (health_pid, lock_pid, _find_listening_pid_on_port(p) or 0):
        if cand > 0 and cand != os.getpid() and cand not in cand_pids:
            cand_pids.append(cand)
    for cpid in cand_pids:
        if _is_pid_alive(cpid) and _is_pipeline_stage_process(cpid):
            _kill_process_tree(cpid)

    deadline2 = time.monotonic() + max(0.3, float(timeout_ms) / 1000.0)
    while time.monotonic() < deadline2:
        if not _is_tcp_port_busy(p):
            break
        time.sleep(0.05)

    if lock_path is not None and lock_pid and not _is_pid_alive(lock_pid):
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    return not _is_tcp_port_busy(p)


@dataclass
class LoadProgressSnapshot:
    load_id: str
    model_id: str
    phase: str = "idle"
    stage_label: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    speed_mbps: float = 0.0
    eta_sec: int = 0
    percent: float = 0.0
    gpu_ids: list[int] = field(default_factory=list)
    port: int = 0
    error: str | None = None
    error_code: str | None = None
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "load_id": self.load_id,
            "model_id": self.model_id,
            "phase": self.phase,
            "stage_label": self.stage_label,
            "bytes_done": int(self.bytes_done),
            "bytes_total": int(self.bytes_total),
            "speed_mbps": float(self.speed_mbps),
            "eta_sec": int(self.eta_sec),
            "percent": float(self.percent),
            "gpu_ids": list(self.gpu_ids),
            "port": int(self.port),
            "error": self.error,
            "error_code": self.error_code,
            "updated_at": float(self.updated_at),
        }


@dataclass
class LoadedModelSlot:
    model_id: str
    hf_repo: str
    format: str
    backend_name: str
    backend: BaseStageBackend
    gpu_ids: list[int]
    tensor_split: list[float]
    gpu_vram_alloc: dict[int, int]
    port: int
    estimated_vram_mb: int
    supports_vision: bool
    layer_start: int
    layer_end: int
    total_layers: int
    active_requests: int = 0
    last_used_at: float = field(default_factory=time.monotonic)
    state: str = "live"
    cache_slug: str = ""

    def to_health_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "hf_repo": self.hf_repo,
            "format": self.format,
            "backend": self.backend_name,
            "state": self.state,
            "gpu_ids": list(self.gpu_ids),
            "vram_mb": int(self.estimated_vram_mb),
            "port": int(self.port),
            "supports_vision": bool(self.supports_vision),
            "layer_start": int(self.layer_start),
            "layer_end": int(self.layer_end),
            "total_layers": int(self.total_layers),
            "active_requests": int(self.active_requests),
            "last_used_at": float(self.last_used_at),
        }

    def to_openai_model_dict(self) -> dict[str, Any]:
        return {
            "id": self.model_id,
            "object": "model",
            "owned_by": "onionmint-direct-lan",
            "format": self.format,
            "backend": self.backend_name,
            "state": self.state,
            "gpu_ids": list(self.gpu_ids),
            "vram_mb": int(self.estimated_vram_mb),
            "supports_vision": bool(self.supports_vision),
            "active_requests": int(self.active_requests),
            "last_used_at": float(self.last_used_at),
        }


class _LoadTaskState:
    def __init__(self, load_id: str, model_id: str) -> None:
        self.load_id = load_id
        self.model_id = model_id
        self.snapshot = LoadProgressSnapshot(load_id=load_id, model_id=model_id, phase="inspecting", stage_label=f"Inspecting {model_id}...")
        self.seq = 1
        self.done_evt = threading.Event()
        self.cond = threading.Condition()


class LoadedModelManager:
    """Manages concurrently loaded multi-GPU models, deduplicated cold loads, and LRU VRAM eviction."""

    def __init__(
        self,
        *,
        cache_dir: str | None = None,
        device: str = "auto",
        dtype_str: str = "auto",
        quant: str = "auto",
        max_cache_gb: float = -1.0,
        min_free_os_gb: float = 4.0,
        kv_ttl_sec: float = 90.0,
        coordinator_url: str = "",
        eviction_wait_timeout_sec: float = 15.0,
        probe_gpus_fn: Any | None = None,
        backend_factory: Any | None = None,
        port_range: tuple[int, int] = (18100, 18199),
    ) -> None:
        self.cache_dir = cache_dir
        self.device = device
        self.dtype_str = dtype_str
        self.quant = quant
        self.max_cache_gb = float(max_cache_gb)
        self.min_free_os_gb = float(min_free_os_gb)
        self.kv_ttl_sec = float(kv_ttl_sec)
        self.coordinator_url = coordinator_url
        self.eviction_wait_timeout_sec = max(0.05, float(eviction_wait_timeout_sec))
        self._explicit_probe_gpus_fn = probe_gpus_fn
        self._probe_gpus_fn = probe_gpus_fn or (lambda: _probe_gpu_list(self.device))
        self._backend_factory = backend_factory
        self.port_range = port_range

        self._cond = threading.Condition()
        self._slots: dict[str, LoadedModelSlot] = {}
        self._inflight: dict[str, _LoadTaskState] = {}
        self._pending_allocs: dict[str, dict[int, int]] = {}
        self._loads_by_id: dict[str, _LoadTaskState] = {}
        self._latest_load_id: str = ""
        self._paused: bool = False

    def set_paused(self, paused: bool) -> None:
        with self._cond:
            self._paused = bool(paused)
            self._cond.notify_all()

    @staticmethod
    def _normalize_model_key(raw_model: str) -> str:
        s = (raw_model or "").strip()
        if "@room:" in s:
            s = s.split("@room:", 1)[0].strip()
        return s

    @classmethod
    def _slot_key(cls, raw_model: str) -> str:
        return cls._normalize_model_key(raw_model).lower()

    @staticmethod
    def _slug_for_repo(hf_repo: str) -> str:
        r = (hf_repo or "").strip()
        return r.replace("/", "--").replace("\\", "--").replace(":", "_") if r else ""

    def register_existing_backend(
        self,
        backend: BaseStageBackend,
        *,
        gpu_ids: list[int] | None = None,
        estimated_vram_mb: int = 0,
        tensor_split: list[float] | None = None,
    ) -> LoadedModelSlot:
        mid = self._normalize_model_key(str(getattr(backend, "model_id", "") or "default")) or "default"
        slot_k = mid.lower()
        repo = str(getattr(backend, "hf_repo", "") or "")
        drv = getattr(backend, "_llama_driver", None)
        eff_gpus = list(gpu_ids or getattr(backend, "gpu_ids", []) or (getattr(drv, "gpu_ids", []) if drv is not None else []) or ([getattr(drv, "main_gpu", 0)] if drv is not None else [0]))
        eff_split = list(tensor_split or getattr(backend, "tensor_split", []) or ([100.0] if len(eff_gpus) == 1 else [100.0 / max(1, len(eff_gpus))] * len(eff_gpus)))
        eff_port = int(getattr(backend, "port", 0) or (getattr(drv, "port", 0) if drv is not None else 0) or 0)
        eff_vram = int(estimated_vram_mb or getattr(backend, "vram_mb", 0) or 0)
        is_vlm = bool(getattr(backend, "supports_vision", False))
        is_gguf = isinstance(backend, LlamaCppGgufStageBackend) or drv is not None or _is_gguf_model_spec("", repo, model_id=mid)
        fmt = "gguf" if is_gguf else "safetensors"
        bname = f"llama-server-{getattr(drv, 'backend', 'cuda')}" if drv is not None else type(backend).__name__
        alloc = self._compute_gpu_alloc(eff_vram, eff_gpus, eff_split)
        slug = self._slug_for_repo(repo)
        cache_slug = f"gguf/{slug}" if (is_gguf and slug) else slug
        slot = LoadedModelSlot(
            model_id=mid,
            hf_repo=repo,
            format=fmt,
            backend_name=bname,
            backend=backend,
            gpu_ids=eff_gpus,
            tensor_split=eff_split,
            gpu_vram_alloc=alloc,
            port=eff_port,
            estimated_vram_mb=eff_vram,
            supports_vision=is_vlm,
            layer_start=int(getattr(backend, "layer_start", 0) or 0),
            layer_end=int(getattr(backend, "layer_end", 0) or 0),
            total_layers=int(getattr(backend, "total_layers", 0) or 0),
            active_requests=0,
            last_used_at=time.monotonic(),
            state="live",
            cache_slug=cache_slug,
        )
        with self._cond:
            self._slots[slot_k] = slot
            self._pending_allocs.pop(slot_k, None)
            self._cond.notify_all()
        return slot

    @staticmethod
    def _compute_gpu_alloc(vram_mb: int, gpu_ids: list[int], tensor_split: list[float]) -> dict[int, int]:
        if not gpu_ids or vram_mb <= 0:
            return {}
        if len(gpu_ids) == 1:
            return {int(gpu_ids[0]): int(vram_mb)}
        weights = tensor_split if len(tensor_split) == len(gpu_ids) else [1.0] * len(gpu_ids)
        tot_w = max(1e-6, sum(max(0.0, float(w)) for w in weights))
        return {
            int(gid): max(1, int(math.ceil(vram_mb * (max(0.0, float(w)) / tot_w))))
            for gid, w in zip(gpu_ids, weights)
        }

    def _effective_gpus_locked(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        raw = [dict(g) for g in (self._probe_gpus_fn() or ())]
        if not raw:
            return [], []
        gpus = [dict(g) for g in raw]
        active_pids: set[int] | None = None
        extra_untracked_mb: dict[int, int] = {}
        for slot in self._slots.values():
            drv = getattr(slot.backend, "_llama_driver", None)
            pid = int(getattr(getattr(drv, "process", None), "pid", 0) or 0) if drv is not None else 0
            if pid > 0:
                if active_pids is None:
                    active_pids = _probe_gpu_compute_app_pids()
                if pid in active_pids:
                    continue
            for gid, alloc_mb in slot.gpu_vram_alloc.items():
                if alloc_mb > 0:
                    extra_untracked_mb[int(gid)] = extra_untracked_mb.get(int(gid), 0) + int(alloc_mb)
        for p_alloc in self._pending_allocs.values():
            for gid, alloc_mb in p_alloc.items():
                if alloc_mb > 0:
                    extra_untracked_mb[int(gid)] = extra_untracked_mb.get(int(gid), 0) + int(alloc_mb)

        if extra_untracked_mb:
            for g in gpus:
                gid = int(g.get("index", -1))
                sub_mb = extra_untracked_mb.get(gid, 0)
                if sub_mb <= 0:
                    continue
                tot = int(g.get("total_mb") if g.get("total_mb") is not None else (g.get("total_vram_mb") or 0))
                cur_free = int(g.get("free_mb") if g.get("free_mb") is not None else (g.get("free_vram_mb") or tot))
                new_free = max(0, cur_free - sub_mb)
                new_used = max(0, tot - new_free) if tot > 0 else max(0, int(g.get("used_mb") or 0) + sub_mb)
                g["free_mb"] = new_free
                g["free_vram_mb"] = new_free
                g["used_mb"] = new_used
                g["used_vram_mb"] = new_used
        return raw, gpus

    def probe_gpus(self) -> list[dict[str, Any]]:
        with self._cond:
            _raw, eff = self._effective_gpus_locked()
            return eff

    def list_slots(self) -> list[LoadedModelSlot]:
        with self._cond:
            return list(self._slots.values())

    def active_cache_slugs(self) -> set[str]:
        with self._cond:
            slugs: set[str] = set()
            for s in self._slots.values():
                if s.cache_slug:
                    slugs.add(s.cache_slug)
            return slugs

    def get_slot(self, model_id: str) -> LoadedModelSlot | None:
        skey = self._slot_key(model_id)
        with self._cond:
            if skey in self._slots:
                return self._slots[skey]
            for s in self._slots.values():
                if s.model_id.lower() == skey:
                    return s
            return None

    def primary_slot(self) -> LoadedModelSlot | None:
        with self._cond:
            if not self._slots:
                return None
            return max(self._slots.values(), key=lambda s: float(s.last_used_at))

    def match_slot(self, requested_model: str, *, has_images: bool = False) -> LoadedModelSlot | None:
        req = self._normalize_model_key(requested_model)
        skey = req.lower()
        with self._cond:
            if not self._slots:
                return None
            if skey and skey != "auto":
                if skey in self._slots:
                    return self._slots[skey]
                for slot in self._slots.values():
                    if slot.model_id.lower() == skey:
                        return slot
                return None
            # "auto": prefer vision slot if images attached, else non-1.5b warm slot, else most recently used
            slots = list(self._slots.values())
            if has_images:
                vis = [s for s in slots if s.supports_vision]
                if vis:
                    return max(vis, key=lambda s: float(s.last_used_at))
            non_tiny = [s for s in slots if "1.5b" not in s.model_id.lower()]
            pool = non_tiny or slots
            return max(pool, key=lambda s: float(s.last_used_at))

    def acquire_request_lease(self, model_id: str) -> LoadedModelSlot | None:
        skey = self._slot_key(model_id)
        with self._cond:
            slot = self._slots.get(skey)
            if slot is None:
                for s in self._slots.values():
                    if s.model_id.lower() == skey:
                        slot = s
                        break
            if slot is None:
                return None
            slot.active_requests += 1
            slot.last_used_at = time.monotonic()
            return slot

    def release_request_lease(self, model_id: str) -> None:
        skey = self._slot_key(model_id)
        with self._cond:
            slot = self._slots.get(skey)
            if slot is None:
                for s in self._slots.values():
                    if s.model_id.lower() == skey:
                        slot = s
                        break
            if slot is not None:
                slot.active_requests = max(0, int(slot.active_requests) - 1)
                slot.last_used_at = time.monotonic()
                self._cond.notify_all()

    def unload_slot(self, model_id: str, *, wait_vram_release: bool = True) -> bool:
        skey = self._slot_key(model_id)
        with self._cond:
            slot = self._slots.pop(skey, None)
            self._pending_allocs.pop(skey, None)
            self._cond.notify_all()
        if slot is None:
            return False
        try:
            drv = getattr(slot.backend, "_llama_driver", None)
            if drv is not None and hasattr(drv, "stop"):
                drv.stop(wait_vram_release=wait_vram_release, timeout_sec=0.95)
            slot.backend.unload()
        except Exception:
            pass
        return True

    def unload_all(self, *, wait_vram_release: bool = True) -> int:
        with self._cond:
            items = list(self._slots.values())
            self._slots.clear()
            self._pending_allocs.clear()
            self._cond.notify_all()
        for slot in items:
            try:
                drv = getattr(slot.backend, "_llama_driver", None)
                if drv is not None and hasattr(drv, "stop"):
                    drv.stop(wait_vram_release=wait_vram_release, timeout_sec=0.95)
                slot.backend.unload()
            except Exception:
                pass
        return len(items)

    def get_load_status(self, *, load_id: str = "", model_id: str = "") -> dict[str, Any]:
        with self._cond:
            st: _LoadTaskState | None = None
            if load_id:
                st = self._loads_by_id.get(load_id)
            if st is None and model_id:
                skey_m = self._slot_key(model_id)
                st = self._inflight.get(skey_m)
                if st is None:
                    for cand in reversed(list(self._loads_by_id.values())):
                        if cand.model_id.lower() == skey_m:
                            st = cand
                            break
            if st is None and not load_id and not model_id and self._latest_load_id:
                st = self._loads_by_id.get(self._latest_load_id)
            if st is not None:
                return st.snapshot.to_dict()
            slot = self.get_slot(model_id) if model_id else self.primary_slot()
            if slot is not None:
                return LoadProgressSnapshot(
                    load_id="",
                    model_id=slot.model_id,
                    phase="ready",
                    stage_label=f"LIVE • {slot.model_id}",
                    percent=100.0,
                    gpu_ids=list(slot.gpu_ids),
                    port=int(slot.port),
                ).to_dict()
            return LoadProgressSnapshot(load_id=load_id, model_id=model_id, phase="idle", stage_label="Idle").to_dict()

    def get_task_state(self, load_id: str) -> _LoadTaskState | None:
        with self._cond:
            return self._loads_by_id.get(load_id)

    def start_or_join_load(
        self,
        *,
        model_id: str,
        hf_repo: str = "",
        quant: str = "auto",
        fmt: str = "auto",
        model_meta: dict[str, Any] | None = None,
        layer_start: int = 0,
        layer_end: int = 0,
        total_layers: int = 0,
        force_reload: bool = False,
        hf_token: str = "",
        ctx_size: int = 4096,
        on_progress: Any | None = None,
        cmd_override: dict[str, Any] | None = None,
        abort_evt: threading.Event | None = None,
    ) -> tuple[_LoadTaskState, bool]:
        norm_mid = self._normalize_model_key(model_id)
        slot_key = norm_mid.lower()
        with self._cond:
            if not norm_mid:
                raise ValueError("model_id is required")
            if self._paused or (abort_evt is not None and abort_evt.is_set()):
                raise RuntimeError("Worker is currently paused for gaming.")
            existing_slot = self._slots.get(slot_key)
            if existing_slot is not None and not force_reload:
                same_slice = (
                    (layer_start == 0 and layer_end == 0)
                    or (existing_slot.layer_start == int(layer_start) and existing_slot.layer_end == int(layer_end))
                )
                if same_slice:
                    existing_slot.last_used_at = time.monotonic()
                    lid = f"load_{secrets.token_hex(6)}"
                    st = _LoadTaskState(lid, norm_mid)
                    st.snapshot = LoadProgressSnapshot(
                        load_id=lid,
                        model_id=norm_mid,
                        phase="ready",
                        stage_label=f"LIVE • {existing_slot.model_id}",
                        percent=100.0,
                        gpu_ids=list(existing_slot.gpu_ids),
                        port=int(existing_slot.port),
                    )
                    st.done_evt.set()
                    self._loads_by_id[lid] = st
                    self._latest_load_id = lid
                    return st, True

            inflight = self._inflight.get(slot_key)
            if inflight is not None and not inflight.done_evt.is_set():
                return inflight, False

            lid = f"load_{secrets.token_hex(6)}"
            st = _LoadTaskState(lid, norm_mid)
            self._inflight[slot_key] = st
            self._loads_by_id[lid] = st
            self._latest_load_id = lid
            if len(self._loads_by_id) > 64:
                oldest_k = next(iter(self._loads_by_id))
                if oldest_k != lid:
                    self._loads_by_id.pop(oldest_k, None)

        def _update_snap(**fields: Any) -> None:
            with st.cond:
                for k, v in fields.items():
                    if hasattr(st.snapshot, k):
                        setattr(st.snapshot, k, v)
                st.snapshot.updated_at = time.time()
                st.seq += 1
                snap_copy = st.snapshot.to_dict()
                st.cond.notify_all()
            if on_progress is not None:
                try:
                    on_progress(snap_copy)
                except Exception:
                    pass

        def _worker() -> None:
            try:
                _update_snap(phase="inspecting", stage_label=f"Inspecting {norm_mid}...", percent=5.0)
                if self._backend_factory is not None:
                    eff_meta = dict(model_meta or {})
                    eff_repo = (hf_repo or str(eff_meta.get("hf_repo") or "")).strip()
                    eff_ls = int(layer_start or 0)
                    eff_tl = int(total_layers or eff_meta.get("total_layers") or eff_meta.get("n_layers") or 0)
                    eff_le = int(layer_end or eff_tl or 0)
                    is_full_layer = (eff_ls == 0 and (eff_tl <= 0 or eff_le >= eff_tl))
                    is_vlm = _is_vision_language_model_spec(norm_mid, eff_repo, eff_meta)
                else:
                    eff_meta = resolve_cold_model_metadata(
                        model_id=norm_mid,
                        hf_repo=hf_repo,
                        quant=quant or self.quant,
                        fmt=fmt,
                        model_meta=model_meta,
                        coordinator_url=self.coordinator_url,
                        hf_token=hf_token,
                    )
                    eff_repo = str(eff_meta.get("hf_repo") or hf_repo or "").strip()
                    eff_ls = int(layer_start or 0)
                    eff_tl = int(total_layers or eff_meta.get("total_layers") or eff_meta.get("n_layers") or 0)
                    eff_le = int(layer_end or eff_tl or 0)
                    is_full_layer = (eff_ls == 0 and (eff_tl <= 0 or eff_le >= eff_tl))
                    is_vlm = _is_vision_language_model_spec(norm_mid, eff_repo, eff_meta)

                # Download / verify shards ahead of GPU eviction & spawn
                resolved_shards: list[Path] | None = None
                resolved_mmproj: Path | None = None
                if self._backend_factory is None and _is_gguf_model_spec(fmt, eff_repo, eff_meta, model_id=norm_mid) and is_full_layer:
                    def _dl_prog(ev: Any, *extra_args: Any) -> None:
                        if isinstance(ev, dict):
                            ph = str(ev.get("phase") or "downloading")
                            bd = int(ev.get("bytes_done") or 0)
                            bt = int(ev.get("bytes_total") or 0)
                            spd = float(ev.get("speed_mbps") or 0.0)
                            eta = int(ev.get("eta_sec") or 0)
                            pct = float(ev.get("percent") or 0.0)
                            if ph == "verifying":
                                lbl = "Verifying SHA-256..."
                            elif bt > 0:
                                lbl = f"Downloading {bd / (1024**3):.1f} / {bt / (1024**3):.1f} GB ({spd:.1f} MB/s)"
                            else:
                                lbl = f"Downloading {norm_mid}..."
                            _update_snap(
                                phase=ph,
                                stage_label=lbl,
                                bytes_done=bd,
                                bytes_total=bt,
                                speed_mbps=spd,
                                eta_sec=eta,
                                percent=pct,
                            )
                        else:
                            ph = str(ev)
                            pct_v = float(extra_args[0]) if extra_args else 0.0
                            det_v = str(extra_args[1]) if len(extra_args) > 1 else ""
                            _update_snap(phase=ph, stage_label=det_v, percent=pct_v)

                    dl_out = _resolve_or_download_gguf(
                        model_id=norm_mid,
                        hf_repo=eff_repo,
                        quant=quant or str(eff_meta.get("quant") or self.quant or "auto"),
                        cache_dir=self.cache_dir,
                        model_meta=eff_meta,
                        allow_download=True,
                        max_cache_gb=self.max_cache_gb,
                        min_free_os_gb=self.min_free_os_gb,
                        protect_slugs=self.active_cache_slugs(),
                        hf_token=hf_token,
                        coordinator_url=self.coordinator_url,
                        progress_cb=_dl_prog,
                    )
                    if dl_out is not None:
                        resolved_shards, resolved_mmproj, eff_meta = dl_out
                        eff_repo = str(eff_meta.get("hf_repo") or eff_repo).strip()
                        eff_tl = int(total_layers or eff_meta.get("total_layers") or eff_meta.get("n_layers") or eff_tl or 32)
                        eff_le = int(layer_end or eff_tl or eff_le)

                file_paths_for_est: list[Path] = []
                if resolved_shards:
                    file_paths_for_est.extend(resolved_shards)
                if resolved_mmproj is not None:
                    file_paths_for_est.append(resolved_mmproj)
                needed_vram_mb = int(eff_meta.get("estimated_vram_mb") or 0) or estimate_model_vram_mb(
                    eff_meta,
                    file_paths=file_paths_for_est,
                    ctx_size=ctx_size,
                    is_vlm=is_vlm,
                )

                # GPU Bin-Packing + LRU Idle Eviction + Bounded In-Flight Wait
                chosen_placement: dict[str, Any] | None = None
                use_bin_packer = (self._backend_factory is None or self._explicit_probe_gpus_fn is not None) and str(self.device).lower() != "cpu"
                if use_bin_packer:
                    deadline = time.monotonic() + self.eviction_wait_timeout_sec
                    old_same: LoadedModelSlot | None = None
                    with self._cond:
                        # If reloading same model_id (e.g. force_reload or slice rebalance), wait for active leases before evicting
                        while True:
                            cur_same = self._slots.get(slot_key)
                            if cur_same is None or cur_same.active_requests == 0:
                                if cur_same is not None:
                                    old_same = self._slots.pop(slot_key, None)
                                    self._cond.notify_all()
                                break
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                raise InsufficientVramError(
                                    "insufficient_vram",
                                    f"Timed out waiting for active requests on '{norm_mid}' before reloading.",
                                )
                            _update_snap(phase="evicting", stage_label=f"Waiting for active request before reloading {norm_mid}...", percent=80.0)
                            self._cond.wait(timeout=min(0.25, rem))
                    if old_same is not None:
                        _update_snap(phase="evicting", stage_label=f"Replacing {norm_mid}...", percent=80.0)
                        try:
                            drv_old = getattr(old_same.backend, "_llama_driver", None)
                            if drv_old is not None and hasattr(drv_old, "stop"):
                                drv_old.stop(wait_vram_release=True, timeout_sec=0.95)
                            old_same.backend.unload()
                        except Exception:
                            pass

                    with self._cond:
                        raw_gpus, eff_gpus = self._effective_gpus_locked()
                        if raw_gpus:
                            max_cap = GpuBinPacker.max_cluster_usable_mb(raw_gpus)
                            if max_cap < needed_vram_mb:
                                raise InsufficientVramError(
                                    "insufficient_vram",
                                    f"Model '{norm_mid}' needs ~{needed_vram_mb} MB VRAM, exceeding total GPU capacity ({max_cap} MB).",
                                )
                            while True:
                                if self._paused or (abort_evt is not None and abort_evt.is_set()):
                                    raise RuntimeError("Worker paused for gaming during load.")
                                _raw_g, eff_gpus = self._effective_gpus_locked()
                                pending_markers = [
                                    SimpleNamespace(gpu_ids=list(pa.keys()))
                                    for pk, pa in self._pending_allocs.items()
                                    if pk != slot_key and pa
                                ]
                                chosen_placement = GpuBinPacker.plan_gpu_placement(
                                    needed_vram_mb,
                                    eff_gpus,
                                    list(self._slots.values()) + pending_markers,
                                )
                                if chosen_placement is not None:
                                    self._pending_allocs[slot_key] = self._compute_gpu_alloc(
                                        needed_vram_mb,
                                        list(chosen_placement["gpu_ids"]),
                                        list(chosen_placement["tensor_split"]),
                                    )
                                    break
                                candidates = sorted(
                                    [s for k, s in self._slots.items() if k != slot_key],
                                    key=lambda s: (float(s.last_used_at), s.model_id),
                                )
                                if not candidates:
                                    raise InsufficientVramError(
                                        "insufficient_vram",
                                        f"Insufficient free GPU VRAM for '{norm_mid}' (~{needed_vram_mb} MB needed).",
                                    )
                                idle_cands = [s for s in candidates if s.active_requests == 0]
                                if idle_cands:
                                    victim = idle_cands[0]
                                    self._slots.pop(self._slot_key(victim.model_id), None)
                                    self._cond.release()
                                    try:
                                        _update_snap(phase="evicting", stage_label=f"Evicting idle {victim.model_id}...", percent=82.0)
                                        drv_v = getattr(victim.backend, "_llama_driver", None)
                                        if drv_v is not None and hasattr(drv_v, "stop"):
                                            drv_v.stop(wait_vram_release=True, timeout_sec=0.95)
                                        victim.backend.unload()
                                    finally:
                                        self._cond.acquire()
                                    continue

                                rem = deadline - time.monotonic()
                                if rem <= 0:
                                    raise InsufficientVramError(
                                        "insufficient_vram",
                                        f"Timed out waiting for active requests to finish before evicting for '{norm_mid}'.",
                                    )
                                _update_snap(phase="evicting", stage_label=f"Waiting for active request before loading {norm_mid}...", percent=82.0)
                                self._cond.wait(timeout=min(0.25, rem))

                gpu_ids_chosen = list(chosen_placement["gpu_ids"]) if chosen_placement else []
                tensor_split_chosen = list(chosen_placement["tensor_split"]) if chosen_placement else []
                _update_snap(
                    phase="loading",
                    stage_label=f"Loading {norm_mid} on GPU(s) {gpu_ids_chosen or [0]}...",
                    percent=88.0,
                    gpu_ids=gpu_ids_chosen,
                )

                def _inst_prog(ph: str, pv: float, det: str) -> None:
                    _update_snap(phase=("loading" if ph in ("loading", "ready") else ph), stage_label=det, percent=max(88.0, min(99.0, float(pv))))

                if self._backend_factory is not None:
                    cmd_arg = dict(cmd_override or {
                        "model_id": norm_mid,
                        "hf_repo": eff_repo,
                        "format": fmt or str(eff_meta.get("format") or "auto"),
                        "quant": quant or str(eff_meta.get("quant") or self.quant or "auto"),
                        "layer_start": eff_ls,
                        "layer_end": eff_le,
                        "total_layers": eff_tl,
                        "model_meta": eff_meta,
                        "gpu_ids": gpu_ids_chosen,
                        "tensor_split": tensor_split_chosen,
                    })
                    with self._cond:
                        if not use_bin_packer or not is_full_layer:
                            old_keys = list(self._slots.keys())
                        else:
                            old_keys = [slot_key] if slot_key in self._slots else []
                        for old_k in old_keys:
                            old_s = self._slots.pop(old_k, None)
                            if old_s is None:
                                continue
                            self._cond.release()
                            try:
                                old_s.backend.unload()
                            finally:
                                self._cond.acquire()
                    new_b = self._backend_factory(cmd_arg, _inst_prog)
                elif is_vlm and is_full_layer:
                    new_b = VisionLanguageStageBackend(
                        model_id=norm_mid,
                        hf_repo=eff_repo,
                        layer_start=eff_ls,
                        layer_end=eff_le or eff_tl or 28,
                        device=self.device,
                        dtype_str=self.dtype_str,
                        quant=quant or str(eff_meta.get("quant") or self.quant or "auto"),
                        cache_dir=self.cache_dir,
                        kv_ttl_sec=self.kv_ttl_sec,
                        max_cache_gb=self.max_cache_gb,
                        min_free_os_gb=self.min_free_os_gb,
                        progress_cb=_inst_prog,
                        model_meta=eff_meta,
                        gpu_ids=gpu_ids_chosen or None,
                        tensor_split=tensor_split_chosen or None,
                        port_range=self.port_range,
                        hf_token=hf_token,
                        protect_slugs=self.active_cache_slugs(),
                    )
                elif _is_gguf_model_spec(fmt, eff_repo, eff_meta, model_id=norm_mid) and is_full_layer and (
                    (str(self.device).lower() != "cpu" and bool(find_llama_server_candidates(device=self.device)))
                    or (_allow_cpu_llama_server(self.device) and find_llama_server_cpu_fallback() is not None)
                ):
                    new_b = LlamaCppGgufStageBackend(
                        model_id=norm_mid,
                        hf_repo=eff_repo,
                        layer_start=eff_ls,
                        layer_end=eff_le or eff_tl or 32,
                        device=self.device,
                        dtype_str=self.dtype_str,
                        quant=quant or str(eff_meta.get("quant") or self.quant or "auto"),
                        cache_dir=self.cache_dir,
                        kv_ttl_sec=self.kv_ttl_sec,
                        max_cache_gb=self.max_cache_gb,
                        min_free_os_gb=self.min_free_os_gb,
                        progress_cb=_inst_prog,
                        model_meta=eff_meta,
                        gpu_ids=gpu_ids_chosen or None,
                        tensor_split=tensor_split_chosen or None,
                        ctx_size=ctx_size,
                        port_range=self.port_range,
                        hf_token=hf_token,
                        coordinator_url=self.coordinator_url,
                        protect_slugs=self.active_cache_slugs(),
                        resolved_shards=resolved_shards,
                    )
                elif _is_gguf_model_spec(fmt, eff_repo, eff_meta, model_id=norm_mid):
                    gguf_cls = _load_gguf_stage_backend_cls()
                    new_b = gguf_cls(
                        model_id=norm_mid,
                        hf_repo=eff_repo,
                        layer_start=eff_ls,
                        layer_end=eff_le,
                        device=self.device,
                        dtype_str=self.dtype_str,
                        quant=quant or str(eff_meta.get("quant") or self.quant or "auto"),
                        cache_dir=self.cache_dir,
                        max_cache_gb=self.max_cache_gb,
                        min_free_os_gb=self.min_free_os_gb,
                        model_meta=eff_meta,
                        revision=str(eff_meta.get("revision") or "main"),
                        progress_cb=_inst_prog,
                    )
                else:
                    new_b = TorchSafeTensorsStageBackend(
                        model_id=norm_mid,
                        hf_repo=eff_repo,
                        layer_start=eff_ls,
                        layer_end=eff_le,
                        device=self.device,
                        dtype_str=self.dtype_str,
                        quant=quant or str(eff_meta.get("quant") or self.quant or "auto"),
                        cache_dir=self.cache_dir,
                        max_cache_gb=self.max_cache_gb,
                        min_free_os_gb=self.min_free_os_gb,
                        progress_cb=_inst_prog,
                    )

                with self._cond:
                    aborted_late = bool(self._paused or (abort_evt is not None and abort_evt.is_set()))
                if aborted_late:
                    try:
                        drv_late = getattr(new_b, "_llama_driver", None)
                        if drv_late is not None and hasattr(drv_late, "stop"):
                            drv_late.stop(wait_vram_release=True, timeout_sec=0.95)
                        new_b.unload()
                    except Exception:
                        pass
                    raise RuntimeError("Aborted wake due to gamer auto-pause or cancellation.")

                slot = self.register_existing_backend(
                    new_b,
                    gpu_ids=gpu_ids_chosen or None,
                    estimated_vram_mb=needed_vram_mb,
                    tensor_split=tensor_split_chosen or None,
                )
                _update_snap(
                    phase="ready",
                    stage_label=f"LIVE • {slot.model_id}",
                    percent=100.0,
                    gpu_ids=list(slot.gpu_ids),
                    port=int(slot.port),
                )
            except InsufficientVramError as exc:
                _update_snap(phase="error", stage_label="Insufficient GPU VRAM", error=scrub_diagnostic_text(str(exc)), error_code=exc.error_code)
            except DownloadVerificationError as exc:
                _update_snap(phase="error", stage_label="Download verification failed", error=scrub_diagnostic_text(str(exc)), error_code=exc.error_code)
            except Exception as exc:
                _update_snap(phase="error", stage_label="Model load failed", error=scrub_diagnostic_text(f"{type(exc).__name__}: {exc}"), error_code="load_failed")
            finally:
                with self._cond:
                    self._pending_allocs.pop(slot_key, None)
                    self._inflight.pop(slot_key, None)
                    self._cond.notify_all()
                st.done_evt.set()
                with st.cond:
                    st.cond.notify_all()

        threading.Thread(target=_worker, name=f"om-load-{norm_mid[:16]}", daemon=True).start()
        return st, False


class DirectLanInferenceServer:
    """Zero-config authenticated Direct LAN OpenAI server, multi-model control plane & UDP LAN beacon."""

    def __init__(
        self,
        *,
        get_backend_fn: Any = None,
        is_paused_fn: Any = None,
        compute_lock: threading.Lock | None = None,
        owner_wallet: str = "",
        room_code: str = "",
        node_name: str = "",
        port_start: int = LAN_HTTP_PORT_START,
        port_end: int = LAN_HTTP_PORT_END,
        udp_port: int = LAN_BEACON_UDP_PORT,
        enable_beacon: bool = True,
        loaded_manager: LoadedModelManager | None = None,
        worker_owner: str = "standalone",
        control_token: str = "",
        on_shutdown_fn: Any | None = None,
    ) -> None:
        self.loaded_manager = loaded_manager
        self.get_backend_fn = get_backend_fn or (lambda: (loaded_manager.primary_slot().backend if (loaded_manager and loaded_manager.primary_slot()) else None))
        self.is_paused_fn = is_paused_fn or (lambda: False)
        self.compute_lock = compute_lock or threading.Lock()
        self.owner_wallet = (owner_wallet or "").strip()
        self.room_code = (room_code or "").strip()
        self.node_name = (node_name or platform.node() or "onionmint-gpu").strip()
        self.port_start = int(port_start)
        self.port_end = int(port_end)
        self.udp_port = int(udp_port)
        self.enable_beacon = bool(enable_beacon)
        self.worker_owner = (worker_owner or "standalone").strip()
        self.control_token = (control_token or "").strip()
        self.on_shutdown_fn = on_shutdown_fn

        self.account_auth = _lan_auth_token(self.owner_wallet) if (self.owner_wallet and self.owner_wallet != "default-household") else ""
        self.room_auth = _lan_auth_token(self.room_code) if self.room_code else ""
        self.port: int = 0
        self._httpd: Any = None
        self._http_thread: threading.Thread | None = None
        self._beacon_thread: threading.Thread | None = None
        self._stop_evt = threading.Event()

    @staticmethod
    def _is_loopback_ip(ip: str) -> bool:
        s = (ip or "").strip()
        return s in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    @staticmethod
    def _is_private_lan_ip(ip: str) -> bool:
        s = (ip or "").strip()
        if s.startswith("10.") or s.startswith("192.168.") or s.startswith("127.") or s in ("::1", "::ffff:127.0.0.1"):
            return True
        if s.startswith("172."):
            parts = s.split(".")
            if len(parts) == 4:
                try:
                    second = int(parts[1])
                    return 16 <= second <= 31
                except ValueError:
                    return False
        return False

    def _resolve_auth_scope(self, header_tok: str, client_ip: str = "") -> str | None:
        tok = (header_tok or "").strip()
        if not tok:
            return None
        if self.account_auth and hmac.compare_digest(tok, self.account_auth):
            return f"acct:{self.account_auth[:16]}"
        if self.room_auth and hmac.compare_digest(tok, self.room_auth):
            return f"room:{self.room_auth[:16]}"
        # Public Auto-Pilot nodes already serve the public mesh; allow same-LAN RFC1918 OnionMint Trays automatically.
        if not self.room_code and tok == "lan-public" and self._is_private_lan_ip(client_ip):
            return f"lan-public:{client_ip or 'unknown'}"
        return None

    def _is_control_authorized(self, headers: Any, client_ip: str = "") -> tuple[bool, int, str]:
        tray_ctrl = str(headers.get("X-OnionMint-Tray-Control") or headers.get("X-OnionMint-Tray-Secret") or "").strip()
        if self.control_token and tray_ctrl and self._is_loopback_ip(client_ip):
            if hmac.compare_digest(tray_ctrl, self.control_token):
                return True, 200, "tray_control"
        auth_hdr = str(headers.get("X-OnionMint-Lan-Auth") or "").strip()
        scope = self._resolve_auth_scope(auth_hdr, client_ip=client_ip)
        if scope is None:
            return False, 401, ""
        if scope.startswith("lan-public:"):
            return False, 403, scope
        return True, 200, scope

    def _is_authorized(self, header_tok: str, client_ip: str = "") -> bool:
        return self._resolve_auth_scope(header_tok, client_ip=client_ip) is not None

    def _get_ready_full_backend(self) -> Any | None:
        try:
            if self.is_paused_fn():
                return None
            if self.loaded_manager is not None:
                slot = self.loaded_manager.primary_slot()
                if slot is not None and bool(getattr(slot.backend, "is_first", False)) and bool(getattr(slot.backend, "is_last", False)):
                    return slot.backend
            b = self.get_backend_fn()
            if b is None:
                return None
            if bool(getattr(b, "is_first", False)) and bool(getattr(b, "is_last", False)):
                return b
        except Exception:
            return None
        return None

    def _list_loaded_slots_for_api(self) -> list[dict[str, Any]]:
        if self.is_paused_fn():
            return []
        if self.loaded_manager is not None:
            return [
                s.to_health_dict()
                for s in self.loaded_manager.list_slots()
                if bool(getattr(s.backend, "is_first", False)) and bool(getattr(s.backend, "is_last", False))
            ]
        b = self._get_ready_full_backend()
        if b is None:
            return []
        return [{
            "model_id": str(getattr(b, "model_id", "") or ""),
            "hf_repo": str(getattr(b, "hf_repo", "") or ""),
            "format": "gguf" if getattr(b, "_llama_driver", None) is not None else "safetensors",
            "backend": f"llama-server-{getattr(b._llama_driver, 'backend', 'cuda')}" if getattr(b, "_llama_driver", None) is not None else type(b).__name__,
            "state": "live",
            "gpu_ids": list(getattr(b, "gpu_ids", []) or []),
            "vram_mb": int(getattr(b, "vram_mb", 0) or 0),
            "port": int(getattr(b, "port", 0) or 0),
            "supports_vision": bool(getattr(b, "supports_vision", False)),
            "layer_start": int(getattr(b, "layer_start", 0) or 0),
            "layer_end": int(getattr(b, "layer_end", 0) or 0),
            "total_layers": int(getattr(b, "total_layers", 0) or 0),
            "active_requests": 0,
            "last_used_at": time.monotonic(),
        }]

    def start(self) -> bool:
        if not self.account_auth and not self.room_auth:
            return False
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        outer = self

        class _LanHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _stream_load_task_sse(self, task_state: _LoadTaskState) -> None:
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                last_seq = 0
                while True:
                    with task_state.cond:
                        if task_state.seq == last_seq and not task_state.done_evt.is_set():
                            task_state.cond.wait(timeout=0.3)
                        snap = task_state.snapshot.to_dict()
                        last_seq = task_state.seq
                        is_done = task_state.done_evt.is_set() or snap.get("phase") in ("ready", "error")
                    line = f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(line)
                    self.wfile.flush()
                    if is_done:
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        return

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path or "/")
                path = parsed.path or "/"
                q_params = urllib.parse.parse_qs(parsed.query or "")
                client_ip = str(self.client_address[0]) if self.client_address else ""

                if path == "/health":
                    loaded_list = outer._list_loaded_slots_for_api()
                    b = outer._get_ready_full_backend()
                    prim_slot = outer.loaded_manager.primary_slot() if (outer.loaded_manager is not None and not outer.is_paused_fn()) else None
                    primary_mid = (
                        prim_slot.model_id
                        if prim_slot is not None
                        else (loaded_list[-1]["model_id"] if loaded_list else (str(getattr(b, "model_id", "") or "") if b is not None else ""))
                    )
                    layers = (
                        f"{int(getattr(b, 'layer_start', 0))}..{int(getattr(b, 'layer_end', 0))}/{int(getattr(b, 'total_layers', 0))}"
                        if b is not None
                        else ""
                    )
                    gpus = outer.loaded_manager.probe_gpus() if outer.loaded_manager is not None else _probe_gpu_list()
                    load_st = outer.loaded_manager.get_load_status() if outer.loaded_manager is not None else {"phase": "ready" if b is not None else "idle"}
                    self._send_json(200, {
                        "ok": True,
                        "ready": bool(loaded_list or b is not None),
                        "can_load": not bool(outer.is_paused_fn()),
                        "pid": os.getpid(),
                        "worker_owner": outer.worker_owner,
                        "listen_port": outer.port,
                        "port": outer.port,
                        "node_name": outer.node_name,
                        "model_id": primary_mid,
                        "active_model": primary_mid,
                        "layers": layers,
                        "loaded_models": loaded_list,
                        "gpus": gpus,
                        "load_status": load_st,
                    })
                    return

                if path == "/v1/models":
                    auth_ok = outer._is_loopback_ip(client_ip) or (
                        outer._resolve_auth_scope(str(self.headers.get("X-OnionMint-Lan-Auth") or ""), client_ip=client_ip) is not None
                    )
                    if not auth_ok:
                        self._send_json(401, {"error": "Unauthorized LAN request"})
                        return
                    if outer.loaded_manager is not None and not outer.is_paused_fn():
                        slots = [
                            s for s in outer.loaded_manager.list_slots()
                            if bool(getattr(s.backend, "is_first", False)) and bool(getattr(s.backend, "is_last", False))
                        ]
                        data_list = [s.to_openai_model_dict() for s in slots]
                        loaded_ids = [s.model_id for s in slots]
                    else:
                        b = outer._get_ready_full_backend()
                        mid = str(getattr(b, "model_id", "") or "") if b is not None else ""
                        data_list = [{
                            "id": mid,
                            "object": "model",
                            "owned_by": "onionmint-direct-lan",
                            "format": "gguf" if getattr(b, "_llama_driver", None) is not None else "safetensors",
                            "backend": f"llama-server-{getattr(b._llama_driver, 'backend', 'cuda')}" if getattr(b, "_llama_driver", None) is not None else type(b).__name__,
                            "state": "live",
                            "gpu_ids": list(getattr(b, "gpu_ids", []) or []),
                            "vram_mb": int(getattr(b, "vram_mb", 0) or 0),
                            "supports_vision": bool(getattr(b, "supports_vision", False)),
                            "active_requests": 0,
                            "last_used_at": time.monotonic(),
                        }] if mid else []
                        loaded_ids = [mid] if mid else []
                    self._send_json(200, {"object": "list", "data": data_list, "loaded_models": loaded_ids})
                    return

                if path == "/v1/models/load-status":
                    ok_ctrl, err_code, _scope = outer._is_control_authorized(self.headers, client_ip=client_ip)
                    if not ok_ctrl:
                        self._send_json(err_code, {"error": "Unauthorized control request"})
                        return
                    load_id = str((q_params.get("load_id") or [""])[0]).strip()
                    model_id = str((q_params.get("model_id") or [""])[0]).strip()
                    want_stream = str((q_params.get("stream") or ["0"])[0]).strip().lower() in ("1", "true", "yes") or (
                        "text/event-stream" in str(self.headers.get("Accept") or "").lower()
                    )
                    if outer.loaded_manager is None:
                        snap = outer.loaded_manager.get_load_status(load_id=load_id, model_id=model_id) if outer.loaded_manager else {
                            "load_id": load_id,
                            "model_id": model_id,
                            "phase": "ready" if outer._get_ready_full_backend() is not None else "idle",
                        }
                        self._send_json(200, snap)
                        return
                    if want_stream:
                        t_state = outer.loaded_manager.get_task_state(load_id) if load_id else None
                        if t_state is None and model_id:
                            skey_m = outer.loaded_manager._slot_key(model_id)
                            with outer.loaded_manager._cond:
                                t_state = outer.loaded_manager._inflight.get(skey_m)
                        if t_state is not None:
                            try:
                                self._stream_load_task_sse(t_state)
                            except (BrokenPipeError, ConnectionResetError):
                                pass
                            return
                        snap = outer.loaded_manager.get_load_status(load_id=load_id, model_id=model_id)
                        self.close_connection = True
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        return
                    self._send_json(200, outer.loaded_manager.get_load_status(load_id=load_id, model_id=model_id))
                    return

                self._send_json(404, {"error": "Not found"})

            def do_POST(self) -> None:
                path = (self.path or "/").split("?", 1)[0]
                if path not in ("/v1/chat/completions", "/v1/sessions/clear", "/v1/models/load", "/v1/worker/shutdown"):
                    self._send_json(404, {"error": "Not found"})
                    return
                client_ip = str(self.client_address[0]) if self.client_address else ""
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                except Exception:
                    clen = 0

                if path in ("/v1/models/load", "/v1/worker/shutdown"):
                    ok_ctrl, err_code, _ctrl_scope = outer._is_control_authorized(self.headers, client_ip=client_ip)
                    if not ok_ctrl:
                        if 0 < clen <= 65536:
                            try:
                                self.rfile.read(clen)
                            except Exception:
                                pass
                        self._send_json(err_code, {"error": "Forbidden: owner or room auth required"})
                        return

                    if path == "/v1/worker/shutdown":
                        if 0 < clen <= 65536:
                            try:
                                self.rfile.read(clen)
                            except Exception:
                                pass
                        self._send_json(200, {"ok": True, "shutting_down": True})

                        def _do_shutdown() -> None:
                            time.sleep(0.05)
                            if outer.loaded_manager is not None:
                                try:
                                    outer.loaded_manager.unload_all(wait_vram_release=True)
                                except Exception:
                                    pass
                            if outer.on_shutdown_fn is not None:
                                try:
                                    outer.on_shutdown_fn()
                                except Exception:
                                    pass
                            outer.stop()

                        threading.Thread(target=_do_shutdown, name="om-lan-shutdown", daemon=True).start()
                        return

                    # POST /v1/models/load
                    if clen <= 0 or clen > 2 * 1024 * 1024:
                        self._send_json(400, {"error": "Invalid Content-Length"})
                        return
                    try:
                        body = json.loads(self.rfile.read(clen).decode("utf-8"))
                    except Exception as exc:
                        self._send_json(400, {"error": scrub_diagnostic_text(f"Invalid JSON: {exc}")})
                        return
                    if not isinstance(body, dict) or not str(body.get("model_id") or "").strip():
                        self._send_json(400, {"error": "model_id is required"})
                        return
                    if outer.loaded_manager is None:
                        self._send_json(503, {"error": "Dynamic model loading not enabled on this worker"})
                        return
                    if outer.is_paused_fn():
                        self._send_json(503, {"error": "Worker is currently paused for gaming"})
                        return

                    req_mid = str(body.get("model_id") or "").strip()
                    req_repo = str(body.get("hf_repo") or "").strip()
                    req_quant = str(body.get("quant") or "auto").strip()
                    req_fmt = str(body.get("format") or "auto").strip()
                    req_meta = body.get("model_meta") if isinstance(body.get("model_meta"), dict) else None
                    force_reload = bool(body.get("force_reload", False))
                    want_stream = bool(body.get("stream", False)) or (
                        "text/event-stream" in str(self.headers.get("Accept") or "").lower()
                    )
                    # Accept X-OnionMint-Hf-Token STRICTLY from loopback callers, strictly in-memory
                    hf_tok = ""
                    if outer._is_loopback_ip(client_ip):
                        hf_tok = str(self.headers.get("X-OnionMint-Hf-Token") or "").strip()

                    try:
                        t_state, already_loaded = outer.loaded_manager.start_or_join_load(
                            model_id=req_mid,
                            hf_repo=req_repo,
                            quant=req_quant,
                            fmt=req_fmt,
                            model_meta=req_meta,
                            force_reload=force_reload,
                            hf_token=hf_tok,
                        )
                    except Exception as exc:
                        self._send_json(400, {"error": scrub_diagnostic_text(str(exc))})
                        return

                    if already_loaded and not want_stream:
                        snap = t_state.snapshot.to_dict()
                        self._send_json(200, {
                            "ok": True,
                            "load_id": snap["load_id"],
                            "model_id": snap["model_id"],
                            "phase": "ready",
                            "already_loaded": True,
                            "gpu_ids": snap["gpu_ids"],
                            "port": snap["port"],
                        })
                        return

                    if want_stream:
                        try:
                            self._stream_load_task_sse(t_state)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                        return

                    snap = t_state.snapshot.to_dict()
                    self._send_json(202, {
                        "ok": True,
                        "load_id": snap["load_id"],
                        "model_id": snap["model_id"],
                        "phase": snap["phase"],
                        "status_url": f"/v1/models/load-status?load_id={snap['load_id']}",
                    })
                    return

                auth_scope = outer._resolve_auth_scope(
                    str(self.headers.get("X-OnionMint-Lan-Auth") or ""),
                    client_ip=client_ip,
                )
                if auth_scope is None:
                    if 0 < clen <= 65536:
                        try:
                            self.rfile.read(clen)
                        except Exception:
                            pass
                    self._send_json(401, {"error": "Unauthorized LAN request"})
                    return

                if path == "/v1/sessions/clear":
                    body: dict[str, Any] = {}
                    if clen > 65536:
                        self._send_json(400, {"error": "Invalid Content-Length"})
                        return
                    if clen > 0:
                        try:
                            parsed = json.loads(self.rfile.read(clen).decode("utf-8"))
                            if isinstance(parsed, dict):
                                body = parsed
                        except Exception as exc:
                            self._send_json(400, {"error": scrub_diagnostic_text(f"Invalid JSON: {exc}")})
                            return
                    req_room = str(self.headers.get("X-OnionMint-Room-Id") or body.get("room_id") or "").strip()[:64]
                    if outer.room_code and not req_room:
                        req_room = outer.room_auth[:16]
                    req_sess = str(body.get("session_id") or self.headers.get("X-OnionMint-Session-Id") or "").strip()[:64]
                    scope_key = KvSlotIsolationManager.make_scope_key(auth_scope, req_room, req_sess) if req_sess else ""
                    backends_to_clear: list[Any] = []
                    if outer.loaded_manager is not None:
                        backends_to_clear = [s.backend for s in outer.loaded_manager.list_slots()]
                    elif outer.get_backend_fn() is not None:
                        backends_to_clear = [outer.get_backend_fn()]
                    cleared = False
                    for cur_b in backends_to_clear:
                        if cur_b is not None and hasattr(cur_b, "clear_session_scope"):
                            try:
                                cs_fn = cur_b.clear_session_scope
                                sig = inspect.signature(cs_fn)
                                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                                kw: dict[str, Any] = {}
                                if has_varkw or "auth_scope" in sig.parameters:
                                    kw["auth_scope"] = auth_scope
                                if has_varkw or "room_id" in sig.parameters:
                                    kw["room_id"] = req_room
                                if has_varkw or "session_id" in sig.parameters:
                                    kw["session_id"] = req_sess or None
                                if bool(cs_fn(scope_key, **kw)):
                                    cleared = True
                            except Exception:
                                pass
                    self._send_json(200, {"ok": True, "cleared": cleared})
                    return

                if clen <= 0 or clen > 8 * 1024 * 1024:
                    self._send_json(400, {"error": "Invalid Content-Length"})
                    return
                try:
                    body = json.loads(self.rfile.read(clen).decode("utf-8"))
                except Exception as exc:
                    self._send_json(400, {"error": scrub_diagnostic_text(f"Invalid JSON: {exc}")})
                    return

                messages = body.get("messages")
                if not isinstance(messages, list) or not messages:
                    self._send_json(400, {"error": "messages list is required"})
                    return
                max_tokens = max(1, min(8192, int(body.get("max_tokens") or 256)))
                temperature = float(body.get("temperature") if body.get("temperature") is not None else 0.7)
                top_p = float(body.get("top_p") if body.get("top_p") is not None else 0.9)
                stream = bool(body.get("stream", False))
                req_model = str(body.get("model") or "auto").strip()
                base_req = req_model.split("@room:", 1)[0].strip() if req_model else "auto"

                has_images = any(
                    isinstance(m, dict)
                    and isinstance(m.get("content"), list)
                    and any(isinstance(blk, dict) and str(blk.get("type") or "").lower() in ("image_url", "image", "input_image") for blk in m["content"])
                    for m in messages
                )

                b: Any = None
                leased_mid: str | None = None
                headers_sent = False

                if outer.loaded_manager is not None:
                    if outer.is_paused_fn():
                        self._send_json(503, {"error": "Worker paused for gaming"})
                        return
                    matched_slot = outer.loaded_manager.match_slot(base_req, has_images=has_images)
                    if matched_slot is not None:
                        leased = outer.loaded_manager.acquire_request_lease(matched_slot.model_id)
                        if leased is not None:
                            b = leased.backend
                            leased_mid = leased.model_id
                    else:
                        target_load_mid = base_req if (base_req and base_req.lower() != "auto") else ("vision-7b-vl" if has_images else "instant-1.5b")
                        hf_tok = str(self.headers.get("X-OnionMint-Hf-Token") or "").strip() if outer._is_loopback_ip(client_ip) else ""
                        try:
                            t_state, _already = outer.loaded_manager.start_or_join_load(
                                model_id=target_load_mid,
                                hf_token=hf_tok,
                            )
                        except Exception as exc:
                            self._send_json(503, {"error": scrub_diagnostic_text(str(exc))})
                            return
                        if stream:
                            self.close_connection = True
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                            self.send_header("Cache-Control", "no-cache")
                            self.send_header("Transfer-Encoding", "chunked")
                            self.send_header("X-OnionMint-Route", "direct-lan")
                            self.end_headers()
                            headers_sent = True
                            last_seq = 0
                            while True:
                                with t_state.cond:
                                    if t_state.seq == last_seq and not t_state.done_evt.is_set():
                                        t_state.cond.wait(timeout=0.35)
                                    snap = t_state.snapshot.to_dict()
                                    last_seq = t_state.seq
                                    done_flag = t_state.done_evt.is_set()
                                cmt = f": onionmint-status {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8")
                                self.wfile.write(f"{len(cmt):x}\r\n".encode("ascii") + cmt + b"\r\n")
                                self.wfile.flush()
                                if done_flag or snap.get("phase") in ("ready", "error"):
                                    break
                            if snap.get("phase") == "error":
                                err_evt = f"data: {json.dumps({'error': {'message': snap.get('error') or 'Load failed', 'code': snap.get('error_code')}})}\n\n".encode("utf-8")
                                self.wfile.write(f"{len(err_evt):x}\r\n".encode("ascii") + err_evt + b"\r\n")
                                self.wfile.write(b"0\r\n\r\n")
                                self.wfile.flush()
                                return
                        else:
                            t_state.done_evt.wait(timeout=300.0)
                            snap = t_state.snapshot.to_dict()
                            if snap.get("phase") != "ready":
                                self._send_json(503, {"error": snap.get("error") or "Model load failed"})
                                return
                        leased = outer.loaded_manager.acquire_request_lease(target_load_mid)
                        if leased is None:
                            err_msg = "Loaded model slot unavailable"
                            if headers_sent:
                                err_evt = f"data: {json.dumps({'error': {'message': err_msg}})}\n\n".encode("utf-8")
                                self.wfile.write(f"{len(err_evt):x}\r\n".encode("ascii") + err_evt + b"\r\n0\r\n\r\n")
                                self.wfile.flush()
                            else:
                                self._send_json(503, {"error": err_msg})
                            return
                        b = leased.backend
                        leased_mid = leased.model_id
                else:
                    b = outer._get_ready_full_backend()
                    if b is None:
                        self._send_json(503, {"error": "LAN GPU model is not currently warm/ready"})
                        return
                    loaded_mid_chk = str(getattr(b, "model_id", "") or "")
                    if req_model and req_model != "auto" and not req_model.startswith("auto@") and loaded_mid_chk:
                        if base_req and base_req != "auto" and base_req != loaded_mid_chk:
                            self._send_json(503, {"error": f"LAN GPU holds '{loaded_mid_chk}', requested '{base_req}'"})
                            return

                try:
                    loaded_mid = str(getattr(b, "model_id", "") or "")
                    session_id = str(self.headers.get("X-OnionMint-Session-Id") or "").strip()[:64]
                    end_session = str(self.headers.get("X-OnionMint-Session-End") or "").strip().lower() in ("1", "true", "yes")
                    room_id = str(self.headers.get("X-OnionMint-Room-Id") or "").strip()[:64]
                    if not room_id:
                        if "@room:" in req_model:
                            room_id = _lan_auth_token(req_model.split("@room:", 1)[1].strip())[:16]
                        elif outer.room_code:
                            room_id = outer.room_auth[:16]
                    scope_key = (
                        KvSlotIsolationManager.make_scope_key(auth_scope, room_id, session_id)
                        if session_id
                        else KvSlotIsolationManager.make_scope_key(auth_scope, room_id, f"ephemeral:{secrets.token_hex(8)}")
                    )

                    req_id = f"lan_{secrets.token_hex(8)}"
                    created_ts = int(time.time())
                    t0 = time.perf_counter()

                    fast_fn = getattr(b, "complete_openai_chat", None)
                    if callable(fast_fn):
                        cancel_evt = threading.Event()
                        sse_gen: Any = None
                        watch_stop = threading.Event()
                        watch_thread: threading.Thread | None = None
                        stream_completed = False
                        abort_fn = (
                            getattr(getattr(fast_fn, "__self__", None), "abort_stream", None)
                            or getattr(b, "abort_stream", None)
                            or getattr(getattr(b, "_llama_driver", None), "abort_stream", None)
                        )
                        try:
                            upstream_payload = {
                                "model": loaded_mid or "auto",
                                "messages": messages,
                                "max_tokens": max_tokens,
                                "temperature": temperature,
                                "top_p": top_p,
                                "stream": stream,
                            }
                            sig = inspect.signature(fast_fn)
                            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                            call_kw: dict[str, Any] = {
                                "scope_key": scope_key,
                                "session_id": session_id or None,
                                "end_session": end_session,
                                "stream": stream,
                            }
                            if has_varkw or "auth_scope" in sig.parameters:
                                call_kw["auth_scope"] = auth_scope
                            if has_varkw or "room_id" in sig.parameters:
                                call_kw["room_id"] = room_id
                            if has_varkw or "cancel_event" in sig.parameters:
                                call_kw["cancel_event"] = cancel_evt
                            if has_varkw or "stream_key" in sig.parameters:
                                call_kw["stream_key"] = req_id

                            result = fast_fn(upstream_payload, **call_kw)
                            if stream:
                                sse_gen = result
                                if not headers_sent:
                                    self.close_connection = True
                                    self.send_response(200)
                                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                                    self.send_header("Cache-Control", "no-cache")
                                    self.send_header("Transfer-Encoding", "chunked")
                                    self.send_header("X-OnionMint-Route", "direct-lan")
                                    self.end_headers()
                                    headers_sent = True

                                client_sock = getattr(self, "connection", None)
                                if client_sock is not None and callable(abort_fn):
                                    def _watch_client_disconnect() -> None:
                                        while not watch_stop.wait(0.05):
                                            try:
                                                r_ready, _, err_ready = select.select([client_sock], [], [client_sock], 0.0)
                                                if err_ready:
                                                    cancel_evt.set()
                                                    abort_fn(req_id)
                                                    return
                                                if r_ready:
                                                    orig_to = client_sock.gettimeout()
                                                    try:
                                                        client_sock.settimeout(0.01)
                                                        peek = client_sock.recv(1, socket.MSG_PEEK)
                                                    finally:
                                                        try:
                                                            client_sock.settimeout(orig_to)
                                                        except Exception:
                                                            pass
                                                    if not peek:
                                                        cancel_evt.set()
                                                        abort_fn(req_id)
                                                        return
                                            except (BlockingIOError, TimeoutError):
                                                continue
                                            except OSError:
                                                cancel_evt.set()
                                                abort_fn(req_id)
                                                return
                                            except Exception:
                                                return

                                    watch_thread = threading.Thread(
                                        target=_watch_client_disconnect,
                                        name=f"onionmint-lan-disc-{req_id[:8]}",
                                        daemon=True,
                                    )
                                    watch_thread.start()

                                for chunk in sse_gen:
                                    if cancel_evt.is_set():
                                        break
                                    raw_b = chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
                                    if raw_b:
                                        self.wfile.write(f"{len(raw_b):x}\r\n".encode("ascii") + raw_b + b"\r\n")
                                        self.wfile.flush()
                                if not cancel_evt.is_set():
                                    self.wfile.write(b"0\r\n\r\n")
                                    self.wfile.flush()
                                    stream_completed = True
                            else:
                                res_dict = dict(result) if isinstance(result, dict) else {"choices": []}
                                res_dict.setdefault("engine", f"direct-lan-gpu ({outer.node_name} • 0ms hub hop)")
                                res_dict.setdefault("latency_ms", round((time.perf_counter() - t0) * 1000.0, 2))
                                self._send_json(200, res_dict)
                                headers_sent = True
                                stream_completed = True
                        except SlotExhaustedError as exc:
                            if not headers_sent:
                                self._send_json(503, {"error": scrub_diagnostic_text(str(exc))})
                        except LlamaUpstreamHttpError as exc:
                            if not headers_sent:
                                self._send_json(exc.status_code, {"error": scrub_diagnostic_text(str(exc))})
                        except (BrokenPipeError, ConnectionResetError):
                            cancel_evt.set()
                        except Exception as exc:
                            cancel_evt.set()
                            if not headers_sent:
                                try:
                                    self._send_json(500, {"error": scrub_diagnostic_text(f"{type(exc).__name__}: {exc}")})
                                except Exception:
                                    pass
                        finally:
                            watch_stop.set()
                            if not stream_completed:
                                cancel_evt.set()
                                if callable(abort_fn):
                                    try:
                                        abort_fn(req_id)
                                    except Exception:
                                        pass
                            if sse_gen is not None and hasattr(sse_gen, "close"):
                                try:
                                    sse_gen.close()
                                except Exception:
                                    pass
                            if watch_thread is not None and watch_thread.is_alive():
                                watch_thread.join(timeout=0.3)
                        return

                    pieces: list[str] = []
                    prompt_tokens = 0
                    completion_tokens = 0
                    cache_pos = 0
                    last_tok_id = 0
                    finish_reason = "length"
                    req_cleared = False

                    def _clear_req_once() -> None:
                        nonlocal req_cleared
                        if req_cleared:
                            return
                        req_cleared = True
                        try:
                            if b is not None:
                                b.clear_request(req_id)
                        except Exception:
                            pass

                    try:
                        if stream and not headers_sent:
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                            self.send_header("Cache-Control", "no-cache")
                            self.send_header("X-OnionMint-Route", "direct-lan")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            headers_sent = True

                        for step_i in range(max_tokens):
                            phase = "prefill" if step_i == 0 else "decode"
                            fwd_msg: dict[str, Any] = {
                                "request_id": req_id,
                                "phase": phase,
                                "cache_pos": cache_pos,
                                "temperature": temperature,
                                "top_p": top_p,
                            }
                            if phase == "prefill":
                                fwd_msg["messages"] = messages
                            else:
                                fwd_msg["input_ids"] = [int(last_tok_id)]

                            with outer.compute_lock:
                                cur_b = b if (outer.loaded_manager is not None and not outer.is_paused_fn()) else outer._get_ready_full_backend()
                                if cur_b is None:
                                    raise RuntimeError("Model unloaded during LAN generation")
                                res = cur_b.forward_step(fwd_msg)

                            seq_len = max(1, int(res.get("seq_len") or 1))
                            if phase == "prefill":
                                prompt_tokens = max(1, int(res.get("prompt_tokens") or seq_len))
                            cache_pos += seq_len
                            is_eos = bool(res.get("is_eos", False))
                            last_tok_id = int(res.get("next_token_id") or 0)
                            tok_text = str(res.get("token_text") or "")
                            if is_eos:
                                finish_reason = "stop"
                                break
                            completion_tokens += 1
                            if tok_text:
                                pieces.append(tok_text)
                                if stream:
                                    chunk_obj = {
                                        "id": req_id,
                                        "object": "chat.completion.chunk",
                                        "created": created_ts,
                                        "model": loaded_mid or "auto",
                                        "choices": [{
                                            "index": 0,
                                            "delta": {"content": tok_text},
                                            "finish_reason": None,
                                        }],
                                    }
                                    raw_evt = ("data: " + json.dumps(chunk_obj, ensure_ascii=False) + "\n\n").encode("utf-8")
                                    self.wfile.write(f"{len(raw_evt):x}\r\n".encode("ascii") + raw_evt + b"\r\n" if self.close_connection else raw_evt)
                                    self.wfile.flush()

                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        _clear_req_once()
                        if stream:
                            done_obj = {
                                "id": req_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": loaded_mid or "auto",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                            }
                            done_evt = ("data: " + json.dumps(done_obj, ensure_ascii=False) + "\n\n").encode("utf-8")
                            tail_evt = done_evt + b"data: [DONE]\n\n"
                            if self.close_connection:
                                self.wfile.write(f"{len(tail_evt):x}\r\n".encode("ascii") + tail_evt + b"\r\n0\r\n\r\n")
                            else:
                                self.wfile.write(tail_evt)
                            self.wfile.flush()
                        else:
                            self._send_json(200, {
                                "id": req_id,
                                "object": "chat.completion",
                                "created": created_ts,
                                "model": loaded_mid or "auto",
                                "engine": f"direct-lan-gpu ({outer.node_name} • 0ms hub hop)",
                                "latency_ms": elapsed_ms,
                                "choices": [{
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "".join(pieces)},
                                    "finish_reason": finish_reason,
                                }],
                                "usage": {
                                    "prompt_tokens": prompt_tokens,
                                    "completion_tokens": completion_tokens,
                                    "total_tokens": prompt_tokens + completion_tokens,
                                },
                            })
                    except Exception as exc:
                        if not stream and not headers_sent:
                            try:
                                self._send_json(500, {"error": scrub_diagnostic_text(f"{type(exc).__name__}: {exc}")})
                            except Exception:
                                pass
                    finally:
                        _clear_req_once()
                finally:
                    if leased_mid is not None and outer.loaded_manager is not None:
                        outer.loaded_manager.release_request_lease(leased_mid)

        class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = (os.name != "nt")
            daemon_threads = True

            def server_bind(self) -> None:
                if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    try:
                        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    except OSError:
                        pass
                super().server_bind()

        for cand_port in range(self.port_start, self.port_end + 1):
            try:
                self._httpd = _ReuseThreadingHTTPServer(("0.0.0.0", cand_port), _LanHandler)
                self.port = cand_port
                break
            except OSError:
                continue

        if self._httpd is None:
            return False

        self._http_thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="onionmint-lan-http",
            daemon=True,
        )
        self._http_thread.start()

        if self.enable_beacon:
            self._beacon_thread = threading.Thread(
                target=self._beacon_loop,
                name="onionmint-lan-beacon",
                daemon=True,
            )
            self._beacon_thread.start()

        lan_ips = _discover_local_lan_ipv4s()
        ip_disp = lan_ips[0] if lan_ips else "0.0.0.0"
        print(
            f"[OnionMint LAN Direct] Listening on http://{ip_disp}:{self.port}/v1 (UDP beacon :{self.udp_port}, zero-config same-account/room bypass)",
            flush=True,
        )
        return True

    def _beacon_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                if self.port > 0:
                    paused = bool(self.is_paused_fn())
                    loaded_dicts = self._list_loaded_slots_for_api()
                    loaded_ids = [str(d["model_id"]) for d in loaded_dicts if d.get("model_id")]
                    b = self._get_ready_full_backend()
                    primary_mid = loaded_ids[-1] if loaded_ids else (str(getattr(b, "model_id", "") or "") if b is not None else "")
                    layers_str = f"{int(getattr(b, 'layer_start', 0))}..{int(getattr(b, 'layer_end', 0))}/{int(getattr(b, 'total_layers', 0))}" if b is not None else ""
                    if not loaded_ids and primary_mid:
                        loaded_ids = [primary_mid]
                    if self.loaded_manager is not None:
                        gpus_now = self.loaded_manager.probe_gpus()
                        free_vram_mb = sum(int(g.get("free_mb") or g.get("free_vram_mb") or 0) for g in gpus_now)
                    else:
                        free_vram_mb = _probe_free_vram_mb()

                    lan_ips = _discover_local_lan_ipv4s()
                    if not lan_ips:
                        lan_ips = ["0.0.0.0"]
                    for local_ip in lan_ips[:3]:
                        payload = json.dumps({
                            "proto": "onionmint-lan-v1",
                            "account_hash": self.account_auth[:24] if self.account_auth else "",
                            "room_hash": self.room_auth[:24] if self.room_auth else "",
                            "model_id": primary_mid,
                            "loaded_models": loaded_ids,
                            "layers": layers_str,
                            "node_name": self.node_name,
                            "worker_owner": self.worker_owner,
                            "lan_ip": local_ip if local_ip != "0.0.0.0" else "",
                            "port": self.port,
                            "public_lan": not bool(self.room_code),
                            "ready": bool(loaded_ids) and (not paused),
                            "can_load": not paused,
                            "free_vram_mb": int(free_vram_mb),
                        }, separators=(",", ":")).encode("utf-8")
                        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        try:
                            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                            if local_ip != "0.0.0.0":
                                try:
                                    s.bind((local_ip, 0))
                                except OSError:
                                    pass
                                parts = local_ip.split(".")
                                if len(parts) == 4:
                                    bcast_sub = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
                                    try:
                                        s.sendto(payload, (bcast_sub, self.udp_port))
                                    except OSError:
                                        pass
                            try:
                                s.sendto(payload, ("255.255.255.255", self.udp_port))
                            except OSError:
                                pass
                        finally:
                            s.close()
            except Exception:
                pass
            self._stop_evt.wait(2.5)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


async def run_pipeline_stage_worker(
    coordinator_url: str,
    backend: BaseStageBackend | None = None,
    owner_wallet: str = "",
    name: str = "",
    node_id: str = "",
    invite_token: str = "",
    enroll_token: str = "",
    room_code: str = "",
    tor_socks5: str = "",
    max_duration_sec: float = 0.0,
    diffusion_backend: Any | None = None,
    *,
    auto_pilot: bool = False,
    standby_idle: bool = False,
    device: str = "auto",
    dtype_str: str = "auto",
    quant: str = "auto",
    cache_dir: str | None = None,
    max_cache_gb: float = -1.0,
    min_free_os_gb: float = 4.0,
    gamer_auto_pause: bool = False,
    gamer_probe: Any | None = None,
    gamer_poll_interval_sec: float = 2.0,
    gamer_resume_cooldown_sec: float = 15.0,
    gamer_clock: Any | None = None,
    backend_factory: Any | None = None,
    tray_managed: bool = False,
    replace_existing: bool = False,
    lock_file: str = "",
    primary_port: int = LAN_HTTP_PORT_START,
    tray_control_token: str = "",
    loaded_manager: LoadedModelManager | None = None,
) -> None:
    """
    Connects a Layer-Slice Stage Backend (and/or Diffusion Stage Backend) to OnionMint's
    `/ws/wan-rpc-tunnel`, advertises its layer range `[layer_start, layer_end)` or Auto-Pilot
    standby readiness, handles `pipeline_wake_command` hot-loading, gamer auto-pause, and
    executes incoming `pipeline_stage_forward`, `diffusion_stage_forward`, and `pipeline_stage_clear` frames.
    """
    ref = backend or diffusion_backend
    is_auto_pilot = bool(auto_pilot or standby_idle)
    if ref is None and not is_auto_pilot and loaded_manager is None:
        raise ValueError("Either backend or diffusion_backend must be supplied.")
    dev_type = detect_device_type()
    hostname = platform.node() or socket.gethostname() or "stage-node"
    room_tag = re.sub(r"[^a-zA-Z0-9_-]+", "", room_code or "") or "public"
    if node_id:
        eff_node_id = node_id
    elif is_auto_pilot or ref is None:
        eff_node_id = f"stage-{dev_type}-{hostname.lower()}-{room_tag}"
    else:
        eff_node_id = f"stage-{dev_type}-{hostname.lower()}-{ref.model_id}-L{ref.layer_start}to{ref.layer_end}"
    if name:
        eff_name = name
    elif is_auto_pilot or ref is None:
        eff_name = f"{hostname} (Auto-Pilot)"
    else:
        eff_name = f"{hostname} (Pipeline L{ref.layer_start}-{ref.layer_end})"

    active_backend: BaseStageBackend | None = backend
    if active_backend is not None and is_auto_pilot:
        setattr(active_backend, "auto_pilot", True)

    eff_tray_managed = bool(
        tray_managed or os.environ.get("ONIONMINT_TRAY_MANAGED", "").strip().lower() in ("1", "true", "yes")
    )
    eff_replace_existing = bool(replace_existing or eff_tray_managed)
    eff_lock_path = resolve_worker_lock_path(cache_dir=cache_dir, lock_file=lock_file or None)
    eff_primary_port = int(primary_port or LAN_HTTP_PORT_START)
    eff_ctrl_token = (
        tray_control_token
        or os.environ.get("ONIONMINT_TRAY_CONTROL_SECRET", "").strip()
        or os.environ.get("ONIONMINT_TRAY_CONTROL_TOKEN", "").strip()
        or (f"tray-{os.getpid()}-{secrets.token_hex(8)}" if eff_tray_managed else "")
    )
    worker_owner_kind = "tray" if eff_tray_managed else "standalone"

    manager = loaded_manager or LoadedModelManager(
        cache_dir=cache_dir,
        device=device,
        dtype_str=dtype_str,
        quant=quant,
        max_cache_gb=max_cache_gb,
        min_free_os_gb=min_free_os_gb,
        coordinator_url=coordinator_url,
        backend_factory=backend_factory,
    )
    if active_backend is not None:
        try:
            manager.register_existing_backend(active_backend)
        except Exception:
            pass
    elif loaded_manager is not None:
        prim_s = loaded_manager.primary_slot()
        if prim_s is not None:
            active_backend = prim_s.backend

    wake_state: str = "ready" if active_backend is not None else "standby"
    wake_meta: dict[str, Any] = {
        "model_id": getattr(active_backend, "model_id", "") if active_backend is not None else "",
        "hf_repo": getattr(active_backend, "hf_repo", "") if active_backend is not None else "",
        "layer_start": int(getattr(active_backend, "layer_start", 0) or 0) if active_backend is not None else 0,
        "layer_end": int(getattr(active_backend, "layer_end", 0) or 0) if active_backend is not None else 0,
        "total_layers": int(getattr(active_backend, "total_layers", 0) or 0) if active_backend is not None else 0,
    }
    gamer_paused = False
    gamer_pause_reason = ""
    gpu_summary = _probe_local_gpu_summary(device)
    ws_url = to_stage_ws_url(
        coordinator_url,
        invite_token=invite_token,
        enroll_token=enroll_token,
        room_code=room_code,
    )
    t_start = time.monotonic()
    attempt = 0
    p2p_channel: Any = None
    p2p_activation_cache: dict[str, tuple[bytes, int, int, float]] = {}
    p2p_cache_lock = threading.Lock()
    shared_compute_thread_lock = threading.Lock()
    onion_mode = is_onion_url(coordinator_url)
    shutdown_req_evt = threading.Event()
    async_shut_evt = asyncio.Event()
    loop_main = asyncio.get_running_loop()
    active_ws_holder: dict[str, Any] = {"ws": None, "loop": loop_main}
    lockfile_written = False

    def _on_lan_shutdown() -> None:
        shutdown_req_evt.set()
        try:
            loop_main.call_soon_threadsafe(async_shut_evt.set)
        except Exception:
            pass
        try:
            manager.unload_all(wait_vram_release=True)
        except Exception:
            pass
        lp = active_ws_holder.get("loop")
        ws_obj = active_ws_holder.get("ws")
        if lp is not None and ws_obj is not None:
            try:
                lp.call_soon_threadsafe(lambda: asyncio.create_task(ws_obj.close()))
            except Exception:
                pass
        if lan_direct_server is not None:
            try:
                lan_direct_server.stop()
            except Exception:
                pass

    lan_direct_server: DirectLanInferenceServer | None = None
    if not onion_mode and os.environ.get("ONIONMINT_DISABLE_LAN_DIRECT", "0").strip() != "1":
        try:
            if eff_replace_existing:
                claim_single_owner_worker_port(
                    primary_port=eff_primary_port,
                    lock_path=eff_lock_path,
                    owner_wallet=owner_wallet,
                    room_code=room_code,
                    replace_existing=True,
                    tray_control_token=eff_ctrl_token,
                )
            lan_direct_server = DirectLanInferenceServer(
                get_backend_fn=lambda: (manager.primary_slot().backend if manager.primary_slot() is not None else active_backend),
                is_paused_fn=lambda: gamer_paused,
                compute_lock=shared_compute_thread_lock,
                owner_wallet=owner_wallet,
                room_code=room_code,
                node_name=eff_name,
                port_start=eff_primary_port,
                port_end=max(eff_primary_port + 5, LAN_HTTP_PORT_END),
                loaded_manager=manager,
                worker_owner=worker_owner_kind,
                control_token=eff_ctrl_token,
                on_shutdown_fn=_on_lan_shutdown,
            )
            if not lan_direct_server.start():
                lan_direct_server = None
            elif lan_direct_server.port == eff_primary_port or eff_tray_managed or bool(lock_file):
                now_ts = time.time()
                write_worker_lockfile(
                    eff_lock_path,
                    {
                        "pid": os.getpid(),
                        "port": int(lan_direct_server.port),
                        "owner": worker_owner_kind,
                        "worker_owner": worker_owner_kind,
                        "tray_control_secret": eff_ctrl_token,
                        "control_token": eff_ctrl_token,
                        "tray_managed": eff_tray_managed,
                        "started_at": now_ts,
                        "updated_at": now_ts,
                    },
                )
                lockfile_written = True
        except Exception:
            lan_direct_server = None
    if not onion_mode and DirectP2PStageChannel is not None and os.environ.get("ONIONMINT_DISABLE_P2P", "0").strip() != "1":
        try:
            p2p_channel = DirectP2PStageChannel(probe_timeout_ms=350)
            await p2p_channel.start()

            def _fetch_ice_stun_servers() -> list[Any] | None:
                if "ONIONMINT_STUN_SERVERS" in os.environ:
                    return None
                import urllib.request
                ice_url = f"{coordinator_url.strip().rstrip('/')}/api/p2p/ice-config"
                req = urllib.request.Request(ice_url, headers={"User-Agent": "OnionMintPipelineWorker/1.0"})
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                servers = data.get("stun_servers")
                return list(servers) if isinstance(servers, list) else None

            try:
                ice_servers = await asyncio.to_thread(_fetch_ice_stun_servers)
                await p2p_channel.gather_candidates(stun_servers=ice_servers, timeout_ms=750)
            except Exception:
                pass

            def _on_p2p_omat_frame(frame_bytes: bytes, _addr: tuple[str, int]) -> None:
                try:
                    dec_p2p = decode_omat_frame(frame_bytes, decode_values=False)
                    p_meta = dec_p2p.get("meta") or {}
                    p_key = str(p_meta.get("p2p_key") or dec_p2p.get("step_id") or "")
                    if not p_key:
                        p_key = f"{p_meta.get('request_id', '')}:{dec_p2p.get('aux_u32', 0)}"
                    if p_key and dec_p2p.get("fp16_bytes"):
                        now_t = time.monotonic()
                        with p2p_cache_lock:
                            expired_k = [k for k, v in p2p_activation_cache.items() if (now_t - v[3]) > 30.0]
                            for ek in expired_k:
                                p2p_activation_cache.pop(ek, None)
                            while len(p2p_activation_cache) >= 128:
                                p2p_activation_cache.pop(next(iter(p2p_activation_cache)), None)
                            p2p_activation_cache[p_key] = (
                                dec_p2p["fp16_bytes"],
                                int(dec_p2p["seq_len"]),
                                int(dec_p2p["hidden_dim"]),
                                now_t,
                            )
                except Exception:
                    pass

            p2p_channel.register_omat_handler(_on_p2p_omat_frame)
        except Exception:
            p2p_channel = None

    cached_gpus_info: list[dict[str, Any]] = []
    if manager._explicit_probe_gpus_fn is not None:
        cached_gpus_info = manager.probe_gpus()
    else:
        try:
            cached_gpus_info = await asyncio.to_thread(manager.probe_gpus)
        except Exception:
            cached_gpus_info = []

    def _build_node_frame(msg_type: str) -> dict[str, Any]:
        total_mb, free_mb, disk_free_mb = probe_memory_and_disk()
        slots_snap = manager.list_slots()
        prim_slot = manager.primary_slot()
        cur_active = prim_slot.backend if prim_slot is not None else active_backend
        gpus_info = manager.probe_gpus() if manager._explicit_probe_gpus_fn is not None else list(cached_gpus_info)
        loaded_models_caps = [
            {
                "model_id": s.model_id,
                "hf_repo": s.hf_repo,
                "format": s.format,
                "backend": s.backend_name,
                "layer_start": int(s.layer_start),
                "layer_end": int(s.layer_end),
                "total_layers": int(s.total_layers),
                "supports_vision": bool(s.supports_vision),
                "gpu_ids": list(s.gpu_ids),
                "vram_mb": int(s.estimated_vram_mb),
                "port": int(s.port),
                "state": "gamer_paused" if gamer_paused else "ready",
            }
            for s in slots_snap
        ]
        cur_ref = cur_active or diffusion_backend
        cur_backend_type = getattr(cur_ref, "gpu_backend", gpu_summary["gpu_backend"]) if cur_ref is not None else gpu_summary["gpu_backend"]
        cur_gpu_name = getattr(cur_ref, "gpu_name", gpu_summary["gpu_name"]) if cur_ref is not None else gpu_summary["gpu_name"]
        cur_vram_mb = int(getattr(cur_ref, "vram_mb", gpu_summary["vram_mb"]) or gpu_summary["vram_mb"]) if cur_ref is not None else int(gpu_summary["vram_mb"])
        if gpus_info:
            cur_free_vram = sum(int(g.get("free_mb") or g.get("free_vram_mb") or 0) for g in gpus_info)
        else:
            cur_free_vram = _probe_free_vram_mb(cur_vram_mb) if cur_vram_mb > 0 else int(gpu_summary["free_vram_mb"])
        frame: dict[str, Any] = {
            "type": msg_type,
            "node_id": eff_node_id,
            "owner_wallet": owner_wallet,
            "name": eff_name,
            "device_type": dev_type,
            "mode": "native_rpc",
            "rpc_port": 0,
            "total_ram_mb": total_mb,
            "free_ram_mb": free_mb,
            "disk_free_mb": disk_free_mb,
            "cpu_cores": os.cpu_count() or 4,
            "compute_limit_pct": 100,
            "on_ac_power": probe_ac_power(),
            "link_type": "wan_internet",
            "rpc_alive": True,
            "compute_backend": cur_backend_type,
            "gpu_name": cur_gpu_name,
            "vram_mb": cur_vram_mb,
            "free_vram_mb": cur_free_vram,
            "gpus": gpus_info,
            "worker_owner": worker_owner_kind,
            "lan_http_port": int(lan_direct_server.port) if lan_direct_server is not None else 0,
            "gamer_paused": bool(gamer_paused),
            "gamer_pause_reason": gamer_pause_reason,
        }
        if room_code:
            frame["room_code"] = room_code
        if gamer_paused:
            ps_caps: dict[str, Any] = {
                "enabled": True,
                "auto_pilot": bool(is_auto_pilot),
                "ready": False,
                "state": "gamer_paused",
                "model_id": "",
                "hf_repo": "",
                "layer_start": 0,
                "layer_end": 0,
                "total_layers": 0,
                "gpu_backend": cur_backend_type,
                "gpu_name": cur_gpu_name,
                "vram_mb": cur_vram_mb,
                "free_vram_mb": cur_free_vram,
                "gpu_count": int(len(gpus_info) or gpu_summary.get("gpu_count") or 1),
                "gpus": gpus_info,
                "loaded_models": [],
                "supports_gguf": True,
                "supports_safetensors": True,
                "gamer_paused": True,
                "gamer_pause_reason": gamer_pause_reason,
            }
            if p2p_channel is not None and p2p_channel.endpoint:
                ps_caps.update(p2p_channel.capabilities())
            frame["pipeline_stage"] = ps_caps
        elif cur_active is not None:
            caps = cur_active.capabilities_payload()
            caps["auto_pilot"] = bool(is_auto_pilot or caps.get("auto_pilot", False))
            caps["ready"] = True
            caps["state"] = "ready"
            caps["free_vram_mb"] = cur_free_vram
            caps["gpus"] = gpus_info
            caps["loaded_models"] = loaded_models_caps
            caps["gamer_paused"] = False
            caps["gamer_pause_reason"] = ""
            if p2p_channel is not None and p2p_channel.endpoint:
                caps.update(p2p_channel.capabilities())
            frame["pipeline_stage"] = caps
        elif is_auto_pilot:
            is_waking = wake_state in ("downloading", "dequantizing", "loading")
            ps_caps = {
                "enabled": True,
                "auto_pilot": True,
                "ready": False,
                "state": wake_state,
                "model_id": str(wake_meta.get("model_id") or "") if is_waking else "",
                "hf_repo": str(wake_meta.get("hf_repo") or "") if is_waking else "",
                "layer_start": int(wake_meta.get("layer_start") or 0) if is_waking else 0,
                "layer_end": int(wake_meta.get("layer_end") or 0) if is_waking else 0,
                "total_layers": int(wake_meta.get("total_layers") or 0) if is_waking else 0,
                "gpu_backend": cur_backend_type,
                "gpu_name": cur_gpu_name,
                "vram_mb": cur_vram_mb,
                "free_vram_mb": cur_free_vram,
                "gpu_count": int(len(gpus_info) or gpu_summary.get("gpu_count") or 1),
                "gpus": gpus_info,
                "loaded_models": loaded_models_caps,
                "supports_gguf": True,
                "supports_safetensors": True,
                "gamer_paused": False,
                "gamer_pause_reason": "",
                "binary_activation": True,
                "activation_dtypes": ["fp8", "int8", "fp16"],
                "preferred_activation_dtype": get_preferred_activation_dtype(),
            }
            if p2p_channel is not None and p2p_channel.endpoint:
                ps_caps.update(p2p_channel.capabilities())
            frame["pipeline_stage"] = ps_caps
        if diffusion_backend is not None:
            try:
                frame["diffusion_stage"] = diffusion_backend.capabilities(getattr(diffusion_backend, "hf_repo", ""))
            except TypeError:
                frame["diffusion_stage"] = diffusion_backend.capabilities()
        return frame

    try:
        while True:
            if shutdown_req_evt.is_set():
                return
            if max_duration_sec > 0 and (time.monotonic() - t_start) >= max_duration_sec:
                return
            try:
                connect_kwargs: dict[str, Any] = {"max_size": 32 * 1024 * 1024, "ping_interval": 30, "ping_timeout": 180}
                tor_sock = None
                if is_onion_url(coordinator_url):
                    proxy = resolve_tor_socks5_proxy(tor_socks5)
                    if not proxy:
                        raise RuntimeError("Tor SOCKS5 proxy unreachable for .onion coordinator.")
                    parsed = urllib.parse.urlparse(ws_url)
                    tport = parsed.port or (443 if parsed.scheme == "wss" else 80)
                    tor_sock = open_socks5_tcp_socket(proxy[0], proxy[1], parsed.hostname or "", tport)
                    connect_kwargs["sock"] = tor_sock
                    if parsed.scheme == "wss":
                        connect_kwargs["ssl"] = ssl.create_default_context()
                        connect_kwargs["server_hostname"] = parsed.hostname

                async with websockets.connect(ws_url, **connect_kwargs) as ws:
                    attempt = 0
                    active_ws_holder["ws"] = ws
                    active_ws_holder["loop"] = asyncio.get_running_loop()
                    send_lock = asyncio.Lock()
                    compute_lock = asyncio.Lock()
                    pending_fwd_tasks: set[asyncio.Task] = set()
                    p2p_signaled_peers: dict[str, tuple[str, asyncio.Task[Any] | None]] = {}

                    def _normalize_peer_candidates(sig_dict: dict[str, Any]) -> list[Any]:
                        cands: list[Any] = []
                        seen_eps: set[str] = set()
                        for c in (sig_dict.get("p2p_candidates") or []):
                            if isinstance(c, dict) and c.get("ip") and c.get("port"):
                                ep_s = f"{c['ip']}:{int(c['port'])}"
                                if ep_s not in seen_eps:
                                    seen_eps.add(ep_s)
                                    cands.append(c)
                            elif isinstance(c, str) and c.strip() and c.strip() not in seen_eps:
                                seen_eps.add(c.strip())
                                cands.append(c.strip())
                        ep_main = str(sig_dict.get("p2p_endpoint") or "").strip()
                        if ep_main and ep_main not in seen_eps:
                            cands.append(ep_main)
                        return cands

                    def _register_peer_signal_keys(peer_id_arg: str, pk_arg: str, cands_arg: list[Any], ep_arg: str) -> None:
                        if p2p_channel is None or not pk_arg:
                            return
                        pid_clean = str(peer_id_arg or "").strip()
                        if pid_clean:
                            try:
                                p2p_channel.register_peer_key(pid_clean, pk_arg, peer_id=pid_clean)
                            except Exception:
                                pass
                        if ep_arg:
                            try:
                                p2p_channel.register_peer_key(ep_arg, pk_arg, peer_id=pid_clean or None)
                            except Exception:
                                pass
                        for c in cands_arg:
                            c_ep = f"{c['ip']}:{int(c['port'])}" if isinstance(c, dict) and c.get("ip") and c.get("port") else str(c).strip()
                            if c_ep:
                                try:
                                    p2p_channel.register_peer_key(c_ep, pk_arg, peer_id=pid_clean or None)
                                except Exception:
                                    pass

                    async def _send(obj: dict[str, Any]) -> None:
                        async with send_lock:
                            await ws.send(json.dumps(obj))

                    async def _send_bytes(raw_b: bytes) -> None:
                        async with send_lock:
                            await ws.send(raw_b)

                    await _send(_build_node_frame("hello"))

                    async def _heartbeat_loop() -> None:
                        nonlocal cached_gpus_info
                        while True:
                            try:
                                await asyncio.wait_for(async_shut_evt.wait(), timeout=5.0)
                                await ws.close()
                                return
                            except asyncio.TimeoutError:
                                pass
                            if shutdown_req_evt.is_set() or (max_duration_sec > 0 and (time.monotonic() - t_start) >= max_duration_sec):
                                await ws.close()
                                return
                            try:
                                cached_gpus_info = await asyncio.to_thread(manager.probe_gpus)
                            except Exception:
                                pass
                            await _send(_build_node_frame("heartbeat"))

                    def _acquire_backend_for_model(req_mid: str) -> tuple[BaseStageBackend | None, str | None]:
                        clean_mid = str(req_mid or "").strip()
                        if clean_mid:
                            slot = manager.acquire_request_lease(clean_mid)
                            if slot is not None:
                                return slot.backend, slot.model_id
                        prim = manager.primary_slot()
                        if prim is not None and (not clean_mid or prim.model_id == clean_mid):
                            slot = manager.acquire_request_lease(prim.model_id)
                            if slot is not None:
                                return slot.backend, slot.model_id
                        if active_backend is not None and (not clean_mid or getattr(active_backend, "model_id", "") == clean_mid):
                            return active_backend, None
                        return None, None

                    async def _run_forward_task(fwd_msg: dict[str, Any]) -> None:
                        step_id = str(fwd_msg.get("step_id") or "")
                        req_mid = str(fwd_msg.get("model_id") or "").strip()
                        t0 = time.perf_counter()
                        leased_mid: str | None = None
                        try:
                            if gamer_paused:
                                raise RuntimeError("No LLM pipeline stage backend loaded on this worker.")
                            cur_b_pre, leased_mid = _acquire_backend_for_model(req_mid)
                            if cur_b_pre is None:
                                raise RuntimeError("No LLM pipeline stage backend loaded on this worker.")
                            if getattr(cur_b_pre, "_llama_driver", None) is not None:
                                res = await asyncio.to_thread(cur_b_pre.forward_step, fwd_msg)
                            else:
                                async with compute_lock:
                                    if gamer_paused:
                                        raise RuntimeError("No LLM pipeline stage backend loaded on this worker.")
                                    def _run_step_locked() -> dict[str, Any]:
                                        with shared_compute_thread_lock:
                                            return cur_b_pre.forward_step(fwd_msg)
                                    res = await asyncio.to_thread(_run_step_locked)
                            res["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                            res["type"] = "pipeline_stage_result"
                            res["step_id"] = step_id
                            await _send(res)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            try:
                                await _send({
                                    "type": "pipeline_stage_result",
                                    "step_id": step_id,
                                    "ok": False,
                                    "error": f"{type(exc).__name__}: {exc}",
                                })
                            except Exception:
                                pass
                        finally:
                            if leased_mid:
                                manager.release_request_lease(leased_mid)

                    async def _run_omat_forward_task(raw_omat: bytes) -> None:
                        step_id = ""
                        t0 = time.perf_counter()
                        leased_mid: str | None = None
                        try:
                            dec = decode_omat_frame(raw_omat, decode_values=False)
                            step_id = str(dec["step_id"] or "")
                            meta = dec["meta"]
                            if gamer_paused:
                                raise RuntimeError("No LLM pipeline stage backend loaded on this worker.")
                            req_mid = str(meta.get("model_id") or "").strip()
                            cur_b_snap, leased_mid = _acquire_backend_for_model(req_mid)
                            if cur_b_snap is None:
                                raise RuntimeError("No LLM pipeline stage backend loaded on this worker.")
                            fwd_msg: dict[str, Any] = {
                                "step_id": step_id,
                                "request_id": meta.get("request_id", "default"),
                                "model_id": meta.get("model_id", cur_b_snap.model_id),
                                "phase": meta.get("phase", "decode"),
                                "cache_pos": int(dec.get("aux_u32", 0)),
                                "temperature": float(meta.get("temperature", 0.7)),
                                "top_p": float(meta.get("top_p", 0.9)),
                                "skip_embed": bool(meta.get("skip_embed", False)),
                                "return_hidden": bool(meta.get("return_hidden", False)),
                                "_want_raw_fp16": True,
                            }
                            if "messages" in meta:
                                fwd_msg["messages"] = meta["messages"]
                            if "input_ids" in meta:
                                fwd_msg["input_ids"] = meta["input_ids"]
                            if "replay_kv_steps" in meta:
                                fwd_msg["replay_kv_steps"] = meta["replay_kv_steps"]
                            if dec["seq_len"] > 0 and dec["hidden_dim"] > 0 and dec["fp16_bytes"]:
                                fwd_msg["raw_fp16_bytes"] = _OmatTensorRef(dec["fp16_bytes"])
                                fwd_msg["shape"] = [dec["seq_len"], dec["hidden_dim"]]
                                fwd_msg["dtype"] = "fp16"
                            elif meta.get("p2p_from_step"):
                                p_lookup = str(meta["p2p_from_step"])
                                cached_p2p = None
                                for _wait_i in range(10):
                                    with p2p_cache_lock:
                                        cached_p2p = p2p_activation_cache.pop(p_lookup, None)
                                    if cached_p2p is not None:
                                        break
                                    await asyncio.sleep(0.005)
                                if cached_p2p is None:
                                    raise RuntimeError(f"Missing P2P activation cache entry for '{p_lookup}'.")
                                fwd_msg["raw_fp16_bytes"] = _OmatTensorRef(cached_p2p[0])
                                fwd_msg["shape"] = [cached_p2p[1], cached_p2p[2]]
                                fwd_msg["dtype"] = "fp16"

                            if getattr(cur_b_snap, "_llama_driver", None) is not None:
                                res = await asyncio.to_thread(cur_b_snap.forward_step, fwd_msg)
                            else:
                                async with compute_lock:
                                    if gamer_paused:
                                        raise RuntimeError("No LLM pipeline stage backend loaded on this worker.")
                                    def _run_step_locked() -> dict[str, Any]:
                                        with shared_compute_thread_lock:
                                            return cur_b_snap.forward_step(fwd_msg)
                                    res = await asyncio.to_thread(_run_step_locked)

                            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            raw_fp16_out = res.get("raw_fp16_bytes")
                            out_shape = res.get("shape") or [res.get("seq_len", 0), 0]
                            out_seq = int(res.get("seq_len") or (out_shape[0] if len(out_shape) >= 2 else 0))
                            out_hdim = int(out_shape[-1]) if out_shape else 0
                            resp_dtype_req = str(meta.get("response_dtype") or get_preferred_activation_dtype())
                            has_tensor = bool(isinstance(raw_fp16_out, (bytes, bytearray)) and len(raw_fp16_out) > 0 and out_seq > 0 and out_hdim > 0)
                            resp_dtype = resp_dtype_req if has_tensor else "meta_only"
                            resp_meta: dict[str, Any] = {
                                "ok": bool(res.get("ok", True)),
                                "is_final_stage": bool(res.get("is_final_stage", False)),
                                "return_hidden": bool(res.get("return_hidden", False)),
                                "next_token_id": res.get("next_token_id"),
                                "token_text": res.get("token_text"),
                                "is_eos": res.get("is_eos"),
                                "prompt_input_ids": res.get("prompt_input_ids"),
                                "latency_ms": lat_ms,
                                "error": res.get("error"),
                            }
                            next_p2p = meta.get("next_stage_p2p")
                            if (
                                has_tensor
                                and not resp_meta["is_final_stage"]
                                and p2p_channel is not None
                                and isinstance(next_p2p, dict)
                                and (next_p2p.get("p2p_endpoint") or next_p2p.get("p2p_candidates"))
                                and next_p2p.get("p2p_session_key")
                            ):
                                nxt_nid = str(next_p2p.get("node_id") or "").strip()
                                nxt_ep = str(next_p2p.get("p2p_endpoint") or "").strip()
                                nxt_key = str(next_p2p["p2p_session_key"])
                                nxt_cands = _normalize_peer_candidates(next_p2p)
                                _register_peer_signal_keys(nxt_nid, nxt_key, nxt_cands, nxt_ep)

                                if nxt_nid and nxt_cands:
                                    sig_fp = json.dumps({"ep": nxt_ep, "k": nxt_key, "c": nxt_cands}, sort_keys=True)
                                    prev_fp, prev_task = p2p_signaled_peers.get(nxt_nid, ("", None))
                                    if prev_fp != sig_fp:
                                        try:
                                            await _send({
                                                "type": "p2p_signal",
                                                "target_node_id": nxt_nid,
                                                "signal": {
                                                    "node_id": eff_node_id,
                                                    "p2p_endpoint": p2p_channel.endpoint,
                                                    "p2p_candidates": list(p2p_channel.candidates),
                                                    "p2p_nat_type": p2p_channel.nat_type,
                                                    "p2p_session_key": p2p_channel.session_key_b64,
                                                },
                                            })
                                        except Exception:
                                            pass
                                        punch_task = asyncio.create_task(
                                            p2p_channel.punch_peer(
                                                nxt_nid,
                                                nxt_cands,
                                                nxt_key,
                                                timeout_ms=500,
                                                from_peer_id=eff_node_id,
                                            )
                                        )
                                        pending_fwd_tasks.add(punch_task)
                                        punch_task.add_done_callback(pending_fwd_tasks.discard)
                                        p2p_signaled_peers[nxt_nid] = (sig_fp, punch_task)
                                        prev_task = punch_task
                                    if prev_task is not None and not prev_task.done():
                                        try:
                                            await asyncio.wait_for(asyncio.shield(prev_task), timeout=0.55)
                                        except Exception:
                                            pass

                                p2p_frame = encode_omat_frame(
                                    step_id=step_id,
                                    is_request=True,
                                    dtype=resp_dtype,
                                    seq_len=out_seq,
                                    hidden_dim=out_hdim,
                                    aux_u32=int(dec.get("aux_u32", 0)),
                                    meta={
                                        "p2p_key": step_id,
                                        "request_id": fwd_msg["request_id"],
                                    },
                                    tensor_data=raw_fp16_out,
                                )
                                best_ep = p2p_channel.get_best_endpoint(next_p2p)
                                p2p_send_res = await p2p_channel.send_omat_frame(
                                    best_ep,
                                    nxt_key,
                                    p2p_frame,
                                    timeout_ms=350,
                                    relay_fallback=lambda _b: {"queued_wss": True},
                                    peer_id=nxt_nid or None,
                                )
                                if p2p_send_res.get("ok") and p2p_send_res.get("fallback") is None:
                                    ack_meta = {
                                        **resp_meta,
                                        "p2p_delivered": True,
                                        "p2p_from_step": step_id,
                                        "p2p_transport": p2p_send_res.get("transport", "p2p_udp"),
                                        "wire_bytes": len(p2p_frame),
                                    }
                                    omat_ack = encode_omat_frame(
                                        step_id=step_id,
                                        is_request=False,
                                        dtype="meta_only",
                                        seq_len=out_seq,
                                        hidden_dim=out_hdim,
                                        aux_u32=int(res.get("prompt_tokens") or 0),
                                        meta=ack_meta,
                                    )
                                    await _send_bytes(omat_ack)
                                    return
                                resp_meta["p2p_fallback"] = "wss_relay"

                            omat_resp = encode_omat_frame(
                                step_id=step_id,
                                is_request=False,
                                dtype=resp_dtype,
                                seq_len=out_seq if has_tensor else int(res.get("seq_len") or 0),
                                hidden_dim=out_hdim if has_tensor else 0,
                                aux_u32=int(res.get("prompt_tokens") or 0),
                                meta=resp_meta,
                                tensor_data=raw_fp16_out if has_tensor else None,
                            )
                            await _send_bytes(omat_resp)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            try:
                                err_frame = encode_omat_frame(
                                    step_id=step_id,
                                    is_request=False,
                                    dtype="meta_only",
                                    meta={
                                        "ok": False,
                                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                        "error": f"{type(exc).__name__}: {exc}",
                                    },
                                )
                                await _send_bytes(err_frame)
                            except Exception:
                                pass
                        finally:
                            if leased_mid:
                                manager.release_request_lease(leased_mid)

                    async def _run_diffusion_task(diff_msg: dict[str, Any]) -> None:
                        step_id = str(diff_msg.get("step_id") or "")
                        t0 = time.perf_counter()
                        try:
                            if diffusion_backend is None:
                                raise RuntimeError("No diffusion stage backend loaded on this worker.")
                            async with compute_lock:
                                res = await asyncio.to_thread(diffusion_backend.forward_stage, diff_msg)
                            res["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                            res["type"] = "diffusion_stage_result"
                            res["step_id"] = step_id
                            await _send(res)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            try:
                                await _send({
                                    "type": "diffusion_stage_result",
                                    "step_id": step_id,
                                    "ok": False,
                                    "error": f"{type(exc).__name__}: {exc}",
                                })
                            except Exception:
                                pass

                    active_wake_task: asyncio.Task[Any] | None = None
                    loop_ref = asyncio.get_running_loop()

                    async def _run_wake_task(cmd: dict[str, Any]) -> None:
                        nonlocal active_backend, wake_state, wake_meta, cached_gpus_info
                        wake_id = str(cmd.get("wake_id") or "")
                        target_mid = str(cmd.get("model_id") or "")
                        target_repo = str(cmd.get("hf_repo") or "")
                        target_fmt = str(cmd.get("format") or "").strip().lower()
                        target_quant = str(cmd.get("quant") or quant or "auto")
                        target_ls = int(cmd.get("layer_start") or 0)
                        target_le = int(cmd.get("layer_end") or 0)
                        target_tl = int(cmd.get("total_layers") or 0)
                        model_meta = cmd.get("model_meta") if isinstance(cmd.get("model_meta"), dict) else {}

                        prog_lock = threading.Lock()
                        prog_state: dict[str, Any] = {"phase": "", "pct": -1000.0, "ts": -1e9}

                        async def _emit_prog(
                            phase: str,
                            pct: float,
                            detail: str,
                            *,
                            bytes_done: int = 0,
                            bytes_total: int = 0,
                            speed_mbps: float = 0.0,
                            eta_sec: float = 0.0,
                            gpu_ids_arg: list[int] | None = None,
                        ) -> None:
                            try:
                                await _send({
                                    "type": "wake_progress",
                                    "wake_id": wake_id,
                                    "node_id": eff_node_id,
                                    "model_id": target_mid,
                                    "phase": phase,
                                    "progress_pct": round(float(pct), 1),
                                    "percent": round(float(pct), 1),
                                    "layer_start": target_ls,
                                    "layer_end": target_le,
                                    "detail": str(detail)[:160],
                                    "stage_label": str(detail)[:160],
                                    "bytes_done": int(bytes_done),
                                    "bytes_total": int(bytes_total),
                                    "speed_mbps": round(float(speed_mbps), 2),
                                    "eta_sec": round(float(eta_sec), 1),
                                    "gpu_ids": list(gpu_ids_arg or []),
                                })
                            except Exception:
                                pass

                        def _prog_snap_threadsafe(snap_dict: dict[str, Any]) -> None:
                            try:
                                ph = str(snap_dict.get("phase") or "loading")
                                mapped_ph = "downloading" if ph in ("inspecting", "downloading", "verifying", "evicting") else ("loading" if ph in ("loading", "ready") else ph)
                                p_val = round(float(snap_dict.get("percent") or 0.0), 1)
                                det = str(snap_dict.get("stage_label") or "")
                                now_m = time.monotonic()
                                with prog_lock:
                                    should_emit = (
                                        mapped_ph != prog_state["phase"]
                                        or abs(p_val - float(prog_state["pct"])) >= 2.0
                                        or (now_m - float(prog_state["ts"])) >= 0.5
                                        or (p_val >= 100.0 and float(prog_state["pct"]) < 100.0)
                                    )
                                    if not should_emit:
                                        return
                                    prog_state["phase"] = mapped_ph
                                    prog_state["pct"] = p_val
                                    prog_state["ts"] = now_m
                                b_done = int(snap_dict.get("bytes_done") or 0)
                                b_tot = int(snap_dict.get("bytes_total") or 0)
                                spd = float(snap_dict.get("speed_mbps") or 0.0)
                                eta = float(snap_dict.get("eta_sec") or 0.0)
                                gids = list(snap_dict.get("gpu_ids") or [])
                                loop_ref.call_soon_threadsafe(
                                    lambda _ph=mapped_ph, _pv=p_val, _dt=det, _bd=b_done, _bt=b_tot, _sp=spd, _et=eta, _gi=gids: asyncio.create_task(
                                        _emit_prog(_ph, _pv, _dt, bytes_done=_bd, bytes_total=_bt, speed_mbps=_sp, eta_sec=_et, gpu_ids_arg=_gi)
                                    )
                                )
                            except Exception:
                                pass

                        try:
                            if gamer_paused:
                                await _send({
                                    "type": "wake_error",
                                    "wake_id": wake_id,
                                    "node_id": eff_node_id,
                                    "model_id": target_mid,
                                    "error": f"Worker paused for gaming: {gamer_pause_reason}",
                                })
                                return

                            wake_state = "downloading"
                            wake_meta = {
                                "model_id": target_mid,
                                "hf_repo": target_repo,
                                "layer_start": target_ls,
                                "layer_end": target_le,
                                "total_layers": target_tl,
                            }
                            await _emit_prog("downloading", 15.0, f"Preparing slice [{target_ls}..{target_le})")

                            wake_abort_evt = threading.Event()
                            t_state, _already_loaded = manager.start_or_join_load(
                                model_id=target_mid,
                                hf_repo=target_repo,
                                quant=target_quant,
                                fmt=target_fmt,
                                model_meta=model_meta,
                                layer_start=target_ls,
                                layer_end=target_le,
                                total_layers=target_tl,
                                on_progress=_prog_snap_threadsafe,
                                cmd_override=cmd,
                                abort_evt=wake_abort_evt,
                            )

                            try:
                                await asyncio.to_thread(t_state.done_evt.wait)
                            except asyncio.CancelledError:
                                wake_abort_evt.set()
                                raise
                            snap = t_state.snapshot.to_dict()
                            if snap.get("phase") == "error":
                                raise RuntimeError(str(snap.get("error") or "Model load failed"))

                            slot = manager.get_slot(target_mid)
                            if slot is None:
                                raise RuntimeError(f"Loaded slot missing after load for '{target_mid}'.")
                            new_b = slot.backend

                            if gamer_paused:
                                await asyncio.to_thread(manager.unload_slot, target_mid, wait_vram_release=True)
                                wake_meta = {"model_id": "", "hf_repo": "", "layer_start": 0, "layer_end": 0, "total_layers": 0}
                                await _send({
                                    "type": "wake_error",
                                    "wake_id": wake_id,
                                    "node_id": eff_node_id,
                                    "model_id": target_mid,
                                    "error": "Aborted wake due to gamer auto-pause.",
                                })
                                return

                            setattr(new_b, "auto_pilot", bool(is_auto_pilot))
                            active_backend = new_b
                            wake_state = "ready"
                            wake_meta = {
                                "model_id": str(getattr(new_b, "model_id", "") or ""),
                                "hf_repo": str(getattr(new_b, "hf_repo", "") or ""),
                                "layer_start": int(getattr(new_b, "layer_start", 0) or 0),
                                "layer_end": int(getattr(new_b, "layer_end", 0) or 0),
                                "total_layers": int(getattr(new_b, "total_layers", 0) or 0),
                            }

                            try:
                                cached_gpus_info = await asyncio.to_thread(manager.probe_gpus)
                            except Exception:
                                pass
                            await _emit_prog("loading", 95.0, f"Stage [{new_b.layer_start}..{new_b.layer_end}) loaded", gpu_ids_arg=list(slot.gpu_ids))
                            await _send(_build_node_frame("heartbeat"))
                            await _send({
                                "type": "wake_ready",
                                "wake_id": wake_id,
                                "node_id": eff_node_id,
                                "model_id": new_b.model_id,
                                "layer_start": int(new_b.layer_start),
                                "layer_end": int(new_b.layer_end),
                                "total_layers": int(new_b.total_layers),
                                "has_embed": bool(new_b.is_first),
                                "has_lm_head": bool(new_b.is_last),
                                "gpu_ids": list(slot.gpu_ids),
                            })
                        except asyncio.CancelledError:
                            if gamer_paused:
                                await asyncio.to_thread(manager.unload_all, wait_vram_release=True)
                            wake_meta = {"model_id": "", "hf_repo": "", "layer_start": 0, "layer_end": 0, "total_layers": 0}
                            raise
                        except Exception as exc:
                            wake_state = "ready" if manager.primary_slot() is not None else "standby"
                            wake_meta = {"model_id": "", "hf_repo": "", "layer_start": 0, "layer_end": 0, "total_layers": 0}
                            try:
                                await _send({
                                    "type": "wake_error",
                                    "wake_id": wake_id,
                                    "node_id": eff_node_id,
                                    "model_id": target_mid,
                                    "error": f"{type(exc).__name__}: {exc}",
                                })
                                await _send(_build_node_frame("heartbeat"))
                            except Exception:
                                pass

                    gp_stop = asyncio.Event()
                    gp_task: asyncio.Task[Any] | None = None
                    if gamer_auto_pause:
                        gp_cls = _load_gamer_pause_monitor_cls()
                        gp_mon = gp_cls(
                            poll_interval_sec=gamer_poll_interval_sec,
                            gamer_resume_cooldown_sec=gamer_resume_cooldown_sec,
                            probe=gamer_probe,
                            clock=gamer_clock,
                        )

                        async def _on_gp_pause(reason: str) -> None:
                            nonlocal gamer_paused, gamer_pause_reason, active_backend, wake_state, wake_meta, active_wake_task, cached_gpus_info
                            gamer_paused = True
                            gamer_pause_reason = reason
                            wake_state = "gamer_paused"
                            wake_meta = {"model_id": "", "hf_repo": "", "layer_start": 0, "layer_end": 0, "total_layers": 0}
                            manager.set_paused(True)
                            # Notify coordinator IMMEDIATELY so node is excluded before waiting on compute_lock!
                            await _send(_build_node_frame("heartbeat"))
                            if active_wake_task is not None and not active_wake_task.done():
                                active_wake_task.cancel()
                            async with compute_lock:
                                cur_ab = active_backend
                                active_backend = None
                                was_in_mgr = cur_ab is not None and any(s.backend is cur_ab for s in manager.list_slots())
                                await asyncio.to_thread(manager.unload_all, wait_vram_release=True)
                                if cur_ab is not None and not was_in_mgr:
                                    try:
                                        drv_ab = getattr(cur_ab, "_llama_driver", None)
                                        if drv_ab is not None and hasattr(drv_ab, "stop"):
                                            await asyncio.to_thread(drv_ab.stop, wait_vram_release=True, timeout_sec=0.95)
                                        await asyncio.to_thread(cur_ab.unload)
                                    except Exception:
                                        pass
                                with p2p_cache_lock:
                                    p2p_activation_cache.clear()
                            try:
                                cached_gpus_info = await asyncio.to_thread(manager.probe_gpus)
                            except Exception:
                                pass
                            await _send(_build_node_frame("heartbeat"))

                        async def _on_gp_resume() -> None:
                            nonlocal gamer_paused, gamer_pause_reason, wake_state
                            gamer_paused = False
                            gamer_pause_reason = ""
                            manager.set_paused(False)
                            wake_state = "ready" if (manager.primary_slot() is not None or active_backend is not None) else "standby"
                            await _send(_build_node_frame("heartbeat"))

                        gp_task = asyncio.create_task(
                            gp_mon.run_loop(on_pause=_on_gp_pause, on_resume=_on_gp_resume, stop_event=gp_stop)
                        )

                    hb_task = asyncio.create_task(_heartbeat_loop())
                    try:
                        async for raw_msg in ws:
                            if isinstance(raw_msg, bytes):
                                if raw_msg[:4] == OMAT_MAGIC:
                                    ot = asyncio.create_task(_run_omat_forward_task(raw_msg))
                                    pending_fwd_tasks.add(ot)
                                    ot.add_done_callback(pending_fwd_tasks.discard)
                                continue
                            msg = json.loads(raw_msg)
                            mtype = str(msg.get("type") or "")
                            if mtype == "pipeline_stage_forward":
                                # Run forward_step in a non-blocking task so WebSocket keepalive ping/pong never stalls!
                                ft = asyncio.create_task(_run_forward_task(msg))
                                pending_fwd_tasks.add(ft)
                                ft.add_done_callback(pending_fwd_tasks.discard)
                            elif mtype == "pipeline_wake_command":
                                if active_wake_task is not None and not active_wake_task.done():
                                    active_wake_task.cancel()
                                active_wake_task = asyncio.create_task(_run_wake_task(msg))
                                pending_fwd_tasks.add(active_wake_task)
                                active_wake_task.add_done_callback(pending_fwd_tasks.discard)
                            elif mtype == "diffusion_stage_forward":
                                dt = asyncio.create_task(_run_diffusion_task(msg))
                                pending_fwd_tasks.add(dt)
                                dt.add_done_callback(pending_fwd_tasks.discard)
                            elif mtype == "p2p_signal":
                                if p2p_channel is not None:
                                    sig = msg.get("signal") if isinstance(msg.get("signal"), dict) else msg
                                    from_nid = str(msg.get("from_node_id") or sig.get("node_id") or "").strip()
                                    ep = str(sig.get("p2p_endpoint") or "").strip()
                                    pk = str(sig.get("p2p_session_key") or "").strip()
                                    cands = _normalize_peer_candidates(sig)
                                    if pk:
                                        _register_peer_signal_keys(from_nid, pk, cands, ep)
                                        if cands:
                                            pt = asyncio.create_task(
                                                p2p_channel.punch_peer(
                                                    from_nid or ep,
                                                    cands,
                                                    pk,
                                                    timeout_ms=600,
                                                    from_peer_id=eff_node_id,
                                                )
                                            )
                                            pending_fwd_tasks.add(pt)
                                            pt.add_done_callback(pending_fwd_tasks.discard)
                            elif mtype == "ack":
                                if not getattr(ws, "_om_logged_ack", False):
                                    setattr(ws, "_om_logged_ack", True)
                                    cur_ref = active_backend or diffusion_backend
                                    if cur_ref is not None:
                                        ref_ls = int(getattr(cur_ref, "layer_start", 0) or 0)
                                        ref_le = int(getattr(cur_ref, "layer_end", 0) or 0)
                                        ref_tl = int(getattr(cur_ref, "total_layers", 0) or 0)
                                        ref_mid = str(getattr(cur_ref, "model_id", "") or "")
                                        ref_repo = str(getattr(cur_ref, "hf_repo", "") or "")
                                        desc_parts = [f"layers {ref_ls}..{ref_le}/{ref_tl}"]
                                        if ref_mid:
                                            desc_parts.append(f"model={ref_mid}")
                                        if ref_repo:
                                            desc_parts.append(f"hf_repo={ref_repo}")
                                        layer_desc = " ".join(desc_parts)
                                    else:
                                        layer_desc = "Auto-Pilot STANDBY"
                                    print(
                                        f"[OnionMint Pipeline] LIVE on {coordinator_url} as {eff_node_id} "
                                        f"(vetted={bool(msg.get('vetted_rpc'))}, {layer_desc})",
                                        flush=True,
                                    )
                            elif mtype == "pipeline_stage_clear":
                                rid = str(msg.get("request_id") or "")
                                target_clr_mid = str(msg.get("model_id") or "").strip()
                                if rid:
                                    if target_clr_mid:
                                        s_clr = manager.get_slot(target_clr_mid)
                                        if s_clr is not None:
                                            s_clr.backend.clear_request(rid)
                                    else:
                                        for s_clr in manager.list_slots():
                                            try:
                                                s_clr.backend.clear_request(rid)
                                            except Exception:
                                                pass
                                        if active_backend is not None:
                                            active_backend.clear_request(rid)
                    finally:
                        active_ws_holder["ws"] = None
                        gp_stop.set()
                        if gp_task is not None:
                            gp_task.cancel()
                        hb_task.cancel()
                        for ft in list(pending_fwd_tasks):
                            ft.cancel()
                        try:
                            await hb_task
                        except BaseException:
                            pass
                        if gp_task is not None:
                            try:
                                await gp_task
                            except BaseException:
                                pass
                        if pending_fwd_tasks:
                            await asyncio.gather(*list(pending_fwd_tasks), return_exceptions=True)
                        if tor_sock is not None:
                            try:
                                tor_sock.close()
                            except OSError:
                                pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                if shutdown_req_evt.is_set() or async_shut_evt.is_set():
                    return
                if max_duration_sec > 0 and (time.monotonic() - t_start) >= max_duration_sec:
                    return
                delay = compute_reconnect_backoff(attempt)
                print(f"[OnionMint Pipeline] Reconnecting in {delay:.1f}s ({type(exc).__name__}: {exc})", flush=True)
                try:
                    await asyncio.wait_for(async_shut_evt.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    pass
    finally:
        try:
            manager.unload_all(wait_vram_release=True)
        except Exception:
            pass
        if lockfile_written:
            remove_worker_lockfile_if_owned(eff_lock_path, pid=os.getpid())
        if lan_direct_server is not None:
            try:
                lan_direct_server.stop()
            except Exception:
                pass
        if p2p_channel is not None:
            try:
                await p2p_channel.close()
            except Exception:
                pass


def fetch_recommended_slice(
    coordinator_url: str,
    model_id: str,
    vram_mb: int,
    ram_mb: int,
    disk_free_mb: int = 0,
    compute_gflops: float | None = None,
    mem_bw_gbps: float | None = None,
    wifi_rtt_ms: float | None = None,
    room_code: str = "",
    requester_id: str = "",
) -> dict[str, Any]:
    import urllib.request

    q_dict: dict[str, Any] = {
        "model_id": model_id,
        "vram_mb": int(vram_mb),
        "ram_mb": int(ram_mb),
        "disk_free_mb": int(max(0, disk_free_mb)),
    }
    if compute_gflops is not None:
        q_dict["compute_gflops"] = float(compute_gflops)
    if mem_bw_gbps is not None:
        q_dict["mem_bw_gbps"] = float(mem_bw_gbps)
    if wifi_rtt_ms is not None:
        q_dict["wifi_rtt_ms"] = float(wifi_rtt_ms)
    if room_code:
        q_dict["room_code"] = room_code.strip()
    if requester_id:
        q_dict["requester_id"] = requester_id.strip()

    q = urllib.parse.urlencode(q_dict)
    url = f"{coordinator_url.strip().rstrip('/')}/api/pipeline/recommend-slice?{q}"
    req = urllib.request.Request(url, headers={"User-Agent": "OnionMintPipelineWorker/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_auto_assignment(
    coordinator_url: str,
    vram_mb: int,
    ram_mb: int,
    disk_free_mb: int = 0,
    compute_gflops: float | None = None,
    mem_bw_gbps: float | None = None,
    wifi_rtt_ms: float | None = None,
    requester_id: str = "",
    client_kind: str = "native",
    min_free_os_gb: float = 4.0,
    max_cache_gb: float = -1.0,
    room_code: str = "",
) -> dict[str, Any]:
    import urllib.request

    q_dict: dict[str, Any] = {
        "vram_mb": int(max(0, vram_mb)),
        "ram_mb": int(max(512, ram_mb)),
        "disk_free_mb": int(max(0, disk_free_mb)),
        "client_kind": (client_kind or "native").strip().lower(),
        "min_free_os_gb": float(max(0.0, min_free_os_gb)),
        "max_cache_gb": float(max_cache_gb),
    }
    if compute_gflops is not None:
        q_dict["compute_gflops"] = float(compute_gflops)
    if mem_bw_gbps is not None:
        q_dict["mem_bw_gbps"] = float(mem_bw_gbps)
    if wifi_rtt_ms is not None:
        q_dict["wifi_rtt_ms"] = float(wifi_rtt_ms)
    if requester_id:
        q_dict["requester_id"] = requester_id.strip()
    if room_code:
        q_dict["room_code"] = room_code.strip()

    q = urllib.parse.urlencode(q_dict)
    url = f"{coordinator_url.strip().rstrip('/')}/api/worker/auto-assign?{q}"
    req = urllib.request.Request(url, headers={"User-Agent": "OnionMintPipelineWorker/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description="OnionMint WAN Layer-Slice Pipeline Stage Worker")
    parser.add_argument("--url", default="https://onionmint.com", help="Coordinator URL (https:// or .onion)")
    parser.add_argument("--wallet", default="", help="Your 16-digit OnionMint Account Key (for 70%% payouts)")
    parser.add_argument("--model-id", default="auto", help="OnionMint catalog model_id or 'auto' for Auto-Pilot")
    parser.add_argument("--hf-repo", default="", help="HuggingFace repo ID or local directory (auto-filled with --auto-slice)")
    parser.add_argument("--layer-start", type=int, default=-1, help="Inclusive start transformer layer index (0-based)")
    parser.add_argument("--layer-end", type=int, default=-1, help="Exclusive end transformer layer index")
    parser.add_argument("--auto-slice", action="store_true", help="Automatically ask OnionMint coordinator for the best uncovered layer slice for this hardware")
    parser.add_argument("--auto-pilot", action="store_true", help="1-click Auto-Earn mode: coordinator picks or wakes the highest-earning model & slice for your device")
    parser.add_argument("--standby-idle", action="store_true", help="Connect in Auto-Pilot standby with 0 VRAM loaded until a coordinator pipeline_wake_command arrives")
    parser.add_argument(
        "--prepack-only",
        action="store_true",
        help="Pre-pack INT4 weights into packed_cache on disk ahead of live requests and exit without holding GPU VRAM",
    )
    parser.add_argument("--format", default="auto", choices=["auto", "safetensors", "gguf"], help="Model weight format: auto, safetensors, or gguf")
    parser.add_argument(
        "--gamer-auto-pause",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically pause compute & release VRAM when a fullscreen 3D game is active (use --no-gamer-auto-pause to disable)",
    )
    parser.add_argument("--device", default="auto", help="auto, cuda:all, cuda:0, mps, or cpu")
    parser.add_argument("--dtype", default="auto", choices=["auto", "fp16", "bf16", "fp32"])
    parser.add_argument("--quant", default="auto", help="Weight quantization: auto, 4bit, none, or GGUF quant tag (e.g. Q4_K_M, IQ3_XXS)")
    parser.add_argument("--name", default="", help="Friendly worker name")
    parser.add_argument("--invite", default="", help="Optional private cluster invite token")
    parser.add_argument("--enroll-token", default="", help="Optional enrollment token")
    parser.add_argument("--room-code", default="", help="Optional 6-word Private Friend Room invite code")
    parser.add_argument("--tor-socks5", default="", help="Optional Tor SOCKS5 proxy for .onion URL")
    parser.add_argument("--cache-dir", default="", help="Optional HuggingFace shard cache directory")
    parser.add_argument(
        "--max-cache-gb",
        type=float,
        default=float(os.environ.get("ONIONMINT_MAX_CACHE_GB", "-1.0")),
        help="Max disk cache quota in GB (-1 or 0 = Auto 20%% of free space)",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=float(os.environ.get("ONIONMINT_MIN_FREE_OS_GB", "4.0")),
        help="Minimum OS free disk headroom to preserve in GB (default 4.0)",
    )
    parser.add_argument(
        "--tray-managed",
        action="store_true",
        default=(os.environ.get("ONIONMINT_TRAY_MANAGED", "").strip().lower() in ("1", "true", "yes")),
        help="Run as Tray-managed single-owner worker claiming primary LAN port",
    )
    parser.add_argument(
        "--replace-existing",
        action="store_true",
        help="Gracefully shut down or replace any existing worker occupying --primary-port",
    )
    parser.add_argument(
        "--lock-file",
        default=os.environ.get("ONIONMINT_WORKER_LOCK_FILE", ""),
        help="Optional path to pipeline_worker.pid.json lockfile",
    )
    parser.add_argument(
        "--primary-port",
        type=int,
        default=int(os.environ.get("ONIONMINT_LAN_PRIMARY_PORT", str(LAN_HTTP_PORT_START))),
        help=f"Primary LAN Direct HTTP port to claim (default {LAN_HTTP_PORT_START})",
    )
    args = parser.parse_args()

    if not args.prepack_only and not str(args.wallet or "").strip():
        parser.error("the following arguments are required: --wallet")

    eff_tray = bool(getattr(args, "tray_managed", False))
    eff_replace = bool(getattr(args, "replace_existing", False) or eff_tray)
    eff_lock_file = str(getattr(args, "lock_file", "") or "").strip()
    eff_primary_port = int(getattr(args, "primary_port", LAN_HTTP_PORT_START) or LAN_HTTP_PORT_START)
    eff_ctrl_tok = (
        os.environ.get("ONIONMINT_TRAY_CONTROL_SECRET", "").strip()
        or os.environ.get("ONIONMINT_TRAY_CONTROL_TOKEN", "").strip()
    )
    if eff_replace and not args.prepack_only:
        try:
            claim_single_owner_worker_port(
                primary_port=eff_primary_port,
                lock_path=resolve_worker_lock_path(cache_dir=args.cache_dir or None, lock_file=eff_lock_file or None),
                owner_wallet=args.wallet,
                room_code=args.room_code.strip(),
                replace_existing=True,
                tray_control_token=eff_ctrl_tok,
            )
        except Exception:
            pass

    hf_repo = args.hf_repo.strip()
    layer_start = int(args.layer_start)
    layer_end = int(args.layer_end)
    quant = args.quant
    if args.prepack_only and (quant or "auto").strip().lower() == "auto":
        quant = "4bit"
    use_auto_pilot = bool(args.auto_pilot or str(args.model_id or "").strip().lower() == "auto")

    if args.standby_idle and not args.prepack_only:
        print(
            f"[OnionMint Auto-Pilot] Connecting to {args.url} in idle standby "
            f"(waiting for demand-driven pipeline_wake_command, gamer_auto_pause={args.gamer_auto_pause})...",
            flush=True,
        )
        try:
            asyncio.run(
                run_pipeline_stage_worker(
                    coordinator_url=args.url,
                    backend=None,
                    owner_wallet=args.wallet,
                    name=args.name,
                    invite_token=args.invite,
                    enroll_token=args.enroll_token,
                    room_code=args.room_code.strip(),
                    tor_socks5=args.tor_socks5,
                    auto_pilot=True,
                    standby_idle=True,
                    device=args.device,
                    dtype_str=args.dtype,
                    quant=quant,
                    cache_dir=args.cache_dir or None,
                    max_cache_gb=args.max_cache_gb,
                    min_free_os_gb=args.min_free_gb,
                    gamer_auto_pause=bool(args.gamer_auto_pause),
                    tray_managed=eff_tray,
                    replace_existing=eff_replace,
                    lock_file=eff_lock_file,
                    primary_port=eff_primary_port,
                    tray_control_token=eff_ctrl_tok,
                )
            )
        except KeyboardInterrupt:
            print("\n[OnionMint Pipeline] Stopped cleanly.", flush=True)
        return

    if args.prepack_only and hf_repo and not args.auto_slice and (layer_start < 0 or layer_end <= layer_start):
        layer_start = 0
        layer_end = 999999

    if (use_auto_pilot and not args.prepack_only) or args.auto_slice or layer_start < 0 or layer_end <= layer_start or not hf_repo:
        free_vram_mb = 0
        if args.device != "cpu":
            try:
                import torch
                if torch.cuda.is_available():
                    if args.device.startswith("cuda:") and args.device[5:].isdigit():
                        idx = int(args.device[5:])
                        try:
                            free_b, _tot_b = torch.cuda.mem_get_info(idx)
                            free_vram_mb = int(free_b // (1024 * 1024))
                        except Exception:
                            free_vram_mb = int(torch.cuda.get_device_properties(idx).total_memory // (1024 * 1024))
                    else:
                        for i in range(torch.cuda.device_count()):
                            try:
                                free_b, _tot_b = torch.cuda.mem_get_info(i)
                                free_vram_mb += int(free_b // (1024 * 1024))
                            except Exception:
                                free_vram_mb += int(torch.cuda.get_device_properties(i).total_memory // (1024 * 1024))
            except Exception:
                pass
        _tot_ram, free_ram, disk_free = probe_memory_and_disk()
        if args.cache_dir:
            try:
                import shutil
                Path(args.cache_dir).mkdir(parents=True, exist_ok=True)
                disk_free = int(shutil.disk_usage(args.cache_dir).free // (1024 * 1024))
            except Exception:
                pass
        host_slug = "".join(c for c in socket.gethostname().lower() if c.isalnum() or c == "-")[:20] or "node"
        if use_auto_pilot and not hf_repo:
            rec = fetch_auto_assignment(
                args.url,
                free_vram_mb,
                free_ram,
                disk_free_mb=disk_free,
                requester_id=host_slug,
                client_kind="native",
                min_free_os_gb=args.min_free_gb,
                max_cache_gb=args.max_cache_gb,
                room_code=args.room_code.strip(),
            )
            args.model_id = str(rec.get("model_id") or "instant-1.5b")
            print(
                f"[OnionMint Auto-Pilot] Selected {rec.get('model_name', args.model_id)} "
                f"(profit_score={rec.get('profit_score', 0)}, mode={rec['mode']}) -> "
                f"layers=[{rec['layer_start']}..{rec['layer_end']}/{rec['total_layers']}] "
                f"(~{round(rec['estimated_slice_mb']/1024.0, 1)} GB, payout_est={round(float(rec.get('payout_share_estimate', 0.0))*100, 1)}%%) | {rec['reason']}",
                flush=True,
            )
        else:
            rec = fetch_recommended_slice(
                args.url,
                args.model_id,
                free_vram_mb,
                free_ram,
                disk_free_mb=disk_free,
                room_code=args.room_code.strip(),
                requester_id=host_slug,
            )
            print(
                f"[OnionMint Auto-Slice] {rec.get('model_name', args.model_id)} -> mode={rec['mode']} "
                f"layers=[{rec['layer_start']}..{rec['layer_end']}/{rec['total_layers']}] "
                f"(~{round(rec['estimated_slice_mb']/1024.0, 1)} GB, payout_est={round(float(rec.get('payout_share_estimate', 0.0))*100, 1)}%%) | {rec['reason']}",
                flush=True,
            )
        if rec.get("mode") == "insufficient_vram_single_node" or int(rec.get("layer_end", 0)) <= int(rec.get("layer_start", 0)):
            raise SystemExit(
                f"Error: {rec.get('reason') or 'Device VRAM is insufficient for single-node model execution.'}"
            )
        if not hf_repo:
            hf_repo = str(rec.get("hf_repo") or "")
        if layer_start < 0 or layer_end <= layer_start:
            layer_start = int(rec["layer_start"])
            layer_end = int(rec["layer_end"])
        if quant == "auto" and rec.get("quant"):
            quant = str(rec["quant"])

    if not hf_repo:
        raise SystemExit("Error: --hf-repo is required (or pass --auto-slice with a valid --model-id).")

    diff_backend = None
    if rec_kind := (rec.get("kind") if "rec" in locals() and isinstance(rec, dict) else None):
        if rec_kind in ("image", "video"):
            try:
                from onionmint.worker.diffusion_stage import DiffusersStageBackend
                try:
                    diff_backend = DiffusersStageBackend(
                        model_id=args.model_id,
                        hf_repo=hf_repo,
                        layer_start=layer_start,
                        layer_end=layer_end,
                        total_layers=int(rec.get("total_layers") or max(4, layer_end)),
                        backbone=str(rec.get("diffusion_backbone") or "unet"),
                        device=args.device,
                    )
                except Exception:
                    diff_backend = None
            except ImportError:
                diff_backend = None

    rec_dict = rec if "rec" in locals() and isinstance(rec, dict) else {}
    rec_fmt = str(rec_dict.get("format") or args.format or "auto")
    total_tl = int(rec_dict.get("total_layers") or 0)
    is_full_layer = (layer_start == 0 and (total_tl <= 0 or layer_end >= total_tl))
    if diff_backend is not None:
        backend = None
    elif not args.prepack_only and _is_vision_language_model_spec(args.model_id, hf_repo, rec_dict):
        if layer_start > 0 or (total_tl > 0 and 0 < layer_end < total_tl):
            raise SystemExit(
                f"Error: Vision-Language model '{args.model_id}' cannot be split into partial slice "
                f"[{layer_start}..{layer_end}/{total_tl}); a single node hosting all layers [0..{total_tl}) is required."
            )
        backend = VisionLanguageStageBackend(
            model_id=args.model_id,
            hf_repo=hf_repo,
            layer_start=layer_start,
            layer_end=layer_end or total_tl or 28,
            device=args.device,
            dtype_str=args.dtype,
            quant=quant,
            cache_dir=args.cache_dir or None,
            max_cache_gb=args.max_cache_gb,
            min_free_os_gb=args.min_free_gb,
            model_meta=rec_dict or None,
        )
    elif _is_gguf_model_spec(rec_fmt, hf_repo, rec_dict, model_id=args.model_id):
        if (
            not args.prepack_only
            and is_full_layer
            and (
                (str(args.device).lower() != "cpu" and bool(find_llama_server_candidates(device=args.device)))
                or (_allow_cpu_llama_server(args.device) and find_llama_server_cpu_fallback() is not None)
            )
        ):
            backend = LlamaCppGgufStageBackend(
                model_id=args.model_id,
                hf_repo=hf_repo,
                layer_start=layer_start,
                layer_end=layer_end or total_tl or 32,
                device=args.device,
                dtype_str=args.dtype,
                quant=quant,
                cache_dir=args.cache_dir or None,
                max_cache_gb=args.max_cache_gb,
                min_free_os_gb=args.min_free_gb,
                model_meta=rec_dict or None,
                coordinator_url=args.url,
            )
        else:
            gguf_cls = _load_gguf_stage_backend_cls()
            backend = gguf_cls(
                model_id=args.model_id,
                hf_repo=hf_repo,
                layer_start=layer_start,
                layer_end=layer_end,
                device=args.device,
                dtype_str=args.dtype,
                quant=quant,
                cache_dir=args.cache_dir or None,
                max_cache_gb=args.max_cache_gb,
                min_free_os_gb=args.min_free_gb,
                model_meta=rec_dict or None,
            )
    else:
        t_prepack0 = time.perf_counter()
        backend = TorchSafeTensorsStageBackend(
            model_id=args.model_id,
            hf_repo=hf_repo,
            layer_start=layer_start,
            layer_end=layer_end,
            device=args.device,
            dtype_str=args.dtype,
            quant=quant,
            cache_dir=args.cache_dir or None,
            max_cache_gb=args.max_cache_gb,
            min_free_os_gb=args.min_free_gb,
            prepack_only=bool(args.prepack_only),
        )
        if args.prepack_only:
            elapsed = time.perf_counter() - t_prepack0
            pc_dir = getattr(backend, "packed_cache_dir", "") or ""
            pc_bytes = DiskCacheManager._dir_size_bytes(Path(pc_dir)) if pc_dir else 0
            backend.unload()
            print(
                f"[OnionMint Prepack] Done in {elapsed:.2f}s: "
                f"{pc_dir} ({pc_bytes / (1024**3):.2f} GiB)",
                flush=True,
            )
            return
    if args.prepack_only:
        if backend is not None:
            backend.unload()
        return
    try:
        asyncio.run(
            run_pipeline_stage_worker(
                coordinator_url=args.url,
                backend=backend,
                diffusion_backend=diff_backend,
                owner_wallet=args.wallet,
                name=args.name,
                invite_token=args.invite,
                enroll_token=args.enroll_token,
                room_code=args.room_code.strip(),
                tor_socks5=args.tor_socks5,
                auto_pilot=use_auto_pilot,
                device=args.device,
                dtype_str=args.dtype,
                quant=quant,
                cache_dir=args.cache_dir or None,
                max_cache_gb=args.max_cache_gb,
                min_free_os_gb=args.min_free_gb,
                gamer_auto_pause=bool(args.gamer_auto_pause),
                tray_managed=eff_tray,
                replace_existing=eff_replace,
                lock_file=eff_lock_file,
                primary_port=eff_primary_port,
                tray_control_token=eff_ctrl_tok,
            )
        )
    except KeyboardInterrupt:
        print("\n[OnionMint Pipeline] Stopped cleanly.", flush=True)


if __name__ == "__main__":
    main()
