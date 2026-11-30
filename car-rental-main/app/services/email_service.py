"""Centralized transactional email service for 3M SERVICES.

Primary transport: Resend (official Python SDK) configured via backend environment
variables ``RESEND_API_KEY`` and ``RESEND_FROM_EMAIL``.
Optional fallback: Flask-Mail SMTP when ``RESEND_API_KEY`` is unset and
``MAIL_PASSWORD`` is configured.

Includes:
- Safe bilingual (FR/EN) responsive template engine with database overrides
- EmailLog persistence with provider message ID & real delivery statuses
- Svix-verified Resend webhook processor (sent / delivered / bounced / failed)
"""
import base64
import hashlib
import hmac
import html as _html
import logging
import os
import re
import time
from datetime import datetime

from flask_mail import Message
from sqlalchemy import inspect as sa_inspect, text as sa_text
from app import db, mail

try:
    import resend
except ImportError:  # pragma: no cover - installed in production container
    resend = None

logger = logging.getLogger(__name__)

DEFAULT_FROM_EMAIL = "3M Services <support@3mservice.shop>"
DEFAULT_REPLY_TO = "support@3mservice.shop"
COMPANY_NAME = "3M SERVICES"
COMPANY_ADDRESS = "Yaoundé – Nouvelle Route Omnisports, Cameroun"
COMPANY_PHONE = "+237 691 78 64 47"
COMPANY_WEBSITE = "https://3mservice.shop"

# ── Schema migration helper ──────────────────────────────────────────────────

def ensure_email_schema(engine=None):
    """Safely create email_template & email_notification_outbox tables and add new columns if missing."""
    eng = engine or db.engine
    try:
        from app.models import EmailNotificationOutbox, EmailTemplate
        EmailTemplate.__table__.create(bind=eng, checkfirst=True)
        EmailNotificationOutbox.__table__.create(bind=eng, checkfirst=True)
        inspector = sa_inspect(eng)
        tables = inspector.get_table_names()
        if "email_log" in tables:
            existing = {c["name"] for c in inspector.get_columns("email_log")}
            alters = []
            if "email_type" not in existing:
                alters.append("ALTER TABLE email_log ADD COLUMN email_type VARCHAR(60) DEFAULT 'general'")
            if "provider" not in existing:
                alters.append("ALTER TABLE email_log ADD COLUMN provider VARCHAR(30) DEFAULT 'resend'")
            if "provider_message_id" not in existing:
                alters.append("ALTER TABLE email_log ADD COLUMN provider_message_id VARCHAR(120)")
            if "reference" not in existing:
                alters.append("ALTER TABLE email_log ADD COLUMN reference VARCHAR(80)")
            if "webhook_events_json" not in existing:
                alters.append("ALTER TABLE email_log ADD COLUMN webhook_events_json TEXT")
            if "updated_at" not in existing:
                alters.append("ALTER TABLE email_log ADD COLUMN updated_at DATETIME")
            if alters:
                with eng.begin() as conn:
                    for stmt in alters:
                        conn.execute(sa_text(stmt))
                logger.info("[EMAIL SCHEMA] Applied %d migration(s) to email_log", len(alters))
        if "email_template" in tables:
            tpl_cols = {c["name"] for c in inspector.get_columns("email_template")}
            if "is_active" not in tpl_cols:
                with eng.begin() as conn:
                    conn.execute(sa_text("ALTER TABLE email_template ADD COLUMN is_active BOOLEAN DEFAULT 1 NOT NULL"))
    except Exception as exc:
        logger.error("[EMAIL SCHEMA] Migration warning: %s", exc)


# ── Default Bilingual Template Catalog (7 types × FR/EN) ─────────────────────

TEMPLATE_META = {
    "registration_verification": {
        "label_fr": "Vérification d'inscription",
        "label_en": "Registration Verification",
        "variables": ["name", "otp_code", "expires_minutes"],
        "sample": {"name": "Jean Dupont", "otp_code": "482910", "expires_minutes": "15"},
    },
    "otp_verification": {
        "label_fr": "Vérification OTP",
        "label_en": "OTP Verification",
        "variables": ["name", "otp_code", "expires_minutes"],
        "sample": {"name": "Marie Claire", "otp_code": "739205", "expires_minutes": "10"},
    },
    "password_reset": {
        "label_fr": "Réinitialisation mot de passe",
        "label_en": "Password Reset",
        "variables": ["name", "otp_code", "reset_link", "expires_minutes"],
        "sample": {"name": "Jean Dupont", "otp_code": "615492", "reset_link": "https://3mservice.shop/client/reset-password", "expires_minutes": "30"},
    },
    "password_changed": {
        "label_fr": "Mot de passe modifié",
        "label_en": "Password Changed",
        "variables": ["name", "date"],
        "sample": {"name": "Jean Dupont", "date": "30/11/2026 15:30 UTC"},
    },
    "admin_invitation": {
        "label_fr": "Invitation administrateur",
        "label_en": "Administrator Invitation",
        "variables": ["name", "invite_link", "validity"],
        "sample": {"name": "Paul Manager", "invite_link": "https://3mservice.shop/auth/setup-password/1/sample-token", "validity": "72 heures"},
    },
    "booking_confirmation": {
        "label_fr": "Confirmation de réservation",
        "label_en": "Booking Confirmation",
        "variables": ["name", "reference", "vehicle", "amount", "date"],
        "sample": {"name": "Jean Dupont", "reference": "3M-2026-0042", "vehicle": "Toyota Prado TXL VIP", "amount": "120 000 FCFA", "date": "02/12/2026 09:00"},
    },
    "payment_confirmation": {
        "label_fr": "Confirmation de paiement",
        "label_en": "Payment Confirmation",
        "variables": ["name", "reference", "amount", "method"],
        "sample": {"name": "Jean Dupont", "reference": "PAY-2026-0891", "amount": "120 000 FCFA", "method": "Orange Money"},
    },
}

