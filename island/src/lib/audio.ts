// Crisp synthesized WebAudio UI chimes (100% local, zero external audio assets)

let audioCtx: AudioContext | null = null;

function getCtx(): AudioContext | null {
  if (typeof window === "undefined") return null;
  if (!audioCtx) {
    const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!Ctx) return null;
    audioCtx = new Ctx();
  }
  if (audioCtx.state === "suspended") {
    audioCtx.resume().catch(() => {});
  }
  return audioCtx;
}

function playTone(
  freq: number,
  durationSec: number,
  type: OscillatorType = "sine",
  gainPeak = 0.06,
  delaySec = 0,
  endFreq?: number
) {
  const ctx = getCtx();
  if (!ctx) return;
  const now = ctx.currentTime + delaySec;
  const osc = ctx.createOscillator();
  const gain = ctx.createGain();
  osc.type = type;
  osc.frequency.setValueAtTime(freq, now);
  if (endFreq !== undefined) {
    osc.frequency.exponentialRampToValueAtTime(Math.max(40, endFreq), now + durationSec);
  }
  gain.gain.setValueAtTime(0.0001, now);
  gain.gain.exponentialRampToValueAtTime(gainPeak, now + 0.015);
  gain.gain.exponentialRampToValueAtTime(0.0001, now + durationSec);
  osc.connect(gain);
  gain.connect(ctx.destination);
  osc.start(now);
  osc.stop(now + durationSec + 0.02);
}

export const IslandAudio = {
  enabled: true,

  expand() {
    if (!this.enabled) return;
    playTone(420, 0.09, "sine", 0.045, 0, 620);
  },

  collapse() {
    if (!this.enabled) return;
    playTone(540, 0.08, "sine", 0.035, 0, 360);
  },

  drop() {
    if (!this.enabled) return;
    playTone(520, 0.1, "triangle", 0.055, 0, 780);
    playTone(780, 0.12, "sine", 0.045, 0.07);
  },

  permission() {
    if (!this.enabled) return;
    playTone(587.33, 0.13, "sine", 0.065, 0);
    playTone(440, 0.18, "sine", 0.06, 0.11);
  },

  success() {
    if (!this.enabled) return;
    playTone(523.25, 0.11, "sine", 0.055, 0);
    playTone(659.25, 0.12, "sine", 0.055, 0.08);
    playTone(783.99, 0.2, "sine", 0.06, 0.16);
  },

  poke() {
    if (!this.enabled) return;
    playTone(300, 0.09, "triangle", 0.065, 0, 480);
  },

  dizzy() {
    if (!this.enabled) return;
    playTone(620, 0.14, "sine", 0.06, 0, 290);
    playTone(460, 0.16, "sine", 0.055, 0.12, 220);
  },
};
