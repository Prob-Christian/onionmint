mod interrupt;
mod reply;
mod route;
mod voice_timing;
mod whisper_voice;

use base64::{engine::general_purpose::STANDARD as BASE64, Engine as _};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, State};
use tokio::sync::oneshot;

const HOOK_PORT: u16 = 17442;
#[cfg(target_os = "windows")]
const COPILOT_DAEMON_PORT: u16 = 17443;
#[cfg(not(target_os = "windows"))]
const HUB_URL: &str = "https://onionmint.com";
const LOCAL_PROXY_PORTS: [u16; 9] = [
    11434, 11442, 11443, 11444, 11445, 11446, 11447, 11448, 11449,
];

fn is_loopback_proxy_url(raw: &str) -> bool {
    let Ok(url) = reqwest::Url::parse(raw.trim()) else {
        return false;
    };
    url.scheme() == "http"
        && matches!(url.host_str(), Some("localhost" | "127.0.0.1"))
        && url.username().is_empty()
        && url.password().is_none()
        && url.path() == "/"
        && url.query().is_none()
        && url.fragment().is_none()
        && url.port().is_some_and(|p| LOCAL_PROXY_PORTS.contains(&p))
}

#[derive(Clone, Default)]
struct IslandSharedState {
    pending_permissions: Arc<Mutex<HashMap<String, oneshot::Sender<String>>>>,
    paused: Arc<Mutex<bool>>,
    runner: Arc<Mutex<Option<Running>>>,
    hooks_ready: Arc<AtomicBool>,
    voice: interrupt::Voice,
    shortcut_ready: Arc<AtomicBool>,
    shortcut_down: Arc<AtomicBool>,
    chat: Arc<Mutex<interrupt::Chat>>,
    stopped_runs: Arc<Mutex<interrupt::Stops<String>>>,
    overlay_gen: Arc<AtomicU64>,
    island_dodged: Arc<AtomicBool>,
    pending_studio_nav: Arc<Mutex<Option<serde_json::Value>>>,
    shutting_down: Arc<AtomicBool>,
    tray_spawn_lock: Arc<tokio::sync::Mutex<()>>,
    tray_child: Arc<Mutex<Option<std::process::Child>>>,
    #[cfg(target_os = "windows")]
    copilot_daemon: Arc<Mutex<Option<std::process::Child>>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ClusterInfo {
    pub proxy_url: String,
    pub proxy_port: u16,
    pub connected: bool,
    pub route_label: String,
    pub route_generation: String,
    pub models: Vec<ModelEntry>,
    pub loaded_models: Vec<String>,
    pub hook_port: u16,
    pub platform: String,
    pub engine_ready: bool,
    pub hooks_ready: bool,
    pub shortcut_ready: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelEntry {
    pub id: String,
    pub name: String,
    pub supports_vision: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ExtractedFilePayload {
    pub name: String,
    pub path: String,
    pub kind: String, // "pdf" | "image" | "code" | "doc"
    pub size_bytes: u64,
    pub text_content: String,
    pub image_data_url: Option<String>,
    pub summary_hint: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentStepEvent {
    pub run_id: Option<String>,
    pub project: String,
    pub agent: String,
    pub step: u32,
    pub total: u32,
    pub title: String,
    pub status: String, // "running" | "done"
    pub detail: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PermissionPromptEvent {
    pub id: String,
    pub run_id: Option<String>,
    pub project: String,
    pub agent: String,
    pub command: String,
    pub reason: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentDoneEvent {
    pub run_id: Option<String>,
    pub project: String,
    pub agent: String,
    pub outcome: Option<String>,
    pub summary: String,
    pub last_command: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
struct DodgeEvent {
    #[serde(default)]
    x: i32,
    #[serde(default)]
    y: i32,
    #[serde(default)]
    reset: bool,
}

fn dodge_island_if_blocking(
    app: &AppHandle,
    shared: &IslandSharedState,
    x: i32,
    y: i32,
    reset: bool,
) {
    let Some(win) = app.get_webview_window("island") else {
        return;
    };
    let Ok(Some(monitor)) = win.current_monitor().or_else(|_| win.primary_monitor()) else {
        return;
    };
    let Ok(pos) = win.outer_position() else {
        return;
    };
    let Ok(size) = win.outer_size() else {
        return;
    };
    let scale = monitor.scale_factor();
    let mon_pos = monitor.position();
    let mon_size = monitor.size();
    let center_x = mon_pos.x + ((mon_size.width as i32 - size.width as i32) / 2);
    let top_y = mon_pos.y + (6.0 * scale).round() as i32;

    if reset {
        shared.island_dodged.store(false, Ordering::Release);
        let _ = win.set_position(PhysicalPosition::new(center_x, top_y));
        let logical_bottom = (size.height as f64 / scale) + 6.0;
        let _ = app.emit_to("overlay", "island:overlay-anchor", logical_bottom);
        return;
    }

    let pad = (26.0 * scale).round() as i32;
    let overlaps = x >= (pos.x - pad)
        && x <= (pos.x + size.width as i32 + pad)
        && y >= (pos.y - pad)
        && y <= (pos.y + size.height as i32 + pad);
    if overlaps {
        // Glide Island cleanly to bottom-center above the Windows taskbar so top-center bars (Spotify/VS Code/Chrome) are 100% clickable!
        shared.island_dodged.store(true, Ordering::Release);
        let bottom_margin = (68.0 * scale).round() as i32;
        let dodge_y = mon_pos.y + (mon_size.height as i32 - size.height as i32 - bottom_margin).max(top_y + 180);
        let _ = win.set_position(PhysicalPosition::new(center_x, dodge_y));
        let logical_anchor = (dodge_y - mon_pos.y) as f64 / scale;
        let _ = app.emit_to("overlay", "island:overlay-anchor", logical_anchor);
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OverlayTarget {
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
    pub cx: f64,
    pub cy: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OverlayEvent {
    pub run_id: Option<String>,
    pub active: bool,
    pub mode: String,
    pub label: Option<String>,
    pub target: Option<OverlayTarget>,
    pub ripple: Option<bool>,
    pub screen_w: Option<f64>,
    pub screen_h: Option<f64>,
    pub island_bottom_y: Option<f64>,
}

fn ensure_overlay_window(app: &AppHandle) -> Option<tauri::WebviewWindow> {
    if let Some(win) = app.get_webview_window("overlay") {
        return Some(win);
    }
    let built = tauri::WebviewWindowBuilder::new(
        app,
        "overlay",
        tauri::WebviewUrl::App("index.html?overlay=1".into()),
    )
    .title("OnionMint Overlay")
    .transparent(true)
    .decorations(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .shadow(false)
    .resizable(false)
    .focused(false)
    .visible(false)
    .build()
    .ok()?;

    if let Some(mon) = app
        .get_webview_window("island")
        .and_then(|w| w.current_monitor().ok().flatten())
        .or_else(|| built.primary_monitor().ok().flatten())
    {
        let _ = built.set_position(*mon.position());
        let _ = built.set_size(*mon.size());
    }
    let _ = built.set_ignore_cursor_events(true);
    let _ = built.set_focusable(false);
    Some(built)
}

fn push_overlay_event(app: &AppHandle, shared: &IslandSharedState, mut ev: OverlayEvent) {
    let gen = shared.overlay_gen.fetch_add(1, Ordering::AcqRel) + 1;
    let Some(overlay) = ensure_overlay_window(app) else {
        return;
    };

    if let Some(mon) = app
        .get_webview_window("island")
        .and_then(|w| w.current_monitor().ok().flatten())
        .or_else(|| overlay.primary_monitor().ok().flatten())
    {
        let scale = mon.scale_factor().max(0.5);
        let mon_pos = mon.position();
        let mon_size = mon.size();
        let logical_w = mon_size.width as f64 / scale;
        let logical_h = mon_size.height as f64 / scale;

        let _ = overlay.set_position(*mon_pos);
        let _ = overlay.set_size(*mon_size);

        // Convert incoming physical Win32 screen coordinates into CSS logical coordinates
        if let Some(ref mut t) = ev.target {
            t.x = (t.x - mon_pos.x as f64) / scale;
            t.y = (t.y - mon_pos.y as f64) / scale;
            t.w /= scale;
            t.h /= scale;
            t.cx = (t.cx - mon_pos.x as f64) / scale;
            t.cy = (t.cy - mon_pos.y as f64) / scale;
        }
        ev.screen_w = Some(logical_w);
        ev.screen_h = Some(logical_h);

        if ev.island_bottom_y.is_none() {
            let bottom = app
                .get_webview_window("island")
                .and_then(|w| w.outer_size().ok())
                .map(|sz| (sz.height as f64 / scale) + 6.0)
                .unwrap_or(62.0);
            ev.island_bottom_y = Some(bottom);
        }
    }

    if ev.active && ev.mode != "idle" {
        let _ = overlay.set_ignore_cursor_events(true);
        let _ = overlay.set_focusable(false);
        let _ = overlay.show();
        if let Some(isl) = app.get_webview_window("island") {
            let _ = isl.set_always_on_top(true);
        }
        let _ = app.emit_to("overlay", "island:overlay", ev);
    } else {
        let _ = app.emit_to("overlay", "island:overlay", ev);
        let app_bg = app.clone();
        let gen_ref = shared.overlay_gen.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(300));
            if gen_ref.load(Ordering::Acquire) == gen {
                if let Some(ov) = app_bg.get_webview_window("overlay") {
                    let _ = ov.hide();
                }
            }
        });
    }
}

fn clear_overlay(app: &AppHandle, shared: &IslandSharedState) {
    push_overlay_event(
        app,
        shared,
        OverlayEvent {
            run_id: None,
            active: false,
            mode: "idle".into(),
            label: None,
            target: None,
            ripple: None,
            screen_w: None,
            screen_h: None,
            island_bottom_y: None,
        },
    );
}

#[tauri::command]
fn set_overlay_state(
    app: AppHandle,
    state: State<'_, IslandSharedState>,
    event: OverlayEvent,
) -> Result<(), String> {
    push_overlay_event(&app, &state, event);
    Ok(())
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatMessageInput {
    pub role: String,
    pub content: serde_json::Value,
}

#[tauri::command]
fn resize_island(
    app: AppHandle,
    width: f64,
    height: f64,
    focus_window: Option<bool>,
) -> Result<(), String> {
    let win = app
        .get_webview_window("island")
        .ok_or_else(|| "island window not found".to_string())?;

    let monitor = win
        .current_monitor()
        .map_err(|e| e.to_string())?
        .or_else(|| win.primary_monitor().ok().flatten())
        .ok_or_else(|| "no monitor found".to_string())?;

    let scale = monitor.scale_factor();
    let mon_pos = monitor.position();
    let mon_size = monitor.size();

    let phys_w = (width * scale).round() as u32;
    let phys_h = (height * scale).round() as u32;
    let x = mon_pos.x + ((mon_size.width as i32 - phys_w as i32) / 2);

    // On macOS hug the top bezel/notch; on Windows 11 float crisply 6 logical px below top edge
    #[cfg(target_os = "macos")]
    let top_margin = 0;
    #[cfg(not(target_os = "macos"))]
    let top_margin = (6.0 * scale).round() as i32;

    let top_y = mon_pos.y + top_margin;
    let dodged = app
        .try_state::<IslandSharedState>()
        .map(|s| s.island_dodged.load(Ordering::Acquire))
        .unwrap_or(false);
    let y = if dodged {
        let bottom_margin = (68.0 * scale).round() as i32;
        mon_pos.y + (mon_size.height as i32 - phys_h as i32 - bottom_margin).max(top_y + 180)
    } else {
        top_y
    };

    win.set_size(PhysicalSize::new(phys_w, phys_h))
        .map_err(|e| e.to_string())?;
    win.set_position(PhysicalPosition::new(x, y))
        .map_err(|e| e.to_string())?;
    let logical_anchor = if dodged {
        (y - mon_pos.y) as f64 / scale
    } else {
        height + 6.0
    };
    let _ = app.emit_to("overlay", "island:overlay-anchor", logical_anchor);

    if focus_window.unwrap_or(false) {
        let _ = win.set_focus();
    }
    Ok(())
}

#[tauri::command]
fn get_platform() -> String {
    #[cfg(target_os = "macos")]
    {
        "macos".to_string()
    }
    #[cfg(target_os = "windows")]
    {
        "windows".to_string()
    }
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        "linux".to_string()
    }
}

#[tauri::command]
async fn discover_onionmint_cluster(
    app: AppHandle,
    state: State<'_, IslandSharedState>,
) -> Result<ClusterInfo, String> {
    let mut route_label = "Tray offline or outdated".to_string();
    let mut route_generation = String::new();
    let mut loaded_models = Vec::new();
    let mut models = vec![ModelEntry {
        id: "auto".into(),
        name: "Auto".into(),
        supports_vision: false,
    }];
    let mut port = 0;
    let mut base = String::new();
    let mut connected = false;
    #[cfg(target_os = "windows")]
    let engine_ready =
        find_three_controller_runner().is_some() || find_onionmint_tray_exe(Some(&app)).is_some();
    #[cfg(not(target_os = "windows"))]
    let engine_ready = false;
    #[cfg(target_os = "windows")]
    let detected = route::find(&LOCAL_PROXY_PORTS, None).await;
    #[cfg(not(target_os = "windows"))]
    let detected = find_live_loopback_port("").map(|port| route::Route {
        port,
        label: "Local endpoint".into(),
        generation: String::new(),
    });
    if let Some(r) = detected {
        route_generation = r.generation;
        port = r.port;
        base = format!("http://127.0.0.1:{port}");
        if let Ok(res) = route::client(4200)?
            .get(format!("{base}/v1/models"))
            .header("X-OnionMint-Route-Generation", &route_generation)
            .send()
            .await
        {
            if res.status().is_success() {
                if let Ok(json) = res.json::<serde_json::Value>().await {
                    if let Some(data) = json["data"].as_array() {
                        for item in data {
                            if let Some(id) = item["id"].as_str() {
                                if id.is_empty()
                                    || id.contains("@room:")
                                    || id.contains("ergo-1.1t")
                                    || id.ends_with("-lamq")
                                    || id == "auto"
                                {
                                    continue;
                                }
                                let name = match id {
                                    "qwen3-vl-4b" => "Qwen3 VL · Fast vision",
                                    "ui-tars-7b" => "UI-TARS · Desktop vision",
                                    _ => id,
                                };
                                models.push(ModelEntry {
                                    id: id.into(),
                                    name: item["name"].as_str().unwrap_or(name).into(),
                                    supports_vision: item["supports_vision"]
                                        .as_bool()
                                        .unwrap_or_else(|| {
                                            id.contains("-vl")
                                                || id.contains("vision")
                                                || id.contains("ui-tars")
                                        }),
                                });
                            }
                        }
                        connected = models.len() > 1 || data.iter().any(|m| m["id"] == "auto");
                    }
                    if let Some(loaded) = json["loaded_models"].as_array() {
                        loaded_models = loaded
                            .iter()
                            .filter_map(|m| m.as_str().or(m["model_id"].as_str()).map(String::from))
                            .collect();
                    }
                }
            }
        }
        route_label = if connected {
            r.label
        } else {
            format!("{} · catalog unavailable", r.label)
        };
    }
    Ok(ClusterInfo {
        proxy_url: base,
        proxy_port: port,
        connected,
        route_label,
        route_generation,
        models,
        loaded_models,
        hook_port: HOOK_PORT,
        platform: get_platform(),
        engine_ready,
        hooks_ready: state.hooks_ready.load(Ordering::Acquire),
        shortcut_ready: state.shortcut_ready.load(Ordering::Acquire),
    })
}

fn extract_pdf_text_local(path: &Path) -> Result<String, String> {
    let doc = lopdf::Document::load(path).map_err(|e| format!("PDF read error: {}", e))?;
    let pages = doc.get_pages();
    let mut page_nums: Vec<u32> = pages.keys().copied().collect();
    page_nums.sort();
    let mut out = String::new();
    for pn in page_nums.into_iter().take(40) {
        if let Ok(txt) = doc.extract_text(&[pn]) {
            let trimmed = txt.trim();
            if !trimmed.is_empty() {
                out.push_str(&format!("--- Page {} ---\n{}\n\n", pn, trimmed));
            }
        }
    }
    if out.trim().is_empty() {
        Ok(
            "(PDF contained scanned/non-text pages — attach a screenshot or image for vision Q&A)"
                .to_string(),
        )
    } else {
        Ok(out)
    }
}

#[tauri::command]
async fn extract_local_file(app: AppHandle, path: String) -> Result<ExtractedFilePayload, String> {
    let p = Path::new(&path);
    if !p.exists() {
        return Err(format!("File not found: {}", path));
    }
    let name = p
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("file")
        .to_string();
    let meta = std::fs::metadata(p).map_err(|e| e.to_string())?;
    let size_bytes = meta.len();
    let ext = p
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();

    let _ = app.emit(
        "island:file-progress",
        serde_json::json!({ "name": &name, "stage": "reading", "percent": 15 }),
    );
    tokio::time::sleep(Duration::from_millis(120)).await;

    let (kind, text_content, image_data_url, summary_hint) = match ext.as_str() {
        "pdf" => {
            let _ = app.emit(
                "island:file-progress",
                serde_json::json!({ "name": &name, "stage": "reading", "percent": 55 }),
            );
            let path_owned = path.clone();
            let extracted =
                tokio::task::spawn_blocking(move || extract_pdf_text_local(Path::new(&path_owned)))
                    .await
                    .map_err(|e| e.to_string())??;
            let capped: String = extracted.chars().take(12000).collect();
            let hint = format!("PDF extracted locally in RAM ({} chars)", capped.len());
            ("pdf".to_string(), capped, None, hint)
        }
        "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp" => {
            let _ = app.emit(
                "island:file-progress",
                serde_json::json!({ "name": &name, "stage": "reading", "percent": 60 }),
            );
            let bytes = std::fs::read(p).map_err(|e| e.to_string())?;
            if bytes.len() > 12 * 1024 * 1024 {
                return Err("Image larger than 12 MB".to_string());
            }
            let mime = match ext.as_str() {
                "jpg" | "jpeg" => "image/jpeg",
                "webp" => "image/webp",
                "gif" => "image/gif",
                "bmp" => "image/bmp",
                _ => "image/png",
            };
            let b64 = BASE64.encode(&bytes);
            let data_url = format!("data:{};base64,{}", mime, b64);
            let hint = format!(
                "Image ready in volatile RAM ({:.1} KB)",
                bytes.len() as f64 / 1024.0
            );
            ("image".to_string(), String::new(), Some(data_url), hint)
        }
        "ts" | "tsx" | "js" | "jsx" | "py" | "rs" | "cs" | "go" | "java" | "cpp" | "c" | "h"
        | "json" | "toml" | "yaml" | "yml" | "html" | "css" | "sql" | "sh" | "ps1" => {
            let raw = std::fs::read_to_string(p).map_err(|e| e.to_string())?;
            let capped: String = raw.chars().take(12000).collect();
            let hint = format!("Code file loaded locally ({} chars)", capped.len());
            ("code".to_string(), capped, None, hint)
        }
        _ => {
            let bytes = std::fs::read(p).map_err(|e| e.to_string())?;
            let raw = String::from_utf8_lossy(&bytes).to_string();
            let capped: String = raw.chars().take(12000).collect();
            let hint = format!("Document loaded locally ({} chars)", capped.len());
            ("doc".to_string(), capped, None, hint)
        }
    };

    let _ = app.emit(
        "island:file-progress",
        serde_json::json!({ "name": &name, "stage": "ready", "percent": 100 }),
    );

    Ok(ExtractedFilePayload {
        name,
        path,
        kind,
        size_bytes,
        text_content,
        image_data_url,
        summary_hint,
    })
}

fn tray_token_path() -> Option<std::path::PathBuf> {
    #[cfg(target_os = "windows")]
    {
        std::env::var_os("LOCALAPPDATA")
            .filter(|v| !v.is_empty())
            .map(std::path::PathBuf::from)
            .or_else(|| {
                std::env::var_os("USERPROFILE")
                    .filter(|v| !v.is_empty())
                    .map(|p| std::path::PathBuf::from(p).join("AppData").join("Local"))
            })
            .map(|base| base.join("OnionMint").join("tray_ui.token"))
    }
    #[cfg(not(target_os = "windows"))]
    {
        std::env::var_os("XDG_DATA_HOME")
            .filter(|v| !v.is_empty())
            .map(std::path::PathBuf::from)
            .or_else(|| {
                std::env::var_os("HOME")
                    .filter(|v| !v.is_empty())
                    .map(|p| std::path::PathBuf::from(p).join(".local").join("share"))
            })
            .map(|base| base.join("OnionMint").join("tray_ui.token"))
    }
}

fn load_tray_ui_token_from(path: &Path) -> Result<String, String> {
    let raw = std::fs::read_to_string(path)
        .map_err(|e| format!("Tray control token unavailable: {}", e))?;
    let trimmed = raw.trim();
    if trimmed.len() != 64 || !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("Invalid tray control token format.".into());
    }
    Ok(trimmed.to_string())
}

fn load_tray_ui_token() -> Result<String, String> {
    let path = tray_token_path()
        .ok_or_else(|| "Unable to resolve OnionMint tray token directory.".to_string())?;
    load_tray_ui_token_from(&path)
}

async fn probe_tray_control_port(client: &reqwest::Client, port: u16) -> Option<u16> {
    let url = format!("http://127.0.0.1:{port}/health");
    let resp = client.get(url).send().await.ok()?.error_for_status().ok()?;
    let json: serde_json::Value = resp.json().await.ok()?;
    if json["proxy"] == "onionmint-tray"
        && json["port"].as_u64().map_or(true, |p| p == port as u64)
    {
        Some(port)
    } else {
        None
    }
}

async fn find_tray_control_port() -> Option<u16> {
    use futures_util::{stream::FuturesOrdered, StreamExt};
    let client = route::client(420).ok()?;
    let mut probes: FuturesOrdered<_> = LOCAL_PROXY_PORTS
        .iter()
        .map(|&port| probe_tray_control_port(&client, port))
        .collect();
    while let Some(candidate) = probes.next().await {
        if candidate.is_some() {
            return candidate;
        }
    }
    None
}

async fn resolve_tray_control_port(app: Option<&AppHandle>) -> Result<u16, String> {
    if let Some(port) = find_tray_control_port().await {
        return Ok(port);
    }
    #[cfg(target_os = "windows")]
    if let Some(a) = app {
        if let Some(port) = ensure_local_proxy_running(a, "").await {
            return Ok(port);
        }
    }
    #[cfg(not(target_os = "windows"))]
    let _ = app;
    Err("Tray control service is offline.".into())
}

fn build_studio_nav_payload(section: &str, step: Option<u32>) -> serde_json::Value {
    serde_json::json!({
        "view": section,
        "step": step,
    })
}

fn merge_tray_action_payload(
    action: &str,
    payload: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let act = action.trim();
    if act.is_empty() {
        return Err("Tray action must not be empty.".into());
    }
    let mut map = match payload {
        None | Some(serde_json::Value::Null) => serde_json::Map::new(),
        Some(serde_json::Value::Object(m)) => m,
        Some(_) => return Err("Tray action payload must be a JSON object.".into()),
    };
    map.insert("action".into(), serde_json::Value::String(act.to_string()));
    Ok(serde_json::Value::Object(map))
}

async fn parse_tray_response(resp: reqwest::Response) -> Result<serde_json::Value, String> {
    let status = resp.status();
    let text = resp.text().await.unwrap_or_default();
    let parsed = serde_json::from_str::<serde_json::Value>(&text).ok();
    if !status.is_success() {
        let msg = parsed
            .as_ref()
            .and_then(|v| {
                v["error"]["message"]
                    .as_str()
                    .or_else(|| v["error"].as_str())
            })
            .map(String::from)
            .unwrap_or_else(|| {
                if text.trim().is_empty() {
                    format!("Tray returned HTTP {}", status)
                } else {
                    text.chars().take(240).collect()
                }
            });
        return Err(msg);
    }
    parsed.ok_or_else(|| "Invalid JSON response from Tray.".to_string())
}

fn ensure_studio_window(app: &AppHandle) -> Option<tauri::WebviewWindow> {
    if let Some(win) = app.get_webview_window("studio") {
        return Some(win);
    }
    tauri::WebviewWindowBuilder::new(
        app,
        "studio",
        tauri::WebviewUrl::App("index.html?view=studio".into()),
    )
    .title("OnionMint")
    .inner_size(1120.0, 740.0)
    .min_inner_size(860.0, 600.0)
    .resizable(true)
    .decorations(true)
    .transparent(false)
    .always_on_top(false)
    .skip_taskbar(false)
    .center()
    .visible(true)
    .build()
    .ok()
}

fn open_studio_window_impl(
    app: &AppHandle,
    section: Option<String>,
    step: Option<u32>,
) -> Result<(), String> {
    let win = ensure_studio_window(app)
        .ok_or_else(|| "Unable to open OnionMint Studio window.".to_string())?;
    let _ = win.unminimize();
    let _ = win.show();
    let _ = win.set_focus();
    if let Some(s) = section {
        let trimmed = s.trim();
        if !trimmed.is_empty() {
            let payload = build_studio_nav_payload(trimmed, step);
            if let Some(shared) = app.try_state::<IslandSharedState>() {
                if let Ok(mut pending) = shared.pending_studio_nav.lock() {
                    *pending = Some(payload.clone());
                }
            }
            let _ = app.emit("studio:navigate", payload);
        }
    }
    Ok(())
}

#[tauri::command]
fn open_studio_window(
    app: AppHandle,
    section: Option<String>,
    step: Option<u32>,
) -> Result<(), String> {
    open_studio_window_impl(&app, section, step)
}

#[tauri::command]
fn take_pending_studio_nav(state: State<'_, IslandSharedState>) -> Option<serde_json::Value> {
    state
        .pending_studio_nav
        .lock()
        .ok()
        .and_then(|mut pending| pending.take())
}

#[tauri::command]
fn toggle_island_window(app: AppHandle) -> Result<(), String> {
    if let Some(win) = app.get_webview_window("island") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
    let _ = app.emit("island:toggle-expand", true);
    Ok(())
}

#[tauri::command]
async fn tray_get_state(app: AppHandle) -> Result<serde_json::Value, String> {
    let port = resolve_tray_control_port(Some(&app)).await?;
    let token = load_tray_ui_token()?;
    let client = route::client(5000)?;
    let resp = client
        .get(format!("http://127.0.0.1:{port}/_tray/state"))
        .header("X-OnionMint-Tray-Token", token)
        .send()
        .await
        .map_err(|e| format!("Failed to reach Tray state: {}", e))?;
    parse_tray_response(resp).await
}

async fn tray_send_action_inner(
    app: Option<&AppHandle>,
    action: String,
    payload: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let body = merge_tray_action_payload(&action, payload)?;
    let port = resolve_tray_control_port(app).await?;
    let token = load_tray_ui_token()?;
    let client = route::client(30000)?;
    let resp = client
        .post(format!("http://127.0.0.1:{port}/_tray/action"))
        .header("X-OnionMint-Tray-Token", token)
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("Failed to send Tray action: {}", e))?;
    parse_tray_response(resp).await
}

#[tauri::command]
async fn tray_send_action(
    app: AppHandle,
    action: String,
    payload: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    tray_send_action_inner(Some(&app), action, payload).await
}

#[tauri::command]
async fn tray_get_snippet(tool: String, reveal: bool) -> Result<serde_json::Value, String> {
    let kind = match tool.trim().to_ascii_lowercase().as_str() {
        "cursor" => "cursor",
        "vscode" => "vscode",
        "claude" => "claude",
        "python" => "python",
        "js" => "js",
        other => return Err(format!("Unsupported snippet tool: {}", other)),
    };
    let port = resolve_tray_control_port(None).await?;
    let token = load_tray_ui_token()?;
    let rev = if reveal { "1" } else { "0" };
    let client = route::client(5000)?;
    let resp = client
        .get(format!(
            "http://127.0.0.1:{port}/_tray/snippets?tool={kind}&reveal={rev}"
        ))
        .header("X-OnionMint-Tray-Token", token)
        .send()
        .await
        .map_err(|e| format!("Failed to fetch snippet: {}", e))?;
    parse_tray_response(resp).await
}

#[tauri::command]
async fn tray_get_logs(
    limit: Option<u32>,
    filter: Option<String>,
) -> Result<serde_json::Value, String> {
    let lim = limit.unwrap_or(120).clamp(1, 500);
    let flt = match filter
        .as_deref()
        .unwrap_or("all")
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "all" => "all",
        "pipeline" => "pipeline",
        "errors" => "errors",
        "tunnel" => "tunnel",
        "gpu" => "gpu",
        other => return Err(format!("Unsupported log filter: {}", other)),
    };
    let port = resolve_tray_control_port(None).await?;
    let token = load_tray_ui_token()?;
    let client = route::client(5000)?;
    let resp = client
        .get(format!(
            "http://127.0.0.1:{port}/_tray/logs?limit={lim}&filter={flt}"
        ))
        .header("X-OnionMint-Tray-Token", token)
        .send()
        .await
        .map_err(|e| format!("Failed to fetch logs: {}", e))?;
    parse_tray_response(resp).await
}

#[cfg(target_os = "windows")]
async fn ensure_local_proxy_running(app: &AppHandle, preferred_url: &str) -> Option<u16> {
    let pinned = preferred_url
        .rsplit(':')
        .next()
        .and_then(|p| p.trim_end_matches('/').parse().ok());
    if let Some(found) = route::find(&LOCAL_PROXY_PORTS, pinned).await {
        return Some(found.port);
    }
    if pinned.is_some() {
        return None;
    }
    let shared = app.try_state::<IslandSharedState>();
    if shared
        .as_ref()
        .is_some_and(|s| s.shutting_down.load(Ordering::Acquire))
    {
        return None;
    }
    let spawn_lock = shared.as_ref().map(|s| s.tray_spawn_lock.clone());
    let _guard = match spawn_lock {
        Some(ref m) => Some(m.lock().await),
        None => None,
    };

    if let Some(found) = route::find(&LOCAL_PROXY_PORTS, None).await {
        return Some(found.port);
    }
    if let Some(ctrl_port) = find_tray_control_port().await {
        return Some(ctrl_port);
    }
    if shared
        .as_ref()
        .is_some_and(|s| s.shutting_down.load(Ordering::Acquire))
    {
        return None;
    }

    let mut already_running = false;
    if let Some(ref s) = shared {
        if let Ok(mut slot) = s.tray_child.lock() {
            if let Some(existing) = slot.as_mut() {
                if existing.try_wait().ok().flatten().is_none() {
                    already_running = true;
                } else {
                    *slot = None;
                }
            }
        }
    }

    if !already_running {
        let exe = find_onionmint_tray_exe(Some(app))?;
        use std::os::windows::process::CommandExt;
        let child = std::process::Command::new(exe)
            .args([
                "--headless",
                "--parent-pid",
                &std::process::id().to_string(),
            ])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(0x08000000)
            .spawn()
            .ok()?;
        if let Some(ref s) = shared {
            if let Ok(mut slot) = s.tray_child.lock() {
                *slot = Some(child);
            }
        }
    }

    let end = tokio::time::Instant::now() + Duration::from_secs(6);
    while tokio::time::Instant::now() < end {
        if shared
            .as_ref()
            .is_some_and(|s| s.shutting_down.load(Ordering::Acquire))
        {
            return None;
        }
        tokio::time::sleep(Duration::from_millis(180)).await;
        if let Some(port) = find_tray_control_port().await {
            return Some(port);
        }
        if let Some(found) = route::find(&LOCAL_PROXY_PORTS, None).await {
            return Some(found.port);
        }
    }
    None
}

#[cfg(not(target_os = "windows"))]
fn find_live_loopback_port(preferred_url: &str) -> Option<u16> {
    let preferred_port = preferred_url
        .rsplit(':')
        .next()
        .and_then(|s| s.trim_end_matches('/').parse::<u16>().ok());
    let probe = |p: u16| -> bool {
        std::net::TcpStream::connect_timeout(
            &std::net::SocketAddr::from(([127, 0, 0, 1], p)),
            Duration::from_millis(120),
        )
        .is_ok()
    };
    if let Some(p) = preferred_port {
        if LOCAL_PROXY_PORTS.contains(&p) && probe(p) {
            return Some(p);
        }
    }
    for p in LOCAL_PROXY_PORTS {
        if probe(p) {
            return Some(p);
        }
    }
    None
}

#[tauri::command]
fn cancel_chat(state: State<'_, IslandSharedState>, request_id: String) {
    if let Ok(mut chat) = state.chat.lock() {
        chat.cancel(request_id);
    }
}

#[tauri::command]
async fn stream_chat_completion(
    app: AppHandle,
    state: State<'_, IslandSharedState>,
    proxy_url: String,
    route_generation: String,
    model: String,
    messages: Vec<ChatMessageInput>,
    request_id: String,
    local_only: Option<bool>,
) -> Result<String, String> {
    if !proxy_url.is_empty() && !is_loopback_proxy_url(&proxy_url) {
        return Err("Choose a local Tray endpoint.".into());
    }
    if *state.paused.lock().map_err(|e| e.to_string())? {
        return Err("Island is paused.".into());
    }
    let rx = state
        .chat
        .lock()
        .map_err(|e| e.to_string())?
        .begin(request_id.clone())?;
    if *state.paused.lock().map_err(|e| e.to_string())? {
        state
            .chat
            .lock()
            .map_err(|e| e.to_string())?
            .cancel(request_id);
        return Err("Island is paused.".into());
    }
    let result = tokio::select! {
        biased;
        _=rx=>Err("Chat stopped.".to_string()),
        res=chat_inner(app,proxy_url,route_generation,model,messages,request_id.clone(),local_only)=>res,
    };
    if let Ok(mut chat) = state.chat.lock() {
        chat.end(&request_id);
    }
    result
}

async fn chat_inner(
    app: AppHandle,
    proxy_url: String,
    route_generation: String,
    model: String,
    messages: Vec<ChatMessageInput>,
    request_id: String,
    local_only: Option<bool>,
) -> Result<String, String> {
    // Detect attached local files/images automatically so file payloads ALWAYS enforce strict local/LAN-only mode!
    let contains_local_file = messages.iter().any(|m| {
        let s = m.content.to_string();
        s.contains("Attached local file")
            || s.contains("Attached local image")
            || s.contains("\"image_url\"")
    });
    let enforce_local_only = local_only.unwrap_or(false) || contains_local_file;

    #[cfg(target_os = "windows")]
    if !is_loopback_proxy_url(&proxy_url) || !route::valid_generation(&route_generation) {
        return Err("No matching Tray route. Refresh before sending.".into());
    }
    if model.to_lowercase().contains("@room:") {
        return Err("Select the room in Tray.".into());
    }
    #[cfg(target_os = "windows")]
    let port = ensure_local_proxy_running(&app, &proxy_url).await;
    #[cfg(not(target_os = "windows"))]
    let port = find_live_loopback_port(&proxy_url);
    let resolved_base = format!(
        "http://127.0.0.1:{}",
        port.ok_or("Tray unavailable. Chat cannot be sent without an active proxy.")?
    );
    let endpoint = format!("{}/v1/chat/completions", resolved_base);

    let client = route::client(180000)?;

    // Defense-in-depth: before sending any local file payload to the local proxy, verify via instant offline-safe
    // /health preflight that the running proxy advertises X-OnionMint-Local-Only-Capable: 1!
    if enforce_local_only {
        let cap_resp = client
            .get(format!("{}/health", resolved_base))
            .timeout(Duration::from_secs(3))
            .send()
            .await
            .map_err(|e| format!("Local proxy preflight failed (file NOT sent): {}", e))?;
        let capable = cap_resp
            .headers()
            .get("x-onionmint-local-only-capable")
            .and_then(|v| v.to_str().ok())
            .map(|v| v.trim() == "1")
            .unwrap_or(false);
        if !capable {
            return Err(
                "Strict local-only privacy guard: the running local proxy does not support local-only file enforcement yet. Restart/update OnionMint Tray so your local file is never forwarded remotely."
                    .to_string(),
            );
        }
    }

    // Resolve "auto" Smart Router for private Chat / File Q&A:
    // Image attached -> Vision model (ui-tars-7b); PDF/Code/Complex -> flagship-35b-moe; Quick chat -> starter-3b!
    let effective_model = if model.trim().is_empty() || model.eq_ignore_ascii_case("auto") {
        let has_image = messages
            .iter()
            .any(|m| m.content.to_string().contains("\"image_url\""));
        let total_chars: usize = messages.iter().map(|m| m.content.to_string().len()).sum();
        if has_image {
            "ui-tars-7b".to_string()
        } else if total_chars > 320 {
            "flagship-35b-moe".to_string()
        } else {
            "starter-3b".to_string()
        }
    } else {
        model.clone()
    };

    let mut payload = serde_json::json!({
        "model": effective_model,
        "stream": true,
        "max_tokens": 512,
        "temperature": 0.2,
        "messages": messages,
    });
    if enforce_local_only {
        payload["local_only"] = serde_json::Value::Bool(true);
    }

    let mut req_builder = client
        .post(&endpoint)
        .header("X-OnionMint-Route-Generation", route_generation)
        .header("Content-Type", "application/json");
    if enforce_local_only {
        req_builder = req_builder.header("X-OnionMint-Local-Only", "1");
    }
    let resp = req_builder
        .json(&payload)
        .send()
        .await
        .map_err(|e| format!("Proxy connection failed: {}", e))?;

    if !resp.status().is_success() {
        let code = resp.status();
        let err_txt = resp.text().await.unwrap_or_default();
        if code.as_u16() == 403 && err_txt.contains("local_only_no_lan_worker") {
            return Err(
                "Strict local-only privacy guard: no local or Direct LAN GPU worker is online. Your local file was NOT sent to any remote server."
                    .into(),
            );
        }
        return Err(match code.as_u16() {
            409 => "Route changed. Refresh Tray, then start a new conversation.".into(),
            401 | 403 => "Access denied. Check your account and room in Tray.".into(),
            429 | 503 => "The selected pool is busy or unavailable. Check Tray.".into(),
            _ => format!(
                "HTTP {}: {}",
                code,
                err_txt.chars().take(180).collect::<String>()
            ),
        });
    }

    reply::read_response(resp, Duration::from_secs(75), |text| {
        let _ = app.emit(
            "island:chat-delta",
            serde_json::json!({"request_id":&request_id,"delta":text}),
        );
    })
    .await
}

#[tauri::command]
async fn prewarm_model(
    proxy_url: String,
    route_generation: String,
    model: String,
) -> Result<serde_json::Value, String> {
    let base = if !is_loopback_proxy_url(&proxy_url) {
        return Err("No local OnionMint proxy detected".to_string());
    } else {
        proxy_url.trim_end_matches('/').to_string()
    };
    if cfg!(target_os = "windows") && !route::valid_generation(&route_generation)
        || model.to_lowercase().contains("@room:")
    {
        return Err("Select the active Tray route before loading a model.".into());
    }
    let client = route::client(20000)?;
    let resp = client
        .post(format!("{}/v1/models/load", base))
        .header("X-OnionMint-Route-Generation", route_generation)
        .json(&serde_json::json!({ "model_id": model }))
        .send()
        .await
        .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Model load returned HTTP {}.", resp.status()));
    }
    let val = resp
        .error_for_status()
        .map_err(|e| e.to_string())?
        .json::<serde_json::Value>()
        .await
        .map_err(|_| "Invalid model load response.")?;
    if !val.is_object()
        || val["ok"] == false
        || val["success"] == false
        || !val["error"].is_null()
        || val["status"] == "failed"
    {
        return Err("The worker declined the load request.".into());
    }
    Ok(val)
}

#[tauri::command]
async fn inspect_hf_model(
    proxy_url: String,
    route_generation: String,
    hf_repo: String,
    quant: String,
) -> Result<serde_json::Value, String> {
    #[cfg(target_os = "windows")]
    let base = if is_loopback_proxy_url(&proxy_url) && route::valid_generation(&route_generation) {
        proxy_url.trim_end_matches('/').to_string()
    } else {
        return Err("Connect to Tray before importing a model.".into());
    };
    #[cfg(not(target_os = "windows"))]
    let base = if proxy_url.is_empty() {
        HUB_URL.to_string()
    } else if is_loopback_proxy_url(&proxy_url) {
        proxy_url.trim_end_matches('/').to_string()
    } else {
        return Err("Unknown model registry.".into());
    };
    let client = route::client(30000)?;
    let resp = client
        .post(format!("{}/api/models/inspect-hf", base))
        .header("X-OnionMint-Route-Generation", route_generation)
        .json(&serde_json::json!({
            "hf_repo": hf_repo.trim(),
            "quant": if quant.trim().is_empty() { "auto" } else { quant.trim() },
            "register": true,
        }))
        .send()
        .await
        .map_err(|e| e.to_string())?;
    let status = resp.status();
    let txt = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        return Err(txt);
    }
    serde_json::from_str(&txt).map_err(|e| e.to_string())
}

#[tauri::command]
fn resolve_permission(
    state: State<'_, IslandSharedState>,
    id: String,
    decision: String,
) -> Result<bool, String> {
    let mut map = state
        .pending_permissions
        .lock()
        .map_err(|e| e.to_string())?;
    if let Some(tx) = map.remove(&id) {
        return Ok(tx.send(decision).is_ok());
    }
    Ok(false)
}

struct Running {
    id: String,
    cancelled: Arc<AtomicBool>,
    result: Option<AgentDoneEvent>,
}
fn interrupt(shared: &IslandSharedState, requested: Option<String>) {
    // Serialize an early Stop with task registration. A delayed stop for a
    // previous job cannot close the next permission dialog or kill its Tray.
    if let Ok(lock) = shared.runner.lock() {
        if let Some(ref id) = requested {
            if !id.is_empty() {
                if let Ok(mut stops) = shared.stopped_runs.lock() {
                    stops.mark(id.clone());
                }
            }
            if lock.as_ref().is_some_and(|r| r.id != *id) {
                return;
            }
            if !id.is_empty() && lock.is_none() {
                return;
            }
        }
        if let Some(active) = lock.as_ref() {
            active.cancelled.store(true, Ordering::Release);
            #[cfg(target_os = "windows")]
            cancel_warm_copilot_daemon(active.id.clone());
        }
        if let Ok(mut map) = shared.pending_permissions.lock() {
            map.clear();
        }
    }
}

#[tauri::command]
fn stop_offline_voice(state: State<'_, IslandSharedState>, discard: Option<bool>, capture_id: u64) {
    state.voice.stop(Some(capture_id), discard.unwrap_or(true));
}
#[tauri::command]
async fn listen_offline_voice(
    app: AppHandle,
    state: State<'_, IslandSharedState>,
    timeout_sec: Option<u32>,
    capture_id: u64,
    pace: Option<String>,
    short_clips: Option<bool>,
) -> Result<String, String> {
    if *state.paused.lock().map_err(|e| e.to_string())? {
        return Err("Island is paused.".into());
    }
    let lease = state.voice.begin(capture_id).await?;
    if *state.paused.lock().map_err(|e| e.to_string())? {
        return Err("Island is paused.".into());
    }
    #[cfg(target_os = "windows")]
    {
        let secs = timeout_sec.unwrap_or(10).clamp(4, 20);
        let (stop, cancel) = lease.flags();
        let pace = voice_timing::Pace::from_name(pace.as_deref());
        return tokio::task::spawn_blocking(move || {
            let _guard = lease;
            whisper_voice::listen_and_transcribe_blocking(
                app,
                stop,
                cancel,
                secs,
                capture_id,
                pace,
                short_clips.unwrap_or(false),
            )
        })
        .await
        .map_err(|e| e.to_string())?;
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (app, timeout_sec, capture_id, pace, short_clips, lease);
        Ok("__USE_WEB_SPEECH__".to_string())
    }
}

#[tauri::command]
fn stop_copilot(app: AppHandle, state: State<'_, IslandSharedState>, run_id: String) {
    interrupt(&state, Some(run_id));
    clear_overlay(&app, &state);
}

#[cfg(target_os = "windows")]
fn find_onionmint_tray_exe(app: Option<&AppHandle>) -> Option<std::path::PathBuf> {
    let mut paths = vec![];
    if let Some(app) = app {
        if let Ok(res) = app.path().resource_dir() {
            paths.push(res.join("OnionMintTray.exe"))
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            paths.push(parent.join("OnionMintTray.exe"))
        }
    }
    #[cfg(debug_assertions)]
    paths.insert(
        0,
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../dist/OnionMintTray.exe"),
    );
    paths.into_iter().find(|p| p.is_file())
}

#[cfg(target_os = "windows")]
fn cancel_warm_copilot_daemon(run_id: String) {
    std::thread::spawn(move || {
        use std::io::Write;
        use std::net::{SocketAddr, TcpStream};
        let addr = SocketAddr::from(([127, 0, 0, 1], COPILOT_DAEMON_PORT));
        if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(120)) {
            let body = serde_json::json!({ "run_id": run_id }).to_string();
            let req = format!(
                "POST /cancel HTTP/1.1\r\nHost: 127.0.0.1:{COPILOT_DAEMON_PORT}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
            let _ = stream.write_all(req.as_bytes());
        }
    });
}

#[cfg(target_os = "windows")]
fn spawn_warm_copilot_daemon_bg(shared: IslandSharedState) {
    std::thread::spawn(move || {
        use std::net::{SocketAddr, TcpStream};
        use std::os::windows::process::CommandExt;
        let addr = SocketAddr::from(([127, 0, 0, 1], COPILOT_DAEMON_PORT));
        if TcpStream::connect_timeout(&addr, Duration::from_millis(80)).is_ok() {
            return;
        }
        let Some((py_exe, repo_root)) = find_three_controller_runner() else {
            return;
        };
        let child = std::process::Command::new(py_exe)
            .current_dir(repo_root)
            .args([
                "-m",
                "onionmint.copilot_agent.daemon",
                "--port",
                &COPILOT_DAEMON_PORT.to_string(),
                "--hook-port",
                &HOOK_PORT.to_string(),
            ])
            .env("ONIONMINT_ALLOW_DIRECT_CUDA", "1")
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(0x08000000)
            .spawn();
        if let Ok(c) = child {
            if let Ok(mut slot) = shared.copilot_daemon.lock() {
                *slot = Some(c);
            }
        }
    });
}

#[cfg(target_os = "windows")]
fn shutdown_warm_copilot_daemon(shared: &IslandSharedState) {
    if let Ok(mut slot) = shared.copilot_daemon.lock() {
        if let Some(mut c) = slot.take() {
            let _ = c.kill();
            let _ = c.wait();
        }
    }
}

#[cfg(target_os = "windows")]
fn find_three_controller_runner() -> Option<(std::path::PathBuf, std::path::PathBuf)> {
    let mut roots: Vec<std::path::PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            roots.push(dir.to_path_buf());
            if let Some(p1) = dir.parent() {
                roots.push(p1.to_path_buf());
                if let Some(p2) = p1.parent() {
                    roots.push(p2.to_path_buf());
                }
            }
        }
    }
    if let Ok(home) = std::env::var("USERPROFILE") {
        roots.push(
            std::path::PathBuf::from(home)
                .join(".gemini")
                .join("antigravity")
                .join("scratch")
                .join("ergogrid"),
        );
    }
    for root in roots {
        let py = root.join(".venv").join("Scripts").join("python.exe");
        let runner = root.join("onionmint").join("copilot_agent").join("runner.py");
        if py.is_file() && runner.is_file() {
            return Some((py, root));
        }
    }
    None
}

#[tauri::command]
async fn run_local_copilot_goal(
    app: AppHandle,
    state: State<'_, IslandSharedState>,
    goal: String,
    model: String,
    proxy_url: String,
    route_generation: String,
    run_id: String,
) -> Result<AgentDoneEvent, String> {
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (app, state, goal, model, proxy_url, route_generation, run_id);
        Err("Desktop actions require the Windows Tray engine.".into())
    }
    #[cfg(target_os = "windows")]
    {
        if goal.trim().is_empty() || goal.len() > 8192 || run_id.is_empty() {
            return Err("Enter a shorter, specific command.".into());
        }
        if *state.paused.lock().map_err(|e| e.to_string())? {
            return Err("Island is paused.".into());
        }
        let three_ctrl = find_three_controller_runner();
        let tray_opt = find_onionmint_tray_exe(Some(&app));
        if three_ctrl.is_none() && tray_opt.is_none() {
            return Err(
                "Copilot engine missing. Rebuild or reinstall the matching Tray and Island together."
                    .into(),
            );
        }
        if !state.hooks_ready.load(Ordering::Acquire) {
            return Err(
                "Progress bridge unavailable. Close other Island instances and restart.".into(),
            );
        }
        let cancelled = Arc::new(AtomicBool::new(false));
        let wait_deadline = std::time::Instant::now() + Duration::from_millis(2200);
        loop {
            let should_wait = {
                let mut lock = state.runner.lock().map_err(|e| e.to_string())?;
                if state
                    .stopped_runs
                    .lock()
                    .map_err(|e| e.to_string())?
                    .contains(&run_id)
                    || *state.paused.lock().map_err(|e| e.to_string())?
                {
                    return Err("Stopped.".into());
                }
                if let Some(existing) = lock.as_ref() {
                    if existing.cancelled.load(Ordering::Acquire) && std::time::Instant::now() < wait_deadline {
                        true
                    } else {
                        return Err("Wait for the current task to stop.".into());
                    }
                } else {
                    *lock = Some(Running {
                        id: run_id.clone(),
                        cancelled: cancelled.clone(),
                        result: None,
                    });
                    false
                }
            };
            if should_wait {
                tokio::time::sleep(Duration::from_millis(35)).await;
                continue;
            }
            break;
        }
        let outcome: Result<(), String> = async {
            use std::os::windows::process::CommandExt;
            let req_model_low = model.trim().to_lowercase();
            let wants_explicit_tray_model = !req_model_low.is_empty() && req_model_low != "auto";

            // Fast path FIRST: check warm persistent Copilot daemon (<5ms on loopback) BEFORE probing 9 closed Tray ports!
            // Eliminates the 3.5-4s "Checking the Windows connection..." stall when running direct 4-GPU Split-Brain!
            let daemon_url = format!("http://127.0.0.1:{COPILOT_DAEMON_PORT}");
            let daemon_alive = route::client(180)
                .ok()
                .map(|hc| hc.get(format!("{daemon_url}/health")).send());
            let mut handled_by_daemon = false;
            let mut resolved_port: u16 = 0;

            if let Some(fut) = daemon_alive {
                if let Ok(resp) = fut.await {
                    if resp.status().is_success() {
                        if wants_explicit_tray_model && is_loopback_proxy_url(&proxy_url) {
                            let pinned = reqwest::Url::parse(&proxy_url).ok().and_then(|u| u.port());
                            resolved_port = route::find(&LOCAL_PROXY_PORTS, pinned)
                                .await
                                .filter(|r| {
                                    r.generation == route_generation && !req_model_low.contains("@room:")
                                })
                                .map(|r| r.port)
                                .unwrap_or(0);
                        }
                        if cancelled.load(Ordering::Acquire) {
                            return Err("Stopped.".into());
                        }
                        handled_by_daemon = true;
                        let route_env = if resolved_port > 0 { route_generation.as_str() } else { "" };
                        let payload = serde_json::json!({
                            "goal": goal,
                            "model": model,
                            "proxy_url": if resolved_port > 0 { format!("http://127.0.0.1:{resolved_port}") } else { String::new() },
                            "route_generation": route_env,
                            "run_id": run_id,
                            "max_steps": 20,
                        });
                        let http = route::client(300_000)?;
                        let resp = http
                            .post(format!("{daemon_url}/run"))
                            .json(&payload)
                            .send()
                            .await
                            .map_err(|e| format!("Warm Copilot daemon error: {e}"))?;
                        if !resp.status().is_success() {
                            return Err(format!("Warm Copilot daemon returned HTTP {}", resp.status()));
                        }
                        if let Ok(ev) = resp.json::<AgentDoneEvent>().await {
                            if let Ok(mut lock) = state.runner.lock() {
                                if let Some(run) = lock.as_mut() {
                                    if run.id == run_id && run.result.is_none() {
                                        run.result = Some(ev);
                                    }
                                }
                            }
                        }
                    }
                }
            }
            if handled_by_daemon {
                return Ok(());
            }

            let port = if is_loopback_proxy_url(&proxy_url) {
                let pinned = reqwest::Url::parse(&proxy_url).ok().and_then(|u| u.port());
                route::find(&LOCAL_PROXY_PORTS, pinned)
                    .await
                    .filter(|r| {
                        r.generation == route_generation && !req_model_low.contains("@room:")
                    })
                    .map(|r| r.port)
                    .unwrap_or(0)
            } else {
                0
            };
            if cancelled.load(Ordering::Acquire) {
                return Err("Stopped.".into());
            }
            let route_env = if port > 0 { route_generation.as_str() } else { "" };

            let mut child = if let Some((py_exe, repo_root)) = three_ctrl {
                let mut cmd = std::process::Command::new(py_exe);
                cmd.current_dir(repo_root)
                    .args([
                        "-m",
                        "onionmint.copilot_agent.runner",
                        "--goal",
                        &goal,
                        "--model",
                        &model,
                        "--hook-port",
                        &HOOK_PORT.to_string(),
                    ]);
                if port > 0 {
                    cmd.args(["--proxy-url", &format!("http://127.0.0.1:{}", port)]);
                }
                cmd.env("ONIONMINT_ISLAND_RUN", &run_id)
                    .env("ONIONMINT_ISLAND_ROUTE", route_env)
                    .env("ONIONMINT_ALLOW_DIRECT_CUDA", "1")
                    .creation_flags(0x08000000)
                    .spawn()
                    .map_err(|e| format!("3-Controller engine could not start. {e}"))?
            } else {
                let tray = tray_opt.ok_or(
                    "Tray engine missing. Rebuild or reinstall the matching Tray and Island together.",
                )?;
                let model_low = model.to_lowercase();
                let vision = if ["ui-tars", "vision", "-vl"]
                    .iter()
                    .any(|t| model_low.contains(t))
                {
                    "1"
                } else {
                    "0"
                };
                std::process::Command::new(tray)
                    .args([
                        "--island-copilot",
                        &goal,
                        &model,
                        &port.to_string(),
                        vision,
                        &HOOK_PORT.to_string(),
                    ])
                    .env("ONIONMINT_ISLAND_RUN", &run_id)
                    .env("ONIONMINT_ISLAND_ROUTE", route_env)
                    .creation_flags(0x08000000)
                    .spawn()
                    .map_err(|e| format!("Tray could not start. {e}"))?
            };
            let flag = cancelled.clone();
            tokio::task::spawn_blocking(move || {
                let start = std::time::Instant::now();
                loop {
                    if flag.load(Ordering::Acquire) || start.elapsed() > Duration::from_secs(300) {
                        let _ = child.kill();
                        let _ = child.wait();
                        return Err(if flag.load(Ordering::Acquire) {
                            "Stopped."
                        } else {
                            "Time limit reached. Check the last action."
                        }
                        .to_string());
                    }
                    match child.try_wait() {
                        Ok(Some(_status)) => return Ok(()),
                        Ok(None) => std::thread::sleep(Duration::from_millis(35)),
                        Err(e) => {
                            let _ = child.kill();
                            let _ = child.wait();
                            return Err(e.to_string());
                        }
                    }
                }
            })
            .await
            .map_err(|e| e.to_string())?
        }
        .await;
        let run = state
            .runner
            .lock()
            .map_err(|e| e.to_string())?
            .take()
            .ok_or("Missing command state.")?;
        if let Ok(mut map) = state.pending_permissions.lock() {
            map.clear();
        }
        if run.cancelled.load(Ordering::Acquire) {
            clear_overlay(&app, &state);
            return Err("Stopped.".into());
        }
        if outcome.is_err() {
            clear_overlay(&app, &state);
        }
        outcome?;
        let final_res = run.result.ok_or_else(|| {
            clear_overlay(&app, &state);
            "Copilot exited without reporting a result. Check that Tray and Island are up to date."
                .to_string()
        })?;
        if final_res.outcome.as_deref() != Some("guide") {
            clear_overlay(&app, &state);
        }
        Ok(final_res)
    }
}

