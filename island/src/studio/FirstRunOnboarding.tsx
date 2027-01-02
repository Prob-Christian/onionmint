import React, { useEffect, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  Check,
  Copy,
  Eye,
  EyeOff,
  Laptop,
  Monitor,
  RefreshCw,
  Shield,
  Usb,
  Wifi,
} from "lucide-react";
import { PixelOnionIcon } from "./Sidebar";
import { traySendAction, TrayState } from "./types";

interface FirstRunOnboardingProps {
  state: TrayState;
  initialStep?: 1 | 2;
  onRefreshState: () => Promise<void>;
  onDone: () => void;
}

type PlatformTab = "windows" | "unix" | "usb";

export const FirstRunOnboarding: React.FC<FirstRunOnboardingProps> = ({
  state,
  initialStep = 1,
  onRefreshState,
  onDone,
}) => {
  const [step, setStep] = useState<1 | 2>(initialStep);
  const [platformTab, setPlatformTab] = useState<PlatformTab>("windows");
  const [showJoinRow, setShowJoinRow] = useState(false);
  const [joinCode, setJoinCode] = useState("");
  const [revealedRoomCode, setRevealedRoomCode] = useState("");
  const [showRoomCode, setShowRoomCode] = useState(false);
  const [earnOptIn, setEarnOptIn] = useState(false);
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState("");
  const [copied, setCopied] = useState<"code" | "cmd" | null>(null);

  useEffect(() => {
    setStep(initialStep);
  }, [initialStep]);

  const ensureRoomCode = async (forceNew = false, reveal = forceNew): Promise<string> => {
    if (!forceNew && revealedRoomCode) return revealedRoomCode;
    if (!forceNew && state.room_configured) {
      const res = await traySendAction<{ ok?: boolean; value?: string }>("reveal_secret", {
        field: "room_code",
      });
      if (res?.value) {
        setRevealedRoomCode(res.value);
        return res.value;
      }
    }
    const gen = await traySendAction<{ ok?: boolean; room_code?: string }>(
      "generate_room_code",
      { activate: true }
    );
    if (gen?.room_code) {
      setRevealedRoomCode(gen.room_code);
      if (reveal) setShowRoomCode(true);
      await onRefreshState();
      return gen.room_code;
    }
    return "";
  };

  const handleOpenStep2 = async () => {
    setBusy(true);
    setStatusMsg("");
    try {
      await ensureRoomCode(false, false);
      setShowRoomCode(false);
      setStep(2);
    } catch (err) {
      setStatusMsg(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSingleDeviceComplete = async () => {
    setBusy(true);
    setStatusMsg("");
    try {
      await traySendAction("complete_onboarding", {
        onboarding_mode: earnOptIn ? "autopilot_earn" : "local_proxy",
        pool_mode: earnOptIn ? "public" : "room",
        start_sharing: true,
      });
      await onRefreshState();
      onDone();
    } catch (err) {
      setStatusMsg(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleJoinExistingRoom = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = joinCode.trim();
    if (!cleaned) {
      setStatusMsg("Enter your 6-word room code to join.");
      return;
    }
    setBusy(true);
    setStatusMsg("");
    try {
      await traySendAction("complete_onboarding", {
        onboarding_mode: "private_room",
        pool_mode: "room",
        room_code: cleaned,
        start_sharing: true,
      });
      await onRefreshState();
      onDone();
    } catch (err) {
      setStatusMsg(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleGenerateNewCode = async () => {
    setBusy(true);
    setStatusMsg("");
    try {
      await ensureRoomCode(true, true);
    } catch (err) {
      setStatusMsg(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRevealToggle = async () => {
    if (showRoomCode) {
      setShowRoomCode(false);
      return;
    }
    setBusy(true);
    try {
      await ensureRoomCode(false, false);
      setShowRoomCode(true);
    } catch (err) {
      setStatusMsg(String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCopy = async (kind: "code" | "cmd") => {
    try {
      const code = await ensureRoomCode(false, false);
      const text =
        kind === "code"
          ? code
          : `curl -fsSL https://onionmint.com/api/scripts/install.sh | bash -s -- --room-code "${code}"`;
      await navigator.clipboard.writeText(text);
      setCopied(kind);
      window.setTimeout(() => setCopied(null), 1800);
    } catch {
      setStatusMsg("Unable to copy to clipboard.");
    }
  };

  const handleFinishStep2 = async () => {
    setBusy(true);
    setStatusMsg("");
    try {
      const code = revealedRoomCode || undefined;
      await traySendAction("complete_onboarding", {
        onboarding_mode: "private_room",
        pool_mode: "room",
        room_code: code,
        start_sharing: true,
      });
      await onRefreshState();
      onDone();
    } catch (err) {
      setStatusMsg(String(err));
    } finally {
      setBusy(false);
    }
  };

  const connectedPeers = state.lan_peers || [];
  const unixCommand = `curl -fsSL https://onionmint.com/api/scripts/install.sh | bash -s -- --room-code "${
    showRoomCode && revealedRoomCode ? revealedRoomCode : "<6-word-room-code>"
  }"`;

  return (
    <div className="om-onboard-wrap">
      <div className="om-onboard-hero">
        <PixelOnionIcon size={40} />
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <h2 style={{ margin: 0, fontSize: 18, fontWeight: 700 }}>
              {step === 1
                ? "Welcome to OnionMint Studio"
                : "Pair devices in your private room"}
            </h2>
            <span className="om-pill is-accent">Step {step} of 2</span>
          </div>
          <p className="om-card-sub" style={{ marginTop: 4 }}>
            Zero email required. Private 6-word room codes &amp; fail-closed local file
            protection keep your hardware and data under your control.
          </p>
        </div>
      </div>

      {statusMsg && (
        <div className="om-banner is-warn" role="alert">
          <span>{statusMsg}</span>
        </div>
      )}

      {step === 1 ? (
        <>
          <div className="om-choice-grid">
            <div className="om-choice-card is-featured">
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <span className="om-pill is-accent">Recommended</span>
                <Wifi size={18} style={{ color: "var(--om-accent-text)" }} />
              </div>
              <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700 }}>
                Connect multiple devices
              </h3>
              <p className="om-card-sub">
                Pool VRAM across your Windows PC, Mac, Linux box, or a spare PC booted
                from OnionMint OS USB using a private 6-word room code.
              </p>
              <div style={{ marginTop: "auto", paddingTop: 8 }}>
                <button
                  type="button"
                  className="om-btn om-btn-primary"
                  style={{ width: "100%" }}
                  onClick={() => void handleOpenStep2()}
                  disabled={busy}
                >
                  <span>Set up private room</span>
                  <ArrowRight size={15} />
                </button>
              </div>
            </div>

            <div className="om-choice-card">
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <span className="om-pill">Single node</span>
                <Monitor size={18} style={{ color: "var(--om-ink-muted)" }} />
              </div>
              <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700 }}>
                Just this device (1 PC)
              </h3>
              <p className="om-card-sub">
                Run local OpenAI-compatible inference and chat directly on this machine
                ({state.gpu_name || "local GPU"}).
              </p>
              <label
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  fontSize: 12.5,
                  color: "var(--om-ink-muted)",
                  cursor: "pointer",
                  marginTop: 4,
                }}
              >
                <input
                  type="checkbox"
                  checked={earnOptIn}
                  onChange={(e) => setEarnOptIn(e.target.checked)}
                />
                <span>Also share idle GPU in Autopilot Public Pool to earn credits</span>
              </label>
              <div style={{ marginTop: "auto", paddingTop: 8 }}>
                <button
                  type="button"
                  className="om-btn"
                  style={{ width: "100%" }}
                  onClick={() => void handleSingleDeviceComplete()}
                  disabled={busy}
                >
                  <span>{earnOptIn ? "Start Autopilot & Earn" : "Use Local Proxy"}</span>
                  <ArrowRight size={15} />
                </button>
              </div>
            </div>
          </div>

          <div className="om-card">
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 12,
                flexWrap: "wrap",
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <Shield size={16} style={{ color: "var(--om-accent-text)" }} />
                <span style={{ fontWeight: 600 }}>
                  Already have a 6-word room code?
                </span>
              </div>
              <button
                type="button"
                className="om-btn om-btn-sm"
                onClick={() => setShowJoinRow((v) => !v)}
              >
                <span>Enter code</span>
                <ArrowRight size={13} />
              </button>
            </div>

            {showJoinRow && (
              <form
                onSubmit={(e) => void handleJoinExistingRoom(e)}
                style={{
                  display: "flex",
                  gap: 8,
                  marginTop: 12,
                  flexWrap: "wrap",
                }}
              >
                <input
                  type="text"
                  className="om-input om-mono"
                  style={{ flex: 1, minWidth: 220 }}
                  placeholder="e.g. amber cedar mint harbor quartz flint"
                  value={joinCode}
                  onChange={(e) => setJoinCode(e.target.value)}
                  aria-label="6-word room code"
                />
                <button
                  type="submit"
                  className="om-btn om-btn-primary"
                  disabled={busy}
                >
                  Join room &amp; start
                </button>
              </form>
            )}
          </div>
        </>
      ) : (
        <>
          <div className="om-card">
            <div className="om-card-head">
              <div>
                <h3 className="om-card-title">Your private 6-word room code</h3>
                <p className="om-card-sub">
                  Masked by default on screen. Reveal or copy to pair Device #2.
                </p>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <button
                  type="button"
                  className="om-btn om-btn-sm"
                  onClick={() => void handleRevealToggle()}
                  disabled={busy}
                >
                  {showRoomCode ? <EyeOff size={14} /> : <Eye size={14} />}
                  <span>{showRoomCode ? "Hide" : "Reveal"}</span>
                </button>
                <button
                  type="button"
                  className="om-btn om-btn-sm"
                  onClick={() => void handleGenerateNewCode()}
                  disabled={busy}
                >
                  <RefreshCw size={14} />
                  <span>New</span>
                </button>
                <button
                  type="button"
                  className="om-btn om-btn-sm om-btn-primary"
                  onClick={() => void handleCopy("code")}
                  disabled={busy}
                >
                  {copied === "code" ? <Check size={14} /> : <Copy size={14} />}
                  <span>{copied === "code" ? "Copied" : "Copy"}</span>
                </button>
              </div>
            </div>

            <div className="om-room-code-box">
              <span className="om-room-code-text">
                {showRoomCode && revealedRoomCode
                  ? revealedRoomCode
                  : state.room_code_masked || "•••• ••••"}
              </span>
              <span
                className={`om-pill ${
                  connectedPeers.length > 0 ? "is-accent" : "is-warn"
                }`}
              >
                <span
                  className={`om-status-dot ${
                    connectedPeers.length > 0 ? "is-live" : "is-warn"
                  }`}
                />
                {connectedPeers.length > 0
                  ? `Connected (${connectedPeers.length} peer${
                      connectedPeers.length === 1 ? "" : "s"
                    })`
                  : "Waiting for Device #2…"}
              </span>
            </div>
          </div>

          <div className="om-card">
            <div className="om-card-head">
              <h3 className="om-card-title">Add your next device</h3>
              <div className="om-tabs-row" role="tablist" aria-label="Device setup platforms">
                <button
                  type="button"
                  role="tab"
                  aria-selected={platformTab === "windows"}
                  className={`om-tab-btn ${platformTab === "windows" ? "is-active" : ""}`}
                  onClick={() => setPlatformTab("windows")}
                >
                  Windows PC
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={platformTab === "unix"}
                  className={`om-tab-btn ${platformTab === "unix" ? "is-active" : ""}`}
                  onClick={() => setPlatformTab("unix")}
                >
                  Mac / Linux
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={platformTab === "usb"}
                  className={`om-tab-btn ${platformTab === "usb" ? "is-active" : ""}`}
                  onClick={() => setPlatformTab("usb")}
                >
                  Old PC (OnionMint OS USB)
                </button>
              </div>
            </div>

            {platformTab === "windows" && (
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <Monitor size={16} style={{ color: "var(--om-accent-text)" }} />
                  <strong>Windows 10 / 11 PC</strong>
                </div>
                <p className="om-card-sub">
                  Install OnionMint on your second Windows PC, open{" "}
                  <strong>Setup guide → Enter code</strong>, and paste your 6-word room
                  code. Both GPUs appear automatically in Direct LAN / Private Room.
                </p>
              </div>
            )}

            {platformTab === "unix" && (
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 8,
                    flexWrap: "wrap",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <Laptop size={16} style={{ color: "var(--om-accent-text)" }} />
                    <strong>macOS (Apple Silicon) or Linux</strong>
                  </div>
                  <button
                    type="button"
                    className="om-btn om-btn-sm"
                    onClick={() => void handleCopy("cmd")}
                  >
                    {copied === "cmd" ? <Check size={13} /> : <Copy size={13} />}
                    <span>{copied === "cmd" ? "Copied command" : "Copy command"}</span>
                  </button>
                </div>
                <pre className="om-code-block">{unixCommand}</pre>
              </div>
            )}

            {platformTab === "usb" && (
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <Usb size={16} style={{ color: "var(--om-accent-text)" }} />
                  <strong>Repurpose an older PC with OnionMint OS USB</strong>
                </div>
                <p className="om-card-sub">
                  Flash the lightweight bootable image from{" "}
                  <span className="om-mono">https://onionmint.com/os</span> onto a USB
                  drive, boot the spare PC from USB, and enter your 6-word room code at
                  the prompt to join your private GPU pool without touching its disk.
                </p>
              </div>
            )}
          </div>

          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              flexWrap: "wrap",
            }}
          >
            <button
              type="button"
              className="om-btn"
              onClick={() => setStep(1)}
              disabled={busy}
            >
              <ArrowLeft size={14} />
              <span>Back</span>
            </button>

            <button
              type="button"
              className="om-btn om-btn-primary"
              onClick={() => void handleFinishStep2()}
              disabled={busy}
            >
              <Check size={15} />
              <span>Save &amp; Start Sharing</span>
            </button>
          </div>
        </>
      )}
    </div>
  );
};
