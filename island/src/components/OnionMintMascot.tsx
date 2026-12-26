import React from "react";

export type MascotMood =
  | "idle"
  | "happy"
  | "thinking"
  | "working"
  | "permission"
  | "done"
  | "dizzy"
  | "dropzone";

interface OnionMintMascotProps {
  mood: MascotMood;
  size?: number;
  waving?: boolean;
  squish?: boolean;
  onClick?: (e: React.MouseEvent) => void;
  showBadge?: boolean;
}

export const OnionMintMascot: React.FC<OnionMintMascotProps> = ({
  mood,
  size = 54,
  waving = false,
  squish = false,
  onClick,
  showBadge = true,
}) => {
  const isMini = size <= 28;
  const bodyClass = [
    "om-mascot-wrap",
    `mood-${mood}`,
    waving ? "is-waving" : "",
    squish ? "is-squish" : "",
    isMini ? "is-mini" : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div
      className={bodyClass}
      style={{ width: size, height: size }}
      onClick={onClick}
      title={onClick ? "OnionMint Mascot (poke 3x for a surprise!)" : "OnionMint"}
    >
      <svg
        viewBox="0 0 88 80"
        width={size}
        height={size}
        className="om-mascot-svg"
        aria-label="OnionMint Mascot"
      >
        <defs>
          <linearGradient id="omBodyGrad" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stopColor="#f8fffe" />
            <stop offset="72%" stopColor="#e8fff5" />
            <stop offset="100%" stopColor="#ccfbe6" />
          </linearGradient>
          <linearGradient id="omLeafGrad" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stopColor="#4ade80" />
            <stop offset="100%" stopColor="#10b981" />
          </linearGradient>
          <filter id="omMintGlow" x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation="3.4" result="blur" />
            <feMerge>
              <feMergeNode in="blur" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* Subtle Mint Halo */}
        <rect
          x="16"
          y="18"
          width="56"
          height="46"
          rx="18"
          fill="rgba(52, 211, 153, 0.24)"
          filter="url(#omMintGlow)"
        />

        {/* Cute Mint Sprout Accent on top */}
        <g className="om-sprout">
          <path
            d="M44 19 C44 12, 37 8, 32 10 C34 15, 39 18, 44 19 Z"
            fill="url(#omLeafGrad)"
          />
          <path
            d="M44 19 C44 11, 52 7, 57 10 C55 15, 49 18, 44 19 Z"
            fill="#34d399"
          />
        </g>

        {/* Left & Right Waving Hand Blobs */}
        {!isMini && (waving || mood === "idle" || mood === "happy" || mood === "dropzone") && (
          <>
            <ellipse
              cx="10"
              cy="44"
              rx="5.2"
              ry="4.2"
              fill="#ecfff7"
              className="om-hand om-hand-left"
            />
            <ellipse
              cx="78"
              cy="40"
              rx="5.8"
              ry="4.4"
              fill="#ecfff7"
              className="om-hand om-hand-right"
            />
          </>
        )}

        {/* Main Rounded-Square Body */}
        <rect
          x="17"
          y="19"
          width="54"
          height="44"
          rx="17"
          fill="url(#omBodyGrad)"
          stroke="rgba(52, 211, 153, 0.65)"
          strokeWidth="1.6"
        />

        {/* Subtle inner specular highlight */}
        <rect
          x="23"
          y="23"
          width="24"
          height="5"
          rx="2.5"
          fill="rgba(255, 255, 255, 0.8)"
        />

        {/* Facial Expressions */}
        {mood === "happy" || mood === "done" || mood === "dropzone" ? (
          <g stroke="#0e1714" strokeWidth="3.3" strokeLinecap="round" fill="none">
            <path d="M30 43 Q35 35 40 43" />
            <path d="M48 43 Q53 35 58 43" />
          </g>
        ) : mood === "dizzy" ? (
          <g stroke="#0e1714" strokeWidth="2.5" strokeLinecap="round" fill="none" className="om-dizzy-eyes">
            {/* Left spiral @ */}
            <path d="M35 41 m-5,0 a5,5 0 1,0 10,0 a4,4 0 1,0 -8,0 a2.5,2.5 0 1,0 5,0" />
            {/* Right spiral @ */}
            <path d="M53 41 m-5,0 a5,5 0 1,0 10,0 a4,4 0 1,0 -8,0 a2.5,2.5 0 1,0 5,0" />
          </g>
        ) : mood === "permission" ? (
          <g fill="#0e1714">
            <circle cx="35" cy="41" r="4.1" />
            <circle cx="53" cy="41" r="4.1" />
            <circle cx="36.2" cy="39.5" r="1.2" fill="#ffffff" />
            <circle cx="54.2" cy="39.5" r="1.2" fill="#ffffff" />
          </g>
        ) : (
          <g fill="#0e1714" className="om-eyes-blink">
            <rect x="32.5" y="34.5" width="5.2" height="12.5" rx="2.6" />
            <rect x="50.3" y="34.5" width="5.2" height="12.5" rx="2.6" />
          </g>
        )}

        {/* Rosy Mint Cheeks when Happy/Done */}
        {(mood === "happy" || mood === "done" || mood === "dropzone") && !isMini && (
          <g fill="rgba(52, 211, 153, 0.35)">
            <ellipse cx="26" cy="47" rx="4" ry="2.3" />
            <ellipse cx="62" cy="47" rx="4" ry="2.3" />
          </g>
        )}

        {/* Status Corner Badges (Matching Coucou Video) */}
        {showBadge && mood === "working" && (
          <circle
            cx="68"
            cy="22"
            r={isMini ? "7" : "6.5"}
            fill="#22c55e"
            stroke="#0b0f14"
            strokeWidth="2.4"
            className="om-pulse-dot"
          />
        )}

        {showBadge && mood === "permission" && (
          <g transform="translate(56, 10)">
            <path
              d="M11 2 L21 19 Q22 21 19.5 21 L2.5 21 Q0 21 1 19 Z"
              fill="#f59e0b"
              stroke="#0b0f14"
              strokeWidth="1.8"
            />
            <rect x="9.9" y="8" width="2.2" height="6.2" rx="1" fill="#0b0f14" />
            <circle cx="11" cy="17" r="1.3" fill="#0b0f14" />
          </g>
        )}

        {showBadge && mood === "done" && (
          <g transform="translate(57, 11)">
            <circle cx="10" cy="10" r="9.5" fill="#22c55e" stroke="#0b0f14" strokeWidth="2" />
            <path
              d="M6 10.3 L8.8 13 L14.5 7.3"
              stroke="#08110c"
              strokeWidth="2.4"
              strokeLinecap="round"
              strokeLinejoin="round"
              fill="none"
            />
          </g>
        )}

        {showBadge && mood === "thinking" && !isMini && (
          <g transform="translate(51, 8)">
            <rect x="0" y="0" width="26" height="16" rx="8" fill="#18222c" stroke="#34d399" strokeWidth="1.3" />
            <circle cx="7.5" cy="8" r="1.9" fill="#4ade80" className="om-dot-1" />
            <circle cx="13" cy="8" r="1.9" fill="#4ade80" className="om-dot-2" />
            <circle cx="18.5" cy="8" r="1.9" fill="#4ade80" className="om-dot-3" />
          </g>
        )}
      </svg>
    </div>
  );
};
