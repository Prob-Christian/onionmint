import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  Cpu,
  DollarSign,
  Gamepad2,
  HardDrive,
  RefreshCw,
  ScrollText,
  Server,
  X,
  Zap,
} from "lucide-react";
import {
  formatVramGb,
  LogFilter,
  PowerMode,
  trayGetLogs,
  TrayLogsResponse,
  traySendAction,
  TrayState,
} from "./types";

interface MonitorViewProps {
  state: TrayState;
  onRefreshState: () => Promise<void>;
}

const SEGMENTS = 24;

function SegmentedBar({
  ratio,
  warnAt = 0.8,
  dangerAt = 0.94,
}: {
  ratio: number;
  warnAt?: number;
  dangerAt?: number;
}) {
  const clamped = Math.max(0, Math.min(1, Number.isFinite(ratio) ? ratio : 0));
  const litCount = Math.round(clamped * SEGMENTS);
  return (
    <div className="om-segmented-bar" role="progressbar" aria-valuenow={Math.round(clamped * 100)} aria-valuemin={0} aria-valuemax={100}>
      {Array.from({ length: SEGMENTS }).map((_, i) => {
        const segRatio = (i + 1) / SEGMENTS;
        let cls = "om-seg";
        if (i < litCount) {
          if (segRatio >= dangerAt) cls += " is-danger";
          else if (segRatio >= warnAt) cls += " is-warn";
          else cls += " is-lit";
        }
        return <div key={i} className={cls} />;
      })}
    </div>
  );
}

