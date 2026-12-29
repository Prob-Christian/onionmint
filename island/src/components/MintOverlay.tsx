import React, { useEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";

export interface OverlayTarget {
  x: number;
  y: number;
  w: number;
  h: number;
  cx: number;
  cy: number;
}

export interface OverlayEvent {
  run_id?: string | null;
  active: boolean;
  mode: string; // "idle" | "act" | "guide" | "click" | "typing" | "permission"
  label?: string | null;
  target?: OverlayTarget | null;
  ripple?: boolean | null;
  screen_w?: number | null;
  screen_h?: number | null;
  island_bottom_y?: number | null;
}

interface RippleWave {
  id: number;
  cx: number;
  cy: number;
}

export const MintOverlay: React.FC = () => {
  const [state, setState] = useState<OverlayEvent>({
    active: false,
    mode: "idle",
  });
  const [ripples, setRipples] = useState<RippleWave[]>([]);
  const [anchorY, setAnchorY] = useState<number | null>(null);
  const rippleId = useRef(0);
  const guideTimer = useRef<number | null>(null);

  useEffect(() => {
    document.documentElement.classList.add("om-overlay-doc");
    document.body.classList.add("om-overlay-doc");

    let unlisten: (() => void) | null = null;
    let unlistenAnchor: (() => void) | null = null;
    listen<number>("island:overlay-anchor", (ev) => {
      if (typeof ev.payload === "number" && ev.payload > 24) {
        setAnchorY(ev.payload);
      }
    }).then((fn) => {
      unlistenAnchor = fn;
    });

    listen<OverlayEvent>("island:overlay", (ev) => {
      const payload = ev.payload;
      if (!payload) return;
      if (guideTimer.current !== null) {
        window.clearTimeout(guideTimer.current);
        guideTimer.current = null;
      }
      if (typeof payload.island_bottom_y === "number" && payload.island_bottom_y > 24) {
        setAnchorY(payload.island_bottom_y);
      }
      setState(payload);

      if (payload.active && payload.ripple && payload.target) {
        const id = ++rippleId.current;
        const cx = payload.target.cx;
        const cy = payload.target.cy;
        setRipples((prev) => [...prev.slice(-3), { id, cx, cy }]);
        window.setTimeout(() => {
          setRipples((prev) => prev.filter((r) => r.id !== id));
        }, 620);
      }

      if (payload.active && payload.mode === "guide") {
        guideTimer.current = window.setTimeout(() => {
          setState((cur) => (cur.mode === "guide" ? { active: false, mode: "idle" } : cur));
        }, 14000);
      }
    }).then((fn) => {
      unlisten = fn;
    });

    return () => {
      if (unlisten) unlisten();
      if (unlistenAnchor) unlistenAnchor();
      if (guideTimer.current !== null) window.clearTimeout(guideTimer.current);
      document.documentElement.classList.remove("om-overlay-doc");
      document.body.classList.remove("om-overlay-doc");
    };
  }, []);

  const vw = state.screen_w && state.screen_w > 100 ? state.screen_w : window.innerWidth || 1920;
  const vh = state.screen_h && state.screen_h > 100 ? state.screen_h : window.innerHeight || 1080;
  const isVisible = state.active && state.mode !== "idle";
  const isAmber = state.mode === "permission";
  const isGuide = state.mode === "guide";
  const target = state.target;

  // Origin seamlessly tucked behind the Dynamic Island pill (top-center normally, or bottom-center while auto-dodging!)
  const startX = vw / 2;
  const rawAnchorY = anchorY ?? state.island_bottom_y ?? 58;
  const startY = rawAnchorY > vh * 0.5
    ? Math.max(40, Math.min(vh - 24, rawAnchorY + 6))
    : Math.max(40, Math.min(280, rawAnchorY - 8));

  let arrowPath = "";
  let headPoints = "";
  let boxX = 0;
  let boxY = 0;
  let boxW = 0;
  let boxH = 0;
  let badgeX = 0;
  let badgeY = 0;

  if (target) {
    const pad = 6;
    boxW = Math.max(24, target.w + pad * 2);
    boxH = Math.max(22, target.h + pad * 2);
    boxX = Math.max(4, Math.min(vw - boxW - 4, target.x - pad));
    boxY = Math.max(4, Math.min(vh - boxH - 4, target.y - pad));

    const cx = target.cx;
    const cy = target.cy;

    // Pick clean entry point on perimeter of target spotlight box
    let endX = cx;
    let endY = boxY - 6;
    if (boxY < startY + 34) {
      endX = cx >= startX ? boxX - 8 : boxX + boxW + 8;
      endY = cy;
    }

    const dx = endX - startX;
    const dy = endY - startY;
    const dist = Math.hypot(dx, dy);

    if (dist > 36) {
      // Graceful cubic Bezier sweeping downward from the Island pill into the target
      const bow = Math.min(140, Math.max(38, Math.abs(dx) * 0.24));
      const c1x = startX + (dx >= 0 ? bow * 0.35 : -bow * 0.35);
      const c1y = startY + Math.max(54, dy * 0.42);
      const c2x = endX - dx * 0.16;
      const c2y = endY - Math.max(42, dy * 0.28);

      arrowPath = `M ${startX.toFixed(1)} ${startY.toFixed(1)} C ${c1x.toFixed(1)} ${c1y.toFixed(1)}, ${c2x.toFixed(1)} ${c2y.toFixed(1)}, ${endX.toFixed(1)} ${endY.toFixed(1)}`;

      // Tangent angle at t=1 is (end - c2)
      const angle = Math.atan2(endY - c2y, endX - c2x);
      const headLen = 14;
      const spread = 0.48;
      const lx = endX - headLen * Math.cos(angle - spread);
      const ly = endY - headLen * Math.sin(angle - spread);
      const rx = endX - headLen * Math.cos(angle + spread);
      const ry = endY - headLen * Math.sin(angle + spread);
      headPoints = `${endX.toFixed(1)},${endY.toFixed(1)} ${lx.toFixed(1)},${ly.toFixed(1)} ${rx.toFixed(1)},${ry.toFixed(1)}`;
    }

    badgeX = Math.max(16, Math.min(vw - 260, cx - 90));
    badgeY = boxY > 68 ? boxY - 36 : boxY + boxH + 10;
  }

  return (
    <div
      className={`om-overlay-root ${isVisible ? "is-visible" : ""} ${isAmber ? "is-amber" : ""} ${isGuide ? "is-guide" : ""}`}
    >
      {/* 1. Ambient breathing screen-edge glow while OnionMint @Computer is active */}
      <div className="om-edge-aura" />

      {/* 2. Top status chip if active without a specific target box */}
      {isVisible && !target && state.label && (
        <div className="om-overlay-banner" style={{ top: `${Math.max(54, startY + 6)}px` }}>
          <span className="om-overlay-dot" />
          <span>{state.label}</span>
        </div>
      )}

      {/* 3. SVG curved mint guide arrow + target spotlight + click ripples */}
      <svg className="om-overlay-svg" viewBox={`0 0 ${vw} ${vh}`} preserveAspectRatio="none">
        <defs>
          <linearGradient id="omMintGrad" x1="0%" y1="0%" x2="0%" y2="100%">
            <stop offset="0%" stopColor={isAmber ? "#fde68a" : "#a7f3d0"} stopOpacity="0.92" />
            <stop offset="55%" stopColor={isAmber ? "#f59e0b" : "#34d399"} stopOpacity="0.98" />
            <stop offset="100%" stopColor={isAmber ? "#fbbf24" : "#4ade80"} stopOpacity="1" />
          </linearGradient>
          <filter id="omMintGlow" x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation="5.5" result="blur" />
            <feMerge>
              <feMergeNode in="blur" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {isVisible && target && arrowPath && (
          <g className="om-arrow-group">
            {/* Soft outer bloom */}
            <path
              d={arrowPath}
              fill="none"
              stroke={isAmber ? "rgba(245, 158, 11, 0.42)" : "rgba(52, 211, 153, 0.42)"}
              strokeWidth="10"
              strokeLinecap="round"
              filter="url(#omMintGlow)"
            />
            {/* Solid crisp gradient shaft */}
            <path
              d={arrowPath}
              fill="none"
              stroke="url(#omMintGrad)"
              strokeWidth="3.2"
              strokeLinecap="round"
            />
            {/* Animated traveling light pulse */}
            <path
              className="om-arrow-flow"
              d={arrowPath}
              fill="none"
              stroke="#ecfdf5"
              strokeWidth="2.4"
              strokeLinecap="round"
              strokeDasharray="14 26"
            />
            {/* Arrowhead */}
            <polygon
              points={headPoints}
              fill={isAmber ? "#fbbf24" : "#4ade80"}
              filter="url(#omMintGlow)"
            />
          </g>
        )}

        {isVisible && target && (
          <g className="om-spotlight-group">
            <rect
              className="om-spotlight-outer"
              x={boxX - 3}
              y={boxY - 3}
              width={boxW + 6}
              height={boxH + 6}
              rx="12"
              fill="none"
              stroke={isAmber ? "rgba(245, 158, 11, 0.45)" : "rgba(52, 211, 153, 0.48)"}
              strokeWidth="4"
              filter="url(#omMintGlow)"
            />
            <rect
              className="om-spotlight-inner"
              x={boxX}
              y={boxY}
              width={boxW}
              height={boxH}
              rx="10"
              fill={isAmber ? "rgba(245, 158, 11, 0.08)" : "rgba(52, 211, 153, 0.11)"}
              stroke={isAmber ? "#fbbf24" : "#4ade80"}
              strokeWidth="2.2"
            />
          </g>
        )}
      </svg>

      {/* 4. Floating callout badge next to target control */}
      {isVisible && target && state.label && (
        <div
          className="om-target-badge"
          style={{ left: `${badgeX}px`, top: `${badgeY}px` }}
        >
          <span className="om-overlay-dot" />
          <span>{state.label}</span>
        </div>
      )}

      {/* 5. Expanding double mint click-ripples */}
      {ripples.map((r) => (
        <div
          key={r.id}
          className="om-click-ripple"
          style={{ left: `${r.cx}px`, top: `${r.cy}px` }}
        >
          <span className="om-ripple-ring r1" />
          <span className="om-ripple-ring r2" />
        </div>
      ))}
    </div>
  );
};
