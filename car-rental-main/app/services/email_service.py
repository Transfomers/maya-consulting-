"""Centralized transactional email service for 3M SERVICES.

Primary transport: Resend (official Python SDK) configured via backend environment
variables ``RESEND_API_KEY`` and ``RESEND_FROM_EMAIL``.
Optional fallback: Flask-Mail SMTP when ``RESEND_API_KEY`` is unset and
``MAIL_PASSWORD`` is configured.

All outgoing emails are logged to ``EmailLog`` with delivery status and error details.
Supports responsive French (``fr``) and English (``en``) HTML + plain-text templates.
"""
import base64
import html as _html
import logging
import os
import re
from datetime import datetime

from flask_mail import Message
from app import db, mail

try:
    import resend
except ImportError:  # pragma: no cover - installed in production container
    resend = None

logger = logging.getLogger(__name__)

DEFAULT_FROM_EMAIL = "3M SERVICES <no-reply@3mservice.shop>"
DEFAULT_REPLY_TO = "contact@3mservice.shop"
COMPANY_NAME = "3M SERVICES"
COMPANY_ADDRESS = "Yaoundé – Nouvelle Route Omnisports, Cameroun"
COMPANY_PHONE = "+237 691 78 64 47"
COMPANY_WEBSITE = "https://3mservice.shop"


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

def _update_log(log_id, status, error=None):
    """Update EmailLog status safely."""
    if not log_id:
        return
    try:
        from app.models import EmailLog
        log = db.session.get(EmailLog, log_id)
        if log:
            log.status = status
            if status == "sent":
                log.sent_at = datetime.utcnow()
            if error:
                log.error_message = str(error)[:1000]
            db.session.commit()
    except Exception as ex:
        db.session.rollback()
        logger.error("[EMAIL LOG] Could not update log %s: %s", log_id, ex)


