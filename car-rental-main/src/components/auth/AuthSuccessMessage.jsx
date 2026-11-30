import React from "react";

export default function AuthSuccessMessage({ message }) {
  if (!message) return null;
  return (
    <div className="auth3m-alert auth3m-alert--success" role="status">
      <i className="fa-solid fa-circle-check" aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}
