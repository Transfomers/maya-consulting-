import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { API_BASE } from "../config/api";
import { useTranslation } from "../context/LanguageContext";

function InstallPage() {
  const { lang } = useTranslation();
  const isFr = lang !== "en";
  const L = (fr, en) => (isFr ? fr : en);

  const [deferredPrompt, setDeferredPrompt] = useState(
    () => (typeof window !== "undefined" ? window.__deferredInstallPrompt || null : null)
  );
  const [installed, setInstalled] = useState(false);
  const [iosTriggered, setIosTriggered] = useState(false);
  const [androidFallbackHint, setAndroidFallbackHint] = useState(false);
  const [copied, setCopied] = useState(false);

  const ua = typeof navigator !== "undefined" ? navigator.userAgent || "" : "";
  const isIOS = /iPhone|iPad|iPod/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isIOSSafari = isIOS && /Safari/i.test(ua) && !/CriOS|FxiOS|EdgiOS|WhatsApp|FBAN|FBAV|Instagram/i.test(ua);
  const isAndroid = /Android/i.test(ua);
  const isInAppBrowser = /WhatsApp|FBAN|FBAV|Instagram|Line|TikTok/i.test(ua);
  const isStandalone =
    typeof window !== "undefined" &&
    (window.matchMedia?.("(display-mode: standalone)")?.matches || window.navigator?.standalone === true);

  useEffect(() => {
    const syncGlobalPrompt = () => {
      if (window.__deferredInstallPrompt) {
        setDeferredPrompt(window.__deferredInstallPrompt);
      }
    };
    const onBeforeInstall = (e) => {
      e.preventDefault();
      window.__deferredInstallPrompt = e;
      setDeferredPrompt(e);
    };
    const onInstalled = () => {
      setInstalled(true);
      setDeferredPrompt(null);
      window.__deferredInstallPrompt = null;
    };
    syncGlobalPrompt();
    window.addEventListener("3m-pwa-prompt-ready", syncGlobalPrompt);
    window.addEventListener("beforeinstallprompt", onBeforeInstall);
    window.addEventListener("appinstalled", onInstalled);
    return () => {
      window.removeEventListener("3m-pwa-prompt-ready", syncGlobalPrompt);
      window.removeEventListener("beforeinstallprompt", onBeforeInstall);
      window.removeEventListener("appinstalled", onInstalled);
    };
  }, []);

  const handleAndroidInstall = async () => {
    const promptEvt = deferredPrompt || window.__deferredInstallPrompt;
    if (promptEvt) {
      promptEvt.prompt();
      const choice = await promptEvt.userChoice;
      if (choice?.outcome === "accepted") {
        setInstalled(true);
      }
      setDeferredPrompt(null);
      window.__deferredInstallPrompt = null;
    } else {
      setAndroidFallbackHint(true);
    }
  };

  const iosProfileUrl = `${API_BASE}/install/ios.mobileconfig`;

  const shareUrl = "https://3mservice.shop/install";
  const handleCopyLink = () => {
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(shareUrl).then(() => {
        setCopied(true);
        setTimeout(() => setCopied(false), 2500);
      }).catch(() => {});
    }
  };

  const chromeIntentUrl = "intent://3mservice.shop/install#Intent;scheme=https;package=com.android.chrome;end";

  return (
    <section
      style={{
        minHeight: "100vh",
        padding: "11rem 1.6rem 5rem",
        background: "linear-gradient(180deg, #f8fafc 0%, #fff1f2 100%)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center"
      }}
    >
      <div
        style={{
          width: "100%",
          maxWidth: "46rem",
          background: "#ffffff",
          borderRadius: "20px",
          border: "1px solid #e5e7eb",
          boxShadow: "0 20px 50px rgba(15, 23, 42, 0.1)",
          padding: "3rem 2.4rem",
          textAlign: "center"
        }}
      >
        <img
          src="/logo192.png?v=2"
          alt="3M Services"
          style={{
            width: "8.4rem",
            height: "8.4rem",
            borderRadius: "20px",
            boxShadow: "0 10px 24px rgba(226, 7, 19, 0.18)",
            border: "1px solid #f1f5f9",
            marginBottom: "1.6rem"
          }}
        />
        <div
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: "0.5rem",
            padding: "0.35rem 1.1rem",
            borderRadius: "999px",
            background: "#fff1f2",
            color: "#E20713",
            fontSize: "1.15rem",
            fontWeight: 800,
            marginBottom: "1rem"
          }}
        >
          <i className="fa-solid fa-mobile-screen-button"></i>
          <span>{L("APPLICATION OFFICIELLE", "OFFICIAL APP")}</span>
        </div>

        <h1 style={{ fontSize: "2.5rem", fontWeight: 800, color: "#0f172a", margin: "0 0 0.8rem" }}>
          3M Services
        </h1>
        <p style={{ fontSize: "1.45rem", color: "#475569", lineHeight: 1.55, margin: "0 0 2.2rem" }}>
          {L(
            "Ajoutez l'icône 3M SERVICES directement dans le menu de votre téléphone pour réserver vos véhicules VIP et résidences en un clic.",
            "Add the 3M SERVICES icon directly to your phone menu to book VIP vehicles and residences in one tap."
          )}
        </p>

        {isStandalone || installed ? (
          <div
            style={{
              background: "#ecfdf3",
              border: "1px solid #a6f4c5",
              color: "#027a48",
              borderRadius: "12px",
              padding: "1.4rem",
              fontSize: "1.4rem",
              fontWeight: 700,
              marginBottom: "1.6rem"
            }}
          >
            <i className="fa-solid fa-circle-check" style={{ marginRight: "0.6rem" }}></i>
            {L("L'application 3M Services est installée !", "3M Services app is installed!")}
            <div style={{ marginTop: "1rem" }}>
              <Link
                to="/"
                style={{
                  display: "inline-block",
                  background: "#E20713",
                  color: "#ffffff",
                  padding: "1rem 2rem",
                  borderRadius: "10px",
                  textDecoration: "none",
                  fontWeight: 700
                }}
              >
                {L("Ouvrir 3M Services", "Open 3M Services")}
              </Link>
            </div>
          </div>
        ) : isIOS ? (
          <div style={{ display: "flex", flexDirection: "column", gap: "1.2rem" }}>
            {isIOSSafari ? (
              <a
                href={iosProfileUrl}
                onClick={() => setIosTriggered(true)}
                style={{
                  display: "block",
                  width: "100%",
                  padding: "1.45rem 1.8rem",
                  borderRadius: "12px",
                  border: "none",
                  background: "#E20713",
                  color: "#ffffff",
                  fontSize: "1.55rem",
                  fontWeight: 800,
                  textDecoration: "none",
                  cursor: "pointer",
                  boxShadow: "0 10px 22px rgba(226, 7, 19, 0.28)"
                }}
              >
                <i className="fa-brands fa-apple" style={{ marginRight: "0.7rem" }}></i>
                {L("Autoriser et installer sur iPhone", "Allow & Install on iPhone")}
              </a>
            ) : (
              <div
                style={{
                  background: "#fff1f2",
                  border: "1px solid #fecdd3",
                  color: "#9f1239",
                  borderRadius: "12px",
                  padding: "1.3rem 1.4rem",
                  fontSize: "1.32rem",
                  fontWeight: 700,
                  lineHeight: 1.5
                }}
              >
                <i className="fa-brands fa-safari" style={{ marginRight: "0.5rem" }}></i>
                {L(
                  "Sur iPhone, ouvrez ce lien dans Safari (icône boussole en bas) pour installer l'icône 3M Services.",
                  "On iPhone, open this link in Safari to install the 3M Services icon."
                )}
              </div>
            )}

            {/* Fastest direct Safari Home Screen method (no Settings needed) */}
            <div
              style={{
                background: "#f8fafc",
                border: "2px solid #E20713",
                borderRadius: "12px",
                padding: "1.35rem 1.5rem",
                fontSize: "1.34rem",
                color: "#0f172a",
                textAlign: "left",
                lineHeight: 1.65
              }}
            >
              <strong style={{ color: "#E20713" }}>
                {L("Méthode la plus rapide sur iPhone (Safari) :", "Fastest method on iPhone (Safari):")}
              </strong>
              <div><strong>1.</strong> {L("Appuyez sur Partager (icône ⬆️ en bas de Safari).", "Tap Share (⬆️ icon at the bottom of Safari).")}</div>
              <div><strong>2.</strong> {L("Choisissez « Sur l'écran d'accueil » puis « Ajouter ».", "Tap 'Add to Home Screen' then 'Add'.")}</div>
            </div>

            {iosTriggered && (
              <div
                style={{
                  background: "#fffbeb",
                  border: "1px solid #fde68a",
                  color: "#92400e",
                  borderRadius: "12px",
                  padding: "1.2rem 1.4rem",
                  fontSize: "1.28rem",
                  textAlign: "left",
                  lineHeight: 1.6
                }}
              >
                <strong>{L("Si le profil iOS s'est téléchargé :", "If the iOS profile downloaded:")}</strong>
                <div>{L("Appuyez sur « Autoriser » → ouvrez Réglages → Profil téléchargé → Installer.", "Tap 'Allow' → open Settings → Profile Downloaded → Install.")}</div>
              </div>
            )}
          </div>
        ) : isAndroid && isInAppBrowser ? (
          <div style={{ display: "flex", flexDirection: "column", gap: "1.2rem" }}>
            <a
              href={chromeIntentUrl}
              style={{
                display: "block",
                width: "100%",
                padding: "1.45rem 1.8rem",
                borderRadius: "12px",
                background: "#E20713",
                color: "#ffffff",
                fontSize: "1.55rem",
                fontWeight: 800,
                textDecoration: "none",
                boxShadow: "0 10px 22px rgba(226, 7, 19, 0.28)"
              }}
            >
              <i className="fa-brands fa-chrome" style={{ marginRight: "0.7rem" }}></i>
              {L("Ouvrir dans Chrome pour installer", "Open in Chrome to Install")}
            </a>
            <p style={{ fontSize: "1.25rem", color: "#64748b", margin: 0 }}>
              {L(
                "Vous êtes dans le navigateur intégré WhatsApp/Facebook. Ouvrez dans Chrome pour installer en 1 clic.",
                "You are inside an in-app browser. Open in Chrome for 1-tap installation."
              )}
            </p>
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "1.2rem" }}>
            <button
              type="button"
              onClick={handleAndroidInstall}
              style={{
                width: "100%",
                padding: "1.45rem 1.8rem",
                borderRadius: "12px",
                border: "none",
                background: "#E20713",
                color: "#ffffff",
                fontSize: "1.55rem",
                fontWeight: 800,
                cursor: "pointer",
                boxShadow: "0 10px 22px rgba(226, 7, 19, 0.28)"
              }}
            >
              <i className="fa-solid fa-download" style={{ marginRight: "0.7rem" }}></i>
              {L("Autoriser et installer 3M Services", "Allow & Install 3M Services")}
            </button>
            {androidFallbackHint && (
              <div
                style={{
                  background: "#fffbeb",
                  border: "1px solid #fde68a",
                  color: "#92400e",
                  borderRadius: "12px",
                  padding: "1.1rem 1.3rem",
                  fontSize: "1.3rem",
                  fontWeight: 700
                }}
              >
                {L(
                  "Appuyez sur le menu du navigateur (⋮ en haut à droite) puis sur « Installer l'application ».",
                  "Tap your browser menu (⋮ top-right) then tap 'Install app'."
                )}
              </div>
            )}
            <div
              style={{
                background: "#f8fafc",
                border: "1px solid #e2e8f0",
                borderRadius: "12px",
                padding: "1.35rem 1.5rem",
                fontSize: "1.32rem",
                color: "#334155",
                textAlign: "left",
                lineHeight: 1.65
              }}
            >
              <strong>{L("Étapes d'installation :", "Installation steps:")}</strong>
              <div><strong>1.</strong> {L("Appuyez sur le bouton rouge « Autoriser et installer 3M Services » ci-dessus.", "Tap the red 'Allow & Install 3M Services' button above.")}</div>
              <div><strong>2.</strong> {L("Confirmez « Installer » dans la fenêtre qui s'affiche.", "Confirm 'Install' in the popup that appears.")}</div>
              <div><strong>3.</strong> {L("Si la fenêtre ne s'ouvre pas, ouvrez le menu Chrome (⋮) → « Installer l'application ».", "If the popup does not open, tap the Chrome menu (⋮) → 'Install app'.")}</div>
            </div>
          </div>
        )}

        {/* Shareable link bar */}
        <div
          style={{
            marginTop: "2.4rem",
            paddingTop: "1.8rem",
            borderTop: "1px solid #f1f5f9",
            display: "flex",
            flexWrap: "wrap",
            gap: "0.8rem",
            justifyContent: "center"
          }}
        >
          <button
            type="button"
            onClick={handleCopyLink}
            style={{
              padding: "0.85rem 1.4rem",
              borderRadius: "10px",
              border: "1px solid #d4d4d8",
              background: "#ffffff",
              color: "#111827",
              fontSize: "1.3rem",
              fontWeight: 700,
              cursor: "pointer"
            }}
          >
            <i className="fa-regular fa-copy" style={{ marginRight: "0.5rem" }}></i>
            {copied ? L("Lien copié !", "Link copied!") : L("Copier le lien d'installation", "Copy install link")}
          </button>
          <a
            href={`https://wa.me/?text=${encodeURIComponent(
              L(
                "Installez l'application officielle 3M SERVICES (Location de véhicules VIP & Résidences) en 1 clic : https://3mservice.shop/install",
                "Install the official 3M SERVICES app in 1 tap: https://3mservice.shop/install"
              )
            )}`}
            target="_blank"
            rel="noreferrer"
            style={{
              padding: "0.85rem 1.4rem",
              borderRadius: "10px",
              background: "#16a34a",
              color: "#ffffff",
              fontSize: "1.3rem",
              fontWeight: 700,
              textDecoration: "none"
            }}
          >
            <i className="fa-brands fa-whatsapp" style={{ marginRight: "0.5rem" }}></i>
            {L("Partager sur WhatsApp", "Share on WhatsApp")}
          </a>
        </div>
      </div>
    </section>
  );
}

export default InstallPage;
