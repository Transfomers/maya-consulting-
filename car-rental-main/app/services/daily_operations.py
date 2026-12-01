"""3M SERVICES — Centralized Daily Operations Aggregation, Reconciliation, Workflow & PDF Service.

Covers the complete lifecycle:
DATA COLLECTION -> AGGREGATION -> CALCULATION -> RECONCILIATION ->
REPORT GENERATION -> REVIEW -> VALIDATION -> ARCHIVING -> HISTORICAL RETRIEVAL.
"""
import io
import json
import os
from datetime import date, datetime, timedelta

from flask import current_app
from sqlalchemy import inspect as sa_inspect, text

from app import db
from app.models import (
    Agency,
    Apartment,
    ApartmentBooking,
    AuditLog,
    Booking,
    Bus,
    ContactMessage,
    Contract,
    ContractPayment,
    Conversation,
    DailyOperationReport,
    Incident,
    Invoice,
    MissionExpense,
    MissionIncident,
    Payment,
    RentalRequest,
    SystemNotification,
    Trip,
    User,
)
from app.services.activity import record

WAT = timedelta(hours=1)  # Africa/Douala (UTC+1)

SHIFT_PRESETS = {
    'daily': ('Journée complète (00h00 – 23h59)', 0, 24),
    'morning': ('Quart Matin (07h00 – 15h00)', 7, 15),
    'evening': ('Quart Soir (15h00 – 23h00)', 15, 23),
    'night': ('Quart Nuit (23h00 – 07h00)', 23, 31),
}

WORKFLOW_STATUSES = {
    'DRAFT': ('Brouillon', 'secondary'),
    'GENERATED': ('Généré', 'info'),
    'PENDING_VALIDATION': ('En attente de validation', 'warning'),
    'VALIDATED': ('Validé', 'primary'),
    'ARCHIVED': ('Archivé officiel', 'success'),
}


def ensure_operations_schema(engine=None):
    """Idempotently create or upgrade the daily_operation_report table."""
    eng = engine or db.engine
    DailyOperationReport.__table__.create(eng, checkfirst=True)
    try:
        cols = {c['name'] for c in sa_inspect(eng).get_columns('daily_operation_report')}
    except Exception:
        return
    additions = {
        'report_date': 'DATE',
        'timezone': "VARCHAR(40) DEFAULT 'Africa/Douala'",
        'agency_id': 'INTEGER',
        'version': 'INTEGER DEFAULT 1',
        'parent_report_id': 'INTEGER',
        'is_archived': 'BOOLEAN DEFAULT 0',
        'operator_id': 'INTEGER',
        'observations_json': "TEXT DEFAULT '{}'",
        'validation_history_json': "TEXT DEFAULT '[]'",
        'rejection_reason': 'TEXT',
        'submitted_by_id': 'INTEGER',
        'validated_by_id': 'INTEGER',
        'archived_by_id': 'INTEGER',
        'updated_at': 'DATETIME',
        'submitted_at': 'DATETIME',
        'validated_at': 'DATETIME',
        'archived_at': 'DATETIME',
    }
    with eng.begin() as conn:
        for col_name, col_type in additions.items():
            if col_name not in cols:
                conn.execute(text(f'ALTER TABLE daily_operation_report ADD COLUMN {col_name} {col_type}'))


def _normalize_payment_method(raw: str) -> str:
    m = (raw or '').strip().lower()
    if any(k in m for k in ('mtn', 'momo')):
        return 'MTN Mobile Money'
    if 'orange' in m or 'om' == m:
        return 'Orange Money'
    if any(k in m for k in ('bank', 'virement', 'transfer', 'carte', 'card')):
        return 'Virement / Banque'
    if any(k in m for k in ('cash', 'esp', 'caisse')):
        return 'Espèces'
    return (raw or 'Espèces').strip() or 'Espèces'


def _fmt_fcfa(val) -> str:
    try:
        return f"{int(round(float(val or 0))):,} FCFA".replace(',', ' ')
    except Exception:
        return '0 FCFA'


def _parse_iso_naive_utc(raw):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        return dt.replace(tzinfo=None)
    except Exception:
        return None


def _notify_roles(title: str, message: str, role_target: str = 'super_admin', user_id: int = None, category: str = 'operations'):
    """Create a deduplicated in-app SystemNotification."""
    try:
        since = datetime.utcnow() - timedelta(minutes=10)
        q = SystemNotification.query.filter(
            SystemNotification.title == title,
            SystemNotification.created_at >= since,
        )
        if user_id:
            q = q.filter(SystemNotification.user_id == user_id)
        if q.first():
            return
        db.session.add(
            SystemNotification(
                user_id=user_id,
                title=title[:180],
                message=message[:1000],
                type='info',
                category=category,
                role_target=role_target if not user_id else None,
            )
        )
    except Exception:
        pass


