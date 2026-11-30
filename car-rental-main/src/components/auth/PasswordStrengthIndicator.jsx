import React from "react";

export function evaluatePasswordStrength(password = "") {
  const pw = String(password || "");
  const rules = {
    minLen: pw.length >= 8,
    hasLetter: /[A-Za-z]/.test(pw),
    hasNumber: /\d/.test(pw),
    hasSpecialOrCase: (/[^A-Za-z0-9]/.test(pw) || (/[a-z]/.test(pw) && /[A-Z]/.test(pw))),
  };
  const score = Object.values(rules).filter(Boolean).length;
  return { score, rules };
}

/**
 * PasswordStrengthIndicator — Real-time password strength bar & FR/EN rule checklist.
 */
export default function PasswordStrengthIndicator({ password = "", isFr = true }) {
  if (!password) return null;
  const { score, rules } = evaluatePasswordStrength(password);

  const colors = ["#ef4444", "#f59e0b", "#3b82f6", "#10b981"];
  const labels = isFr
    ? ["Très faible", "Faible", "Moyen", "Fort"]
    : ["Very weak", "Weak", "Good", "Strong"];
  const activeColor = colors[Math.max(0, score - 1)] || "#ef4444";
  const label = labels[Math.max(0, score - 1)] || labels[0];

  return (
    <div className="auth3m-strength" aria-live="polite">
      <div className="auth3m-strength-bars" aria-hidden="true">
        {[1, 2, 3, 4].map((step) => (
          <div
            key={step}
            className="auth3m-strength-bar"
            style={{ backgroundColor: score >= step ? activeColor : "#e4e7ec" }}
          />
        ))}
      </div>
      <div className="auth3m-strength-meta">
        <span>{isFr ? "Sécurité du mot de passe" : "Password strength"}</span>
        <strong style={{ color: activeColor }}>{label}</strong>
      </div>
      <ul className="auth3m-strength-rules">
        <li className={rules.minLen ? "is-met" : ""}>
          <i className={rules.minLen ? "fa-solid fa-check" : "fa-regular fa-circle"} aria-hidden="true" />
          {isFr ? "8 caractères minimum" : "At least 8 characters"}
        </li>
        <li className={rules.hasLetter ? "is-met" : ""}>
          <i className={rules.hasLetter ? "fa-solid fa-check" : "fa-regular fa-circle"} aria-hidden="true" />
          {isFr ? "Au moins une lettre" : "At least one letter"}
        </li>
        <li className={rules.hasNumber ? "is-met" : ""}>
          <i className={rules.hasNumber ? "fa-solid fa-check" : "fa-regular fa-circle"} aria-hidden="true" />
          {isFr ? "Au moins un chiffre" : "At least one number"}
        </li>
        <li className={rules.hasSpecialOrCase ? "is-met" : ""}>
          <i className={rules.hasSpecialOrCase ? "fa-solid fa-check" : "fa-regular fa-circle"} aria-hidden="true" />
          {isFr ? "Majuscule ou symbole" : "Uppercase or symbol"}
        </li>
      </ul>
    </div>
  );
}
