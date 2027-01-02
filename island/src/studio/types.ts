import { invoke } from "@tauri-apps/api/core";

export type StudioTheme = "dark" | "light";

export type StudioView =
  | "onboarding"
  | "chat"
  | "monitor"
  | "models"
  | "proxy"
  | "settings";

export type PowerMode =
  | "smart_idle"
  | "always_eco"
  | "always_turbo"
  | "paused"
  | "custom_cap";

export type PoolMode = "public" | "room";

export type ProxyToolId = "cursor" | "vscode" | "claude" | "python" | "js";

export type LogFilter = "all" | "pipeline" | "errors" | "tunnel" | "gpu";

export interface LanPeer {
  endpoint: string;
  node_name: string;
  model_id: string;
  loaded_models: string[];
  layers: string;
  free_vram_mb: number;
  ready: boolean;
}

export interface RecentRequest {
  time: string;
  model: string;
  mode: "lan" | "room" | "public" | string;
  tok_per_sec: number;
  duration_ms: number;
  status: "done" | "error" | "cancelled" | string;
}

export interface TrayState {
  app_version: string;
  sharing_mode: PowerMode | string;
  preferred_power_mode: PowerMode | string;
  status: string;
  status_banner: string;
  pool_mode: PoolMode | string;
  room_configured: boolean;
  room_code_masked: string;
  onboarding_completed: boolean;
  onboarding_mode: string;
  vram_used_mb: number;
  vram_total_mb: number;
  vram_is_gpu: boolean;
  gpu_name: string;
  gpu_backend: string;
  cpu_pct: number;
  ram_used_gb: number;
  ram_total_gb: number;
  tok_per_sec: number;
  tok_history: number[];
  ping_ms: number;
  idle_sec: number;
  idle_threshold_sec: number;
  power_cap_pct: number;
  custom_cap_pct: number;
  auto_pause_for_games: boolean;
  gamer_paused: boolean;
  gamer_pause_reason: string;
  earned_usd: number;
  credits: number;
  est_usd_per_hr: number;
  slice_label: string;
  share_pct: number;
  share_label: string;
  active_models: string[];
  pipeline_slice_model: string;
  dedicated_model_id: string;
  custom_hf_repo: string;
  hf_token_set: boolean;
  proxy_running: boolean;
  proxy_enabled: boolean;
  proxy_port: number;
  proxy_api_key_set: boolean;
  proxy_error: string;
  route_generation: string;
  coordinator_url: string;
  tor_socks5: string;
  is_onion_route: boolean;
  account_linked: boolean;
  account_masked: string;
  direct_lan_peer: string;
  lan_peers: LanPeer[];
  cache_dir: string;
  cache_used_gb: number;
  cache_max_gb: number;
  min_free_os_gb: number;
  cache_clearing: boolean;
  auto_start: boolean;
  update_available: boolean;
  update_checking: boolean;
  update_status: string;
  update_error: string;
  latest_version: string;
  recent_requests: RecentRequest[];
}

export interface TraySnippetResponse {
  ok: boolean;
  tool: ProxyToolId | string;
  revealed: boolean;
  endpoint: string;
  text: string;
}

export interface TrayLogsResponse {
  ok: boolean;
  filter: LogFilter | string;
  status_strip: string;
  lines: string[];
}

export interface ModelEntry {
  id: string;
  name: string;
  supports_vision: boolean;
}

export interface ClusterInfo {
  route_generation: string;
  shortcut_ready?: boolean;
  hooks_ready?: boolean;
  engine_ready?: boolean;
  proxy_url: string;
  proxy_port: number;
  connected: boolean;
  route_label: string;
  models: ModelEntry[];
  loaded_models: string[];
  hook_port: number;
  platform: string;
}

export interface ExtractedFilePayload {
  name: string;
  path: string;
  kind: string;
  size_bytes: number;
  text_content: string;
  image_data_url: string | null;
  summary_hint: string;
}

export interface PendingStudioNav {
  view?: StudioView | string;
  step?: number;
}

export interface InspectHfResult {
  ok?: boolean;
  model_id?: string;
  hf_repo?: string;
  n_layers?: number;
  estimated_vram_mb?: number;
  quant?: string;
  error?: string;
}

export const THEME_STORAGE_KEY = "om_studio_theme";