#[tauri::command]
fn open_terminal_window() -> Result<(), String> {
    #[cfg(target_os = "windows")]
    {
        std::process::Command::new("cmd")
            .args(["/C", "start", "wt.exe"])
            .spawn()
            .or_else(|_| {
                std::process::Command::new("cmd")
                    .args(["/C", "start", "powershell.exe"])
                    .spawn()
            })
            .map_err(|e| e.to_string())?;
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .args(["-a", "Terminal"])
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    let trimmed = url.trim();
    if !(trimmed.starts_with("http://") || trimmed.starts_with("https://")) {
        return Err("Only http/https URLs allowed".into());
    }
    #[cfg(target_os = "windows")]
    {
        std::process::Command::new("cmd")
            .args(["/C", "start", "", trimmed])
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(trimmed)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn spawn_local_hook_server(app: AppHandle, shared: IslandSharedState) {
    std::thread::spawn(move || {
        let addr = format!("127.0.0.1:{}", HOOK_PORT);
        let server = match tiny_http::Server::http(&addr) {
            Ok(s) => s,
            Err(e) => {
                eprintln!(
                    "[OnionMint Island] Hook bridge bind skipped on {}: {}",
                    addr, e
                );
                return;
            }
        };
        shared.hooks_ready.store(true, Ordering::Release);
        for mut request in server.incoming_requests() {
            let url = request.url().to_string();
            let mut body = String::new();
            if std::io::Read::read_to_string(
                &mut std::io::Read::take(request.as_reader(), 65537),
                &mut body,
            )
            .is_err()
                || body.len() > 65536
            {
                let _ = request.respond(
                    tiny_http::Response::from_string("Invalid hook payload").with_status_code(413),
                );
                continue;
            }

            if url == "/health" {
                let resp =
                    tiny_http::Response::from_string(r#"{"ok":true,"service":"onionmint-island"}"#)
                        .with_header(
                            tiny_http::Header::from_bytes(
                                &b"Content-Type"[..],
                                &b"application/json"[..],
                            )
                            .unwrap(),
                        );
                let _ = request.respond(resp);
                continue;
            }

            if url == "/show"
                && request.method() == &tiny_http::Method::Post
                && body == "{}"
                && !request.headers().iter().any(|h| h.field.equiv("Origin"))
            {
                let _ = app.emit("island:open-mode", "home");
                let _ = request.respond(tiny_http::Response::from_string("{}"));
                continue;
            }
            if url == "/hook/dodge" {
                if let Ok(ev) = serde_json::from_str::<DodgeEvent>(&body) {
                    if ev.reset {
                        dodge_island_if_blocking(&app, &shared, 0, 0, true);
                        let _ = request.respond(tiny_http::Response::from_string(r#"{"ok":true}"#));
                        continue;
                    }
                }
            }
            let id = serde_json::from_str::<serde_json::Value>(&body)
                .ok()
                .and_then(|v| v["run_id"].as_str().map(String::from));
            let accept = shared
                .runner
                .lock()
                .map(|lock| match lock.as_ref() {
                    Some(run) => {
                        id.as_ref() == Some(&run.id)
                            && !run.cancelled.load(Ordering::Acquire)
                            && run.result.is_none()
                    }
                    None => id.is_none(),
                })
                .unwrap_or(false);
            if !accept {
                let _ = request.respond(
                    tiny_http::Response::from_string("Busy or expired task").with_status_code(409),
                );
                continue;
            }

            if url == "/hook/dodge" {
                if let Ok(ev) = serde_json::from_str::<DodgeEvent>(&body) {
                    dodge_island_if_blocking(&app, &shared, ev.x, ev.y, ev.reset);
                }
                let _ = request.respond(tiny_http::Response::from_string(r#"{"ok":true}"#));
                continue;
            }

            if url == "/hook/overlay" {
                let is_paused = shared.paused.lock().map(|g| *g).unwrap_or(false);
                if !is_paused {
                    if let Ok(ev) = serde_json::from_str::<OverlayEvent>(&body) {
                        push_overlay_event(&app, &shared, ev);
                    }
                }
                let _ = request.respond(tiny_http::Response::from_string(r#"{"ok":true}"#));
                continue;
            }

            if url == "/hook/step" {
                let is_paused = shared.paused.lock().map(|g| *g).unwrap_or(false);
                if !is_paused {
                    if let Ok(ev) = serde_json::from_str::<AgentStepEvent>(&body) {
                        let _ = app.emit("island:agent-step", ev);
                    }
                }
                let _ = request.respond(tiny_http::Response::from_string(r#"{"ok":true}"#));
                continue;
            }

            if url == "/hook/done" {
                if let Ok(ev) = serde_json::from_str::<AgentDoneEvent>(&body) {
                    let keep_guide = ev.outcome.as_deref() == Some("guide");
                    if let Some(id) = &ev.run_id {
                        if let Ok(mut lock) = shared.runner.lock() {
                            if let Some(run) = lock.as_mut() {
                                if id == &run.id && run.result.is_none() {
                                    run.result = Some(ev);
                                }
                            }
                        }
                    } else {
                        let _ = app.emit("island:agent-done", ev);
                    }
                    if !keep_guide {
                        clear_overlay(&app, &shared);
                    }
                    if shared.island_dodged.load(Ordering::Acquire) {
                        dodge_island_if_blocking(&app, &shared, 0, 0, true);
                    }
                }
                let _ = request.respond(tiny_http::Response::from_string(r#"{"ok":true}"#));
                continue;
            }

            if url == "/hook/permission" {
                let mut ev = serde_json::from_str::<PermissionPromptEvent>(&body).unwrap_or(
                    PermissionPromptEvent {
                        run_id: None,
                        id: uuid::Uuid::new_v4().to_string(),
                        project: "workspace".into(),
                        agent: "Claude Code".into(),
                        command: body.chars().take(120).collect(),
                        reason: None,
                    },
                );
                if ev.id.trim().is_empty() {
                    ev.id = uuid::Uuid::new_v4().to_string();
                }
                let perm_id = ev.id.clone();
                let (tx, mut rx) = oneshot::channel::<String>();
                if let Ok(mut map) = shared.pending_permissions.lock() {
                    if !map.is_empty() {
                        let _ = request
                            .respond(tiny_http::Response::from_string(r#"{"decision":"deny"}"#));
                        continue;
                    }
                    map.insert(perm_id.clone(), tx);
                }
                let perm_cmd = ev.command.clone();
                let _ = app.emit("island:permission-request", ev);
                push_overlay_event(
                    &app,
                    &shared,
                    OverlayEvent {
                        run_id: None,
                        active: true,
                        mode: "permission".into(),
                        label: Some(format!("Approval needed · {}", perm_cmd.chars().take(40).collect::<String>())),
                        target: None,
                        ripple: None,
                        screen_w: None,
                        screen_h: None,
                        island_bottom_y: None,
                    },
                );
                let permissions = shared.pending_permissions.clone();

                // Wait on a dedicated thread so other hooks aren't blocked
                std::thread::spawn(move || {
                    let deadline = std::time::Instant::now() + Duration::from_secs(100);
                    let decision = loop {
                        match rx.try_recv() {
                            Ok(d) => break d,
                            Err(oneshot::error::TryRecvError::Empty)
                                if std::time::Instant::now() < deadline =>
                            {
                                std::thread::sleep(Duration::from_millis(40))
                            }
                            _ => {
                                if let Ok(mut map) = permissions.lock() {
                                    map.remove(&perm_id);
                                }
                                break "deny".into();
                            }
                        }
                    };
                    let resp_body = serde_json::json!({ "decision": decision }).to_string();
                    let resp = tiny_http::Response::from_string(resp_body).with_header(
                        tiny_http::Header::from_bytes(
                            &b"Content-Type"[..],
                            &b"application/json"[..],
                        )
                        .unwrap(),
                    );
                    let _ = request.respond(resp);
                });
                continue;
            }

            let _ = request
                .respond(tiny_http::Response::from_string(r#"{"ok":false}"#).with_status_code(404));
        }
    });
}

#[cfg(target_os = "windows")]
fn send_tray_shutdown_sync() {
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpStream};
    let Ok(token) = load_tray_ui_token() else {
        return;
    };
    let mut target_port = None;
    for port in LOCAL_PROXY_PORTS {
        let addr = SocketAddr::from(([127, 0, 0, 1], port));
        if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(80)) {
            let _ = stream.set_read_timeout(Some(Duration::from_millis(160)));
            let _ = stream.set_write_timeout(Some(Duration::from_millis(160)));
            let req = format!(
                "GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
            );
            if stream.write_all(req.as_bytes()).is_ok() {
                let mut buf = Vec::new();
                let _ = std::io::Read::take(&mut stream, 8192).read_to_end(&mut buf);
                let text = String::from_utf8_lossy(&buf);
                if text.contains("\"onionmint-tray\"") {
                    target_port = Some(port);
                    break;
                }
            }
        }
    }
    let Some(port) = target_port else {
        return;
    };
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    if let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(150)) {
        let _ = stream.set_read_timeout(Some(Duration::from_millis(400)));
        let _ = stream.set_write_timeout(Some(Duration::from_millis(250)));
        let body = r#"{"action":"shutdown"}"#;
        let req = format!(
            "POST /_tray/action HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-OnionMint-Tray-Token: {token}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let _ = stream.write_all(req.as_bytes());
        let mut resp = [0u8; 512];
        let _ = stream.read(&mut resp);
    }
}

fn shutdown_managed_processes(app: &AppHandle, shared: &IslandSharedState) {
    if shared.shutting_down.swap(true, Ordering::AcqRel) {
        return;
    }
    shared.voice.stop(None, true);
    if let Ok(mut chat) = shared.chat.lock() {
        chat.cancel_current();
    }
    interrupt(shared, None);
    clear_overlay(app, shared);
    #[cfg(target_os = "windows")]
    {
        whisper_voice::shutdown_whisper_server();
        shutdown_warm_copilot_daemon(shared);
        let tray_child_opt = shared.tray_child.lock().ok().and_then(|mut g| g.take());
        if let Some(mut child) = tray_child_opt {
            send_tray_shutdown_sync();
            let deadline = std::time::Instant::now() + Duration::from_millis(1000);
            let mut exited = false;
            while std::time::Instant::now() < deadline {
                if let Ok(Some(_)) = child.try_wait() {
                    exited = true;
                    break;
                }
                std::thread::sleep(Duration::from_millis(40));
            }
            if !exited {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let shared = IslandSharedState::default();
    let shared_for_setup = shared.clone();

    let shared_for_tray = shared.clone();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    let shared = app.state::<IslandSharedState>();
                    let pressed =
                        event.state == tauri_plugin_global_shortcut::ShortcutState::Pressed;
                    if shared.shortcut_down.swap(pressed, Ordering::AcqRel) || !pressed {
                        return;
                    }
                    // Stop a running desktop worker on the native side even if
                    // WebView is behind on a large layout or stream of events.
                    if let Ok(lock) = shared.runner.lock() {
                        if let Some(active) = lock.as_ref() {
                            active.cancelled.store(true, Ordering::Release);
                        }
                    }
                    clear_overlay(app, &shared);
                    let _ = app.emit("island:hotkey-voice", true);
                })
                .build(),
        )
        .manage(shared)
        .on_window_event(|window, event| {
            if window.label() == "studio" {
                if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .setup(move |app| {
            // 0. Register global Ctrl+Shift+Space push-to-talk hotkey (works from ANY app!)
            {
                use tauri_plugin_global_shortcut::GlobalShortcutExt;
                let registered = app
                    .global_shortcut()
                    .register("CommandOrControl+Shift+Space")
                    .is_ok();
                shared_for_setup
                    .shortcut_ready
                    .store(registered, Ordering::Release);
            }

            // 1. Position compact top-center Dynamic Island pill cleanly on startup
            let _ = resize_island(app.handle().clone(), 256.0, 46.0, Some(false));
            // Pre-create hidden click-through Mint Overlay window so first guide/click draws in <15ms
            let _ = ensure_overlay_window(app.handle());

            // 2. Build clean native System Tray menu (Windows 11 Tray + macOS Menu Bar)
            let open_studio_item =
                MenuItem::with_id(app, "open_studio", "Open OnionMint Studio", true, None::<&str>)?;
            let toggle_island_item = MenuItem::with_id(
                app,
                "toggle_island",
                "Toggle Floating Island (Ctrl+Shift+Space)",
                true,
                None::<&str>,
            )?;
            let connect_device_item = MenuItem::with_id(
                app,
                "connect_device",
                "Connect Another Device…",
                true,
                None::<&str>,
            )?;
            let pause_sharing_item =
                MenuItem::with_id(app, "pause_sharing", "Pause Sharing", true, None::<&str>)?;
            let pause_island_item =
                MenuItem::with_id(app, "pause_island", "Pause Island", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
            let menu = Menu::with_items(
                app,
                &[
                    &open_studio_item,
                    &toggle_island_item,
                    &connect_device_item,
                    &pause_sharing_item,
                    &pause_island_item,
                    &quit_item,
                ],
            )?;

            let tray_builder = TrayIconBuilder::new()
                .menu(&menu)
                .tooltip("OnionMint (Ctrl+Shift+Space)")
                .on_menu_event(move |app, event| match event.id.as_ref() {
                    "open_studio" => {
                        let _ = open_studio_window_impl(app, None, None);
                    }
                    "toggle_island" => {
                        let _ = toggle_island_window(app.clone());
                    }
                    "connect_device" => {
                        let _ = open_studio_window_impl(app, Some("onboarding".into()), Some(2));
                    }
                    "pause_sharing" => {
                        let app_bg = app.clone();
                        tauri::async_runtime::spawn(async move {
                            let _ = tray_send_action_inner(
                                Some(&app_bg),
                                "toggle_sharing".into(),
                                None,
                            )
                            .await;
                            let _ = app_bg.emit("studio:state-dirty", true);
                        });
                    }
                    "pause_island" => {
                        if let Ok(mut p) = shared_for_tray.paused.lock() {
                            *p = !*p;
                        }
                        shared_for_tray.voice.stop(None, true);
                        if let Ok(mut chat) = shared_for_tray.chat.lock() {
                            chat.cancel_current();
                        }
                        interrupt(&shared_for_tray, None);
                        clear_overlay(app, &shared_for_tray);
                        let _ = app.emit("island:toggle-pause", true);
                    }
                    "quit" => {
                        shutdown_managed_processes(app, &shared_for_tray);
                        std::thread::sleep(Duration::from_millis(60));
                        app.exit(0);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        let _ = open_studio_window_impl(tray.app_handle(), None, None);
                    }
                });

            if let Some(icon) = app.default_window_icon().cloned() {
                let _ = tray_builder.icon(icon).build(app)?;
            } else {
                let _ = tray_builder.build(app)?;
            }

            // 3. Start local 127.0.0.1:17442 agent/Claude Code hook bridge
            spawn_local_hook_server(app.handle().clone(), shared_for_setup.clone());

            // 3.5 Pre-warm persistent Whisper server (17444) + persistent Copilot daemon (17443) for sub-second voice fluency!
            #[cfg(target_os = "windows")]
            {
                whisper_voice::prewarm_whisper_server_bg();
                spawn_warm_copilot_daemon_bg(shared_for_setup);
            }

            // 4. On Windows: auto-start bundled OnionMintTray.exe --headless if no local proxy is up yet
            #[cfg(target_os = "windows")]
            {
                let app_bg = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    if ensure_local_proxy_running(&app_bg, "").await.is_some() {
                        let _ = app_bg.emit("island:tray-ready", true);
                    }
                });
            }

            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            resize_island,
            get_platform,
            discover_onionmint_cluster,
            extract_local_file,
            stream_chat_completion,
            prewarm_model,
            inspect_hf_model,
            resolve_permission,
            stop_copilot,
            cancel_chat,
            listen_offline_voice,
            stop_offline_voice,
            run_local_copilot_goal,
            set_overlay_state,
            open_terminal_window,
            open_external_url,
            tray_get_state,
            tray_send_action,
            tray_get_snippet,
            tray_get_logs,
            open_studio_window,
            take_pending_studio_nav,
            toggle_island_window,
        ])
        .build(tauri::generate_context!())
        .expect("error while building OnionMint Island");

    app.run(|app_handle, event| {
        if let tauri::RunEvent::Exit = event {
            let shared = app_handle.state::<IslandSharedState>();
            shutdown_managed_processes(app_handle, &shared);
        }
    });
}

// The diagnostic executable has a separate, minimal native command list.
// No proxy startup, model catalog, global shortcuts, shell plugin or hook server.
fn exit_listening_check(app: AppHandle) {
    let state = app.state::<IslandSharedState>();
    if let Ok(mut paused) = state.paused.lock() {
        *paused = true;
    }
    state.voice.stop(None, true);
    let voice = state.voice.clone();
    tauri::async_runtime::spawn(async move {
        for _ in 0..100 {
            if !voice.busy() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        app.exit(0);
    });
}

#[tauri::command]
fn close_listening_check(app: AppHandle) {
    exit_listening_check(app);
}

#[tauri::command]
async fn compare_offline_voice(
    app: AppHandle,
    state: State<'_, IslandSharedState>,
    capture_id: u64,
    pace: Option<String>,
    short_first: bool,
) -> Result<serde_json::Value, String> {
    #[cfg(target_os = "windows")]
    {
        let lease = state.voice.begin(capture_id).await?;
        if *state.paused.lock().map_err(|e| e.to_string())? {
            return Err("Check closed.".into());
        }
        let (stop, cancel) = lease.flags();
        let pace = voice_timing::Pace::from_name(pace.as_deref());
        tokio::task::spawn_blocking(move || {
            let _guard = lease;
            whisper_voice::compare_blocking(app, stop, cancel, capture_id, pace, short_first)
        })
        .await
        .map_err(|e| e.to_string())?
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (app, state, capture_id, pace, short_first);
        Err("The local comparison requires Windows.".into())
    }
}

pub fn run_listening_check() {
    tauri::Builder::default()
        .manage(IslandSharedState::default())
        .append_invoke_initialization_script("\n;window.__ISLAND_LISTENING_CHECK__=true;\n")
        .setup(|app| {
            if let Some(w) = app.get_webview_window("studio") {
                let _ = w.close();
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                exit_listening_check(window.app_handle().clone());
            }
        })
        .invoke_handler(tauri::generate_handler![
            resize_island,
            listen_offline_voice,
            stop_offline_voice,
            compare_offline_voice,
            close_listening_check
        ])
        .run(tauri::generate_context!())
        .expect("Unable to open Island listening check");
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn tray_token_loader_validates_64_hex_and_rejects_malformed() {
        let dir = std::env::temp_dir().join(format!("om_token_test_{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();

        let missing = dir.join("missing.token");
        assert!(load_tray_ui_token_from(&missing).is_err());

        let short_file = dir.join("short.token");
        std::fs::write(&short_file, "aabbccdd").unwrap();
        assert!(load_tray_ui_token_from(&short_file).is_err());

        let non_hex_file = dir.join("nonhex.token");
        std::fs::write(&non_hex_file, format!("{}z", "a".repeat(63))).unwrap();
        assert!(load_tray_ui_token_from(&non_hex_file).is_err());

        let valid_hex = "0123456789abcdefABCDEF01234567890123456789abcdef0123456789abcdef";
        assert_eq!(valid_hex.len(), 64);
        let valid_file = dir.join("valid.token");
        std::fs::write(&valid_file, format!("  {}\r\n", valid_hex)).unwrap();
        assert_eq!(load_tray_ui_token_from(&valid_file).unwrap(), valid_hex);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn studio_navigation_payload_and_action_merge() {
        let nav_step = build_studio_nav_payload("onboarding", Some(2));
        assert_eq!(nav_step, json!({ "view": "onboarding", "step": 2 }));

        let nav_plain = build_studio_nav_payload("monitor", None);
        assert_eq!(nav_plain, json!({ "view": "monitor", "step": null }));

        let merged_none = merge_tray_action_payload("toggle_sharing", None).unwrap();
        assert_eq!(merged_none, json!({ "action": "toggle_sharing" }));

        let merged_obj = merge_tray_action_payload(
            "set_pool_mode",
            Some(json!({ "pool_mode": "room", "action": "stale" })),
        )
        .unwrap();
        assert_eq!(
            merged_obj,
            json!({ "pool_mode": "room", "action": "set_pool_mode" })
        );

        assert!(merge_tray_action_payload("   ", None).is_err());
        assert!(merge_tray_action_payload("toggle_sharing", Some(json!([1, 2]))).is_err());
    }
}
