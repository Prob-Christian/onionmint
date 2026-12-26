"""
Pure-Python GGUF binary header parser and HTTP Range byte-slice downloader.

Zero external dependencies beyond Python stdlib + `httpx`.
Inspects remote HuggingFace `.gguf` repositories via incremental HTTP `Range`
requests on the front metadata header and tensor directory without downloading
full model weights, and coalesces/downloads only assigned layer byte spans.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math
from pathlib import Path
import re
import struct
from typing import Any, Callable

try:
    import httpx
except ImportError:
    import httpx2 as httpx

GGUF_MAGIC = b"GGUF"
SUPPORTED_GGUF_VERSIONS = (2, 3)
INITIAL_GGUF_PEEK_BYTES = 1 * 1024 * 1024
GGUF_STEP_BYTES = 2 * 1024 * 1024
MAX_GGUF_HEADER_BYTES = 32 * 1024 * 1024

# Value types in GGUF KV metadata
_GGUF_TYPE_UINT8 = 0
_GGUF_TYPE_INT8 = 1
_GGUF_TYPE_UINT16 = 2
_GGUF_TYPE_INT16 = 3
_GGUF_TYPE_UINT32 = 4
_GGUF_TYPE_INT32 = 5
_GGUF_TYPE_FLOAT32 = 6
_GGUF_TYPE_BOOL = 7
_GGUF_TYPE_STRING = 8
_GGUF_TYPE_ARRAY = 9
_GGUF_TYPE_UINT64 = 10
_GGUF_TYPE_INT64 = 11
_GGUF_TYPE_FLOAT64 = 12

_SCALAR_STRUCTS: dict[int, tuple[str, int]] = {
    _GGUF_TYPE_UINT8: ("<B", 1),
    _GGUF_TYPE_INT8: ("<b", 1),
    _GGUF_TYPE_UINT16: ("<H", 2),
    _GGUF_TYPE_INT16: ("<h", 2),
    _GGUF_TYPE_UINT32: ("<I", 4),
    _GGUF_TYPE_INT32: ("<i", 4),
    _GGUF_TYPE_FLOAT32: ("<f", 4),
    _GGUF_TYPE_BOOL: ("<?", 1),
    _GGUF_TYPE_UINT64: ("<Q", 8),
    _GGUF_TYPE_INT64: ("<q", 8),
    _GGUF_TYPE_FLOAT64: ("<d", 8),
}

# GGML tensor type geometry: type_id -> (name, block_size, type_size_bytes)
GGML_TYPES: dict[int, tuple[str, int, int]] = {
    0: ("F32", 1, 4),
    1: ("F16", 1, 2),
    2: ("Q4_0", 32, 18),
    3: ("Q4_1", 32, 20),
    6: ("Q5_0", 32, 22),
    7: ("Q5_1", 32, 24),
    8: ("Q8_0", 32, 34),
    9: ("Q8_1", 32, 36),
    10: ("Q2_K", 256, 84),
    11: ("Q3_K", 256, 110),
    12: ("Q4_K", 256, 144),
    13: ("Q5_K", 256, 176),
    14: ("Q6_K", 256, 210),
    15: ("Q8_K", 256, 292),
    16: ("IQ2_XXS", 256, 66),
    17: ("IQ2_XS", 256, 74),
    18: ("IQ3_XXS", 256, 98),
    19: ("IQ1_S", 256, 50),
    20: ("IQ4_NL", 32, 18),
    21: ("IQ3_S", 256, 110),
    22: ("IQ2_S", 256, 82),
    23: ("IQ4_XS", 256, 136),
    24: ("I8", 1, 1),
    25: ("I16", 1, 2),
    26: ("I32", 1, 4),
    27: ("I64", 1, 8),
    28: ("F64", 1, 8),
    29: ("IQ1_M", 256, 56),
    30: ("BF16", 1, 2),
    34: ("TQ1_0", 256, 54),
    35: ("TQ2_0", 256, 66),
}

GGML_TYPE_BY_NAME: dict[str, int] = {name: tid for tid, (name, _, _) in GGML_TYPES.items()}

_BLK_LAYER_RE = re.compile(r"^blk\.(\d+)\.(.+)$")
_SPLIT_SHARD_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)

_QUANT_PREFERENCE: list[str] = [
    "Q4_K_M",
    "Q4_K_S",
    "IQ4_XS",
    "Q5_K_M",
    "Q5_K_S",
    "Q4_0",
    "Q3_K_M",
    "IQ3_XS",
    "IQ3_XXS",
    "Q6_K",
    "Q8_0",
    "Q2_K",
    "IQ2_XXS",
    "BF16",
    "F16",
]

_QUANT_TOKEN_PATTERNS: list[str] = [
    "UD-IQ3_XXS",
    "UD-IQ2_XXS",
    "UD-IQ1_M",
    "UD-IQ1_S",
    "UD-Q4_K_XL",
    "Q4_0_8_8",
    "Q4_0_4_8",
    "Q4_0_4_4",
    "IQ3_XXS",
    "IQ3_XS",
    "IQ3_M",
    "IQ3_S",
    "IQ2_XXS",
    "IQ2_XS",
    "IQ2_M",
    "IQ2_S",
    "IQ1_M",
    "IQ1_S",
    "IQ4_XS",
    "IQ4_NL",
    "IQ4_M",
    "Q6_K_L",
    "Q4_K_M",
    "Q4_K_S",
    "Q4_K",
    "Q5_K_M",
    "Q5_K_S",
    "Q5_K",
    "Q3_K_L",
    "Q3_K_M",
    "Q3_K_S",
    "Q3_K",
    "Q2_K_L",
    "Q2_K",
    "Q6_K",
    "Q8_0",
    "Q8_K",
    "Q5_0",
    "Q5_1",
    "Q4_0",
    "Q4_1",
    "TQ1_0",
    "TQ2_0",
    "MXFP4",
    "BF16",
    "F16",
    "F32",
]

_INPUT_SHARED_TENSORS = frozenset({"token_embd.weight", "rope_freqs.weight"})
_OUTPUT_SHARED_TENSORS = frozenset({"output_norm.weight", "output_norm.bias", "output.weight", "output.bias"})


class _NeedMoreBytesError(ValueError):
    """Raised internally when the buffered prefix ends before the GGUF header completes."""


@dataclass
class GGUFTensorInfo:
    name: str
    dims: list[int]          # GGML inner-first order [ne0, ne1, ...]
    torch_shape: list[int]   # Reversed PyTorch order [..., ne1, ne0]
    ggml_type: int
    ggml_type_name: str
    offset: int              # Relative to tensor_data_offset
    abs_start: int           # tensor_data_offset + offset
    abs_end: int             # abs_start + nbytes (exclusive)
    nbytes: int
    layer_idx: int | None    # Parsed from ^blk\.(\d+)\. else None
    shard_file: str          # HF repo file path


@dataclass
class GGUFShardHeader:
    shard_file: str
    url: str
    version: int
    tensor_count: int
    metadata_kv_count: int
    alignment: int
    tensor_data_offset: int
    total_file_bytes: int | None
    header_bytes_fetched: int
    kv: dict[str, Any] = field(default_factory=dict)
    tensors: list[GGUFTensorInfo] = field(default_factory=list)


def compute_ggml_tensor_nbytes(dims: list[int], ggml_type: int) -> int:
    if ggml_type not in GGML_TYPES:
        raise ValueError(f"Unsupported GGML tensor type id: {ggml_type}")
    _name, block_size, type_size = GGML_TYPES[ggml_type]
    if not dims:
        return type_size
    numel = math.prod(max(0, int(d)) for d in dims)
    if numel <= 0:
        return 0
    blocks = math.ceil(numel / block_size)
    return blocks * type_size


class _BinaryCursor:
    def __init__(self, buf: bytes | memoryview) -> None:
        self.buf = buf
        self.pos = 0
        self.length = len(buf)

    def ensure(self, n: int) -> None:
        if self.pos + n > self.length:
            raise _NeedMoreBytesError(
                f"Need {n} more bytes at offset {self.pos} (have {self.length})."
            )

    def read_unpack(self, fmt: str, size: int) -> Any:
        self.ensure(size)
        val = struct.unpack_from(fmt, self.buf, self.pos)[0]
        self.pos += size
        return val

    def read_str(self) -> str:
        str_len = self.read_unpack("<Q", 8)
        if str_len > MAX_GGUF_HEADER_BYTES:
            raise ValueError(f"GGUF string length {str_len} exceeds safety limit.")
        self.ensure(str_len)
        raw = bytes(self.buf[self.pos : self.pos + str_len])
        self.pos += str_len
        return raw.decode("utf-8", errors="replace")

    def skip_str(self) -> None:
        str_len = self.read_unpack("<Q", 8)
        if str_len > MAX_GGUF_HEADER_BYTES:
            raise ValueError(f"GGUF string length {str_len} exceeds safety limit.")
        self.ensure(str_len)
        self.pos += str_len

    def read_value(self, vtype: int, *, skip: bool = False) -> Any:
        scalar = _SCALAR_STRUCTS.get(vtype)
        if scalar is not None:
            fmt, sz = scalar
            if skip:
                self.ensure(sz)
                self.pos += sz
                return None
            return self.read_unpack(fmt, sz)
        if vtype == _GGUF_TYPE_STRING:
            if skip:
                self.skip_str()
                return None
            return self.read_str()
        if vtype == _GGUF_TYPE_ARRAY:
            elem_type = self.read_unpack("<I", 4)
            count = self.read_unpack("<Q", 8)
            if count > 10_000_000:
                raise ValueError(f"GGUF array length {count} exceeds sanity limit.")
            if skip:
                self._skip_array_elements(elem_type, count)
                return ("__skipped_array__", count)
            elem_scalar = _SCALAR_STRUCTS.get(elem_type)
            if elem_scalar is not None and count > 4096:
                fmt, sz = elem_scalar
                need = count * sz
                self.ensure(need)
                out = list(struct.unpack_from(f"<{count}{fmt[1:]}", self.buf, self.pos))
                self.pos += need
                return out
            return [self.read_value(elem_type, skip=False) for _ in range(count)]
        raise ValueError(f"Unsupported GGUF metadata value type: {vtype}")

    def _skip_array_elements(self, elem_type: int, count: int) -> None:
        scalar = _SCALAR_STRUCTS.get(elem_type)
        if scalar is not None:
            _fmt, sz = scalar
            need = count * sz
            self.ensure(need)
            self.pos += need
            return
        if elem_type == _GGUF_TYPE_STRING:
            for _ in range(count):
                self.skip_str()
            return
        if elem_type == _GGUF_TYPE_ARRAY:
            for _ in range(count):
                sub_type = self.read_unpack("<I", 4)
                sub_count = self.read_unpack("<Q", 8)
                self._skip_array_elements(sub_type, sub_count)
            return
        raise ValueError(f"Unsupported GGUF array element type: {elem_type}")


def parse_gguf_prefix_bytes(
    prefix: bytes,
    shard_file: str = "",
    url: str = "",
    retain_tokenizer: bool = False,
    total_file_bytes: int | None = None,
) -> GGUFShardHeader:
    """
    Parses a GGUF header + tensor directory from a prefix byte buffer.
    Raises `_NeedMoreBytesError` (a `ValueError` subclass) if the prefix is incomplete,
    or `ValueError` on invalid magic/version/malformed records.
    """
    cur = _BinaryCursor(memoryview(prefix))
    cur.ensure(4)
    magic = bytes(prefix[:4])
    cur.pos = 4
    if magic != GGUF_MAGIC:
        raise ValueError(f"Invalid GGUF magic bytes: {magic!r}")

    version = int(cur.read_unpack("<I", 4))
    if version not in SUPPORTED_GGUF_VERSIONS:
        raise ValueError(f"Unsupported GGUF version: {version}")

    tensor_count = int(cur.read_unpack("<Q", 8))
    metadata_kv_count = int(cur.read_unpack("<Q", 8))
    if tensor_count > 1_000_000 or metadata_kv_count > 1_000_000:
        raise ValueError("Unreasonable GGUF tensor or KV count.")

    kv: dict[str, Any] = {}
    for _ in range(metadata_kv_count):
        key = cur.read_str()
        vtype = int(cur.read_unpack("<I", 4))
        is_tok_key = key.startswith("tokenizer.ggml.")
        if vtype == _GGUF_TYPE_ARRAY:
            # Peek array header without advancing permanently if we need to retain or skip
            saved_pos = cur.pos
            elem_type = int(cur.read_unpack("<I", 4))
            arr_count = int(cur.read_unpack("<Q", 8))
            cur.pos = saved_pos
            should_skip = (not retain_tokenizer) and (is_tok_key or arr_count > 4096)
            val = cur.read_value(vtype, skip=should_skip)
            if should_skip:
                kv[f"{key}.__len__"] = arr_count
            else:
                kv[key] = val
                if is_tok_key:
                    kv[f"{key}.__len__"] = arr_count
        else:
            skip_scalar_tok = (not retain_tokenizer) and is_tok_key and vtype == _GGUF_TYPE_STRING
            val = cur.read_value(vtype, skip=skip_scalar_tok)
            if not skip_scalar_tok:
                kv[key] = val

    raw_tensors: list[tuple[str, list[int], int, int]] = []
    for _ in range(tensor_count):
        t_name = cur.read_str()
        n_dims = int(cur.read_unpack("<I", 4))
        if n_dims > 8:
            raise ValueError(f"Invalid tensor n_dims={n_dims} for '{t_name}'.")
        dims = [int(cur.read_unpack("<Q", 8)) for _ in range(n_dims)]
        ggml_type = int(cur.read_unpack("<I", 4))
        offset = int(cur.read_unpack("<Q", 8))
        raw_tensors.append((t_name, dims, ggml_type, offset))

    alignment = max(1, int(kv.get("general.alignment") or 32))
    header_end_byte = cur.pos
    tensor_data_offset = ((header_end_byte + alignment - 1) // alignment) * alignment

    tensors: list[GGUFTensorInfo] = []
    for t_name, dims, ggml_type, offset in raw_tensors:
        type_info = GGML_TYPES.get(ggml_type)
        if type_info is None:
            raise ValueError(f"Unsupported GGML tensor type id {ggml_type} on tensor '{t_name}'.")
        type_name = type_info[0]
        nbytes = compute_ggml_tensor_nbytes(dims, ggml_type)
        abs_start = tensor_data_offset + offset
        abs_end = abs_start + nbytes
        m = _BLK_LAYER_RE.match(t_name)
        layer_idx = int(m.group(1)) if m else None
        tensors.append(
            GGUFTensorInfo(
                name=t_name,
                dims=dims,
                torch_shape=list(reversed(dims)),
                ggml_type=ggml_type,
                ggml_type_name=type_name,
                offset=offset,
                abs_start=abs_start,
                abs_end=abs_end,
                nbytes=nbytes,
                layer_idx=layer_idx,
                shard_file=shard_file,
            )
        )

    return GGUFShardHeader(
        shard_file=shard_file,
        url=url,
        version=version,
        tensor_count=tensor_count,
        metadata_kv_count=metadata_kv_count,
        alignment=alignment,
        tensor_data_offset=tensor_data_offset,
        total_file_bytes=total_file_bytes,
        header_bytes_fetched=len(prefix),
        kv=kv,
        tensors=tensors,
    )


def _parse_total_bytes_from_headers(headers: dict[str, str]) -> int | None:
    lower = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    cr = lower.get("content-range") or ""
    if "/" in cr:
        tail = cr.split("/", 1)[1].strip()
        if tail.isdigit():
            return int(tail)
    return None


async def fetch_gguf_header_range(
    url: str,
    shard_file: str = "",
    retain_tokenizer: bool = False,
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    initial_bytes: int = INITIAL_GGUF_PEEK_BYTES,
    step_bytes: int = GGUF_STEP_BYTES,
) -> GGUFShardHeader:
    """
    Fetches ONLY the front metadata + tensor directory of a remote GGUF file via
    progressive HTTP `Range` requests (`Accept-Encoding: identity`), bounded by
    `MAX_GGUF_HEADER_BYTES` (32 MB).
    """
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)

    assert client is not None
    try:
        buf = bytearray()
        total_file_bytes: int | None = None
        req_start = 0
        req_len = max(65536, int(initial_bytes))
        bytes_fetched = 0

        while True:
            req_end = req_start + req_len - 1
            if total_file_bytes is not None:
                req_end = min(req_end, total_file_bytes - 1)
            if req_end < req_start:
                raise ValueError("GGUF header truncated before reaching tensor directory.")

            req_hdrs = {
                "Accept-Encoding": "identity",
                "User-Agent": "OnionMint-GGUFInspector/1.0",
                "Range": f"bytes={req_start}-{req_end}",
            }
            if headers:
                req_hdrs.update(headers)

            if hasattr(client, "stream"):
                async with client.stream("GET", url, headers=req_hdrs) as resp:
                    status = int(getattr(resp, "status_code", 0))
                    if status not in (200, 206):
                        raise ValueError(f"HTTP {status} fetching GGUF header range from '{url}'.")
                    resp_hdrs = {str(k).lower(): str(v) for k, v in getattr(resp, "headers", {}).items()}
                    if status == 200:
                        if total_file_bytes is None:
                            cl = resp_hdrs.get("content-length") or ""
                            if cl.isdigit():
                                total_file_bytes = int(cl)
                        target_end = min(MAX_GGUF_HEADER_BYTES, req_start + req_len)
                        stream_buf = bytearray()
                        offset = 0
                        async for piece in resp.aiter_bytes(chunk_size=131072):
                            if not piece:
                                continue
                            p_end = offset + len(piece)
                            if p_end > req_start and offset < target_end:
                                s_off = max(0, req_start - offset)
                                e_off = min(len(piece), target_end - offset)
                                stream_buf.extend(piece[s_off:e_off])
                            offset = p_end
                            if offset >= target_end:
                                break
                        chunk = bytes(stream_buf)
                    else:
                        parsed_total = _parse_total_bytes_from_headers(resp_hdrs)
                        if parsed_total is not None:
                            total_file_bytes = parsed_total
                        max_read = min(req_len, MAX_GGUF_HEADER_BYTES - len(buf))
                        stream_buf = bytearray()
                        async for piece in resp.aiter_bytes(chunk_size=131072):
                            if not piece:
                                continue
                            rem = max_read - len(stream_buf)
                            if rem <= 0:
                                break
                            stream_buf.extend(piece[:rem])
                            if len(stream_buf) >= max_read:
                                break
                        chunk = bytes(stream_buf)
            else:
                resp = await client.get(url, headers=req_hdrs)
                status = int(getattr(resp, "status_code", 0))
                if status not in (200, 206):
                    raise ValueError(f"HTTP {status} fetching GGUF header range from '{url}'.")
                resp_hdrs = {str(k).lower(): str(v) for k, v in getattr(resp, "headers", {}).items()}
                raw_body = bytes(getattr(resp, "content", b"") or b"")
                if status == 200:
                    if total_file_bytes is None:
                        cl = resp_hdrs.get("content-length") or ""
                        total_file_bytes = int(cl) if cl.isdigit() else len(raw_body)
                    target_end = min(MAX_GGUF_HEADER_BYTES, req_start + req_len)
                    chunk = raw_body[req_start:target_end]
                else:
                    parsed_total = _parse_total_bytes_from_headers(resp_hdrs)
                    if parsed_total is not None:
                        total_file_bytes = parsed_total
                    chunk = raw_body[: min(req_len, MAX_GGUF_HEADER_BYTES - len(buf))]

            if not chunk:
                raise ValueError(f"Empty HTTP body fetching GGUF header range from '{url}'.")

            if status == 200 and req_start == 0 and total_file_bytes is None:
                total_file_bytes = len(chunk)
            buf.extend(chunk)
            bytes_fetched += len(chunk)

            try:
                parsed = parse_gguf_prefix_bytes(
                    bytes(buf),
                    shard_file=shard_file,
                    url=url,
                    retain_tokenizer=retain_tokenizer,
                    total_file_bytes=total_file_bytes,
                )
                parsed.header_bytes_fetched = bytes_fetched
                return parsed
            except _NeedMoreBytesError:
                if len(buf) >= MAX_GGUF_HEADER_BYTES:
                    raise ValueError(
                        f"GGUF header exceeds {MAX_GGUF_HEADER_BYTES // (1024 * 1024)} MB safety cap."
                    )
                if total_file_bytes is not None and len(buf) >= total_file_bytes:
                    raise ValueError("GGUF header truncated before reaching EOF.")
                if status == 200 and len(chunk) < req_len:
                    raise ValueError("Truncated GGUF header in 200 response.")
                req_start = len(buf)
                req_len = min(max(65536, int(step_bytes)), MAX_GGUF_HEADER_BYTES - len(buf))
    finally:
        if owns_client:
            await client.aclose()


def _detect_quant_tag_from_path(path: str) -> str:
    upper = path.upper()
    for tok in _QUANT_TOKEN_PATTERNS:
        if tok in upper:
            return tok
    stem = Path(path).stem
    m = _SPLIT_SHARD_RE.match(Path(path).name)
    if m:
        stem = m.group(1)
    parts = [p for p in re.split(r"[-/]+", stem) if p]
    return parts[-1].upper() if parts else "GGUF"


def select_gguf_quant_files(
    repo_files: list[dict[str, Any]],
    quant: str = "auto",
) -> dict[str, Any]:
    """
    Groups HuggingFace repo `.gguf` files (including multi-part `-00001-of-0000N.gguf` splits)
    by quantization variant and selects the best matching group.
    """
    groups: dict[str, dict[str, Any]] = {}
    all_gguf_entries: list[dict[str, Any]] = []

    for entry in repo_files:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or entry.get("rfilename") or "").strip()
        if not path or not path.lower().endswith(".gguf"):
            continue
        fname = Path(path).name
        if fname.lower().startswith("mmproj"):
            continue
        raw_size = entry.get("size")
        if raw_size is None and isinstance(entry.get("lfs"), dict):
            raw_size = entry["lfs"].get("size")
        try:
            fsize = max(0, int(raw_size or 0))
        except (TypeError, ValueError):
            fsize = 0

        item = {"path": path, "size": fsize}
        all_gguf_entries.append(item)

        m = _SPLIT_SHARD_RE.match(fname)
        if m:
            prefix = m.group(1)
            part_num = int(m.group(2))
            parent = str(Path(path).parent)
            group_key = f"{parent}/{prefix}" if parent and parent != "." else prefix
        else:
            part_num = 0
            group_key = path

        qtag = _detect_quant_tag_from_path(path)
        grp = groups.setdefault(
            group_key,
            {
                "group_key": group_key,
                "quant": qtag,
                "files": [],
                "total_bytes": 0,
            },
        )
        grp["files"].append((part_num, item))
        grp["total_bytes"] += fsize

    if not groups:
        raise ValueError("No `.gguf` model files found in repository.")

    available_quants: list[dict[str, Any]] = []
    for grp in groups.values():
        sorted_files = [f for _pnum, f in sorted(grp["files"], key=lambda x: (x[0], x[1]["path"]))]
        available_quants.append({
            "quant": grp["quant"],
            "group_key": grp["group_key"],
            "files": sorted_files,
            "file_paths": [f["path"] for f in sorted_files],
            "total_bytes": grp["total_bytes"],
        })

    req_q = (quant or "auto").strip()
    chosen: dict[str, Any] | None = None

    if req_q and req_q.lower() != "auto":
        req_low = req_q.lower()
        # 1. Exact filename or path match
        for g in available_quants:
            if any(Path(fp).name.lower() == req_low or fp.lower() == req_low for fp in g["file_paths"]):
                chosen = g
                break
        # 2. Exact quant tag match
        if chosen is None:
            for g in available_quants:
                if g["quant"].lower() == req_low:
                    chosen = g
                    break
        # 3. Substring match on quant tag or filename
        if chosen is None:
            for g in available_quants:
                if req_low in g["quant"].lower() or any(req_low in fp.lower() for fp in g["file_paths"]):
                    chosen = g
                    break
        if chosen is None:
            avail_names = ", ".join(sorted({g["quant"] for g in available_quants}))
            raise ValueError(f"Requested GGUF quant '{req_q}' not found. Available: {avail_names}")
    else:
        pref_rank = {tok.lower(): idx for idx, tok in enumerate(_QUANT_PREFERENCE)}

        def _auto_score(g: dict[str, Any]) -> tuple[int, int, str]:
            q_low = g["quant"].lower()
            if q_low in pref_rank:
                return (0, pref_rank[q_low], g["group_key"])
            for tok, r in pref_rank.items():
                if tok in q_low or any(tok in fp.lower() for fp in g["file_paths"]):
                    return (1, r, g["group_key"])
            return (2, -int(g["total_bytes"]), g["group_key"])

        chosen = min(available_quants, key=_auto_score)

    return {
        "selected_quant": chosen["quant"],
        "files": chosen["files"],
        "file_paths": chosen["file_paths"],
        "total_bytes": chosen["total_bytes"],
        "available_quants": [
            {
                "quant": g["quant"],
                "files": g["file_paths"],
                "total_bytes": g["total_bytes"],
            }
            for g in available_quants
        ],
    }


def select_gguf_tensors_for_slice(
    headers: list[GGUFShardHeader],
    layer_start: int,
    layer_end: int,
    total_layers: int,
) -> dict[str, Any]:
    """
    Filters tensors across shard headers to ONLY the assigned transformer block layers
    `[layer_start, layer_end)` plus Stage 0 input shared tensors / Stage N output shared tensors.
    Middle stages (`0 < layer_start` and `layer_end < total_layers`) select zero shared head/tail tensors.
    """
    all_names = {t.name for h in headers for t in h.tensors}
    has_output_weight = "output.weight" in all_names
    tied_embeddings = not has_output_weight

    selected: list[GGUFTensorInfo] = []
    by_shard: dict[str, list[GGUFTensorInfo]] = {}

    for h in headers:
        for t in h.tensors:
            include = False
            if t.layer_idx is not None:
                if layer_start <= t.layer_idx < layer_end:
                    include = True
            elif t.name in _INPUT_SHARED_TENSORS:
                if layer_start == 0:
                    include = True
                elif tied_embeddings and t.name == "token_embd.weight" and layer_end >= total_layers:
                    include = True
            elif t.name in _OUTPUT_SHARED_TENSORS:
                if layer_end >= total_layers:
                    include = True
            if include:
                selected.append(t)
                by_shard.setdefault(t.shard_file, []).append(t)

    return {
        "tensors": selected,
        "by_shard": by_shard,
        "total_bytes": sum(t.nbytes for t in selected),
        "tied_embeddings": tied_embeddings,
        "layer_start": layer_start,
        "layer_end": layer_end,
        "total_layers": total_layers,
    }


def coalesce_byte_ranges(
    tensors: list[GGUFTensorInfo],
    max_gap_bytes: int = 65536,
) -> list[dict[str, Any]]:
    """
    Sorts tensors by `(shard_file, abs_start)` and merges adjacent byte intervals
    separated by `<= max_gap_bytes` so workers issue a handful of contiguous HTTP `Range`
    requests instead of hundreds of tiny per-tensor fetches.
    """
    if not tensors:
        return []
    gap = max(0, int(max_gap_bytes))
    ordered = sorted(tensors, key=lambda t: (t.shard_file, t.abs_start, t.abs_end))
    spans: list[dict[str, Any]] = []

    cur_shard = ordered[0].shard_file
    cur_start = ordered[0].abs_start
    cur_end = ordered[0].abs_end
    cur_items: list[GGUFTensorInfo] = [ordered[0]]

    def _flush() -> None:
        spans.append({
            "shard_file": cur_shard,
            "start": cur_start,
            "end": cur_end,
            "nbytes": cur_end - cur_start,
            "tensors": [
                {
                    "name": t.name,
                    "abs_start": t.abs_start,
                    "abs_end": t.abs_end,
                    "rel_start": t.abs_start - cur_start,
                    "nbytes": t.nbytes,
                    "ggml_type": t.ggml_type,
                    "ggml_type_name": t.ggml_type_name,
                    "dims": list(t.dims),
                    "torch_shape": list(t.torch_shape),
                    "layer_idx": t.layer_idx,
                }
                for t in cur_items
            ],
        })

    for t in ordered[1:]:
        if t.shard_file == cur_shard and t.abs_start <= cur_end + gap:
            cur_end = max(cur_end, t.abs_end)
            cur_items.append(t)
        else:
            _flush()
            cur_shard = t.shard_file
            cur_start = t.abs_start
            cur_end = t.abs_end
            cur_items = [t]
    _flush()
    return spans


async def download_gguf_slice_ranges(
    url: str,
    spans: list[dict[str, Any]],
    cache_dir: Path,
    shard_tag: str,
    headers: dict[str, str] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Path]:
    """
    Downloads coalesced HTTP byte ranges for a worker's assigned GGUF slice into `cache_dir`
    using atomic `.part` writes. Skips spans already cached at exact byte size.
    Returns mapping `"{start}:{end}" -> Path`.
    """
    cache_path = Path(cache_dir)
    cache_path.mkdir(parents=True, exist_ok=True)
    safe_tag = re.sub(r"[^a-zA-Z0-9._-]+", "_", shard_tag or "shard0").strip("_") or "shard0"

    total_bytes = sum(max(0, int(sp["end"]) - int(sp["start"])) for sp in spans)
    downloaded_bytes = 0
    out_paths: dict[str, Path] = {}

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=180.0, follow_redirects=True)
    assert client is not None

    try:
        for sp in spans:
            start = int(sp["start"])
            end = int(sp["end"])
            expected = max(0, end - start)
            key = f"{start}:{end}"
            dest = cache_path / f"span_{safe_tag}_{start}_{end}.bin"
            if expected == 0:
                dest.write_bytes(b"")
                out_paths[key] = dest
                continue

            if dest.is_file() and dest.stat().st_size == expected:
                downloaded_bytes += expected
                out_paths[key] = dest
                if progress_cb is not None:
                    progress_cb(downloaded_bytes, total_bytes)
                continue

            part = cache_path / f"span_{safe_tag}_{start}_{end}.bin.part"
            req_hdrs = {
                "Accept-Encoding": "identity",
                "User-Agent": "OnionMint-GGUFWorker/1.0",
                "Range": f"bytes={start}-{end - 1}",
            }
            if headers:
                req_hdrs.update(headers)

            async with client.stream("GET", url, headers=req_hdrs) as resp:
                status = int(getattr(resp, "status_code", 0))
                if status not in (200, 206):
                    raise ValueError(f"HTTP {status} downloading GGUF span {start}-{end - 1} from '{url}'.")
                written = 0
                with open(part, "wb") as fh:
                    if status == 200:
                        # Server ignored Range and sent full file; slice exact window cleanly
                        offset = 0
                        async for chunk in resp.aiter_bytes(chunk_size=524_288):
                            c_end = offset + len(chunk)
                            if c_end > start and offset < end:
                                s_off = max(0, start - offset)
                                e_off = min(len(chunk), end - offset)
                                sub = chunk[s_off:e_off]
                                fh.write(sub)
                                written += len(sub)
                                downloaded_bytes += len(sub)
                                if progress_cb is not None:
                                    progress_cb(min(downloaded_bytes, total_bytes), total_bytes)
                            offset = c_end
                            if offset >= end:
                                break
                    else:
                        async for chunk in resp.aiter_bytes(chunk_size=524_288):
                            rem = expected - written
                            if rem <= 0:
                                break
                            piece = chunk[:rem]
                            fh.write(piece)
                            written += len(piece)
                            downloaded_bytes += len(piece)
                            if progress_cb is not None:
                                progress_cb(min(downloaded_bytes, total_bytes), total_bytes)

                if written != expected:
                    raise ValueError(
                        f"Incomplete GGUF span {start}-{end - 1}: expected {expected} bytes, got {written}."
                    )
            part.replace(dest)
            out_paths[key] = dest
        return out_paths
    finally:
        if owns_client:
            await client.aclose()
