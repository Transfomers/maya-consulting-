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
            Invoice.payment_status.notin_(["paid", "refunded", "cancelled"]),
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
    except Exception as exc:
        logger.error("[SCHEDULER] Reminder scan warning: %s", exc, exc_info=True)

    # 5. Process due failed outbox retries
    try:
        summary["retries"] = process_pending_retries()
    except Exception as exc:
        logger.error("[SCHEDULER] Retry worker warning: %s", exc)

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
