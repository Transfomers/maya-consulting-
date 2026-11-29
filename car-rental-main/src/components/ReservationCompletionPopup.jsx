import React, { useEffect, useState, useCallback } from "react";
import { useTranslation } from "../context/LanguageContext";
import {
  getCurrentClient,
  fetchClientOrdersFromBackend,
  respondToOrderCompletion,
  submitOrderReview
} from "../utils/customerAccounts";
import { playNotificationChime } from "../utils/notificationSound";

const DISMISSED_KEY = "3m_dismissed_completion_prompts";

function getDismissedSet() {
  try {
    const raw = sessionStorage.getItem(DISMISSED_KEY);
    return new Set(raw ? JSON.parse(raw) : []);
  } catch (_) {
    return new Set();
  }
}

function markDismissed(orderId) {
  try {
    const s = getDismissedSet();
    s.add(String(orderId));
    sessionStorage.setItem(DISMISSED_KEY, JSON.stringify(Array.from(s)));
  } catch (_) {}
}

function isCancelledOrFinished(order) {
  if (!order) return true;
  const st = String(order.status || "").toLowerCase();
  const cs = String(order.completionStatus || "").toLowerCase();
  return (
    st.includes("annul") ||
    st.includes("cancel") ||
    st.includes("termin") ||
    st.includes("complet") ||
    cs === "cancelled" ||
    cs === "canceled" ||
    cs === "completed"
  );
}

function isPendingCompletion(order) {
  if (!order || isCancelledOrFinished(order)) return false;
  const st = String(order.status || "").toLowerCase();
  return (
    st.includes("clôture") ||
    st.includes("cloture") ||
    st.includes("pending completion") ||
    order.completionStatus === "pending_completion"
  );
}

/**
 * Global popup for expired reservations:
 *  Step 1: "Has your reservation been completed?" (Yes, completed / No, not yet)
 *  Step 2: 1-5 Star Rating & Optional Comment per reservation
 *  Step 3 (if No): Optional issue report + Contact Support (3M Chat)
 */
