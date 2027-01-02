import React, { useMemo, useState } from "react";
import { Box, Check, Search, Sparkles } from "lucide-react";
import {
  formatVramGb,
  InspectHfResult,
  totalClusterVramMb,
  traySendAction,
  TrayState,
} from "./types";

interface ModelsViewProps {
  state: TrayState;
  onRefreshState: () => Promise<void>;
}

interface CatalogModel {
  id: string;
  title: string;
  category: "auto" | "coding" | "vision" | "general";
  vramMb: number;
  summary: string;
}

const CATALOG_MODELS: CatalogModel[] = [
  {
    id: "auto",
    title: "Auto-Pilot",
    category: "auto",
    vramMb: 2048,
    summary: "Routes automatically between fast, coding MoE, and vision models.",
  },
  {
    id: "flagship-35b-moe",
    title: "Qwen3-30B-A3B MoE",
    category: "coding",
    vramMb: 18432,
    summary: "Sparse Mixture-of-Experts coding & reasoning flagship.",
  },
  {
    id: "llama-3.3-70b",
    title: "Llama-3.3-70B",
    category: "general",
    vramMb: 40960,
    summary: "Large general-purpose reasoning model across multi-device rooms.",
  },
  {
    id: "vision-7b-vl",
    title: "Qwen2.5-VL-7B",
    category: "vision",
    vramMb: 6144,
    summary: "High-accuracy screenshot, document, and UI vision understanding.",
  },
  {
    id: "starter-3b",
    title: "Llama-3.2-3B",
    category: "general",
    vramMb: 2600,
    summary: "Ultra-low-latency local assistant for quick completions.",
  },
  {
    id: "qwen2.5-1.5b",
    title: "Qwen2.5-1.5B",
    category: "general",
    vramMb: 1400,
    summary: "Lightweight edge model that fits even on modest laptops.",
  },
  {
    id: "qwen4-35b-a3b",
    title: "Qwen4-35B-A3B",
    category: "coding",
    vramMb: 21504,
    summary: "Next-gen coding & agentic MoE optimized for Split-Brain.",
  },
  {
    id: "inkling-2-mini",
    title: "Inkling-2-Mini",
    category: "coding",
    vramMb: 4608,
    summary: "Compact code & tool-calling model with snappy first-token speed.",
  },
  {
    id: "deepseek-v4.1-flash",
    title: "DeepSeek-V4.1-Flash",
    category: "coding",
    vramMb: 30720,
    summary: "High-throughput reasoning & math across pooled multi-PC VRAM.",
  },
];

function computeFitLabel(
  requiredMb: number,
  localMb: number,
  clusterMb: number,
  deviceCount: number
): { label: string; tone: "is-accent" | "is-warn" | "" } {
  if (localMb >= requiredMb) {
    return { label: "Fits your GPU", tone: "is-accent" };
  }
  if (clusterMb >= requiredMb && deviceCount > 1) {
    return { label: `Fits your ${deviceCount}-device room`, tone: "is-accent" };
  }
  return {
    label: "Needs +1 spare device (free) or $5 anonymous pool boost",
    tone: "is-warn",
  };
}

