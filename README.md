# OnionMint (Open-Core Client, Worker & Bare-Metal OS)

**Pool your spare PCs, MacBooks, Chromebooks, and old phones into a private distributed AI cluster — with zero-telemetry, verifiable privacy boundaries.**

Website: [https://onionmint.com](https://onionmint.com) · Bare-Metal ISO: [https://onionmint.com/os](https://onionmint.com/os)

---

## What Is Open Source Here?

This repository contains the complete **auditable client, worker, and bare-metal OS trust layer** — everything that touches your hardware, your local network, your microphone, or your local files:

| Component | Path | What You Can Audit |
|---|---|---|
| **Windows Tray & Local Proxy** | `tray/OnionMintTray.cs` | OpenAI-compatible `localhost:11442` proxy, `X-OnionMint-Route-Generation` `409` pinning (blocks silent fallback from a private Friend Room to the public pool), fail-closed `LOCAL/LAN ONLY` `403` guard for local files, and smart-idle compute controls. |
| **OnionMint Island (Beta)** | `island/` | Floating Windows 11 Tauri/Rust + React companion, offline Whisper dictation, local-RAM document Q&A (`localOnly` flag enforcing LAN-only routing), and Rust unit tests (`cargo test --release --locked --lib`). |
| **Distributed Workers** | `onionmint/worker/` | Pipeline layer-slicing worker (`pipeline_stage.py`), direct LAN/P2P transport (`p2p_transport.py`), GGUF stage runner (`gguf_stage.py`), and the Apache-2.0 `dynamic-engram-engine` OpenAI adapter (`engram_backend.py`) for AVX-VNNI edge CPUs (Intel N100 / 12th-gen+ / Zen 5). |
| **OnionMint OS (Bare-Metal ISO)** | `os/onionmint-os/` | Reproducible Debian 12 minimal live USB builder (`build-iso.sh`), amnesic read-only SquashFS + volatile tmpfs runtime (`Storage=volatile`, `swapoff -a`), closed-lid blade mode (`HandleLidSwitch=ignore`), fail-closed `nftables` firewall, and bundled `distributed-llama` (SSE4.2 + AVX2) + `dynamic-engram-engine` (`--native`). |
| **Installers & Smoke Tests** | `scripts/`, `tests/` | Linux/Mac `install-worker.sh`, Debian package builder, and automated tests (`test_engram_backend.py`, `island_tray_smoke.py`). |

### Open-Core Model
The **hosted coordinator, billing, and public-pool payout rails** powering `onionmint.com` remain closed-source to fund development and infrastructure (where 70% of all net revenue — paid plans, API packs, and settled ad/sponsor epochs — pays verified hardware contributors based on compute). Every component running on your machines is open here under **Apache-2.0** so you never have to take privacy claims on faith.

---

## Architecture & Honest Tradeoffs

- **Inference Engines:**
  - **Pipeline layer-slicing (`pipeline_stage.py` / `gguf_stage.py`):** Splits transformer layers across heterogeneous GPUs/CPUs (Windows CUDA/Vulkan, Apple Silicon Metal, Linux, Chromebooks). Passes compact compressed FP16/INT8 hidden-state activations once per stage boundary — works cleanly over 5 GHz Wi-Fi and WAN Friend Rooms.
  - **Tensor Parallelism (`distributed-llama`, MIT, bundled in OnionMint OS):** Splits individual layers across 2/4/8/16 nodes for higher decode speed on CPU clusters (best over wired Gigabit Ethernet).
  - **Edge CPU MoE (`dynamic-engram-engine`, Apache-2.0, bundled in OnionMint OS):** Runs `Qwen4-35B-A3B` in verified `--native` AVX-VNNI mode on Linux Intel N100 / 12th-gen+ / Zen 5 nodes with NVMe storage, resetting KV/DeltaNet state before and after every request.
- **Privacy Boundaries:**
  - **Home LAN:** Direct private-IP routing; prompts never leave your LAN.
  - **Friend Rooms:** Pinned to an active `route_generation` (HTTP `409` on mismatch prevents silent fallback to the public pool).
  - **Attached Local Files (Island):** Fail-closed `LOCAL/LAN ONLY` (returns HTTP `403` instead of forwarding over WAN).
  - **Public Pool (Optional):** Uses 3-hop encrypted routing + optional Tor; note that on untrusted public workers, the final node processing a prompt/stage still computes on live weights/activations in volatile RAM (which is why **Home LAN** and **Friend Rooms** are recommended for sensitive data, and why attached files are strictly locked to local/LAN).

---

## Measured Benchmarks (Real Hardware — Honest Numbers)

All numbers below were measured directly on live OnionMint hardware (zero synthetic projections):

| Workload / Setup | Model | Backend | Measured Speed | Notes |
|---|---|---|---|---|
| **12-thread x86_64 CPU** (hosted coordinator) | `Qwen3-30B-A3B` (`UD-IQ3_XXS.gguf`) | Native `llama.cpp` | **15.1–15.6 tok/s** (avg **15.3 tok/s**, `56–895 ms` prefill) | 3 consecutive runs, ~110 tokens/run |
| **Home LAN Direct** (`localhost:11442` → `2× GTX 1070 8 GB` Pascal) | `Qwen3-30B-A3B` (`safetensors`, 48/48 layers, `14.8 GB` VRAM) | `TorchSafeTensorsStageBackend` | **1.0–1.3 tok/s** (`8.8 s` TTFT) | Direct LAN (`X-OnionMint-Local-Only: 1`, 0 bytes left LAN). Bottlenecked by Python/PyTorch on Pascal (no Tensor Cores); native GGUF is strongly preferred for speed. |
| **OnionMint OS v0.2.2+ Bare-Metal USB** (16 GB x86_64 laptop) | Headless OS + Worker + `nftables` | Read-only SquashFS + tmpfs | **15,494 / 15,865 MB free RAM** (**97.7% usable**, `Swap: OFF`) | Connected over home Wi-Fi using in-browser zero-upload patched ISO; added +12.4 GB live pool RAM on boot. |

---

## Quick Verification

```bash
# Run Python adapter tests
pytest tests/test_engram_backend.py -q

# Run Rust Island unit tests (36 tests)
cd island/src-tauri && cargo test --release --locked --lib

# Build OnionMint OS ISO reproducibly from source (Debian/Ubuntu x86_64)
sudo bash os/onionmint-os/build-iso.sh ./OnionMintOS-x86_64.iso
```

## License

Licensed under the **Apache License 2.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE) for third-party open-source attributions.
