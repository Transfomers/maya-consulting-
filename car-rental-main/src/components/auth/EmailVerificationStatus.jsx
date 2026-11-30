import React from "react";

export default function EmailVerificationStatus({ verified = false, email = "", isFr = true, onVerifyClick }) {
  if (verified) {
    return (
      <span className="auth3m-verif-badge auth3m-verif-badge--verified">
        <i className="fa-solid fa-circle-check" aria-hidden="true" />
        {isFr ? "E-mail vérifié" : "Email verified"}
      </span>
    );
  }
  return (
    <span className="auth3m-verif-badge auth3m-verif-badge--pending">
      <i className="fa-solid fa-clock" aria-hidden="true" />
      <span>{isFr ? "Vérification en attente" : "Verification pending"}</span>
      {onVerifyClick && (
        <button
          type="button"
          className="auth3m-link-btn"
          style={{ marginLeft: "0.4rem", fontSize: "1.2rem" }}
          onClick={() => onVerifyClick(email)}
        >
          {isFr ? "Vérifier" : "Verify"}
        </button>
      )}
    </span>
  );
}