export function isTauriRuntime(): boolean {
  if (typeof window === "undefined") return false;
  return Boolean((window as Window & { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__);
}

export function getInitialTheme(): StudioTheme {
  if (typeof window === "undefined") return "dark";
  try {
    const qp = new URLSearchParams(window.location.search).get("om_theme");
    if (qp === "light" || qp === "dark") return qp;
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Ignore storage errors
  }
  return "dark";
}

export function persistTheme(theme: StudioTheme): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // Ignore storage errors
  }
}

export function formatVramGb(mb: number): string {
  if (!Number.isFinite(mb) || mb <= 0) return "0.0 GB";
  return `${(mb / 1024).toFixed(1)} GB`;
}

export function totalClusterVramMb(state: TrayState): number {
  const local = Math.max(0, state.vram_total_mb || 0);
  const peers = (state.lan_peers || []).reduce(
    (sum, p) => sum + Math.max(0, p.free_vram_mb || 0),
    0
  );
  return local + peers;
}

// ============================================================================
// Safe Preview Fallback ONLY when running outside Tauri (!window.__TAURI_INTERNALS__)
// Enables Vite preview visual audits across every view & theme deterministically.
// ============================================================================

const PREVIEW_WORDS = [
  "amber",
  "cedar",
  "mint",
  "harbor",
  "quartz",
  "flint",
  "cobalt",
  "linen",
  "spruce",
  "meadow",
  "orbit",
  "pebble",
];

let previewSecretRoomCode = "amber cedar mint harbor quartz flint";
let previewSecretAccountKey = "4829-7310-9142-6058";
let previewSecretApiKey = "om-local-preview-key-9482";

function createInitialPreviewState(): TrayState {
  const qp =
    typeof window !== "undefined" ? new URLSearchParams(window.location.search) : null;
  const forceOnboarding = qp?.get("om_preview_onboarding") === "1" || qp?.get("om_preview_view") === "onboarding";

  return {
    app_version: "0.7.0",
    sharing_mode: "smart_idle",
    preferred_power_mode: "smart_idle",
    status: "connected",
    status_banner: "Connected · Smart idle",
    pool_mode: "room",
    room_configured: true,
    room_code_masked: "•••• ••••",
    onboarding_completed: !forceOnboarding,
    onboarding_mode: "private_room",
    vram_used_mb: 14540,
    vram_total_mb: 24576,
    vram_is_gpu: true,
    gpu_name: "3x GTX 1070 / 1070 Ti",
    gpu_backend: "cuda",
    cpu_pct: 24.0,
    ram_used_gb: 11.4,
    ram_total_gb: 24.0,
    tok_per_sec: 32.4,
    tok_history: [24.2, 26.8, 28.1, 29.4, 30.2, 31.5, 31.8, 33.1, 32.0, 32.4, 34.2, 32.4],
    ping_ms: 24.0,
    idle_sec: 12,
    idle_threshold_sec: 15,
    power_cap_pct: 100,
    custom_cap_pct: 100,
    auto_pause_for_games: true,
    gamer_paused: false,
    gamer_pause_reason: "",
    earned_usd: 0.1425,
    credits: 142.5,
    est_usd_per_hr: 0.26,
    slice_label: "2 / 8",
    share_pct: 8,
    share_label: "8%",
    active_models: ["flagship-35b-moe"],
    pipeline_slice_model: "auto",
    dedicated_model_id: "auto",
    custom_hf_repo: "",
    hf_token_set: false,
    proxy_running: true,
    proxy_enabled: true,
    proxy_port: 11442,
    proxy_api_key_set: true,
    proxy_error: "",
    route_generation: "preview0000000000000000000000001",
    coordinator_url: "https://onionmint.com",
    tor_socks5: "",
    is_onion_route: false,
    account_linked: true,
    account_masked: "4829-****-****-6058",
    direct_lan_peer: "192.168.1.42:11491 (qwen3-vl-2b)",
    lan_peers: [
      {
        endpoint: "192.168.1.42:11491",
        node_name: "Laptop-GPU",
        model_id: "qwen3-vl-2b",
        loaded_models: ["qwen3-vl-2b"],
        layers: "0..28",
        free_vram_mb: 3600,
        ready: true,
      },
    ],
    cache_dir: "C:\\Users\\demo\\.onionmint-worker\\hf_shards",
    cache_used_gb: 1.82,
    cache_max_gb: 0,
    min_free_os_gb: 4.0,
    cache_clearing: false,
    auto_start: false,
    update_available: false,
    update_checking: false,
    update_status: "Up to date (v0.7.0)",
    update_error: "",
    latest_version: "0.7.0",
    recent_requests: [
      {
        time: "15:33:51",
        model: "flagship-35b-moe",
        mode: "room",
        tok_per_sec: 36.3,
        duration_ms: 8700,
        status: "done",
      },
      {
        time: "15:31:18",
        model: "qwen3-vl-4b",
        mode: "lan",
        tok_per_sec: 48.2,
        duration_ms: 3120,
        status: "done",
      },
      {
        time: "15:28:04",
        model: "starter-3b",
        mode: "room",
        tok_per_sec: 61.5,
        duration_ms: 1480,
        status: "done",
      },
    ],
  };
}