function Sparkline({ values }: { values: number[] }) {
  const series = values && values.length > 1 ? values : [0, 0];
  const min = Math.min(...series);
  const max = Math.max(...series, min + 1);
  const w = 260;
  const h = 34;
  const pts = series
    .map((v, idx) => {
      const x = (idx / Math.max(1, series.length - 1)) * w;
      const y = h - 4 - ((v - min) / (max - min)) * (h - 8);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const areaPts = `0,${h} ${pts} ${w},${h}`;

  return (
    <svg className="om-sparkline" viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" aria-hidden="true">
      <polygon points={areaPts} fill="var(--om-accent-tint)" />
      <polyline
        fill="none"
        stroke="var(--om-accent)"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={pts}
      />
    </svg>
  );
}

function resolveMonitorPhase(state: TrayState): "Standby" | "Idle" | "Pooling" | "Generating" {
  if (state.sharing_mode === "paused" || state.gamer_paused) return "Standby";
  if (state.tok_per_sec > 1.0) return "Generating";
  if (state.status === "connected" || (state.active_models && state.active_models.length > 0)) {
    return "Pooling";
  }
  return "Idle";
}

export const MonitorView: React.FC<MonitorViewProps> = ({ state, onRefreshState }) => {
  const [powerCapDraft, setPowerCapDraft] = useState(state.custom_cap_pct || state.power_cap_pct || 100);
  const [logsOpen, setLogsOpen] = useState(false);
  const [logFilter, setLogFilter] = useState<LogFilter>("all");
  const [logsData, setLogsData] = useState<TrayLogsResponse | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);

  useEffect(() => {
    setPowerCapDraft(state.custom_cap_pct || state.power_cap_pct || 100);
  }, [state.custom_cap_pct, state.power_cap_pct]);

  const loadLogs = useCallback(async (filter: LogFilter) => {
    setLogsLoading(true);
    try {
      const res = await trayGetLogs(150, filter);
      setLogsData(res);
    } catch {
      setLogsData({
        ok: false,
        filter,
        status_strip: "Tray logs unavailable",
        lines: ["Could not load logs from local Tray engine."],
      });
    } finally {
      setLogsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (logsOpen) {
      void loadLogs(logFilter);
    }
  }, [logsOpen, logFilter, loadLogs]);

  const handlePowerModeChange = async (mode: PowerMode) => {
    await traySendAction("set_power_mode", { mode });
    await onRefreshState();
  };

  const commitPowerCap = async (cap: number) => {
    await traySendAction("set_power_cap", { cap_pct: cap });
    await onRefreshState();
  };

  const phase = resolveMonitorPhase(state);
  const vramRatio =
    state.vram_total_mb > 0 ? state.vram_used_mb / state.vram_total_mb : 0;
  const activeModelText =
    state.active_models && state.active_models.length > 0
      ? state.active_models.join(", ")
      : "Standby";

  return (
    <div className="om-container">
      {/* Live State Strip */}
      <div className="om-state-strip">
        <div className="om-state-phases" aria-label="Engine activity phases">
          {(["Standby", "Idle", "Pooling", "Generating"] as const).map((p) => (
            <span
              key={p}
              className={`om-phase-chip ${phase === p ? "is-active" : ""}`}
            >
              {phase === p ? `[${p}]` : p}
            </span>
          ))}
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <span className="om-pill is-accent om-mono">{activeModelText}</span>
          <span className="om-pill">
            {state.pool_mode === "room" ? "Private Room" : "Public Pool"} ·{" "}
            {Math.round(state.ping_ms || 0)} ms
          </span>
          <button
            type="button"
            className="om-btn om-btn-sm"
            onClick={() => setLogsOpen(true)}
          >
            <ScrollText size={14} />
            <span>Logs</span>
          </button>
        </div>
      </div>

      {/* 4-Tile Telemetry Grid */}
      <div className="om-telemetry-grid">
        {/* Tile 1: Speed */}
        <div className="om-metric-tile">
          <div className="om-metric-head">
            <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <Activity size={15} style={{ color: "var(--om-accent-text)" }} />
              <span>Speed</span>
            </span>
            <span className="om-mono">{state.slice_label || "Local"}</span>
          </div>
          <div className="om-metric-value-row">
            <span className="om-metric-value om-mono">
              {(state.tok_per_sec || 0).toFixed(1)} tok/s
            </span>
            <span className="om-metric-sub">
              CPU {(state.cpu_pct || 0).toFixed(0)}% · RAM{" "}
              {(state.ram_used_gb || 0).toFixed(1)}/{(state.ram_total_gb || 0).toFixed(0)} GB
            </span>
          </div>
          <Sparkline values={state.tok_history} />
        </div>

        {/* Tile 2: VRAM / Pool */}
        <div className="om-metric-tile">
          <div className="om-metric-head">
            <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <HardDrive size={15} style={{ color: "var(--om-accent-text)" }} />
              <span>VRAM / Pool</span>
            </span>
            <span className="om-mono">{state.gpu_backend?.toUpperCase() || "GPU"}</span>
          </div>
          <div className="om-metric-value-row">
            <span className="om-metric-value om-mono">
              {formatVramGb(state.vram_used_mb)} / {formatVramGb(state.vram_total_mb)}
            </span>
            <span className="om-metric-sub" title={state.gpu_name}>
              {state.gpu_name || "No GPU detected"}
            </span>
          </div>
          <SegmentedBar ratio={vramRatio} />
        </div>

        {/* Tile 3: Power & Smart Idle */}
        <div className="om-metric-tile">
          <div className="om-metric-head">
            <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <Zap size={15} style={{ color: "var(--om-accent-text)" }} />
              <span>Power &amp; Smart Idle</span>
            </span>
            <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
              {state.gamer_paused && (
                <span className="om-pill is-warn">
                  <Gamepad2 size={12} />
                  <span>{state.gamer_pause_reason || "Game paused"}</span>
                </span>
              )}
              <select
                className="om-select"
                style={{ minHeight: 28, padding: "2px 8px", fontSize: 12 }}
                value={state.sharing_mode}
                onChange={(e) => void handlePowerModeChange(e.target.value as PowerMode)}
                aria-label="Power mode"
              >
                <option value="smart_idle">Smart Idle</option>
                <option value="always_eco">Always Eco</option>
                <option value="always_turbo">Always Turbo</option>
                <option value="custom_cap">Custom Cap</option>
                <option value="paused">Paused</option>
              </select>
            </div>
          </div>

          <div className="om-metric-value-row">
            <span className="om-metric-value om-mono">{powerCapDraft}% cap</span>
            <span className="om-metric-sub">
              Idle {state.idle_sec}s / {state.idle_threshold_sec}s
            </span>
          </div>

          <input
            type="range"
            min={10}
            max={100}
            step={5}
            value={powerCapDraft}
            className="om-range"
            aria-label="GPU power cap percentage"
            onChange={(e) => setPowerCapDraft(Number(e.target.value))}
            onMouseUp={() => void commitPowerCap(powerCapDraft)}
            onTouchEnd={() => void commitPowerCap(powerCapDraft)}
            onKeyUp={() => void commitPowerCap(powerCapDraft)}
          />
        </div>

        {/* Tile 4: Earnings & Credits */}
        <div className="om-metric-tile">
          <div className="om-metric-head">
            <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <DollarSign size={15} style={{ color: "var(--om-accent-text)" }} />
              <span>Earnings &amp; Credits</span>
            </span>
            {state.pool_mode === "room" ? (
              <span className="om-pill is-accent">Private Room · Free</span>
            ) : (
              <span className="om-pill">Share {state.share_label || `${state.share_pct}%`}</span>
            )}
          </div>
          <div className="om-metric-value-row">
            <span className="om-metric-value om-mono">
              ${(state.earned_usd || 0).toFixed(4)}
            </span>
            <span className="om-metric-sub om-mono">
              {(state.credits || 0).toFixed(1)} credits · ~$
              {(state.est_usd_per_hr || 0).toFixed(2)}/hr
            </span>
          </div>
          <SegmentedBar
            ratio={state.pool_mode === "room" ? 1 : Math.min(1, (state.share_pct || 0) / 100)}
          />
        </div>
      </div>

      {/* Cluster & Split-Brain Topology */}
      <div className="om-card">
        <div className="om-card-head">
          <div>
            <h3 className="om-card-title">
              <Server size={16} style={{ color: "var(--om-accent-text)" }} />
              <span>Cluster &amp; Split-Brain Topology</span>
            </h3>
            <p className="om-card-sub">
              {state.direct_lan_peer
                ? `Direct LAN peer active: ${state.direct_lan_peer}`
                : "Local GPU node + paired LAN/Room peers"}
            </p>
          </div>
          <span className="om-pill">
            {(state.lan_peers?.length || 0) + 1} active node
            {(state.lan_peers?.length || 0) === 0 ? "" : "s"}
          </span>
        </div>

        <div className="om-topology-grid">
          <div className="om-node-card">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
              <strong style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <Cpu size={14} style={{ color: "var(--om-accent-text)" }} />
                <span>This PC (Primary)</span>
              </strong>
              <span className="om-pill is-accent">Ready</span>
            </div>
            <div className="om-card-sub om-mono">{state.gpu_name || "Local CPU/GPU"}</div>
            <div className="om-card-sub om-mono">
              VRAM: {formatVramGb(state.vram_used_mb)} / {formatVramGb(state.vram_total_mb)} ·
              Slice {state.slice_label || "auto"}
            </div>
          </div>

          {(state.lan_peers || []).map((peer) => (
            <div key={peer.endpoint} className="om-node-card">
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                <strong>{peer.node_name || peer.endpoint}</strong>
                <span className={`om-pill ${peer.ready ? "is-accent" : "is-warn"}`}>
                  {peer.ready ? "Ready" : "Syncing"}
                </span>
              </div>
              <div className="om-card-sub om-mono">{peer.endpoint}</div>
              <div className="om-card-sub om-mono">
                Models: {(peer.loaded_models || [peer.model_id]).filter(Boolean).join(", ") || "idle"} · Layers {peer.layers || "auto"} · Free{" "}
                {formatVramGb(peer.free_vram_mb)}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Recent Requests Table */}
      <div className="om-card">
        <div className="om-card-head">
          <h3 className="om-card-title">Recent Requests</h3>
          <span className="om-card-sub">Latest local proxy completions</span>
        </div>

        {!state.recent_requests || state.recent_requests.length === 0 ? (
          <p className="om-card-sub">No proxy requests recorded yet in this session.</p>
        ) : (
          <div className="om-table-wrap">
            <table className="om-table">
              <thead>
                <tr>
                  <th>TIME</th>
                  <th>MODEL</th>
                  <th>MODE</th>
                  <th>TOK/S</th>
                  <th>DURATION</th>
                  <th>STATUS</th>
                </tr>
              </thead>
              <tbody>
                {state.recent_requests.map((req, idx) => (
                  <tr key={`${req.time}-${req.model}-${idx}`}>
                    <td className="om-mono">{req.time}</td>
                    <td className="om-mono">{req.model}</td>
                    <td>
                      <span className="om-pill">{req.mode}</span>
                    </td>
                    <td className="om-mono">{req.tok_per_sec.toFixed(1)}</td>
                    <td className="om-mono">{(req.duration_ms / 1000).toFixed(1)}s</td>
                    <td>
                      <span
                        className={`om-pill ${
                          req.status === "done"
                            ? "is-accent"
                            : req.status === "error"
                              ? "is-danger"
                              : "is-warn"
                        }`}
                      >
                        {req.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Slide-over Logs Drawer */}
      {logsOpen && (
        <div
          className="om-drawer-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="Tray engine logs"
          onClick={() => setLogsOpen(false)}
        >
          <div className="om-drawer" onClick={(e) => e.stopPropagation()}>
            <div className="om-drawer-head">
              <div>
                <h3 className="om-card-title">Engine Logs</h3>
                <p className="om-card-sub om-mono">
                  {logsData?.status_strip || "Loading status…"}
                </p>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <button
                  type="button"
                  className="om-btn om-btn-sm"
                  onClick={() => void loadLogs(logFilter)}
                  disabled={logsLoading}
                >
                  <RefreshCw size={13} />
                  <span>Refresh</span>
                </button>
                <button
                  type="button"
                  className="om-icon-btn"
                  onClick={() => setLogsOpen(false)}
                  aria-label="Close logs drawer"
                >
                  <X size={16} />
                </button>
              </div>
            </div>

            <div className="om-drawer-body">
              <div className="om-tabs-row" role="tablist" aria-label="Log category filters">
                {(["all", "pipeline", "errors", "tunnel", "gpu"] as const).map((f) => (
                  <button
                    key={f}
                    type="button"
                    role="tab"
                    aria-selected={logFilter === f}
                    className={`om-tab-btn ${logFilter === f ? "is-active" : ""}`}
                    onClick={() => setLogFilter(f)}
                  >
                    {f}
                  </button>
                ))}
              </div>

              <pre className="om-log-box">
                {logsLoading
                  ? "Loading scrubbed diagnostics…"
                  : (logsData?.lines || []).join("\n") || "No log lines for this filter."}
              </pre>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
