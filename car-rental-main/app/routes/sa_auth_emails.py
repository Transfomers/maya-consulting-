"""Super Admin — Settings → Authentication & Emails (Resend Management Module).

Sections:
  A. Email provider configuration (Resend status, domain, sender, test email)
  B. Email templates (7 templates × FR/EN: preview, edit, save, reset, send test)
  C. Email activity (real EmailLog records + Resend webhook statuses + filters)
  D. Administrator invitations (create, assign role/modules, resend, revoke, activation tracking)
  E. Authentication security settings (OTP expiry, cooldown, max attempts, password policy, login limits)
"""
import json
import re
from datetime import datetime, timedelta

from flask import current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_

from app import db
from app.models import EmailLog, EmailTemplate, User
from app.routes.superadmin import _check_csrf, _paginate, superadmin_bp
from app.services.activity import record
from app.services.identity import get_setting, set_setting
from app.services.email_service import (
    DEFAULT_TEMPLATES,
    TEMPLATE_META,
    get_provider_status,
    get_template_content,
    render_template_preview,
    sanitize_template_html,
    send_email_detailed,
    validate_template_variables,
)
from app.services.permissions import role_labels, staff_roles, super_admin_only

STATUS_BADGES = {
    "queued": ("En file", "secondary"),
    "pending": ("En file", "secondary"),
    "sent": ("Envoyé", "primary"),
    "delivered": ("Délivré", "success"),
    "bounced": ("Rebondi", "warning"),
    "failed": ("Échoué", "danger"),
}


def get_auth_security_settings() -> dict:
    """Return current authentication security settings (DB overrides or safe defaults)."""
    return {
        "otp_expiry_minutes": int(get_setting("auth_otp_expiry_minutes", 10) or 10),
        "otp_resend_cooldown_seconds": int(get_setting("auth_otp_resend_cooldown", 60) or 60),
        "otp_max_attempts": int(get_setting("auth_otp_max_attempts", 5) or 5),
        "password_min_length": int(get_setting("auth_password_min_length", 8) or 8),
        "password_require_number": get_setting("auth_password_require_number", "1") == "1",
        "password_require_special": get_setting("auth_password_require_special", "0") == "1",
        "login_max_failures": int(get_setting("auth_login_max_failures", current_app.config.get("LOGIN_MAX_FAILURES", 5)) or 5),
        "login_lock_minutes": int(get_setting("auth_login_lock_minutes", current_app.config.get("LOGIN_LOCK_MINUTES", 15)) or 15),
        "require_email_verification": get_setting("auth_require_email_verification", "1") == "1",
    }