let previewStateCache: TrayState | null = null;
function getPreviewState(): TrayState {
  if (!previewStateCache) {
    previewStateCache = createInitialPreviewState();
  }
  return previewStateCache;
}

function buildPreviewSnippet(tool: string, reveal: boolean): TraySnippetResponse {
  const s = getPreviewState();
  const endpoint = `http://localhost:${s.proxy_port}/v1`;
  const key = reveal ? previewSecretApiKey : "om-••••-••••-••••";
  if (tool === "cursor") {
    return {
      ok: true,
      tool,
      revealed: reveal,
      endpoint,
      text: `# Cursor -> Settings -> Models -> Override OpenAI Base URL\nBase URL: ${endpoint}\nAPI Key:  ${key}\nModel:    flagship-35b-moe`,
    };
  }
  if (tool === "vscode") {
    return {
      ok: true,
      tool,
      revealed: reveal,
      endpoint,
      text: `// VS Code (Continue / Roo / OpenAI-compatible extension)\n{\n  "apiBase": "${endpoint}",\n  "apiKey": "${key}",\n  "model": "auto"\n}`,
    };
  }
  if (tool === "claude") {
    return {
      ok: true,
      tool,
      revealed: reveal,
      endpoint,
      text: `# PowerShell 5.1 — Claude Code / Anthropic-compatible local proxy\n$env:ANTHROPIC_BASE_URL = "http://localhost:${s.proxy_port}"\n$env:ANTHROPIC_API_KEY = "${key}"\nclaude --model flagship-35b-moe`,
    };
  }
  if (tool === "js") {
    return {
      ok: true,
      tool,
      revealed: reveal,
      endpoint,
      text: `import OpenAI from "openai";\n\nconst client = new OpenAI({\n  baseURL: "${endpoint}",\n  apiKey: "${key}",\n});\n\nconst res = await client.chat.completions.create({\n  model: "auto",\n  messages: [{ role: "user", content: "Summarize my local cluster." }],\n});\nconsole.log(res.choices[0].message.content);`,
    };
  }
  return {
    ok: true,
    tool,
    revealed: reveal,
    endpoint,
    text: `from openai import OpenAI\n\nclient = OpenAI(base_url="${endpoint}", api_key="${key}")\nresp = client.chat.completions.create(\n    model="auto",\n    messages=[{"role": "user", "content": "Hello from OnionMint Studio"}],\n)\nprint(resp.choices[0].message.content)`,
  };
}