def _create_log(user_id, email, subject):
    """Create a pending EmailLog row. Returns row id or None."""
    try:
        from app.models import EmailLog
        log = EmailLog(
            user_id=user_id,
            email=email,
            subject=(subject or "")[:255],
            status="pending",
        )
        db.session.add(log)
        db.session.commit()
        return log.id
    except Exception as ex:
        db.session.rollback()
        logger.error("[EMAIL LOG] Could not create log: %s", ex)
        return None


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
    """Send email through the official Resend SDK.

    Returns ``{"ok": bool, "id": str|None, "provider": "resend", "error": str|None}``.
    """
    api_key, from_email, reply_to = _get_resend_config()
    if not api_key:
        err = "RESEND_API_KEY is not configured"
        logger.error("[RESEND] %s", err)
        _update_log(log_id, "failed", err)
        return {"ok": False, "id": None, "provider": "resend", "error": err}

    if resend is None:
        err = "Resend Python SDK is not installed"
        logger.error("[RESEND] %s", err)
        _update_log(log_id, "failed", err)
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
        msg_id = None
        if isinstance(response, dict):
            msg_id = response.get("id")
        else:
            msg_id = getattr(response, "id", None)

        logger.info("[RESEND] Delivered to=%s id=%s", to_email, msg_id)
        _update_log(log_id, "sent")
        return {"ok": True, "id": msg_id, "provider": "resend", "error": None}
    except Exception as exc:
        err_msg = str(exc)
        logger.error("[RESEND] Delivery failed to=%s subject=%r error=%s", to_email, subject, err_msg, exc_info=True)
        _update_log(log_id, "failed", f"Resend error: {err_msg}")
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
        _update_log(log_id, "sent")
        return {"ok": True, "id": None, "provider": "smtp", "error": None}
    except Exception as exc:
        db.session.rollback()
        err_msg = str(exc)
        logger.error("[SMTP] Delivery failed to=%s error=%s", to_email, err_msg, exc_info=True)
        _update_log(log_id, "failed", f"SMTP error: {err_msg}")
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
        log_id = _create_log(user_id, to_email, subject)
        api_key, _, _ = _get_resend_config()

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
    """Send a 6-digit OTP email (email verification, password reset, or login security)."""
    lang = _normalize_lang(lang)
    safe_name = _html.escape(user_name or ("Client" if lang == "fr" else "Customer"))
    safe_code = _html.escape(str(otp_code))

    if lang == "en":
        subjects = {
            "email_verification": "Verify your email address – 3M SERVICES",
            "password_reset": "Password reset verification code – 3M SERVICES",
            "login": "Security login code – 3M SERVICES",
        }
        intros = {
            "email_verification": "Use the verification code below to confirm your email address on <strong>3M SERVICES</strong>:",
            "password_reset": "We received a request to reset your <strong>3M SERVICES</strong> password. Enter the security code below:",
            "login": "Use the one-time security code below to complete your sign-in to <strong>3M SERVICES</strong>:",
        }
        subject = subjects.get(purpose, "Your verification code – 3M SERVICES")
        intro = intros.get(purpose, intros["email_verification"])
        body = f"""
        <p>Hello <strong>{safe_name}</strong>,</p>
        <p>{intro}</p>
        <div class="otp-box">{safe_code}</div>
        <div class="notice">This code expires in <strong>{expires_minutes} minutes</strong> and can only be used once. Never share it with anyone.</div>
        <p class="muted">If you did not request this code, you can safely ignore this email.</p>
        """
        text = (
            f"Hello {user_name},\n\n"
            f"Your 3M SERVICES verification code is: {otp_code}\n"
            f"This code expires in {expires_minutes} minutes.\n\n"
            f"If you did not request this code, please ignore this message.\n"
            f"— 3M SERVICES ({COMPANY_WEBSITE})"
        )
    else:
        subjects = {
            "email_verification": "Vérifiez votre adresse e-mail – 3M SERVICES",
            "password_reset": "Code de réinitialisation de mot de passe – 3M SERVICES",
            "login": "Code de sécurité de connexion – 3M SERVICES",
        }
        intros = {
            "email_verification": "Utilisez le code ci-dessous pour confirmer votre adresse e-mail sur <strong>3M SERVICES</strong> :",
            "password_reset": "Nous avons reçu une demande de réinitialisation de votre mot de passe <strong>3M SERVICES</strong>. Saisissez le code ci-dessous :",
            "login": "Utilisez le code de sécurité à usage unique ci-dessous pour finaliser votre connexion sur <strong>3M SERVICES</strong> :",
        }
        subject = subjects.get(purpose, "Votre code de vérification – 3M SERVICES")
        intro = intros.get(purpose, intros["email_verification"])
        body = f"""
        <p>Bonjour <strong>{safe_name}</strong>,</p>
        <p>{intro}</p>
        <div class="otp-box">{safe_code}</div>
        <div class="notice">Ce code expire dans <strong>{expires_minutes} minutes</strong> et est à usage unique. Ne le partagez avec personne.</div>
        <p class="muted">Si vous n'êtes pas à l'origine de cette demande, vous pouvez ignorer cet e-mail en toute sécurité.</p>
        """
        text = (
            f"Bonjour {user_name},\n\n"
            f"Votre code de vérification 3M SERVICES est : {otp_code}\n"
            f"Ce code expire dans {expires_minutes} minutes.\n\n"
            f"Si vous n'avez pas demandé ce code, ignorez cet e-mail.\n"
            f"— 3M SERVICES ({COMPANY_WEBSITE})"
        )

    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang, preheader=f"Code: {otp_code}"),
        text_content=text,
        user_id=user_id,
        tags=[{"name": "category", "value": f"otp_{purpose}"}],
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
        text = (
            f"Hello {name},\n\n"
            f"Reset your 3M SERVICES password using this link (valid for 30 minutes):\n{reset_link}\n\n"
            f"If you did not request this, ignore this email."
        )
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
        text = (
            f"Bonjour {name},\n\n"
            f"Réinitialisez votre mot de passe 3M SERVICES via ce lien (valable 30 minutes) :\n{reset_link}\n\n"
            f"Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail."
        )

    return send_email(
        to_email=user.email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        text_content=text,
        user_id=getattr(user, "id", None),
        tags=[{"name": "category", "value": "password_reset"}],
    )


