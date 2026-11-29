/**
 * 3M SERVICES — Privacy-Conscious Visitor Recognition & Identity Enrichment Client
 * - First-party session/cookie recognition (zero invasive browser fingerprinting)
 * - Minimal technical metadata only (language, timezone)
 * - Progressive voluntary enrichment & OTP verification helpers
 * - Secure account linking on authentication (email/password or Google OAuth)
 */
import { API_BASE } from "../config/api";

const VISITOR_STORAGE_KEY = "3m_visitor_profile_v1";

export function getStoredVisitorProfile() {
  try {
    const raw = localStorage.getItem(VISITOR_STORAGE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

function saveVisitorProfile(profile) {
  if (!profile) return;
  try {
    localStorage.setItem(VISITOR_STORAGE_KEY, JSON.stringify(profile));
    window.dispatchEvent(new CustomEvent("3m-visitor-updated", { detail: profile }));
  } catch (_) {}
}

export async function recognizeVisitor(page = window.location.pathname) {
  try {
    const stored = getStoredVisitorProfile();
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "Africa/Douala";
    const lang = (navigator.language || "fr").slice(0, 10);
    const res = await fetch(`${API_BASE}/visitors/recognize`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        visitorId: stored?.visitorId || "",
        page,
        deviceMetadata: { timezone: tz, language: lang },
      }),
    });
    if (!res.ok) return stored;
    const data = await res.json();
    if (data && data.profile) {
      saveVisitorProfile(data.profile);
      return data.profile;
    }
  } catch (_) {}
  return getStoredVisitorProfile();
}

export async function enrichVisitorIdentity(fields = {}) {
  const stored = getStoredVisitorProfile();
  const res = await fetch(`${API_BASE}/visitors/enrich`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      visitorId: stored?.visitorId || "",
      ...fields,
    }),
  });
  const data = await res.json();
  if (res.ok && data.profile) {
    saveVisitorProfile(data.profile);
  }
  return data;
}

export async function respondToVisitorSuggestion(suggestionId, action, editedValue = "") {
  const stored = getStoredVisitorProfile();
  const res = await fetch(`${API_BASE}/visitors/attributes/respond`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      visitorId: stored?.visitorId || "",
      suggestionId,
      action,
      editedValue,
    }),
  });
  const data = await res.json();
  if (res.ok && data.profile) {
    saveVisitorProfile(data.profile);
  }
  return data;
}

export async function requestVisitorPhoneOtp(phone) {
  const stored = getStoredVisitorProfile();
  const res = await fetch(`${API_BASE}/visitors/otp/request`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      visitorId: stored?.visitorId || "",
      phone,
    }),
  });
  return res.json();
}

export async function verifyVisitorPhoneOtp(code) {
  const stored = getStoredVisitorProfile();
  const res = await fetch(`${API_BASE}/visitors/otp/verify`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      visitorId: stored?.visitorId || "",
      code,
    }),
  });
  const data = await res.json();
  if (res.ok && data.profile) {
    saveVisitorProfile(data.profile);
  }
  return data;
}

export async function linkVisitorToAuthenticatedAccount(account) {
  if (!account || (!account.accountNumber && !account.id)) return null;
  const stored = getStoredVisitorProfile();
  if (!stored?.visitorId) {
    await recognizeVisitor();
  }
  const latest = getStoredVisitorProfile();
  if (!latest?.visitorId) return null;

  try {
    const res = await fetch(`${API_BASE}/visitors/link-account`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        visitorId: latest.visitorId,
        accountNumber: account.accountNumber || account.id,
        email: account.googleEmail || account.email || "",
        name: account.fullName || account.name || "",
        phone: account.phone || "",
        avatar: account.avatar || account.photoURL || "",
        provider: account.provider || "email",
      }),
    });
    const data = await res.json();
    if (res.ok && data.profile) {
      saveVisitorProfile(data.profile);
      return data.profile;
    }
  } catch (_) {}
  return null;
}
