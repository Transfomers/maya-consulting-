import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { fetchClientPromoStatus, getCachedClientPromo } from "../utils/clientPromo";

const DISMISS_STORAGE_KEY = "3m_dismissed_client_promo_key";

function promoSignature(p) {
  if (!p || !p.isPromoActive) return "";
  return `${p.promoDiscount}_${p.promoLabel || ""}_${p.promoExpiresAt || ""}`;
}

export default function ClientPromoPopup() {
  const navigate = useNavigate();
  const [promo, setPromo] = useState(() => getCachedClientPromo());
  const [visible, setVisible] = useState(false);

  const evaluateVisibility = (nextPromo) => {
    setPromo(nextPromo);
    if (!nextPromo || !nextPromo.isPromoActive) {
      setVisible(false);
      return;
    }
    const sig = promoSignature(nextPromo);
    let dismissed = "";
    try {
      dismissed = sessionStorage.getItem(DISMISS_STORAGE_KEY) || "";
    } catch (_) {}
    if (dismissed !== sig) {
      setVisible(true);
    }
  };

  useEffect(() => {
    let active = true;
    const refresh = async () => {
      const p = await fetchClientPromoStatus();
      if (active) evaluateVisibility(p);
    };
    refresh();
    const timer = setInterval(refresh, 20000);
    const onAuthOrPromo = (e) => {
      if (e?.detail && typeof e.detail.isPromoActive === "boolean") {
        evaluateVisibility(e.detail);
      } else {
        refresh();
      }
    };
    window.addEventListener("3m-client-auth-changed", onAuthOrPromo);
    window.addEventListener("3m-client-promo-updated", onAuthOrPromo);
    return () => {
      active = false;
      clearInterval(timer);
      window.removeEventListener("3m-client-auth-changed", onAuthOrPromo);
      window.removeEventListener("3m-client-promo-updated", onAuthOrPromo);
    };
  }, []);

  if (!visible || !promo?.isPromoActive) return null;

  const dismiss = () => {
    try {
      sessionStorage.setItem(DISMISS_STORAGE_KEY, promoSignature(promo));
    } catch (_) {}
    setVisible(false);
  };

  const expText = promo.promoExpiresAt
    ? new Date(promo.promoExpiresAt).toLocaleDateString("fr-FR")
    : null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Offre Promo VIP Activée"
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 10050,
        background: "rgba(11, 13, 18, 0.68)",
        backdropFilter: "blur(4px)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: "1.6rem"
      }}
      onClick={dismiss}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "100%",
          maxWidth: "46rem",
          background: "#0B0D12",
          color: "#ffffff",
          borderRadius: "18px",
          border: "2px solid #E20713",
          boxShadow: "0 24px 60px rgba(0, 0, 0, 0.55)",
          overflow: "hidden"
        }}
      >
        <div
          style={{
            background: "linear-gradient(135deg, #E20713 0%, #991b1b 100%)",
            padding: "2rem 2.2rem",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: "1rem"
          }}
        >
          <div>
            <span
              style={{
                display: "inline-block",
                background: "rgba(11, 13, 18, 0.35)",
                color: "#fff",
                fontSize: "1.1rem",
                fontWeight: 700,
                padding: "0.3rem 0.9rem",
                borderRadius: "999px",
                textTransform: "uppercase",
                letterSpacing: "0.06em",
                marginBottom: "0.6rem"
              }}
            >
              🎉 Promo VIP Activée
            </span>
            <h3 style={{ margin: 0, fontSize: "2.3rem", fontWeight: 800, lineHeight: 1.15 }}>
              -{promo.promoDiscount}% sur vos réservations
            </h3>
          </div>
          <button
            type="button"
            onClick={dismiss}
            aria-label="Fermer"
            style={{
              background: "rgba(0,0,0,0.28)",
              border: "none",
              color: "#fff",
              width: "3.4rem",
              height: "3.4rem",
              borderRadius: "50%",
              fontSize: "1.6rem",
              cursor: "pointer",
              flexShrink: 0
            }}
          >
            ✕
          </button>
        </div>

        <div style={{ padding: "2.2rem" }}>
          <p style={{ margin: "0 0 1rem", fontSize: "1.55rem", fontWeight: 700, color: "#f8fafc" }}>
            {promo.promoLabel || `Offre Promo VIP -${promo.promoDiscount}%`}
          </p>
          <p style={{ margin: "0 0 1.6rem", fontSize: "1.4rem", color: "#cbd5e1", lineHeight: 1.55 }}>
            Bonne nouvelle ! L'administration <strong>3M SERVICES</strong> a activé une réduction exclusive de{" "}
            <strong style={{ color: "#fca5a5" }}>-{promo.promoDiscount}%</strong> sur votre compte. Elle sera{" "}
            <strong>appliquée automatiquement</strong> lors de votre prochaine réservation (véhicule ou appartement).
          </p>
          {expText && (
            <div
              style={{
                background: "rgba(226, 7, 19, 0.14)",
                border: "1px dashed rgba(226, 7, 19, 0.55)",
                borderRadius: "10px",
                padding: "0.9rem 1.2rem",
                fontSize: "1.3rem",
                color: "#fecaca",
                marginBottom: "1.8rem"
              }}
            >
              <i className="fa-regular fa-clock" style={{ marginRight: "0.6rem" }}></i>
              Valable jusqu'au <strong>{expText}</strong>
            </div>
          )}

          <div style={{ display: "flex", flexWrap: "wrap", gap: "1rem" }}>
            <button
              type="button"
              onClick={() => {
                dismiss();
                navigate("/models");
              }}
              style={{
                flex: "1 1 18rem",
                background: "#E20713",
                color: "#fff",
                border: "none",
                borderRadius: "10px",
                padding: "1.2rem 1.6rem",
                fontSize: "1.4rem",
                fontWeight: 700,
                cursor: "pointer"
              }}
            >
              <i className="fa-solid fa-car" style={{ marginRight: "0.6rem" }}></i>
              Réserver (-{promo.promoDiscount}%)
            </button>
            <button
              type="button"
              onClick={() => {
                dismiss();
                window.dispatchEvent(new CustomEvent("3m-open-chat", { detail: {} }));
              }}
              style={{
                flex: "1 1 14rem",
                background: "#1e293b",
                color: "#fff",
                border: "1px solid #334155",
                borderRadius: "10px",
                padding: "1.2rem 1.6rem",
                fontSize: "1.4rem",
                fontWeight: 600,
                cursor: "pointer"
              }}
            >
              <i className="fa-regular fa-comment-dots" style={{ marginRight: "0.6rem" }}></i>
              Voir dans le chat
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
