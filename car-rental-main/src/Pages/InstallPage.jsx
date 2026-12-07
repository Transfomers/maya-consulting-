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
  const [copied, setCopied] = useState(false);

  const ua = typeof navigator !== "undefined" ? navigator.userAgent || "" : "";
  const isIOS = /iPhone|iPad|iPod/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isAndroid = /Android/i.test(ua);
  const isInAppBrowser = /WhatsApp|FBAN|FBAV|Instagram|Line|TikTok/i.test(ua);
  const isStandalone =
    typeof window !== "undefined" &&
    (window.matchMedia?.("(display-mode: standalone)")?.matches || window.navigator?.standalone === true);

  useEffect(() => {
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
    window.addEventListener("beforeinstallprompt", onBeforeInstall);
    window.addEventListener("appinstalled", onInstalled);
    return () => {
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
    }
  };

  const handleIosProfileInstall = () => {
    setIosTriggered(true);
    window.location.href = `${API_BASE}/install/ios.mobileconfig`;
  };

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
            <button
              type="button"
              onClick={handleIosProfileInstall}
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
              <i className="fa-brands fa-apple" style={{ marginRight: "0.7rem" }}></i>
              {L("Installer l'icône sur iPhone / iPad", "Install Icon on iPhone / iPad")}
            </button>

            {iosTriggered && (
              <div
                style={{
                  background: "#fffbeb",
                  border: "1px solid #fde68a",
                  color: "#92400e",
                  borderRadius: "12px",
                  padding: "1.2rem 1.4rem",
                  fontSize: "1.3rem",
                  textAlign: "left",
                  lineHeight: 1.55
                }}
              >
                <strong>{L("Finalisez en 2 secondes :", "Finish in 2 seconds:")}</strong>
                <div>1. {L("Appuyez sur « Autoriser » dans la fenêtre iOS.", "Tap 'Allow' in the iOS popup.")}</div>
                <div>2. {L("Ouvrez Réglages → Profil téléchargé → Installer.", "Open Settings → Profile Downloaded → Install.")}</div>
              </div>
            )}

            <div
              style={{
                background: "#f8fafc",
                border: "1px solid #e2e8f0",
                borderRadius: "12px",
                padding: "1.2rem 1.4rem",
                fontSize: "1.28rem",
                color: "#475569",
                textAlign: "left",
                lineHeight: 1.5
              }}
            >
              <strong>{L("Ou via Safari :", "Or via Safari:")}</strong>{" "}
              {L(
                "Appuyez sur Partager (icône carré + flèche) puis « Sur l'écran d'accueil ».",
                "Tap Share (square with arrow) then 'Add to Home Screen'."
              )}
            </div>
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
            {deferredPrompt ? (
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
                {L("Installer l'application 3M Services", "Install 3M Services App")}
              </button>
            ) : (
              <div
                style={{
                  background: "#f8fafc",
                  border: "1px solid #e2e8f0",
                  borderRadius: "12px",
                  padding: "1.4rem",
                  fontSize: "1.35rem",
                  color: "#334155",
                  lineHeight: 1.55
                }}
              >
                {L(
                  "Dans Chrome / Edge, ouvrez le menu (⋮) puis appuyez sur « Installer l'application » pour ajouter l'icône 3M Services.",
                  "In Chrome / Edge, open the menu (⋮) and tap 'Install app' to add the 3M Services icon."
                )}
              </div>
            )}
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
