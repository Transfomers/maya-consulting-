import React from "react";

export default function AuthLoadingState({ label = "Chargement...", dark = false }) {
  return (
    <span className="auth3m-loading" role="status" aria-live="polite">
      <span className={`auth3m-spinner${dark ? " auth3m-spinner--dark" : ""}`} aria-hidden="true" />
      <span>{label}</span>
    </span>
  );
}
