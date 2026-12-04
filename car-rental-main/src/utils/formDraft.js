/**
 * 3M SERVICES — 1-Hour Form Draft Session Persistence
 * Automatically saves in-progress client form fields in localStorage
 * for up to 1 hour (3,600,000 ms) so clients can leave and resume seamlessly.
 */
const DRAFT_PREFIX = "3m_form_draft_";
export const FORM_DRAFT_TTL_MS = 60 * 60 * 1000; // 1 hour

export function loadFormDraft(key, ttlMs = FORM_DRAFT_TTL_MS) {
  try {
    const raw = localStorage.getItem(`${DRAFT_PREFIX}${key}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed.savedAt !== "number" || !parsed.data) {
      localStorage.removeItem(`${DRAFT_PREFIX}${key}`);
      return null;
    }
    if (Date.now() - parsed.savedAt > ttlMs) {
      localStorage.removeItem(`${DRAFT_PREFIX}${key}`);
      return null;
    }
    return parsed.data;
  } catch (_) {
    return null;
  }
}

export function saveFormDraft(key, data) {
  try {
    localStorage.setItem(
      `${DRAFT_PREFIX}${key}`,
      JSON.stringify({ savedAt: Date.now(), data })
    );
  } catch (_) {}
}

export function clearFormDraft(key) {
  try {
    localStorage.removeItem(`${DRAFT_PREFIX}${key}`);
  } catch (_) {}
}
