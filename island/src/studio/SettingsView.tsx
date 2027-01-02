import React, { useEffect, useState } from "react";
import {
  Check,
  Copy,
  Download,
  Eye,
  EyeOff,
  HardDrive,
  RefreshCw,
  Shield,
  Sliders,
  Trash2,
} from "lucide-react";
import { PowerMode, traySendAction, TrayState } from "./types";

interface SettingsViewProps {
  state: TrayState;
  onRefreshState: () => Promise<void>;
}

type SettingsTab = "general" | "power" | "storage" | "updates";

export const SettingsView: React.FC<SettingsViewProps> = ({
  state,
  onRefreshState,
}) => {
  const [tab, setTab] = useState<SettingsTab>("general");
  const [accountDraft, setAccountDraft] = useState("");
  const [revealedAccount, setRevealedAccount] = useState("");
  const [showAccount, setShowAccount] = useState(false);

  const [roomDraft, setRoomDraft] = useState("");
  const [revealedRoom, setRevealedRoom] = useState("");
  const [showRoom, setShowRoom] = useState(false);

  const [coordinatorUrl, setCoordinatorUrl] = useState(state.coordinator_url || "");
  const [torSocks5, setTorSocks5] = useState(state.tor_socks5 || "");
  const [cacheDir, setCacheDir] = useState(state.cache_dir || "");
  const [cacheMaxGb, setCacheMaxGb] = useState(String(state.cache_max_gb ?? 0));
  const [minFreeGb, setMinFreeGb] = useState(String(state.min_free_os_gb ?? 4));
  const [powerCapDraft, setPowerCapDraft] = useState(state.custom_cap_pct || 100);

  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [copiedField, setCopiedField] = useState<string | null>(null);

  useEffect(() => {
    setCoordinatorUrl(state.coordinator_url || "");
    setTorSocks5(state.tor_socks5 || "");
    setCacheDir(state.cache_dir || "");
    setCacheMaxGb(String(state.cache_max_gb ?? 0));
    setMinFreeGb(String(state.min_free_os_gb ?? 4));
    setPowerCapDraft(state.custom_cap_pct || state.power_cap_pct || 100);
  }, [
    state.coordinator_url,
    state.tor_socks5,
    state.cache_dir,
    state.cache_max_gb,
    state.min_free_os_gb,
    state.custom_cap_pct,
    state.power_cap_pct,
  ]);

  const revealSecretField = async (field: "account_key" | "room_code") => {
    const res = await traySendAction<{ ok?: boolean; value?: string }>("reveal_secret", {
      field,
    });
    const val = res?.value || "";
    if (field === "account_key") {
      setRevealedAccount(val);
      setShowAccount(true);
    } else {
      setRevealedRoom(val);
      setShowRoom(true);
    }
    return val;
  };

  const copySecretField = async (field: "account_key" | "room_code") => {
    try {
      const val =
        field === "account_key"
          ? revealedAccount || (await revealSecretField("account_key"))
          : revealedRoom || (await revealSecretField("room_code"));
      if (!val) return;
      await navigator.clipboard.writeText(val);
      setCopiedField(field);
      window.setTimeout(() => setCopiedField(null), 1600);
    } catch {
      setNotice("Unable to copy to clipboard.");
    }
  };

  const handleSaveGeneral = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setNotice("");
    try {
      const settingsPayload: Record<string, unknown> = {
        coordinator_url: coordinatorUrl.trim(),
        tor_socks5: torSocks5.trim(),
      };
      if (accountDraft.trim()) {
        settingsPayload.account_key = accountDraft.trim();
      }
      await traySendAction("set_settings", settingsPayload);

      if (roomDraft.trim()) {
        await traySendAction("save_room_setup", {
          room_code: roomDraft.trim(),
        });
      }

      setAccountDraft("");
      setRoomDraft("");
      await onRefreshState();
      setNotice("General & privacy settings saved.");
    } catch (err) {
      setNotice(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveStorage = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setNotice("");
    try {
      await traySendAction("set_settings", {
        cache_dir: cacheDir.trim(),
        cache_max_gb: Number(cacheMaxGb) || 0,
        min_free_os_gb: Number(minFreeGb) || 4,
      });
      await onRefreshState();
      setNotice("Storage & cache limits saved.");
    } catch (err) {
      setNotice(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleClearCache = async () => {
    setBusy(true);
    setNotice("");
    try {
      await traySendAction("clear_cache");
      await onRefreshState();
      setNotice("Unused shard cache cleanup triggered.");
    } catch (err) {
      setNotice(String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="om-container">
      {notice && (
        <div className="om-banner is-accent">
          <span>{notice}</span>
        </div>
      )}

      <div className="om-settings-layout">
        <nav className="om-settings-nav" aria-label="Settings sections">
          {(
            [
              ["general", "General & Privacy", Shield],
              ["power", "Power & Idle", Sliders],
              ["storage", "Storage & Cache", HardDrive],
              ["updates", "Updates", Download],
            ] as const
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              type="button"
              className={`om-nav-item ${tab === id ? "is-active" : ""}`}
              onClick={() => setTab(id)}
            >
              <Icon size={16} />
              <span>{label}</span>
            </button>
          ))}
        </nav>

        <div>
          {tab === "general" && (
            <form className="om-card" onSubmit={(e) => void handleSaveGeneral(e)}>
              <div className="om-card-head">
                <div>
                  <h3 className="om-card-title">General &amp; Privacy</h3>
                  <p className="om-card-sub">
                    Anonymous 16-digit keys, private 6-word rooms, and Tor routing.
                  </p>
                </div>
                {state.is_onion_route && (
                  <span className="om-pill is-accent">Tor .onion active</span>
                )}
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>16-digit account key</strong>
                  <span className="om-mono">
                    {showAccount && revealedAccount
                      ? revealedAccount
                      : state.account_masked || "Not linked"}
                  </span>
                </div>
                <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                  <input
                    type="password"
                    className="om-input om-mono"
                    style={{ width: 200 }}
                    placeholder="Enter 16-digit key…"
                    value={accountDraft}
                    onChange={(e) => setAccountDraft(e.target.value)}
                    aria-label="16-digit account key"
                  />
                  <button
                    type="button"
                    className="om-btn om-btn-sm"
                    onClick={() =>
                      showAccount
                        ? setShowAccount(false)
                        : void revealSecretField("account_key")
                    }
                  >
                    {showAccount ? <EyeOff size={13} /> : <Eye size={13} />}
                    <span>{showAccount ? "Mask" : "Reveal"}</span>
                  </button>
                  <button
                    type="button"
                    className="om-btn om-btn-sm"
                    onClick={() => void copySecretField("account_key")}
                  >
                    {copiedField === "account_key" ? <Check size={13} /> : <Copy size={13} />}
                  </button>
                </div>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Private 6-word room code</strong>
                  <span className="om-mono">
                    {showRoom && revealedRoom
                      ? revealedRoom
                      : state.room_code_masked || "•••• ••••"}
                  </span>
                </div>
                <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                  <input
                    type="text"
                    className="om-input om-mono"
                    style={{ width: 200 }}
                    placeholder="Replace 6-word code…"
                    value={roomDraft}
                    onChange={(e) => setRoomDraft(e.target.value)}
                    aria-label="Private 6-word room code"
                  />
                  <button
                    type="button"
                    className="om-btn om-btn-sm"
                    onClick={() =>
                      showRoom ? setShowRoom(false) : void revealSecretField("room_code")
                    }
                  >
                    {showRoom ? <EyeOff size={13} /> : <Eye size={13} />}
                    <span>{showRoom ? "Mask" : "Reveal"}</span>
                  </button>
                  <button
                    type="button"
                    className="om-btn om-btn-sm"
                    onClick={async () => {
                      const res = await traySendAction<{ room_code?: string }>(
                        "generate_room_code",
                        { activate: true }
                      );
                      if (res?.room_code) {
                        setRevealedRoom(res.room_code);
                        setShowRoom(true);
                      }
                      await onRefreshState();
                    }}
                  >
                    <RefreshCw size={13} />
                    <span>New</span>
                  </button>
                  <button
                    type="button"
                    className="om-btn om-btn-sm"
                    onClick={() => void copySecretField("room_code")}
                  >
                    {copiedField === "room_code" ? <Check size={13} /> : <Copy size={13} />}
                  </button>
                </div>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Coordinator URL</strong>
                  <span>Default public or self-hosted coordinator endpoint</span>
                </div>
                <input
                  type="url"
                  className="om-input om-mono"
                  style={{ width: 270 }}
                  value={coordinatorUrl}
                  onChange={(e) => setCoordinatorUrl(e.target.value)}
                  aria-label="Coordinator URL"
                />
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Tor .onion SOCKS5 proxy</strong>
                  <span>Optional SOCKS5 endpoint (e.g. 127.0.0.1:9050)</span>
                </div>
                <input
                  type="text"
                  className="om-input om-mono"
                  style={{ width: 270 }}
                  placeholder="127.0.0.1:9050 (optional)"
                  value={torSocks5}
                  onChange={(e) => setTorSocks5(e.target.value)}
                  aria-label="Tor SOCKS5 proxy"
                />
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Launch at Windows sign-in</strong>
                  <span>Start OnionMint automatically in the background</span>
                </div>
                <button
                  type="button"
                  className={`om-btn om-btn-sm ${state.auto_start ? "om-btn-primary" : ""}`}
                  onClick={async () => {
                    await traySendAction("set_auto_start", { enabled: !state.auto_start });
                    await onRefreshState();
                  }}
                >
                  {state.auto_start ? "Enabled" : "Disabled"}
                </button>
              </div>

              <div style={{ display: "flex", justifyContent: "flex-end", marginTop: 14 }}>
                <button type="submit" className="om-btn om-btn-primary" disabled={busy}>
                  Save general settings
                </button>
              </div>
            </form>
          )}

          {tab === "power" && (
            <div className="om-card">
              <div className="om-card-head">
                <div>
                  <h3 className="om-card-title">Power &amp; Smart Idle</h3>
                  <p className="om-card-sub">
                    Control GPU power ceiling, idle threshold, and automatic game pause.
                  </p>
                </div>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Power mode</strong>
                  <span>Smart Idle pauses immediately when you use mouse or keyboard</span>
                </div>
                <select
                  className="om-select"
                  value={state.sharing_mode}
                  onChange={async (e) => {
                    await traySendAction("set_power_mode", {
                      mode: e.target.value as PowerMode,
                    });
                    await onRefreshState();
                  }}
                  aria-label="Power mode setting"
                >
                  <option value="smart_idle">Smart Idle</option>
                  <option value="always_eco">Always Eco</option>
                  <option value="always_turbo">Always Turbo</option>
                  <option value="custom_cap">Custom Cap</option>
                  <option value="paused">Paused</option>
                </select>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Custom GPU power cap ({powerCapDraft}%)</strong>
                  <span>Clamped between 10% and 100%</span>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 10, width: 250 }}>
                  <input
                    type="range"
                    min={10}
                    max={100}
                    step={5}
                    value={powerCapDraft}
                    className="om-range"
                    aria-label="Custom power cap"
                    onChange={(e) => setPowerCapDraft(Number(e.target.value))}
                    onMouseUp={async () => {
                      await traySendAction("set_power_cap", { cap_pct: powerCapDraft });
                      await onRefreshState();
                    }}
                    onKeyUp={async () => {
                      await traySendAction("set_power_cap", { cap_pct: powerCapDraft });
                      await onRefreshState();
                    }}
                  />
                  <span className="om-mono" style={{ minWidth: 42, textAlign: "right" }}>
                    {powerCapDraft}%
                  </span>
                </div>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Smart Idle threshold</strong>
                  <span>Wait duration of inactivity before ramping GPU sharing</span>
                </div>
                <div className="om-tabs-row">
                  {[
                    [15, "15s"],
                    [120, "2m"],
                    [300, "5m"],
                  ].map(([sec, label]) => (
                    <button
                      key={sec}
                      type="button"
                      className={`om-tab-btn ${
                        state.idle_threshold_sec === sec ? "is-active" : ""
                      }`}
                      onClick={async () => {
                        await traySendAction("set_idle_threshold", {
                          idle_threshold_sec: sec,
                        });
                        await onRefreshState();
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Pause during fullscreen games</strong>
                  <span>Automatically yields VRAM &amp; GPU clocks while gaming</span>
                </div>
                <button
                  type="button"
                  className={`om-btn om-btn-sm ${
                    state.auto_pause_for_games ? "om-btn-primary" : ""
                  }`}
                  onClick={async () => {
                    await traySendAction("set_auto_pause_games", {
                      enabled: !state.auto_pause_for_games,
                    });
                    await onRefreshState();
                  }}
                >
                  {state.auto_pause_for_games ? "Enabled" : "Disabled"}
                </button>
              </div>
            </div>
          )}

          {tab === "storage" && (
            <form className="om-card" onSubmit={(e) => void handleSaveStorage(e)}>
              <div className="om-card-head">
                <div>
                  <h3 className="om-card-title">Storage &amp; Cache</h3>
                  <p className="om-card-sub">
                    Currently using{" "}
                    <strong className="om-mono">
                      {(state.cache_used_gb || 0).toFixed(2)} GB
                    </strong>{" "}
                    for local model shards.
                  </p>
                </div>
                <button
                  type="button"
                  className="om-btn om-btn-sm om-btn-danger"
                  onClick={() => void handleClearCache()}
                  disabled={busy || state.cache_clearing}
                >
                  <Trash2 size={13} />
                  <span>
                    {state.cache_clearing ? "Clearing…" : "Clear unused cache"}
                  </span>
                </button>
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Shard cache folder</strong>
                  <span>Directory for downloaded Hugging Face GGUF shards</span>
                </div>
                <input
                  type="text"
                  className="om-input om-mono"
                  style={{ width: 290 }}
                  value={cacheDir}
                  onChange={(e) => setCacheDir(e.target.value)}
                  aria-label="Shard cache folder"
                />
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Max cache size (GB, 0 = auto)</strong>
                  <span>Automatic eviction ceiling for inactive shards</span>
                </div>
                <input
                  type="number"
                  min={0}
                  step={1}
                  className="om-input om-mono"
                  style={{ width: 120 }}
                  value={cacheMaxGb}
                  onChange={(e) => setCacheMaxGb(e.target.value)}
                  aria-label="Max cache size GB"
                />
              </div>

              <div className="om-settings-row">
                <div className="om-settings-label">
                  <strong>Keep free OS disk space (GB)</strong>
                  <span>Minimum free space reserved on your OS drive</span>
                </div>
                <input
                  type="number"
                  min={1}
                  step={1}
                  className="om-input om-mono"
                  style={{ width: 120 }}
                  value={minFreeGb}
                  onChange={(e) => setMinFreeGb(e.target.value)}
                  aria-label="Minimum free OS disk space GB"
                />
              </div>

              <div style={{ display: "flex", justifyContent: "flex-end", marginTop: 14 }}>
                <button type="submit" className="om-btn om-btn-primary" disabled={busy}>
                  Save storage limits
                </button>
              </div>
            </form>
          )}

          {tab === "updates" && (
            <div className="om-card">
              <div className="om-card-head">
                <div>
                  <h3 className="om-card-title">Application Updates</h3>
                  <p className="om-card-sub">
                    Installed version:{" "}
                    <strong className="om-mono">v{state.app_version || "0.7.0"}</strong>
                  </p>
                </div>
                <button
                  type="button"
                  className="om-btn om-btn-sm"
                  onClick={async () => {
                    await traySendAction("check_updates");
                    await onRefreshState();
                  }}
                  disabled={state.update_checking}
                >
                  <RefreshCw size={13} />
                  <span>
                    {state.update_checking ? "Checking…" : "Check for updates"}
                  </span>
                </button>
              </div>

              {state.update_error && (
                <div className="om-banner is-warn" style={{ marginBottom: 10 }}>
                  <span>{state.update_error}</span>
                </div>
              )}

              <div className="om-banner">
                <div>
                  <strong>
                    {state.update_available
                      ? `Update available: v${state.latest_version}`
                      : state.update_status || "No updates pending"}
                  </strong>
                  <div style={{ fontSize: 12, color: "var(--om-ink-muted)", marginTop: 2 }}>
                    {state.update_checking
                      ? "Contacting release feed…"
                      : "Updates verify SHA-256 hashes before applying."}
                  </div>
                </div>

                {state.update_available && (
                  <button
                    type="button"
                    className="om-btn om-btn-sm om-btn-primary"
                    onClick={async () => {
                      await traySendAction("install_update");
                      await onRefreshState();
                    }}
                  >
                    <Download size={13} />
                    <span>Install update</span>
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
