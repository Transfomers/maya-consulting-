import { API_BASE } from "../config/api";
import { getCurrentClient } from "./customerAccounts";

const PROMO_STORAGE_KEY = "3m_active_client_promo";

const EMPTY_PROMO = {
  isPromoActive: false,
  promoDiscount: 0,
  promoLabel: "",
  promoExpiresAt: null
};

export function normalizePromo(raw) {
  if (!raw || !raw.isPromoActive || !(Number(raw.promoDiscount) > 0)) {
    return { ...EMPTY_PROMO };
  }
  if (raw.promoExpiresAt && Date.parse(raw.promoExpiresAt) < Date.now()) {
    return { ...EMPTY_PROMO };
  }
  const disc = Math.min(90, Math.max(1, Math.round(Number(raw.promoDiscount) || 0)));
  return {
    isPromoActive: true,
    promoDiscount: disc,
    promoLabel: String(raw.promoLabel || `Promo VIP -${disc}%`),
    promoExpiresAt: raw.promoExpiresAt || null
  };
}

export function getCachedClientPromo() {
  try {
    const raw = localStorage.getItem(PROMO_STORAGE_KEY);
    if (!raw) return { ...EMPTY_PROMO };
    return normalizePromo(JSON.parse(raw));
  } catch (_) {
    return { ...EMPTY_PROMO };
  }
}

export function setCachedClientPromo(raw) {
  const promo = normalizePromo(raw);
  try {
    localStorage.setItem(PROMO_STORAGE_KEY, JSON.stringify(promo));
  } catch (_) {}
  try {
    window.__3M_CLIENT_PROMO__ = promo;
    window.dispatchEvent(new CustomEvent("3m-client-promo-updated", { detail: promo }));
  } catch (_) {}
  return promo;
}

export async function fetchClientPromoStatus() {
  try {
    const client = getCurrentClient();
    let guest = {};
    try {
      guest = JSON.parse(localStorage.getItem("3m_guest_contact_info") || "{}");
    } catch (_) {}
    const guestId = localStorage.getItem("3m_chat_guest_id") || "";

    const accountNumber = client?.accountNumber || client?.id || "";
    const email = client?.email || guest?.email || "";
    const phone = client?.phone || guest?.phone || "";
    const clientId = accountNumber || guestId || "";

    if (!clientId && !email && !phone) {
      return setCachedClientPromo(EMPTY_PROMO);
    }

    const params = new URLSearchParams();
    if (clientId) params.set("clientId", clientId);
    if (accountNumber) params.set("accountNumber", accountNumber);
    if (email) params.set("email", email);
    if (phone) params.set("phone", phone);

    const res = await fetch(`${API_BASE}/clients/promo-status?${params.toString()}`);
    if (!res.ok) return getCachedClientPromo();
    const data = await res.json();
    return setCachedClientPromo(data);
  } catch (_) {
    return getCachedClientPromo();
  }
}

export function applyPromoDiscount(amount, promo) {
  const numeric = Number(amount) || 0;
  const active = normalizePromo(promo);
  if (!active.isPromoActive || numeric <= 0) {
    return {
      applied: false,
      original: numeric,
      discountPct: 0,
      discountAmount: 0,
      finalAmount: numeric,
      label: ""
    };
  }
  const discountAmount = Math.round((numeric * active.promoDiscount) / 100);
  const finalAmount = Math.max(0, numeric - discountAmount);
  return {
    applied: true,
    original: numeric,
    discountPct: active.promoDiscount,
    discountAmount,
    finalAmount,
    label: active.promoLabel
  };
}