function handlePreviewAction(action: string, payload?: Record<string, unknown>): Record<string, unknown> {
  const s = getPreviewState();
  if (action === "toggle_sharing") {
    const nextEnabled =
      typeof payload?.enabled === "boolean" ? payload.enabled : s.sharing_mode === "paused";
    s.sharing_mode = nextEnabled ? s.preferred_power_mode || "smart_idle" : "paused";
    s.status = nextEnabled ? "connected" : "paused";
    s.status_banner = nextEnabled ? "Connected · Smart idle" : "Paused · Standby";
    return { ok: true, sharing_mode: s.sharing_mode };
  }
  if (action === "set_power_mode" && typeof payload?.mode === "string") {
    s.sharing_mode = payload.mode;
    if (payload.mode !== "paused") s.preferred_power_mode = payload.mode;
    s.status = payload.mode === "paused" ? "paused" : "connected";
    s.status_banner =
      payload.mode === "paused"
        ? "Paused · Standby"
        : `Connected · ${payload.mode.replace("_", " ")}`;
    return { ok: true };
  }
  if (action === "set_power_cap" && typeof payload?.cap_pct === "number") {
    const cap = Math.max(10, Math.min(100, Math.round(payload.cap_pct)));
    s.custom_cap_pct = cap;
    s.power_cap_pct = cap;
    if (s.sharing_mode !== "paused") s.sharing_mode = "custom_cap";
    return { ok: true, cap_pct: cap };
  }
  if (action === "set_idle_threshold" && typeof payload?.idle_threshold_sec === "number") {
    s.idle_threshold_sec = payload.idle_threshold_sec;
    return { ok: true };
  }
  if (action === "set_auto_pause_games" && typeof payload?.enabled === "boolean") {
    s.auto_pause_for_games = payload.enabled;
    if (!payload.enabled) s.gamer_paused = false;
    return { ok: true };
  }
  if (action === "set_auto_start" && typeof payload?.enabled === "boolean") {
    s.auto_start = payload.enabled;
    return { ok: true };
  }
  if (action === "set_pool_mode" && typeof payload?.pool_mode === "string") {
    s.pool_mode = payload.pool_mode;
    return { ok: true };
  }
  if (action === "generate_room_code") {
    const words: string[] = [];
    for (let i = 0; i < 6; i++) {
      words.push(PREVIEW_WORDS[(Math.floor(Math.random() * PREVIEW_WORDS.length) + i) % PREVIEW_WORDS.length]);
    }
    previewSecretRoomCode = words.join(" ");
    s.room_configured = true;
    s.room_code_masked = "•••• ••••";
    if (payload?.activate) s.pool_mode = "room";
    return { ok: true, room_code: previewSecretRoomCode, room_code_masked: s.room_code_masked };
  }
  if (action === "save_room_setup") {
    if (typeof payload?.pool_mode === "string") s.pool_mode = payload.pool_mode;
    if (typeof payload?.room_code === "string" && payload.room_code.trim()) {
      previewSecretRoomCode = payload.room_code.trim();
      s.room_configured = true;
    }
    if (typeof payload?.onboarding_completed === "boolean") {
      s.onboarding_completed = payload.onboarding_completed;
    }
    return { ok: true };
  }
  if (action === "complete_onboarding") {
    s.onboarding_completed = true;
    if (typeof payload?.onboarding_mode === "string") s.onboarding_mode = payload.onboarding_mode;
    if (typeof payload?.pool_mode === "string") s.pool_mode = payload.pool_mode;
    if (typeof payload?.room_code === "string" && payload.room_code.trim()) {
      previewSecretRoomCode = payload.room_code.trim();
      s.room_configured = true;
    }
    if (payload?.start_sharing) {
      s.sharing_mode = s.preferred_power_mode || "smart_idle";
      s.status = "connected";
    }
    return { ok: true };
  }
  if (action === "set_models") {
    if (typeof payload?.pipeline_slice_model === "string") {
      s.pipeline_slice_model = payload.pipeline_slice_model;
      s.active_models = [payload.pipeline_slice_model];
    }
    if (typeof payload?.dedicated_model_id === "string") {
      s.dedicated_model_id = payload.dedicated_model_id;
    }
    if (typeof payload?.custom_hf_repo === "string") {
      s.custom_hf_repo = payload.custom_hf_repo;
    }
    if (typeof payload?.hf_token === "string" && payload.hf_token.trim()) {
      s.hf_token_set = true;
    }
    return { ok: true };
  }
  if (action === "inspect_hf") {
    const repo = String(payload?.hf_repo || "").trim();
    const quant = String(payload?.quant || "Q4_K_M");
    return {
      ok: true,
      model_id: repo,
      hf_repo: repo,
      n_layers: 48,
      estimated_vram_mb: 18400,
      quant,
    };
  }
  if (action === "set_proxy_config") {
    if (typeof payload?.enabled === "boolean") {
      s.proxy_enabled = payload.enabled;
      s.proxy_running = payload.enabled;
    }
    if (typeof payload?.port === "number" && payload.port >= 1024 && payload.port <= 65535) {
      s.proxy_port = payload.port;
    }
    if (typeof payload?.pool_mode === "string") {
      s.pool_mode = payload.pool_mode;
    }
    if (typeof payload?.api_key === "string") {
      previewSecretApiKey = payload.api_key;
      s.proxy_api_key_set = Boolean(payload.api_key.trim());
    }
    return { ok: true };
  }
  if (action === "set_settings") {
    if (typeof payload?.account_key === "string" && payload.account_key.trim()) {
      previewSecretAccountKey = payload.account_key.trim();
      s.account_linked = true;
      s.account_masked = `${previewSecretAccountKey.slice(0, 4)}-****-****-${previewSecretAccountKey.slice(-4)}`;
    }
    if (typeof payload?.coordinator_url === "string") s.coordinator_url = payload.coordinator_url;
    if (typeof payload?.tor_socks5 === "string") {
      s.tor_socks5 = payload.tor_socks5;
      s.is_onion_route = payload.tor_socks5.includes(".onion") || Boolean(payload.tor_socks5.trim());
    }
    if (typeof payload?.cache_dir === "string") s.cache_dir = payload.cache_dir;
    if (typeof payload?.cache_max_gb === "number") s.cache_max_gb = payload.cache_max_gb;
    if (typeof payload?.min_free_os_gb === "number") s.min_free_os_gb = payload.min_free_os_gb;
    return { ok: true };
  }
  if (action === "clear_cache") {
    s.cache_used_gb = 0.04;
    return { ok: true, started: true };
  }
  if (action === "check_updates") {
    s.update_checking = false;
    s.update_available = false;
    s.update_error = "";
    s.update_status = `Up to date (v${s.app_version})`;
    return { ok: true, started: true };
  }
  if (action === "reveal_secret") {
    const field = String(payload?.field || "");
    if (field === "room_code") return { ok: true, field, value: previewSecretRoomCode };
    if (field === "account_key") return { ok: true, field, value: previewSecretAccountKey };
    if (field === "proxy_api_key") return { ok: true, field, value: previewSecretApiKey };
  }
  return { ok: true };
}