@superadmin_bp.route("/superadmin/settings/auth-emails", methods=["GET"])
@login_required
@super_admin_only
def auth_emails():
    tab = (request.args.get("tab") or "provider").strip().lower()
    if tab not in ("provider", "templates", "activity", "invitations", "security"):
        tab = "provider"

    # A. Provider config & diagnostics
    provider = get_provider_status()
    last_success = (
        EmailLog.query.filter(EmailLog.status.in_(["sent", "delivered"]))
        .order_by(EmailLog.created_at.desc())
        .first()
    )
    last_error = (
        EmailLog.query.filter(EmailLog.status.in_(["failed", "bounced"]))
        .order_by(EmailLog.created_at.desc())
        .first()
    )
    last_test_at = get_setting("resend_last_test_at", "")
    last_test_recipient = get_setting("resend_last_test_recipient", "")
    last_test_id = get_setting("resend_last_test_id", "")

    # B. Templates
    tpl_slug = (request.args.get("slug") or "registration_verification").strip()
    if tpl_slug not in TEMPLATE_META:
        tpl_slug = "registration_verification"
    tpl_lang = "en" if (request.args.get("lang") or "fr").strip().lower() == "en" else "fr"
    active_template = get_template_content(tpl_slug, tpl_lang)
    active_template_meta = TEMPLATE_META[tpl_slug]
    active_preview = render_template_preview(tpl_slug, tpl_lang)

    # C. Email Activity with real filters
    f_recipient = (request.args.get("recipient") or "").strip()
    f_type = (request.args.get("email_type") or "").strip()
    f_status = (request.args.get("status") or "").strip()
    f_date = (request.args.get("date") or "").strip()

    q = EmailLog.query
    if f_recipient:
        q = q.filter(EmailLog.email.ilike(f"%{f_recipient}%"))
    if f_type:
        q = q.filter(EmailLog.email_type == f_type)
    if f_status:
        if f_status == "queued":
            q = q.filter(EmailLog.status.in_(["queued", "pending"]))
        else:
            q = q.filter(EmailLog.status == f_status)
    if f_date:
        try:
            d0 = datetime.strptime(f_date, "%Y-%m-%d")
            q = q.filter(EmailLog.created_at >= d0, EmailLog.created_at < d0 + timedelta(days=1))
        except ValueError:
            pass

    q = q.order_by(EmailLog.created_at.desc())
    activity_rows, activity_pg = _paginate(q, 25)

    email_stats = {
        "total": EmailLog.query.count(),
        "sent": EmailLog.query.filter(EmailLog.status == "sent").count(),
        "delivered": EmailLog.query.filter(EmailLog.status == "delivered").count(),
        "bounced": EmailLog.query.filter(EmailLog.status == "bounced").count(),
        "failed": EmailLog.query.filter(EmailLog.status == "failed").count(),
    }

    # D. Administrator Invitations
    from app.routes.sa_admins import MODULES, _staff_query
    staff_users = _staff_query().order_by(User.created_at.desc()).all()
    now_utc = datetime.utcnow()
    invitations = []
    for u in staff_users:
        has_pending_token = bool(u.reset_token_hash and u.reset_token_expiry)
        is_expired = bool(has_pending_token and u.reset_token_expiry < now_utc)
        if u.account_status == "deactivated":
            inv_status = "revoked"
        elif u.account_status == "invited":
            inv_status = "expired" if is_expired else "pending"
        elif u.password_set_at or (u.password_hash and not has_pending_token):
            inv_status = "activated"
        else:
            inv_status = "pending"
        invitations.append({
            "user": u,
            "status": inv_status,
            "expires_at": u.reset_token_expiry,
            "activated_at": u.password_set_at,
        })

    # E. Authentication Security Settings
    sec = get_auth_security_settings()

    return render_template(
        "superadmin/auth_emails.html",
        tab=tab,
        provider=provider,
        last_success=last_success,
        last_error=last_error,
        last_test_at=last_test_at,
        last_test_recipient=last_test_recipient,
        last_test_id=last_test_id,
        template_meta=TEMPLATE_META,
        tpl_slug=tpl_slug,
        tpl_lang=tpl_lang,
        active_template=active_template,
        active_template_meta=active_template_meta,
        active_preview=active_preview,
        activity_rows=activity_rows,
        activity_pg=activity_pg,
        email_stats=email_stats,
        status_badges=STATUS_BADGES,
        filters={"recipient": f_recipient, "email_type": f_type, "status": f_status, "date": f_date},
        invitations=invitations,
        roles=role_labels(),
        assignable_roles=[r for r in staff_roles() if r != "super_admin"],
        modules=MODULES,
        sec=sec,
    )