def aggregate_and_reconcile(period_start_utc: datetime, period_end_utc: datetime, agency_id: int = None) -> dict:
    """Authoritative server-side aggregation & financial reconciliation across all 3M SERVICES modules."""
    day_wat = (period_start_utc + WAT).date()
    source_refs = []
    discrepancies = []

    # ── SECTION 02: Operations, Missions & Reservations ──────────────────────
    rental_q = RentalRequest.query.filter(
        RentalRequest.created_at >= period_start_utc,
        RentalRequest.created_at <= period_end_utc,
    )
    rentals = rental_q.order_by(RentalRequest.created_at.desc()).all()

    bk_q = Booking.query.filter(
        Booking.booking_date >= period_start_utc,
        Booking.booking_date <= period_end_utc,
        Booking.is_deleted == False,  # noqa: E712
    )
    bookings = bk_q.order_by(Booking.booking_date.desc()).all()

    trip_q = Trip.query.filter(
        Trip.departure_time >= period_start_utc,
        Trip.departure_time <= period_end_utc,
        Trip.is_deleted == False,  # noqa: E712
    )
    trips = trip_q.order_by(Trip.departure_time.desc()).all()

    operations_rows = []
    res_counts = {'new': 0, 'confirmed': 0, 'pending': 0, 'cancelled': 0, 'completed': 0, 'ongoing': 0}

    for r in rentals:
        st = (r.status or 'pending').lower()
        res_counts['new'] += 1
        if st in ('confirmed', 'converted'):
            res_counts['confirmed'] += 1
        elif st == 'cancelled':
            res_counts['cancelled'] += 1
        else:
            res_counts['pending'] += 1
        source_refs.append(f'RentalRequest:{r.id}:{r.reference}')
        operations_rows.append({
            'kind': 'Location Véhicule',
            'reference': r.reference or f'REQ-{r.id}',
            'customer': r.customer_name or 'Client VIP',
            'service': f'{r.type_label} · {r.place("pickup")} → {r.place("destination")}',
            'datetime_wat': (r.created_at + WAT).strftime('%d/%m %H:%M') if r.created_at else '—',
            'status': r.status_label,
            'amount': int(r.estimated_price or 0),
            'operator': 'Portail / Dispatch',
        })

    for b in bookings:
        st = (b.status or 'confirmed').lower()
        res_counts['new'] += 1
        if st in ('cancelled', 'annulee', 'annulée'):
            res_counts['cancelled'] += 1
        elif st in ('completed', 'terminee', 'terminée'):
            res_counts['completed'] += 1
        elif st in ('pending', 'en_attente'):
            res_counts['pending'] += 1
        else:
            res_counts['confirmed'] += 1
        source_refs.append(f'Booking:{b.id}:{b.booking_code}')
        operations_rows.append({
            'kind': 'Réservation Trajet',
            'reference': b.booking_code or f'BK-{b.id}',
            'customer': b.passenger_name or (b.user.real_name if getattr(b, 'user', None) else 'Client'),
            'service': f'Trajet #{b.trip_id} ({b.num_persons or 1} pers.)',
            'datetime_wat': (b.booking_date + WAT).strftime('%d/%m %H:%M') if b.booking_date else '—',
            'status': b.status or 'confirmed',
            'amount': int(b.price_paid or 0),
            'operator': 'Caisse / Web',
        })

    for t in trips:
        st = (getattr(t, 'status', '') or 'scheduled').lower()
        if st in ('in_progress', 'en_cours', 'ongoing'):
            res_counts['ongoing'] += 1
        elif st in ('completed', 'closed', 'cloturee'):
            res_counts['completed'] += 1
        source_refs.append(f'Trip:{t.id}')
        operations_rows.append({
            'kind': 'Mission VIP',
            'reference': getattr(t, 'mission_ref', None) or f'3M-MIS-{t.id}',
            'customer': getattr(t, 'client_name', None) or 'Mission Interne',
            'service': getattr(t, 'destination', None) or 'Mission Chauffeur VIP',
            'datetime_wat': (t.departure_time + WAT).strftime('%d/%m %H:%M') if t.departure_time else '—',
            'status': getattr(t, 'status', 'scheduled') or 'scheduled',
            'amount': int(getattr(t, 'price', 0) or 0),
            'operator': getattr(t, 'driver_name', None) or 'Dispatch',
        })

    # ── SECTION 03: Vehicle Management (Parc Automobile) ─────────────────────
    bus_q = Bus.query.filter(Bus.is_deleted == False)  # noqa: E712
    if agency_id:
        bus_q = bus_q.filter(Bus.agency_id == agency_id)
    buses = bus_q.all()
    fleet_total = len(buses)
    fleet_available = sum(1 for b in buses if (b.status or '').lower() in ('active', 'available', 'disponible'))
    fleet_rented = sum(1 for b in buses if (b.status or '').lower() in ('rented', 'on_mission', 'in_use', 'en_mission', 'loue'))
    fleet_maint = sum(1 for b in buses if (b.status or '').lower() in ('maintenance', 'repair', 'en_maintenance', 'panne'))
    fleet_util_pct = round((fleet_rented / fleet_total) * 100, 1) if fleet_total else 0.0
    fleet_rows = [
        {
            'plate': b.bus_number,
            'vehicle': f"{b.brand or ''} {b.model or ''}".strip(),
            'status': b.status or 'active',
            'driver': b.driver_name or '—',
            'notes': (b.maintenance_notes or '')[:120],
        }
        for b in buses
    ]

    # ── SECTION 04: Apartments & Accommodation ───────────────────────────────
    apt_q = Apartment.query.filter(Apartment.is_deleted == False)  # noqa: E712
    if agency_id:
        apt_q = apt_q.filter(Apartment.agency_id == agency_id)
    apts = apt_q.all()
    apt_total = len(apts)
    apt_available = sum(1 for a in apts if (a.status or '').lower() in ('available', 'disponible', 'active'))
    apt_occupied = sum(1 for a in apts if (a.status or '').lower() in ('occupied', 'occupe', 'rented', 'booked'))

    ab_new = ApartmentBooking.query.filter(
        ApartmentBooking.created_at >= period_start_utc,
        ApartmentBooking.created_at <= period_end_utc,
    ).all()
    ab_all_active = ApartmentBooking.query.filter(
        ApartmentBooking.status.notin_(['cancelled', 'annulee', 'annulée'])
    ).all()
    checkins_today = [ab for ab in ab_all_active if ab.check_in == day_wat]
    checkouts_today = [ab for ab in ab_all_active if ab.check_out == day_wat]
    occupied_by_stay = [ab for ab in ab_all_active if ab.check_in and ab.check_out and ab.check_in <= day_wat < ab.check_out]
    apt_occupied_eff = max(apt_occupied, len({ab.apartment_id for ab in occupied_by_stay}))
    apt_cancelled = sum(1 for ab in ab_new if (ab.status or '').lower() in ('cancelled', 'annulee', 'annulée'))
    occupancy_rate = round((apt_occupied_eff / apt_total) * 100, 1) if apt_total else 0.0

    apt_rows = []
    for ab in ab_new:
        source_refs.append(f'ApartmentBooking:{ab.id}:{ab.booking_ref}')
        apt_rows.append({
            'reference': ab.booking_ref or f'APT-{ab.id}',
            'guest': ab.guest_name or 'Client VIP',
            'check_in': ab.check_in.strftime('%d/%m/%Y') if ab.check_in else '—',
            'check_out': ab.check_out.strftime('%d/%m/%Y') if ab.check_out else '—',
            'amount': int(ab.total_amount or 0),
            'deposit': int(ab.deposit_paid or 0),
            'status': ab.status or 'confirmed',
        })
        operations_rows.append({
            'kind': 'Résidence VIP',
            'reference': ab.booking_ref or f'APT-{ab.id}',
            'customer': ab.guest_name or 'Client VIP',
            'service': f'Séjour {ab.check_in} → {ab.check_out}',
            'datetime_wat': (ab.created_at + WAT).strftime('%d/%m %H:%M') if ab.created_at else '—',
            'status': ab.status or 'confirmed',
            'amount': int(ab.total_amount or 0),
            'operator': 'Résidences',
        })

    # ── SECTION 05: MUPOCAM / Leasing & Contract Instalments ─────────────────
    c_q = Contract.query.filter(Contract.is_deleted == False)  # noqa: E712
    if agency_id:
        c_q = c_q.filter(Contract.agency_id == agency_id)
    contracts = c_q.all()
    cp_today = ContractPayment.query.filter(
        ContractPayment.paid_at >= period_start_utc,
        ContractPayment.paid_at <= period_end_utc,
        ContractPayment.is_void == False,  # noqa: E712
    ).all()

    mupocam_expected = 0
    mupocam_received = 0
    mupocam_overdue = 0
    mupocam_outstanding = 0
    mupocam_rows = []
    for c in contracts:
        if (c.status or '').lower() in ('cancelled', 'draft'):
            continue
        val = int(c.total_value or 0)
        paid_all = sum(
            int(p.amount or 0)
            for p in ContractPayment.query.filter_by(contract_id=c.id, is_void=False).all()
        )
        rem = max(0, val - paid_all)
        mupocam_expected += val
        mupocam_outstanding += rem
        if rem > 0 and c.end_date and c.end_date < period_end_utc:
            mupocam_overdue += rem
        if rem > 0 or any(p.contract_id == c.id for p in cp_today):
            source_refs.append(f'Contract:{c.id}:{c.reference}')
            mupocam_rows.append({
                'reference': c.reference or f'CTR-{c.id}',
                'subject': c.subject or c.contract_type or 'Contrat Leasing / MUPOCAM',
                'expected': val,
                'paid_total': paid_all,
                'outstanding': rem,
                'status': c.status or 'active',
            })

    # ── SECTION 06: Invoicing & Financial Reconciliation ─────────────────────
    inv_q = Invoice.query.filter(
        Invoice.created_at >= period_start_utc,
        Invoice.created_at <= period_end_utc,
        Invoice.is_deleted == False,  # noqa: E712
    )
    if agency_id:
        inv_q = inv_q.filter(Invoice.agency_id == agency_id)
    invoices = inv_q.order_by(Invoice.created_at.desc()).all()

    inv_counts = {'issued': len(invoices), 'paid': 0, 'partial': 0, 'unpaid': 0, 'cancelled': 0}
    total_invoiced = 0
    total_outstanding = 0
    invoice_rows = []

    for inv in invoices:
        st = (inv.status or 'draft').lower()
        tot = int(inv.total_amount or 0)
        paid_inv = int(inv.amount_paid or 0)
        bal = max(0, tot - paid_inv)
        if st in ('cancelled', 'void', 'annulee'):
            inv_counts['cancelled'] += 1
        else:
            total_invoiced += tot
            total_outstanding += bal
            if st == 'paid' or (tot > 0 and bal == 0):
                inv_counts['paid'] += 1
            elif paid_inv > 0:
                inv_counts['partial'] += 1
            else:
                inv_counts['unpaid'] += 1
        source_refs.append(f'Invoice:{inv.id}:{inv.reference}')
        invoice_rows.append({
            'reference': inv.reference or f'INV-{inv.id}',
            'client': inv.bill_to or (inv.client.real_name if getattr(inv, 'client', None) else 'Client VIP'),
            'total': tot,
            'paid': paid_inv,
            'balance': bal,
            'method': _normalize_payment_method(inv.payment_method),
            'status': inv.status or 'issued',
            'time_wat': (inv.created_at + WAT).strftime('%H:%M') if inv.created_at else '—',
        })

    # Authoritative actual payments (never confuse unpaid invoices with cash collected!)
    payments = Payment.query.filter(
        Payment.created_at >= period_start_utc,
        Payment.created_at <= period_end_utc,
    ).order_by(Payment.created_at.desc()).all()

    revenue_by_method = {
        'Espèces': 0,
        'MTN Mobile Money': 0,
        'Orange Money': 0,
        'Virement / Banque': 0,
    }
    payment_rows = []
    seen_tx = set()
    total_collected = 0
    total_refunds = 0

    for p in payments:
        tx_key = (p.transaction_id or '').strip() or f'PAY-{p.id}'
        if tx_key in seen_tx:
            continue
        seen_tx.add(tx_key)
        amt = int(p.amount or 0)
        st = (p.status or 'completed').lower()
        meth = _normalize_payment_method(p.payment_method)
        source_refs.append(f'Payment:{p.id}:{tx_key}')
        if st in ('refunded', 'reversed'):
            total_refunds += amt
        elif st in ('completed', 'paid', 'success', 'confirmed'):
            total_collected += amt
            revenue_by_method[meth] = revenue_by_method.get(meth, 0) + amt
        payment_rows.append({
            'reference': tx_key,
            'source': 'Paiement Réservation',
            'method': meth,
            'amount': amt,
            'status': st,
            'time_wat': (p.created_at + WAT).strftime('%H:%M') if p.created_at else '—',
        })

    for cp in cp_today:
        tx_key = (cp.reference or '').strip() or f'CTRPAY-{cp.id}'
        if tx_key in seen_tx:
            continue
        seen_tx.add(tx_key)
        amt = int(cp.amount or 0)
        meth = _normalize_payment_method(cp.method)
        mupocam_received += amt
        total_collected += amt
        revenue_by_method[meth] = revenue_by_method.get(meth, 0) + amt
        source_refs.append(f'ContractPayment:{cp.id}:{tx_key}')
        payment_rows.append({
            'reference': tx_key,
            'source': 'Échéance / Contrat',
            'method': meth,
            'amount': amt,
            'status': 'completed',
            'time_wat': (cp.paid_at + WAT).strftime('%H:%M') if cp.paid_at else '—',
        })

    # Include confirmed apartment booking deposits paid today
    for ab in ab_new:
        dep = int(ab.deposit_paid or 0)
        if dep > 0 and (ab.payment_status or '').lower() in ('paid', 'partial', 'completed'):
            tx_key = f'APTDEP-{ab.id}'
            if tx_key not in seen_tx:
                seen_tx.add(tx_key)
                meth = _normalize_payment_method(ab.payment_method)
                total_collected += dep
                revenue_by_method[meth] = revenue_by_method.get(meth, 0) + dep
                payment_rows.append({
                    'reference': ab.booking_ref or tx_key,
                    'source': 'Acompte Résidence',
                    'method': meth,
                    'amount': dep,
                    'status': 'completed',
                    'time_wat': (ab.created_at + WAT).strftime('%H:%M') if ab.created_at else '—',
                })

    # Include refunds recorded on Booking.refund_amount
    for b in bookings:
        ref_amt = int(b.refund_amount or 0)
        if ref_amt > 0:
            total_refunds += ref_amt

    # Expenses from MissionExpense
    expenses = MissionExpense.query.filter(
        MissionExpense.created_at >= period_start_utc,
        MissionExpense.created_at <= period_end_utc,
    ).order_by(MissionExpense.created_at.desc()).all()
    total_expenses = sum(int(e.amount or 0) for e in expenses)
    expense_rows = [
        {
            'category': e.category or 'Exploitation',
            'description': e.description or '—',
            'amount': int(e.amount or 0),
            'time_wat': (e.created_at + WAT).strftime('%H:%M') if e.created_at else '—',
        }
        for e in expenses
    ]

    # Authoritative Net Cash Movement Formula
    net_cash_movement = total_collected - total_expenses - total_refunds

    # Discrepancy detection: flag rather than silently correcting!
    inv_paid_sum = sum(r['paid'] for r in invoice_rows if r['status'] not in ('cancelled', 'void'))
    if inv_paid_sum > total_collected and inv_paid_sum > 0:
        discrepancies.append(
            f"Écart d'encaissement détecté : { _fmt_fcfa(inv_paid_sum) } marqués payés sur factures contre { _fmt_fcfa(total_collected) } en paiements confirmés."
        )
    if total_outstanding > 0 and inv_counts['unpaid'] > 0:
        discrepancies.append(
            f"{inv_counts['unpaid']} facture(s) impayée(s) représentant { _fmt_fcfa(total_outstanding) } de solde restant."
        )

    # ── SECTION 07: Customers, Visitors & Chat / Messaging ───────────────────
    new_clients = User.query.filter(
        User.role == 'client',
        User.is_deleted == False,  # noqa: E712
        User.created_at >= period_start_utc,
        User.created_at <= period_end_utc,
    ).count()
    active_clients = User.query.filter(
        User.role == 'client',
        User.is_deleted == False,  # noqa: E712
        User.last_seen_at >= period_start_utc,
        User.last_seen_at <= period_end_utc,
    ).count()

    convs_new = Conversation.query.filter(
        Conversation.created_at >= period_start_utc,
        Conversation.created_at <= period_end_utc,
    ).all()
    convs_unread = Conversation.query.filter(Conversation.unread_admin > 0).count()
    convs_resolved = Conversation.query.filter(
        Conversation.resolved_at >= period_start_utc,
        Conversation.resolved_at <= period_end_utc,
    ).count()
    convs_pending = Conversation.query.filter(Conversation.status.in_(['new', 'open', 'pending'])).count()

    contact_msgs = ContactMessage.query.filter(
        ContactMessage.created_at >= period_start_utc,
        ContactMessage.created_at <= period_end_utc,
        ContactMessage.is_deleted == False,  # noqa: E712
    ).all()

    chat_rows = []
    for c in convs_new[:25]:
        chat_rows.append({
            'channel': c.source or 'Chat 3M',
            'thread': c.thread_id or f'CONV-{c.id}',
            'preview': (c.last_message_preview or 'Nouvelle conversation')[:110],
            'unread': int(c.unread_admin or 0),
            'status': c.status or 'open',
            'time_wat': (c.created_at + WAT).strftime('%H:%M') if c.created_at else '—',
        })
    for cm in contact_msgs[:20]:
        chat_rows.append({
            'channel': 'Formulaire Contact',
            'thread': cm.email or cm.name or f'MSG-{cm.id}',
            'preview': (cm.message or '')[:110],
            'unread': 0 if cm.is_read else 1,
            'status': 'lu' if cm.is_read else 'non_lu',
            'time_wat': (cm.created_at + WAT).strftime('%H:%M') if cm.created_at else '—',
        })

    # Express db.json integration (live site visitors, web bookings, web chats & contacts)
    site_visitors = 0
    express_chats_count = 0
    db_path = current_app.config.get('EXPRESS_DB_JSON', '')
    if db_path and os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                edb = json.load(f)
            for vp in edb.get('visitorProfiles', []):
                dt = _parse_iso_naive_utc(vp.get('lastSeenAt') or vp.get('createdAt'))
                if dt and period_start_utc <= dt <= period_end_utc:
                    site_visitors += 1
            for bk in edb.get('bookings', []):
                dt = _parse_iso_naive_utc(bk.get('createdAt'))
                if dt and period_start_utc <= dt <= period_end_utc:
                    res_counts['new'] += 1
                    operations_rows.append({
                        'kind': 'Réservation Site Web',
                        'reference': bk.get('reference') or bk.get('id') or 'WEB',
                        'customer': bk.get('clientName') or bk.get('name') or 'Client Site',
                        'service': f"{bk.get('carName') or 'Véhicule VIP'} · {bk.get('pickupLocation') or 'Yaoundé'}",
                        'datetime_wat': (dt + WAT).strftime('%d/%m %H:%M'),
                        'status': bk.get('status') or 'En attente',
                        'amount': int(bk.get('totalPrice') or bk.get('price') or 0),
                        'operator': '3mservice.shop',
                    })
            for ch in edb.get('chats', []):
                msgs = ch.get('messages') or []
                day_msgs = [m for m in msgs if (lambda d: d and period_start_utc <= d <= period_end_utc)(_parse_iso_naive_utc(m.get('timestamp') or m.get('createdAt')))]
                if day_msgs:
                    express_chats_count += len(day_msgs)
                    last_m = day_msgs[-1]
                    chat_rows.append({
                        'channel': 'Chat Site Web',
                        'thread': ch.get('clientName') or ch.get('clientEmail') or ch.get('id') or 'Client',
                        'preview': str(last_m.get('text') or last_m.get('message') or '')[:110],
                        'unread': 0,
                        'status': 'actif',
                        'time_wat': ((_parse_iso_naive_utc(last_m.get('timestamp') or last_m.get('createdAt')) or period_start_utc) + WAT).strftime('%H:%M'),
                    })
            for ct in edb.get('contacts', []):
                dt = _parse_iso_naive_utc(ct.get('createdAt') or ct.get('date'))
                if dt and period_start_utc <= dt <= period_end_utc:
                    chat_rows.append({
                        'channel': 'Contact Site Web',
                        'thread': ct.get('name') or ct.get('email') or 'Contact',
                        'preview': str(ct.get('message') or '')[:110],
                        'unread': 1,
                        'status': 'reçu',
                        'time_wat': (dt + WAT).strftime('%H:%M'),
                    })
        except Exception:
            pass

    # ── SECTION 08: Incidents & Maintenance ──────────────────────────────────
    m_incidents = MissionIncident.query.filter(
        MissionIncident.created_at >= period_start_utc,
        MissionIncident.created_at <= period_end_utc,
    ).order_by(MissionIncident.created_at.desc()).all()
    g_incidents = Incident.query.filter(
        Incident.created_at >= period_start_utc,
        Incident.created_at <= period_end_utc,
    ).order_by(Incident.created_at.desc()).all()

    incident_rows = []
    for mi in m_incidents:
        source_refs.append(f'MissionIncident:{mi.id}:{mi.incident_ref}')
        incident_rows.append({
            'reference': mi.incident_ref or f'MINC-{mi.id}',
            'service': f'Mission #{mi.trip_id} ({mi.category or "Opérationnel"})',
            'description': mi.description or '—',
            'reported_by': mi.responsible_person or 'Staff',
            'action': mi.resolution or 'En cours de traitement',
            'status': mi.status or 'open',
            'time_wat': (mi.created_at + WAT).strftime('%d/%m %H:%M') if mi.created_at else '—',
        })
    for gi in g_incidents:
        source_refs.append(f'Incident:{gi.id}:{gi.case_number}')
        incident_rows.append({
            'reference': gi.case_number or f'INC-{gi.id}',
            'service': gi.type or 'Technique / Agence',
            'description': gi.description or '—',
            'reported_by': gi.assigned_to or 'Staff',
            'action': gi.resolution or 'À traiter',
            'status': gi.status or 'open',
            'time_wat': (gi.created_at + WAT).strftime('%d/%m %H:%M') if gi.created_at else '—',
        })
    open_incidents = sum(1 for i in incident_rows if (i['status'] or '').lower() not in ('resolved', 'closed', 'resolu', 'cloture'))

    # ── SECTION K: Administration & Audit Trail ──────────────────────────────
    audits = AuditLog.query.filter(
        AuditLog.created_at >= period_start_utc,
        AuditLog.created_at <= period_end_utc,
    ).order_by(AuditLog.created_at.desc()).limit(50).all()
    audit_rows = [
        {
            'time_wat': (a.created_at + WAT).strftime('%H:%M:%S') if a.created_at else '—',
            'action': a.action or 'ACTION',
            'actor': a.actor_name or a.actor_role or 'Système',
            'category': a.category or 'system',
            'detail': (a.details or a.target_label or '')[:140],
        }
        for a in audits
    ]

    return {
        'kpis': {
            'total_operations': len(operations_rows),
            'total_reservations': res_counts['new'],
            'reservations_confirmed': res_counts['confirmed'],
            'reservations_pending': res_counts['pending'],
            'reservations_cancelled': res_counts['cancelled'],
            'reservations_completed': res_counts['completed'],
            'reservations_ongoing': res_counts['ongoing'],
            'total_invoices': inv_counts['issued'],
            'total_invoiced': total_invoiced,
            'total_collected': total_collected,
            'total_outstanding': total_outstanding,
            'total_expenses': total_expenses,
            'total_refunds': total_refunds,
            'net_cash_movement': net_cash_movement,
            'fleet_total': fleet_total,
            'fleet_available': fleet_available,
            'fleet_rented': fleet_rented,
            'fleet_maintenance': fleet_maint,
            'fleet_utilization_pct': fleet_util_pct,
            'apartments_total': apt_total,
            'apartments_available': apt_available,
            'apartments_occupied': apt_occupied_eff,
            'apartments_checkins': len(checkins_today),
            'apartments_checkouts': len(checkouts_today),
            'apartments_cancelled': apt_cancelled,
            'apartments_occupancy_pct': occupancy_rate,
            'mupocam_expected': mupocam_expected,
            'mupocam_received': mupocam_received,
            'mupocam_overdue': mupocam_overdue,
            'mupocam_outstanding': mupocam_outstanding,
            'new_clients': new_clients,
            'active_clients': active_clients,
            'site_visitors': site_visitors,
            'chat_requests': len(chat_rows),
            'chat_unread': convs_unread,
            'chat_resolved': convs_resolved,
            'chat_pending': convs_pending,
            'express_chat_messages': express_chats_count,
            'open_incidents': open_incidents,
            'total_incidents': len(incident_rows),
            'audit_events': len(audit_rows),
            'discrepancies_count': len(discrepancies),
        },
        'invoice_counts': inv_counts,
        'revenue_by_method': revenue_by_method,
        'discrepancies': discrepancies,
        'operations': operations_rows,
        'fleet': fleet_rows,
        'apartments': apt_rows,
        'mupocam': mupocam_rows,
        'invoices': invoice_rows,
        'payments': payment_rows,
        'expenses': expense_rows,
        'chats': chat_rows,
        'incidents': incident_rows,
        'audits': audit_rows,
        'source_refs': source_refs,
        'generated_at_wat': (datetime.utcnow() + WAT).strftime('%d/%m/%Y à %H:%M WAT'),
    }


