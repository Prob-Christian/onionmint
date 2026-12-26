#!/usr/bin/env python3
"""
OnionMint Universal DAG Stage Worker & Execution Backends (R2).

Provides:
  1. `encode_tensor_wire` / `decode_tensor_wire`: arbitrary N-D (1D/2D/3D/4D+)
     lossless float32 and compressed float16 zlib+base64 wire codec.
  2. `TorchFXStageBackend`: isolates ONLY the `op_node_ids` and parameters for
     a single DAG partition stage into a stage-local `torch.fx.GraphModule`,
     using `torch.fx.map_arg` for nested `tuple`/`list`/`dict` arguments and
     emitting multi-output tuples when multiple edges (including skip edges)
     cross a stage cut.
  3. `PurePythonDAGStageBackend`: pure-Python/stdlib implementation executing
     the exact same `DAGPartitionPlan` stage contract over `linear`,
     `conv2d_1x1`/`conv_block`, `relu`, `silu`, `gelu`, `add`, `mul`, `concat`,
     `norm`, `scale`, `identity` (including normalized ONNX ops).
  4. `run_dag_stage_worker()`: outbound WS worker connecting to
     `/ws/wan-rpc-tunnel?client=dag_stage` and servicing `dag_stage_forward`
     and `pipeline_stage_clear`.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import gc
import json
import math
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse
import zlib
from pathlib import Path
from typing import Any

import websockets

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


_FP16_MAX = 65504.0


def _infer_shape_and_flatten(obj: Any) -> tuple[list[int], list[float]]:
    """Infers shape of nested Python lists/tuples and flattens into a 1D float list."""
    if isinstance(obj, (int, float)):
        return ([], [float(obj)])
    if not isinstance(obj, (list, tuple)):
        raise TypeError(f"Expected nested list/tuple/number, got {type(obj).__name__}")
    if len(obj) == 0:
        return ([0], [])
    first_sub_shape, _ = _infer_shape_and_flatten(obj[0])
    shape = [len(obj)] + first_sub_shape
    flat: list[float] = []

    def _rec(x: Any) -> None:
        if isinstance(x, (list, tuple)):
            for item in x:
                _rec(item)
        else:
            flat.append(float(x))

    _rec(obj)
    return (shape, flat)


def _unflatten_list(flat: list[float], shape: list[int]) -> Any:
    if not shape:
        return float(flat[0]) if flat else 0.0
    if len(shape) == 1:
        n = int(shape[0])
        return [float(x) for x in flat[:n]]
    stride = 1
    for d in shape[1:]:
        stride *= max(1, int(d))
    out: list[Any] = []
    for i in range(int(shape[0])):
        out.append(_unflatten_list(flat[i * stride : (i + 1) * stride], shape[1:]))
    return out


def encode_tensor_wire(
    tensor_or_nested: Any,
    shape: list[int] | None = None,
    dtype: str = "float32",
    compression_level: int = 6,
) -> dict[str, Any]:
    """
    Encodes an arbitrary N-D tensor (`torch.Tensor` or nested Python lists/tuples
    of shape 1D, 2D, 3D, 4D+, etc.) into a zlib-compressed base64 wire dict.
    Supports lossless `"float32"` and compact `"float16"`.
    """
    dt = str(dtype or "float32").strip().lower()
    if dt in ("fp16", "float16", "half"):
        norm_dt = "float16"
        pack_fmt = "e"
    else:
        norm_dt = "float32"
        pack_fmt = "f"

    torch_mod = sys.modules.get("torch")
    if torch_mod is not None and isinstance(tensor_or_nested, torch_mod.Tensor):
        t = tensor_or_nested.detach().to(device="cpu", dtype=torch_mod.float32).contiguous()
        eff_shape = [int(d) for d in t.shape] if shape is None else [int(d) for d in shape]
        flat = [float(v) for v in t.reshape(-1).tolist()]
    elif isinstance(tensor_or_nested, dict) and tensor_or_nested.get("encoding") == "zlib_b64":
        return dict(tensor_or_nested)
    else:
        inferred_shape, flat = _infer_shape_and_flatten(tensor_or_nested)
        eff_shape = list(shape) if shape is not None else inferred_shape

    if norm_dt == "float16":
        clamped = [
            max(-_FP16_MAX, min(_FP16_MAX, float(v))) if math.isfinite(float(v)) else 0.0
            for v in flat
        ]
        raw = struct.pack(f"<{len(clamped)}e", *clamped)
    else:
        raw = struct.pack(f"<{len(flat)}{pack_fmt}", *(float(v) for v in flat))

    lvl = max(0, min(9, int(compression_level)))
    comp = zlib.compress(raw, level=lvl)
    b64 = base64.b64encode(comp).decode("ascii")
    return {
        "shape": [int(d) for d in eff_shape],
        "dtype": norm_dt,
        "encoding": "zlib_b64",
        "data_b64": b64,
        "raw_bytes": len(raw),
        "wire_bytes": len(comp),
    }


def decode_tensor_wire(payload: dict[str, Any], as_torch: bool = False, device: str = "cpu") -> Any:
    """
    Decodes a wire dict produced by `encode_tensor_wire` back into a nested Python
    list (or `torch.Tensor` when `as_torch=True`).
    """
    if not isinstance(payload, dict):
        raise ValueError("Tensor wire payload must be a dict.")
    shape = [int(d) for d in (payload.get("shape") or [])]
    dt = str(payload.get("dtype") or "float32").strip().lower()
    b64 = str(payload.get("data_b64") or "")
    if not b64:
        raise ValueError("Tensor wire payload missing 'data_b64'.")
    comp = base64.b64decode(b64)
    raw = zlib.decompress(comp)

    if dt in ("fp16", "float16", "half"):
        cnt = len(raw) // 2
        flat = list(struct.unpack(f"<{cnt}e", raw[: cnt * 2]))
        torch_dt_name = "float16"
    else:
        cnt = len(raw) // 4
        flat = list(struct.unpack(f"<{cnt}f", raw[: cnt * 4]))
        torch_dt_name = "float32"

    if as_torch:
        import torch

        t = torch.tensor(flat, dtype=torch.float32)
        if shape:
            t = t.reshape(*shape)
        if torch_dt_name == "float16":
            t = t.to(torch.float16)
        return t.to(device=device)

    return _unflatten_list(flat, shape)


# ---------------------------------------------------------------------------
# PyTorch FX Isolated Stage Backend
# ---------------------------------------------------------------------------


def _attach_submodule_to_root(root_mod: Any, target_path: str, submod: Any, nn_mod: Any) -> None:
    parts = [p for p in str(target_path).split(".") if p]
    if not parts:
        return
    cur = root_mod
    for seg in parts[:-1]:
        child = getattr(cur, seg, None)
        if child is None:
            child = nn_mod.Module()
            cur.add_module(seg, child)
        cur = child
    cur.add_module(parts[-1], copy.deepcopy(submod))


def _attach_tensor_attr_to_root(root_mod: Any, target_path: str, attr_val: Any, torch_mod: Any) -> None:
    parts = [p for p in str(target_path).split(".") if p]
    if not parts:
        return
    cur = root_mod
    for seg in parts[:-1]:
        child = getattr(cur, seg, None)
        if child is None:
            child = torch_mod.nn.Module()
            cur.add_module(seg, child)
        cur = child
    leaf = parts[-1]
    if isinstance(attr_val, torch_mod.nn.Parameter):
        cur.register_parameter(leaf, torch_mod.nn.Parameter(attr_val.detach().clone(), requires_grad=False))
    elif isinstance(attr_val, torch_mod.Tensor):
        cur.register_buffer(leaf, attr_val.detach().clone())
    else:
        setattr(cur, leaf, copy.deepcopy(attr_val))


class TorchFXStageBackend:
    """
    Executes a single stage of a `UniversalModelDAG` using a stage-local
    `torch.fx.GraphModule` holding ONLY this stage's `op_node_ids` and ONLY
    this stage's submodules/parameters (never holding weights from other stages).

    Uses `torch.fx.map_arg` for nested `tuple`/`list`/`dict` node arguments and
    emits multi-output tuples when multiple edges (including skip edges) cross a cut.
    """

    def __init__(
        self,
        source_model: Any,
        dag: Any,
        stage_plan: dict[str, Any],
        *,
        example_inputs: Any = None,
        leaf_modules: tuple[type, ...] | list[type] | None = None,
        device: str = "cpu",
        dtype: str = "float32",
    ) -> None:
        try:
            import torch
            import torch.fx as fx
        except ImportError as exc:
            raise RuntimeError("Install PyTorch (torch + torch.fx) to use TorchFXStageBackend.") from exc

        self.torch = torch
        self.fx = fx
        self.device = device
        self.dtype = dtype
        self.model_id = str(getattr(dag, "model_id", "") or stage_plan.get("model_id") or "custom-fx")
        self.stage_idx = int(stage_plan["stage_idx"])
        self.op_node_ids = list(stage_plan.get("op_node_ids") or [])
        self.input_edge_ids = list(stage_plan.get("input_edge_ids") or [])
        self.output_edge_ids = list(stage_plan.get("output_edge_ids") or [])
        self.gpu_backend = "cuda" if str(device).startswith("cuda") else "cpu"
        self.gpu_name = (
            torch.cuda.get_device_name(0)
            if self.gpu_backend == "cuda" and torch.cuda.is_available()
            else f"TorchFX-{self.device}"
        )
        self.vram_mb = (
            int(torch.cuda.get_device_properties(0).total_memory / (1024 * 1024))
            if self.gpu_backend == "cuda" and torch.cuda.is_available()
            else 4096
        )

        # Obtain source fx.GraphModule (preserving leaf_modules / dag.metadata leaf_module_targets)
        dag_meta = getattr(dag, "metadata", None) or {}
        leaf_targets = {str(t) for t in (dag_meta.get("leaf_module_targets") or []) if t}
        leaf_class_names = {str(c) for c in (dag_meta.get("leaf_module_class_names") or []) if c}
        leaf_tuple = tuple(leaf_modules) if leaf_modules else ()

        if isinstance(source_model, fx.GraphModule):
            src_gm = source_model
        else:
            src_gm = None
            if leaf_tuple or leaf_targets or leaf_class_names:
                class _StageLeafTracer(fx.Tracer):
                    def is_leaf_module(self, m: torch.nn.Module, module_qualified_name: str) -> bool:
                        if leaf_tuple and isinstance(m, leaf_tuple):
                            return True
                        if module_qualified_name in leaf_targets:
                            return True
                        if leaf_class_names and (
                            type(m).__name__ in leaf_class_names
                            or f"{type(m).__module__}.{type(m).__qualname__}" in leaf_class_names
                        ):
                            return True
                        return super().is_leaf_module(m, module_qualified_name)

                try:
                    src_gm = fx.GraphModule(source_model, _StageLeafTracer().trace(source_model))
                except Exception:
                    src_gm = None

            if src_gm is None:
                try:
                    src_gm = fx.symbolic_trace(source_model)
                except Exception:
                    if example_inputs is None:
                        raise
                    norm_in = (
                        example_inputs
                        if isinstance(example_inputs, tuple)
                        else (tuple(example_inputs) if isinstance(example_inputs, list) else (example_inputs,))
                    )
                    ep = torch.export.export(source_model, norm_in)
                    try:
                        src_gm = ep.module()
                    except Exception:
                        src_gm = ep.graph_module

        # Index DAG edges
        edges_list = getattr(dag, "edges", [])
        edge_by_id = {e.edge_id: e for e in edges_list}
        op_set = set(self.op_node_ids)

        src_node_map = {str(n.name): n for n in src_gm.graph.nodes}

        # Build isolated root module & stage-local fx.Graph
        isolated_root = torch.nn.Module()
        stage_graph = fx.Graph()
        env: dict[str, fx.Node] = {}

        # 1) Create placeholders for every unique upstream src node feeding this stage's input_edge_ids
        self._input_bindings: list[tuple[str, list[str]]] = []
        src_to_edges: dict[str, list[str]] = {}
        ordered_in_srcs: list[str] = []
        for eid in self.input_edge_ids:
            e = edge_by_id[eid]
            if e.src not in src_to_edges:
                src_to_edges[e.src] = []
                ordered_in_srcs.append(e.src)
            src_to_edges[e.src].append(eid)

        for src_nid in ordered_in_srcs:
            ph_name = f"in_{src_nid}"
            ph_node = stage_graph.placeholder(ph_name)
            env[src_nid] = ph_node
            self._input_bindings.append((ph_name, src_to_edges[src_nid]))

        # Helper to materialize any local get_attr dependency onto isolated_root + stage_graph
        def _ensure_get_attr(orig_attr_node: fx.Node) -> fx.Node:
            aname = str(orig_attr_node.name)
            if aname in env:
                return env[aname]
            target_str = str(orig_attr_node.target)
            attr_val: Any = src_gm
            for seg in target_str.split("."):
                attr_val = getattr(attr_val, seg)
            _attach_tensor_attr_to_root(isolated_root, target_str, attr_val, torch)
            cloned = stage_graph.get_attr(target_str)
            env[aname] = cloned
            return cloned

        def _remap_arg(arg_node: fx.Node) -> fx.Node:
            key = str(arg_node.name)
            if key in env:
                return env[key]
            if str(arg_node.op) == "get_attr":
                return _ensure_get_attr(arg_node)
            raise KeyError(
                f"Stage {self.stage_idx} node references '{key}' which is neither in op_node_ids nor input_edge_ids."
            )

        # 2) Clone ONLY ops in op_node_ids (preserving topological order from src_gm)
        for orig_node in src_gm.graph.nodes:
            nid = str(orig_node.name)
            if nid not in op_set:
                continue
            op = str(orig_node.op)
            if op == "call_module":
                submod = src_gm.get_submodule(str(orig_node.target))
                _attach_submodule_to_root(isolated_root, str(orig_node.target), submod, torch.nn)

            new_args = fx.map_arg(orig_node.args, _remap_arg)
            new_kwargs = fx.map_arg(orig_node.kwargs, _remap_arg)
            new_node = stage_graph.create_node(
                op=op,
                target=orig_node.target,
                args=new_args,
                kwargs=new_kwargs,
                name=nid,
            )
            env[nid] = new_node

        # 3) Emit stage outputs (single node or multi-output tuple when multiple cut/output edges exist)
        out_fx_nodes: list[fx.Node] = []
        for eid in self.output_edge_ids:
            e = edge_by_id[eid]
            if e.src not in env:
                raise RuntimeError(f"Stage {self.stage_idx} output edge '{eid}' source '{e.src}' missing from stage env.")
            out_fx_nodes.append(env[e.src])

        if len(out_fx_nodes) == 1:
            stage_graph.output(out_fx_nodes[0])
        else:
            stage_graph.output(tuple(out_fx_nodes))

        stage_graph.lint()
        self.stage_gm = fx.GraphModule(isolated_root, stage_graph)
        self.stage_gm.to(device=self.device)
        self.stage_gm.eval()

    def forward_dag_stage(self, req: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        torch = self.torch
        inputs_map = dict(req.get("inputs") or {})
        out_dtype = str(req.get("dtype") or self.dtype or "float32")

        ordered_tensors: list[Any] = []
        for ph_name, edge_cands in self._input_bindings:
            wire_val = None
            for eid in edge_cands:
                if eid in inputs_map:
                    wire_val = inputs_map[eid]
                    break
            if wire_val is None and ph_name in inputs_map:
                wire_val = inputs_map[ph_name]
            if wire_val is None:
                raise KeyError(f"Stage {self.stage_idx} missing input for {ph_name} ({edge_cands}).")
            if isinstance(wire_val, torch.Tensor):
                t_in = wire_val.to(device=self.device)
            elif isinstance(wire_val, dict) and wire_val.get("encoding") == "zlib_b64":
                t_in = decode_tensor_wire(wire_val, as_torch=True, device=self.device)
            else:
                t_in = torch.tensor(wire_val, dtype=torch.float32, device=self.device)
            ordered_tensors.append(t_in)

        with torch.no_grad():
            res = self.stage_gm(*ordered_tensors)

        outputs: dict[str, dict[str, Any]] = {}
        if len(self.output_edge_ids) == 1:
            outputs[self.output_edge_ids[0]] = encode_tensor_wire(res, dtype=out_dtype)
        else:
            if not isinstance(res, (tuple, list)) or len(res) != len(self.output_edge_ids):
                raise RuntimeError(
                    f"Stage {self.stage_idx} expected {len(self.output_edge_ids)} outputs, got {type(res).__name__}."
                )
            for eid, tensor_out in zip(self.output_edge_ids, res):
                outputs[eid] = encode_tensor_wire(tensor_out, dtype=out_dtype)

        return {
            "ok": True,
            "request_id": str(req.get("request_id") or ""),
            "stage_idx": self.stage_idx,
            "outputs": outputs,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def clear_request(self, request_id: str) -> None:
        return None


# ---------------------------------------------------------------------------
# Pure-Python DAG Stage Backend (Zero External Dependencies)
# ---------------------------------------------------------------------------


def _elementwise_unary(x: Any, fn: Any) -> Any:
    if isinstance(x, list):
        return [_elementwise_unary(item, fn) for item in x]
    return float(fn(float(x)))


def _broadcast_binary(a: Any, b: Any, fn: Any) -> Any:
    if isinstance(a, list) and isinstance(b, list):
        if len(a) == len(b):
            return [_broadcast_binary(x, y, fn) for x, y in zip(a, b)]
        if len(b) == 1:
            return [_broadcast_binary(x, b[0], fn) for x in a]
        if len(a) == 1:
            return [_broadcast_binary(a[0], y, fn) for y in b]
        raise ValueError(f"Incompatible broadcast lengths {len(a)} vs {len(b)}")
    if isinstance(a, list) and not isinstance(b, list):
        return [_broadcast_binary(x, b, fn) for x in a]
    if not isinstance(a, list) and isinstance(b, list):
        return [_broadcast_binary(a, y, fn) for y in b]
    return float(fn(float(a), float(b)))


def _concat_nd(tensors: list[Any], axis: int = 1) -> Any:
    if not tensors:
        raise ValueError("concat requires at least 1 input tensor.")
    shape0, _ = _infer_shape_and_flatten(tensors[0])
    ndim = len(shape0)
    if ndim == 0:
        return [float(t) for t in tensors]
    eff_axis = axis if axis >= 0 else ndim + axis
    if eff_axis < 0 or eff_axis >= ndim:
        eff_axis = min(max(0, eff_axis), ndim - 1)

    def _cat_rec(items: list[Any], depth: int) -> Any:
        if depth == eff_axis:
            merged: list[Any] = []
            for it in items:
                merged.extend(it)
            return merged
        n = len(items[0])
        return [_cat_rec([it[i] for it in items], depth + 1) for i in range(n)]

    return _cat_rec(tensors, 0)


def _linear_nd(x: Any, weight: list[list[float]] | None, bias: list[float] | None, out_features: int | None = None) -> Any:
    """Applies linear projection y = x @ W^T + b over the last dimension of an N-D nested list."""
    shape, _ = _infer_shape_and_flatten(x)
    if not shape:
        x_vec = [float(x)]
        in_f = 1
        w = weight or [[1.0] for _ in range(out_features or 1)]
        b = bias or [0.0] * len(w)
        return [sum(x_vec[j] * float(row[j]) for j in range(in_f)) + float(b[i]) for i, row in enumerate(w)]

    in_f = shape[-1]
    if weight is None:
        of = int(out_features or in_f)
        weight = [
            [1.0 / math.sqrt(max(1, in_f)) if (i % max(1, in_f)) == (j % max(1, in_f)) else 0.05 * (((i + j) % 5) - 2) for j in range(in_f)]
            for i in range(of)
        ]
    of = len(weight)
    b = [float(v) for v in bias] if bias is not None else [0.0] * of

    def _proj_rec(cur: Any, depth: int) -> Any:
        if depth == len(shape) - 1:
            return [
                sum(float(cur[j]) * float(weight[i][j]) for j in range(min(in_f, len(weight[i])))) + b[i]
                for i in range(of)
            ]
        return [_proj_rec(sub, depth + 1) for sub in cur]

    return _proj_rec(x, 0)


def _conv2d_4d(
    x: Any,
    weight: list[list[list[list[float]]]] | None,
    bias: list[float] | None = None,
    stride: int = 1,
    padding: int = 0,
    out_channels: int | None = None,
) -> Any:
    """Pure-Python 2D convolution over [B, C_in, H, W] with weights [C_out, C_in, kH, kW]."""
    shape, _ = _infer_shape_and_flatten(x)
    if len(shape) != 4:
        raise ValueError(f"conv2d expects 4D [B, C, H, W] tensor, got shape {shape}")
    bsz, c_in, h_in, w_in = shape
    if weight is None:
        c_out = int(out_channels or c_in)
        weight = [
            [[[1.0 if ci == (co % c_in) else 0.0]] for ci in range(c_in)]
            for co in range(c_out)
        ]
    c_out = len(weight)
    k_h = len(weight[0][0]) if weight and weight[0] else 1
    k_w = len(weight[0][0][0]) if weight and weight[0] and weight[0][0] else 1
    st = max(1, int(stride))
    pad = max(0, int(padding))
    b_vec = [float(v) for v in bias] if bias is not None else [0.0] * c_out
    h_out = (h_in + 2 * pad - k_h) // st + 1
    w_out = (w_in + 2 * pad - k_w) // st + 1

    out: list[Any] = []
    for bi in range(bsz):
        img = x[bi]
        b_out: list[Any] = []
        for co in range(c_out):
            w_co = weight[co]
            b_val = b_vec[co] if co < len(b_vec) else 0.0
            ch_grid: list[list[float]] = []
            for oh in range(h_out):
                row: list[float] = []
                in_y0 = oh * st - pad
                for ow in range(w_out):
                    in_x0 = ow * st - pad
                    acc = b_val
                    for ci in range(c_in):
                        plane = img[ci]
                        w_ci = w_co[ci]
                        for kh in range(k_h):
                            iy = in_y0 + kh
                            if iy < 0 or iy >= h_in:
                                continue
                            p_row = plane[iy]
                            w_row = w_ci[kh]
                            for kw in range(k_w):
                                ix = in_x0 + kw
                                if 0 <= ix < w_in:
                                    acc += float(p_row[ix]) * float(w_row[kw])
                    row.append(acc)
                ch_grid.append(row)
            b_out.append(ch_grid)
        out.append(b_out)
    return out


def _layernorm_nd(x: Any, weight: list[float] | None = None, bias: list[float] | None = None, eps: float = 1e-5) -> Any:
    shape, _ = _infer_shape_and_flatten(x)
    if not shape:
        return 0.0
    dim = max(1, shape[-1])

    def _ln_rec(cur: Any, depth: int) -> Any:
        if depth == len(shape) - 1:
            vals = [float(v) for v in cur]
            mean = sum(vals) / float(len(vals))
            var = sum((v - mean) ** 2 for v in vals) / float(len(vals))
            inv_std = 1.0 / math.sqrt(var + float(eps))
            res: list[float] = []
            for i, v in enumerate(vals):
                n = (v - mean) * inv_std
                if weight is not None and i < len(weight):
                    n *= float(weight[i])
                if bias is not None and i < len(bias):
                    n += float(bias[i])
                res.append(n)
            return res
        return [_ln_rec(sub, depth + 1) for sub in cur]

    return _ln_rec(x, 0)


def _execute_pure_python_node(node: Any, arg_tensors: list[Any]) -> Any:
    op = str(getattr(node, "op_name", "identity")).strip().lower()
    meta = dict(getattr(node, "metadata", {}) or {})

    if op in ("identity", "residual_identity"):
        return copy.deepcopy(arg_tensors[0])
    if op == "relu":
        return _elementwise_unary(arg_tensors[0], lambda v: v if v > 0.0 else 0.0)
    if op == "silu":
        return _elementwise_unary(arg_tensors[0], lambda v: v / (1.0 + math.exp(-max(-60.0, min(60.0, v)))))
    if op == "gelu":
        inv_sqrt2 = 1.0 / math.sqrt(2.0)
        return _elementwise_unary(arg_tensors[0], lambda v: 0.5 * v * (1.0 + math.erf(v * inv_sqrt2)))
    if op == "scale":
        sc = float(meta.get("scale", 1.0))
        return _elementwise_unary(arg_tensors[0], lambda v: v * sc)
    if op == "add":
        acc = arg_tensors[0]
        for other in arg_tensors[1:]:
            acc = _broadcast_binary(acc, other, lambda a, b: a + b)
        return acc
    if op == "mul":
        acc = arg_tensors[0]
        for other in arg_tensors[1:]:
            acc = _broadcast_binary(acc, other, lambda a, b: a * b)
        return acc
    if op == "concat":
        axis = int(meta.get("axis") if meta.get("axis") is not None else (meta.get("dim") if meta.get("dim") is not None else 1))
        return _concat_nd(arg_tensors, axis=axis)
    if op == "linear":
        w = meta.get("weights") if meta.get("weights") is not None else meta.get("weight")
        b = meta.get("bias")
        out_f = meta.get("out_features")
        if not out_f and meta.get("shape"):
            out_f = meta["shape"][-1]
        return _linear_nd(arg_tensors[0], w, b, out_features=out_f)
    if op in ("conv2d_1x1", "conv_block", "conv2d"):
        w = meta.get("weights") if meta.get("weights") is not None else meta.get("weight")
        b = meta.get("bias")
        stride = int(meta.get("stride") or 1)
        padding = int(meta.get("padding") or 0)
        out_c = meta.get("out_channels")
        if not out_c and isinstance(meta.get("shape"), list) and len(meta["shape"]) >= 2:
            out_c = meta["shape"][1]
        return _conv2d_4d(arg_tensors[0], w, b, stride=stride, padding=padding, out_channels=out_c)
    if op == "norm":
        w = meta.get("weight") or meta.get("weights")
        b = meta.get("bias")
        eps = float(meta.get("eps") or 1e-5)
        return _layernorm_nd(arg_tensors[0], w, b, eps=eps)

    raise ValueError(f"Unsupported PurePythonDAGStageBackend op_name '{op}' on node '{getattr(node, 'node_id', '')}'.")


class PurePythonDAGStageBackend:
    """
    Pure-Python/stdlib implementation executing the exact same `DAGPartitionPlan`
    stage contract as `TorchFXStageBackend` so `.venv` (no PyTorch) can execute
    arbitrary multi-stage branching DAGs and ONNX descriptors end-to-end.
    """

    def __init__(
        self,
        dag: Any,
        stage_plan: dict[str, Any],
        *,
        gpu_backend: str = "cpu",
        gpu_name: str = "PurePython-DAG-Stage",
        vram_mb: int = 4096,
    ) -> None:
        self.dag = dag
        self.model_id = str(getattr(dag, "model_id", "") or stage_plan.get("model_id") or "custom-dag")
        self.stage_idx = int(stage_plan["stage_idx"])
        self.total_stages = int(stage_plan.get("total_stages") or 1)
        self.op_node_ids = list(stage_plan.get("op_node_ids") or [])
        self.input_edge_ids = list(stage_plan.get("input_edge_ids") or [])
        self.output_edge_ids = list(stage_plan.get("output_edge_ids") or [])
        self.gpu_backend = gpu_backend
        self.gpu_name = gpu_name
        self.vram_mb = int(vram_mb)

        self.node_map = {n.node_id: n for n in getattr(dag, "nodes", [])}
        self.edge_by_id = {e.edge_id: e for e in getattr(dag, "edges", [])}
        # Ordered incoming edges per node_id
        self.incoming_by_dst: dict[str, list[Any]] = {}
        for e in getattr(dag, "edges", []):
            self.incoming_by_dst.setdefault(e.dst, []).append(e)
        for dst, elist in self.incoming_by_dst.items():
            elist.sort(key=lambda edge: (int(edge.arg_index), edge.edge_id))

    def capabilities(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "model_id": self.model_id,
            "stage_idx": self.stage_idx,
            "total_stages": self.total_stages,
            "op_node_ids": list(self.op_node_ids),
            "input_edge_ids": list(self.input_edge_ids),
            "output_edge_ids": list(self.output_edge_ids),
            "gpu_backend": self.gpu_backend,
            "gpu_name": self.gpu_name,
            "vram_mb": self.vram_mb,
        }

    def forward_dag_stage(self, req: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        inputs_map = dict(req.get("inputs") or {})
        out_dtype = str(req.get("dtype") or "float32")

        # Decode incoming stage boundary edges into node_values[src_node_id] and edge_cache[edge_id]
        edge_cache: dict[str, Any] = {}
        node_values: dict[str, Any] = {}
        for eid in self.input_edge_ids:
            if eid not in inputs_map:
                raise KeyError(f"PurePythonDAGStageBackend stage {self.stage_idx} missing input edge '{eid}'.")
            raw_v = inputs_map[eid]
            val = decode_tensor_wire(raw_v, as_torch=False) if isinstance(raw_v, dict) and raw_v.get("encoding") == "zlib_b64" else raw_v
            edge_cache[eid] = val
            if eid in self.edge_by_id:
                node_values[self.edge_by_id[eid].src] = val

        # Execute local op_node_ids in topological order
        for nid in self.op_node_ids:
            node = self.node_map[nid]
            in_edges = self.incoming_by_dst.get(nid, [])
            arg_vals: list[Any] = []
            for e in in_edges:
                if e.edge_id in edge_cache:
                    arg_vals.append(edge_cache[e.edge_id])
                elif e.src in node_values:
                    arg_vals.append(node_values[e.src])
                else:
                    raise KeyError(
                        f"Stage {self.stage_idx} node '{nid}' missing upstream tensor '{e.src}' (edge '{e.edge_id}')."
                    )
            node_values[nid] = _execute_pure_python_node(node, arg_vals)

        # Encode outgoing cut/output edges
        outputs: dict[str, dict[str, Any]] = {}
        for eid in self.output_edge_ids:
            e = self.edge_by_id[eid]
            if e.src not in node_values:
                raise RuntimeError(f"Stage {self.stage_idx} output edge '{eid}' source '{e.src}' not computed.")
            outputs[eid] = encode_tensor_wire(node_values[e.src], dtype=out_dtype)

        return {
            "ok": True,
            "request_id": str(req.get("request_id") or ""),
            "stage_idx": self.stage_idx,
            "outputs": outputs,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def clear_request(self, request_id: str) -> None:
        return None


def execute_dag_single_process(
    dag: Any,
    inputs: dict[str, Any],
    *,
    dtype: str = "float32",
) -> dict[str, Any]:
    """
    Reference single-process execution of a `UniversalModelDAG` via `PurePythonDAGStageBackend`
    (all compute nodes in stage 0) for verifying distributed multi-stage numerical equivalence.
    """
    topo = dag.validate_acyclic()
    node_map = {n.node_id: n for n in dag.nodes}
    compute_ops = [nid for nid in topo if node_map[nid].op_type not in ("input", "output")]
    in_edges = [e.edge_id for e in dag.edges if node_map[e.src].op_type == "input"]
    out_edges = [e.edge_id for e in dag.edges if node_map[e.dst].op_type == "output"]
    if not out_edges and compute_ops:
        tail_nid = compute_ops[-1]
        out_edges = [e.edge_id for e in dag.edges if e.src == tail_nid]

    stage0_plan = {
        "stage_idx": 0,
        "total_stages": 1,
        "op_node_ids": compute_ops,
        "input_edge_ids": in_edges,
        "output_edge_ids": out_edges,
    }
    backend = PurePythonDAGStageBackend(dag, stage0_plan)

    encoded_in: dict[str, dict[str, Any]] = {}
    for e in dag.edges:
        src_n = node_map[e.src]
        if src_n.op_type == "input":
            raw_v = None
            for k in (e.edge_id, src_n.target, src_n.node_id):
                if k and k in inputs:
                    raw_v = inputs[k]
                    break
            if raw_v is None and len(dag.input_names) == 1 and len(inputs) == 1:
                raw_v = next(iter(inputs.values()))
            if raw_v is None:
                raise KeyError(f"Missing input for '{src_n.target or src_n.node_id}'.")
            encoded_in[e.edge_id] = (
                raw_v
                if isinstance(raw_v, dict) and raw_v.get("encoding") == "zlib_b64"
                else encode_tensor_wire(raw_v, shape=e.shape or None, dtype=dtype)
            )

    res = backend.forward_dag_stage({"request_id": "single-process-ref", "inputs": encoded_in, "dtype": dtype})
    out_sink_edges = [e for e in dag.edges if node_map[e.dst].op_type == "output"]
    named_outputs: dict[str, Any] = {}
    if out_sink_edges:
        for idx, e in enumerate(out_sink_edges):
            out_key = dag.output_names[idx] if idx < len(dag.output_names) else e.edge_id
            named_outputs[out_key] = decode_tensor_wire(res["outputs"][e.edge_id], as_torch=False)
    else:
        for eid, w in res["outputs"].items():
            named_outputs[eid] = decode_tensor_wire(w, as_torch=False)
    return named_outputs


# ---------------------------------------------------------------------------
# Distributed DAG Stage Worker WebSocket Loop
# ---------------------------------------------------------------------------


def _build_ws_url(coordinator_url: str, params: dict[str, str]) -> str:
    clean = coordinator_url.strip().rstrip("/")
    if clean.startswith("https://"):
        ws_base = "wss://" + clean[len("https://") :]
    elif clean.startswith("http://"):
        ws_base = "ws://" + clean[len("http://") :]
    elif clean.startswith(("ws://", "wss://")):
        ws_base = clean
    else:
        ws_base = "wss://" + clean
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v != ""})
    return f"{ws_base}/ws/wan-rpc-tunnel?{q}"


async def run_dag_stage_worker(
    coordinator_url: str,
    backend: TorchFXStageBackend | PurePythonDAGStageBackend,
    owner_wallet: str,
    *,
    node_id: str | None = None,
    name: str = "",
    invite_token: str = "",
    enroll_token: str = "",
    room_code: str = "",
    tor_socks5: str = "",
    heartbeat_sec: float = 10.0,
    max_duration_sec: float = 0.0,
) -> None:
    """
    Connects to OnionMint Coordinator `/ws/wan-rpc-tunnel?client=dag_stage`,
    advertises `dag_stage` capability metadata (`model_id`, `stage_idx`,
    `total_stages`, `op_node_ids`, `input_edge_ids`, `output_edge_ids`),
    and executes incoming `dag_stage_forward` and `pipeline_stage_clear` frames.
    """
    host_slug = "".join(c for c in socket.gethostname().lower() if c.isalnum() or c == "-")[:20] or "node"
    eff_node_id = node_id or f"dag-s{backend.stage_idx}-{host_slug}"
    eff_name = name or f"DAG Stage {backend.stage_idx} ({backend.gpu_name})"
    total_ram_mb, free_ram_mb, disk_free_mb = probe_memory_and_disk()
    comp_info = detect_compute_backend()
    if isinstance(comp_info, dict):
        comp_backend = str(comp_info.get("backend") or "cpu")
        comp_gflops = 1200.0 if comp_backend in ("cuda", "metal", "mlx") else (600.0 if comp_backend == "vulkan" else 180.0)
        mem_bw = 250.0 if comp_backend in ("cuda", "metal", "mlx") else 40.0
    elif isinstance(comp_info, (tuple, list)) and len(comp_info) >= 3:
        comp_backend, comp_gflops, mem_bw = comp_info[0], float(comp_info[1]), float(comp_info[2])
    else:
        comp_backend, comp_gflops, mem_bw = "cpu", 180.0, 40.0
    dev_type = detect_device_type()
    on_ac = probe_ac_power()

    caps = (
        backend.capabilities()
        if hasattr(backend, "capabilities")
        else {
            "enabled": True,
            "model_id": backend.model_id,
            "stage_idx": backend.stage_idx,
            "total_stages": getattr(backend, "total_stages", 1),
            "op_node_ids": list(backend.op_node_ids),
            "input_edge_ids": list(backend.input_edge_ids),
            "output_edge_ids": list(backend.output_edge_ids),
            "gpu_backend": backend.gpu_backend,
            "gpu_name": backend.gpu_name,
            "vram_mb": backend.vram_mb,
        }
    )

    ws_params = {
        "client": "dag_stage",
        "invite": invite_token.strip(),
        "enroll_token": enroll_token.strip(),
        "room_code": room_code.strip(),
    }
    ws_url = _build_ws_url(coordinator_url, ws_params)
    onion_mode = is_onion_url(coordinator_url) or bool(tor_socks5.strip())
    socks_proxy = resolve_tor_socks5_proxy(tor_socks5) if onion_mode else None

    t_start = time.monotonic()
    attempt = 0

    while True:
        if max_duration_sec > 0 and (time.monotonic() - t_start) >= max_duration_sec:
            return
        tor_sock: socket.socket | None = None
        try:
            connect_kwargs: dict[str, Any] = {
                "ping_interval": 20.0,
                "ping_timeout": 20.0,
                "max_size": 32 * 1024 * 1024,
            }
            if onion_mode and socks_proxy is not None:
                parsed = urllib.parse.urlparse(ws_url)
                t_host = parsed.hostname or ""
                t_port = int(parsed.port or (443 if parsed.scheme == "wss" else 80))
                tor_sock = open_socks5_tcp_socket(socks_proxy[0], socks_proxy[1], t_host, t_port)
                connect_kwargs["sock"] = tor_sock
                if parsed.scheme == "wss":
                    connect_kwargs["ssl"] = ssl.create_default_context()

            async with websockets.connect(ws_url, **connect_kwargs) as ws:
                attempt = 0
                send_lock = asyncio.Lock()
                compute_lock = asyncio.Lock()
                pending_tasks: set[asyncio.Task[Any]] = set()

                async def _send(obj: dict[str, Any]) -> None:
                    async with send_lock:
                        await ws.send(json.dumps(obj))

                hello_payload: dict[str, Any] = {
                    "type": "hello",
                    "node_id": eff_node_id,
                    "owner_wallet": owner_wallet,
                    "name": eff_name,
                    "device_type": dev_type,
                    "total_ram_mb": total_ram_mb,
                    "free_ram_mb": free_ram_mb,
                    "disk_free_mb": disk_free_mb,
                    "compute_gflops": comp_gflops,
                    "mem_bw_gbps": mem_bw,
                    "on_ac_power": on_ac,
                    "rpc_alive": True,
                    "dag_stage": caps,
                }
                if room_code.strip():
                    hello_payload["room_code"] = room_code.strip()
                await _send(hello_payload)

                async def _heartbeat_loop() -> None:
                    while True:
                        await asyncio.sleep(max(2.0, heartbeat_sec))
                        await _send({
                            "type": "heartbeat",
                            "node_id": eff_node_id,
                            "owner_wallet": owner_wallet,
                            "free_ram_mb": free_ram_mb,
                            "on_ac_power": on_ac,
                            "rpc_alive": True,
                            "dag_stage": caps,
                        })

                async def _run_dag_task(dag_msg: dict[str, Any]) -> None:
                    step_id = str(dag_msg.get("step_id") or "")
                    t0 = time.perf_counter()
                    try:
                        async with compute_lock:
                            res = await asyncio.to_thread(backend.forward_dag_stage, dag_msg)
                        res["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                        res["type"] = "dag_stage_result"
                        res["step_id"] = step_id
                        await _send(res)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        try:
                            await _send({
                                "type": "dag_stage_result",
                                "step_id": step_id,
                                "ok": False,
                                "error": f"{type(exc).__name__}: {exc}",
                            })
                        except Exception:
                            pass

                hb_task = asyncio.create_task(_heartbeat_loop())
                try:
                    async for raw_msg in ws:
                        if isinstance(raw_msg, bytes):
                            continue
                        msg = json.loads(raw_msg)
                        mtype = str(msg.get("type") or "")
                        if mtype == "dag_stage_forward":
                            dt = asyncio.create_task(_run_dag_task(msg))
                            pending_tasks.add(dt)
                            dt.add_done_callback(pending_tasks.discard)
                        elif mtype == "pipeline_stage_clear":
                            rid = str(msg.get("request_id") or "")
                            if rid and hasattr(backend, "clear_request"):
                                backend.clear_request(rid)
                            gc.collect()
                finally:
                    hb_task.cancel()
                    for dt in list(pending_tasks):
                        dt.cancel()
                    try:
                        await hb_task
                    except BaseException:
                        pass
                    if pending_tasks:
                        await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                    if tor_sock is not None:
                        try:
                            tor_sock.close()
                        except OSError:
                            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt += 1
            if max_duration_sec > 0 and (time.monotonic() - t_start) >= max_duration_sec:
                return
            delay = compute_reconnect_backoff(attempt)
            print(f"[OnionMint DAG Stage] Reconnecting in {delay:.1f}s ({type(exc).__name__}: {exc})", flush=True)
            await asyncio.sleep(delay)


def main() -> None:
    parser = argparse.ArgumentParser(description="OnionMint Universal DAG Stage Worker")
    parser.add_argument("--url", default="https://onionmint.com", help="Coordinator URL (https:// or .onion)")
    parser.add_argument("--wallet", required=True, help="Your 16-digit OnionMint Account Key")
    parser.add_argument("--dag-plan-json", required=True, help="Path to JSON file containing {dag, plan}")
    parser.add_argument("--stage-idx", type=int, required=True, help="Assigned DAG stage index (0-based)")
    parser.add_argument("--name", default="", help="Friendly worker name")
    parser.add_argument("--invite", default="", help="Optional private cluster invite token")
    parser.add_argument("--enroll-token", default="", help="Optional enrollment token")
    parser.add_argument("--room-code", default="", help="Optional 6-word Private Friend Room invite code")
    parser.add_argument("--tor-socks5", default="", help="Optional Tor SOCKS5 proxy for .onion URL")
    args = parser.parse_args()

    from onionmint.coordinator.graph_splitter import UniversalModelDAG

    spec = json.loads(Path(args.dag_plan_json).read_text(encoding="utf-8"))
    dag = UniversalModelDAG.from_dict(spec["dag"])
    plan = dict(spec["plan"])
    stage_plan = next(
        (st for st in (plan.get("stages") or []) if int(st["stage_idx"]) == int(args.stage_idx)),
        None,
    )
    if stage_plan is None:
        raise SystemExit(f"Stage {args.stage_idx} not found in plan.")

    backend = PurePythonDAGStageBackend(
        dag=dag,
        stage_plan={**stage_plan, "total_stages": len(plan.get("stages") or [])},
    )
    try:
        asyncio.run(
            run_dag_stage_worker(
                coordinator_url=args.url,
                backend=backend,
                owner_wallet=args.wallet,
                name=args.name,
                invite_token=args.invite,
                enroll_token=args.enroll_token,
                room_code=args.room_code,
                tor_socks5=args.tor_socks5,
            )
        )
    except KeyboardInterrupt:
        print("\n[OnionMint DAG Stage] Stopped cleanly.", flush=True)


if __name__ == "__main__":
    main()