export async function trayGetState(): Promise<TrayState> {
  if (!isTauriRuntime()) {
    return { ...getPreviewState() };
  }
  return invoke<TrayState>("tray_get_state");
}

export async function traySendAction<T = Record<string, unknown>>(
  action: string,
  payload?: Record<string, unknown>
): Promise<T> {
  if (!isTauriRuntime()) {
    return handlePreviewAction(action, payload) as T;
  }
  return invoke<T>("tray_send_action", {
    action,
    payload: payload ?? {},
  });
}

export async function trayGetSnippet(
  tool: ProxyToolId,
  reveal: boolean
): Promise<TraySnippetResponse> {
  if (!isTauriRuntime()) {
    return buildPreviewSnippet(tool, reveal);
  }
  return invoke<TraySnippetResponse>("tray_get_snippet", { tool, reveal });
}

export async function trayGetLogs(
  limit = 120,
  filter: LogFilter = "all"
): Promise<TrayLogsResponse> {
  if (!isTauriRuntime()) {
    return {
      ok: true,
      filter,
      status_strip: "Tray Preview Engine · 3x GTX 1070 · 127.0.0.1:11442",
      lines: [
        "[15:31:10] [gpu] Detected 3x GTX 1070 / 1070 Ti (24576 MB total, CUDA)",
        "[15:31:14] [pipeline] Loaded flagship-35b-moe shard 2/8 in room mode",
        "[15:32:02] [tunnel] Discovered Direct LAN peer 192.168.1.42:11491 (Laptop-GPU)",
        "[15:33:51] [pipeline] Completed /v1/chat/completions (36.3 tok/s, 8.7s)",
      ].filter((line) => filter === "all" || line.includes(`[${filter}]`)),
    };
  }
  return invoke<TrayLogsResponse>("tray_get_logs", { limit, filter });
}

export async function discoverCluster(): Promise<ClusterInfo> {
  if (!isTauriRuntime()) {
    const s = getPreviewState();
    return {
      route_generation: s.route_generation,
      proxy_url: `http://127.0.0.1:${s.proxy_port}`,
      proxy_port: s.proxy_port,
      connected: true,
      route_label: s.pool_mode === "room" ? "Private Room · 2 devices" : "Public Pool",
      models: [
        { id: "auto", name: "Auto • Smart Router", supports_vision: true },
        { id: "flagship-35b-moe", name: "Qwen3-30B-A3B Coding MoE", supports_vision: false },
        { id: "starter-3b", name: "Qwen2.5-3B Fast", supports_vision: false },
        { id: "qwen3-vl-4b", name: "Qwen3-VL-4B Vision", supports_vision: true },
        { id: "ui-tars-7b", name: "UI-TARS-1.5-7B Desktop Vision", supports_vision: true },
      ],
      loaded_models: s.active_models,
      hook_port: 17442,
      platform: "windows",
      engine_ready: true,
      hooks_ready: true,
      shortcut_ready: true,
    };
  }
  return invoke<ClusterInfo>("discover_onionmint_cluster");
}

export async function takePendingStudioNav(): Promise<PendingStudioNav | null> {
  if (!isTauriRuntime()) return null;
  try {
    return await invoke<PendingStudioNav | null>("take_pending_studio_nav");
  } catch {
    return null;
  }
}

export async function toggleIslandWindow(): Promise<void> {
  if (!isTauriRuntime()) return;
  await invoke("toggle_island_window");
}