def _append_history(doc: DailyOperationReport, event: str, actor: User, note: str = ''):
    try:
        hist = json.loads(doc.validation_history_json or '[]')
    except Exception:
        hist = []
    hist.append({
        'event': event,
        'actor': (actor.real_name or actor.username) if actor else 'Système Automatique',
        'role': actor.role if actor else 'system',
        'timestamp_wat': (datetime.utcnow() + WAT).strftime('%d/%m/%Y %H:%M WAT'),
        'note': note,
    })
    doc.validation_history_json = json.dumps(hist, ensure_ascii=False)


def generate_daily_report(
    target_date: date,
    preset_key: str = 'daily',
    agency_id: int = None,
    operator: User = None,
    operator_name: str = None,
    notes: str = None,
    force_new_shift: bool = False,
) -> tuple:
    """Idempotently generate a Daily Operations or Shift report.

    Returns (report, created_bool). Never duplicates an existing report for the same
    (report_date, report_type, shift_label, agency_id, version=1) unless force_new_shift=True.
    """
    ensure_operations_schema()
    label, start_h, end_h = SHIFT_PRESETS.get(preset_key, SHIFT_PRESETS['daily'])
    report_type = 'daily' if preset_key == 'daily' else 'shift'
    p_start = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0) + timedelta(hours=start_h) - WAT
    p_end = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0) + timedelta(hours=end_h) - timedelta(seconds=1) - WAT

    if not force_new_shift:
        existing = DailyOperationReport.query.filter_by(
            report_date=target_date,
            report_type=report_type,
            shift_label=label,
            agency_id=agency_id,
            parent_report_id=None,
        ).order_by(DailyOperationReport.version.desc()).first()
        if existing:
            return existing, False

    agency = Agency.query.get(agency_id) if agency_id else Agency.query.first()
    agency_label = (agency.name if agency else None) or '3M SERVICES — Agence Omnisports, Yaoundé'
    snap = aggregate_and_reconcile(p_start, p_end, agency_id=agency_id)

    base_ref = f"3M-OPS-{target_date.strftime('%Y-%m-%d')}" if report_type == 'daily' else f"3M-SHIFT-{target_date.strftime('%Y-%m-%d')}"
    existing_like = DailyOperationReport.query.filter(DailyOperationReport.reference.like(f'{base_ref}%')).count()
    ref = base_ref if existing_like == 0 else f'{base_ref}-{existing_like + 1:02d}'

    op_name = (operator_name or (operator.real_name or operator.username if operator else 'Système Automatique')).strip()[:120]
    obs = {
        'general': (notes or '').strip(),
        'difficulties': '',
        'discrepancies': '\n'.join(snap.get('discrepancies') or []),
        'pending_actions': '',
        'recommendations': '',
    }
    doc = DailyOperationReport(
        reference=ref,
        report_date=target_date,
        report_type=report_type,
        shift_label=label,
        timezone='Africa/Douala',
        agency_id=agency_id,
        agency_name=agency_label,
        period_start=p_start,
        period_end=p_end,
        status='GENERATED',
        version=1,
        is_archived=False,
        operator_id=operator.id if operator else None,
        operator_name=op_name,
        notes=notes or None,
        observations_json=json.dumps(obs, ensure_ascii=False),
        snapshot_json=json.dumps(snap, ensure_ascii=False),
        created_by_id=operator.id if operator else None,
    )
    _append_history(doc, 'GENERATED', operator, f'Rapport compilé ({snap["kpis"]["total_operations"]} opérations)')
    db.session.add(doc)
    db.session.flush()

    _notify_roles(
        title=f"📋 Rapport d'exploitation généré : {ref}",
        message=f"Le journal d'exploitation {ref} ({label}) est prêt pour vérification.",
        role_target='admin',
    )
    if snap.get('discrepancies'):
        _notify_roles(
            title=f"⚠️ Écarts détectés sur {ref}",
            message=' ; '.join(snap['discrepancies']),
            role_target='super_admin',
        )
    if operator:
        record('OPERATION_REPORT_GENERATED', 'reports', 'DailyOperationReport', doc.id, ref, commit=False)
    db.session.commit()
    return doc, True


