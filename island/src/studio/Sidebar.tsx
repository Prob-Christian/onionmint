import React from "react";
import {
  Activity,
  Box,
  Compass,
  type LucideIcon,
  MessageSquare,
  Moon,
  Network,
  PanelLeftClose,
  PanelLeftOpen,
  Pause,
  Play,
  Plus,
  Plug,
  Settings,
  Sun,
} from "lucide-react";
import { formatVramGb, StudioTheme, StudioView, TrayState } from "./types";

interface SidebarProps {
  state: TrayState;
  activeView: StudioView;
  collapsed: boolean;
  theme: StudioTheme;
  sharingBusy: boolean;
  onToggleCollapse: () => void;
  onToggleTheme: () => void;
  onSelectView: (view: StudioView) => void;
  onNewChat: () => void;
  onToggleSharing: () => void;
  onConnectDevice: () => void;
}

export function PixelOnionIcon({ size = 24 }: { size?: number }) {
  return (
    <svg
      aria-hidden="true"
      width={size}
      height={size}
      viewBox="0 0 16 16"
      shapeRendering="crispEdges"
      style={{ flexShrink: 0 }}
    >
      <path fill="#34d399" d="M6 1h2v2h1V2h1V1h3v2h-2v1H9v2H7V4H6V3H5V1z" />
      <path
        fill="#f0fdf4"
        stroke="#10b981"
        strokeWidth="0.4"
        d="M6 5h4v1h2v1h1v1h1v5h-2v1h-2v1H6v-1H4v-1H2V8h1V7h1V6h2z"
      />
      <path fill="#0f172a" d="M5 9h2v2H5zM9 9h2v2H9z" />
    </svg>
  );
}

const NAV_ITEMS: Array<{
  id: StudioView;
  label: string;
  icon: LucideIcon;
}> = [
  { id: "chat", label: "Chat", icon: MessageSquare },
  { id: "monitor", label: "Monitor", icon: Activity },
  { id: "models", label: "Models", icon: Box },
  { id: "proxy", label: "Proxy & API", icon: Plug },
  { id: "settings", label: "Settings", icon: Settings },
  { id: "onboarding", label: "Setup guide", icon: Compass },
];

export const Sidebar: React.FC<SidebarProps> = ({
  state,
  activeView,
  collapsed,
  theme,
  sharingBusy,
  onToggleCollapse,
  onToggleTheme,
  onSelectView,
  onNewChat,
  onToggleSharing,
  onConnectDevice,
}) => {
  const isPaused = state.sharing_mode === "paused";
  const isSharing = !isPaused;
  const routeTitle = state.pool_mode === "room" ? "Private Room" : "Public Pool";
  const activeModelsText =
    state.active_models && state.active_models.length > 0
      ? state.active_models.join(", ")
      : state.gpu_name || "No model loaded";
  const vramUsedGb = formatVramGb(state.vram_used_mb);
  const vramTotalGb = formatVramGb(state.vram_total_mb);

  const statusDotClass = isPaused
    ? ""
    : state.gamer_paused
      ? "is-warn"
      : state.status === "error"
        ? "is-danger"
        : "is-live";

  return (
    <aside className="om-sidebar" aria-label="OnionMint Studio navigation">
      <div className="om-brand-row">
        <div className="om-brand-lockup">
          <PixelOnionIcon size={24} />
          {!collapsed && (
            <>
              <span className="om-brand-name">OnionMint</span>
              <span className="om-brand-tag">Studio</span>
            </>
          )}
        </div>
        <button
          type="button"
          className="om-icon-btn"
          onClick={onToggleCollapse}
          title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
        >
          {collapsed ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}
        </button>
      </div>

      <div className="om-sidebar-ctas">
        <button
          type="button"
          className={`om-cta-primary ${isSharing ? "is-sharing" : ""}`}
          onClick={onToggleSharing}
          disabled={sharingBusy}
          title={isSharing ? "Pause GPU sharing" : "Start GPU sharing"}
        >
          {isSharing ? <Pause size={15} /> : <Play size={15} />}
          {!collapsed && <span>{isSharing ? "Pause Sharing" : "Start Sharing"}</span>}
        </button>

        <button
          type="button"
          className="om-cta-secondary"
          onClick={onNewChat}
          title="New Chat"
        >
          <Plus size={15} />
          {!collapsed && <span>New Chat</span>}
        </button>
      </div>

      {!collapsed && (
        <div className="om-sidebar-section">
          <div className="om-sidebar-section-head">
            <span>Cluster & Rooms</span>
            <span className="om-mono">
              {(state.lan_peers?.length || 0) + 1} node
              {(state.lan_peers?.length || 0) === 0 ? "" : "s"}
            </span>
          </div>
          <div className="om-route-chip" title={routeTitle}>
            <Network size={14} style={{ flexShrink: 0, color: "var(--om-accent-text)" }} />
            <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {routeTitle}
              {state.pool_mode === "room" && state.room_configured ? " · Active" : ""}
            </span>
          </div>
          {state.lan_peers && state.lan_peers.length > 0 && (
            <div className="om-peer-mini-list">
              {state.lan_peers.slice(0, 3).map((peer) => (
                <div key={peer.endpoint} className="om-peer-mini-item" title={peer.endpoint}>
                  <span>{peer.node_name || peer.endpoint}</span>
                  <span className="om-mono">{formatVramGb(peer.free_vram_mb)}</span>
                </div>
              ))}
            </div>
          )}
          <button type="button" className="om-link-btn" onClick={onConnectDevice}>
            <Plus size={13} />
            <span>Connect device</span>
          </button>
        </div>
      )}

      <nav className="om-nav" aria-label="Primary views">
        {NAV_ITEMS.map(({ id, label, icon: Icon }) => {
          const active = activeView === id;
          return (
            <button
              key={id}
              type="button"
              className={`om-nav-item ${active ? "is-active" : ""}`}
              onClick={() => onSelectView(id)}
              title={label}
              aria-current={active ? "page" : undefined}
            >
              <Icon size={17} />
              {!collapsed && <span>{label}</span>}
            </button>
          );
        })}
      </nav>

      <div className="om-sidebar-spacer" />

      <div className="om-sidebar-foot">
        {!collapsed && (
          <div className="om-hw-pill" title={state.gpu_name || "Local hardware"}>
            <div className="om-hw-pill-top">
              <span className={`om-status-dot ${statusDotClass}`} />
              <span>{activeModelsText}</span>
            </div>
            <div className="om-hw-pill-sub">
              {state.vram_is_gpu ? `${vramUsedGb} / ${vramTotalGb} VRAM` : "CPU fallback"} ·{" "}
              {state.status_banner || state.status}
            </div>
          </div>
        )}

        <button
          type="button"
          className="om-theme-toggle"
          onClick={onToggleTheme}
          title={theme === "dark" ? "Switch to Light Mode" : "Switch to Dark Mode"}
          aria-label={theme === "dark" ? "Switch to Light Mode" : "Switch to Dark Mode"}
        >
          {!collapsed && (
            <span>{theme === "dark" ? "Dark mode" : "Light mode"}</span>
          )}
          {theme === "dark" ? <Sun size={15} /> : <Moon size={15} />}
        </button>
      </div>
    </aside>
  );
};
