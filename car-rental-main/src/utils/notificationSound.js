// Audible notification sound manager with automatic AudioContext unlock on first user gesture
let sharedAudioCtx = null;
let listenersAttached = false;

function getAudioContext() {
  if (typeof window === "undefined") return null;
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return null;
  if (!sharedAudioCtx || sharedAudioCtx.state === "closed") {
    sharedAudioCtx = new Ctx();
  }
  return sharedAudioCtx;
}

export function unlockNotificationAudio() {
  try {
    const ctx = getAudioContext();
    if (!ctx) return;
    if (ctx.state === "suspended") {
      ctx.resume().catch(() => {});
    }
  } catch (_) {}
}

export function initNotificationAudioUnlock() {
  if (listenersAttached || typeof window === "undefined") return;
  listenersAttached = true;
  const unlock = () => {
    unlockNotificationAudio();
  };
  ["pointerdown", "keydown", "touchstart", "click"].forEach((evt) => {
    window.addEventListener(evt, unlock, { passive: true });
  });
}

/**
 * Play an audible, pleasant chime respecting client notification preferences.
 * Pass { force: true } for the "Test sound" button.
 */
export function playNotificationChime({ force = false, client = null } = {}) {
  try {
    if (!force && client && client.notifications) {
      if (client.notifications.chatMessages === false || client.notifications.soundEnabled === false) {
        return false;
      }
    }
    const ctx = getAudioContext();
    if (!ctx) return false;
    if (ctx.state === "suspended") {
      ctx.resume().catch(() => {});
    }
    const now = ctx.currentTime;
    const playTone = (freq, startOffset, duration, peakGain = 0.32) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "triangle";
      osc.frequency.setValueAtTime(freq, now + startOffset);
      gain.gain.setValueAtTime(0.001, now + startOffset);
      gain.gain.exponentialRampToValueAtTime(peakGain, now + startOffset + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + startOffset + duration);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + startOffset);
      osc.stop(now + startOffset + duration + 0.02);
    };
    // Crisp 3-note ascending bell chime (E5 -> A5 -> C#6)
    playTone(659.25, 0, 0.22, 0.32);
    playTone(880.0, 0.13, 0.26, 0.34);
    playTone(1108.73, 0.27, 0.36, 0.28);
    return true;
  } catch (_) {
    return false;
  }
}