def update_report_observations(doc: DailyOperationReport, actor: User, fields: dict):
    """Save Section 09 structured observations. Strictly blocked on ARCHIVED reports."""
    if doc.is_archived or doc.status == 'ARCHIVED':
        raise ValueError("Un rapport archivé est immuable. Créez une version corrective (v2) pour toute rectification.")
    obs = {
        'general': (fields.get('general') or '').strip()[:2000],
        'difficulties': (fields.get('difficulties') or '').strip()[:2000],
        'discrepancies': (fields.get('discrepancies') or '').strip()[:2000],
        'pending_actions': (fields.get('pending_actions') or '').strip()[:2000],
        'recommendations': (fields.get('recommendations') or '').strip()[:2000],
    }
    doc.observations_json = json.dumps(obs, ensure_ascii=False)
    doc.notes = obs['general'] or doc.notes
    doc.updated_at = datetime.utcnow()
    _append_history(doc, 'OBSERVATIONS_UPDATED', actor, 'Observations de quart mises à jour')
    record('OPERATION_REPORT_EDITED', 'reports', 'DailyOperationReport', doc.id, doc.reference, commit=False)
    db.session.commit()


def submit_report_for_validation(doc: DailyOperationReport, actor: User):
    if doc.is_archived or doc.status == 'ARCHIVED':
        raise ValueError("Ce rapport est déjà archivé.")
    if doc.status not in ('DRAFT', 'GENERATED'):
        raise ValueError(f"Transition invalide depuis le statut {doc.status}.")
    doc.status = 'PENDING_VALIDATION'
    doc.submitted_by_id = actor.id
    doc.submitted_at = datetime.utcnow()
    doc.rejection_reason = None
    _append_history(doc, 'PENDING_VALIDATION', actor, 'Soumis pour validation Super Admin')
    _notify_roles(
        title=f"🔎 Validation requise : {doc.reference}",
        message=f"Soumis par {actor.real_name or actor.username}. Ouvrir /superadmin/operations/{doc.id}",
        role_target='super_admin',
    )
    record('OPERATION_REPORT_SUBMITTED', 'reports', 'DailyOperationReport', doc.id, doc.reference, commit=False)
    db.session.commit()


