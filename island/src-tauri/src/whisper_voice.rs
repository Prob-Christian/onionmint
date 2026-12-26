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
    use std::io::Write;
    use std::os::windows::process::CommandExt;
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
    use std::sync::Arc;
    use std::time::{Duration, Instant};
    use tauri::{AppHandle, Emitter};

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
            if low == "[blank_audio]"
                || low == "(silence)"
                || low == "[silence]"
                || low == "(music)"
                || low == "[music]"
                || low == "(static)"
                || low == "[inaudible]"
                || low == "you"
                || low == "thank you."
            {
                continue;
            }
            // Strip inline [BLANK_AUDIO] / [inaudible] tags if mixed with speech
            let cleaned = trimmed
                .replace("[BLANK_AUDIO]", "")
                .replace("[blank_audio]", "")
                .replace("[INAUDIBLE]", "")
                .replace("[inaudible]", "")
                .trim()
                .to_string();
            if !cleaned.is_empty() {
                parts.push(cleaned);
            }
        }
        parts
            .join(" ")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
    }

    fn record_pcm_with_vad(
        app: &AppHandle,
        stop_flag: &Arc<AtomicBool>,
        cancel_flag: &Arc<AtomicBool>,
        max_wait_secs: u32,
        capture_id: u64,
        pace: Pace,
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
                sum_sq += (s as f64) * (s as f64);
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
                if pace.endpoint(speech_chunks, quiet_ms) {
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

        let (tx, rx) = std::sync::mpsc::sync_channel::<(Vec<i16>, u32, bool)>(0);
        let finished = std::sync::atomic::AtomicBool::new(false);
        let mut schedule = crate::voice_timing::Schedule::default();
        let pause_pending = AtomicBool::new(false);
        let final_blocks = AtomicU32::new(0);
        // One bounded preview worker. Audio capture never waits for a decoder.
        // Partial text only goes to the transcript view. No planner or OS action.
        let (recording, cached) = std::thread::scope(|scope| {
            let end = &finished;
            let live_blocks = &final_blocks;
            let priority = &pause_pending;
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
        let pcm = record_pcm_with_vad(&app, &stop, &cancel, 10, id, pace, |_, _, _, _| {})?;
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
        let audio_context = crate::voice_timing::short_context(short_clips, samples.len());
        let wav =
            std::env::temp_dir().join(format!("onionmint_whisper_{}.wav", uuid::Uuid::new_v4()));
        struct Temp(std::path::PathBuf);
        impl Drop for Temp {
            fn drop(&mut self) {
                let _ = std::fs::remove_file(&self.0);
            }
        }
        let _cleanup = Temp(wav.clone());
        write_wav_16k_mono(&wav, samples)?;
        let threads = std::thread::available_parallelism()
            .map(|n| n.get().clamp(1, 6))
            .unwrap_or(3);
        let mut command = std::process::Command::new(cli_path);
        if let Some(window) = audio_context {
            command.args(["-ac", window]);
        }
        let mut child = command
            .arg("-m")
            .arg(model_path)
            .arg("-f")
            .arg(&wav)
            .args([
                "-nt",
                "-np",
                "-t",
                &threads.to_string(),
                "-bs",
                "1",
                "-bo",
                "1",
                "-l",
                "en",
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
}

#[cfg(target_os = "windows")]
pub use win_impl::{compare_blocking, listen_and_transcribe_blocking};