def send_admin_invitation_email(user, link: str, kind: str = "invitation", lang: str = None) -> bool:
    """Send Super Admin staff invitation or admin password reset link email (FR/EN)."""
    lang = _normalize_lang(lang, user)
    name = getattr(user, "real_name", None) or getattr(user, "username", "") or "Administrateur"
    safe_name = _html.escape(name)
    safe_link = _html.escape(link)
    is_invite = (kind == "invitation")
    validity = "72 hours" if (is_invite and lang == "en") else ("72 heures" if is_invite else ("2 hours" if lang == "en" else "2 heures"))

    if lang == "en":
        subject = (
            "Your 3M SERVICES Administrator Invitation"
            if is_invite
            else "Reset your 3M SERVICES Administrator Access"
        )
        intro = (
            "A <strong>3M SERVICES</strong> administrator account has been created for you by the Super Admin."
            if is_invite
            else "A password reset has been initiated for your <strong>3M SERVICES</strong> administrator account."
        )
        cta = "Set my password" if is_invite else "Reset my password"
        body = f"""
        <p>Hello <strong>{safe_name}</strong>,</p>
        <p>{intro}</p>
        <div class="btn-wrap"><a class="btn" href="{safe_link}">{cta}</a></div>
        <div class="notice">This secure one-time link is valid for <strong>{validity}</strong>.</div>
        <p class="muted">Direct link: <br>{safe_link}</p>
        <p class="muted">If you were not expecting this email, please ignore it or contact the Super Admin.</p>
        """
        text = (
            f"Hello {name},\n\n"
            f"{cta} (valid {validity}, single use): {link}\n\n"
            f"If you did not expect this message, ignore it."
        )
    else:
        subject = (
            "Votre accès administrateur 3M SERVICES"
            if is_invite
            else "Réinitialisation de votre accès administrateur 3M SERVICES"
        )
        intro = (
            "Un compte administrateur <strong>3M SERVICES</strong> vient d'être créé pour vous par le Super Administrateur."
            if is_invite
            else "Une réinitialisation de votre accès administrateur <strong>3M SERVICES</strong> a été demandée."
        )
        cta = "Choisir mon mot de passe" if is_invite else "Réinitialiser mon mot de passe"
        body = f"""
        <p>Bonjour <strong>{safe_name}</strong>,</p>
        <p>{intro}</p>
        <div class="btn-wrap"><a class="btn" href="{safe_link}">{cta}</a></div>
        <div class="notice">Ce lien sécurisé à usage unique est valable pendant <strong>{validity}</strong>.</div>
        <p class="muted">Lien direct :<br>{safe_link}</p>
        <p class="muted">Si vous n'êtes pas à l'origine de cette demande, ignorez ce message ou contactez le Super Administrateur.</p>
        """
        text = (
            f"Bonjour {name},\n\n"
            f"{cta} (lien valable {validity}, à usage unique) : {link}\n\n"
            f"Si vous n'êtes pas à l'origine de cette demande, ignorez ce message."
        )

    return send_email(
        to_email=user.email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        text_content=text,
        user_id=getattr(user, "id", None),
        tags=[{"name": "category", "value": f"admin_{kind}"}],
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
    <div class="btn-wrap"><a class="btn" href="{COMPANY_WEBSITE}/my-bookings">Consulter mes contrats VIP</a></div>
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
    )


def send_ticket_confirmation(user, booking, pdf_bytes=None):
    """Alias for send_ticket_email – used in main.py payment flow."""
    return send_ticket_email(user, booking, pdf_bytes)


def send_parcel_registered(user, parcel):
    """Sent to sender when their parcel is registered."""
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
      <tr><td>Type</td><td>{_html.escape(str(parcel.parcel_type))}</td></tr>
      <tr><td>Poids</td><td>{parcel.weight} kg</td></tr>
      <tr><td>Montant</td><td><strong>{int(parcel.price):,} FCFA</strong></td></tr>
    </table>
    <p>Vous recevrez un e-mail dès que votre colis sera en transit et à la livraison.</p>
    <div class="btn-wrap"><a class="btn" href="{COMPANY_WEBSITE}/my-bookings">Suivre mon colis</a></div>
    """
    user_id = user.id if user else None
    return send_email(target, subject, _base_html(subject, body), user_id=user_id)


def send_parcel_delivered(user, parcel):
    """Sent when parcel status changes to delivered."""
    subject = f"Votre colis a été livré – {parcel.tracking_number}"
    target = user.email if user else parcel.sender_email
    if not target:
        return False

    body = f"""
    <p>Bonjour <strong>{_html.escape(str(parcel.sender_name))}</strong>,</p>
    <p>Excellente nouvelle ! Votre colis <strong>{_html.escape(str(parcel.tracking_number))}</strong> a été livré avec succès à <strong>{_html.escape(str(parcel.receiver_name))}</strong> à {_html.escape(str(parcel.receiver_city))}.</p>
    <p>Merci de faire confiance à {COMPANY_NAME} pour vos expéditions.</p>
    <div class="btn-wrap"><a class="btn" href="{COMPANY_WEBSITE}/my-bookings">Mon historique</a></div>
    """
    user_id = user.id if user else None
    return send_email(target, subject, _base_html(subject, body), user_id=user_id)


def send_payment_receipt(user, payment):
    """Sent after a successful payment."""
    lang = _normalize_lang(user=user)
    subject = "Payment Receipt – 3M SERVICES" if lang == "en" else "Reçu de paiement – 3M SERVICES"
    body = f"""
    <p>Bonjour <strong>{_html.escape(user.username)}</strong>,</p>
    <p>Votre paiement a bien été reçu.</p>
    <table class="info">
      <tr><td>Montant</td><td><strong>{payment.amount:,} FCFA</strong></td></tr>
      <tr><td>Référence</td><td>{_html.escape(str(getattr(payment, 'transaction_id', None) or payment.id))}</td></tr>
      <tr><td>Moyen de paiement</td><td>{_html.escape(str(getattr(payment, 'payment_method', 'N/A')))}</td></tr>
    </table>
    <p>Merci pour votre confiance.</p>
    """
    return send_email(user.email, subject, _base_html(subject, body, lang=lang), user_id=user.id)