@superadmin_bp.route("/superadmin/settings/auth-emails/test", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_send_test():
    _check_csrf()
    from app.routes.sa_admins import EMAIL_RE
    to_email = (request.form.get("test_email") or current_user.email or "").strip().lower()
    lang = "en" if (request.form.get("lang") or "fr").strip().lower() == "en" else "fr"
    if not EMAIL_RE.match(to_email):
        flash("Veuillez saisir une adresse e-mail de test valide.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="provider"))

    subject = "Test Resend – 3M SERVICES" if lang == "fr" else "Resend Delivery Test – 3M SERVICES"
    body = (
        f"<p>Ceci est un e-mail de test envoyé depuis <strong>Super Admin → Authentification &amp; E-mails</strong> "
        f"le {datetime.utcnow():%d/%m/%Y à %H:%M UTC}.</p><p>Votre domaine vérifié <strong>3mservice.shop</strong> fonctionne correctement.</p>"
        if lang == "fr"
        else f"<p>This is a live test email sent from <strong>Super Admin → Authentication &amp; Emails</strong> "
             f"on {datetime.utcnow():%Y-%m-%d %H:%M UTC}.</p><p>Your verified domain <strong>3mservice.shop</strong> is delivering properly.</p>"
    )
    from app.services.email_service import _base_html
    result = send_email_detailed(
        to_email=to_email,
        subject=subject,
        html_content=_base_html(subject, body, lang=lang),
        user_id=current_user.id,
        email_type="test_email",
        tags=[{"name": "category", "value": "admin_test"}],
    )
    if result.get("ok"):
        set_setting("resend_last_test_at", datetime.utcnow().strftime("%d/%m/%Y %H:%M UTC"), current_user.id)
        set_setting("resend_last_test_recipient", to_email, current_user.id)
        set_setting("resend_last_test_id", result.get("id") or "", current_user.id)
        record("EMAIL_TEST_SENT", "settings", meta={"to": to_email, "provider_id": result.get("id")}, commit=False)
        db.session.commit()
        flash(f"E-mail de test envoyé à {to_email} (ID Resend : {result.get('id') or 'ok'}).", "success")
    else:
        record("EMAIL_TEST_FAILED", "settings", meta={"to": to_email, "error": result.get("error")}, commit=True)
        flash(f"Échec de l'envoi du test : {result.get('error')}", "danger")
    return redirect(url_for("superadmin.auth_emails", tab="provider"))


@superadmin_bp.route("/superadmin/settings/auth-emails/templates/save", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_template_save():
    _check_csrf()
    slug = (request.form.get("slug") or "").strip()
    lang = "en" if (request.form.get("lang") or "fr").strip().lower() == "en" else "fr"
    subject = (request.form.get("subject") or "").strip()[:255]
    body_html = sanitize_template_html(request.form.get("body_html") or "")

    if slug not in TEMPLATE_META:
        flash("Modèle d'e-mail inconnu.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="templates"))
    if len(subject) < 3 or len(body_html) < 10:
        flash("L'objet et le contenu HTML sont obligatoires.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="templates", slug=slug, lang=lang))

    unknown_vars = validate_template_variables(slug, subject, body_html)
    if unknown_vars:
        flash(f"Variables non autorisées détectées : {', '.join(unknown_vars)}.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="templates", slug=slug, lang=lang))

    row = EmailTemplate.query.filter_by(slug=slug, lang=lang).first()
    if not row:
        row = EmailTemplate(
            slug=slug,
            lang=lang,
            name=TEMPLATE_META[slug]["label_fr"],
        )
        db.session.add(row)
    row.subject = subject
    row.body_html = body_html
    row.updated_by_id = current_user.id
    row.updated_at = datetime.utcnow()
    record("EMAIL_TEMPLATE_UPDATED", "settings", "EmailTemplate", row.id, f"{slug}:{lang}", commit=False)
    db.session.commit()
    flash("Modèle d'e-mail enregistré.", "success")
    return redirect(url_for("superadmin.auth_emails", tab="templates", slug=slug, lang=lang))


@superadmin_bp.route("/superadmin/settings/auth-emails/templates/reset", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_template_reset():
    _check_csrf()
    slug = (request.form.get("slug") or "").strip()
    lang = "en" if (request.form.get("lang") or "fr").strip().lower() == "en" else "fr"
    row = EmailTemplate.query.filter_by(slug=slug, lang=lang).first()
    if row:
        db.session.delete(row)
        record("EMAIL_TEMPLATE_RESET", "settings", "EmailTemplate", None, f"{slug}:{lang}", commit=False)
        db.session.commit()
        flash("Modèle réinitialisé aux valeurs par défaut.", "info")
    return redirect(url_for("superadmin.auth_emails", tab="templates", slug=slug, lang=lang))


@superadmin_bp.route("/superadmin/settings/auth-emails/templates/preview", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_template_preview():
    data = request.get_json(silent=True) or {}
    slug = (data.get("slug") or "registration_verification").strip()
    lang = "en" if (data.get("lang") or "fr").strip().lower() == "en" else "fr"
    if slug not in TEMPLATE_META:
        return jsonify({"error": "Invalid template slug"}), 400
    preview = render_template_preview(
        slug=slug,
        lang=lang,
        subject_override=data.get("subject"),
        body_override=data.get("body_html"),
    )
    return jsonify(preview)


@superadmin_bp.route("/superadmin/settings/auth-emails/templates/test", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_template_test():
    _check_csrf()
    from app.routes.sa_admins import EMAIL_RE
    slug = (request.form.get("slug") or "").strip()
    lang = "en" if (request.form.get("lang") or "fr").strip().lower() == "en" else "fr"
    to_email = (request.form.get("test_email") or current_user.email or "").strip().lower()
    if slug not in TEMPLATE_META or not EMAIL_RE.match(to_email):
        flash("Modèle ou adresse e-mail de test invalide.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="templates", slug=slug, lang=lang))

    rendered = render_template_preview(slug, lang)
    result = send_email_detailed(
        to_email=to_email,
        subject=f"[TEST] {rendered['subject']}",
        html_content=rendered["html"],
        text_content=rendered["text"],
        user_id=current_user.id,
        email_type=slug,
        tags=[{"name": "category", "value": f"test_{slug}"}],
    )
    if result.get("ok"):
        flash(f"Modèle « {slug} » ({lang.upper()}) envoyé en test à {to_email} (ID : {result.get('id') or 'ok'}).", "success")
    else:
        flash(f"Échec de l'envoi du test : {result.get('error')}", "danger")
    return redirect(url_for("superadmin.auth_emails", tab="templates", slug=slug, lang=lang))


@superadmin_bp.route("/superadmin/settings/auth-emails/invitations/create", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_invite_create():
    _check_csrf()
    from app.routes.sa_admins import EMAIL_RE, MODULES, _send_setup_email, issue_setup_link
    real_name = (request.form.get("real_name") or "").strip()[:120]
    email = (request.form.get("email") or "").strip().lower()[:120]
    phone = (request.form.get("phone") or "").strip()[:30]
    role = (request.form.get("role") or "admin").strip()
    selected_modules = [m for m in request.form.getlist("modules") if m in MODULES]

    if len(real_name) < 2 or not EMAIL_RE.match(email):
        flash("Nom complet et adresse e-mail professionnelle valides requis.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="invitations"))
    if role not in staff_roles() or role == "super_admin":
        flash("Rôle administrateur invalide.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="invitations"))
    if User.query.filter(db.func.lower(User.email) == email).first():
        flash("Un compte utilise déjà cette adresse e-mail.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="invitations"))

    base_user = re.sub(r"[^a-z0-9]+", ".", email.split("@")[0]).strip(".")[:24] or "admin"
    username = base_user
    n = 1
    while User.query.filter(db.func.lower(User.username) == username.lower()).first():
        username = f"{base_user}{n}"
        n += 1

    import secrets
    user = User(
        username=username,
        real_name=real_name,
        email=email,
        phone=phone or None,
        role=role,
        account_status="invited",
        is_verified=True,
        allowed_modules=json.dumps(selected_modules) if selected_modules else None,
        created_by_id=current_user.id,
    )
    user.set_password(secrets.token_urlsafe(24))
    db.session.add(user)
    db.session.flush()
    link = issue_setup_link(user, hours=72)
    db.session.commit()

    sent = _send_setup_email(user, link, kind="invitation")
    record(
        "ADMIN_INVITED",
        "security",
        "User",
        user.id,
        user.real_name or user.username,
        meta={"email": email, "role": role, "modules": selected_modules, "email_sent": sent},
        commit=True,
    )
    if sent:
        flash(f"Invitation envoyée à {email} (valable 72 heures).", "success")
    else:
        flash(f"Compte créé pour {email}, mais l'envoi de l'e-mail d'invitation a échoué.", "warning")
    return redirect(url_for("superadmin.auth_emails", tab="invitations"))


@superadmin_bp.route("/superadmin/settings/auth-emails/invitations/<int:uid>/resend", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_invite_resend(uid):
    _check_csrf()
    from app.routes.sa_admins import _send_setup_email, issue_setup_link
    user = db.get_or_404(User, uid)
    if user.role == "client" or user.id == current_user.id:
        flash("Action non autorisée sur ce compte.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="invitations"))
    if user.account_status == "deactivated":
        user.account_status = "invited"
    link = issue_setup_link(user, hours=72)
    db.session.commit()
    sent = _send_setup_email(user, link, kind="invitation")
    record("ADMIN_INVITATION_RESENT", "security", "User", user.id, user.email, meta={"sent": sent}, commit=True)
    flash(
        f"Invitation renvoyée à {user.email}." if sent else f"Échec du renvoi d'invitation à {user.email}.",
        "success" if sent else "danger",
    )
    return redirect(url_for("superadmin.auth_emails", tab="invitations"))


@superadmin_bp.route("/superadmin/settings/auth-emails/invitations/<int:uid>/revoke", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_invite_revoke(uid):
    _check_csrf()
    user = db.get_or_404(User, uid)
    if user.role in ("client", "super_admin") or user.id == current_user.id:
        flash("Impossible de révoquer ce compte.", "danger")
        return redirect(url_for("superadmin.auth_emails", tab="invitations"))
    user.reset_token_hash = None
    user.reset_token_expiry = None
    if user.account_status == "invited":
        user.account_status = "deactivated"
    record("ADMIN_INVITATION_REVOKED", "security", "User", user.id, user.email, commit=False)
    db.session.commit()
    flash(f"Invitation révoquée pour {user.email}.", "warning")
    return redirect(url_for("superadmin.auth_emails", tab="invitations"))


@superadmin_bp.route("/superadmin/settings/auth-emails/security", methods=["POST"])
@login_required
@super_admin_only
def auth_emails_security_save():
    _check_csrf()
    otp_exp = max(3, min(60, request.form.get("otp_expiry_minutes", type=int) or 10))
    otp_cd = max(15, min(300, request.form.get("otp_resend_cooldown_seconds", type=int) or 60))
    otp_max = max(3, min(10, request.form.get("otp_max_attempts", type=int) or 5))
    pw_min = max(8, min(24, request.form.get("password_min_length", type=int) or 8))
    pw_num = "1" if request.form.get("password_require_number") == "1" else "0"
    pw_spec = "1" if request.form.get("password_require_special") == "1" else "0"
    login_max = max(3, min(20, request.form.get("login_max_failures", type=int) or 5))
    login_lock = max(5, min(120, request.form.get("login_lock_minutes", type=int) or 15))
    req_verif = "1" if request.form.get("require_email_verification") == "1" else "0"

    updates = {
        "auth_otp_expiry_minutes": str(otp_exp),
        "auth_otp_resend_cooldown": str(otp_cd),
        "auth_otp_max_attempts": str(otp_max),
        "auth_password_min_length": str(pw_min),
        "auth_password_require_number": pw_num,
        "auth_password_require_special": pw_spec,
        "auth_login_max_failures": str(login_max),
        "auth_login_lock_minutes": str(login_lock),
        "auth_require_email_verification": req_verif,
    }
    for k, v in updates.items():
        set_setting(k, v, current_user.id)

    record("AUTH_SECURITY_SETTINGS_UPDATED", "security", meta=updates, commit=False)
    db.session.commit()
    flash("Paramètres de sécurité d'authentification enregistrés.", "success")
    return redirect(url_for("superadmin.auth_emails", tab="security"))


@superadmin_bp.route("/api/superadmin/email-activity", methods=["GET"])
@login_required
@super_admin_only
def api_email_activity():
    """JSON endpoint for Email Activity filtering & monitoring."""
    recipient = (request.args.get("recipient") or "").strip()
    email_type = (request.args.get("email_type") or "").strip()
    status = (request.args.get("status") or "").strip()
    limit = min(100, max(1, request.args.get("limit", 30, type=int) or 30))

    q = EmailLog.query
    if recipient:
        q = q.filter(EmailLog.email.ilike(f"%{recipient}%"))
    if email_type:
        q = q.filter(EmailLog.email_type == email_type)
    if status:
        q = q.filter(EmailLog.status == status)
    rows = q.order_by(EmailLog.created_at.desc()).limit(limit).all()
    return jsonify({
        "items": [
            {
                "id": r.id,
                "recipient": r.email,
                "email_type": r.email_type or "general",
                "subject": r.subject,
                "provider": r.provider or "resend",
                "provider_message_id": r.provider_message_id,
                "status": r.status,
                "error_message": r.error_message,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
            }
            for r in rows
        ]
    })


# ── Super Admin → Communication → Email Notifications ────────────────────────

@superadmin_bp.route("/superadmin/communication/email-notifications", methods=["GET"])
@login_required
@super_admin_only
def email_notifications():
    from app.models import EmailNotificationOutbox
    from app.services.notification_engine import EVENT_CATALOG

    f_client = (request.args.get("client") or "").strip()
    f_type = (request.args.get("event_type") or "").strip()
    f_status = (request.args.get("status") or "").strip()
    f_ref = (request.args.get("reference") or "").strip()
    f_from = (request.args.get("date_from") or "").strip()
    f_to = (request.args.get("date_to") or "").strip()

    q = EmailNotificationOutbox.query
    if f_client:
        like = f"%{f_client}%"
        q = q.filter(or_(EmailNotificationOutbox.recipient_email.ilike(like), EmailNotificationOutbox.recipient_name.ilike(like)))
    if f_type:
        q = q.filter(EmailNotificationOutbox.event_type == f_type)
    if f_status:
        q = q.filter(EmailNotificationOutbox.status == f_status)
    if f_ref:
        q = q.filter(EmailNotificationOutbox.reference.ilike(f"%{f_ref}%"))
    if f_from:
        try:
            q = q.filter(EmailNotificationOutbox.created_at >= datetime.strptime(f_from, "%Y-%m-%d"))
        except ValueError:
            pass
    if f_to:
        try:
            q = q.filter(EmailNotificationOutbox.created_at < datetime.strptime(f_to, "%Y-%m-%d") + timedelta(days=1))
        except ValueError:
            pass

    rows, pg = _paginate(q.order_by(EmailNotificationOutbox.created_at.desc()), 25)

    total = EmailNotificationOutbox.query.count()
    sent = EmailNotificationOutbox.query.filter_by(status="sent").count()
    delivered = EmailNotificationOutbox.query.filter_by(status="delivered").count()
    bounced = EmailNotificationOutbox.query.filter_by(status="bounced").count()
    failed = EmailNotificationOutbox.query.filter_by(status="failed").count()
    pending = EmailNotificationOutbox.query.filter_by(status="pending").count()
    denom = max(1, sent + delivered + bounced + failed)
    delivery_rate = round(((sent + delivered) / denom) * 100, 1) if (sent + delivered + bounced + failed) else 100.0

    overview = {
        "total": total,
        "sent": sent,
        "delivered": delivered,
        "bounced": bounced,
        "failed": failed,
        "pending": pending,
        "delivery_rate": delivery_rate,
    }
    return render_template(
        "superadmin/email_notifications.html",
        overview=overview,
        rows=rows,
        pg=pg,
        event_catalog=EVENT_CATALOG,
        status_badges=STATUS_BADGES,
        filters={
            "client": f_client,
            "event_type": f_type,
            "status": f_status,
            "reference": f_ref,
            "date_from": f_from,
            "date_to": f_to,
        },
    )


@superadmin_bp.route("/superadmin/communication/email-notifications/<int:oid>/detail", methods=["GET"])
@login_required
@super_admin_only
def email_notification_detail(oid):
    from app.models import EmailNotificationOutbox
    row = db.get_or_404(EmailNotificationOutbox, oid)
    events = []
    if row.webhook_events_json:
        try:
            events = json.loads(row.webhook_events_json)
        except Exception:
            events = []
    return jsonify({
        "id": row.id,
        "recipient_email": row.recipient_email,
        "recipient_name": row.recipient_name,
        "event_type": row.event_type,
        "reference": row.reference,
        "subject": row.subject,
        "status": row.status,
        "attempts": row.attempts,
        "provider_message_id": row.provider_message_id,
        "last_error": row.last_error,
        "html_content": row.html_content,
        "webhook_events": events,
        "created_at": row.created_at.strftime("%d/%m/%Y %H:%M") if row.created_at else "",
    })


@superadmin_bp.route("/superadmin/communication/email-notifications/<int:oid>/retry", methods=["POST"])
@login_required
@super_admin_only
def email_notification_retry(oid):
    _check_csrf()
    from app.services.notification_engine import retry_outbox_item
    res = retry_outbox_item(oid)
    record("EMAIL_NOTIFICATION_RETRIED", "settings", "EmailNotificationOutbox", oid, meta=res, commit=True)
    if res.get("ok"):
        flash(f"Notification #{oid} renvoyée avec succès (ID Resend : {res.get('provider_message_id') or 'ok'}).", "success")
    else:
        flash(f"Renvoi impossible : {res.get('error')}", "danger")
    return redirect(url_for("superadmin.email_notifications"))


@superadmin_bp.route("/superadmin/communication/email-notifications/run-reminders", methods=["POST"])
@login_required
@super_admin_only
def email_notifications_run_reminders():
    _check_csrf()
    from app.services.reminder_scheduler import run_scheduled_reminders
    summary = run_scheduled_reminders()
    record("EMAIL_REMINDERS_TRIGGERED", "settings", meta=summary, commit=True)
    flash(
        f"Cycle de rappels exécuté ({summary['ran_at_wat']}) — "
        f"Véhicules: {summary['vehicle_pickups']}, Check-in: {summary['apartment_checkins']}, "
        f"Factures: {summary['outstanding_payments']}, Contrats: {summary['contract_expiries']}.",
        "success",
    )
    return redirect(url_for("superadmin.email_notifications"))