def validate_report(doc: DailyOperationReport, actor: User):
    if actor.role != 'super_admin':
        raise PermissionError("Seul le Super Admin peut valider un rapport d'exploitation.")
    if doc.is_archived or doc.status == 'ARCHIVED':
        raise ValueError("Ce rapport est déjà archivé.")
    if doc.status not in ('GENERATED', 'PENDING_VALIDATION', 'DRAFT'):
        raise ValueError(f"Impossible de valider depuis {doc.status}.")
    doc.status = 'VALIDATED'
    doc.validated_by_id = actor.id
    doc.validated_at = datetime.utcnow()
    doc.rejection_reason = None
    _append_history(doc, 'VALIDATED', actor, 'Approuvé par le Super Admin')
    record('OPERATION_REPORT_VALIDATED', 'reports', 'DailyOperationReport', doc.id, doc.reference, commit=False)
    db.session.commit()


def reject_report(doc: DailyOperationReport, actor: User, reason: str):
    if actor.role != 'super_admin':
        raise PermissionError("Seul le Super Admin peut rejeter un rapport.")
    if doc.is_archived or doc.status == 'ARCHIVED':
        raise ValueError("Impossible de rejeter un rapport déjà archivé.")
    clean_reason = (reason or '').strip()
    if len(clean_reason) < 5:
        raise ValueError("Un motif de rejet obligatoire (minimum 5 caractères) est requis.")
    doc.status = 'DRAFT'
    doc.rejection_reason = clean_reason
    _append_history(doc, 'REJECTED', actor, f'Rejeté : {clean_reason}')
    _notify_roles(
        title=f"❌ Rapport rejeté : {doc.reference}",
        message=f"Motif : {clean_reason}",
        user_id=doc.operator_id or doc.created_by_id,
    )
    record('OPERATION_REPORT_REJECTED', 'reports', 'DailyOperationReport', doc.id, f'{doc.reference} ({clean_reason})', commit=False)
    db.session.commit()


