# OnionMint (Open Beta — Local Split-Brain Desktop Agent, Distributed Workers & Bare-Metal OS)

**Run a 100% local, voice-controlled desktop agent split across your Desktop + Laptop GPUs — with live-screen streaming for instant inputs, offline Whisper voice, and verifiable Apache-2.0 privacy boundaries.**

Website: [https://onionmint.com](https://onionmint.com) · Bare-Metal ISO: [https://onionmint.com/os](https://onionmint.com/os)

---

## OnionMint Island Open Beta (100% Local Split-Brain Computer Use)

OnionMint Island is a floating Windows 11 companion with a click-through Mint Spotlight overlay, offline Whisper Live Voice, and a **two-device Split-Brain local engine** — no cloud APIs, no per-token bills, and zero telemetry:

- **System 2 — Planner & Strategist (Desktop GPU(s), `:11492`):** Runs `Qwen3.8-27B` (`UD-Q3_K_XL`) + official MTP speculative decoding (`~30–35 tok/s`, `~90%` draft acceptance) + native vision (`mmproj-F16`) for multi-step planning, structured Paint geometry, and precision fallback.
- **System 1 — Live-Screen Vision & Reflex Eyes (Laptop GPU, `:11491`):** Runs `Qwen3-VL-2B-Instruct` hitting **800–1,040+ tok/s peak prompt eval** (`~100–118 tok/s` decode, `~350–450 ms/frame`) over your home LAN. Powers continuous **Live-Screen Mode** (like SkyDive/operator live streaming, but 100% local) for instant button locks (`bbox_2d`), ~10 Hz visual-servo game controls, and real-time canvas/app verification.
- **Instant Fast-Paths & Human Takeover Safety:**
  - Native C# CoreAudio volume control (`~50 ms`, zero LLM call) and persistent Win32 UIA + hardware `MOUSEEVENTF_ABSOLUTE` pointer input (WinUI 3 / Direct2D / browser / game safe).
  - **Instant Takeover Watchdog:** Moving your mouse, clicking outside the Island, or pressing `Esc` aborts active actions and cancels in-flight SSE token streams in `<30 ms`.
  - **Loopback-Only Execution:** The local Copilot daemon (`127.0.0.1:17443`) rejects all non-loopback mutating `POST` requests by default.

### Open Beta Quickstart (Windows 11)

#### Option A: 2-Machine Split-Brain Setup (Desktop + Laptop, as shown in the demos)

1. **On your Laptop (Live-Screen Vision GPU — works on a 4 GB RTX 3050 / 3050 Ti or better):**
   Start `llama-server` with `Qwen3-VL-2B-Instruct` bound to LAN port `11491`:
   ```powershell
   llama-server.exe `
     -m Qwen3-VL-2B-Instruct-Q4_K_M.gguf `
     --mmproj mmproj-Qwen3-VL-2B-Instruct-F16.gguf `
     -a qwen3-vl-2b -ngl 99 -fa on -c 4096 `
     --host 0.0.0.0 --port 11491 --no-ui --cache-ram 0
   ```
2. **On your Desktop (Planner GPU(s) — e.g. 24 GB single/multi-GPU, or any smaller Qwen3/Qwen3.8 quant):**
   Start `llama-server` on port `11492`:
   ```powershell
   llama-server.exe `
     -m Qwen3.8-27B-UD-Q3_K_XL.gguf `
     -md mtp-Qwen3.8-27B-Q4_0.gguf `
     --mmproj mmproj-Qwen3.8-27B-F16.gguf `
     --spec-type draft-mtp --spec-draft-n-max 3 --spec-draft-ngl 99 `
     -a smart-planner -ngl 999 -fa on -np 2 -c 8192 -ctk q8_0 -ctv q8_0 --reasoning off `
     --host 127.0.0.1 --port 11492 --no-ui --cache-ram 0
   ```
3. **Build & Launch OnionMint Island on your Desktop:**
   ```powershell
   git clone https://github.com/Prob-Christian/onionmint.git
   cd onionmint

   # Build the Windows Island desktop app once (requires Node.js 20+ and Rust)
   cd island
   npm ci
   npx tauri build --no-bundle
   cd ..

   # Launch the warm Copilot daemon + floating Island (replace <LAPTOP_IP> with your laptop's LAN IP)
   powershell -ExecutionPolicy Bypass -File .\scripts\Start-Island-Beta.ps1 `
     -PlannerUrl "http://127.0.0.1:11492" `
     -VisionUrl "http://<LAPTOP_IP>:11491"
   ```

#### Option B: Single-PC Local Setup (One GPU)
Run a single multimodal model on `http://127.0.0.1:11491` (or `:11492`) and launch with no extra flags:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\Start-Island-Beta.ps1 -PlannerUrl "http://127.0.0.1:11491"
```

---

## What Is Open Source Here?

This repository contains the complete **auditable client, computer-use agent, worker, and bare-metal OS trust layer** — everything that touches your hardware, your local network, your microphone, your screen, or your local files:

| Component | Path | What You Can Audit |
|---|---|---|
| **OnionMint Island (Open Beta)** | `island/` | Floating Windows 11 Tauri/Rust + React companion, click-through Mint Spotlight overlay (`MintOverlay.tsx`), offline Whisper Live Voice (`whisper_voice.rs`, `voice_timing.rs`), local-RAM document Q&A (`localOnly`), and 39 Rust unit tests. |
| **Split-Brain Computer-Use Agent** | `onionmint/copilot_agent/` | Warm persistent localhost daemon (`daemon.py`), Split-Brain planner & 0 ms fast-paths (`planner.py`), Live-Screen Vision + ~10 Hz visual servo + Paint geometry (`controllers/computer_controller.py`), persistent Win32 UIA & CoreAudio COM helper (`controllers/native_uia_helper.py`), and verified app playbooks (`app_memory.py`). |
| **Windows Tray & Local Proxy** | `tray/OnionMintTray.cs` | OpenAI-compatible `localhost:11442` proxy, `X-OnionMint-Route-Generation` `409` pinning, fail-closed `LOCAL/LAN ONLY` `403` guard for local files, and smart-idle compute controls. |
| **Distributed Workers** | `onionmint/worker/` | Pipeline layer-slicing worker (`pipeline_stage.py`), direct LAN/P2P transport (`p2p_transport.py`), GGUF stage runner (`gguf_stage.py`), and Apache-2.0 `dynamic-engram-engine` OpenAI adapter (`engram_backend.py`). |
| **OnionMint OS (Bare-Metal ISO)** | `os/onionmint-os/` | Reproducible Debian 12 minimal live USB builder (`build-iso.sh`), amnesic read-only SquashFS + volatile tmpfs runtime (`Storage=volatile`, `swapoff -a`), closed-lid blade mode, fail-closed `nftables` firewall, and bundled `distributed-llama` + `dynamic-engram-engine`. |
| **Installers & Automated Tests** | `scripts/`, `tests/` | `Start-Island-Beta.ps1`, Linux/Mac `install-worker.sh`, and unit tests (`test_computer_use_overlay.py`, `test_engram_backend.py`, `test_llama_rpc_cluster.py`, `test_onionmint_os.py`). |

### Open-Core Model
The **hosted coordinator, billing, and public-pool payout rails** powering `onionmint.com` remain closed-source to fund development and infrastructure (where 70% of all net revenue pays verified hardware contributors based on compute). Every component running on your machines is open here under **Apache-2.0** so you never have to take privacy claims on faith.

---

## Measured Benchmarks (Real Hardware — Honest Numbers)

All numbers below were measured directly on live OnionMint hardware (zero synthetic projections):

| Workload / Setup | Model | Backend | Measured Speed | Notes |
|---|---|---|---|---|
| **Laptop Live-Screen Vision (System 1)** (`RTX 3050 Ti 4 GB`) | `Qwen3-VL-2B-Instruct` (`Q4_K_M` + `mmproj-F16`) | Native `llama.cpp` CUDA (`:11491`) | **675–1,040+ tok/s** prompt eval · **100–118 tok/s** decode (`~250–450 ms/frame`) | Streams live game/app frames over LAN for instant `bbox_2d` clicks, canvas checks, and ~10 Hz visual-servo reflex gameplay. |
| **Desktop Smart Planner (System 2)** (`3× GTX 1070 / 1070 Ti`, 24 GB total VRAM) | `Qwen3.8-27B` (`UD-Q3_K_XL`) + `mtp-Qwen3.8-27B-Q4_0` + `mmproj-F16` | Native `llama.cpp` CUDA multi-GPU (`:11492`, `-np 2`) | **~30–35 tok/s** decode (`~90%` MTP draft acceptance, avg len `3.72`) | Plans multi-step tasks and semantic Paint geometry with KV slot pinning (`id_slot=0` Planner / `id_slot=1` Vision). |
| **Instant OS Fast-Paths** (Windows 11) | Local regex + native C# CoreAudio COM | `native_uia_helper.py` | **~50 ms** end-to-end (e.g., `"Turn System Volume to 25."`) | Bypasses LLM completely for deterministic OS controls. |
| **12-thread x86_64 CPU** (hosted coordinator) | `Qwen3-30B-A3B` (`UD-IQ3_XXS.gguf`) | Native `llama.cpp` | **15.1–15.6 tok/s** (avg **15.3 tok/s**, `56–895 ms` prefill) | 3 consecutive runs, ~110 tokens/run. |
| **OnionMint OS Bare-Metal USB** (16 GB x86_64 laptop) | Headless OS + Worker + `nftables` | Read-only SquashFS + tmpfs | **15,494 / 15,865 MB free RAM** (**97.7% usable**, `Swap: OFF`) | Connected over home Wi-Fi using in-browser zero-upload patched ISO. |

---

## Quick Verification

```bash
# Run Python Split-Brain Island & Copilot agent tests
pytest tests/test_computer_use_overlay.py -v

# Run Python worker & OS tests
pytest tests/test_engram_backend.py -q

# Run Rust Island unit tests (39 tests)
cd island/src-tauri && cargo test --release --locked --lib

# Build OnionMint OS ISO reproducibly from source (Debian/Ubuntu x86_64)
sudo bash os/onionmint-os/build-iso.sh ./OnionMintOS-x86_64.iso
```

## License

Licensed under the **Apache License 2.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE) for third-party open-source attributions.
