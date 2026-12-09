/**
 * 3M SERVICES — Automatic Phone Number Indicative (+237 default) & Auto-Separation.
 *
 * Examples:
 *   "691786447"      -> "+237 691 78 64 47"
 *   "237691786447"   -> "+237 691 78 64 47"
 *   "+237691786447"  -> "+237 691 78 64 47"
 *   "+33612345678"   -> "+33 6 12 34 56 78"
 *   "+15551234567"   -> "+1 555 123 4567"
 *   "+24177123456"   -> "+241 77 12 34 56"
 */

const THREE_DIGIT_CODES = [
  "237", "241", "242", "243", "235", "236", "240",
  "225", "221", "228", "229", "226", "223", "224",
  "234", "233", "212", "213", "216", "250", "254", "255"
];

const TWO_DIGIT_CODES = [
  "33", "32", "41", "44", "49", "39", "34", "31", "27", "20"
];

function groupByPattern(digits, pattern) {
  const parts = [];
  let idx = 0;
  for (let i = 0; i < pattern.length && idx < digits.length; i++) {
    const size = pattern[i];
    parts.push(digits.slice(idx, idx + size));
    idx += size;
  }
  while (idx < digits.length) {
    parts.push(digits.slice(idx, idx + 2));
    idx += 2;
  }
  return parts.join(" ");
}

export function formatPhoneNumber(rawValue, options = {}) {
  if (rawValue === null || rawValue === undefined) return "";
  const raw = String(rawValue);
  const trimmed = raw.trim();
  if (!trimmed) return "";

  const isDeleting = Boolean(options.isDeleting);

  // Allow user to clear when backspacing down to bare indicative
  if (isDeleting && /^(\+?2?3?7?\s*|\+\s*)$/.test(trimmed)) {
    return trimmed === "+" ? "+" : "";
  }

  // Keep bare '+' while user starts typing an international indicative
  if (trimmed === "+") return "+";

  // Normalize leading '00' to '+'
  const hasPlus = trimmed.startsWith("+") || trimmed.startsWith("00");
  let digits = trimmed.replace(/\D/g, "");
  if (trimmed.startsWith("00")) {
    digits = digits.slice(2);
  }
  if (!digits) return hasPlus ? "+" : "";

  // Case 1: Explicit international prefix (+ or 00)
  if (hasPlus) {
    // Wait while typing 1-3 digits of indicative
    if (digits.length <= 3) {
      return "+" + digits;
    }

    // Cameroon +237
    if (digits.startsWith("237")) {
      const rest = digits.slice(3, 12);
      if (!rest) return "+237";
      return "+237 " + groupByPattern(rest, [3, 2, 2, 2]);
    }

    // North America +1
    if (digits.startsWith("1")) {
      const rest = digits.slice(1, 11);
      return "+1 " + groupByPattern(rest, [3, 3, 4]);
    }

    // Known 3-digit African/regional codes
    const code3 = THREE_DIGIT_CODES.find((c) => digits.startsWith(c));
    if (code3) {
      const rest = digits.slice(3, 13);
      return "+" + code3 + (rest ? " " + groupByPattern(rest, [2, 2, 2, 2, 2]) : "");
    }

    // Known 2-digit European/international codes
    const code2 = TWO_DIGIT_CODES.find((c) => digits.startsWith(c));
    if (code2) {
      const rest = digits.slice(2, 12);
      if (code2 === "33") {
        return "+33 " + groupByPattern(rest, [1, 2, 2, 2, 2]);
      }
      return "+" + code2 + (rest ? " " + groupByPattern(rest, [3, 2, 2, 2]) : "");
    }

    // Generic international fallback: 3-digit indicative + pairs
    const cc = digits.slice(0, 3);
    const rest = digits.slice(3, 15);
    return "+" + cc + (rest ? " " + groupByPattern(rest, [3, 2, 2, 2]) : "");
  }

  // Case 2: No leading '+' — if user typed 237 followed by local digits
  if (digits.startsWith("237") && digits.length >= 6) {
    const rest = digits.slice(3, 12);
    return "+237 " + groupByPattern(rest, [3, 2, 2, 2]);
  }

  // Case 3: Local Cameroon number (default indicative +237)
  const local = digits.slice(0, 9);
  return "+237 " + groupByPattern(local, [3, 2, 2, 2]);
}

function isPhoneInput(el) {
  if (!el || el.tagName !== "INPUT") return false;
  if (el.hasAttribute("data-no-phone-format")) return false;
  const type = (el.getAttribute("type") || "text").toLowerCase();
  if (["email", "password", "hidden", "search", "number", "date", "time", "file", "checkbox", "radio"].includes(type)) {
    return false;
  }
  if (type === "tel" || el.hasAttribute("data-phone-format")) return true;
  const hay = `${el.name || ""} ${el.id || ""} ${el.placeholder || ""} ${el.getAttribute("aria-label") || ""}`.toLowerCase();
  if (/(phone|t[eé]l[eé]?phone|whatsapp|mobile|num[eé]ro\s+de\s+t[eé]l|\+237|6xx)/i.test(hay)) {
    return true;
  }
  return false;
}

let _installed = false;
let _formattingGuard = false;

export function installGlobalPhoneFormatter() {
  if (_installed || typeof window === "undefined" || typeof document === "undefined") return;
  _installed = true;

  const nativeSetter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    "value"
  )?.set;

  function applyFormat(el, isDeleting) {
    if (_formattingGuard || !isPhoneInput(el)) return;
    const current = el.value;
    if (!current) return;
    const formatted = formatPhoneNumber(current, { isDeleting });
    if (formatted !== current) {
      _formattingGuard = true;
      try {
        if (nativeSetter) {
          nativeSetter.call(el, formatted);
        } else {
          el.value = formatted;
        }
        el.dispatchEvent(new Event("input", { bubbles: true }));
      } finally {
        _formattingGuard = false;
      }
    }
  }

  document.addEventListener("input", (e) => {
    const el = e.target;
    if (!isPhoneInput(el)) return;
    const isDeleting = e.inputType === "deleteContentBackward" || e.inputType === "deleteContentForward";
    applyFormat(el, isDeleting);
  }, true);

  document.addEventListener("blur", (e) => {
    const el = e.target;
    if (!isPhoneInput(el)) return;
    applyFormat(el, false);
  }, true);
}
