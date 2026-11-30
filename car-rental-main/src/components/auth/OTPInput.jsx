import React, { useRef } from "react";

/**
 * OTPInput — Accessible 6-digit segmented OTP input with auto-focus, backspace navigation, and paste support.
 */
export default function OTPInput({ value = "", onChange, length = 6, disabled = false, autoFocus = true, ariaLabel = "Code de vérification à 6 chiffres" }) {
  const inputsRef = useRef([]);
  const digits = Array.from({ length }, (_, idx) => (value[idx] || "").replace(/\D/g, ""));

  const focusCell = (idx) => {
    const el = inputsRef.current[idx];
    if (el) {
      el.focus();
      el.select();
    }
  };

  const emit = (arr) => {
    if (typeof onChange === "function") {
      onChange(arr.join("").slice(0, length));
    }
  };

  const handleChange = (idx, raw) => {
    const clean = String(raw || "").replace(/\D/g, "");
    if (!clean) {
      const next = [...digits];
      next[idx] = "";
      emit(next);
      return;
    }
    if (clean.length > 1) {
      // Handle autofill or multi-character paste into a single cell
      const next = [...digits];
      for (let i = 0; i < clean.length && idx + i < length; i += 1) {
        next[idx + i] = clean[i];
      }
      emit(next);
      focusCell(Math.min(length - 1, idx + clean.length));
      return;
    }
    const next = [...digits];
    next[idx] = clean;
    emit(next);
    if (idx < length - 1) {
      focusCell(idx + 1);
    }
  };

  const handleKeyDown = (idx, e) => {
    if (e.key === "Backspace") {
      if (digits[idx]) {
        const next = [...digits];
        next[idx] = "";
        emit(next);
      } else if (idx > 0) {
        const next = [...digits];
        next[idx - 1] = "";
        emit(next);
        focusCell(idx - 1);
      }
      e.preventDefault();
    } else if (e.key === "ArrowLeft" && idx > 0) {
      focusCell(idx - 1);
      e.preventDefault();
    } else if (e.key === "ArrowRight" && idx < length - 1) {
      focusCell(idx + 1);
      e.preventDefault();
    }
  };

  const handlePaste = (e) => {
    e.preventDefault();
    const pasted = (e.clipboardData?.getData("text") || "").replace(/\D/g, "").slice(0, length);
    if (!pasted) return;
    const next = Array.from({ length }, (_, i) => pasted[i] || "");
    emit(next);
    focusCell(Math.min(length - 1, pasted.length));
  };

  return (
    <div className="auth3m-otp-grid" role="group" aria-label={ariaLabel} onPaste={handlePaste}>
      {digits.map((digit, idx) => (
        <input
          key={idx}
          ref={(el) => {
            inputsRef.current[idx] = el;
          }}
          type="text"
          inputMode="numeric"
          autoComplete={idx === 0 ? "one-time-code" : "off"}
          maxLength={length}
          value={digit}
          disabled={disabled}
          autoFocus={autoFocus && idx === 0}
          aria-label={`Chiffre ${idx + 1} sur ${length}`}
          className={`auth3m-otp-cell${digit ? " is-filled" : ""}`}
          onChange={(e) => handleChange(idx, e.target.value)}
          onKeyDown={(e) => handleKeyDown(idx, e)}
        />
      ))}
    </div>
  );
}