DEFAULT_TEMPLATES = {
    ("registration_verification", "fr"): {
        "subject": "Vérifiez votre adresse e-mail – 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Merci pour la création de votre compte VIP <strong>3M SERVICES</strong>. "
            "Saisissez le code ci-dessous pour confirmer votre adresse e-mail :</p>"
            "<div class=\"otp-box\">{{otp_code}}</div>"
            "<div class=\"notice\">Ce code expire dans <strong>{{expires_minutes}} minutes</strong> et est à usage unique. Ne le partagez avec personne.</div>"
            "<p class=\"muted\">Si vous n'êtes pas à l'origine de cette inscription, ignorez cet e-mail.</p>"
        ),
    },
    ("registration_verification", "en"): {
        "subject": "Verify your email address – 3M SERVICES",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>Thank you for creating your <strong>3M SERVICES</strong> VIP account. "
            "Enter the verification code below to confirm your email address:</p>"
            "<div class=\"otp-box\">{{otp_code}}</div>"
            "<div class=\"notice\">This code expires in <strong>{{expires_minutes}} minutes</strong> and can only be used once. Never share it with anyone.</div>"
            "<p class=\"muted\">If you did not create this account, you can safely ignore this email.</p>"
        ),
    },
    ("otp_verification", "fr"): {
        "subject": "Votre code de vérification – 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Utilisez le code de sécurité à usage unique ci-dessous sur <strong>3M SERVICES</strong> :</p>"
            "<div class=\"otp-box\">{{otp_code}}</div>"
            "<div class=\"notice\">Ce code expire dans <strong>{{expires_minutes}} minutes</strong>.</div>"
            "<p class=\"muted\">Si vous n'avez pas demandé ce code, ignorez cet e-mail.</p>"
        ),
    },
    ("otp_verification", "en"): {
        "subject": "Your verification code – 3M SERVICES",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>Use the one-time security code below on <strong>3M SERVICES</strong>:</p>"
            "<div class=\"otp-box\">{{otp_code}}</div>"
            "<div class=\"notice\">This code expires in <strong>{{expires_minutes}} minutes</strong>.</div>"
            "<p class=\"muted\">If you did not request this code, please ignore this email.</p>"
        ),
    },
    ("password_reset", "fr"): {
        "subject": "Réinitialisation de votre mot de passe – 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Nous avons reçu une demande de réinitialisation du mot de passe de votre compte <strong>3M SERVICES</strong>.</p>"
            "<div class=\"otp-box\">{{otp_code}}</div>"
            "<div class=\"btn-wrap\"><a class=\"btn\" href=\"{{reset_link}}\">Réinitialiser mon mot de passe</a></div>"
            "<div class=\"notice\">Valable pendant <strong>{{expires_minutes}} minutes</strong> (usage unique).</div>"
            "<p class=\"muted\">Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail : votre mot de passe reste inchangé.</p>"
        ),
    },
    ("password_reset", "en"): {
        "subject": "Reset your password – 3M SERVICES",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>We received a request to reset the password for your <strong>3M SERVICES</strong> account.</p>"
            "<div class=\"otp-box\">{{otp_code}}</div>"
            "<div class=\"btn-wrap\"><a class=\"btn\" href=\"{{reset_link}}\">Reset my password</a></div>"
            "<div class=\"notice\">Valid for <strong>{{expires_minutes}} minutes</strong> (single use).</div>"
            "<p class=\"muted\">If you did not request a password reset, ignore this email — your password remains unchanged.</p>"
        ),
    },
    ("password_changed", "fr"): {
        "subject": "Votre mot de passe a été modifié – 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Le mot de passe de votre compte <strong>3M SERVICES</strong> a été modifié avec succès le <strong>{{date}}</strong>.</p>"
            "<div class=\"notice\">Par mesure de sécurité, toutes vos autres sessions actives ont été déconnectées.</div>"
            "<p class=\"muted\">Si vous n'êtes pas à l'origine de cette modification, contactez immédiatement notre support à support@3mservice.shop.</p>"
        ),
    },
    ("password_changed", "en"): {
        "subject": "Your password has been changed – 3M SERVICES",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>The password for your <strong>3M SERVICES</strong> account was successfully updated on <strong>{{date}}</strong>.</p>"
            "<div class=\"notice\">For your security, all other active sessions have been signed out.</div>"
            "<p class=\"muted\">If you did not make this change, contact our support team immediately at support@3mservice.shop.</p>"
        ),
    },
    ("admin_invitation", "fr"): {
        "subject": "Votre accès administrateur 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Un compte administrateur <strong>3M SERVICES</strong> vient d'être créé pour vous par le Super Administrateur.</p>"
            "<div class=\"btn-wrap\"><a class=\"btn\" href=\"{{invite_link}}\">Choisir mon mot de passe</a></div>"
            "<div class=\"notice\">Ce lien sécurisé à usage unique est valable pendant <strong>{{validity}}</strong>.</div>"
            "<p class=\"muted\">Lien direct :<br>{{invite_link}}</p>"
        ),
    },
    ("admin_invitation", "en"): {
        "subject": "Your 3M SERVICES Administrator Invitation",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>A <strong>3M SERVICES</strong> administrator account has been created for you by the Super Admin.</p>"
            "<div class=\"btn-wrap\"><a class=\"btn\" href=\"{{invite_link}}\">Set my password</a></div>"
            "<div class=\"notice\">This secure one-time link is valid for <strong>{{validity}}</strong>.</div>"
            "<p class=\"muted\">Direct link:<br>{{invite_link}}</p>"
        ),
    },
    ("booking_confirmation", "fr"): {
        "subject": "Confirmation de réservation VIP – 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Votre réservation <strong>3M SERVICES</strong> est <strong style=\"color:#059669;\">confirmée</strong>.</p>"
            "<div class=\"ref-box\">RÉFÉRENCE : {{reference}}</div>"
            "<table class=\"info\"><tr><td>Véhicule</td><td><strong>{{vehicle}}</strong></td></tr>"
            "<tr><td>Date</td><td>{{date}}</td></tr><tr><td>Montant</td><td><strong>{{amount}}</strong></td></tr></table>"
            "<div class=\"btn-wrap\"><a class=\"btn\" href=\"https://3mservice.shop/account/bookings\">Consulter ma réservation</a></div>"
        ),
    },
    ("booking_confirmation", "en"): {
        "subject": "VIP Booking Confirmation – 3M SERVICES",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>Your <strong>3M SERVICES</strong> reservation is <strong style=\"color:#059669;\">confirmed</strong>.</p>"
            "<div class=\"ref-box\">REFERENCE: {{reference}}</div>"
            "<table class=\"info\"><tr><td>Vehicle</td><td><strong>{{vehicle}}</strong></td></tr>"
            "<tr><td>Date</td><td>{{date}}</td></tr><tr><td>Total Amount</td><td><strong>{{amount}}</strong></td></tr></table>"
            "<div class=\"btn-wrap\"><a class=\"btn\" href=\"https://3mservice.shop/account/bookings\">View my booking</a></div>"
        ),
    },
    ("payment_confirmation", "fr"): {
        "subject": "Confirmation de paiement – 3M SERVICES",
        "body_html": (
            "<p>Bonjour <strong>{{name}}</strong>,</p>"
            "<p>Votre paiement a bien été reçu et validé par <strong>3M SERVICES</strong>.</p>"
            "<table class=\"info\"><tr><td>Référence</td><td><strong>{{reference}}</strong></td></tr>"
            "<tr><td>Montant</td><td><strong>{{amount}}</strong></td></tr>"
            "<tr><td>Moyen de paiement</td><td>{{method}}</td></tr></table>"
            "<p>Merci pour votre confiance.</p>"
        ),
    },
    ("payment_confirmation", "en"): {
        "subject": "Payment Confirmation – 3M SERVICES",
        "body_html": (
            "<p>Hello <strong>{{name}}</strong>,</p>"
            "<p>Your payment has been received and confirmed by <strong>3M SERVICES</strong>.</p>"
            "<table class=\"info\"><tr><td>Reference</td><td><strong>{{reference}}</strong></td></tr>"
            "<tr><td>Amount</td><td><strong>{{amount}}</strong></td></tr>"
            "<tr><td>Payment Method</td><td>{{method}}</td></tr></table>"
            "<p>Thank you for choosing 3M SERVICES.</p>"
        ),
    },
}


