/**
 * Centralized Resend transactional email service for Express client portal API.
 * Reads RESEND_API_KEY and RESEND_FROM_EMAIL from backend environment variables only.
 * Supports responsive French (fr) and English (en) HTML + plain-text templates.
 */

let ResendCtor = null;
try {
  ({ Resend: ResendCtor } = require("resend"));
} catch (_err) {
  ResendCtor = null;
}

const DEFAULT_FROM_EMAIL = "3M Services <support@3mservice.shop>";
const DEFAULT_REPLY_TO = "support@3mservice.shop";
const COMPANY_NAME = "3M SERVICES";
const COMPANY_ADDRESS = "Yaoundé – Nouvelle Route Omnisports, Cameroun";
const COMPANY_PHONE = "+237 691 78 64 47";
const COMPANY_WEBSITE = "https://3mservice.shop";

function syncEmailLogToFlask({ email, subject, emailType, status, providerMessageId, errorMessage }) {
  try {
    const flaskUrl = new URL(process.env.FLASK_INTERNAL_URL || "http://127.0.0.1:5002");
    const http = require(flaskUrl.protocol === "https:" ? "https" : "http");
    const body = JSON.stringify({
      email,
      subject,
      email_type: emailType || "general",
      status: status || "sent",
      provider: "resend",
      provider_message_id: providerMessageId || null,
      error_message: errorMessage || null,
    });
    const headers = {
      "Content-Type": "application/json",
      "Content-Length": Buffer.byteLength(body),
    };
    if (process.env.INTERNAL_API_TOKEN) {
      headers["X-Internal-Token"] = process.env.INTERNAL_API_TOKEN;
    }
    const req = http.request(
      {
        hostname: flaskUrl.hostname,
        port: flaskUrl.port || (flaskUrl.protocol === "https:" ? 443 : 80),
        path: "/api/internal/email-log",
        method: "POST",
        headers,
        timeout: 4000,
      },
      (resp) => resp.resume()
    );
    req.on("error", () => {});
    req.on("timeout", () => req.destroy());
    req.write(body);
    req.end();
  } catch (_) {}
}

let _client = null;
let _clientKey = "";

function getResendClient() {
  const apiKey = String(process.env.RESEND_API_KEY || "").trim();
  if (!apiKey || !ResendCtor) return null;
  if (!_client || _clientKey !== apiKey) {
    _client = new ResendCtor(apiKey);
    _clientKey = apiKey;
  }
  return _client;
}

function getFromEmail() {
  return String(process.env.RESEND_FROM_EMAIL || "").trim() || DEFAULT_FROM_EMAIL;
}

function getReplyTo() {
  return String(process.env.RESEND_REPLY_TO || "").trim() || DEFAULT_REPLY_TO;
}

