"""Centralized Automated Email Notification Engine (Transactional Outbox + Idempotency + Retries).

Every important client operation and administrator action emits a structured business
event through ``emit_notification(...)`` strictly AFTER the database transaction has
committed. Email delivery failures NEVER roll back bookings, payments, or contracts.

Key guarantees:
- Transactional outbox (``EmailNotificationOutbox``) with unique ``idempotency_key``
- Zero duplicate emails on retries or duplicate event triggers
- Bilingual French (fr) & English (en) responsive HTML + plain-text templates
- Client notification preferences & HMAC-signed marketing unsubscribe enforcement
- Mandatory security / financial transactional emails bypass marketing opt-out
- Controlled retries (up to 3 attempts) + Super Admin manual retry endpoint
"""
import hashlib
import hmac
import html as _html
import logging
import os
import secrets
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import EmailNotificationOutbox, EmailTemplate
from app.services.email_service import (
    COMPANY_WEBSITE,
    _base_html,
    _normalize_lang,
    _strip_html,
    interpolate_template,
    send_email_detailed,
)

logger = logging.getLogger(__name__)

# Categories that are ALWAYS sent regardless of marketing/optional preferences
MANDATORY_CATEGORIES = {"security", "transactional", "financial"}

# Complete event catalog: event_type -> (category, fr_title, en_title, fr_intro, en_intro)
EVENT_CATALOG = {
    # Account & Authentication
    "account_welcome": ("transactional", "Bienvenue chez 3M SERVICES VIP", "Welcome to 3M SERVICES VIP",
        "Votre compte client VIP 3M SERVICES est créé.", "Your 3M SERVICES VIP client account has been created."),
    "account_activated": ("security", "Votre compte est activé – 3M SERVICES", "Your account is active – 3M SERVICES",
        "Votre adresse e-mail est vérifiée et votre compte 3M SERVICES est désormais actif.", "Your email is verified and your 3M SERVICES account is now active."),
    "account_security_alert": ("security", "Alerte de sécurité sur votre compte – 3M SERVICES", "Security alert on your account – 3M SERVICES",
        "Une activité de sécurité importante a été détectée sur votre compte.", "An important security event was recorded on your account."),

    # Vehicle Reservations
    "booking_request_received": ("booking_updates", "Demande de réservation reçue – 3M SERVICES", "Booking request received – 3M SERVICES",
        "Nous avons bien reçu votre demande de réservation de véhicule VIP.", "We have received your VIP vehicle booking request."),
    "quotation_prepared": ("booking_updates", "Votre devis VIP est prêt – 3M SERVICES", "Your VIP quotation is ready – 3M SERVICES",
        "Notre équipe a préparé votre devis détaillé pour votre location.", "Our team has prepared your detailed rental quotation."),
    "quotation_sent": ("booking_updates", "Devis de location envoyé – 3M SERVICES", "Rental quotation sent – 3M SERVICES",
        "Retrouvez ci-dessous les détails de votre devis de location VIP.", "Please find below the details of your VIP rental quotation."),
    "quotation_accepted": ("booking_updates", "Devis accepté – 3M SERVICES", "Quotation accepted – 3M SERVICES",
        "Votre acceptation du devis a bien été enregistrée.", "Your quotation acceptance has been recorded."),
    "booking_confirmed": ("booking_updates", "Réservation véhicule confirmée – 3M SERVICES", "Vehicle booking confirmed – 3M SERVICES",
        "Bonne nouvelle ! Votre réservation de véhicule VIP est officiellement confirmée.", "Great news! Your VIP vehicle booking is officially confirmed."),
    "booking_rejected": ("booking_updates", "Mise à jour de votre demande – 3M SERVICES", "Booking request update – 3M SERVICES",
        "Votre demande de réservation n'a pas pu être validée aux conditions demandées.", "Your booking request could not be approved under the requested terms."),
    "booking_cancelled": ("booking_updates", "Réservation annulée – 3M SERVICES", "Booking cancelled – 3M SERVICES",
        "Votre réservation a été annulée conformément à votre demande ou mise à jour.", "Your booking has been cancelled."),
    "booking_modified": ("booking_updates", "Modification de votre réservation – 3M SERVICES", "Booking updated – 3M SERVICES",
        "Des informations de votre réservation ont été mises à jour par notre équipe.", "Details of your booking have been updated by our team."),
    "vehicle_assigned": ("booking_updates", "Véhicule attribué à votre mission – 3M SERVICES", "Vehicle assigned to your booking – 3M SERVICES",
        "Un véhicule VIP de notre flotte a été attribué à votre réservation.", "A VIP vehicle from our fleet has been assigned to your booking."),
    "driver_assigned": ("booking_updates", "Chauffeur exécutif attribué – 3M SERVICES", "Executive chauffeur assigned – 3M SERVICES",
        "Votre chauffeur professionnel dédié a été assigné à votre mission.", "Your dedicated professional chauffeur has been assigned to your trip."),
    "vehicle_pickup_reminder": ("service_reminders", "Rappel de prise en charge véhicule – 3M SERVICES", "Upcoming vehicle pickup reminder – 3M SERVICES",
        "Votre prise en charge de véhicule VIP approche.", "Your VIP vehicle pickup is coming up soon."),
    "mission_started": ("booking_updates", "Votre mission a démarré – 3M SERVICES", "Your trip has started – 3M SERVICES",
        "Votre véhicule et/ou chauffeur sont désormais en mission.", "Your vehicle and/or chauffeur mission is now underway."),
    "mission_completed": ("booking_updates", "Mission terminée – Merci d'avoir choisi 3M SERVICES", "Trip completed – Thank you for choosing 3M SERVICES",
        "Votre mission s'est achevée avec succès. Merci pour votre confiance.", "Your trip has been completed successfully. Thank you for choosing us."),
    "extension_requested": ("booking_updates", "Demande de prolongation reçue – 3M SERVICES", "Rental extension requested – 3M SERVICES",
        "Nous avons bien enregistré votre demande de prolongation de location.", "We have received your rental extension request."),
    "extension_approved": ("booking_updates", "Prolongation de location approuvée – 3M SERVICES", "Rental extension approved – 3M SERVICES",
        "Votre demande de prolongation de location a été approuvée.", "Your rental extension request has been approved."),
    "extension_rejected": ("booking_updates", "Demande de prolongation refusée – 3M SERVICES", "Rental extension declined – 3M SERVICES",
        "Nous ne pouvons malheureusement pas prolonger cette location aux dates demandées.", "We are unable to approve the extension for the requested dates."),
    "additional_charges_recorded": ("payment_notifications", "Frais supplémentaires enregistrés – 3M SERVICES", "Additional charges recorded – 3M SERVICES",
        "Des frais supplémentaires ont été enregistrés sur votre dossier de location.", "Additional charges have been recorded on your rental file."),

    # Apartment Reservations
    "apartment_request_received": ("booking_updates", "Demande de résidence meublée reçue – 3M SERVICES", "Apartment reservation request received – 3M SERVICES",
        "Nous avons bien reçu votre demande de réservation de résidence meublée VIP.", "We have received your VIP furnished residence booking request."),
    "apartment_confirmed": ("booking_updates", "Réservation de résidence confirmée – 3M SERVICES", "Apartment reservation confirmed – 3M SERVICES",
        "Votre séjour en résidence meublée VIP 3M SERVICES est confirmé.", "Your stay at our VIP furnished residence is confirmed."),
    "apartment_rejected": ("booking_updates", "Demande de résidence non retenue – 3M SERVICES", "Apartment reservation declined – 3M SERVICES",
        "La résidence demandée n'est pas disponible pour ces dates.", "The requested residence is unavailable for those dates."),
    "apartment_modified": ("booking_updates", "Modification de votre séjour – 3M SERVICES", "Apartment reservation updated – 3M SERVICES",
        "Les détails de votre réservation de résidence ont été mis à jour.", "Your apartment reservation details have been updated."),
    "apartment_cancelled": ("booking_updates", "Réservation de résidence annulée – 3M SERVICES", "Apartment reservation cancelled – 3M SERVICES",
        "Votre réservation de résidence meublée a été annulée.", "Your apartment reservation has been cancelled."),
    "apartment_checkin_reminder": ("service_reminders", "Rappel d'arrivée (Check-in) – 3M SERVICES", "Apartment check-in reminder – 3M SERVICES",
        "Votre arrivée dans votre résidence meublée VIP est prévue prochainement.", "Your check-in at our VIP furnished residence is coming up."),
    "apartment_checkout_reminder": ("service_reminders", "Rappel de départ (Check-out) – 3M SERVICES", "Apartment checkout reminder – 3M SERVICES",
        "Votre départ de la résidence est prévu aujourd'hui.", "Your residence checkout is scheduled for today."),

    # Payments & Invoices
    "payment_initiated": ("payment_notifications", "Paiement initié – 3M SERVICES", "Payment initiated – 3M SERVICES",
        "Votre transaction de paiement a été initiée et est en cours de vérification.", "Your payment transaction has been initiated and is being verified."),
    "payment_successful": ("financial", "Reçu de paiement confirmé – 3M SERVICES", "Confirmed payment receipt – 3M SERVICES",
        "Votre paiement a été vérifié et confirmé avec succès.", "Your payment has been verified and confirmed."),
    "payment_partial": ("financial", "Paiement partiel enregistré – 3M SERVICES", "Partial payment recorded – 3M SERVICES",
        "Un versement partiel a été enregistré sur votre dossier.", "A partial payment has been recorded on your account."),
    "payment_failed": ("financial", "Échec de paiement – 3M SERVICES", "Payment failed – 3M SERVICES",
        "Votre tentative de paiement n'a pas abouti. Aucun débit définitif n'a été confirmé.", "Your payment attempt did not succeed."),
    "payment_refunded": ("financial", "Confirmation de remboursement – 3M SERVICES", "Refund confirmation – 3M SERVICES",
        "Votre remboursement a été traité et enregistré par notre service financier.", "Your refund has been processed by our finance team."),
    "invoice_generated": ("financial", "Nouvelle facture émise – 3M SERVICES", "New invoice issued – 3M SERVICES",
        "Une nouvelle facture officielle 3M SERVICES est disponible pour votre dossier.", "A new official 3M SERVICES invoice has been issued for your file."),
    "invoice_updated": ("financial", "Facture mise à jour – 3M SERVICES", "Invoice updated – 3M SERVICES",
        "Votre facture a été mise à jour. Consultez le récapitulatif ci-dessous.", "Your invoice has been updated. Please review the summary below."),
    "payment_outstanding_reminder": ("payment_notifications", "Rappel de solde en attente – 3M SERVICES", "Outstanding balance reminder – 3M SERVICES",
        "Un solde reste à régler sur votre facture 3M SERVICES.", "An outstanding balance remains due on your 3M SERVICES invoice."),

    # Contracts
    "contract_generated": ("transactional", "Contrat de location généré – 3M SERVICES", "Rental contract generated – 3M SERVICES",
        "Votre contrat officiel 3M SERVICES a été généré.", "Your official 3M SERVICES contract has been generated."),
    "contract_sent": ("transactional", "Contrat de location envoyé – 3M SERVICES", "Rental contract sent – 3M SERVICES",
        "Votre contrat de location est prêt pour consultation.", "Your rental contract is ready for review."),
    "contract_signed": ("transactional", "Contrat signé et actif – 3M SERVICES", "Contract signed and active – 3M SERVICES",
        "Votre contrat de location est désormais signé et actif.", "Your rental contract is now signed and active."),
    "contract_renewed": ("transactional", "Contrat renouvelé – 3M SERVICES", "Contract renewed – 3M SERVICES",
        "Votre contrat 3M SERVICES a été renouvelé avec succès.", "Your 3M SERVICES contract has been renewed."),
    "contract_expiring_soon": ("service_reminders", "Votre contrat arrive à échéance – 3M SERVICES", "Your contract is approaching expiry – 3M SERVICES",
        "Votre contrat 3M SERVICES arrive bientôt à son terme.", "Your 3M SERVICES contract is approaching its end date."),
    "contract_terminated": ("transactional", "Contrat clôturé – 3M SERVICES", "Contract terminated – 3M SERVICES",
        "Votre contrat 3M SERVICES a été clôturé.", "Your 3M SERVICES contract has been closed."),

    # Customer Support
    "support_request_received": ("transactional", "Demande de support reçue – 3M SERVICES", "Support request received – 3M SERVICES",
        "Notre conciergerie VIP a bien reçu votre message et vous répondra rapidement.", "Our VIP concierge received your message and will reply shortly."),
    "support_admin_response": ("transactional", "Nouvelle réponse de la conciergerie 3M SERVICES", "New reply from 3M SERVICES concierge",
        "Un conseiller 3M SERVICES vient de répondre à votre conversation.", "A 3M SERVICES advisor has replied to your conversation."),
    "support_resolved": ("transactional", "Votre demande a été résolue – 3M SERVICES", "Your support request has been resolved – 3M SERVICES",
        "Votre demande d'assistance a été marquée comme résolue.", "Your support request has been marked as resolved."),
    "support_closed": ("transactional", "Conversation clôturée – 3M SERVICES", "Support conversation closed – 3M SERVICES",
        "Votre ticket d'assistance a été clôturé.", "Your support ticket has been closed."),

    # Reviews
    "review_request": ("service_reminders", "Partagez votre avis – 3M SERVICES", "Share your feedback – 3M SERVICES",
        "Comment s'est passée votre expérience avec 3M SERVICES ? Votre avis compte.", "How was your experience with 3M SERVICES? We value your feedback."),
    "review_submitted": ("transactional", "Merci pour votre avis – 3M SERVICES", "Thank you for your review – 3M SERVICES",
        "Nous avons bien enregistré votre avis client.", "We have received your customer review."),
    "review_admin_response": ("transactional", "Réponse à votre avis client – 3M SERVICES", "Response to your review – 3M SERVICES",
        "Notre équipe a répondu à votre avis client.", "Our team has replied to your review."),

    # Promotional / Marketing (honors marketing opt-out & unsubscribe!)
    "promotional_offer": ("promotional", "Offre VIP exclusive – 3M SERVICES", "Exclusive VIP Offer – 3M SERVICES",
        "Profitez d'une offre privilège réservée aux clients 3M SERVICES.", "Enjoy an exclusive privilege offer for 3M SERVICES clients."),
    "visitor_revisit_reminder": ("promotional", "Nous serions ravis de vous revoir sur 3M SERVICES", "We'd love to welcome you back to 3M SERVICES",
        "Merci pour votre visite d'hier sur 3M SERVICES ! Revenez découvrir nos véhicules VIP avec chauffeur et nos résidences meublées disponibles à Yaoundé.",
        "Thank you for visiting 3M SERVICES yesterday! Come back anytime to explore our VIP chauffeur-driven fleet and furnished residences in Yaoundé."),
}