def archive_report(doc: DailyOperationReport, actor: User):
    if actor.role != 'super_admin':
        raise PermissionError("Seul le Super Admin peut archiver officiellement un rapport.")
    if doc.is_archived or doc.status == 'ARCHIVED':
        return doc
    if doc.status != 'VALIDATED':
        # Auto-stamp validation if archiving directly from Super Admin
        doc.validated_by_id = doc.validated_by_id or actor.id
        doc.validated_at = doc.validated_at or datetime.utcnow()
    doc.status = 'ARCHIVED'
    doc.is_archived = True
    doc.archived_by_id = actor.id
    doc.archived_at = datetime.utcnow()
    doc.closed_by_id = actor.id
    doc.closed_at = doc.archived_at
    _append_history(doc, 'ARCHIVED', actor, 'Archivé officiellement (lecture seule immuable)')
    record('OPERATION_REPORT_ARCHIVED', 'reports', 'DailyOperationReport', doc.id, doc.reference, commit=False)
    db.session.commit()
    # Persist immutable PDF copy on disk inside instance/archived_reports/
    try:
        pdf_dir = os.path.join(current_app.instance_path, 'archived_reports')
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_path = os.path.join(pdf_dir, f'{doc.reference}.pdf')
        if not os.path.exists(pdf_path):
            with open(pdf_path, 'wb') as f:
                f.write(render_operation_report_pdf(doc, use_cached_file=False))
    except Exception:
        pass
    return doc


def create_corrected_version(archived_doc: DailyOperationReport, actor: User, reason: str) -> DailyOperationReport:
    """Create a new auditable version (v2, v3...) from an ARCHIVED report without modifying the archive."""
    if actor.role != 'super_admin':
        raise PermissionError("Seul le Super Admin peut créer une version corrective.")
    clean_reason = (reason or '').strip()
    if len(clean_reason) < 5:
        raise ValueError("Un motif de rectification obligatoire est requis.")
    root_id = archived_doc.parent_report_id or archived_doc.id
    max_v = db.session.query(db.func.max(DailyOperationReport.version)).filter(
        db.or_(DailyOperationReport.id == root_id, DailyOperationReport.parent_report_id == root_id)
    ).scalar() or archived_doc.version
    new_v = int(max_v) + 1
    base_ref = archived_doc.reference.split('-V')[0]
    new_ref = f'{base_ref}-V{new_v}'

    fresh_snap = aggregate_and_reconcile(archived_doc.period_start, archived_doc.period_end, agency_id=archived_doc.agency_id)
    new_doc = DailyOperationReport(
        reference=new_ref,
        report_date=archived_doc.report_date,
        report_type=archived_doc.report_type,
        shift_label=archived_doc.shift_label,
        timezone=archived_doc.timezone,
        agency_id=archived_doc.agency_id,
        agency_name=archived_doc.agency_name,
        period_start=archived_doc.period_start,
        period_end=archived_doc.period_end,
        status='DRAFT',
        version=new_v,
        parent_report_id=root_id,
        is_archived=False,
        operator_id=actor.id,
        operator_name=actor.real_name or actor.username,
        notes=archived_doc.notes,
        observations_json=archived_doc.observations_json,
        snapshot_json=json.dumps(fresh_snap, ensure_ascii=False),
        created_by_id=actor.id,
    )
    _append_history(new_doc, 'VERSION_CREATED', actor, f'Rectification v{new_v} depuis {archived_doc.reference} : {clean_reason}')
    db.session.add(new_doc)
    db.session.flush()
    record('OPERATION_REPORT_VERSION_CREATED', 'reports', 'DailyOperationReport', new_doc.id, f'{new_ref} ({clean_reason})', commit=False)
    db.session.commit()
    return new_doc