function normalizeLang(lang) {
  const s = String(lang || "fr").trim().toLowerCase();
  return s.startsWith("en") ? "en" : "fr";
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function buildBaseHtml({ title, body, lang = "fr", preheader = "" }) {
  const l = normalizeLang(lang);
  const year = new Date().getUTCFullYear();
  const subtitle =
    l === "en"
      ? "VIP Vehicle Rental, Executive Chauffeurs & Furnished Residences"
      : "Location de Véhicules VIP, Chauffeurs Exécutifs & Résidences Meublées";
  const rights =
    l === "en"
      ? `© ${year} ${COMPANY_NAME} · All rights reserved.`
      : `© ${year} ${COMPANY_NAME} · Tous droits réservés.`;

  return `<!DOCTYPE html>
<html lang="${l}">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1.0">
  <meta name="color-scheme" content="light">
  <title>${escapeHtml(title)}</title>
  <style>
    body{margin:0;padding:0;background-color:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#111827;}
    .preheader{display:none!important;visibility:hidden;opacity:0;color:transparent;height:0;width:0;overflow:hidden;}
    .outer{width:100%;background-color:#f4f5f7;padding:24px 12px;}
    .card{max-width:600px;margin:0 auto;background-color:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e5e7eb;box-shadow:0 6px 24px rgba(17,24,39,0.06);}
    .hdr{background:linear-gradient(135deg,#111827 0%,#7f1d1d 55%,#c92a2a 100%);padding:28px 32px;text-align:center;color:#ffffff;}
    .hdr-brand{margin:0;font-size:22px;font-weight:800;letter-spacing:0.06em;color:#ffffff;}
    .hdr-sub{margin:8px 0 0;font-size:13px;color:rgba(255,255,255,0.88);}
    .content{padding:32px;font-size:15px;line-height:1.65;color:#1f2937;}
    .content p{margin:0 0 16px;}
    .otp-box{background:#fef2f2;border:2px dashed #c92a2a;border-radius:12px;padding:18px 16px;text-align:center;font-family:'SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace;font-size:30px;font-weight:800;letter-spacing:0.28em;color:#991b1b;margin:22px 0;}
    .notice{background:#f9fafb;border-left:4px solid #c92a2a;border-radius:6px;padding:12px 14px;font-size:13px;color:#4b5563;margin:18px 0;}
    .muted{font-size:13px;color:#6b7280;line-height:1.55;}
    .ftr{background-color:#f9fafb;border-top:1px solid #e5e7eb;padding:20px 28px;text-align:center;font-size:12px;color:#6b7280;line-height:1.6;}
    .ftr a{color:#c92a2a;text-decoration:none;font-weight:600;}
    @media only screen and (max-width:620px){
      .outer{padding:12px 8px!important;}
      .hdr{padding:22px 18px!important;}
      .content{padding:22px 18px!important;}
      .otp-box{font-size:24px!important;letter-spacing:0.2em!important;}
    }
  </style>
</head>
<body>
  <span class="preheader">${escapeHtml(preheader || title)}</span>
  <div class="outer">
    <div class="card">
      <div class="hdr">
        <div class="hdr-brand">${COMPANY_NAME}</div>
        <div class="hdr-sub">${subtitle}</div>
      </div>
      <div class="content">${body}</div>
      <div class="ftr">
        <div><strong>${COMPANY_NAME}</strong> · ${COMPANY_ADDRESS}</div>
        <div>Tél. : ${COMPANY_PHONE} · <a href="${COMPANY_WEBSITE}">3mservice.shop</a></div>
        <div style="margin-top:6px;">${rights}</div>
      </div>
    </div>
  </div>
</body>
</html>`;
}

async function sendTransactionalEmail({ to, subject, html, text, tags, emailType = "general" }) {
  const recipient = String(to || "").trim();
  if (!recipient || !recipient.includes("@")) {
    return { ok: false, id: null, error: "Invalid recipient email" };
  }

  const client = getResendClient();
  if (!client) {
    const err = !ResendCtor
      ? "Resend SDK not installed in Express runtime"
      : "RESEND_API_KEY is not configured";
    console.error(`[RESEND] ${err} (to=${recipient}, subject=${subject})`);
    syncEmailLogToFlask({ email: recipient, subject, emailType, status: "failed", errorMessage: err });
    return { ok: false, id: null, error: err };
  }

  const from = getFromEmail();
  const replyTo = getReplyTo();
  try {
    const payload = {
      from,
      to: [recipient],
      subject,
      html,
      text,
      replyTo,
    };
    if (Array.isArray(tags) && tags.length) {
      payload.tags = tags;
    }

    const { data, error } = await client.emails.send(payload);
    if (error) {
      const msg = error.message || JSON.stringify(error);
      console.error(`[RESEND] Delivery error to=${recipient} subject="${subject}": ${msg}`);
      syncEmailLogToFlask({ email: recipient, subject, emailType, status: "failed", errorMessage: msg });
      return { ok: false, id: null, error: msg };
    }
    const id = data && data.id ? data.id : null;
    console.log(`[RESEND] Delivered to=${recipient} subject="${subject}" id=${id}`);
    syncEmailLogToFlask({ email: recipient, subject, emailType, status: "sent", providerMessageId: id });
    return { ok: true, id, error: null };
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    console.error(`[RESEND] Exception sending to=${recipient} subject="${subject}": ${msg}`);
    syncEmailLogToFlask({ email: recipient, subject, emailType, status: "failed", errorMessage: msg });
    return { ok: false, id: null, error: msg };
  }
}

async function sendVerificationOtpEmail({ to, name, code, lang = "fr", expiresMinutes = 15 }) {
  const l = normalizeLang(lang);
  const safeName = escapeHtml(name || (l === "en" ? "Customer" : "Client"));
  const safeCode = escapeHtml(code);

  const subject =
    l === "en"
      ? "Verify your email address – 3M SERVICES"
      : "Vérifiez votre adresse e-mail – 3M SERVICES";

  const body =
    l === "en"
      ? `<p>Hello <strong>${safeName}</strong>,</p>
         <p>Thank you for creating your <strong>3M SERVICES</strong> VIP account. Enter the verification code below to confirm your email address:</p>
         <div class="otp-box">${safeCode}</div>
         <div class="notice">This code expires in <strong>${expiresMinutes} minutes</strong> and can only be used once. Never share it with anyone.</div>
         <p class="muted">If you did not create an account on 3M SERVICES, you can safely ignore this email.</p>`
      : `<p>Bonjour <strong>${safeName}</strong>,</p>
         <p>Merci pour la création de votre compte VIP <strong>3M SERVICES</strong>. Saisissez le code ci-dessous pour confirmer votre adresse e-mail :</p>
         <div class="otp-box">${safeCode}</div>
         <div class="notice">Ce code expire dans <strong>${expiresMinutes} minutes</strong> et est à usage unique. Ne le partagez avec personne.</div>
         <p class="muted">Si vous n'êtes pas à l'origine de cette inscription, vous pouvez ignorer cet e-mail en toute sécurité.</p>`;

  const text =
    l === "en"
      ? `Hello ${name || "Customer"},\n\nYour 3M SERVICES verification code is: ${code}\nThis code expires in ${expiresMinutes} minutes.\n\n— 3M SERVICES (${COMPANY_WEBSITE})`
      : `Bonjour ${name || "Client"},\n\nVotre code de vérification 3M SERVICES est : ${code}\nCe code expire dans ${expiresMinutes} minutes.\n\n— 3M SERVICES (${COMPANY_WEBSITE})`;

  return sendTransactionalEmail({
    to,
    subject,
    html: buildBaseHtml({ title: subject, body, lang: l, preheader: `Code: ${code}` }),
    text,
    tags: [{ name: "category", value: "client_email_verification" }],
    emailType: "registration_verification",
  });
}

async function sendPasswordResetOtpEmail({ to, name, code, lang = "fr", expiresMinutes = 30 }) {
  const l = normalizeLang(lang);
  const safeName = escapeHtml(name || (l === "en" ? "Customer" : "Client"));
  const safeCode = escapeHtml(code);

  const subject =
    l === "en"
      ? "Password reset code – 3M SERVICES"
      : "Code de réinitialisation de mot de passe – 3M SERVICES";

  const body =
    l === "en"
      ? `<p>Hello <strong>${safeName}</strong>,</p>
         <p>We received a request to reset the password for your <strong>3M SERVICES</strong> account. Use the verification code below:</p>
         <div class="otp-box">${safeCode}</div>
         <div class="notice">This code expires in <strong>${expiresMinutes} minutes</strong> and can only be used once.</div>
         <p class="muted">If you did not request a password reset, please ignore this email — your password will remain unchanged.</p>`
      : `<p>Bonjour <strong>${safeName}</strong>,</p>
         <p>Nous avons reçu une demande de réinitialisation du mot de passe de votre compte <strong>3M SERVICES</strong>. Utilisez le code ci-dessous :</p>
         <div class="otp-box">${safeCode}</div>
         <div class="notice">Ce code expire dans <strong>${expiresMinutes} minutes</strong> et est à usage unique.</div>
         <p class="muted">Si vous n'avez pas demandé cette réinitialisation, ignorez cet e-mail : votre mot de passe reste inchangé.</p>`;

  const text =
    l === "en"
      ? `Hello ${name || "Customer"},\n\nYour 3M SERVICES password reset code is: ${code}\nThis code expires in ${expiresMinutes} minutes.\n\n— 3M SERVICES (${COMPANY_WEBSITE})`
      : `Bonjour ${name || "Client"},\n\nVotre code de réinitialisation de mot de passe 3M SERVICES est : ${code}\nCe code expire dans ${expiresMinutes} minutes.\n\n— 3M SERVICES (${COMPANY_WEBSITE})`;

  return sendTransactionalEmail({
    to,
    subject,
    html: buildBaseHtml({ title: subject, body, lang: l, preheader: `Code: ${code}` }),
    text,
    tags: [{ name: "category", value: "client_password_reset" }],
    emailType: "password_reset",
  });
}

async function sendPasswordChangedEmail({ to, name, lang = "fr" }) {
  const l = normalizeLang(lang);
  const safeName = escapeHtml(name || (l === "en" ? "Customer" : "Client"));
  const nowStr = new Date().toISOString().replace("T", " ").slice(0, 16) + " UTC";
  const subject =
    l === "en"
      ? "Your password has been changed – 3M SERVICES"
      : "Votre mot de passe a été modifié – 3M SERVICES";
  const body =
    l === "en"
      ? `<p>Hello <strong>${safeName}</strong>,</p>
         <p>The password for your <strong>3M SERVICES</strong> account was successfully updated on <strong>${nowStr}</strong>.</p>
         <div class="notice">For your security, other active sessions have been signed out.</div>
         <p class="muted">If you did not make this change, contact us immediately at support@3mservice.shop.</p>`
      : `<p>Bonjour <strong>${safeName}</strong>,</p>
         <p>Le mot de passe de votre compte <strong>3M SERVICES</strong> a été modifié avec succès le <strong>${nowStr}</strong>.</p>
         <div class="notice">Par mesure de sécurité, vos autres sessions actives ont été déconnectées.</div>
         <p class="muted">Si vous n'êtes pas à l'origine de cette modification, contactez immédiatement support@3mservice.shop.</p>`;
  const text =
    l === "en"
      ? `Hello ${name || "Customer"},\n\nYour 3M SERVICES password was updated on ${nowStr}. If you did not do this, contact support@3mservice.shop.`
      : `Bonjour ${name || "Client"},\n\nVotre mot de passe 3M SERVICES a été modifié le ${nowStr}. Si ce n'est pas vous, contactez support@3mservice.shop.`;

  return sendTransactionalEmail({
    to,
    subject,
    html: buildBaseHtml({ title: subject, body, lang: l }),
    text,
    tags: [{ name: "category", value: "password_changed" }],
    emailType: "password_changed",
  });
}

module.exports = {
  sendTransactionalEmail,
  sendVerificationOtpEmail,
  sendPasswordResetOtpEmail,
  sendPasswordChangedEmail,
};