def _unsubscribe_secret() -> bytes:
    secret = os.environ.get("SECRET_KEY") or "3m-services-unsub-secret"
    try:
        secret = current_app.config.get("SECRET_KEY") or secret
    except RuntimeError:
        pass
    return str(secret).encode("utf-8")


def generate_unsubscribe_token(email: str) -> str:
    clean = str(email or "").strip().lower()
    sig = hmac.new(_unsubscribe_secret(), clean.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    import base64
    b64_email = base64.urlsafe_b64encode(clean.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{b64_email}.{sig}"


def verify_unsubscribe_token(token: str):
    if not token or "." not in token:
        return None
    b64_email, sig = token.rsplit(".", 1)
    import base64
    padded = b64_email + "=" * (-len(b64_email) % 4)
    try:
        email = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8").strip().lower()
    except Exception:
        return None
    expected = hmac.new(_unsubscribe_secret(), email.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return email if hmac.compare_digest(sig, expected) else None


def _is_suppressed_by_preferences(category: str, preferences: dict = None) -> bool:
    """Return True if optional category is disabled in client preferences."""
    if category in MANDATORY_CATEGORIES:
        return False
    if not preferences or not isinstance(preferences, dict):
        return False
    if category in ("promotional", "marketing"):
        if preferences.get("marketingConsent") is False or preferences.get("promoOffers") is False or preferences.get("unsubscribedMarketing") is True:
            return True
    if category == "booking_updates" and preferences.get("bookingUpdates") is False:
        return True
    if category == "payment_notifications" and preferences.get("paymentNotifications") is False:
        return True
    if category == "service_reminders" and preferences.get("serviceReminders") is False:
        return True
    return False


def _build_event_html_and_subject(event_type: str, data: dict, lang: str, category: str, recipient_email: str) -> tuple:
    """Build bilingual subject, HTML body, and plain text for any business event."""
    lang = _normalize_lang(lang)
    meta = EVENT_CATALOG.get(event_type)
    if meta:
        _, fr_sub, en_sub, fr_intro, en_intro = meta
        subject = en_sub if lang == "en" else fr_sub
        intro = en_intro if lang == "en" else fr_intro
    else:
        subject = f"Notification – 3M SERVICES"
        intro = "Mise à jour de votre dossier 3M SERVICES." if lang == "fr" else "Update on your 3M SERVICES account."

    # Check if Super Admin customized a template for this event_type
    tpl_row = None
    try:
        tpl_row = EmailTemplate.query.filter_by(slug=event_type, lang=lang).first()
    except Exception:
        tpl_row = None

    name = str(data.get("name") or data.get("client_name") or ("Client VIP" if lang == "fr" else "VIP Client"))
    ref = str(data.get("reference") or "")

    if tpl_row:
        subject = interpolate_template(tpl_row.subject, data, escape_values=False)
        body = interpolate_template(tpl_row.body_html, data, escape_values=True)
    else:
        greeting = f"Hello <strong>{_html.escape(name)}</strong>," if lang == "en" else f"Bonjour <strong>{_html.escape(name)}</strong>,"
        parts = [f"<p>{greeting}</p>", f"<p>{_html.escape(intro)}</p>"]
        if ref:
            ref_lbl = "REFERENCE" if lang == "en" else "RÉFÉRENCE"
            parts.append(f'<div class="ref-box">{ref_lbl} : {_html.escape(ref)}</div>')

        if data.get("change_summary"):
            parts.append(f'<div class="notice"><strong>{"What changed:" if lang == "en" else "Ce qui a changé :"}</strong> {_html.escape(str(data["change_summary"]))}</div>')

        detail_fields = [
            ("vehicle", "Véhicule", "Vehicle"),
            ("apartment", "Résidence", "Residence"),
            ("driver", "Chauffeur", "Chauffeur"),
            ("date", "Date", "Date"),
            ("pickup_date", "Départ / Prise en charge", "Pickup / Start"),
            ("return_date", "Retour / Fin", "Return / End"),
            ("location", "Lieu", "Location"),
            ("amount", "Montant", "Amount"),
            ("balance", "Solde restant", "Remaining balance"),
            ("method", "Moyen de paiement", "Payment method"),
            ("status", "Statut", "Status"),
            ("next_steps", "Prochaines étapes", "Next steps"),
            ("message_excerpt", "Message", "Message"),
        ]
        rows = []
        for key, lbl_fr, lbl_en in detail_fields:
            val = data.get(key)
            if val is not None and str(val).strip() != "":
                rows.append(f"<tr><td>{lbl_en if lang == 'en' else lbl_fr}</td><td><strong>{_html.escape(str(val))}</strong></td></tr>")
        if rows:
            parts.append(f'<table class="info">{"".join(rows)}</table>')

        cta_url = data.get("action_url") or f"{COMPANY_WEBSITE}/account/dashboard"
        cta_label = data.get("action_label") or ("Access my VIP account" if lang == "en" else "Accéder à mon espace client VIP")
        parts.append(f'<div class="btn-wrap"><a class="btn" href="{_html.escape(str(cta_url))}">{_html.escape(str(cta_label))}</a></div>')

        if category in ("promotional", "marketing"):
            unsub_tok = generate_unsubscribe_token(recipient_email)
            unsub_url = f"{COMPANY_WEBSITE}/api/client/unsubscribe?token={unsub_tok}"
            unsub_txt = (
                f'You are receiving this promotional email based on your communication preferences. <a href="{unsub_url}">Unsubscribe from marketing emails</a>.'
                if lang == "en"
                else f'Vous recevez cet e-mail promotionnel selon vos préférences. <a href="{unsub_url}">Se désinscrire des e-mails marketing</a>.'
            )
            parts.append(f'<p class="muted" style="margin-top:16px;">{unsub_txt}</p>')

        body = "\n".join(parts)

    full_html = _base_html(subject, body, lang=lang)
    plain_text = _strip_html(body)
    return subject, full_html, plain_text


def emit_notification(
    event_type: str,
    recipient_email: str,
    data: dict = None,
    *,
    user_id: int = None,
    reference: str = None,
    lang: str = "fr",
    idempotency_key: str = None,
    category: str = None,
    preferences: dict = None,
    attachment_name: str = None,
    attachment_b64: str = None,
    dispatch_now: bool = True,
) -> dict:
    """Create an idempotent transactional outbox entry and dispatch via Resend.

    Never raises unhandled exceptions so calling business flows (bookings/payments) are never rolled back.
    """
    data = dict(data or {})
    clean_email = str(recipient_email or "").strip().lower()
    if not clean_email or "@" not in clean_email or clean_email.endswith((".invalid", "visiteur.3mservices.cm")):
        return {"ok": False, "skipped": True, "reason": "invalid_or_missing_email"}

    resolved_lang = _normalize_lang(lang)
    meta = EVENT_CATALOG.get(event_type)
    resolved_category = category or (meta[0] if meta else "transactional")
    ref_val = str(reference or data.get("reference") or "")[:80] or None
    idem_key = (idempotency_key or f"{event_type}:{clean_email}:{ref_val or secrets.token_hex(8)}")[:160]

    try:
        # 1. Idempotency check
        existing = EmailNotificationOutbox.query.filter_by(idempotency_key=idem_key).first()
        if existing:
            logger.info("[NOTIFY] Duplicate event suppressed idempotency_key=%s", idem_key)
            return {
                "ok": existing.status in ("sent", "delivered"),
                "duplicate": True,
                "outbox_id": existing.id,
                "status": existing.status,
                "provider_message_id": existing.provider_message_id,
            }

        # 2. Check if template was deactivated by Super Admin (optional events only)
        if resolved_category not in MANDATORY_CATEGORIES:
            tpl_row = EmailTemplate.query.filter_by(slug=event_type, lang=resolved_lang).first()
            if tpl_row and not tpl_row.is_active:
                logger.info("[NOTIFY] Template %s (%s) deactivated by Super Admin", event_type, resolved_lang)
                return {"ok": False, "suppressed": True, "reason": "template_inactive"}

        # 3. Render content
        subject, html_content, text_content = _build_event_html_and_subject(
            event_type=event_type,
            data=data,
            lang=resolved_lang,
            category=resolved_category,
            recipient_email=clean_email,
        )

        # 4. Preference / Marketing unsubscribe check
        suppressed = _is_suppressed_by_preferences(resolved_category, preferences)

        row = EmailNotificationOutbox(
            idempotency_key=idem_key,
            event_type=event_type[:80],
            category=resolved_category[:40],
            recipient_email=clean_email[:160],
            recipient_name=str(data.get("name") or data.get("client_name") or "")[:120] or None,
            user_id=user_id,
            reference=ref_val,
            lang=resolved_lang,
            subject=subject[:255],
            html_content=html_content,
            text_content=text_content,
            status="suppressed" if suppressed else "pending",
            attempts=0,
            max_attempts=3,
        )
        db.session.add(row)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            existing = EmailNotificationOutbox.query.filter_by(idempotency_key=idem_key).first()
            return {"ok": True, "duplicate": True, "outbox_id": existing.id if existing else None}

        if suppressed:
            logger.info("[NOTIFY] Suppressed by client preference event=%s email=%s", event_type, clean_email)
            return {"ok": True, "suppressed": True, "outbox_id": row.id, "status": "suppressed"}

        if not dispatch_now:
            return {"ok": True, "queued": True, "outbox_id": row.id, "status": "pending"}

        return _dispatch_outbox_row(row, attachment_name=attachment_name, attachment_b64=attachment_b64)
    except Exception as exc:
        db.session.rollback()
        logger.error("[NOTIFY] Failed to emit %s to %s: %s", event_type, clean_email, exc, exc_info=True)
        return {"ok": False, "error": str(exc)}


def _dispatch_outbox_row(row: EmailNotificationOutbox, attachment_name=None, attachment_b64=None) -> dict:
    """Send a single outbox row via Resend and update attempt counters / retry schedule."""
    if row.status in ("sent", "delivered", "suppressed"):
        return {"ok": True, "duplicate": True, "outbox_id": row.id, "status": row.status}

    row.attempts = (row.attempts or 0) + 1
    row.updated_at = datetime.utcnow()
    result = send_email_detailed(
        to_email=row.recipient_email,
        subject=row.subject,
        html_content=row.html_content,
        text_content=row.text_content,
        attachment_name=attachment_name,
        attachment_b64=attachment_b64,
        user_id=row.user_id,
        email_type=row.event_type,
        tags=[{"name": "category", "value": row.event_type}],
    )
    if result.get("ok"):
        row.status = "sent"
        row.provider_message_id = result.get("id")
        row.sent_at = datetime.utcnow()
        row.last_error = None
        row.next_retry_at = None
        # Attach reference to the corresponding EmailLog row if present
        if row.reference and row.provider_message_id:
            try:
                from app.models import EmailLog
                log = EmailLog.query.filter_by(provider_message_id=row.provider_message_id).first()
                if log:
                    log.reference = row.reference
            except Exception:
                pass
    else:
        row.status = "failed"
        row.last_error = str(result.get("error") or "Delivery failed")[:1000]
        if row.attempts < (row.max_attempts or 3):
            backoff_min = 5 * row.attempts
            row.next_retry_at = datetime.utcnow() + timedelta(minutes=backoff_min)
        else:
            row.next_retry_at = None
    db.session.commit()
    return {
        "ok": bool(result.get("ok")),
        "outbox_id": row.id,
        "status": row.status,
        "provider_message_id": row.provider_message_id,
        "error": row.last_error,
    }


def retry_outbox_item(outbox_id: int) -> dict:
    """Manually retry an eligible failed/bounced outbox item without duplicating sent emails."""
    row = db.session.get(EmailNotificationOutbox, outbox_id)
    if not row:
        return {"ok": False, "error": "Notification introuvable."}
    if row.status in ("sent", "delivered"):
        return {"ok": False, "error": "Cet e-mail a déjà été envoyé ou délivré (renvoi bloqué pour éviter un doublon)."}
    if row.status == "suppressed":
        return {"ok": False, "error": "Cet e-mail a été supprimé selon les préférences marketing du client."}
    return _dispatch_outbox_row(row)


def process_pending_retries(limit: int = 20) -> dict:
    """Process due failed/pending outbox notifications."""
    now = datetime.utcnow()
    due = (
        EmailNotificationOutbox.query.filter(
            EmailNotificationOutbox.status.in_(["pending", "failed"]),
            EmailNotificationOutbox.attempts < EmailNotificationOutbox.max_attempts,
            db.or_(
                EmailNotificationOutbox.next_retry_at == None,  # noqa: E711
                EmailNotificationOutbox.next_retry_at <= now,
            ),
        )
        .order_by(EmailNotificationOutbox.created_at.asc())
        .limit(limit)
        .all()
    )
    retried = sent = failed = 0
    for row in due:
        retried += 1
        res = _dispatch_outbox_row(row)
        if res.get("ok"):
            sent += 1
        else:
            failed += 1
    return {"retried": retried, "sent": sent, "failed": failed}
