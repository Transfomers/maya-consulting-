"""Scheduled Reminders & Outbox Retry Runner (Cameroon WAT = UTC+1).

Checks eligible records (strictly skipping cancelled/completed/paid records) and emits
idempotent notifications for:
  - Upcoming vehicle pickups (next 24 hours)
  - Apartment check-in (next 24 hours)
  - Apartment checkout (today)
  - Outstanding invoices/payments (unpaid/partial due within 48h or overdue)
  - Contracts approaching expiry (within 7 days)
  - Pending/failed outbox retries
"""
import logging
import threading
import time
from datetime import datetime, timedelta

from app.services.notification_engine import emit_notification, process_pending_retries

logger = logging.getLogger(__name__)

WAT_OFFSET = timedelta(hours=1)
_scheduler_started = False


def run_scheduled_reminders(now_utc: datetime = None) -> dict:
    """Run all reminder checks idempotently. Safe to call manually or on a timer."""
    now = now_utc or datetime.utcnow()
    now_wat = now + WAT_OFFSET
    today_wat = now_wat.date()
    summary = {
        "ran_at_wat": now_wat.strftime("%Y-%m-%d %H:%M WAT"),
        "vehicle_pickups": 0,
        "apartment_checkins": 0,
        "apartment_checkouts": 0,
        "outstanding_payments": 0,
        "contract_expiries": 0,
        "visitor_revisits": 0,
        "retries": {},
    }

    try:
        from app.models import ApartmentBooking, Booking, Contract, Invoice, Trip

        # 1. Upcoming vehicle pickups (next 24 hours, active bookings only)
        in_24h = now + timedelta(hours=24)
        upcoming_trips = Trip.query.filter(
            Trip.departure_time >= now,
            Trip.departure_time <= in_24h,
            Trip.status.notin_(["cancelled", "completed"]),
        ).all()
        for trip in upcoming_trips:
            for b in Booking.query.filter(
                Booking.trip_id == trip.id,
                Booking.status.notin_(["cancelled", "rejected"]),
            ).all():
                email = getattr(b.user, "email", None) if b.user else None
                if not email:
                    continue
                res = emit_notification(
                    "vehicle_pickup_reminder",
                    email,
                    {
                        "name": b.passenger_name or (b.user.real_name if b.user else "Client VIP"),
                        "reference": b.booking_code or f"BK-{b.id}",
                        "vehicle": getattr(trip.bus, "name", None) or "Véhicule VIP 3M",
                        "pickup_date": (trip.departure_time + WAT_OFFSET).strftime("%d/%m/%Y %H:%M WAT"),
                    },
                    user_id=b.user_id,
                    reference=b.booking_code or f"BK-{b.id}",
                    lang=getattr(b.user, "language", "fr") if b.user else "fr",
                    idempotency_key=f"rem:pickup:{b.id}:{today_wat.isoformat()}",
                )
                if res.get("ok") and not res.get("duplicate"):
                    summary["vehicle_pickups"] += 1

        # 2. Apartment check-in (tomorrow/next 24h) & check-out (today), confirmed only
        tomorrow_wat = today_wat + timedelta(days=1)
        for ab in ApartmentBooking.query.filter(
            ApartmentBooking.status.in_(["confirmed", "paid", "active"])
        ).all():
            email = getattr(ab, "client_email", None) or (ab.user.email if getattr(ab, "user", None) else None)
            if not email:
                continue
            ci = getattr(ab, "check_in", None)
            co = getattr(ab, "check_out", None)
            ci_date = ci.date() if hasattr(ci, "date") else ci
            co_date = co.date() if hasattr(co, "date") else co
            apt_name = ab.apartment.name if getattr(ab, "apartment", None) else "Résidence VIP 3M"

            if ci_date in (today_wat, tomorrow_wat):
                res = emit_notification(
                    "apartment_checkin_reminder",
                    email,
                    {
                        "name": getattr(ab, "client_name", None) or "Client VIP",
                        "reference": f"APT-{ab.id}",
                        "apartment": apt_name,
                        "pickup_date": ci_date.strftime("%d/%m/%Y"),
                    },
                    reference=f"APT-{ab.id}",
                    idempotency_key=f"rem:apt_in:{ab.id}:{ci_date.isoformat()}",
                )
                if res.get("ok") and not res.get("duplicate"):
                    summary["apartment_checkins"] += 1

            if co_date == today_wat:
                res = emit_notification(
                    "apartment_checkout_reminder",
                    email,
                    {
                        "name": getattr(ab, "client_name", None) or "Client VIP",
                        "reference": f"APT-{ab.id}",
                        "apartment": apt_name,
                        "return_date": co_date.strftime("%d/%m/%Y"),
                    },
                    reference=f"APT-{ab.id}",
                    idempotency_key=f"rem:apt_out:{ab.id}:{co_date.isoformat()}",
                )
                if res.get("ok") and not res.get("duplicate"):
                    summary["apartment_checkouts"] += 1

        # 3. Outstanding invoices (unpaid/partial, due within 48h or overdue)
        due_cutoff = today_wat + timedelta(days=2)
        for inv in Invoice.query.filter(
            Invoice.status.in_(["issued", "sent", "unpaid", "partial", "overdue"]),
        ).all():
            email = getattr(inv, "client_email", None) or (inv.client.email if getattr(inv, "client", None) else None)
            if not email:
                continue
            due_d = getattr(inv, "due_date", None)
            due_date_val = due_d.date() if hasattr(due_d, "date") else due_d
            if due_date_val and due_date_val <= due_cutoff:
                total = float(getattr(inv, "total_amount", 0) or 0)
                paid = float(getattr(inv, "amount_paid", 0) or 0)
                balance = max(0, total - paid)
                if balance <= 0:
                    continue
                res = emit_notification(
                    "payment_outstanding_reminder",
                    email,
                    {
                        "name": getattr(inv, "client_name", None) or "Client VIP",
                        "reference": inv.reference or f"INV-{inv.id}",
                        "amount": f"{int(total):,} FCFA",
                        "balance": f"{int(balance):,} FCFA",
                        "date": due_date_val.strftime("%d/%m/%Y"),
                    },
                    reference=inv.reference or f"INV-{inv.id}",
                    idempotency_key=f"rem:inv:{inv.id}:{today_wat.isoformat()}",
                )
                if res.get("ok") and not res.get("duplicate"):
                    summary["outstanding_payments"] += 1

        # 4. Contracts approaching expiry (within 7 days, active only)
        in_7d = now + timedelta(days=7)
        for c in Contract.query.filter(
            Contract.status.in_(["active", "signed"]),
            Contract.end_date >= now,
            Contract.end_date <= in_7d,
        ).all():
            email = getattr(c, "client_email", None) or (c.client.email if getattr(c, "client", None) else None)
            if not email:
                continue
            res = emit_notification(
                "contract_expiring_soon",
                email,
                {
                    "name": getattr(c, "client_name", None) or "Client VIP",
                    "reference": c.reference or f"CTR-{c.id}",
                    "return_date": (c.end_date + WAT_OFFSET).strftime("%d/%m/%Y"),
                },
                reference=c.reference or f"CTR-{c.id}",
                idempotency_key=f"rem:ctr:{c.id}:{today_wat.isoformat()}",
            )
            if res.get("ok") and not res.get("duplicate"):
                summary["contract_expiries"] += 1
        # 5. Next-day revisit emails for site visitors / clients seen 20h-48h ago
        try:
            import json as _json
            import os as _os
            from flask import current_app as _ca
            from app.models import User as _User

            min_ago = now - timedelta(hours=48)
            max_ago = now - timedelta(hours=20)

            seen_emails = set()
            # 5a. Flask Users with last_seen_at in the 20h-48h window
            recent_users = _User.query.filter(
                _User.role == "client",
                _User.is_deleted == False,  # noqa: E712
                _User.last_seen_at != None,  # noqa: E711
                _User.last_seen_at >= min_ago,
                _User.last_seen_at <= max_ago,
            ).all()
            for u in recent_users:
                em = (u.email or "").strip().lower()
                if not em or "@" not in em or em.endswith((".invalid", "visiteur.3mservices.cm")) or em in seen_emails:
                    continue
                seen_emails.add(em)
                visit_day = u.last_seen_at.date().isoformat()
                res = emit_notification(
                    "visitor_revisit_reminder",
                    em,
                    {
                        "name": u.real_name or u.username or "Client VIP",
                        "action_url": "https://3mservice.shop",
                        "action_label": "Revenir sur 3mservice.shop" if (u.language or "fr") != "en" else "Visit 3mservice.shop again",
                    },
                    user_id=u.id,
                    lang=u.language or "fr",
                    idempotency_key=f"rem:revisit:{em}:{visit_day}",
                    preferences={"marketingConsent": getattr(u, "pref_marketing", True) is not False},
                )
                if res.get("ok") and not res.get("duplicate") and not res.get("suppressed"):
                    summary["visitor_revisits"] += 1

            # 5b. Express db.json visitorProfiles & customers seen 20h-48h ago
            db_path = _ca.config.get("EXPRESS_DB_JSON")
            if db_path and _os.path.exists(db_path):
                with open(db_path, "r", encoding="utf-8") as _f:
                    exp_db = _json.load(_f)
                for vp in (exp_db.get("visitorProfiles", []) + exp_db.get("visitors", []) + exp_db.get("customers", [])):
                    em = str(vp.get("email") or "").strip().lower()
                    ts_raw = str(vp.get("lastSeenAt") or vp.get("lastLoginAt") or vp.get("createdAt") or "").strip()
                    if not em or "@" not in em or em in seen_emails or not ts_raw:
                        continue
                    try:
                        seen_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).replace(tzinfo=None)
                    except Exception:
                        continue
                    if min_ago <= seen_dt <= max_ago:
                        seen_emails.add(em)
                        visit_day = seen_dt.date().isoformat()
                        notifs = vp.get("notifications") if isinstance(vp.get("notifications"), dict) else None
                        res = emit_notification(
                            "visitor_revisit_reminder",
                            em,
                            {
                                "name": vp.get("name") or vp.get("fullName") or "Client VIP",
                                "action_url": "https://3mservice.shop",
                                "action_label": "Revenir sur 3mservice.shop",
                            },
                            lang=vp.get("language") or "fr",
                            idempotency_key=f"rem:revisit:{em}:{visit_day}",
                            preferences=notifs,
                        )
                        if res.get("ok") and not res.get("duplicate") and not res.get("suppressed"):
                            summary["visitor_revisits"] += 1
        except Exception as exc:
            logger.warning("[SCHEDULER] Visitor revisit reminder warning: %s", exc)
    except Exception as exc:
        logger.error("[SCHEDULER] Reminder scan warning: %s", exc, exc_info=True)

    # 5. Process due failed outbox retries
    try:
        summary["retries"] = process_pending_retries()
    except Exception as exc:
        logger.error("[SCHEDULER] Retry worker warning: %s", exc)

    # 6. Automated Daily Operations Report generation (00:05+ WAT -> compiles yesterday idempotently)
    try:
        if now_wat.hour > 0 or now_wat.minute >= 5:
            from app.services.daily_operations import generate_daily_report
            yesterday_wat = today_wat - timedelta(days=1)
            _, created = generate_daily_report(
                target_date=yesterday_wat,
                preset_key="daily",
                agency_id=None,
                operator=None,
                operator_name="Système Automatique (00:05 WAT)",
            )
            summary["daily_ops_generated"] = 1 if created else 0
    except Exception as exc:
        logger.error("[SCHEDULER] Daily operations report generation error: %s", exc, exc_info=True)

    return summary


def start_background_scheduler(app, interval_seconds: int = 1800):
    """Start a single lightweight daemon thread for scheduled reminders & retries."""
    global _scheduler_started
    if _scheduler_started or app.config.get("TESTING"):
        return
    _scheduler_started = True

    def _loop():
        time.sleep(60)  # Let app finish startup cleanly
        while True:
            try:
                with app.app_context():
                    res = run_scheduled_reminders()
                    logger.info("[SCHEDULER] Completed cycle: %s", res)
            except Exception as exc:
                logger.error("[SCHEDULER] Cycle error: %s", exc)
            time.sleep(interval_seconds)

    t = threading.Thread(target=_loop, name="3m-email-reminder-scheduler", daemon=True)
    t.start()
    logger.info("[SCHEDULER] Background email reminder scheduler started (interval=%ss)", interval_seconds)
