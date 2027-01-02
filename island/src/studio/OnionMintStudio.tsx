import React, { useCallback, useEffect, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { ExternalLink, RefreshCw } from "lucide-react";
import { ChatView } from "./ChatView";
import { FirstRunOnboarding } from "./FirstRunOnboarding";
import { ModelsView } from "./ModelsView";
import { MonitorView } from "./MonitorView";
import { ProxyConnectView } from "./ProxyConnectView";
import { SettingsView } from "./SettingsView";
import { Sidebar } from "./Sidebar";
import {
  ClusterInfo,
  discoverCluster,
  getInitialTheme,
  isTauriRuntime,
  PendingStudioNav,
  persistTheme,
  StudioTheme,
  StudioView,
  takePendingStudioNav,
  toggleIslandWindow,
  trayGetState,
  traySendAction,
  TrayState,
} from "./types";

const VIEW_TITLES: Record<StudioView, string> = {
  onboarding: "Setup Guide",
  chat: "Chat",
  monitor: "Monitor",
  models: "Models",
  proxy: "Proxy & API",
  settings: "Settings",
};

const EMPTY_STATE: TrayState = {
  app_version: "0.7.0",
  sharing_mode: "smart_idle",
  preferred_power_mode: "smart_idle",
  status: "connecting",
  status_banner: "Connecting to Tray engine…",
  pool_mode: "room",
  room_configured: false,
  room_code_masked: "•••• ••••",
  onboarding_completed: true,
  onboarding_mode: "private_room",
  vram_used_mb: 0,
  vram_total_mb: 0,
  vram_is_gpu: true,
  gpu_name: "Detecting GPU…",
  gpu_backend: "cuda",
  cpu_pct: 0,
  ram_used_gb: 0,
  ram_total_gb: 0,
  tok_per_sec: 0,
  tok_history: [],
  ping_ms: 0,
  idle_sec: 0,
  idle_threshold_sec: 15,
  power_cap_pct: 100,
  custom_cap_pct: 100,
  auto_pause_for_games: true,
  gamer_paused: false,
  gamer_pause_reason: "",
  earned_usd: 0,
  credits: 0,
  est_usd_per_hr: 0,
  slice_label: "0 / 0",
  share_pct: 0,
  share_label: "0%",
  active_models: [],
  pipeline_slice_model: "auto",
  dedicated_model_id: "auto",
  custom_hf_repo: "",
  hf_token_set: false,
  proxy_running: false,
  proxy_enabled: true,
  proxy_port: 11442,
  proxy_api_key_set: false,
  proxy_error: "",
  route_generation: "",
  coordinator_url: "https://onionmint.com",
  tor_socks5: "",
  is_onion_route: false,
  account_linked: false,
  account_masked: "Not linked",
  direct_lan_peer: "",
  lan_peers: [],
  cache_dir: "",
  cache_used_gb: 0,
  cache_max_gb: 0,
  min_free_os_gb: 4,
  cache_clearing: false,
  auto_start: false,
  update_available: false,
  update_checking: false,
  update_status: "",
  update_error: "",
  latest_version: "",
  recent_requests: [],
};

const EMPTY_CLUSTER: ClusterInfo = {
  route_generation: "",
  proxy_url: "",
  proxy_port: 0,
  connected: false,
  route_label: "Checking Tray…",
  models: [{ id: "auto", name: "Auto • Smart Router", supports_vision: true }],
  loaded_models: [],
  hook_port: 17442,
  platform: "windows",
};

function normalizeView(raw?: string | null): StudioView | null {
  if (!raw) return null;
  if (
    raw === "onboarding" ||
    raw === "chat" ||
    raw === "monitor" ||
    raw === "models" ||
    raw === "proxy" ||
    raw === "settings"
  ) {
    return raw;
  }
  return null;
}

const StudioWorkspace: React.FC = () => {
  const [theme, setTheme] = useState<StudioTheme>(getInitialTheme);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [state, setState] = useState<TrayState>(EMPTY_STATE);
  const [stateLoaded, setStateLoaded] = useState(false);
  const [trayError, setTrayError] = useState("");
  const [cluster, setCluster] = useState<ClusterInfo>(EMPTY_CLUSTER);

  const previewView =
    !isTauriRuntime() && typeof window !== "undefined"
      ? normalizeView(new URLSearchParams(window.location.search).get("om_preview_view"))
      : null;
  const previewStepParam =
    !isTauriRuntime() && typeof window !== "undefined"
      ? Number(new URLSearchParams(window.location.search).get("om_preview_step") || "1")
      : 1;

  const [activeView, setActiveView] = useState<StudioView>(previewView || "monitor");
  const [onboardingStep, setOnboardingStep] = useState<1 | 2>(
    previewStepParam === 2 ? 2 : 1
  );
  const [sharingBusy, setSharingBusy] = useState(false);
  const [chatSessionVersion, setChatSessionVersion] = useState(0);

  // Scope Studio styling strictly to .om-studio-doc while mounted
  useEffect(() => {
    const root = document.documentElement;
    root.classList.add("om-studio-doc");
    root.setAttribute("data-theme", theme);
    return () => {
      root.classList.remove("om-studio-doc");
      root.removeAttribute("data-theme");
    };
  }, [theme]);

  const handleToggleTheme = () => {
    setTheme((prev) => {
      const next: StudioTheme = prev === "dark" ? "light" : "dark";
      persistTheme(next);
      return next;
    });
  };

  const refreshState = useCallback(async () => {
    try {
      const next = await trayGetState();
      setState(next);
      setTrayError("");
      setStateLoaded(true);
    } catch (err) {
      setTrayError(String(err));
    }
  }, []);

  const refreshCluster = useCallback(async (): Promise<ClusterInfo | null> => {
    try {
      const info = await discoverCluster();
      setCluster(info);
      return info;
    } catch {
      // Keep prior cluster state if offline
      return null;
    }
  }, []);

  // Poll tray_get_state every 1500ms (paused when document hidden)
  useEffect(() => {
    void refreshState();
    const tick = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshState();
    };
    const id = window.setInterval(tick, 1500);
    const onVis = () => {
      if (!document.hidden) void refreshState();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [refreshState]);

  // Poll discover_onionmint_cluster every 10s
  useEffect(() => {
    void refreshCluster();
    const id = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshCluster();
    }, 10000);
    return () => window.clearInterval(id);
  }, [refreshCluster]);

  // Consume pending cold-mount studio navigation and listen to live events
  useEffect(() => {
    let disposed = false;
    const unsubs: Array<() => void> = [];
    const keep = (fn: () => void) => (disposed ? fn() : unsubs.push(fn));

    const applyNav = (nav?: PendingStudioNav | null) => {
      if (!nav) return;
      const target = normalizeView(nav.view);
      if (target) {
        setActiveView(target);
      }
      if (nav.step === 2) setOnboardingStep(2);
      else if (nav.step === 1) setOnboardingStep(1);
    };

    void takePendingStudioNav().then((nav) => {
      if (!disposed) applyNav(nav);
    });

    if (isTauriRuntime()) {
      listen<PendingStudioNav>("studio:navigate", (ev) => {
        if (!disposed) applyNav(ev.payload);
      }).then(keep);

      listen("studio:state-dirty", () => {
        if (!disposed) void refreshState();
      }).then(keep);

      listen("island:tray-ready", () => {
        if (!disposed) {
          void refreshState();
          void refreshCluster();
        }
      }).then(keep);
    }

    return () => {
      disposed = true;
      unsubs.forEach((fn) => fn());
    };
  }, [refreshState, refreshCluster]);

  const showOnboarding =
    activeView === "onboarding" || (stateLoaded && !state.onboarding_completed && !previewView);
  const effectiveView: StudioView = showOnboarding ? "onboarding" : activeView;

  const handleToggleSharing = async () => {
    setSharingBusy(true);
    try {
      await traySendAction("toggle_sharing");
      await refreshState();
    } finally {
      setSharingBusy(false);
    }
  };

  const handleConnectDevice = () => {
    setOnboardingStep(2);
    setActiveView("onboarding");
  };

  const handleNewChat = () => {
    setChatSessionVersion((v) => v + 1);
    setActiveView("chat");
  };

  const activeModelLabel =
    state.active_models && state.active_models.length > 0
      ? state.active_models[0]
      : "Auto-Pilot";
  const routePillText =
    state.pool_mode === "room" ? "Private Room" : "Public Pool";

  return (
    <div className={`om-shell ${sidebarCollapsed ? "is-collapsed" : ""}`}>
      <Sidebar
        state={state}
        activeView={effectiveView}
        collapsed={sidebarCollapsed}
        theme={theme}
        sharingBusy={sharingBusy}
        onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
        onToggleTheme={handleToggleTheme}
        onSelectView={(view) => {
          if (view === "onboarding") setOnboardingStep(1);
          setActiveView(view);
        }}
        onNewChat={handleNewChat}
        onToggleSharing={() => void handleToggleSharing()}
        onConnectDevice={handleConnectDevice}
      />

      <main className="om-main">
        <header className="om-topbar">
          <div className="om-topbar-left">
            <h1 className="om-topbar-title">{VIEW_TITLES[effectiveView]}</h1>
            <span className="om-pill is-accent om-mono">{activeModelLabel}</span>
            <span className="om-pill">{routePillText}</span>
          </div>

          <div className="om-topbar-right">
            {trayError && (
              <button
                type="button"
                className="om-btn om-btn-sm"
                onClick={() => void refreshState()}
                title={trayError}
              >
                <RefreshCw size={13} />
                <span>Reconnect Tray</span>
              </button>
            )}
            <button
              type="button"
              className="om-btn om-btn-sm"
              onClick={() => void toggleIslandWindow()}
              title="Show and toggle the floating Dynamic Island pill"
            >
              <ExternalLink size={13} />
              <span>Pop out Island</span>
            </button>
          </div>
        </header>

        <div
          className={`om-main-scroll ${effectiveView === "chat" ? "is-chat" : ""}`}
        >
          {trayError && effectiveView !== "chat" && (
            <div className="om-container" style={{ marginBottom: 14 }}>
              <div className="om-banner is-warn">
                <span>
                  Waiting for local Tray engine ({trayError}). Actions will resume as
                  soon as the engine responds.
                </span>
              </div>
            </div>
          )}

          {effectiveView === "onboarding" && (
            <FirstRunOnboarding
              state={state}
              initialStep={onboardingStep}
              onRefreshState={refreshState}
              onDone={() => setActiveView("monitor")}
            />
          )}

          {effectiveView === "chat" && (
            <ChatView
              state={state}
              cluster={cluster}
              sessionVersion={chatSessionVersion}
              onRefreshCluster={refreshCluster}
            />
          )}

          {effectiveView === "monitor" && (
            <MonitorView state={state} onRefreshState={refreshState} />
          )}

          {effectiveView === "models" && (
            <ModelsView state={state} onRefreshState={refreshState} />
          )}

          {effectiveView === "proxy" && (
            <ProxyConnectView state={state} onRefreshState={refreshState} />
          )}

          {effectiveView === "settings" && (
            <SettingsView state={state} onRefreshState={refreshState} />
          )}
        </div>
      </main>
    </div>
  );
};

export const OnionMintStudio: React.FC = () => {
  const isListeningCheck =
    typeof window !== "undefined" &&
    Boolean(
      (window as Window & { __ISLAND_LISTENING_CHECK__?: boolean })
        .__ISLAND_LISTENING_CHECK__
    );
  if (isListeningCheck) {
    return null;
  }
  return <StudioWorkspace />;
};
