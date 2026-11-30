import React from "react";

export default function AuthErrorMessage({ message }) {
  if (!message) return null;
  return (
    <div className="auth3m-alert auth3m-alert--error" role="alert">
      <i className="fa-solid fa-circle-exclamation" aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}