def render_operation_report_pdf(doc: DailyOperationReport, use_cached_file: bool = True) -> bytes:
    """Render (or serve immutable archived file for) the exact report snapshot as a 3M SERVICES official A4 PDF."""
    if use_cached_file and (doc.is_archived or doc.status == 'ARCHIVED'):
        try:
            pdf_path = os.path.join(current_app.instance_path, 'archived_reports', f'{doc.reference}.pdf')
            if os.path.exists(pdf_path):
                with open(pdf_path, 'rb') as f:
                    return f.read()
        except Exception:
            pass
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    try:
        snap = json.loads(doc.snapshot_json or '{}')
    except Exception:
        snap = {}
    try:
        obs = json.loads(doc.observations_json or '{}')
    except Exception:
        obs = {}
    try:
        history = json.loads(doc.validation_history_json or '[]')
    except Exception:
        history = []

    kpis = snap.get('kpis', {})
    red = colors.HexColor('#E20713')
    burgundy = colors.HexColor('#B43A3A')
    ink = colors.HexColor('#6E2323')
    muted = colors.HexColor('#7A2E2E')
    light_bg = colors.HexColor('#FFF7F7')

    buf = io.BytesIO()
    pdf = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=16 * mm, bottomMargin=20 * mm)
    styles = getSampleStyleSheet()
    title_st = ParagraphStyle('T', parent=styles['Heading1'], fontName='Times-BoldItalic', fontSize=17, leading=20, textColor=red, spaceAfter=3)
    meta_st = ParagraphStyle('M', parent=styles['Normal'], fontName='Courier', fontSize=8.3, leading=12, textColor=muted)
    h2_st = ParagraphStyle('H2', parent=styles['Heading2'], fontName='Times-BoldItalic', fontSize=11, leading=14, textColor=colors.HexColor('#9B1B1B'), spaceBefore=10, spaceAfter=4)
    cell_st = ParagraphStyle('C', parent=styles['Normal'], fontName='Courier', fontSize=7.8, leading=10.5, textColor=ink)
    cell_b = ParagraphStyle('CB', parent=cell_st, fontName='Courier-Bold')

    # Logo if present
    logo_path = os.path.join(current_app.root_path, 'static', 'images', '3m-logo.png')
    logo_el = ''
    if os.path.exists(logo_path):
        try:
            logo_el = Image(logo_path, width=18 * mm, height=18 * mm)
        except Exception:
            logo_el = ''

    st_lbl = WORKFLOW_STATUSES.get(doc.status, (doc.status,))[0]
    header_left = [
        Paragraph("JOURNAL D'EXPLOITATION OFFICIEL", title_st),
        Paragraph(
            f"<b>Référence :</b> {doc.reference} (v{doc.version}) &nbsp;|&nbsp; <b>Statut :</b> {st_lbl}<br/>"
            f"<b>Agence :</b> {doc.agency_name or '3M SERVICES — Agence Omnisports, Yaoundé'}<br/>"
            f"<b>Période :</b> {doc.shift_label} · {(doc.period_start + WAT).strftime('%d/%m/%Y %H:%M')} → {(doc.period_end + WAT).strftime('%d/%m/%Y %H:%M')} WAT<br/>"
            f"<b>Opérateur :</b> {doc.operator_name or 'Système'} &nbsp;|&nbsp; <b>Généré :</b> {snap.get('generated_at_wat', '—')}",
            meta_st,
        ),
    ]
    head_tbl = Table([[header_left, logo_el]], colWidths=[156 * mm, 24 * mm])
    head_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LINEBELOW', (0, 0), (-1, 0), 1.4, red),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
    ]))

    story = [head_tbl, Spacer(1, 6)]

    # Section 01 — Synthèse Journalière
    story.append(Paragraph("SECTION 01 — Synthèse Journalière & Indicateurs Clés", h2_st))
    s1 = Table(
        [
            ['Total Facturé', 'Encaissements Réels', 'Dépenses', 'Remboursements', 'Flux Net Caisse'],
            [
                _fmt_fcfa(kpis.get('total_invoiced')),
                _fmt_fcfa(kpis.get('total_collected')),
                _fmt_fcfa(kpis.get('total_expenses')),
                _fmt_fcfa(kpis.get('total_refunds')),
                _fmt_fcfa(kpis.get('net_cash_movement')),
            ],
            ['Opérations', 'Réservations', 'Parc (Dispo/Total)', 'Résidences (Occ.%)', 'Clients / Visiteurs / Chat'],
            [
                str(kpis.get('total_operations', 0)),
                f"{kpis.get('total_reservations', 0)} (Conf: {kpis.get('reservations_confirmed', 0)})",
                f"{kpis.get('fleet_available', 0)} / {kpis.get('fleet_total', 0)}",
                f"{kpis.get('apartments_occupied', 0)}/{kpis.get('apartments_total', 0)} ({kpis.get('apartments_occupancy_pct', 0)}%)",
                f"{kpis.get('new_clients', 0)} / {kpis.get('site_visitors', 0)} / {kpis.get('chat_requests', 0)}",
            ],
        ],
        colWidths=[36 * mm, 36 * mm, 34 * mm, 36 * mm, 38 * mm],
    )
    s1.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), light_bg),
        ('BACKGROUND', (0, 2), (-1, 2), light_bg),
        ('FONTNAME', (0, 0), (-1, 0), 'Times-BoldItalic'),
        ('FONTNAME', (0, 2), (-1, 2), 'Times-BoldItalic'),
        ('FONTNAME', (0, 1), (-1, 1), 'Courier-Bold'),
        ('FONTNAME', (0, 3), (-1, 3), 'Courier-Bold'),
        ('TEXTCOLOR', (0, 0), (-1, -1), ink),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('GRID', (0, 0), (-1, -1), 0.7, burgundy),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(s1)

    def _add_table(title, headers, rows, widths, empty_msg):
        story.append(Paragraph(title, h2_st))
        if not rows:
            story.append(Paragraph(empty_msg, meta_st))
            return
        data = [[Paragraph(h, cell_b) for h in headers]]
        for r in rows[:25]:
            data.append([Paragraph(str(v), cell_st) for v in r])
        t = Table(data, colWidths=widths)
        t.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), light_bg),
            ('GRID', (0, 0), (-1, -1), 0.6, burgundy),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.append(t)

    _add_table(
        "SECTION 02 — Opérations, Missions & Réservations",
        ['Date/Heure', 'Référence', 'Client', 'Service', 'Montant', 'Statut'],
        [[o['datetime_wat'], o['reference'], o['customer'], o['service'], _fmt_fcfa(o['amount']), o['status']] for o in snap.get('operations', [])],
        [22 * mm, 28 * mm, 32 * mm, 48 * mm, 26 * mm, 24 * mm],
        "Aucune opération enregistrée sur cette période.",
    )

    _add_table(
        "SECTION 03 & 04 — Parc Automobile & Résidences VIP",
        ['Catégorie', 'Indicateur', 'Valeur'],
        [
            ['Parc Automobile', 'Total / Disponibles / En location / Maintenance', f"{kpis.get('fleet_total', 0)} / {kpis.get('fleet_available', 0)} / {kpis.get('fleet_rented', 0)} / {kpis.get('fleet_maintenance', 0)}"],
            ['Appartements', 'Total / Occupés / Check-ins / Check-outs / Taux', f"{kpis.get('apartments_total', 0)} / {kpis.get('apartments_occupied', 0)} / {kpis.get('apartments_checkins', 0)} / {kpis.get('apartments_checkouts', 0)} / {kpis.get('apartments_occupancy_pct', 0)}%"],
        ],
        [36 * mm, 76 * mm, 68 * mm],
        "—",
    )

    _add_table(
        "SECTION 05 — MUPOCAM & Échéances Contrats",
        ['Référence', 'Objet', 'Attendu', 'Reçu', 'Solde Restant', 'Statut'],
        [[m['reference'], m['subject'], _fmt_fcfa(m['expected']), _fmt_fcfa(m['paid_total']), _fmt_fcfa(m['outstanding']), m['status']] for m in snap.get('mupocam', [])],
        [28 * mm, 46 * mm, 27 * mm, 27 * mm, 28 * mm, 24 * mm],
        "Aucune échéance MUPOCAM / contrat active sur cette période.",
    )

    _add_table(
        "SECTION 06 — Facturation, Trésorerie & Modes de Paiement",
        ['Mode de Paiement', 'Encaissements Réels Confirmés'],
        [[m, _fmt_fcfa(v)] for m, v in (snap.get('revenue_by_method') or {}).items()],
        [90 * mm, 90 * mm],
        "Aucun encaissement confirmé.",
    )

    if snap.get('discrepancies'):
        story.append(Paragraph("Alertes & Écarts Financiers Détectés", h2_st))
        for d in snap['discrepancies']:
            story.append(Paragraph(f"• {d}", cell_b))

    _add_table(
        "SECTION 07 — Clients, Visiteurs & Messagerie / Chat",
        ['Canal', 'Contact / Fil', 'Aperçu', 'Statut', 'Heure'],
        [[c['channel'], c['thread'], c['preview'], c['status'], c['time_wat']] for c in snap.get('chats', [])],
        [30 * mm, 36 * mm, 74 * mm, 22 * mm, 18 * mm],
        f"Nouveaux clients : {kpis.get('new_clients', 0)} | Visiteurs site : {kpis.get('site_visitors', 0)} | Aucun nouveau message.",
    )

    _add_table(
        "SECTION 08 — Incidents & Maintenance",
        ['Référence', 'Service', 'Description', 'Action Corrective', 'Statut'],
        [[i['reference'], i['service'], i['description'], i['action'], i['status']] for i in snap.get('incidents', [])],
        [24 * mm, 32 * mm, 52 * mm, 48 * mm, 24 * mm],
        "Aucun incident ni maintenance signalé sur cette période.",
    )

    story.append(Paragraph("SECTION 09 — Notes & Observations de Quart", h2_st))
    obs_lines = [
        f"<b>Observations générales :</b> {obs.get('general') or doc.notes or '—'}",
        f"<b>Difficultés opérationnelles :</b> {obs.get('difficulties') or '—'}",
        f"<b>Écarts financiers :</b> {obs.get('discrepancies') or 'Aucun'}",
        f"<b>Actions en attente :</b> {obs.get('pending_actions') or '—'}",
        f"<b>Recommandations J+1 :</b> {obs.get('recommendations') or '—'}",
    ]
    story.append(Paragraph('<br/>'.join(obs_lines), cell_st))

    story.append(Paragraph("SECTION 10 — Visa, Validation & Archive Officielle", h2_st))
    sig_tbl = Table(
        [
            ['Visa Opérateur / Responsable', 'Approbation Admin Général', 'Validation Super Admin'],
            [
                f"{doc.operator_name or '—'}\nSoumis : {(doc.submitted_at + WAT).strftime('%d/%m/%Y %H:%M') if doc.submitted_at else '—'}",
                f"Agence Omnisports, Yaoundé\nStatut : {st_lbl}",
                f"Validé : {(doc.validated_at + WAT).strftime('%d/%m/%Y %H:%M') if doc.validated_at else '—'}\nArchivé : {(doc.archived_at + WAT).strftime('%d/%m/%Y %H:%M') if doc.archived_at else '—'}",
            ],
        ],
        colWidths=[60 * mm, 60 * mm, 60 * mm],
    )
    sig_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), light_bg),
        ('FONTNAME', (0, 0), (-1, 0), 'Times-BoldItalic'),
        ('FONTNAME', (0, 1), (-1, 1), 'Courier'),
        ('FONTSIZE', (0, 0), (-1, -1), 7.8),
        ('TEXTCOLOR', (0, 0), (-1, -1), ink),
        ('GRID', (0, 0), (-1, -1), 0.7, burgundy),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 1), (-1, 1), 16),
    ]))
    story.append(sig_tbl)

    if history:
        story.append(Spacer(1, 5))
        hist_str = ' | '.join(f"{h.get('event')} ({h.get('actor')}, {h.get('timestamp_wat')})" for h in history[-4:])
        story.append(Paragraph(f"<b>Traçabilité :</b> {hist_str}", meta_st))

    def _on_page(canvas, _doc):
        canvas.saveState()
        canvas.setFillColor(red)
        canvas.rect(0, 0, A4[0], 12 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont('Times-Italic', 8.5)
        canvas.drawString(15 * mm, 4.5 * mm, f"3M SERVICES — Yaoundé – Nouvelle Route Omnisports, Cameroun · https://3mservice.shop · {doc.reference}")
        canvas.drawRightString(A4[0] - 15 * mm, 4.5 * mm, f"Page {_doc.page}")
        canvas.restoreState()

    pdf.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    buf.seek(0)
    return buf.getvalue()