function ReservationCompletionPopup() {
  const { lang } = useTranslation();
  const isFr = lang === "fr";
  const L = (fr, en) => (isFr ? fr : en);

  const [activeOrder, setActiveOrder] = useState(null);
  const [step, setStep] = useState("ask"); // "ask" | "not_yet" | "review" | "thanks"
  const [rating, setRating] = useState(0);
  const [hoverRating, setHoverRating] = useState(0);
  const [comment, setComment] = useState("");
  const [issueNote, setIssueNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const checkExpiredOrders = useCallback(async () => {
    const client = getCurrentClient();
    if (!client) return;
    const list = await fetchClientOrdersFromBackend(client);
    if (!Array.isArray(list) || !list.length) return;
    const dismissed = getDismissedSet();
    const pending = list.find((o) => isPendingCompletion(o) && !dismissed.has(String(o.id)));
    if (pending) {
      setActiveOrder((cur) => {
        if (cur && String(cur.id) === String(pending.id)) return cur;
        playNotificationChime({ client });
        setStep("ask");
        setRating(0);
        setComment("");
        setIssueNote("");
        setError("");
        return pending;
      });
    }
  }, []);

  useEffect(() => {
    checkExpiredOrders();
    const timer = setInterval(checkExpiredOrders, 60 * 1000);
    const onAuth = () => checkExpiredOrders();
    const onOpenManual = (e) => {
      const detail = e?.detail || {};
      if (!detail.order) return;
      const st = String(detail.order.status || "").toLowerCase();
      if (st.includes("annul") || st.includes("cancel")) return;
      setActiveOrder(detail.order);
      setStep(detail.mode === "review" ? "review" : "ask");
      setRating(0);
      setHoverRating(0);
      setComment("");
      setIssueNote("");
      setError("");
    };
    window.addEventListener("3m-client-auth-changed", onAuth);
    window.addEventListener("3m-open-completion-popup", onOpenManual);
    return () => {
      clearInterval(timer);
      window.removeEventListener("3m-client-auth-changed", onAuth);
      window.removeEventListener("3m-open-completion-popup", onOpenManual);
    };
  }, [checkExpiredOrders]);

  if (!activeOrder) return null;

  const closePopup = (snooze = true) => {
    if (snooze && activeOrder?.id) markDismissed(activeOrder.id);
    setActiveOrder(null);
    setError("");
  };

  const handleConfirmCompleted = async () => {
    if (busy) return;
    setBusy(true);
    setError("");
    const res = await respondToOrderCompletion(activeOrder, "completed");
    setBusy(false);
    if (!res.ok) {
      setError(res.error || L("Erreur lors de la confirmation.", "Could not confirm completion."));
      return;
    }
    setActiveOrder(res.order);
    if (res.eligibleForReview) {
      setStep("review");
    } else {
      setStep("thanks");
    }
  };

  const handleSubmitNotYet = async (e) => {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    const res = await respondToOrderCompletion(activeOrder, "not_yet", issueNote);
    setBusy(false);
    if (!res.ok) {
      setError(res.error || L("Impossible d'enregistrer votre réponse.", "Could not save response."));
      return;
    }
    closePopup(true);
  };

  const handleContactSupport = () => {
    const ord = activeOrder;
    closePopup(true);
    window.dispatchEvent(
      new CustomEvent("3m-open-chat", {
        detail: {
          prefillText: isFr
            ? `Bonjour 3M SERVICES, ma réservation #${ord.id} (${ord.carName}) n'est pas encore terminée : ${issueNote || ""}`
            : `Hello 3M SERVICES, my reservation #${ord.id} (${ord.carName}) is not yet completed: ${issueNote || ""}`
        }
      })
    );
  };

  const handleSubmitReview = async (e) => {
    e.preventDefault();
    if (busy) return;
    if (rating < 1 || rating > 5) {
      setError(L("Veuillez sélectionner une note entre 1 et 5 étoiles.", "Please select a rating from 1 to 5 stars."));
      return;
    }
    setBusy(true);
    setError("");
    const res = await submitOrderReview(activeOrder.id, rating, comment);
    setBusy(false);
    if (!res.ok) {
      setError(res.error || L("Impossible d'enregistrer votre avis.", "Could not submit review."));
      return;
    }
    setActiveOrder(res.order);
    setStep("thanks");
  };

  const stars = [1, 2, 3, 4, 5];
  const activeStars = hoverRating || rating;

  return (
    <div
      onClick={() => closePopup(true)}
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 100000,
        backgroundColor: "rgba(15, 23, 42, 0.72)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: "1.6rem"
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        onClick={(e) => e.stopPropagation()}
        style={{
          background: "#ffffff",
          color: "#0f172a",
          borderRadius: "16px",
          maxWidth: "480px",
          width: "100%",
          overflow: "hidden",
          boxShadow: "0 24px 60px rgba(0, 0, 0, 0.38)"
        }}
      >
        <div
          style={{
            background: "#E20713",
            color: "#ffffff",
            padding: "1.8rem 2.2rem",
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: "1rem"
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: "0.9rem" }}>
            <i className={`fa-solid ${step === "review" ? "fa-star" : "fa-calendar-check"}`} style={{ fontSize: "2rem" }}></i>
            <h3 style={{ margin: 0, fontSize: "1.85rem", fontWeight: 800 }}>
              {step === "ask" && L("Votre réservation est-elle terminée ?", "Has your reservation been completed?")}
              {step === "not_yet" && L("Réservation toujours en cours", "Reservation Still Pending")}
              {step === "review" && L("Évaluez votre trajet", "Rate Your Trip")}
              {step === "thanks" && L("Merci pour votre retour !", "Thank You!")}
            </h3>
          </div>
          <button
            type="button"
            onClick={() => closePopup(true)}
            aria-label={L("Fermer", "Close")}
            style={{
              border: "none",
              background: "rgba(255,255,255,0.22)",
              color: "#fff",
              width: "32px",
              height: "32px",
              borderRadius: "50%",
              fontSize: "2rem",
              lineHeight: 1,
              cursor: "pointer"
            }}
          >
            &times;
          </button>
        </div>

        <div style={{ padding: "2.2rem" }}>
          {/* Reservation summary strip */}
          <div
            style={{
              background: "#f8fafc",
              border: "1px solid #e2e8f0",
              borderRadius: "10px",
              padding: "1.2rem 1.4rem",
              marginBottom: "1.8rem",
              fontSize: "1.35rem"
            }}
          >
            <div style={{ fontWeight: 800, color: "#0f172a", marginBottom: "0.3rem" }}>
              #{activeOrder.id} · {activeOrder.carName}
            </div>
            <div style={{ color: "#475569" }}>
              <i className="fa-solid fa-location-dot" style={{ color: "#E20713", marginRight: "0.5rem" }}></i>
              {activeOrder.pickUp || "Yaoundé"}
              {activeOrder.dropOff && activeOrder.dropOff !== activeOrder.pickUp ? ` → ${activeOrder.dropOff}` : ""}
            </div>
            <div style={{ color: "#64748b", fontSize: "1.25rem", marginTop: "0.25rem" }}>
              <i className="fa-regular fa-calendar" style={{ marginRight: "0.5rem" }}></i>
              {activeOrder.pickTime || "—"} → {activeOrder.dropTime || activeOrder.pickTime || "—"}
            </div>
          </div>

          {error && (
            <div
              role="alert"
              style={{
                background: "#fef2f2",
                color: "#b91c1c",
                border: "1px solid #fecaca",
                borderRadius: "8px",
                padding: "1rem 1.2rem",
                marginBottom: "1.4rem",
                fontSize: "1.35rem",
                fontWeight: 600
              }}
            >
              {error}
            </div>
          )}

          {step === "ask" && (
            <div>
              <p style={{ fontSize: "1.45rem", color: "#334155", lineHeight: 1.55, marginTop: 0, marginBottom: "2rem" }}>
                {L(
                  "La date prévue pour cette réservation est passée. Confirmez-vous que votre trajet est bien terminé ?",
                  "The scheduled end date for this reservation has passed. Has your trip been completed?"
                )}
              </p>
              <div style={{ display: "flex", gap: "1rem", flexWrap: "wrap" }}>
                <button
                  type="button"
                  disabled={busy}
                  onClick={handleConfirmCompleted}
                  style={{
                    flex: "1 1 180px",
                    padding: "1.2rem 1.6rem",
                    borderRadius: "9px",
                    border: "none",
                    background: "#16a34a",
                    color: "#fff",
                    fontSize: "1.45rem",
                    fontWeight: 700,
                    cursor: "pointer"
                  }}
                >
                  <i className="fa-solid fa-check" style={{ marginRight: "0.6rem" }}></i>
                  {busy ? L("Validation…", "Saving…") : L("Oui, terminée", "Yes, completed")}
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => setStep("not_yet")}
                  style={{
                    flex: "1 1 160px",
                    padding: "1.2rem 1.6rem",
                    borderRadius: "9px",
                    border: "1px solid #cbd5e1",
                    background: "#ffffff",
                    color: "#334155",
                    fontSize: "1.45rem",
                    fontWeight: 700,
                    cursor: "pointer"
                  }}
                >
                  <i className="fa-regular fa-clock" style={{ marginRight: "0.6rem" }}></i>
                  {L("Non, pas encore", "No, not yet")}
                </button>
              </div>
            </div>
          )}

          {step === "not_yet" && (
            <form onSubmit={handleSubmitNotYet}>
              <p style={{ fontSize: "1.4rem", color: "#475569", marginTop: 0, marginBottom: "1.2rem" }}>
                {L(
                  "Votre réservation reste en attente. Souhaitez-vous signaler une prolongation, un retard ou contacter notre support ?",
                  "Your reservation remains pending. Would you like to report an extension, delay, or contact support?"
                )}
              </p>
              <textarea
                rows={3}
                value={issueNote}
                onChange={(e) => setIssueNote(e.target.value)}
                placeholder={L("Précisez un retard, une prolongation ou un souci (facultatif)…", "Describe a delay, extension or issue (optional)…")}
                style={{
                  width: "100%",
                  padding: "1rem 1.2rem",
                  borderRadius: "8px",
                  border: "1px solid #cbd5e1",
                  fontSize: "1.4rem",
                  marginBottom: "1.4rem"
                }}
              />
              <div style={{ display: "flex", gap: "0.9rem", flexWrap: "wrap", justifyContent: "flex-end" }}>
                <button
                  type="button"
                  onClick={handleContactSupport}
                  style={{
                    padding: "1rem 1.6rem",
                    borderRadius: "8px",
                    border: "1px solid #0f172a",
                    background: "#0f172a",
                    color: "#fff",
                    fontSize: "1.35rem",
                    fontWeight: 700,
                    cursor: "pointer"
                  }}
                >
                  <i className="fa-regular fa-comment-dots" style={{ marginRight: "0.5rem" }}></i>
                  {L("Contacter le support", "Contact Support")}
                </button>
                <button
                  type="submit"
                  disabled={busy}
                  style={{
                    padding: "1rem 1.8rem",
                    borderRadius: "8px",
                    border: "none",
                    background: "#E20713",
                    color: "#fff",
                    fontSize: "1.35rem",
                    fontWeight: 700,
                    cursor: "pointer"
                  }}
                >
                  {busy ? L("Envoi…", "Saving…") : L("Garder en attente", "Keep Pending")}
                </button>
              </div>
            </form>
          )}

          {step === "review" && (
            <form onSubmit={handleSubmitReview}>
              <p style={{ fontSize: "1.45rem", color: "#334155", marginTop: 0, marginBottom: "1.2rem", textAlign: "center" }}>
                {L("Comment évaluez-vous ce trajet avec 3M SERVICES ?", "How would you rate this trip with 3M SERVICES?")}
              </p>

              {/* Interactive 1-5 Star Selector */}
              <div
                role="radiogroup"
                aria-label={L("Note de 1 à 5 étoiles", "Rating 1 to 5 stars")}
                style={{ display: "flex", justifyContent: "center", gap: "0.8rem", marginBottom: "1.6rem" }}
              >
                {stars.map((s) => (
                  <button
                    key={s}
                    type="button"
                    role="radio"
                    aria-checked={rating === s}
                    aria-label={`${s} / 5`}
                    onMouseEnter={() => setHoverRating(s)}
                    onMouseLeave={() => setHoverRating(0)}
                    onClick={() => { setRating(s); setError(""); }}
                    style={{
                      border: "none",
                      background: "transparent",
                      cursor: "pointer",
                      fontSize: "3.2rem",
                      color: s <= activeStars ? "#f59e0b" : "#cbd5e1",
                      transition: "transform 0.12s ease"
                    }}
                  >
                    <i className={s <= activeStars ? "fa-solid fa-star" : "fa-regular fa-star"}></i>
                  </button>
                ))}
              </div>

              <label style={{ display: "block", fontSize: "1.35rem", fontWeight: 700, color: "#334155", marginBottom: "0.5rem" }}>
                {L("Commentaire (facultatif)", "Comment (optional)")}
              </label>
              <textarea
                rows={3}
                maxLength={1000}
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                placeholder={L("Partagez votre expérience sur le véhicule et le service…", "Share your experience with the vehicle and service…")}
                style={{
                  width: "100%",
                  padding: "1rem 1.2rem",
                  borderRadius: "8px",
                  border: "1px solid #cbd5e1",
                  fontSize: "1.4rem",
                  marginBottom: "1.6rem"
                }}
              />

              <div style={{ display: "flex", justifyContent: "flex-end", gap: "1rem" }}>
                <button
                  type="button"
                  onClick={() => closePopup(true)}
                  style={{
                    padding: "1rem 1.6rem",
                    borderRadius: "8px",
                    border: "1px solid #cbd5e1",
                    background: "#fff",
                    color: "#475569",
                    fontSize: "1.4rem",
                    fontWeight: 600,
                    cursor: "pointer"
                  }}
                >
                  {L("Plus tard", "Later")}
                </button>
                <button
                  type="submit"
                  disabled={busy}
                  style={{
                    padding: "1rem 2rem",
                    borderRadius: "8px",
                    border: "none",
                    background: "#E20713",
                    color: "#fff",
                    fontSize: "1.4rem",
                    fontWeight: 700,
                    cursor: "pointer"
                  }}
                >
                  {busy ? L("Envoi…", "Submitting…") : L("Envoyer mon avis", "Submit Review")}
                </button>
              </div>
            </form>
          )}

          {step === "thanks" && (
            <div style={{ textAlign: "center", padding: "1rem 0" }}>
              <i className="fa-solid fa-circle-check" style={{ fontSize: "4.2rem", color: "#16a34a", marginBottom: "1rem" }}></i>
              <p style={{ fontSize: "1.45rem", color: "#334155", margin: "0 0 1.8rem" }}>
                {L(
                  "Votre réservation est maintenant classée dans « Réservations Terminées » avec votre évaluation.",
                  "Your reservation is now listed under Completed Reservations along with your review."
                )}
              </p>
              <button
                type="button"
                onClick={() => closePopup(true)}
                style={{
                  padding: "1rem 2.2rem",
                  borderRadius: "8px",
                  border: "none",
                  background: "#0f172a",
                  color: "#fff",
                  fontSize: "1.4rem",
                  fontWeight: 700,
                  cursor: "pointer"
                }}
              >
                {L("Fermer", "Close")}
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export default ReservationCompletionPopup;
