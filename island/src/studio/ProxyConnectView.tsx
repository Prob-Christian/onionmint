import React, { useCallback, useEffect, useState } from "react";
import { Check, Copy, Eye, EyeOff, Key, Plug, Power } from "lucide-react";
import {
  PoolMode,
  ProxyToolId,
  trayGetSnippet,
  traySendAction,
  TraySnippetResponse,
  TrayState,
} from "./types";

interface ProxyConnectViewProps {
  state: TrayState;
  onRefreshState: () => Promise<void>;
}

const TOOL_TABS: Array<{ id: ProxyToolId; label: string }> = [
  { id: "cursor", label: "Cursor" },
  { id: "vscode", label: "VS Code" },
  { id: "claude", label: "Claude Code" },
  { id: "python", label: "Python" },
  { id: "js", label: "JS / Node" },
];

export const ProxyConnectView: React.FC<ProxyConnectViewProps> = ({
  state,
  onRefreshState,
}) => {
  const [tool, setTool] = useState<ProxyToolId>("cursor");
  const [reveal, setReveal] = useState(false);
  const [snippet, setSnippet] = useState<TraySnippetResponse | null>(null);
  const [loadingSnippet, setLoadingSnippet] = useState(false);
  const [portInput, setPortInput] = useState(String(state.proxy_port || 11442));
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState<"url" | "snippet" | null>(null);
  const [feedback, setFeedback] = useState("");

  useEffect(() => {
    setPortInput(String(state.proxy_port || 11442));
  }, [state.proxy_port]);

  const loadSnippet = useCallback(async (selectedTool: ProxyToolId, shouldReveal: boolean) => {
    setLoadingSnippet(true);
    try {
      const res = await trayGetSnippet(selectedTool, shouldReveal);
      setSnippet(res);
    } catch (err) {
      setSnippet({
        ok: false,
        tool: selectedTool,
        revealed: shouldReveal,
        endpoint: `http://localhost:${state.proxy_port || 11442}/v1`,
        text: `Unable to load snippet: ${String(err)}`,
      });
    } finally {
      setLoadingSnippet(false);
    }
  }, [state.proxy_port]);

  useEffect(() => {
    void loadSnippet(tool, reveal);
  }, [tool, reveal, loadSnippet]);

  const endpointUrl = `http://localhost:${state.proxy_port || 11442}/v1`;

  const handleToggleProxy = async () => {
    setBusy(true);
    setFeedback("");
    try {
      await traySendAction("set_proxy_config", {
        enabled: !state.proxy_enabled,
      });
      await onRefreshState();
    } catch (err) {
      setFeedback(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRouteChange = async (poolMode: PoolMode) => {
    setBusy(true);
    setFeedback("");
    try {
      await traySendAction("set_proxy_config", { pool_mode: poolMode });
      await onRefreshState();
    } catch (err) {
      setFeedback(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveProxyConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    const portNum = Number(portInput);
    if (!Number.isInteger(portNum) || portNum < 1024 || portNum > 65535) {
      setFeedback("Port must be an integer between 1024 and 65535.");
      return;
    }
    setBusy(true);
    setFeedback("");
    try {
      const payload: Record<string, unknown> = { port: portNum };
      if (apiKeyInput.trim()) {
        payload.api_key = apiKeyInput.trim();
      }
      await traySendAction("set_proxy_config", payload);
      setApiKeyInput("");
      await onRefreshState();
      await loadSnippet(tool, reveal);
      setFeedback("Proxy configuration saved.");
    } catch (err) {
      setFeedback(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCopy = async (kind: "url" | "snippet") => {
    try {
      const text = kind === "url" ? endpointUrl : snippet?.text || "";
      await navigator.clipboard.writeText(text);
      setCopied(kind);
      window.setTimeout(() => setCopied(null), 1800);
    } catch {
      setFeedback("Clipboard copy failed.");
    }
  };

  return (
    <div className="om-container">
      {/* Endpoint Status Banner */}
      <div className="om-card">
        <div className="om-card-head">
          <div>
            <h3 className="om-card-title">
              <Plug size={16} style={{ color: "var(--om-accent-text)" }} />
              <span>Local OpenAI-Compatible Endpoint</span>
            </h3>
            <p className="om-card-sub">
              Loopback-only proxy with fail-closed{" "}
              <span className="om-mono">LOCAL/LAN ONLY</span> file guarantees.
            </p>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span className={`om-pill ${state.proxy_enabled ? "is-accent" : "is-warn"}`}>
              <span
                className={`om-status-dot ${state.proxy_enabled ? "is-live" : "is-warn"}`}
              />
              {state.proxy_enabled ? "Proxy Enabled" : "Proxy Disabled"}
            </span>
            <button
              type="button"
              className={`om-btn om-btn-sm ${
                state.proxy_enabled ? "om-btn-danger" : "om-btn-primary"
              }`}
              onClick={() => void handleToggleProxy()}
              disabled={busy}
            >
              <Power size={13} />
              <span>{state.proxy_enabled ? "Disable proxy" : "Enable proxy"}</span>
            </button>
          </div>
        </div>

        <div className="om-room-code-box">
          <span className="om-room-code-text">{endpointUrl}</span>
          <button
            type="button"
            className="om-btn om-btn-sm"
            onClick={() => void handleCopy("url")}
          >
            {copied === "url" ? <Check size={13} /> : <Copy size={13} />}
            <span>{copied === "url" ? "Copied URL" : "Copy base URL"}</span>
          </button>
        </div>

        {state.proxy_error && (
          <div className="om-banner is-warn" style={{ marginTop: 10 }}>
            <span>{state.proxy_error}</span>
          </div>
        )}
      </div>

      {/* Route & Port Configuration */}
      <div className="om-card">
        <div className="om-card-head">
          <h3 className="om-card-title">Route &amp; Access Controls</h3>
          <div className="om-tabs-row" role="group" aria-label="Proxy routing pool">
            <button
              type="button"
              className={`om-tab-btn ${state.pool_mode === "room" ? "is-active" : ""}`}
              onClick={() => void handleRouteChange("room")}
              disabled={busy}
            >
              Private Room
            </button>
            <button
              type="button"
              className={`om-tab-btn ${state.pool_mode === "public" ? "is-active" : ""}`}
              onClick={() => void handleRouteChange("public")}
              disabled={busy}
            >
              Public Pool
            </button>
          </div>
        </div>

        <form
          onSubmit={(e) => void handleSaveProxyConfig(e)}
          style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "flex-end" }}
        >
          <div style={{ display: "flex", flexDirection: "column", gap: 4, width: 130 }}>
            <label htmlFor="om-proxy-port" style={{ fontSize: 12, color: "var(--om-ink-muted)" }}>
              Loopback port
            </label>
            <input
              id="om-proxy-port"
              type="number"
              min={1024}
              max={65535}
              className="om-input om-mono"
              value={portInput}
              onChange={(e) => setPortInput(e.target.value)}
            />
          </div>

          <div style={{ display: "flex", flexDirection: "column", gap: 4, flex: 1, minWidth: 220 }}>
            <label htmlFor="om-proxy-key" style={{ fontSize: 12, color: "var(--om-ink-muted)" }}>
              Optional API key ({state.proxy_api_key_set ? "currently set & masked" : "none set"})
            </label>
            <div style={{ position: "relative", display: "flex", alignItems: "center" }}>
              <Key
                size={14}
                style={{
                  position: "absolute",
                  left: 10,
                  color: "var(--om-ink-muted)",
                  pointerEvents: "none",
                }}
              />
              <input
                id="om-proxy-key"
                type="password"
                className="om-input om-mono"
                style={{ width: "100%", paddingLeft: 32 }}
                placeholder={
                  state.proxy_api_key_set ? "••••-••••-•••• (leave blank to keep)" : "Enter new API key…"
                }
                value={apiKeyInput}
                onChange={(e) => setApiKeyInput(e.target.value)}
              />
            </div>
          </div>

          <button type="submit" className="om-btn om-btn-primary" disabled={busy}>
            Save proxy settings
          </button>
        </form>

        {feedback && (
          <div className="om-banner" style={{ marginTop: 10 }}>
            <span>{feedback}</span>
          </div>
        )}
      </div>

      {/* Integration Snippets */}
      <div className="om-card">
        <div className="om-card-head">
          <div className="om-tabs-row" role="tablist" aria-label="Client integration snippets">
            {TOOL_TABS.map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={tool === t.id}
                className={`om-tab-btn ${tool === t.id ? "is-active" : ""}`}
                onClick={() => setTool(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <button
              type="button"
              className="om-btn om-btn-sm"
              onClick={() => setReveal((r) => !r)}
            >
              {reveal ? <EyeOff size={13} /> : <Eye size={13} />}
              <span>{reveal ? "Mask secret" : "Reveal"}</span>
            </button>
            <button
              type="button"
              className="om-btn om-btn-sm om-btn-primary"
              onClick={() => void handleCopy("snippet")}
            >
              {copied === "snippet" ? <Check size={13} /> : <Copy size={13} />}
              <span>{copied === "snippet" ? "Copied" : "Copy snippet"}</span>
            </button>
          </div>
        </div>

        <pre className="om-code-block">
          {loadingSnippet ? "Loading snippet…" : snippet?.text || ""}
        </pre>
      </div>
    </div>
  );
};