def sanitize_template_html(raw_html: str) -> str:
    """Strip unsafe script tags, javascript: URLs, and inline event handlers server-side."""
    if not raw_html:
        return ""
    cleaned = re.sub(r"<\s*(script|iframe|object|embed|form)[^>]*>.*?<\s*/\s*\1\s*>", "", raw_html, flags=re.I | re.S)
    cleaned = re.sub(r"<\s*(script|iframe|object|embed|form)[^>]*/?\s*>", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", cleaned, flags=re.I)
    cleaned = re.sub(r"javascript\s*:", "", cleaned, flags=re.I)
    return cleaned.strip()


def validate_template_variables(slug: str, subject: str, body_html: str) -> list:
    """Validate that only allowed {{variable}} placeholders are used for a template."""
    allowed = set(TEMPLATE_META.get(slug, {}).get("variables", []))
    found = set(re.findall(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", f"{subject or ''} {body_html or ''}"))
    unknown = sorted(found - allowed)
    return unknown


def interpolate_template(text_or_html: str, variables: dict, escape_values: bool = True) -> str:
    """Safely replace {{key}} placeholders without Jinja evaluation."""
    if not text_or_html:
        return ""

    def _replace(match):
        key = match.group(1)
        if key not in variables:
            return match.group(0)
        val = str(variables.get(key, ""))
        return _html.escape(val) if escape_values else val

    return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", _replace, text_or_html)


def get_template_content(slug: str, lang: str = "fr") -> dict:
    """Load saved DB override for (slug, lang) or fall back to DEFAULT_TEMPLATES."""
    lang = _normalize_lang(lang)
    default_tpl = DEFAULT_TEMPLATES.get((slug, lang)) or DEFAULT_TEMPLATES.get((slug, "fr")) or {
        "subject": "3M SERVICES",
        "body_html": "<p>Notification 3M SERVICES</p>",
    }
    try:
        from app.models import EmailTemplate
        row = EmailTemplate.query.filter_by(slug=slug, lang=lang).first()
        if row:
            return {
                "slug": slug,
                "lang": lang,
                "subject": row.subject,
                "body_html": row.body_html,
                "body_text": row.body_text or "",
                "is_custom": True,
                "updated_at": row.updated_at,
            }
    except Exception:
        pass
    return {
        "slug": slug,
        "lang": lang,
        "subject": default_tpl["subject"],
        "body_html": default_tpl["body_html"],
        "body_text": "",
        "is_custom": False,
        "updated_at": None,
    }


def render_template_preview(slug: str, lang: str = "fr", subject_override: str = None, body_override: str = None) -> dict:
    """Render full branded HTML preview for Super Admin template editor."""
    lang = _normalize_lang(lang)
    tpl = get_template_content(slug, lang)
    subject = subject_override if subject_override is not None else tpl["subject"]
    body_raw = sanitize_template_html(body_override) if body_override is not None else tpl["body_html"]
    sample = dict(TEMPLATE_META.get(slug, {}).get("sample", {}))
    rendered_subject = interpolate_template(subject, sample, escape_values=False)
    rendered_body = interpolate_template(body_raw, sample, escape_values=True)
    full_html = _base_html(rendered_subject, rendered_body, lang=lang)
    return {"subject": rendered_subject, "html": full_html, "text": _strip_html(rendered_body)}


def _normalize_lang(lang: str = None, user=None) -> str:
    candidate = (lang or getattr(user, "language", None) or "fr").strip().lower()
    return "en" if candidate.startswith("en") else "fr"


def _get_resend_config():
    """Read RESEND_API_KEY and RESEND_FROM_EMAIL from env / Flask config."""
    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    from_email = (os.environ.get("RESEND_FROM_EMAIL") or "").strip()
    reply_to = (os.environ.get("RESEND_REPLY_TO") or DEFAULT_REPLY_TO).strip()
    try:
        from flask import current_app
        if not api_key:
            api_key = (current_app.config.get("RESEND_API_KEY") or "").strip()
        if not from_email:
            from_email = (current_app.config.get("RESEND_FROM_EMAIL") or "").strip()
    except RuntimeError:
        pass
    if not from_email:
        from_email = DEFAULT_FROM_EMAIL
    return api_key, from_email, reply_to


def get_provider_status() -> dict:
    """Return safe, non-secret Resend configuration status for Super Admin UI."""
    api_key, from_email, reply_to = _get_resend_config()
    domain = ""
    m = re.search(r"@([a-zA-Z0-9.-]+)", from_email)
    if m:
        domain = m.group(1)
    webhook_secret_set = bool((os.environ.get("RESEND_WEBHOOK_SECRET") or "").strip())
    return {
        "provider": "Resend",
        "sdk_installed": resend is not None,
        "api_key_configured": bool(api_key),
        "connected": bool(api_key and resend is not None),
        "from_email": from_email,
        "reply_to": reply_to,
        "verified_domain": domain or "3mservice.shop",
        "webhook_secret_configured": webhook_secret_set,
    }


def is_email_configured() -> bool:
    """Return True if either Resend or SMTP fallback credentials are configured."""
    api_key, _, _ = _get_resend_config()
    if api_key and resend is not None:
        return True
    try:
        from flask import current_app
        return bool(current_app.config.get("MAIL_PASSWORD") and current_app.config.get("MAIL_SERVER"))
    except RuntimeError:
        return bool(os.environ.get("MAIL_PASSWORD") and os.environ.get("MAIL_SERVER"))


def _strip_html(html_str: str) -> str:
    if not html_str:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", html_str, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|li|tr|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = _html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ── Database logging helpers ─────────────────────────────────────────────────

def _update_log(log_id, status, error=None, provider_message_id=None, provider=None):
    """Update EmailLog status safely."""
    if not log_id:
        return
    try:
        from app.models import EmailLog
        log = db.session.get(EmailLog, log_id)
        if log:
            log.status = status
            log.updated_at = datetime.utcnow()
            if status in ("sent", "delivered") and not log.sent_at:
                log.sent_at = datetime.utcnow()
            if provider_message_id:
                log.provider_message_id = str(provider_message_id)[:120]
            if provider:
                log.provider = str(provider)[:30]
            if error:
                log.error_message = str(error)[:1000]
            db.session.commit()
    except Exception as ex:
        db.session.rollback()
        logger.error("[EMAIL LOG] Could not update log %s: %s", log_id, ex)


def _create_log(user_id, email, subject, email_type="general", provider="resend"):
    """Create a queued EmailLog row. Returns row id or None."""
    try:
        from app.models import EmailLog
        log = EmailLog(
            user_id=user_id,
            email=email,
            email_type=(email_type or "general")[:60],
            subject=(subject or "")[:200],
            provider=(provider or "resend")[:30],
            status="queued",
            updated_at=datetime.utcnow(),
        )
        db.session.add(log)
        db.session.commit()
        return log.id
    except Exception as ex:
        db.session.rollback()
        logger.error("[EMAIL LOG] Could not create log: %s", ex)
        return None


def record_external_email_log(
    email: str,
    subject: str,
    email_type: str = "general",
    status: str = "sent",
    provider_message_id: str = None,
    error_message: str = None,
    provider: str = "resend",
):
    """Record an email sent by the Express API into Flask's EmailLog table."""
    try:
        from app.models import EmailLog
        now = datetime.utcnow()
        log = EmailLog(
            email=(email or "")[:120],
            email_type=(email_type or "general")[:60],
            subject=(subject or "")[:200],
            provider=(provider or "resend")[:30],
            provider_message_id=(str(provider_message_id)[:120] if provider_message_id else None),
            status=(status or "sent")[:20],
            error_message=(str(error_message)[:1000] if error_message else None),
            sent_at=now if status in ("sent", "delivered") else None,
            updated_at=now,
        )
        db.session.add(log)
        db.session.commit()
        return log.id
    except Exception as ex:
        db.session.rollback()
        logger.error("[EMAIL LOG] Could not record external log: %s", ex)
        return None


# ── Resend Webhook Verification & Event Processing ───────────────────────────

def verify_resend_webhook_signature(raw_body: bytes, headers) -> tuple:
    """Verify Resend/Svix webhook HMAC-SHA256 signature.

    Returns ``(is_valid: bool, reason: str)``.
    """
    secret = (os.environ.get("RESEND_WEBHOOK_SECRET") or "").strip()
    if not secret:
        return False, "RESEND_WEBHOOK_SECRET is not configured on the server"

    svix_id = (headers.get("svix-id") or "").strip()
    svix_ts = (headers.get("svix-timestamp") or "").strip()
    svix_sig = (headers.get("svix-signature") or "").strip()
    if not (svix_id and svix_ts and svix_sig):
        return False, "Missing Svix signature headers"

    try:
        ts_int = int(svix_ts)
        if abs(int(time.time()) - ts_int) > 300:
            return False, "Webhook timestamp outside 5-minute tolerance window"
    except ValueError:
        return False, "Invalid svix-timestamp header"

    key_part = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        key_bytes = base64.b64decode(key_part)
    except Exception:
        key_bytes = key_part.encode("utf-8")

    signed_content = f"{svix_id}.{svix_ts}.".encode("utf-8") + (raw_body or b"")
    expected_b64 = base64.b64encode(hmac.new(key_bytes, signed_content, hashlib.sha256).digest()).decode("utf-8")

    for candidate in svix_sig.split(" "):
        parts = candidate.split(",", 1)
        if len(parts) == 2 and parts[0] == "v1" and hmac.compare_digest(parts[1], expected_b64):
            return True, "ok"

    return False, "Invalid webhook signature"


RESEND_EVENT_STATUS_MAP = {
    "email.sent": "sent",
    "email.delivered": "delivered",
    "email.delivery_delayed": "queued",
    "email.bounced": "bounced",
    "email.complained": "failed",
    "email.failed": "failed",
}


def process_resend_webhook_event(payload: dict) -> dict:
    """Update EmailLog & EmailNotificationOutbox delivery status idempotently from a verified Resend webhook."""
    import json as _json
    event_type = str(payload.get("type") or "").strip().lower()
    data = payload.get("data") or {}
    msg_id = str(data.get("email_id") or data.get("id") or "").strip()
    created_at_evt = str(payload.get("created_at") or datetime.utcnow().isoformat())
    new_status = RESEND_EVENT_STATUS_MAP.get(event_type)

    if not msg_id or not new_status:
        return {"updated": False, "reason": "ignored_event", "event": event_type}

    from app.models import EmailLog, EmailNotificationOutbox
    updated_any = False

    def _append_event(raw_json):
        try:
            events = _json.loads(raw_json) if raw_json else []
            if not isinstance(events, list):
                events = []
        except Exception:
            events = []
        # Idempotency: skip if identical (type, created_at) already recorded
        if not any(e.get("type") == event_type and e.get("at") == created_at_evt for e in events):
            events.append({"type": event_type, "status": new_status, "at": created_at_evt})
        return _json.dumps(events[-20:])

    bounce_info = data.get("bounce") or {}
    err_reason = bounce_info.get("message") or data.get("reason") or f"Resend event: {event_type}"

    log = EmailLog.query.filter_by(provider_message_id=msg_id).first()
    if log:
        log.status = new_status
        log.updated_at = datetime.utcnow()
        log.webhook_events_json = _append_event(log.webhook_events_json)
        if new_status in ("sent", "delivered") and not log.sent_at:
            log.sent_at = datetime.utcnow()
        if new_status in ("bounced", "failed"):
            log.error_message = str(err_reason)[:1000]
        updated_any = True

    outbox = EmailNotificationOutbox.query.filter_by(provider_message_id=msg_id).first()
    if outbox:
        outbox.status = new_status
        outbox.updated_at = datetime.utcnow()
        outbox.webhook_events_json = _append_event(outbox.webhook_events_json)
        if new_status in ("sent", "delivered") and not outbox.sent_at:
            outbox.sent_at = datetime.utcnow()
        if new_status in ("bounced", "failed"):
            outbox.last_error = str(err_reason)[:1000]
        updated_any = True

    if not updated_any:
        return {"updated": False, "reason": "message_id_not_found", "message_id": msg_id}

    db.session.commit()
    logger.info("[RESEND WEBHOOK] Updated message_id=%s -> %s", msg_id, new_status)
    return {"updated": True, "message_id": msg_id, "status": new_status}


# ── Transport implementations ────────────────────────────────────────────────

def _send_via_resend(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str = None,
    attachment_name: str = None,
    attachment_b64: str = None,
    log_id: int = None,
    tags: list = None,
) -> dict:
    """Send email through the official Resend SDK."""
    api_key, from_email, reply_to = _get_resend_config()
    if not api_key:
        err = "RESEND_API_KEY is not configured"
        logger.error("[RESEND] %s", err)
        _update_log(log_id, "failed", err, provider="resend")
        return {"ok": False, "id": None, "provider": "resend", "error": err}

    if resend is None:
        err = "Resend Python SDK is not installed"
        logger.error("[RESEND] %s", err)
        _update_log(log_id, "failed", err, provider="resend")
        return {"ok": False, "id": None, "provider": "resend", "error": err}

    try:
        resend.api_key = api_key
        params = {
            "from": from_email,
            "to": [to_email],
            "subject": subject,
            "html": html_content,
            "text": text_content or _strip_html(html_content),
        }
        if reply_to:
            params["reply_to"] = reply_to
        if tags:
            params["tags"] = tags
        if attachment_name and attachment_b64:
            raw_bytes = base64.b64decode(attachment_b64)
            params["attachments"] = [
                {
                    "filename": attachment_name,
                    "content": list(raw_bytes),
                }
            ]

        logger.info("[RESEND] Sending email to=%s subject=%r from=%s", to_email, subject, from_email)
        response = resend.Emails.send(params)
        msg_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)

        logger.info("[RESEND] Delivered to=%s id=%s", to_email, msg_id)
        _update_log(log_id, "sent", provider_message_id=msg_id, provider="resend")
        return {"ok": True, "id": msg_id, "provider": "resend", "error": None}
    except Exception as exc:
        err_msg = str(exc)
        logger.error("[RESEND] Delivery failed to=%s subject=%r error=%s", to_email, subject, err_msg, exc_info=True)
        _update_log(log_id, "failed", f"Resend error: {err_msg}", provider="resend")
        return {"ok": False, "id": None, "provider": "resend", "error": err_msg}


def _send_via_flask_mail(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str = None,
    attachment_name: str = None,
    attachment_b64: str = None,
    log_id: int = None,
) -> dict:
    """Optional SMTP fallback via Flask-Mail."""
    try:
        from flask import current_app
        sender_email = current_app.config.get("MAIL_DEFAULT_SENDER", DEFAULT_REPLY_TO)
        sender_name = current_app.config.get("MAIL_SENDER_NAME", COMPANY_NAME)

        msg = Message(
            subject=subject,
            recipients=[to_email],
            body=text_content or _strip_html(html_content),
            html=html_content,
            sender=(sender_name, sender_email),
        )
        if attachment_name and attachment_b64:
            file_data = base64.b64decode(attachment_b64)
            content_type = "application/pdf"
            lower_name = attachment_name.lower()
            if lower_name.endswith(".png"):
                content_type = "image/png"
            elif lower_name.endswith((".jpg", ".jpeg")):
                content_type = "image/jpeg"
            msg.attach(attachment_name, content_type, file_data)

        logger.info("[SMTP] Fallback sending email to=%s subject=%r", to_email, subject)
        mail.send(msg)
        logger.info("[SMTP] Delivered to=%s", to_email)
        _update_log(log_id, "sent", provider="smtp")
        return {"ok": True, "id": None, "provider": "smtp", "error": None}
    except Exception as exc:
        db.session.rollback()
        err_msg = str(exc)
        logger.error("[SMTP] Delivery failed to=%s error=%s", to_email, err_msg, exc_info=True)
        _update_log(log_id, "failed", f"SMTP error: {err_msg}", provider="smtp")
        return {"ok": False, "id": None, "provider": "smtp", "error": err_msg}


def send_email_detailed(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str = None,
    attachment_name: str = None,
    attachment_b64: str = None,
    user_id: int = None,
    tags: list = None,
    email_type: str = "general",
) -> dict:
    """Centralized email dispatch returning full delivery result dict."""
    if not to_email or "@" not in str(to_email):
        return {"ok": False, "id": None, "provider": None, "error": "Invalid recipient email"}

    from flask import current_app
    app = None
    try:
        app = current_app._get_current_object()
    except RuntimeError:
        try:
            from app import create_app
            app = create_app()
        except Exception as ex:
            logger.error("[MAIL] Failed to acquire Flask app context: %s", ex)
            return {"ok": False, "id": None, "provider": None, "error": str(ex)}

    with app.app_context():
        api_key, _, _ = _get_resend_config()
        provider = "resend" if api_key else "smtp"
        log_id = _create_log(user_id, to_email, subject, email_type=email_type, provider=provider)

        if api_key:
            return _send_via_resend(
                to_email=to_email,
                subject=subject,
                html_content=html_content,
                text_content=text_content,
                attachment_name=attachment_name,
                attachment_b64=attachment_b64,
                log_id=log_id,
                tags=tags,
            )

        if app.config.get("MAIL_PASSWORD") and app.config.get("MAIL_SERVER"):
            return _send_via_flask_mail(
                to_email=to_email,
                subject=subject,
                html_content=html_content,
                text_content=text_content,
                attachment_name=attachment_name,
                attachment_b64=attachment_b64,
                log_id=log_id,
            )

        err = "No email provider configured (set RESEND_API_KEY and RESEND_FROM_EMAIL)"
        logger.warning("[MAIL] %s (to=%s subject=%r)", err, to_email, subject)
        _update_log(log_id, "failed", err)
        return {"ok": False, "id": None, "provider": None, "error": err}


def send_email(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str = None,
    attachment_name: str = None,
    attachment_b64: str = None,
    user_id: int = None,
    tags: list = None,
    email_type: str = "general",
) -> bool:
    """Backward-compatible boolean wrapper around ``send_email_detailed``."""
    result = send_email_detailed(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        attachment_name=attachment_name,
        attachment_b64=attachment_b64,
        user_id=user_id,
        tags=tags,
        email_type=email_type,
    )
    return bool(result.get("ok"))


# ── Responsive Bilingual HTML Layout (FR / EN) ───────────────────────────────

def _base_html(title: str, body: str, lang: str = "fr", preheader: str = "") -> str:
    lang = _normalize_lang(lang)
    subtitle = (
        "VIP Vehicle Rental, Executive Chauffeurs & Furnished Residences"
        if lang == "en"
        else "Location de Véhicules VIP, Chauffeurs Exécutifs & Résidences Meublées"
    )
    footer_rights = (
        f"© {datetime.utcnow().year} {COMPANY_NAME} · All rights reserved."
        if lang == "en"
        else f"© {datetime.utcnow().year} {COMPANY_NAME} · Tous droits réservés."
    )
    safe_title = _html.escape(title)
    safe_preheader = _html.escape(preheader or title)

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1.0">
  <meta name="color-scheme" content="light">
  <title>{safe_title}</title>
  <style>
    body{{margin:0;padding:0;background-color:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#111827;-webkit-text-size-adjust:100%;}}
    .preheader{{display:none!important;visibility:hidden;opacity:0;color:transparent;height:0;width:0;overflow:hidden;}}
    .outer{{width:100%;background-color:#f4f5f7;padding:24px 12px;}}
    .card{{max-width:600px;margin:0 auto;background-color:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e5e7eb;box-shadow:0 6px 24px rgba(17,24,39,0.06);}}
    .hdr{{background:linear-gradient(135deg,#111827 0%,#7f1d1d 55%,#c92a2a 100%);padding:28px 32px;text-align:center;color:#ffffff;}}
    .hdr-brand{{margin:0;font-size:22px;font-weight:800;letter-spacing:0.06em;color:#ffffff;}}
    .hdr-sub{{margin:8px 0 0;font-size:13px;color:rgba(255,255,255,0.88);}}
    .content{{padding:32px;font-size:15px;line-height:1.65;color:#1f2937;}}
    .content p{{margin:0 0 16px;}}
    .otp-box{{background:#fef2f2;border:2px dashed #c92a2a;border-radius:12px;padding:18px 16px;text-align:center;font-family:'SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace;font-size:30px;font-weight:800;letter-spacing:0.28em;color:#991b1b;margin:22px 0;}}
    .ref-box{{background:#fef2f2;border:1.5px dashed #c92a2a;border-radius:10px;padding:14px 16px;text-align:center;font-family:'SFMono-Regular',Consolas,monospace;font-size:16px;font-weight:700;color:#991b1b;margin:20px 0;letter-spacing:0.05em;}}
    .btn-wrap{{text-align:center;margin:24px 0;}}
    .btn{{display:inline-block;padding:13px 28px;background-color:#c92a2a;color:#ffffff!important;text-decoration:none;border-radius:8px;font-weight:700;font-size:15px;}}
    .muted{{font-size:13px;color:#6b7280;line-height:1.55;}}
    .notice{{background:#f9fafb;border-left:4px solid #c92a2a;border-radius:6px;padding:12px 14px;font-size:13px;color:#4b5563;margin:18px 0;}}
    table.info{{width:100%;border-collapse:collapse;margin:18px 0;}}
    table.info td{{padding:9px 10px;border-bottom:1px solid #f1f5f9;font-size:14px;vertical-align:top;}}
    table.info td:first-child{{font-weight:700;width:42%;color:#4b5563;}}
    .ftr{{background-color:#f9fafb;border-top:1px solid #e5e7eb;padding:20px 28px;text-align:center;font-size:12px;color:#6b7280;line-height:1.6;}}
    .ftr a{{color:#c92a2a;text-decoration:none;font-weight:600;}}
    @media only screen and (max-width:620px){{
      .outer{{padding:12px 8px!important;}}
      .hdr{{padding:22px 18px!important;}}
      .content{{padding:22px 18px!important;}}
      .otp-box{{font-size:24px!important;letter-spacing:0.2em!important;}}
    }}
  </style>
</head>
<body>
  <span class="preheader">{safe_preheader}</span>
  <div class="outer">
    <div class="card">
      <div class="hdr">
        <div class="hdr-brand">{COMPANY_NAME}</div>
        <div class="hdr-sub">{subtitle}</div>
      </div>
      <div class="content">{body}</div>
      <div class="ftr">
        <div><strong>{COMPANY_NAME}</strong> · {COMPANY_ADDRESS}</div>
        <div>Tél. : {COMPANY_PHONE} · <a href="{COMPANY_WEBSITE}">3mservice.shop</a></div>
        <div style="margin-top:6px;">{footer_rights}</div>
      </div>
    </div>
  </div>
</body>
</html>"""


# ── Transactional Email Builders (FR / EN) ───────────────────────────────────

def send_verification_email(
    to_email: str,
    otp_code: str,
    user_name: str,
    user_id: int = None,
    lang: str = "fr",
    purpose: str = "email_verification",
    expires_minutes: int = 10,
) -> bool:
    """Send a 6-digit OTP email (uses saved EmailTemplate if customized)."""
    lang = _normalize_lang(lang)
    slug = "registration_verification" if purpose == "email_verification" else (
        "password_reset" if purpose == "password_reset" else "otp_verification"
    )
    tpl = get_template_content(slug, lang)
    variables = {
        "name": user_name or ("Client" if lang == "fr" else "Customer"),
        "otp_code": str(otp_code),
        "expires_minutes": str(expires_minutes),
        "reset_link": f"{COMPANY_WEBSITE}/client/reset-password",
    }
    subject = interpolate_template(tpl["subject"], variables, escape_values=False)
    body = interpolate_template(tpl["body_html"], variables, escape_values=True)
    text = _strip_html(body)

    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang, preheader=f"Code: {otp_code}"),
        text_content=text,
        user_id=user_id,
        tags=[{"name": "category", "value": slug}],
        email_type=slug,
    )


def send_reset_password_email(user, reset_link: str, lang: str = None) -> bool:
    """Send password reset link email (FR/EN)."""
    lang = _normalize_lang(lang, user)
    name = getattr(user, "real_name", None) or getattr(user, "username", "") or "Client"
    safe_name = _html.escape(name)
    safe_link = _html.escape(reset_link)

    if lang == "en":
        subject = "Reset your password – 3M SERVICES"
        body = f"""
        <p>Hello <strong>{safe_name}</strong>,</p>
        <p>We received a request to reset the password for your <strong>3M SERVICES</strong> account.</p>
        <div class="btn-wrap"><a class="btn" href="{safe_link}">Reset my password</a></div>
        <div class="notice">This link is valid for <strong>30 minutes</strong> and can only be used once.</div>
        <p class="muted">If the button does not work, copy and paste this link into your browser:<br>{safe_link}</p>
        <p class="muted">If you did not request a password reset, please ignore this email — your password remains unchanged.</p>
        """
    else:
        subject = "Réinitialisation de votre mot de passe – 3M SERVICES"
        body = f"""
        <p>Bonjour <strong>{safe_name}</strong>,</p>
        <p>Nous avons reçu une demande de réinitialisation du mot de passe de votre compte <strong>3M SERVICES</strong>.</p>
        <div class="btn-wrap"><a class="btn" href="{safe_link}">Réinitialiser mon mot de passe</a></div>
        <div class="notice">Ce lien est valable pendant <strong>30 minutes</strong> et est à usage unique.</div>
        <p class="muted">Si le bouton ne fonctionne pas, copiez-collez ce lien dans votre navigateur :<br>{safe_link}</p>
        <p class="muted">Si vous n'avez pas demandé cette réinitialisation, ignorez cet e-mail : votre mot de passe reste inchangé.</p>
        """

    return send_email(
        to_email=user.email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        user_id=getattr(user, "id", None),
        tags=[{"name": "category", "value": "password_reset"}],
        email_type="password_reset",
    )


def send_password_changed_email(to_email: str, user_name: str, user_id: int = None, lang: str = "fr") -> bool:
    """Send confirmation email when a user changes or resets their password."""
    lang = _normalize_lang(lang)
    tpl = get_template_content("password_changed", lang)
    variables = {
        "name": user_name or ("Client" if lang == "fr" else "Customer"),
        "date": datetime.utcnow().strftime("%d/%m/%Y %H:%M UTC"),
    }
    subject = interpolate_template(tpl["subject"], variables, escape_values=False)
    body = interpolate_template(tpl["body_html"], variables, escape_values=True)
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        user_id=user_id,
        tags=[{"name": "category", "value": "password_changed"}],
        email_type="password_changed",
    )


def send_admin_invitation_email(user, link: str, kind: str = "invitation", lang: str = None) -> bool:
    """Send Super Admin staff invitation or admin password reset link email (FR/EN)."""
    lang = _normalize_lang(lang, user)
    name = getattr(user, "real_name", None) or getattr(user, "username", "") or "Administrateur"
    is_invite = (kind == "invitation")
    validity = "72 hours" if (is_invite and lang == "en") else ("72 heures" if is_invite else ("2 hours" if lang == "en" else "2 heures"))

    if is_invite:
        tpl = get_template_content("admin_invitation", lang)
        variables = {"name": name, "invite_link": link, "validity": validity}
        subject = interpolate_template(tpl["subject"], variables, escape_values=False)
        body = interpolate_template(tpl["body_html"], variables, escape_values=True)
    else:
        safe_name = _html.escape(name)
        safe_link = _html.escape(link)
        if lang == "en":
            subject = "Reset your 3M SERVICES Administrator Access"
            body = f"""
            <p>Hello <strong>{safe_name}</strong>,</p>
            <p>A password reset has been initiated for your <strong>3M SERVICES</strong> administrator account.</p>
            <div class="btn-wrap"><a class="btn" href="{safe_link}">Reset my password</a></div>
            <div class="notice">This secure one-time link is valid for <strong>{validity}</strong>.</div>
            <p class="muted">Direct link:<br>{safe_link}</p>
            """
        else:
            subject = "Réinitialisation de votre accès administrateur 3M SERVICES"
            body = f"""
            <p>Bonjour <strong>{safe_name}</strong>,</p>
            <p>Une réinitialisation de votre accès administrateur <strong>3M SERVICES</strong> a été demandée.</p>
            <div class="btn-wrap"><a class="btn" href="{safe_link}">Réinitialiser mon mot de passe</a></div>
            <div class="notice">Ce lien sécurisé à usage unique est valable pendant <strong>{validity}</strong>.</div>
            <p class="muted">Lien direct :<br>{safe_link}</p>
            """

    return send_email(
        to_email=user.email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        user_id=getattr(user, "id", None),
        tags=[{"name": "category", "value": "admin_invitation" if is_invite else "password_reset"}],
        email_type="admin_invitation" if is_invite else "password_reset",
    )


def send_welcome_email(user, lang: str = None) -> bool:
    """Sent immediately after registration (FR/EN)."""
    lang = _normalize_lang(lang, user)
    name = getattr(user, "real_name", None) or getattr(user, "username", "") or "Client"
    safe_name = _html.escape(name)

    if lang == "en":
        subject = "Welcome to 3M SERVICES VIP"
        body = f"""
        <p>Hello <strong>{safe_name}</strong>,</p>
        <p>Your <strong>3M SERVICES</strong> VIP account is now active. You can now:</p>
        <ul style="padding-left:18px;">
          <li>Book prestige VIP vehicles (4x4 SUVs, Executive Sedans)</li>
          <li>Reserve with an executive chauffeur or self-drive</li>
          <li>Book furnished VIP residences and track your contracts 24/7</li>
        </ul>
        <div class="btn-wrap"><a class="btn" href="{COMPANY_WEBSITE}">Explore the VIP Fleet</a></div>
        <p class="muted">If you did not create this account, please ignore this email.</p>
        """
    else:
        subject = "Bienvenue chez 3M SERVICES VIP"
        body = f"""
        <p>Bonjour <strong>{safe_name}</strong>,</p>
        <p>Votre compte VIP <strong>3M SERVICES</strong> a été créé avec succès. Vous pouvez dès maintenant :</p>
        <ul style="padding-left:18px;">
          <li>Louer des véhicules VIP de prestige (SUV 4x4, Berlines exécutives)</li>
          <li>Réserver avec chauffeur professionnel ou en autonomie</li>
          <li>Réserver nos résidences meublées VIP et gérer vos contrats 24/7</li>
        </ul>
        <div class="btn-wrap"><a class="btn" href="{COMPANY_WEBSITE}">Découvrir la Flotte VIP</a></div>
        <p class="muted">Si vous n'êtes pas à l'origine de cette inscription, ignorez cet e-mail.</p>
        """

    return send_email(
        to_email=user.email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        user_id=getattr(user, "id", None),
        tags=[{"name": "category", "value": "welcome"}],
        email_type="welcome",
    )


def send_ticket_email(user, booking, pdf_bytes):
    """Sent after a booking is confirmed. Attaches the PDF rental contract."""
    if not user.email:
        return False

    lang = _normalize_lang(user=user)
    subject = (
        "VIP Rental Contract Confirmation – 3M SERVICES"
        if lang == "en"
        else "Confirmation de Contrat de Location VIP – 3M SERVICES"
    )

    trip = booking.trip
    route = trip.route if trip else None
    origin = route.origin if route else "N/A"
    dest = route.destination if route else "N/A"
    depart = trip.departure_time.strftime("%d/%m/%Y %H:%M") if trip and trip.departure_time else "N/A"
    arrive = trip.arrival_time.strftime("%d/%m/%Y %H:%M") if trip and trip.arrival_time else "N/A"
    seat = booking.seat_number or "1"
    ref = booking.booking_code or booking.id
    price = f"{int(booking.price_paid or 0):,} FCFA"
    pax = booking.passenger_name or user.username
    bus_name = getattr(trip.bus, "name", None) or getattr(trip.bus, "license_plate", None) if trip and trip.bus else "Flotte VIP 3M"

    body = f"""
    <p>Bonjour <strong>{_html.escape(user.username)}</strong>,</p>
    <p>Votre réservation de véhicule de prestige est <strong style="color:#059669;">confirmée</strong>. Retrouvez votre contrat de location &amp; facture proforma en pièce jointe.</p>
    <div class="ref-box">RÉFÉRENCE CONTRAT : {_html.escape(str(ref))}</div>
    <table class="info">
      <tr><td>Client VIP</td><td>{_html.escape(str(pax))}</td></tr>
      <tr><td>Véhicule</td><td><strong>{_html.escape(str(bus_name))}</strong></td></tr>
      <tr><td>Mission / Itinéraire</td><td><strong>{_html.escape(str(origin))} → {_html.escape(str(dest))}</strong></td></tr>
      <tr><td>Mise à disposition</td><td>{depart}</td></tr>
      <tr><td>Fin prévisionnelle</td><td>{arrive}</td></tr>
      <tr><td>Poste / Réf</td><td>{_html.escape(str(seat))}</td></tr>
      <tr><td>Montant total</td><td><strong>{price}</strong></td></tr>
    </table>
    <p>Présentez ce contrat ou le QR Code PDF lors de la remise des clés ou au chauffeur dédié.</p>
    <div class="btn-wrap"><a class="btn" href="{COMPANY_WEBSITE}/account/bookings">Consulter mes contrats VIP</a></div>
    """

    attachment_b64 = base64.b64encode(pdf_bytes).decode("utf-8") if pdf_bytes else None
    attachment_name = f"contrat_location_{ref}.pdf" if pdf_bytes else None

    return send_email(
        user.email,
        subject,
        _base_html(subject, body, lang=lang),
        attachment_name=attachment_name,
        attachment_b64=attachment_b64,
        user_id=user.id,
        tags=[{"name": "category", "value": "booking_confirmation"}],
        email_type="booking_confirmation",
    )


def send_ticket_confirmation(user, booking, pdf_bytes=None):
    return send_ticket_email(user, booking, pdf_bytes)


def send_parcel_registered(user, parcel):
    subject = f"Votre colis a été enregistré – {parcel.tracking_number}"
    target = user.email if user else parcel.sender_email
    if not target:
        return False

    agency_city = parcel.agency.city if parcel.agency else COMPANY_NAME
    body = f"""
    <p>Bonjour <strong>{_html.escape(str(parcel.sender_name))}</strong>,</p>
    <p>Votre colis a bien été enregistré dans notre système.</p>
    <table class="info">
      <tr><td>N° de suivi</td><td><strong>{_html.escape(str(parcel.tracking_number))}</strong></td></tr>
      <tr><td>Départ</td><td>{_html.escape(str(agency_city))}</td></tr>
      <tr><td>Destination</td><td>{_html.escape(str(parcel.receiver_city))}</td></tr>
      <tr><td>Destinataire</td><td>{_html.escape(str(parcel.receiver_name))}</td></tr>
      <tr><td>Montant</td><td><strong>{int(parcel.price):,} FCFA</strong></td></tr>
    </table>
    """
    user_id = user.id if user else None
    return send_email(target, subject, _base_html(subject, body), user_id=user_id, email_type="parcel")


def send_parcel_delivered(user, parcel):
    subject = f"Votre colis a été livré – {parcel.tracking_number}"
    target = user.email if user else parcel.sender_email
    if not target:
        return False

    body = f"""
    <p>Bonjour <strong>{_html.escape(str(parcel.sender_name))}</strong>,</p>
    <p>Votre colis <strong>{_html.escape(str(parcel.tracking_number))}</strong> a été livré avec succès à <strong>{_html.escape(str(parcel.receiver_name))}</strong> à {_html.escape(str(parcel.receiver_city))}.</p>
    """
    user_id = user.id if user else None
    return send_email(target, subject, _base_html(subject, body), user_id=user_id, email_type="parcel")


def send_payment_receipt(user, payment):
    lang = _normalize_lang(user=user)
    tpl = get_template_content("payment_confirmation", lang)
    variables = {
        "name": getattr(user, "real_name", None) or user.username,
        "reference": str(getattr(payment, "transaction_id", None) or payment.id),
        "amount": f"{payment.amount:,} FCFA",
        "method": str(getattr(payment, "payment_method", "N/A")),
    }
    subject = interpolate_template(tpl["subject"], variables, escape_values=False)
    body = interpolate_template(tpl["body_html"], variables, escape_values=True)
    return send_email(
        user.email,
        subject,
        _base_html(subject, body, lang=lang),
        user_id=user.id,
        tags=[{"name": "category", "value": "payment_confirmation"}],
        email_type="payment_confirmation",
    )
