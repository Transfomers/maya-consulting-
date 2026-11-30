import React, { useEffect, useState } from "react";
import { API_BASE } from "../../config/api";
import { getClientSessionToken } from "../../utils/customerAccounts";

/**
 * Client Dashboard → Profile → Notification Preferences
 * Persists preferences to backend (/api/client/notification-preferences).
 * Security and essential transactional emails remain active independently of optional marketing preferences.
 */
export default function NotificationPreferencesPanel({ isFr = true }) {
  const L = (fr, en) => (isFr ? fr : en);
  const [prefs, setPrefs] = useState({
    bookingUpdates: true,
    paymentNotifications: true,
    serviceReminders: true,
    promoOffers: true,
    marketingConsent: true,
  });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  useEffect(() => {
    const token = getClientSessionToken();
    if (!token) {
      setLoading(false);
      return;
    }
    fetch(`${API_BASE}/client/notification-preferences`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((r) => r.json())
      .then((data) => {
        if (data?.preferences) {
          setPrefs({
            bookingUpdates: data.preferences.bookingUpdates !== false,
            paymentNotifications: data.preferences.paymentNotifications !== false,
            serviceReminders: data.preferences.serviceReminders !== false,
            promoOffers: data.preferences.promoOffers !== false,
            marketingConsent: data.preferences.marketingConsent !== false,
          });
        }
      })
      .catch(() => {})
      .finally(() => setLoading(false));
  }, []);

  const toggle = (key) => {
    setPrefs((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      if (key === "marketingConsent" && !next.marketingConsent) {
        next.promoOffers = false;
      }
      return next;
    });
  };

  const handleSave = async () => {
    setSaving(true);
    setStatusMsg("");
    setErrorMsg("");
    const token = getClientSessionToken();
    if (!token) {
      setErrorMsg(L("Veuillez vous reconnecter pour enregistrer vos préférences.", "Please sign in again to save preferences."));
      setSaving(false);
      return;
    }
    try {
      const res = await fetch(`${API_BASE}/client/notification-preferences`, {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify(prefs),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setErrorMsg(data?.error || L("Erreur lors de l'enregistrement.", "Failed to save preferences."));
        return;
      }
      setStatusMsg(L("Préférences de notification enregistrées.", "Notification preferences saved."));
    } catch (_) {
      setErrorMsg(L("Erreur réseau.", "Network error."));
    } finally {
      setSaving(false);
    }
  };

  if (loading) return null;

  const items = [
    { key: "bookingUpdates", label: L("Mises à jour des réservations", "Booking update notifications"), desc: L("Confirmations, modifications, chauffeur & véhicule assignés.", "Confirmations, changes, assigned chauffeur & vehicle.") },
    { key: "paymentNotifications", label: L("Notifications de paiement & factures", "Payment & invoice notifications"), desc: L("Reçus, factures émises, rappels de solde.", "Receipts, issued invoices, balance reminders.") },
    { key: "serviceReminders", label: L("Rappels de service", "Service reminders"), desc: L("Rappels de prise en charge, check-in/check-out, fin de contrat.", "Pickup, check-in/checkout, and contract expiry reminders.") },
    { key: "promoOffers", label: L("E-mails promotionnels", "Promotional emails"), desc: L("Réductions VIP exclusives et offres saisonnières.", "Exclusive VIP discounts and seasonal offers.") },
    { key: "marketingConsent", label: L("Consentement aux communications marketing", "Marketing communication consent"), desc: L("Autoriser 3M SERVICES à m'envoyer des nouveautés et offres.", "Allow 3M SERVICES to send product news and offers.") },
  ];

  return (
    <div style={{ background: "#fff", border: "1px solid #e4e7ec", borderRadius: "1.4rem", padding: "2rem", marginTop: "2rem" }}>
      <h3 style={{ margin: "0 0 0.6rem", fontSize: "1.8rem", color: "#101828" }}>
        {L("Préférences de notifications e-mail", "Email Notification Preferences")}
      </h3>
      <p style={{ margin: "0 0 1.4rem", fontSize: "1.3rem", color: "#667085" }}>
        {L(
          "Les e-mails obligatoires de sécurité (codes OTP, réinitialisation de mot de passe) et reçus financiers vérifiés restent toujours actifs.",
          "Mandatory security emails (OTP codes, password resets) and verified financial receipts always remain active."
        )}
      </p>

      {errorMsg && <div className="auth3m-alert auth3m-alert--error" role="alert">{errorMsg}</div>}
      {statusMsg && <div className="auth3m-alert auth3m-alert--success" role="status">{statusMsg}</div>}

      <div style={{ display: "grid", gap: "1.2rem" }}>
        {items.map((it) => (
          <label key={it.key} style={{ display: "flex", alignItems: "flex-start", gap: "1.2rem", cursor: "pointer", padding: "1rem 1.2rem", borderRadius: "1rem", border: "1px solid #f2f4f7", background: "#f9fafb" }}>
            <input
              type="checkbox"
              checked={Boolean(prefs[it.key])}
              onChange={() => toggle(it.key)}
              style={{ marginTop: "0.35rem", width: "1.8rem", height: "1.8rem" }}
            />
            <div>
              <div style={{ fontWeight: 700, fontSize: "1.4rem", color: "#101828" }}>{it.label}</div>
              <div style={{ fontSize: "1.25rem", color: "#667085" }}>{it.desc}</div>
            </div>
          </label>
        ))}
      </div>

      <button
        type="button"
        onClick={handleSave}
        disabled={saving}
        style={{ marginTop: "1.6rem", padding: "1.1rem 2.2rem", borderRadius: "1rem", border: 0, background: "#D62828", color: "#fff", fontWeight: 700, fontSize: "1.4rem", cursor: "pointer" }}
      >
        {saving ? L("Enregistrement...", "Saving...") : L("Enregistrer mes préférences", "Save Preferences")}
      </button>
    </div>
  );
}
