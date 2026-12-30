//! Local capture and decoding after one-time Whisper setup.
//!
//! Uses native Win32 `winmm.dll` (`waveIn*`) to record 16 kHz 16-bit mono PCM with real-time
//! RMS metering and adaptive Voice Activity Detection (VAD), then invokes `whisper-cli.exe`
//! (`ggml-base.en-q5_1.bin`, MIT license) and removes the temporary WAV file when the worker exits normally.

#[cfg(target_os = "windows")]
mod win_impl {
    use crate::voice_timing::Pace;
    use std::ffi::c_void;
    use std::fs::File;
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpStream};
    use std::os::windows::process::CommandExt;
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
    use std::sync::{Arc, Mutex, OnceLock};
    use std::time::{Duration, Instant};
    use tauri::{AppHandle, Emitter};

    const WHISPER_SERVER_PORT: u16 = 17444;
    const COPILOT_DAEMON_PORT: u16 = 17443;
    static WHISPER_SERVER_CHILD: OnceLock<Mutex<Option<std::process::Child>>> = OnceLock::new();

    fn whisper_child_slot() -> &'static Mutex<Option<std::process::Child>> {
        WHISPER_SERVER_CHILD.get_or_init(|| Mutex::new(None))
    }

    fn find_whisper_server(base: &Path) -> Option<PathBuf> {
        for cand in [
            base.join("Release").join("whisper-server.exe"),
            base.join("whisper-server.exe"),
        ] {
            if cand.exists() {
                return Some(cand);
            }
        }
        None
    }

    fn tcp_port_open(port: u16, timeout_ms: u64) -> bool {
        let addr = SocketAddr::from(([127, 0, 0, 1], port));
        TcpStream::connect_timeout(&addr, Duration::from_millis(timeout_ms)).is_ok()
    }

    fn fire_speculative_preobserve() {
        std::thread::spawn(|| {
            let addr = SocketAddr::from(([127, 0, 0, 1], COPILOT_DAEMON_PORT));
            if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(90)) {
                let _ = stream.set_write_timeout(Some(Duration::from_millis(120)));
                let _ = stream.write_all(
                    b"POST /preobserve HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}",
                );
            }
        });
    }

    const WHISPER_COMMAND_PROMPT: &str = "Desktop voice commands: Open Chrome, Coolmath Games, Run 3, Spotify, YouTube, Discord, Calculator, Notepad, Paint, CapCut, Minecraft, Roblox, Gmail, Settings, File Explorer, set volume, click Play, search for, scroll down, go to, Stop Island, cancel.";

    fn preferred_server_model(base: &Path, fallback: &Path) -> PathBuf {
        // Auto-upgrade to ggml-small.en-q5_1.bin when present for studio accuracy; otherwise base.en-q5_1.bin
        let small = base.join("ggml-small.en-q5_1.bin");
        if small.exists() {
            return small;
        }
        fallback.to_path_buf()
    }

    pub fn ensure_whisper_server(base: &Path, model_path: &Path) -> bool {
        if tcp_port_open(WHISPER_SERVER_PORT, 35) {
            return true;
        }
        let Some(srv_exe) = find_whisper_server(base) else {
            return false;
        };
        let active_model = preferred_server_model(base, model_path);
        if !active_model.exists() {
            return false;
        }
        let Ok(mut slot) = whisper_child_slot().lock() else {
            return false;
        };
        if tcp_port_open(WHISPER_SERVER_PORT, 35) {
            return true;
        }
        if let Some(ref mut existing) = *slot {
            if existing.try_wait().ok().flatten().is_none() {
                drop(slot);
                for _ in 0..25 {
                    if tcp_port_open(WHISPER_SERVER_PORT, 40) {
                        return true;
                    }
                    std::thread::sleep(Duration::from_millis(80));
                }
                return false;
            }
        }
        let threads = std::thread::available_parallelism()
            .map(|n| n.get().clamp(1, 6))
            .unwrap_or(4);
        let child = std::process::Command::new(&srv_exe)
            .arg("-m")
            .arg(&active_model)
            .args([
                "--host",
                "127.0.0.1",
                "--port",
                &WHISPER_SERVER_PORT.to_string(),
                "-t",
                &threads.to_string(),
                "-ac",
                "768",
                "-l",
                "en",
                "-nt",
                "-sns",
                "-nth",
                "0.65",
                "-et",
                "2.20",
                "-lpt",
                "-0.85",
                "-bs",
                "2",
                "-bo",
                "2",
                "--prompt",
                WHISPER_COMMAND_PROMPT,
                "--carry-initial-prompt",
            ])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn();
        match child {
            Ok(c) => {
                *slot = Some(c);
                drop(slot);
                for _ in 0..35 {
                    if tcp_port_open(WHISPER_SERVER_PORT, 40) {
                        return true;
                    }
                    std::thread::sleep(Duration::from_millis(80));
                }
                false
            }
            Err(_) => false,
        }
    }

    pub fn prewarm_whisper_server_bg() {
        std::thread::spawn(|| {
            let base = whisper_base_dir();
            let model_path = preferred_server_model(&base, &base.join("ggml-base.en-q5_1.bin"));
            if model_path.exists() {
                let _ = ensure_whisper_server(&base, &model_path);
            }
        });
    }

    pub fn shutdown_whisper_server() {
        if let Ok(mut slot) = whisper_child_slot().lock() {
            if let Some(mut c) = slot.take() {
                let _ = c.kill();
                let _ = c.wait();
            }
        }
    }

    fn build_wav_bytes(samples: &[i16]) -> Vec<u8> {
        let data_bytes = (samples.len() * 2) as u32;
        let riff_size = 36 + data_bytes;
        let byte_rate = SAMPLE_RATE * 2;
        let mut out = Vec::with_capacity(44 + samples.len() * 2);
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&riff_size.to_le_bytes());
        out.extend_from_slice(b"WAVE");
        out.extend_from_slice(b"fmt ");
        out.extend_from_slice(&16u32.to_le_bytes());
        out.extend_from_slice(&1u16.to_le_bytes());
        out.extend_from_slice(&1u16.to_le_bytes());
        out.extend_from_slice(&SAMPLE_RATE.to_le_bytes());
        out.extend_from_slice(&byte_rate.to_le_bytes());
        out.extend_from_slice(&2u16.to_le_bytes());
        out.extend_from_slice(&16u16.to_le_bytes());
        out.extend_from_slice(b"data");
        out.extend_from_slice(&data_bytes.to_le_bytes());
        for &s in samples {
            out.extend_from_slice(&s.to_le_bytes());
        }
        out
    }

    fn transcribe_via_server(
        samples: &[i16],
        cancel: &AtomicBool,
        preview: Option<&dyn Fn() -> bool>,
    ) -> Option<String> {
        if cancel.load(Ordering::Acquire) || preview.is_some_and(|stale| stale()) {
            return Some(String::new());
        }
        let addr = SocketAddr::from(([127, 0, 0, 1], WHISPER_SERVER_PORT));
        let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(120)).ok()?;
        let timeout_secs = if preview.is_some() { 4 } else { 15 };
        let _ = stream.set_read_timeout(Some(Duration::from_secs(timeout_secs)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(4)));

        let conditioned = prepare_speech_pcm(samples);
        if conditioned.is_empty() {
            return Some(String::new());
        }
        let wav = build_wav_bytes(&conditioned);
        let boundary = "----OnionMintWhisperBoundary7f9a";
        let mut body = Vec::with_capacity(wav.len() + 768);
        body.extend_from_slice(format!("--{boundary}\r\n").as_bytes());
        body.extend_from_slice(
            b"Content-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n",
        );
        body.extend_from_slice(&wav);
        body.extend_from_slice(b"\r\n");
        body.extend_from_slice(format!("--{boundary}\r\n").as_bytes());
        body.extend_from_slice(
            b"Content-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n",
        );
        body.extend_from_slice(format!("--{boundary}\r\n").as_bytes());
        body.extend_from_slice(
            b"Content-Disposition: form-data; name=\"temperature\"\r\n\r\n0.0\r\n",
        );
        body.extend_from_slice(format!("--{boundary}\r\n").as_bytes());
        body.extend_from_slice(
            format!(
                "Content-Disposition: form-data; name=\"prompt\"\r\n\r\n{WHISPER_COMMAND_PROMPT}\r\n"
            )
            .as_bytes(),
        );
        body.extend_from_slice(format!("--{boundary}--\r\n").as_bytes());

        let header = format!(
            "POST /inference HTTP/1.1\r\nHost: 127.0.0.1:{WHISPER_SERVER_PORT}\r\nContent-Type: multipart/form-data; boundary={boundary}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        stream.write_all(header.as_bytes()).ok()?;
        stream.write_all(&body).ok()?;
        let mut resp = Vec::new();
        stream.read_to_end(&mut resp).ok()?;
        if cancel.load(Ordering::Acquire) || preview.is_some_and(|stale| stale()) {
            return Some(String::new());
        }
        let resp_str = String::from_utf8_lossy(&resp);
        let (_hdr, json_body) = resp_str.split_once("\r\n\r\n")?;
        if !_hdr.contains(" 200 ") {
            return None;
        }
        let val: serde_json::Value = serde_json::from_str(json_body.trim()).ok()?;
        let text = val["text"].as_str()?;
        Some(clean_whisper_transcript(text))
    }

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    const WAVE_MAPPER: u32 = 0xFFFF_FFFF;
    const WAVE_FORMAT_PCM: u16 = 1;
    const WHDR_DONE: u32 = 0x0000_0001;
    const SAMPLE_RATE: u32 = 16_000;
    const CHUNK_SAMPLES: usize = 1280; // 80ms @ 16 kHz
    const CHUNK_BYTES: usize = CHUNK_SAMPLES * 2;
    const NUM_BUFFERS: usize = 4;

    const WHISPER_ZIP_URL: &str =
        "https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip";
    const WHISPER_MODEL_URL: &str =
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en-q5_1.bin";

    #[repr(C)]
    struct WaveFormatEx {
        w_format_tag: u16,
        n_channels: u16,
        n_samples_per_sec: u32,
        n_avg_bytes_per_sec: u32,
        n_block_align: u16,
        w_bits_per_sample: u16,
        cb_size: u16,
    }

    #[repr(C)]
    struct WaveHdr {
        lp_data: *mut u8,
        dw_buffer_length: u32,
        dw_bytes_recorded: u32,
        dw_user: usize,
        dw_flags: u32,
        dw_loops: u32,
        lp_next: *mut WaveHdr,
        reserved: usize,
    }

    #[link(name = "winmm")]
    extern "system" {
        fn waveInOpen(
            phwi: *mut *mut c_void,
            u_device_id: u32,
            pwfx: *const WaveFormatEx,
            dw_callback: usize,
            dw_instance: usize,
            fdw_open: u32,
        ) -> u32;
        fn waveInPrepareHeader(hwi: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
        fn waveInUnprepareHeader(hwi: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
        fn waveInAddBuffer(hwi: *mut c_void, pwh: *mut WaveHdr, cbwh: u32) -> u32;
        fn waveInStart(hwi: *mut c_void) -> u32;
        fn waveInStop(hwi: *mut c_void) -> u32;
        fn waveInReset(hwi: *mut c_void) -> u32;
        fn waveInClose(hwi: *mut c_void) -> u32;
    }

    fn whisper_base_dir() -> PathBuf {
        if let Ok(local) = std::env::var("LOCALAPPDATA") {
            PathBuf::from(local).join("OnionMint").join("whisper")
        } else {
            std::env::temp_dir().join("OnionMint-whisper")
        }
    }

    fn find_whisper_cli(base: &Path) -> Option<PathBuf> {
        for cand in [
            base.join("Release").join("whisper-cli.exe"),
            base.join("whisper-cli.exe"),
            base.join("Release").join("main.exe"),
        ] {
            if cand.exists() {
                return Some(cand);
            }
        }
        None
    }

    fn setup_step(
        command: &mut std::process::Command,
        cancel: &AtomicBool,
        stop: &AtomicBool,
    ) -> Result<(), String> {
        if cancel.load(Ordering::Acquire) || stop.load(Ordering::Acquire) {
            return Err("Setup stopped.".into());
        }
        let mut child = command
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| format!("Whisper setup could not start. {e}"))?;
        let deadline = Instant::now() + Duration::from_secs(150);
        loop {
            if cancel.load(Ordering::Acquire)
                || stop.load(Ordering::Acquire)
                || Instant::now() >= deadline
            {
                let _ = child.kill();
                let _ = child.wait();
                return Err("Whisper setup stopped or timed out.".into());
            }
            match child.try_wait() {
                Ok(Some(status)) if status.success() => return Ok(()),
                Ok(Some(_)) => {
                    return Err("Whisper setup failed. Check connectivity and disk space.".into())
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(40)),
                Err(e) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(e.to_string());
                }
            }
        }
    }

    fn ensure_whisper_assets(
        app: &AppHandle,
        capture_id: u64,
        cancel: &AtomicBool,
        stop: &AtomicBool,
    ) -> Result<(PathBuf, PathBuf), String> {
        let base = whisper_base_dir();
        let _ = std::fs::create_dir_all(&base);
        let model_path = base.join("ggml-base.en-q5_1.bin");

        if find_whisper_cli(&base).is_none() {
            let _ = app.emit(
                "island:voice-interim",
                (capture_id, "First setup · Downloading Whisper…"),
            );
            let zip_path = base.join("whisper-bin-x64.zip");
            let result = setup_step(
                std::process::Command::new("curl.exe")
                    .args([
                        "-sSL",
                        "--fail",
                        "--connect-timeout",
                        "12",
                        "--proto",
                        "=https",
                        WHISPER_ZIP_URL,
                        "-o",
                    ])
                    .arg(&zip_path),
                cancel,
                stop,
            );
            if let Err(err) = result {
                let _ = std::fs::remove_file(&zip_path);
                return Err(err);
            }
            let ps_extract = format!(
                "Expand-Archive -Force -Path '{}' -DestinationPath '{}'",
                zip_path.display().to_string().replace('\'', "''"),
                base.display().to_string().replace('\'', "''")
            );
            let result = setup_step(
                std::process::Command::new("powershell.exe").args([
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    &ps_extract,
                ]),
                cancel,
                stop,
            );
            let _ = std::fs::remove_file(&zip_path);
            if let Err(err) = result {
                if let Some(cli) = find_whisper_cli(&base) {
                    let _ = std::fs::remove_file(cli);
                }
                return Err(err);
            }
        }

        if !model_path.exists() {
            let _ = app.emit(
                "island:voice-interim",
                (capture_id, "First setup · Downloading English model…"),
            );
            let tmp_mdl = base.join("ggml-base.en-q5_1.bin.part");
            let result = setup_step(
                std::process::Command::new("curl.exe")
                    .args([
                        "-sSL",
                        "--fail",
                        "--connect-timeout",
                        "12",
                        "--proto",
                        "=https",
                        WHISPER_MODEL_URL,
                        "-o",
                    ])
                    .arg(&tmp_mdl),
                cancel,
                stop,
            );
            if let Err(err) = result {
                let _ = std::fs::remove_file(&tmp_mdl);
                return Err(err);
            }
            // Check the upstream LFS SHA-256 before publishing the new model.
            // https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-base.en-q5_1.bin
            let check = r#"$ErrorActionPreference='Stop'
            if ((Get-FileHash -Algorithm SHA256 -LiteralPath $env:OM_MODEL_PART).Hash -ne '4baf70dd0d7c4247ba2b81fafd9c01005ac77c2f9ef064e00dcf195d0e2fdd2f') {exit 1}"#;
            if setup_step(
                std::process::Command::new("powershell.exe")
                    .args(["-NoProfile", "-NonInteractive", "-Command", check])
                    .env("OM_MODEL_PART", &tmp_mdl),
                cancel,
                stop,
            )
            .is_err()
            {
                let _ = std::fs::remove_file(&tmp_mdl);
                return Err("Whisper model verification did not finish. Setup stopped.".into());
            }
            std::fs::rename(&tmp_mdl, &model_path)
                .map_err(|e| format!("Failed to finalize Whisper model: {}", e))?;
        }

        let cli = find_whisper_cli(&base)
            .ok_or_else(|| "whisper-cli.exe not found after install".to_string())?;
        Ok((cli, model_path))
    }

    fn write_wav_16k_mono(path: &Path, samples: &[i16]) -> Result<(), String> {
        let mut f = File::create(path).map_err(|e| e.to_string())?;
        let data_bytes = (samples.len() * 2) as u32;
        let riff_size = 36 + data_bytes;
        let byte_rate = SAMPLE_RATE * 2;
        let block_align: u16 = 2;
        let bits_per_sample: u16 = 16;

        f.write_all(b"RIFF").map_err(|e| e.to_string())?;
        f.write_all(&riff_size.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(b"WAVE").map_err(|e| e.to_string())?;
        f.write_all(b"fmt ").map_err(|e| e.to_string())?;
        f.write_all(&16u32.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(&WAVE_FORMAT_PCM.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(&1u16.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(&SAMPLE_RATE.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(&byte_rate.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(&block_align.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(&bits_per_sample.to_le_bytes())
            .map_err(|e| e.to_string())?;
        f.write_all(b"data").map_err(|e| e.to_string())?;
        f.write_all(&data_bytes.to_le_bytes())
            .map_err(|e| e.to_string())?;

        let mut raw = Vec::with_capacity(samples.len() * 2);
        for &s in samples {
            raw.extend_from_slice(&s.to_le_bytes());
        }
        f.write_all(&raw).map_err(|e| e.to_string())?;
        Ok(())
    }

    /// Studio pre-conditioning for raw Windows winmm microphone PCM (<0.5ms):
    /// 1) 1st-order ~85 Hz high-pass filter (removes DC offset, desk vibration & PC fan rumble)
    /// 2) Leading/trailing dead-silence trim (retaining 260ms clean speech pads on each end)
    /// 3) Adaptive soft-limited RMS normalization toward -18 dBFS (boosts quiet desktop mics cleanly)
    fn prepare_speech_pcm(samples: &[i16]) -> Vec<i16> {
        if samples.len() < 1600 {
            return samples.to_vec();
        }
        // 1. High-pass filter (~85 Hz @ 16 kHz: alpha = 0.967)
        let mut hp = Vec::with_capacity(samples.len());
        let mut prev_x = samples[0] as f32;
        let mut prev_y = 0.0_f32;
        let mut peak: f32 = 0.0;
        for &s in samples {
            let x = s as f32;
            let y = 0.967 * (prev_y + x - prev_x);
            prev_x = x;
            prev_y = y;
            let ay = y.abs();
            if ay > peak {
                peak = ay;
            }
            hp.push(y);
        }
        if peak < 90.0 {
            return Vec::new();
        }

        // 2. Trim dead silence beyond 260ms pads using 40ms (640-sample) window energy
        let win = 640usize;
        let n_wins = hp.len() / win;
        let trim_th = (peak * 0.025).clamp(110.0, 420.0);
        let mut first_active = 0usize;
        let mut last_active = n_wins;
        let mut active_sq = 0.0_f64;
        let mut active_n = 0usize;
        let mut found = false;
        for w in 0..n_wins {
            let slice = &hp[w * win..(w + 1) * win];
            let rms = (slice.iter().map(|&v| (v as f64) * (v as f64)).sum::<f64>() / win as f64).sqrt();
            if rms >= trim_th as f64 {
                if !found {
                    first_active = w;
                    found = true;
                }
                last_active = w + 1;
                active_sq += rms * rms;
                active_n += 1;
            }
        }
        let lead_pad_wins = 11usize; // 440ms generous leading margin so soft opening words ("Open...") never clip
        let trail_pad_wins = 7usize; // 280ms clean trailing margin
        let start_s = if found {
            first_active.saturating_sub(lead_pad_wins) * win
        } else {
            0
        };
        let end_s = if found {
            ((last_active + trail_pad_wins) * win).min(hp.len())
        } else {
            hp.len()
        };
        let trimmed = &hp[start_s..end_s];

        // 3. Soft-limited RMS normalization toward target RMS ~4200 (-18 dBFS), capped at 7.5x gain
        let speech_rms = if active_n > 0 {
            (active_sq / active_n as f64).sqrt() as f32
        } else {
            (trimmed.iter().map(|&v| (v as f64) * (v as f64)).sum::<f64>() / trimmed.len().max(1) as f64).sqrt() as f32
        };
        let gain = if speech_rms > 60.0 {
            (4200.0 / speech_rms).clamp(0.75, 7.5)
        } else {
            1.0
        };
        let mut out = Vec::with_capacity(trimmed.len());
        for &v in trimmed {
            let scaled = v * gain;
            // Smooth soft limiter above 28000 so loud consonants never clip harshly
            let limited = if scaled.abs() > 28000.0 {
                let sign = scaled.signum();
                let over = (scaled.abs() - 28000.0) / 8000.0;
                sign * (28000.0 + 4000.0 * over.tanh())
            } else {
                scaled
            };
            out.push(limited.clamp(-32767.0, 32767.0) as i16);
        }
        out
    }

    fn strip_bracketed_tags(input: &str) -> String {
        let mut out = String::with_capacity(input.len());
        let mut depth_sq = 0u32;
        let mut depth_par = 0u32;
        for ch in input.chars() {
            match ch {
                '[' => depth_sq += 1,
                ']' => depth_sq = depth_sq.saturating_sub(1),
                '(' => depth_par += 1,
                ')' => depth_par = depth_par.saturating_sub(1),
                _ if depth_sq == 0 && depth_par == 0 => out.push(ch),
                _ => {}
            }
        }
        out
    }

    fn clean_whisper_transcript(raw: &str) -> String {
        let mut parts: Vec<String> = Vec::new();
        for line in raw.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let low = trimmed.to_lowercase();
            if low.starts_with("whisper_")
                || low.starts_with("read_audio_data")
                || low.starts_with("system_info")
                || low.starts_with("main:")
            {
                continue;
            }
            let cleaned = strip_bracketed_tags(trimmed).trim().to_string();
            if cleaned.is_empty() {
                continue;
            }
            let norm: String = cleaned
                .chars()
                .map(|c| if c.is_ascii_alphanumeric() || c.is_whitespace() { c.to_ascii_lowercase() } else { ' ' })
                .collect::<String>()
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            // Drop common Whisper silence / keyboard-click / fan-noise hallucinations
            if norm.is_empty()
                || norm.len() == 1
                || matches!(
                    norm.as_str(),
                    "you"
                        | "thank you"
                        | "thanks"
                        | "thanks for watching"
                        | "thank you for watching"
                        | "please subscribe"
                        | "subscribe"
                        | "bye"
                        | "bye bye"
                        | "goodbye"
                        | "music"
                        | "silence"
                        | "blank audio"
                        | "inaudible"
                        | "applause"
                        | "laughter"
                        | "hmm"
                        | "hm"
                        | "uh"
                        | "um"
                        | "oh"
                        | "ah"
                        | "so"
                )
            {
                continue;
            }
            parts.push(cleaned);
        }
        let joined = parts
            .join(" ")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        // Collapse accidental Whisper phrase repetition ("open calc 7 times 14. open calc 7 times 14")
        let clauses: Vec<&str> = joined
            .split(|c| c == '.' || c == '!' || c == '?')
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .collect();
        if clauses.len() >= 2 {
            let first_norm = clauses[0].to_lowercase();
            if clauses.iter().skip(1).all(|c| {
                let low = c.to_lowercase();
                low == first_norm || first_norm.starts_with(&low) || low.starts_with(&first_norm)
            }) {
                return clauses[0].to_string();
            }
        }
        joined
    }

    fn record_pcm_with_vad(
        app: &AppHandle,
        stop_flag: &Arc<AtomicBool>,
        cancel_flag: &Arc<AtomicBool>,
        max_wait_secs: u32,
        capture_id: u64,
        pace: Pace,
        latest_preview: Option<&Mutex<String>>,
        mut observe: impl FnMut(&[i16], u32, u128, u128),
    ) -> Result<Vec<i16>, String> {
        let fmt = WaveFormatEx {
            w_format_tag: WAVE_FORMAT_PCM,
            n_channels: 1,
            n_samples_per_sec: SAMPLE_RATE,
            n_avg_bytes_per_sec: SAMPLE_RATE * 2,
            n_block_align: 2,
            w_bits_per_sample: 16,
            cb_size: 0,
        };

        let mut hwi: *mut c_void = std::ptr::null_mut();
        let rc = unsafe { waveInOpen(&mut hwi, WAVE_MAPPER, &fmt, 0, 0, 0) };
        if rc != 0 || hwi.is_null() {
            return Err(format!(
                "Could not open default microphone (winmm err {})",
                rc
            ));
        }

        let mut bufs: Vec<Box<[u8]>> = (0..NUM_BUFFERS)
            .map(|_| vec![0u8; CHUNK_BYTES].into_boxed_slice())
            .collect();
        let mut hdrs: Vec<Box<WaveHdr>> = bufs
            .iter_mut()
            .map(|b| {
                Box::new(WaveHdr {
                    lp_data: b.as_mut_ptr(),
                    dw_buffer_length: CHUNK_BYTES as u32,
                    dw_bytes_recorded: 0,
                    dw_user: 0,
                    dw_flags: 0,
                    dw_loops: 0,
                    lp_next: std::ptr::null_mut(),
                    reserved: 0,
                })
            })
            .collect();

        let hdr_size = std::mem::size_of::<WaveHdr>() as u32;
        let mut start_rc = 0;
        for h in hdrs.iter_mut() {
            unsafe {
                start_rc = waveInPrepareHeader(hwi, h.as_mut(), hdr_size);
                if start_rc == 0 {
                    start_rc = waveInAddBuffer(hwi, h.as_mut(), hdr_size);
                }
            }
            if start_rc != 0 {
                break;
            }
        }
        if start_rc == 0 {
            start_rc = unsafe { waveInStart(hwi) }
        }
        if start_rc != 0 {
            unsafe {
                waveInReset(hwi);
                for h in hdrs.iter_mut() {
                    waveInUnprepareHeader(hwi, h.as_mut(), hdr_size);
                }
                waveInClose(hwi);
            }
            return Err(format!("Microphone start failed (err {})", start_rc));
        }

        let _ = app.emit("island:voice-ready", capture_id);

        let started = Instant::now();
        let wait_limit = Duration::from_secs(max_wait_secs.clamp(4, 20) as u64);
        let max_total = Duration::from_secs(20);

        let mut recorded: Vec<i16> = Vec::with_capacity(SAMPLE_RATE as usize * 8);
        let mut pre_roll: Vec<i16> = Vec::with_capacity(CHUNK_SAMPLES * 4);
        let mut heard_speech = false;
        let mut speech_chunks: u32 = 0;
        let mut quiet_samples: u64 = 0;
        let mut speech_started: Option<Instant> = None;
        let mut next_idx: usize = 0;
        let mut detector = crate::voice_timing::Detector::default();
        let mut recording_error = None;
        let mut hp_prev_x: f64 = 0.0;
        let mut hp_prev_y: f64 = 0.0;

        loop {
            if cancel_flag.load(Ordering::Relaxed) {
                recorded.clear();
                break;
            }
            if stop_flag.load(Ordering::Relaxed) {
                break;
            }
            let elapsed = started.elapsed();
            if !heard_speech && elapsed >= wait_limit {
                break;
            }
            if speech_started.is_some_and(|t| t.elapsed() >= max_total) {
                // A hard cut could turn "open this ... actually, don't" into an instruction.
                recording_error = Some("Speech reached 20 seconds. Try a shorter phrase.".into());
                break;
            }

            let h = &mut hdrs[next_idx];
            if (unsafe { std::ptr::read_volatile(&h.dw_flags) } & WHDR_DONE) == 0 {
                std::thread::sleep(Duration::from_millis(8));
                continue;
            }

            let n_bytes = (h.dw_bytes_recorded as usize).min(CHUNK_BYTES);
            let n_samples = n_bytes / 2;
            let raw_slice = &bufs[next_idx][..n_samples * 2];

            let mut sum_sq: f64 = 0.0;
            let mut chunk_pcm: Vec<i16> = Vec::with_capacity(n_samples);
            for pair in raw_slice.chunks_exact(2) {
                let s = i16::from_le_bytes([pair[0], pair[1]]);
                chunk_pcm.push(s);
                // Compute VAD RMS on ~100 Hz high-pass signal so PC fan hum / DC offset never fools VAD!
                let x = s as f64;
                let y = 0.96 * (hp_prev_y + x - hp_prev_x);
                hp_prev_x = x;
                hp_prev_y = y;
                sum_sq += y * y;
            }
            let rms = if n_samples > 0 {
                (sum_sq / n_samples as f64).sqrt()
            } else {
                0.0
            };

            // Normalize RMS into 0..100 for UI equalizer
            let ui_lvl = ((rms / 3200.0) * 100.0).clamp(0.0, 100.0) as u32;
            let _ = app.emit("island:voice-level", (capture_id, ui_lvl));

            let detection = detector.observe(rms);
            if !heard_speech {
                pre_roll.extend_from_slice(&chunk_pcm);
                if pre_roll.len() > CHUNK_SAMPLES * 4 {
                    let excess = pre_roll.len() - CHUNK_SAMPLES * 4;
                    pre_roll.drain(..excess);
                }
                if detection.started {
                    heard_speech = true;
                    speech_chunks = 2;
                    speech_started = Some(Instant::now());
                    recorded.extend_from_slice(&pre_roll);
                    pre_roll.clear();
                    // Speculatively pre-observe active window UIA + frame baseline while the user is still speaking!
                    fire_speculative_preobserve();
                    let _ = app.emit("island:voice-interim", (capture_id, "Listening…"));
                }
            } else {
                recorded.extend_from_slice(&chunk_pcm);
                if detection.voiced {
                    speech_chunks += 1;
                    quiet_samples = 0;
                } else {
                    quiet_samples += n_samples as u64;
                }
            }

            if detection.interrupt {
                let _ = app.emit("island:voice-started", capture_id);
            }
            if heard_speech {
                // Count captured silence instead of time spent waiting on the UI or OS.
                let quiet_ms = quiet_samples as u128 * 1000 / SAMPLE_RATE as u128;
                observe(&recorded, speech_chunks, elapsed.as_millis(), quiet_ms);
                let bonus_ms = if matches!(pace, Pace::Live | Pace::Balanced) {
                    latest_preview
                        .and_then(|m| m.lock().ok().map(|s| crate::voice_timing::trailing_continuation_ms(&s)))
                        .unwrap_or(0)
                } else {
                    0
                };
                if pace.endpoint_with_bonus(speech_chunks, quiet_ms, bonus_ms) {
                    break;
                }
            }
            // Re-queue buffer for continuous capture
            h.dw_flags &= !WHDR_DONE;
            h.dw_bytes_recorded = 0;
            let rc = unsafe { waveInAddBuffer(hwi, h.as_mut(), hdr_size) };
            if rc != 0 {
                recording_error = Some(format!("Microphone interrupted (Windows code {rc})."));
                break;
            }
            next_idx = (next_idx + 1) % NUM_BUFFERS;
        }

        unsafe {
            waveInStop(hwi);
            waveInReset(hwi);
            for h in hdrs.iter_mut() {
                waveInUnprepareHeader(hwi, h.as_mut(), hdr_size);
            }
            waveInClose(hwi);
        }

        if let Some(err) = recording_error {
            return Err(err);
        }
        if cancel_flag.load(Ordering::Relaxed)
            || !heard_speech
            || speech_chunks < 2
            || recorded.len() < (SAMPLE_RATE as usize / 3)
        {
            return Ok(Vec::new());
        }
        let _ = app.emit(
            "island:voice-ended",
            (capture_id, quiet_samples * 1000 / SAMPLE_RATE as u64),
        );
        Ok(recorded)
    }

    pub fn listen_and_transcribe_blocking(
        app: AppHandle,
        stop_flag: Arc<AtomicBool>,
        cancel_flag: Arc<AtomicBool>,
        timeout_sec: u32,
        capture_id: u64,
        pace: Pace,
        short_clips: bool,
    ) -> Result<String, String> {
        let (cli_path, model_path) =
            ensure_whisper_assets(&app, capture_id, &cancel_flag, &stop_flag)?;
        if cancel_flag.load(Ordering::Relaxed) {
            return Ok(String::new());
        }
        // Keep persistent whisper-server.exe warm in RAM for ~80-150ms decode latency!
        let _ = ensure_whisper_server(&whisper_base_dir(), &model_path);

        let (tx, rx) = std::sync::mpsc::sync_channel::<(Vec<i16>, u32, bool)>(0);
        let finished = std::sync::atomic::AtomicBool::new(false);
        let mut schedule = crate::voice_timing::Schedule::default();
        let pause_pending = AtomicBool::new(false);
        let final_blocks = AtomicU32::new(0);
        let latest_preview = Mutex::new(String::new());
        // One bounded preview worker. Audio capture never waits for a decoder.
        // Partial text only goes to the transcript view. No planner or OS action.
        let (recording, cached) = std::thread::scope(|scope| {
            let end = &finished;
            let live_blocks = &final_blocks;
            let priority = &pause_pending;
            let preview_ref = &latest_preview;
            let app_ref = &app;
            let paths = (&cli_path, &model_path);
            let cancel = &cancel_flag;
            let worker = scope.spawn(move || {
                let mut latest = None;
                while let Ok((part, blocks, after_pause)) = rx.recv() {
                    if cancel.load(Ordering::Acquire) {
                        break;
                    }
                    let stale = || {
                        crate::voice_timing::stale_preview(
                            end.load(Ordering::Acquire) || priority.load(Ordering::Acquire),
                            after_pause,
                            blocks,
                            live_blocks.load(Ordering::Acquire),
                        )
                    };
                    if stale() {
                        continue;
                    }
                    if let Ok(text) =
                        transcribe(paths.0, paths.1, &part, cancel, Some(&stale), short_clips)
                    {
                        if !text.is_empty() && !cancel.load(Ordering::Acquire) && !stale() {
                            if let Ok(mut lp) = preview_ref.lock() {
                                *lp = text.clone();
                            }
                            if !end.load(Ordering::Acquire) {
                                let _ = app_ref
                                    .emit("island:voice-interim", (capture_id, text.as_str()));
                            }
                            if after_pause {
                                latest = Some((blocks, text, part.len()));
                            }
                        }
                    }
                }
                latest
            });
            let samples = record_pcm_with_vad(
                &app,
                &stop_flag,
                &cancel_flag,
                timeout_sec,
                capture_id,
                pace,
                Some(&latest_preview),
                |pcm, count, ms, quiet| {
                    final_blocks.store(count, Ordering::Release);
                    let pause = quiet >= 160;
                    pause_pending.store(pause, Ordering::Release);
                    if schedule.due(count, ms, quiet)
                        && tx.try_send((pcm.to_vec(), count, pause)).is_ok()
                    {
                        schedule.sent(count, ms, pause);
                    }
                },
            );
            finished.store(true, Ordering::Release);
            drop(tx);
            (samples, worker.join().ok().flatten())
        });
        let samples = recording?;
        let _ = app.emit("island:voice-level", (capture_id, 0u32));
        if samples.is_empty() || cancel_flag.load(Ordering::Acquire) {
            return Ok(String::new());
        }
        if let Some((count, text, decoded_samples)) = cached {
            if count == final_blocks.load(Ordering::Acquire)
                && crate::voice_timing::short_context(short_clips, samples.len())
                    == crate::voice_timing::short_context(short_clips, decoded_samples)
            {
                return Ok(text);
            }
        }
        let _ = app.emit(
            "island:voice-interim",
            (capture_id, "Finishing transcript…"),
        );
        transcribe(
            &cli_path,
            &model_path,
            &samples,
            &cancel_flag,
            None,
            short_clips,
        )
    }

    // Exclusive to the standalone diagnostic. Capture once and decode the exact
    // same samples twice. Do not overlap preview work with either timed pass.
    pub fn compare_blocking(
        app: AppHandle,
        stop: Arc<AtomicBool>,
        cancel: Arc<AtomicBool>,
        id: u64,
        pace: Pace,
        short_first: bool,
    ) -> Result<serde_json::Value, String> {
        let (cli, model) = ensure_whisper_assets(&app, id, &cancel, &stop)?;
        if cancel.load(Ordering::Acquire) || stop.load(Ordering::Acquire) {
            return Err("Check cancelled.".into());
        }
        let pcm = record_pcm_with_vad(&app, &stop, &cancel, 10, id, pace, None, |_, _, _, _| {})?;
        if cancel.load(Ordering::Acquire) {
            return Err("Check cancelled.".into());
        }
        if pcm.is_empty() {
            return Ok(serde_json::Value::Null);
        }
        if crate::voice_timing::short_context(true, pcm.len()).is_none() {
            return Err("Say just the test phrase in under five seconds.".into());
        }
        let mut out = serde_json::json!({"audioMs":pcm.len()*1000/SAMPLE_RATE as usize,"shortFirst":short_first});
        for compact in crate::voice_timing::compare_order(short_first) {
            if cancel.load(Ordering::Acquire) {
                return Err("Check cancelled.".into());
            }
            let status = if compact {
                "Testing short clips…"
            } else {
                "Testing standard recognition…"
            };
            let _ = app.emit("island:voice-interim", (id, status));
            let clock = Instant::now();
            let words = transcribe(&cli, &model, &pcm, &cancel, None, compact);
            let ms = clock.elapsed().as_millis() as u64;
            if cancel.load(Ordering::Acquire) {
                return Err("Check cancelled.".into());
            }
            // Raw words travel only across the local app bridge for matching.
            // The report includes the match status, never the utterance.
            let key = if compact { "short" } else { "standard" };
            out[key] = serde_json::json!({"ms":ms,"words":words.ok()});
        }
        Ok(out)
    }

    fn transcribe(
        cli_path: &Path,
        model_path: &Path,
        samples: &[i16],
        cancel: &AtomicBool,
        preview: Option<&dyn Fn() -> bool>,
        short_clips: bool,
    ) -> Result<String, String> {
        use std::process::Stdio;
        if cancel.load(Ordering::Acquire) || preview.is_some_and(|stale| stale()) {
            return Ok(String::new());
        }
        // Fast path: warm in-RAM whisper-server.exe with -ac 768 + beam 2 + prompt (~240-420ms up to 14s utterances)
        if !short_clips && samples.len() <= (SAMPLE_RATE as usize * 14) {
            if let Some(fast_text) = transcribe_via_server(samples, cancel, preview) {
                return Ok(fast_text);
            }
        }
        let conditioned = prepare_speech_pcm(samples);
        if conditioned.is_empty() {
            return Ok(String::new());
        }
        let audio_context = crate::voice_timing::short_context(short_clips, conditioned.len());
        let wav =
            std::env::temp_dir().join(format!("onionmint_whisper_{}.wav", uuid::Uuid::new_v4()));
        struct Temp(std::path::PathBuf);
        impl Drop for Temp {
            fn drop(&mut self) {
                let _ = std::fs::remove_file(&self.0);
            }
        }
        let _cleanup = Temp(wav.clone());
        write_wav_16k_mono(&wav, &conditioned)?;
        let threads = std::thread::available_parallelism()
            .map(|n| n.get().clamp(1, 6))
            .unwrap_or(3);
        let mut command = std::process::Command::new(cli_path);
        if let Some(window) = audio_context {
            command.args(["-ac", window]);
        }
        let active_model = preferred_server_model(&whisper_base_dir(), model_path);
        let mut child = command
            .arg("-m")
            .arg(&active_model)
            .arg("-f")
            .arg(&wav)
            .args([
                "-nt",
                "-np",
                "-sns",
                "-nth",
                "0.65",
                "-t",
                &threads.to_string(),
                "-bs",
                "2",
                "-bo",
                "2",
                "-l",
                "en",
                "--prompt",
                WHISPER_COMMAND_PROMPT,
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| format!("Whisper could not start. {e}"))?;
        let start = Instant::now();
        loop {
            let superseded = preview.is_some_and(|stale| stale());
            let timed_out =
                start.elapsed() > Duration::from_secs(if preview.is_some() { 5 } else { 25 });
            if cancel.load(Ordering::Acquire) || superseded || timed_out {
                let _ = child.kill();
                let _ = child.wait();
                return if timed_out {
                    Err("Whisper took too long. Please retry.".into())
                } else {
                    Ok(String::new())
                };
            }
            match child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) => std::thread::sleep(Duration::from_millis(25)),
                Err(e) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(e.to_string());
                }
            }
        }
        let out = child.wait_with_output().map_err(|e| e.to_string())?;
        if !out.status.success() {
            return Err(format!("Whisper stopped ({})", out.status));
        }
        if cancel.load(Ordering::Acquire) {
            return Ok(String::new());
        }
        let raw = String::from_utf8_lossy(&out.stdout);
        if raw.to_ascii_lowercase().contains("usage:") || raw.contains("unknown argument:") {
            return Err("Whisper rejected its options. Disable short clips and try again.".into());
        }
        Ok(clean_whisper_transcript(&raw))
    }

    #[cfg(test)]
    mod audio_tests {
        use super::*;

        #[test]
        fn strips_whisper_hallucinations_and_sound_tags() {
            assert_eq!(clean_whisper_transcript("(clicking) [BLANK_AUDIO]"), "");
            assert_eq!(clean_whisper_transcript("Thanks for watching."), "");
            assert_eq!(clean_whisper_transcript("You"), "");
            assert_eq!(
                clean_whisper_transcript("(keyboard clicking) Open Chrome and play Run 3."),
                "Open Chrome and play Run 3."
            );
        }

        #[test]
        fn normalizes_quiet_speech_and_trims_silence() {
            // 1s silence + 1s quiet 440Hz tone (amp=400) + 1s silence at 16 kHz
            let mut pcm = vec![0i16; 16_000];
            for i in 0..16_000 {
                let s = (400.0 * (2.0 * std::f32::consts::PI * 440.0 * (i as f32) / 16_000.0).sin()) as i16;
                pcm.push(s);
            }
            pcm.extend(std::iter::repeat(0i16).take(16_000));
            let out = prepare_speech_pcm(&pcm);
            assert!(out.len() < pcm.len() && out.len() >= 16_000);
            let max_amp = out.iter().map(|&s| s.unsigned_abs()).max().unwrap_or(0);
            // Quiet amp=400 boosted cleanly toward ~3000+ without clipping!
            assert!(max_amp > 2000 && max_amp <= 32767, "max_amp={max_amp}");
        }
    }
}

#[cfg(target_os = "windows")]
pub use win_impl::{
    compare_blocking, listen_and_transcribe_blocking, prewarm_whisper_server_bg,
    shutdown_whisper_server,
};
