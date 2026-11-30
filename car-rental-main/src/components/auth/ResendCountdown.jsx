import React, { useEffect } from "react";

/**
 * ResendCountdown — Live countdown timer + Resend OTP trigger button.
 */
export default function ResendCountdown({ secondsLeft, setSecondsLeft, onResend, busy = false, isFr = true }) {
  useEffect(() => {
    if (secondsLeft <= 0) return undefined;
    const timer = setInterval(() => {
      setSecondsLeft((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => clearInterval(timer);
  }, [secondsLeft, setSecondsLeft]);

  return (
    <div className="auth3m-resend-row">
      <span>
        {secondsLeft > 0
          ? isFr
            ? `Nouveau code disponible dans ${secondsLeft}s`
            : `Resend available in ${secondsLeft}s`
          : isFr
            ? "Vous n'avez pas reçu le code ?"
            : "Didn't receive the code?"}
      </span>
      <button
        type="button"
        className="auth3m-link-btn"
        disabled={secondsLeft > 0 || busy}
        onClick={onResend}
      >
        {busy
          ? isFr ? "Envoi..." : "Sending..."
          : isFr ? "Renvoyer le code" : "Resend OTP"}
      </button>
    </div>
  );
}