export const ModelsView: React.FC<ModelsViewProps> = ({ state, onRefreshState }) => {
  const [filter, setFilter] = useState<"all" | "fits" | "vision" | "coding">("all");
  const [search, setSearch] = useState("");
  const [hfRepo, setHfRepo] = useState(state.custom_hf_repo || "");
  const [hfQuant, setHfQuant] = useState("Q4_K_M");
  const [hfToken, setHfToken] = useState("");
  const [hfBusy, setHfBusy] = useState(false);
  const [hfResult, setHfResult] = useState<InspectHfResult | null>(null);
  const [hfError, setHfError] = useState("");
  const [activatingId, setActivatingId] = useState("");

  const localVramMb = Math.max(0, state.vram_total_mb || 0);
  const clusterVramMb = totalClusterVramMb(state);
  const deviceCount = 1 + (state.lan_peers?.length || 0);

  const visibleModels = useMemo(() => {
    const q = search.trim().toLowerCase();
    return CATALOG_MODELS.filter((m) => {
      if (filter === "fits" && m.vramMb > clusterVramMb) return false;
      if (filter === "vision" && m.category !== "vision") return false;
      if (filter === "coding" && m.category !== "coding") return false;
      if (q && !m.title.toLowerCase().includes(q) && !m.id.toLowerCase().includes(q)) {
        return false;
      }
      return true;
    });
  }, [filter, search, clusterVramMb]);

  const handleActivateModel = async (modelId: string) => {
    setActivatingId(modelId);
    try {
      await traySendAction("set_models", {
        pipeline_slice_model: modelId,
        dedicated_model_id: modelId,
      });
      await onRefreshState();
    } finally {
      setActivatingId("");
    }
  };

  const handleInspectHf = async (e: React.FormEvent) => {
    e.preventDefault();
    const repo = hfRepo.trim();
    if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) {
      setHfError("Enter a valid Hugging Face repo (e.g. Qwen/Qwen2.5-7B-Instruct-GGUF).");
      return;
    }
    setHfBusy(true);
    setHfError("");
    setHfResult(null);
    try {
      const res = await traySendAction<InspectHfResult>("inspect_hf", {
        hf_repo: repo,
        quant: hfQuant,
      });
      setHfResult(res);
    } catch (err) {
      setHfError(String(err));
    } finally {
      setHfBusy(false);
    }
  };

  const handleActivateCustomHf = async () => {
    const repo = hfRepo.trim();
    if (!repo) return;
    setActivatingId(repo);
    try {
      const payload: Record<string, unknown> = {
        custom_hf_repo: repo,
        pipeline_slice_model: repo,
      };
      if (hfToken.trim()) {
        payload.hf_token = hfToken.trim();
      }
      await traySendAction("set_models", payload);
      await onRefreshState();
    } finally {
      setActivatingId("");
    }
  };

  return (
    <div className="om-container">
      {/* Memory Summary & Filters */}
      <div className="om-card">
        <div className="om-card-head">
          <div>
            <h3 className="om-card-title">
              <Box size={16} style={{ color: "var(--om-accent-text)" }} />
              <span>Model Catalog &amp; Memory Fit</span>
            </h3>
            <p className="om-card-sub">
              Local VRAM: <strong className="om-mono">{formatVramGb(localVramMb)}</strong> ·{" "}
              {deviceCount}-device pool total:{" "}
              <strong className="om-mono">{formatVramGb(clusterVramMb)}</strong>
            </p>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <div style={{ position: "relative", display: "flex", alignItems: "center" }}>
              <Search
                size={14}
                style={{
                  position: "absolute",
                  left: 10,
                  color: "var(--om-ink-muted)",
                  pointerEvents: "none",
                }}
              />
              <input
                type="search"
                className="om-input"
                style={{ paddingLeft: 30, minWidth: 190 }}
                placeholder="Filter models…"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                aria-label="Filter models"
              />
            </div>
          </div>
        </div>

        <div className="om-tabs-row" role="tablist" aria-label="Model catalog filters">
          {(
            [
              ["all", "All models"],
              ["fits", "Fits hardware"],
              ["coding", "Coding & MoE"],
              ["vision", "Vision"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={filter === id}
              className={`om-tab-btn ${filter === id ? "is-active" : ""}`}
              onClick={() => setFilter(id)}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {/* Catalog Grid */}
      <div className="om-models-grid">
        {visibleModels.map((model) => {
          const fit = computeFitLabel(
            model.vramMb,
            localVramMb,
            clusterVramMb,
            deviceCount
          );
          const isActive =
            state.pipeline_slice_model === model.id ||
            (state.active_models || []).includes(model.id);

          return (
            <div
              key={model.id}
              className={`om-model-card ${isActive ? "is-active" : ""}`}
            >
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 8,
                  }}
                >
                  <strong style={{ fontSize: 15 }}>{model.title}</strong>
                  <span className="om-mono" style={{ fontSize: 12, color: "var(--om-ink-muted)" }}>
                    ~{formatVramGb(model.vramMb)}
                  </span>
                </div>
                <div className="om-mono" style={{ fontSize: 11.5, color: "var(--om-ink-muted)" }}>
                  {model.id}
                </div>
                <p className="om-card-sub">{model.summary}</p>
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                <span
                  className={`om-pill ${fit.tone}`}
                  style={{ whiteSpace: "normal", lineHeight: 1.35 }}
                >
                  {fit.label}
                </span>

                <button
                  type="button"
                  className={`om-btn om-btn-sm ${isActive ? "om-btn-primary" : ""}`}
                  onClick={() => void handleActivateModel(model.id)}
                  disabled={activatingId === model.id}
                >
                  {isActive && <Check size={14} />}
                  <span>
                    {activatingId === model.id
                      ? "Activating…"
                      : isActive
                        ? "Active"
                        : "Activate"}
                  </span>
                </button>
              </div>
            </div>
          );
        })}
      </div>

      {/* Hugging Face GGUF Inspector */}
      <div className="om-card">
        <div className="om-card-head">
          <div>
            <h3 className="om-card-title">
              <Sparkles size={16} style={{ color: "var(--om-accent-text)" }} />
              <span>Hugging Face GGUF Inspector</span>
            </h3>
            <p className="om-card-sub">
              Inspect any <span className="om-mono">owner/repo</span> GGUF before
              loading it across your GPU pool.
            </p>
          </div>
          {state.hf_token_set && (
            <span className="om-pill is-accent">HF Token saved</span>
          )}
        </div>

        <form
          onSubmit={(e) => void handleInspectHf(e)}
          style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}
        >
          <input
            type="text"
            className="om-input om-mono"
            style={{ flex: 2, minWidth: 220 }}
            placeholder="Qwen/Qwen2.5-7B-Instruct-GGUF"
            value={hfRepo}
            onChange={(e) => setHfRepo(e.target.value)}
            aria-label="Hugging Face repository"
          />
          <select
            className="om-select om-mono"
            value={hfQuant}
            onChange={(e) => setHfQuant(e.target.value)}
            aria-label="GGUF quantization"
          >
            <option value="Q4_K_M">Q4_K_M</option>
            <option value="Q5_K_M">Q5_K_M</option>
            <option value="Q6_K">Q6_K</option>
            <option value="Q8_0">Q8_0</option>
            <option value="auto">auto</option>
          </select>
          <input
            type="password"
            className="om-input"
            style={{ flex: 1, minWidth: 160 }}
            placeholder="Optional HF token (hf_…)"
            value={hfToken}
            onChange={(e) => setHfToken(e.target.value)}
            aria-label="Optional Hugging Face token"
          />
          <button type="submit" className="om-btn" disabled={hfBusy}>
            {hfBusy ? "Inspecting…" : "Inspect GGUF"}
          </button>
        </form>

        {hfError && (
          <div className="om-banner is-warn" style={{ marginTop: 10 }}>
            <span>{hfError}</span>
          </div>
        )}

        {hfResult && (
          <div
            className="om-banner is-accent"
            style={{ marginTop: 10 }}
          >
            <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
              <strong className="om-mono">
                {hfResult.model_id || hfResult.hf_repo || hfRepo}
              </strong>
              <span style={{ fontSize: 12 }}>
                Layers: {hfResult.n_layers ?? "auto"} · Est. VRAM:{" "}
                {hfResult.estimated_vram_mb
                  ? formatVramGb(hfResult.estimated_vram_mb)
                  : "auto"}{" "}
                · Quant: {hfResult.quant || hfQuant}
              </span>
            </div>
            <button
              type="button"
              className="om-btn om-btn-sm om-btn-primary"
              onClick={() => void handleActivateCustomHf()}
              disabled={activatingId === hfRepo.trim()}
            >
              Activate custom repo
            </button>
          </div>
        )}
      </div>
    </div>
  );
};
