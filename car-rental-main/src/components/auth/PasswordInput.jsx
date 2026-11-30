import React, { useState } from "react";

/**
 * PasswordInput — Accessible password input with show/hide toggle.
 */
export default function PasswordInput({
  id,
  label,
  value,
  onChange,
  placeholder = "••••••••",
  autoComplete = "current-password",
  required = true,
  disabled = false,
  showLabel = "Afficher le mot de passe",
  hideLabel = "Masquer le mot de passe",
}) {
  const [visible, setVisible] = useState(false);

  return (
    <div className="account-form-group">
      {label && (
        <label className="account-form-label" htmlFor={id}>
          {label}
        </label>
      )}
      <div className="auth3m-pw-wrap account-password-wrap">
        <input
          id={id}
          type={visible ? "text" : "password"}
          className="account-form-input"
          value={value}
          onChange={onChange}
          placeholder={placeholder}
          autoComplete={autoComplete}
          required={required}
          disabled={disabled}
        />
        <button
          type="button"
          className="auth3m-pw-toggle"
          onClick={() => setVisible((v) => !v)}
          aria-label={visible ? hideLabel : showLabel}
          aria-pressed={visible}
          tabIndex={0}
        >
          <i className={visible ? "fa-regular fa-eye-slash" : "fa-regular fa-eye"} aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
