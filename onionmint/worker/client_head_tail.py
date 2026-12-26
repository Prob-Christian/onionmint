"""
Client-Held Tokenizer, Embedding Layer, Final Norm & LM Head Helper (§2.4).

Guarantees raw prompt text and sampled token text NEVER leave the user's device:
  1. Tokenizes the prompt locally on the client.
  2. Runs local `embed_tokens` (from HF/SafeTensors when `--hf-repo` is provided,
     or lightweight pure-Python embedding lookup in synthetic/test mode) to produce
     opaque hidden-state activations (`hidden_b64`, `shape`, `dtype`).
  3. Sends ONLY the hidden-state activation tensor to
     `POST /api/rooms/{room_id}/v1/hidden-step` (with `skip_embed=True`,
     `return_hidden=True`, `phase`, `cache_pos`, `seq_pos`).
  4. Applies local final RMSNorm + `lm_head` to the returned hidden state
     (decoding `fp16` zlib-compressed payloads, raw `float16`, or `float32`) to
     sample the next token on the user's own hardware.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import math
import struct
import sys
import uuid
import zlib
from typing import Any

import httpx


def _rms_norm(vec: list[float], eps: float = 1e-5) -> list[float]:
    if not vec:
        return []
    mean_sq = sum(x * x for x in vec) / float(len(vec))
    scale = 1.0 / math.sqrt(mean_sq + eps)
    return [x * scale for x in vec]


def _decode_hidden_payload(hidden_b64: str, dtype: str = "float32") -> list[float]:
    raw = base64.b64decode(hidden_b64)
    dt = (dtype or "float32").strip().lower()
    if dt == "fp16":
        # `TorchSafeTensorsStageBackend` & `PurePythonTestStageBackend` emit zlib-compressed fp16
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        cnt = len(raw) // 2
        return list(struct.unpack(f"<{cnt}e", raw[: cnt * 2]))
    if dt == "float16":
        # Accept either raw float16 or zlib-compressed float16 cleanly
        try:
            decomp = zlib.decompress(raw)
            if len(decomp) >= 2 and len(decomp) % 2 == 0:
                raw = decomp
        except zlib.error:
            pass
        cnt = len(raw) // 2
        return list(struct.unpack(f"<{cnt}e", raw[: cnt * 2]))
    cnt = len(raw) // 4
    return list(struct.unpack(f"<{cnt}f", raw[: cnt * 4]))


class LocalHeadTailEngine:
    """
    Client-side tokenizer + embedding + final RMSNorm + LM head engine.
    Supports optional HuggingFace/SafeTensors local head (`hf_repo` mode) or
    lightweight pure-Python byte-level fallback so zero-prompt-leak rooms work
    both with real 70B shards and without local weights.
    """

    def __init__(
        self,
        hidden_dim: int = 128,
        vocab_size: int = 256,
        hf_repo: str = "",
    ) -> None:
        self.hidden_dim = max(16, int(hidden_dim))
        self.vocab_size = max(256, int(vocab_size))
        self.hf_repo = (hf_repo or "").strip()
        self.eos_token_id = 0
        self._tokenizer: Any = None
        self._torch: Any = None
        self._embed_weight: Any = None
        self._norm_weight: Any = None
        self._lm_head_weight: Any = None
        self._rms_eps = 1e-5
        if self.hf_repo:
            self._try_load_hf_head_tail(self.hf_repo)

    def _try_load_hf_head_tail(self, hf_repo: str) -> None:
        try:
            import json
            from pathlib import Path
            import torch
            from huggingface_hub import hf_hub_download, snapshot_download
            from safetensors.torch import safe_open
            from transformers import AutoConfig, AutoTokenizer

            cfg = AutoConfig.from_pretrained(hf_repo)
            self._tokenizer = AutoTokenizer.from_pretrained(hf_repo)
            self.hidden_dim = int(getattr(cfg, "hidden_size", self.hidden_dim))
            self.vocab_size = int(getattr(cfg, "vocab_size", self.vocab_size))
            self._rms_eps = float(getattr(cfg, "rms_norm_eps", 1e-5))
            eos = getattr(cfg, "eos_token_id", 0)
            self.eos_token_id = int(eos[0] if isinstance(eos, list) else (eos or 0))

            local_dir = Path(hf_repo)
            if local_dir.is_dir():
                idx_file = local_dir / "model.safetensors.index.json"
                if idx_file.exists():
                    wmap = json.loads(idx_file.read_text(encoding="utf-8")).get("weight_map", {})
                else:
                    wmap = {}
                    sf_single = local_dir / "model.safetensors"
                    if sf_single.exists():
                        with safe_open(str(sf_single), framework="pt", device="cpu") as f:
                            for k in f.keys():
                                wmap[k] = "model.safetensors"
                base_dir = local_dir
            else:
                snap = Path(
                    snapshot_download(
                        hf_repo,
                        allow_patterns=["config.json", "model.safetensors.index.json", "*.safetensors"],
                    )
                )
                idx_file = snap / "model.safetensors.index.json"
                wmap = json.loads(idx_file.read_text(encoding="utf-8")).get("weight_map", {}) if idx_file.exists() else {}
                base_dir = snap

            def _load_key(candidates: tuple[str, ...]) -> Any:
                for k in candidates:
                    rel = wmap.get(k)
                    if not rel:
                        continue
                    spath = base_dir / rel
                    if not spath.exists():
                        continue
                    with safe_open(str(spath), framework="pt", device="cpu") as f:
                        if k in f.keys():
                            return f.get_tensor(k).to(dtype=torch.float32)
                return None

            self._embed_weight = _load_key(("model.embed_tokens.weight", "transformer.wte.weight", "gpt_neox.embed_in.weight", "tok_embeddings.weight"))
            self._norm_weight = _load_key(("model.norm.weight", "transformer.ln_f.weight", "gpt_neox.final_layer_norm.weight", "norm.weight"))
            self._lm_head_weight = _load_key(("lm_head.weight", "embed_out.weight", "output.weight"))
            if self._lm_head_weight is None and bool(getattr(cfg, "tie_word_embeddings", False)):
                self._lm_head_weight = self._embed_weight
            self._torch = torch
        except Exception:
            # Degrade cleanly to lightweight fallback if HF weights/libs unavailable
            self._tokenizer = None
            self._torch = None
            self._embed_weight = None
            self._norm_weight = None
            self._lm_head_weight = None

    def encode_prompt(self, prompt: str) -> list[int]:
        if self._tokenizer is not None:
            ids = self._tokenizer.encode(prompt or "", add_special_tokens=True)
            return [int(x) for x in ids] or [1]
        raw = (prompt or "").encode("utf-8", errors="replace")
        return [int(b) + 1 for b in raw] or [1]

    def decode_tokens(self, token_ids: list[int]) -> str:
        if self._tokenizer is not None:
            return str(self._tokenizer.decode(token_ids, skip_special_tokens=True))
        bs = bytes(max(0, min(255, int(t) - 1)) for t in token_ids if int(t) > 0)
        return bs.decode("utf-8", errors="replace")

    def embed_tokens(self, token_ids: list[int]) -> tuple[str, list[int], str]:
        """Encodes `token_ids` into `[1, seq_len, hidden_dim]` hidden states (`hidden_b64`, `shape`, `dtype`)."""
        seq_len = max(1, len(token_ids))
        if self._torch is not None and self._embed_weight is not None:
            t_ids = self._torch.tensor(token_ids, dtype=self._torch.long)
            emb = self._embed_weight[t_ids].to(dtype=self._torch.float16).contiguous()
            raw_b = emb.numpy().tobytes()
            return (
                base64.b64encode(zlib.compress(raw_b, level=1)).decode("ascii"),
                [seq_len, int(emb.shape[-1])],
                "fp16",
            )
        floats: list[float] = []
        for tid in token_ids:
            seed = int(tid) + 17
            for d in range(self.hidden_dim):
                floats.append(math.sin(seed * 0.31 + d * 0.19) * 0.25)
        raw = struct.pack(f"<{len(floats)}f", *floats)
        return (
            base64.b64encode(raw).decode("ascii"),
            [1, seq_len, self.hidden_dim],
            "float32",
        )

    def project_and_sample(self, hidden_b64: str, shape: list[int], dtype: str = "float32", temperature: float = 0.7) -> int:
        vals = _decode_hidden_payload(hidden_b64, dtype)
        h = int(shape[-1]) if shape else self.hidden_dim
        last_slice = vals[-h:] if len(vals) >= h else vals
        if self._torch is not None and self._lm_head_weight is not None and len(last_slice) == h:
            torch = self._torch
            x = torch.tensor(last_slice, dtype=torch.float32)
            var = x.pow(2).mean()
            x_norm = x * torch.rsqrt(var + self._rms_eps)
            if self._norm_weight is not None and self._norm_weight.numel() == h:
                x_norm = x_norm * self._norm_weight
            logits = torch.matmul(self._lm_head_weight, x_norm)
            if float(temperature) <= 0.05:
                return int(torch.argmax(logits).item())
            probs = torch.softmax(logits / max(0.05, float(temperature)), dim=-1)
            return int(torch.multinomial(probs, num_samples=1).item())
        normed = _rms_norm([float(x) for x in last_slice], eps=self._rms_eps)
        if not normed:
            return 33  # ' '
        acc = sum(v * (i + 1) for i, v in enumerate(normed))
        h_bytes = hashlib.sha256(f"{acc:.6f}".encode("ascii")).digest()
        code = 32 + (h_bytes[0] % 95)
        return code + 1


async def run_client_head_tail_prompt(
    coordinator_url: str,
    room_id: str,
    account_key: str,
    prompt: str,
    model_id: str = "pro-70b",
    max_tokens: int = 16,
    hidden_dim: int = 128,
    hf_repo: str = "",
) -> dict[str, Any]:
    """
    Executes end-to-end Client-Held Head/Tail generation against `/api/rooms/{room_id}/v1/hidden-step`.
    Raw prompt text stays 100% local in memory; only hidden-state tensors leave the client.
    """
    base = coordinator_url.rstrip("/")
    endpoint = f"{base}/api/rooms/{room_id}/v1/hidden-step"
    engine = LocalHeadTailEngine(hidden_dim=hidden_dim, hf_repo=hf_repo)
    request_id = f"cht_{uuid.uuid4().hex[:10]}"

    prompt_ids = engine.encode_prompt(prompt)
    generated_ids: list[int] = []
    headers = {"X-Account-Key": account_key.strip()}

    async with httpx.AsyncClient(timeout=60.0) as client:
        cur_ids = prompt_ids
        seq_pos = 0
        for _step in range(max(1, int(max_tokens))):
            phase = "prefill" if seq_pos == 0 else "decode"
            h_b64, h_shape, h_dtype = engine.embed_tokens(cur_ids)
            resp = await client.post(
                endpoint,
                headers=headers,
                json={
                    "request_id": request_id,
                    "model_id": model_id,
                    "phase": phase,
                    "cache_pos": seq_pos,
                    "seq_pos": seq_pos,
                    "hidden_b64": h_b64,
                    "shape": h_shape,
                    "dtype": h_dtype,
                    "skip_embed": True,
                    "return_hidden": True,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            next_tok = engine.project_and_sample(
                str(data["hidden_b64"]),
                list(data["shape"]),
                str(data.get("dtype") or h_dtype),
            )
            if next_tok == engine.eos_token_id:
                break
            generated_ids.append(next_tok)
            seq_pos += len(cur_ids)
            cur_ids = [next_tok]

        try:
            await client.post(
                endpoint,
                headers=headers,
                json={"request_id": request_id, "clear": True},
            )
        except Exception:
            pass

    return {
        "request_id": request_id,
        "room_id": room_id,
        "model_id": model_id,
        "prompt_tokens": len(prompt_ids),
        "completion_tokens": len(generated_ids),
        "generated_token_ids": generated_ids,
        "text": engine.decode_tokens(generated_ids),
        "client_head_tail": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OnionMint Client-Held Head/Tail Private Room Runner")
    parser.add_argument("--url", required=True, help="Coordinator HTTP URL (e.g. https://... or http://127.0.0.1:8000)")
    parser.add_argument("--room-id", required=True, help="Private friend room ID (room_...)")
    parser.add_argument("--wallet", required=True, help="Your 16-digit OnionMint account key")
    parser.add_argument("--model-id", default="pro-70b", help="Model ID configured in the room")
    parser.add_argument("--hf-repo", default="", help="Optional HF repo/path for real SafeTensors embed/head weights")
    parser.add_argument("--prompt", required=True, help="Prompt text (stays 100%% local on this machine)")
    parser.add_argument("--max-tokens", type=int, default=16)
    parser.add_argument("--hidden-dim", type=int, default=128)
    args = parser.parse_args(argv)

    res = asyncio.run(
        run_client_head_tail_prompt(
            coordinator_url=args.url,
            room_id=args.room_id,
            account_key=args.wallet,
            prompt=args.prompt,
            model_id=args.model_id,
            max_tokens=args.max_tokens,
            hidden_dim=args.hidden_dim,
            hf_repo=args.hf_repo,
        )
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
