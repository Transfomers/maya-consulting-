import os
import re
import json
import random
import time
from flask import Blueprint, render_template, redirect, url_for, flash, request, jsonify, current_app, session
from app.utils.security import csrf_protect
from werkzeug.security import generate_password_hash
from flask_login import login_required, current_user
from app.models import User, Agency, Bus, Route, Trip, Booking, Payment, Feedback, AuditLog, SystemNotification, Driver, CaisseSession, Parcel, TripSchedule, Apartment
from app import db
from datetime import datetime, date, timedelta
from sqlalchemy import func, or_, and_, case
from app.utils.atomic_file import atomic_write

admin = Blueprint('admin', __name__)

# === SECURITY & RBAC DECORATORS ===

def admin_required(f):
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_staff:
            flash('Vous n\'avez pas la permission d\'accéder à cette page.', 'danger')
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    decorated_function.__name__ = f.__name__
    return decorated_function

def teller_required(f):
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role not in ['super_admin', 'admin_agence', 'teller']:
            flash('Vous n\'avez pas la permission d\'accéder à cette page.', 'danger')
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    decorated_function.__name__ = f.__name__
    return decorated_function

def super_admin_required(f):
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != 'super_admin':
            flash('Accès réservé au Super Administrateur.', 'danger')
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    decorated_function.__name__ = f.__name__
    return decorated_function

def draw_pdf_header(p, title_text):
    from app.utils.pdf_branding import BRAND_BORDER, draw_branded_header, draw_red_footer
    page_w, page_h = p._pagesize
    clean_title = title_text.replace("3M SERVICES — ", "").replace("3M SERVICES - ", "").strip()
    draw_branded_header(
        p, page_w, page_h,
        title=clean_title,
        date_str=datetime.utcnow().strftime('%d/%m/%y'),
        doc_ref="3M SERVICES — Document Officiel",
    )
    p.setStrokeColor(BRAND_BORDER)
    p.setLineWidth(0.75)
    p.line(46, page_h - 122, page_w - 46, page_h - 122)
    p.setStrokeColorRGB(0, 0, 0)
    draw_red_footer(p, page_w)

# === NEW: AUDITING AND NOTIFICATION UTILITIES ===

def log_audit(action, target_type=None, target_id=None, details=None):
    user_id = current_user.id if current_user and current_user.is_authenticated else None
    ip_address = request.remote_addr if request else None
    actor = current_user if current_user and current_user.is_authenticated else None
    prefix = (action or '').split('_')[0]
    category = {'CONTRACT': 'contract', 'INVOICE': 'invoice', 'PAYMENT': 'payment', 'BOOKING': 'reservation',
                'APARTMENT': 'reservation', 'TRIP': 'mission', 'MISSION': 'mission', 'BUS': 'mission',
                'DRIVER': 'mission', 'RATING': 'client', 'USER': 'client', 'CLIENT': 'client', 'ADMIN': 'permission',
                'NOTIFICATIONS': 'settings', 'SETTINGS': 'settings', 'AGENCY': 'settings'}.get(prefix, 'other')
    log = AuditLog(
        user_id=user_id,
        actor_name=((actor.real_name or actor.username) if actor else None),
        actor_role=(actor.role if actor else None),
        action=action,
        category=category,
        target_type=target_type,
        target_id=target_id if isinstance(target_id, int) else None,
        details=details,
        ip_address=ip_address
    )
    db.session.add(log)
    db.session.commit()
    
    # Notify super_admin for critical actions performed by non-super_admins
    critical_actions = [
        'TRIP_CANCELLED', 'AGENCY_DELETED', 'ADMIN_CREATED', 
        'ADMIN_DELETED', 'BUS_DELETED', 'ROUTE_DELETED', 'TRIP_DELETED'
    ]
    if action in critical_actions:
        if current_user and current_user.is_authenticated and current_user.role != 'super_admin':
            actor_name = current_user.username
            trigger_notification(
                title="Opération Critique (Audit)",
                message=f"L'utilisateur {actor_name} a effectué l'action: {action} sur {target_type} #{target_id}.",
                type='warning',
                category='operations',
                role_target='super_admin'
            )

def trigger_notification(title, message, type='info', agency_id=None,
                         user_id=None, category='system', role_target=None):
    """
    Central notification dispatcher with role-based routing.

    Parameters:
      title       – Notification title
      message     – Notification body
      type        – 'info' | 'success' | 'warning' | 'danger'
      agency_id   – Agency scope (used for admin_agence targeting)
      user_id     – Specific user to notify (overrides role_target for delivery)
      category    – Taxonomy key (financial, booking, parcel, passenger, travel, etc.)
      role_target – 'super_admin' | 'admin_agence' | 'client' | None (all admins)
    """
    # --- Category → preference mapping ---
    PREF_MAP = {
        # Client categories
        'passenger': 'pref_booking',
        'travel':    'pref_booking',
        'parcel_client': 'pref_parcel',
        'refund':    'pref_financial',
        # Agency admin categories
        'booking':   'pref_booking',
        'parcel':    'pref_parcel',
        'payment':   'pref_financial',
        'wallet':    'pref_financial',
        'shift':     'pref_shift',
        'ops_agency':'pref_system',
        # Super admin categories
        'financial':    'pref_financial',
        'agency_mgmt':  'pref_system',
        'shift_admin':  'pref_shift',
        'operations':   'pref_system',
        'security':     'pref_system',
        # Shared
        'system':    'pref_system',
        'marketing': 'pref_marketing',
    }

    def _check_pref(user, cat):
        """Return True if the user has not disabled this category."""
        pref_field = PREF_MAP.get(cat)
        if pref_field:
            return getattr(user, pref_field, True)
        return True

    def _simulate_delivery(user, title, message):
        if user.email_notifications:
            print(f"[Email] → {user.email} | {title}")
        if user.sms_notifications and user.phone:
            print(f"[SMS]   → {user.phone} | {title}")
        if user.push_notifications:
            print(f"[Push]  → {user.username} | {title}")

    # --- Case 1: Specific user targeted ---
    if user_id:
        target_user = User.query.get(user_id)
        if target_user and _check_pref(target_user, category):
            _simulate_delivery(target_user, title, message)
            notif = SystemNotification(
                title=title, message=message, type=type,
                category=category, role_target=role_target,
                agency_id=agency_id, user_id=user_id
            )
            db.session.add(notif)
            db.session.commit()
        return

    # --- Case 2: Super Admin targeted ---
    if role_target == 'super_admin':
        # Find all super admins and check their preferences
        super_admins = User.query.filter_by(role='super_admin', is_deleted=False).all()
        for sa in super_admins:
            if _check_pref(sa, category):
                _simulate_delivery(sa, title, message)
        notif = SystemNotification(
            title=title, message=message, type=type,
            category=category, role_target='super_admin',
            agency_id=agency_id, user_id=None
        )
        db.session.add(notif)
        db.session.commit()
        return

    # --- Case 3: Agency Admin targeted ---
    if role_target == 'admin_agence' and agency_id:
        agency_admins = User.query.filter_by(
            role='admin_agence', agency_id=agency_id, is_deleted=False
        ).all()
        for aa in agency_admins:
            if _check_pref(aa, category):
                _simulate_delivery(aa, title, message)
        notif = SystemNotification(
            title=title, message=message, type=type,
            category=category, role_target='admin_agence',
            agency_id=agency_id, user_id=None
        )
        db.session.add(notif)
        db.session.commit()
        return

    # --- Case 4: Platform-wide (all admins see it) ---
    notif = SystemNotification(
        title=title, message=message, type=type,
        category=category, role_target=None,
        agency_id=agency_id, user_id=None
    )
    db.session.add(notif)
    db.session.commit()




def get_current_caisse(agency_id):
    from app.models import CaisseSession
    if not agency_id:
        return None
    return CaisseSession.query.filter_by(agency_id=agency_id, status='open').first()


# === SETTINGS (Paramètres) ===
@admin.route('/admin/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def settings():
    return redirect(url_for('admin.profile'))

@admin.route('/admin/email-logs')
@login_required
@super_admin_required
def email_logs():
    from app.models import EmailLog
    logs = EmailLog.query.order_by(EmailLog.id.desc()).limit(100).all()
    return render_template('admin/email_logs.html', logs=logs)

@admin.route('/admin/privacy-records')
@login_required
@super_admin_required
def privacy_records():
    from app.models import PrivacyAcceptance
    records = PrivacyAcceptance.query.order_by(PrivacyAcceptance.accepted_at.desc()).limit(100).all()
    return render_template('admin/privacy_records.html', records=records)

# === FINANCE -> INVOICES REDIRECT ===
@admin.route('/admin/finance')
@login_required
@admin_required
def finance():
    return redirect(url_for('invoices.index'))

@admin.route('/admin/finance/export/pdf')
@login_required
@admin_required
def export_finance_pdf():
    filter_val = request.args.get('filter', 'all')
    today = date.today()
    if current_user.role == 'super_admin':
        query = Booking.query.filter_by(is_deleted=False)
    else:
        # Agency specific
        trips_query = Trip.query.join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False)
        trip_ids = [t.id for t in trips_query.all()]
        query = Booking.query.filter(Booking.trip_id.in_(trip_ids), Booking.is_deleted == False) if trip_ids else None

    if query:
        if filter_val in ['day', 'week', 'month']:
            if filter_val == 'day':
                start_dt = datetime.combine(today, datetime.min.time())
                end_dt = datetime.combine(today, datetime.max.time())
            elif filter_val == 'week':
                start_dt = datetime.combine(today - timedelta(days=6), datetime.min.time())
                end_dt = datetime.combine(today, datetime.max.time())
            elif filter_val == 'month':
                start_dt = datetime.combine(today - timedelta(days=29), datetime.min.time())
                end_dt = datetime.combine(today, datetime.max.time())
                
            bookings = query.filter(Booking.booking_date.between(start_dt, end_dt)).all()
        else:
            bookings = query.all()
    else:
        bookings = []

    # Sort transactions
    recent_transactions = sorted([b for b in bookings if b.payment_status in ['paid', 'refunded', 'pending']], key=lambda x: x.booking_date or datetime.min, reverse=True)

    # Stats
    if filter_val == 'day':
        label = "Aujourd'hui"
    elif filter_val == 'week':
        label = "Cette Semaine"
    elif filter_val == 'month':
        label = "Ce Mois"
    else:
        label = "Tout"

    momo_payments = sum((b.price_paid or 0.0) for b in bookings if b.payment_method and 'momo' in b.payment_method.lower() and b.payment_status == 'paid')
    orange_payments = sum((b.price_paid or 0.0) for b in bookings if b.payment_method and ('orange' in b.payment_method.lower() or 'om' in b.payment_method.lower()) and b.payment_status == 'paid')
    period_sales = momo_payments + orange_payments
    pending_transactions = sum((b.price_paid or 0.0) for b in bookings if b.payment_status == 'pending')
    refund_history = sum(b.refund_amount for b in bookings if b.refund_amount > 0)

    try:
        import io
        from flask import send_file
        from reportlab.lib.pagesizes import letter
        from reportlab.pdfgen import canvas
        
        buffer = io.BytesIO()
        p = canvas.Canvas(buffer, pagesize=letter)
        
        draw_pdf_header(p, "3M SERVICES — RAPPORT FINANCIER")
        
        # Metadata
        p.setFont("Helvetica-Bold", 11)
        p.setFillColorRGB(0.1, 0.1, 0.1)
        p.drawString(50, 715, "Vue d'ensemble financière")
        p.setFont("Helvetica", 9)
        p.drawString(50, 700, f"Période de filtrage : {label}")
        agency_name = "Plateforme Globale (Toutes)" if current_user.role == 'super_admin' else current_user.agency.name
        p.drawString(50, 685, f"Agence : {agency_name}")
        p.drawString(50, 670, f"Généré le : {datetime.now().strftime('%d/%m/%Y %H:%M')}")
        
        # Financial metrics boxes
        p.line(50, 655, 560, 655)
        p.setFont("Helvetica-Bold", 9)
        p.drawString(60, 640, "Recette Totale")
        p.drawString(160, 640, "Paiements MoMo")
        p.drawString(260, 640, "Paiements OM")
        p.drawString(360, 640, "En Attente")
        p.drawString(460, 640, "Remboursements")
        
        p.setFont("Helvetica", 9)
        p.drawString(60, 625, f"{period_sales:,.0f} F")
        p.drawString(160, 625, f"{momo_payments:,.0f} F")
        p.drawString(260, 625, f"{orange_payments:,.0f} F")
        p.drawString(360, 625, f"{pending_transactions:,.0f} F")
        p.drawString(460, 625, f"{refund_history:,.0f} F")
        p.line(50, 615, 560, 615)
        
        # Transactions list table
        p.setFont("Helvetica-Bold", 10)
        p.drawString(50, 595, "TRANSACTIONS RECENTES")
        p.setFont("Helvetica-Bold", 8)
        p.drawString(50, 575, "Date")
        p.drawString(130, 575, "Code Réservation")
        p.drawString(220, 575, "Client / Passager")
        p.drawString(350, 575, "Méthode")
        p.drawString(440, 575, "Statut")
        p.drawString(500, 575, "Montant")
        p.line(50, 565, 560, 565)
        
        y = 545
        p.setFont("Helvetica", 8)
        for t in recent_transactions:
            if y < 50:
                p.showPage()
                p.setFont("Helvetica-Bold", 8)
                p.drawString(50, 750, "Date")
                p.drawString(130, 750, "Code Réservation")
                p.drawString(220, 750, "Client / Passager")
                p.drawString(350, 750, "Méthode")
                p.drawString(440, 750, "Statut")
                p.drawString(500, 750, "Montant")
                p.line(50, 740, 560, 740)
                p.setFont("Helvetica", 8)
                y = 720
                
            p.drawString(50, y, t.booking_date.strftime('%d/%m/%Y %H:%M') if t.booking_date else '')
            p.drawString(130, y, t.booking_code or f"#{t.id}")
            
            name = t.passenger_name or (t.user.username if t.user else 'Client Comptoir')
            p.drawString(220, y, name[:24])
            
            # Payment method
            method = 'MTN MoMo' if (t.payment_method and 'momo' in t.payment_method.lower()) else ('Orange Money' if (t.payment_method and ('orange' in t.payment_method.lower() or 'om' in t.payment_method.lower())) else (t.payment_method or 'Non spécifié'))
            p.drawString(350, y, method)
            p.drawString(440, y, t.payment_status)
            
            # Amount
            amt = f"-{t.refund_amount:,.0f} F" if t.payment_status == 'refunded' else f"{t.price_paid:,.0f} F"
            p.drawString(500, y, amt)
            y -= 15
            
        p.showPage()
        p.save()
        
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f"rapport_finance_{filter_val}.pdf", mimetype='application/pdf')
    except Exception as e:
        import logging
        logging.error(f"Error exporting finance to PDF: {e}")
        flash("Erreur lors de l'export PDF.", "danger")
        return redirect(url_for('admin.finance'))

# === TELLER APP (Guichet P=caisse) ===
@admin.route('/admin/teller/dashboard')
@login_required
@teller_required
def teller_dashboard():
    today = date.today()
    # Query bookings made by this teller today
    teller_bookings = Booking.query.filter(
        Booking.user_id == current_user.id,
        func.date(Booking.booking_date) == today,
        Booking.status != 'cancelled'
    ).all()
    
    today_tickets = len(teller_bookings)
    today_cash = sum((b.price_paid or 0.0) for b in teller_bookings if b.payment_method == 'Cash')
    today_momo = sum((b.price_paid or 0.0) for b in teller_bookings if b.payment_method and ('momo' in b.payment_method.lower() or 'mtn' in b.payment_method.lower() or 'mobile money' in b.payment_method.lower()))
    today_orange = sum((b.price_paid or 0.0) for b in teller_bookings if b.payment_method and ('orange' in b.payment_method.lower() or 'om' in b.payment_method.lower()))
    
    # Upcoming trips for this agency
    now = datetime.utcnow()
    if current_user.role == 'super_admin':
        upcoming_trips = Trip.query.filter(Trip.departure_time >= now, Trip.is_deleted == False).order_by(Trip.departure_time).limit(5).all()
    else:
        upcoming_trips = Trip.query.join(Route).filter(Route.agency_id == current_user.agency_id, Trip.departure_time >= now, Trip.is_deleted == False).order_by(Trip.departure_time).limit(5).all()
        
    agency_id = request.args.get('agency_id') if current_user.role == 'super_admin' else current_user.agency_id
    caisse = get_current_caisse(agency_id)

    return render_template('admin/teller_dashboard.html', 
                           today_tickets=today_tickets, 
                           today_cash=today_cash, 
                           today_momo=today_momo,
                           today_orange=today_orange,
                           upcoming_trips=upcoming_trips,
                           caisse=caisse)

def _parse_seats_int(val, default=5):
    if isinstance(val, int):
        return max(1, val)
    if not val:
        return default
    import re
    m = re.search(r'\d+', str(val))
    return max(1, int(m.group(0))) if m else default


def sync_express_cars_to_sqlite():
    """Ensure every vehicle from Express db.json exists in SQLite Bus table and return {bus_id: img_url}."""
    car_images = {}
    db_path = current_app.config.get('EXPRESS_DB_JSON')
    if not db_path or not os.path.exists(db_path):
        return car_images
    try:
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = json.load(f)
        cars = exp_db.get('cars', [])
        if not cars:
            return car_images
        default_agency = Agency.query.first()
        agency_id = default_agency.id if default_agency else 1
        changed = False
        for c in cars:
            cid = str(c.get('id') or '')
            plate = (c.get('plate') or '').strip()
            brand = (c.get('brand') or c.get('mark') or 'Toyota').strip()
            model = (c.get('model') or c.get('name') or 'Véhicule VIP').strip()
            price = int(c.get('pricePerDay') or c.get('regularPrice') or 100000)
            is_promo = bool(c.get('isPromo'))
            promo_price = int(c.get('promoPrice')) if c.get('promoPrice') else None
            regular_price = int(c.get('regularPrice') or price)
            capacity = _parse_seats_int(c.get('seats'), 5)
            img_url = c.get('img') or c.get('image') or ''

            bus = None
            if cid.startswith('bus-'):
                try:
                    bus = Bus.query.get(int(cid.split('-', 1)[1]))
                except (ValueError, TypeError):
                    bus = None
            if not bus and plate:
                bus = Bus.query.filter_by(bus_number=plate).first()
            if not bus:
                bus = Bus.query.filter(Bus.model.ilike(model), Bus.is_deleted == False).first()

            if not bus:
                safe_plate = plate or f"3M-{random.randint(100, 999)}-{random.randint(10, 99)}"
                if Bus.query.filter_by(bus_number=safe_plate).first():
                    safe_plate = f"{safe_plate[:14]}-{random.randint(10, 99)}"
                bus = Bus(
                    bus_number=safe_plate,
                    brand=brand,
                    model=model[:50],
                    capacity=capacity,
                    status='active',
                    regular_price=regular_price,
                    is_promo=is_promo,
                    promo_price=promo_price,
                    division='LOCATION',
                    agency_id=agency_id,
                    is_deleted=False,
                )
                db.session.add(bus)
                db.session.flush()
                changed = True
            else:
                if bus.is_deleted:
                    continue
                if (not bus.brand or bus.brand.strip() == '') and brand:
                    bus.brand = brand
                    changed = True
                if plate and (bus.bus_number or '').startswith('A-SAISIR'):
                    if not Bus.query.filter(Bus.bus_number == plate, Bus.id != bus.id).first():
                        bus.bus_number = plate
                        changed = True
                if not bus.regular_price and regular_price:
                    bus.regular_price = regular_price
                    changed = True

            if bus and img_url:
                car_images[bus.id] = img_url

        if changed:
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.warning(f"sync_express_cars_to_sqlite error: {e}")
    return car_images


@admin.route('/admin/teller/quick-add-car', methods=['POST'])
@login_required
@teller_required
def teller_quick_add_car():
    data = request.get_json(silent=True) or request.form
    brand = (data.get('brand') or 'Toyota').strip()[:50]
    model = (data.get('model') or '').strip()[:50]
    bus_number = (data.get('bus_number') or '').strip().upper()[:20]
    try:
        capacity = max(1, min(60, int(data.get('capacity') or 5)))
    except (ValueError, TypeError):
        capacity = 5
    try:
        regular_price = max(5000, int(float(data.get('regular_price') or 70000)))
    except (ValueError, TypeError):
        regular_price = 70000

    if not model or not bus_number:
        return jsonify({'success': False, 'error': 'Modèle et immatriculation obligatoires.'}), 400

    if Bus.query.filter_by(bus_number=bus_number).first():
        return jsonify({'success': False, 'error': f"L'immatriculation {bus_number} existe déjà dans le système."}), 409

    agency_id = current_user.agency_id
    if not agency_id:
        ag = Agency.query.first()
        agency_id = ag.id if ag else 1

    bus = Bus(
        bus_number=bus_number,
        brand=brand,
        model=model,
        capacity=capacity,
        status='active',
        regular_price=regular_price,
        is_promo=False,
        division='LOCATION',
        agency_id=agency_id,
        is_deleted=False,
    )
    db.session.add(bus)
    db.session.commit()

    # Sync into Express db.json so the vehicle is also visible across the entire system
    try:
        db_path = current_app.config.get('EXPRESS_DB_JSON')
        if db_path and os.path.exists(db_path):
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = json.load(f)
            cars = exp_db.setdefault('cars', [])
            cars.append({
                "id": f"bus-{bus.id}",
                "name": f"{brand} {model}".strip(),
                "model": model,
                "brand": brand,
                "mark": brand,
                "category": "VIP",
                "price": f"{regular_price:,}".replace(',', ' ') + " FCFA / jour",
                "pricePerDay": regular_price,
                "seats": f"{capacity} places",
                "status": "Disponible",
                "plate": bus_number,
                "img": "/images/cars/flotte/landcruiser.webp",
                "image": "/images/cars/flotte/landcruiser.webp",
                "photos": ["/images/cars/flotte/landcruiser.webp"],
                "isPromo": False,
                "description": f"{brand} {model} — {regular_price:,}".replace(',', ' ') + " FCFA / jour."
            })
            with atomic_write(db_path) as f:
                json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        current_app.logger.warning(f"teller_quick_add_car db.json sync warning: {e}")

    log_audit("QUICK_ADD_CAR", "Bus", bus.id, f"Added vehicle {brand} {model} ({bus_number}) from POS")
    return jsonify({
        'success': True,
        'bus': {
            'id': bus.id,
            'brand': bus.brand,
            'model': bus.model,
            'bus_number': bus.bus_number,
            'capacity': bus.capacity,
            'price': bus.regular_price,
            'is_promo': False,
            'img': ''
        }
    })


@admin.route('/admin/teller/book', methods=['GET', 'POST'])
@login_required
@teller_required
def teller_book():
    caisse = get_current_caisse(current_user.agency_id)
    if request.method == 'POST':
        client_name = request.form.get('client_name', '').strip()
        surname = request.form.get('surname', '').strip()
        phone = request.form.get('phone', '').strip()
        email = request.form.get('email', '').strip()
        bus_id = request.form.get('bus_id') or request.form.get('car_id')
        selected_vehicles_raw = request.form.get('selected_vehicles_json', '').strip()
        date_from_str = request.form.get('date_from', '').strip()
        date_to_str = request.form.get('date_to', '').strip()
        payment_method = request.form.get('payment_method', 'cash').strip().lower() # 'mobile', 'cash', 'pending'
        note = request.form.get('note', '').strip()
        driver_id = request.form.get('driver_id')
        total_price_form = request.form.get('total_price', type=float)

        selected_items = []
        if selected_vehicles_raw:
            try:
                parsed = json.loads(selected_vehicles_raw)
                if isinstance(parsed, list):
                    for item in parsed:
                        bid = int(item.get('bus_id') or 0)
                        qty = max(1, int(item.get('qty') or 1))
                        if bid > 0:
                            b_obj = Bus.query.get(bid)
                            if b_obj and not b_obj.is_deleted:
                                rate = b_obj.promo_price if (b_obj.is_promo and b_obj.promo_price) else (b_obj.regular_price or 100000)
                                selected_items.append({'bus': b_obj, 'qty': qty, 'rate': int(rate)})
            except Exception:
                selected_items = []

        if not selected_items and bus_id:
            b_obj = Bus.query.get_or_404(int(bus_id))
            rate = b_obj.promo_price if (b_obj.is_promo and b_obj.promo_price) else (b_obj.regular_price or 100000)
            selected_items.append({'bus': b_obj, 'qty': 1, 'rate': int(rate)})

        if not all([client_name, surname, date_from_str, date_to_str]) or not selected_items:
            flash("Veuillez renseigner le prénom, le nom, au moins un véhicule VIP et les dates (du / au).", "danger")
            return redirect(url_for('admin.teller_book'))

        bus = selected_items[0]['bus']
        total_units = sum(it['qty'] for it in selected_items)
        if len(selected_items) == 1 and total_units == 1:
            car_display_label = f"{bus.brand or 'Toyota'} {bus.model} ({bus.bus_number})".strip()
        else:
            car_display_label = " + ".join(
                f"{it['qty']}x {(it['bus'].brand or 'Toyota')} {it['bus'].model} ({it['bus'].bus_number})"
                for it in selected_items
            )
            fleet_note = f"[Flotte: {car_display_label}]"
            note = f"{fleet_note} {note}".strip()

        # Parse date from & date to
        try:
            dep_dt = datetime.strptime(date_from_str, '%Y-%m-%dT%H:%M')
        except ValueError:
            try:
                dep_dt = datetime.strptime(date_from_str, '%Y-%m-%d')
            except ValueError:
                dep_dt = datetime.now()

        try:
            arr_dt = datetime.strptime(date_to_str, '%Y-%m-%dT%H:%M')
        except ValueError:
            try:
                arr_dt = datetime.strptime(date_to_str, '%Y-%m-%d')
            except ValueError:
                arr_dt = dep_dt + timedelta(days=1)

        if arr_dt <= dep_dt:
            flash("La date de restitution doit être postérieure à la date de départ.", "danger")
            return redirect(url_for('admin.teller_book'))

        # Duration in days
        delta = arr_dt - dep_dt
        days = max(1, delta.days + (1 if delta.seconds > 3600*4 else 0))

        # Determine combined daily rate across all selected vehicles & quantities
        daily_rate = sum(it['rate'] * it['qty'] for it in selected_items)
        calculated_total = float(days * daily_rate)
        final_price = total_price_form if (total_price_form and total_price_form > 0) else calculated_total

        full_passenger_name = f"{client_name} {surname}".strip()

        # Find or create client User
        passenger_user = None
        if phone:
            passenger_user = User.query.filter_by(phone=phone).first()
        if not passenger_user and email:
            passenger_user = User.query.filter_by(email=email).first()

        if not passenger_user:
            user_phone = phone or f"69{random.randint(1000000, 9999999)}"
            user_email = email or f"client.{random.randint(1000, 9999)}@3mservices.vip"
            clean_first = "".join(c for c in client_name.lower() if c.isalnum())
            clean_last = "".join(c for c in surname.lower() if c.isalnum())
            username = f"{clean_first}.{clean_last}_{random.randint(100, 999)}"
            passenger_user = User(
                username=username,
                email=user_email,
                phone=user_phone,
                first_name=client_name,
                last_name=surname,
                real_name=full_passenger_name,
                role='client'
            )
            passenger_user.set_password(user_phone)
            db.session.add(passenger_user)
            db.session.flush()
        else:
            if not passenger_user.first_name:
                passenger_user.first_name = client_name
            if not passenger_user.last_name:
                passenger_user.last_name = surname
            if not passenger_user.real_name:
                passenger_user.real_name = full_passenger_name
            db.session.flush()

        # Route for VIP counter rental mission
        route = Route.query.filter(Route.origin.like('%Yaoundé%')).first()
        if not route:
            route = Route.query.first()
        route_id = route.id if route else 1

        # Scheduled Trip record representing this vehicle rental sortie
        trip = Trip(
            route_id=route_id,
            bus_id=bus.id,
            driver_id=int(driver_id) if driver_id else None,
            departure_time=dep_dt,
            arrival_time=arr_dt,
            price=final_price,
            capacity=bus.capacity,
            occupied_seats=1,
            status='scheduled'
        )
        db.session.add(trip)
        db.session.flush()

        # Booking code
        booking_code = f"3M-POS-{datetime.now().strftime('%Y%m')}-{random.randint(1000, 9999)}"
        booking_status = 'confirmed' if payment_method in ['cash', 'mobile'] else 'locked'
        payment_status = 'paid' if payment_method in ['cash', 'mobile'] else 'pending'

        booking = Booking(
            user_id=passenger_user.id,
            trip_id=trip.id,
            seat_number='VIP-CAR',
            status=booking_status,
            payment_status=payment_status,
            payment_method=payment_method, # 'mobile', 'cash', 'pending'
            price_paid=final_price if payment_status == 'paid' else 0.0,
            passenger_name=full_passenger_name,
            special_instructions=note,
            return_date=arr_dt,
            booking_code=booking_code
        )
        db.session.add(booking)
        db.session.flush()

        # Record Payment
        payment = Payment(
            booking_id=booking.id,
            amount=final_price,
            status='completed' if payment_status == 'paid' else 'pending',
            payment_method='Cash' if payment_method == 'cash' else ('Mobile Money' if payment_method == 'mobile' else 'Pending')
        )
        db.session.add(payment)

        # Update open caisse session if active
        if caisse and payment_status == 'paid':
            if payment_method == 'cash':
                caisse.total_cash = (caisse.total_cash or 0.0) + final_price
            elif payment_method == 'mobile':
                caisse.total_momo = (caisse.total_momo or 0.0) + final_price

        db.session.commit()

        # Synchronize with Express backend server/data/db.json
        sync_booking_to_express_db({
            "id": booking_code,
            "clientName": full_passenger_name,
            "phone": passenger_user.phone or phone or "",
            "email": passenger_user.email or email or "",
            "carName": car_display_label,
            "carId": f"bus-{bus.id}",
            "vehicles": [
                {
                    "busId": it['bus'].id,
                    "name": f"{it['bus'].brand or 'Toyota'} {it['bus'].model}".strip(),
                    "plate": it['bus'].bus_number,
                    "qty": it['qty'],
                    "dailyRate": it['rate']
                } for it in selected_items
            ],
            "pickUp": "Comptoir Agence 3M SERVICES",
            "dropOff": "Comptoir Agence 3M SERVICES",
            "pickTime": dep_dt.strftime('%Y-%m-%d %H:%M'),
            "dropTime": arr_dt.strftime('%Y-%m-%d %H:%M'),
            "days": days,
            "pricePerDay": daily_rate,
            "totalPrice": int(final_price),
            "status": "Confirmée" if payment_status == 'paid' else "En attente",
            "paymentMethod": payment_method,
            "notes": note,
            "withDriver": bool(driver_id),
            "createdAt": datetime.utcnow().isoformat() + "Z"
        })

        # Operations notification
        trigger_notification(
            title="🚗 Contrat VIP Émis au Comptoir",
            message=f"Réservation #{booking_code} pour {full_passenger_name} — {car_display_label} du {dep_dt.strftime('%d/%m/%Y %H:%M')} au {arr_dt.strftime('%d/%m/%Y %H:%M')}. Règlement : {payment_method.upper()} ({final_price:,.0f} FCFA).",
            type="success", category='booking', role_target='super_admin'
        )

        log_audit("TELLER_BOOKING", "Booking", booking.id, f"VIP POS Booking {booking_code} for {full_passenger_name} ({car_display_label})")

        flash(f"Contrat de location VIP #{booking_code} émis avec succès pour {full_passenger_name} !", "success")

        # Redirect with parameters to trigger receipt modal
        redirect_args = {
            'print_receipt': booking.booking_code,
            'client_name': client_name,
            'surname': surname,
            'full_name': full_passenger_name,
            'phone': passenger_user.phone or phone or '',
            'car_name': car_display_label,
            'date_from': dep_dt.strftime('%d/%m/%Y %H:%M'),
            'date_to': arr_dt.strftime('%d/%m/%Y %H:%M'),
            'days': days,
            'daily_price': int(daily_rate),
            'price': int(final_price),
            'payment_method': payment_method,
            'note': note
        }
        return redirect(url_for('admin.teller_book', **redirect_args))

    # GET Request: Sync system cars from db.json -> SQLite, then fetch all VIP fleet, drivers, clients
    car_images = sync_express_cars_to_sqlite()
    buses = Bus.query.filter_by(is_deleted=False).order_by(Bus.id.asc()).all()
    drivers = Driver.query.filter_by(is_deleted=False).all()
    clients = User.query.filter_by(role='client', is_deleted=False).order_by(User.id.desc()).limit(40).all()
    recent_bookings = Booking.query.order_by(Booking.id.desc()).limit(8).all()
    today_str = datetime.now().strftime('%Y-%m-%dT%H:00')
    tomorrow_str = (datetime.now() + timedelta(days=2)).strftime('%Y-%m-%dT%H:00')

    return render_template(
        'admin/teller_pos.html',
        buses=buses,
        car_images=car_images,
        drivers=drivers,
        clients=clients,
        recent_bookings=recent_bookings,
        today_str=today_str,
        tomorrow_str=tomorrow_str,
        caisse=caisse
    )

@admin.route('/admin/teller/trips')
@login_required
@teller_required
def teller_trips():
    caisse = get_current_caisse(current_user.agency_id)
    today = datetime.utcnow()
    if current_user.role == 'super_admin':
        trips_query = Trip.query.filter_by(is_deleted=False)
    else:
        trips_query = Trip.query.join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False)

    upcoming_trips = trips_query.filter(Trip.departure_time >= today).order_by(Trip.departure_time).all()
    past_trips = trips_query.filter(Trip.departure_time < today).order_by(Trip.departure_time.desc()).all()
    cancelled_trips = trips_query.filter(Trip.status == 'cancelled').all()
    
    if current_user.role == 'super_admin':
        unpaid_bookings = Booking.query.join(Trip).filter(Booking.payment_status == 'pending', Trip.departure_time >= today).order_by(Trip.departure_time).all()
    else:
        unpaid_bookings = Booking.query.join(Trip).join(Route).filter(Route.agency_id == current_user.agency_id, Booking.payment_status == 'pending', Trip.departure_time >= today).order_by(Trip.departure_time).all()
    
    return render_template('admin/teller_operations.html', 
                           upcoming_trips=upcoming_trips, 
                           past_trips=past_trips,
                           cancelled_trips=cancelled_trips,
                           unpaid_bookings=unpaid_bookings,
                           caisse=caisse)

@admin.route('/admin/teller/booking/<int:booking_id>/pay', methods=['POST'])
@login_required
@teller_required
def pay_booking(booking_id):
    caisse = get_current_caisse(current_user.agency_id)
    if not caisse:
        flash("La caisse est fermée. Vous ne pouvez pas encaisser de paiement.", "danger")
        return redirect(url_for('admin.teller_trips'))
        
    booking = Booking.query.get_or_404(booking_id)
    if current_user.role != 'super_admin' and booking.trip.route.agency_id != current_user.agency_id:
        flash("Accès refusé.", "danger")
        return redirect(url_for('admin.teller_trips'))
    
    booking.payment_status = 'paid'
    db.session.commit()
    flash("Paiement validé avec succès.", "success")
    return redirect(url_for('admin.teller_trips'))

@admin.route('/api/trips/search')
@login_required
@teller_required
def search_trips():
    origin = request.args.get('origin')
    destination = request.args.get('destination')
    date_str = request.args.get('date')
    
    query = Trip.query.join(Route).filter(Trip.is_deleted == False, Trip.status.notin_(['cancelled', 'completed']))
    
    if current_user.role != 'super_admin':
        query = query.filter(Route.agency_id == current_user.agency_id)
        
    if origin:
        query = query.filter(Route.origin == origin)
    if destination:
        query = query.filter(Route.destination == destination)
    if date_str:
        # Match only the date part of the departure time
        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            query = query.filter(func.date(Trip.departure_time) == target_date)
        except ValueError:
            pass
            
    trips = query.order_by(Trip.departure_time).all()
    
    results = []
    for trip in trips:
        results.append({
            'id': trip.id,
            'origin': trip.route.origin,
            'destination': trip.route.destination,
            'time': trip.departure_time.strftime('%H:%M'),
            'price': trip.price,
            'available_seats': trip.capacity - trip.occupied_seats
        })
        
    from flask import jsonify
    return jsonify({'trips': results})

@admin.route('/api/teller/search_client')
@login_required
@teller_required
def search_client():
    phone = request.args.get('phone')
    if not phone:
        return jsonify({'found': False})
        
    user = User.query.filter_by(phone=phone, role='client').first()
    if user:
        # Count trips for "Frequent traveler" badge
        trip_count = Booking.query.filter_by(user_id=user.id, status='confirmed').count()
        # We might not have the name if it's stored in booking, but let's try to get the latest booking passenger_name
        latest_booking = Booking.query.filter_by(user_id=user.id).order_by(Booking.booking_date.desc().nulls_last()).first()
        name = latest_booking.passenger_name if latest_booking else ""
        
        return jsonify({
            'found': True,
            'name': name,
            'phone': user.phone,
            'trip_count': trip_count
        })
        
    return jsonify({'found': False})

@admin.route('/admin/teller/trip/<int:trip_id>/status/<string:status>', methods=['POST'])
@login_required
@teller_required
@csrf_protect
def update_trip_status(trip_id, status):
    trip = Trip.query.get_or_404(trip_id)
    
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        flash("Accès refusé.", "danger")
        return redirect(url_for('admin.teller_trips'))
        
    valid_statuses = ['scheduled', 'boarding', 'departed', 'delayed', 'arrived', 'cancelled', 'completed']
    if status in valid_statuses:
        old_status = trip.status
        trip.status = status
        db.session.commit()
        log_audit("TRIP_STATUS_UPDATED", "Trip", trip.id, f"Changed status from {old_status} to {status}")
        flash(f"Statut du trajet mis à jour: {status}", "success")
        
        # Notify passengers and agency admin when trip is delayed or cancelled
        if status == 'delayed':
            # Agency Admin notification
            trigger_notification(
                title="⏱️ Voyage Retardé",
                message=f"Le trajet #{trip.id} ({trip.route.origin} → {trip.route.destination}) du {trip.departure_time.strftime('%d/%m/%Y %H:%M')} est en retard.",
                type='warning', category='ops_agency', role_target='admin_agence',
                agency_id=trip.route.agency_id
            )
            # Notify each confirmed passenger
            confirmed = Booking.query.filter_by(trip_id=trip.id, status='confirmed', is_deleted=False).all()
            for b in confirmed:
                if b.user_id:
                    trigger_notification(
                        title="⏱️ Votre Bus est en Retard",
                        message=f"Votre voyage de {trip.route.origin} vers {trip.route.destination} prévu à {trip.departure_time.strftime('%H:%M')} est retardé. Veuillez rester à l'écoute.",
                        type='warning', category='travel', role_target='client',
                        user_id=b.user_id
                    )
        elif status == 'cancelled':
            trigger_notification(
                title="🔴 Voyage Annulé (Teller)",
                message=f"Le trajet #{trip.id} ({trip.route.origin} → {trip.route.destination}) a été annulé par le guichet.",
                type='danger', category='ops_agency', role_target='admin_agence',
                agency_id=trip.route.agency_id
            )
    else:
        flash("Statut invalide.", "danger")
        
    return redirect(url_for('admin.teller_trips'))

@admin.route('/admin/teller/scan_ticket/<string:booking_code>')
@login_required
@teller_required
def scan_ticket(booking_code):
    booking = Booking.query.filter_by(booking_code=booking_code).first_or_404()
    
    if current_user.role != 'super_admin' and booking.trip.route.agency_id != current_user.agency_id:
        flash("Accès refusé. Contrat d'une autre agence.", "danger")
        return redirect(url_for('admin.teller_trips'))
        
    if booking.status != 'confirmed':
        flash(f"Contrat invalide (Statut: {booking.status}).", "danger")
        return redirect(url_for('admin.teller_trips'))
        
    if booking.boarding_status == 'boarded':
        flash("Ce contrat a déjà été validé pour mise à disposition du véhicule.", "warning")
        return redirect(url_for('admin.teller_trips'))
        
    # Mark as boarded
    booking.boarding_status = 'boarded'
    db.session.commit()
    
    log_audit("TICKET_SCANNED", "Booking", booking.id, f"Contract {booking_code} validated for vehicle dispatch.")
    flash(f"Succès ! Prise en charge validée pour le client VIP {booking.passenger_name} (Réf {booking.seat_number}).", "success")
    return redirect(url_for('admin.teller_trips'))

# === DASHBOARD ===
def get_dashboard_stats(agency_id, start_dt, end_dt):
    now_dt = datetime.now()
    # Setup queries with agency filter if needed
    if agency_id:
        trip_ids_query = db.session.query(Trip.id).join(Route).filter(Route.agency_id == agency_id, Trip.is_deleted == False)
        
        # Booking query scoped to these trips
        bookings_query = Booking.query.filter(Booking.trip_id.in_(trip_ids_query), Booking.is_deleted == False)
        
        # Trips in period
        trips_in_period = Trip.query.join(Route).filter(
            Route.agency_id == agency_id,
            Trip.departure_time.between(start_dt, end_dt),
            Trip.is_deleted == False
        )
        
        # Active trips (currently running)
        active_trips_query = Trip.query.join(Route).filter(
            Route.agency_id == agency_id,
            Trip.departure_time <= now_dt,
            Trip.arrival_time >= now_dt,
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        )
        
        # Upcoming trips (starting between start_dt and end_dt and > now)
        upcoming_trips_query = Trip.query.join(Route).filter(
            Route.agency_id == agency_id,
            Trip.departure_time.between(max(start_dt, now_dt), end_dt),
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        )
        
        # Cancelled trips starting in period
        cancelled_trips_query = Trip.query.join(Route).filter(
            Route.agency_id == agency_id,
            Trip.departure_time.between(start_dt, end_dt),
            Trip.status == 'cancelled',
            Trip.is_deleted == False
        )

        # Cars currently out (active mission)
        cars_out_now = db.session.query(Trip.bus_id).join(Route).filter(
            Route.agency_id == agency_id,
            Trip.departure_time <= now_dt,
            Trip.arrival_time >= now_dt,
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        ).distinct().count()

        # Cars out in period
        cars_out_period = db.session.query(Trip.bus_id).join(Route).filter(
            Route.agency_id == agency_id,
            Trip.departure_time.between(start_dt, end_dt),
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        ).distinct().count()
        
        buses_count = Bus.query.filter_by(agency_id=agency_id, is_deleted=False).count()
        buses_active = Bus.query.filter_by(agency_id=agency_id, status='active', is_deleted=False).count()
        buses_maint = Bus.query.filter_by(agency_id=agency_id, status='maintenance', is_deleted=False).count()
        drivers_active = Driver.query.filter_by(agency_id=agency_id, status='on_trip', is_deleted=False).count()
        promo_count = Bus.query.filter_by(agency_id=agency_id, is_promo=True, is_deleted=False).count()
    else:
        # Super admin (global)
        bookings_query = Booking.query.filter_by(is_deleted=False)
        
        trips_in_period = Trip.query.filter(
            Trip.departure_time.between(start_dt, end_dt),
            Trip.is_deleted == False
        )
        
        active_trips_query = Trip.query.filter(
            Trip.departure_time <= now_dt,
            Trip.arrival_time >= now_dt,
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        )
        
        upcoming_trips_query = Trip.query.filter(
            Trip.departure_time.between(max(start_dt, now_dt), end_dt),
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        )
        
        cancelled_trips_query = Trip.query.filter(
            Trip.departure_time.between(start_dt, end_dt),
            Trip.status == 'cancelled',
            Trip.is_deleted == False
        )

        # Cars currently out (active mission)
        cars_out_now = db.session.query(Trip.bus_id).filter(
            Trip.departure_time <= now_dt,
            Trip.arrival_time >= now_dt,
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        ).distinct().count()

        # Cars out in period
        cars_out_period = db.session.query(Trip.bus_id).filter(
            Trip.departure_time.between(start_dt, end_dt),
            Trip.status != 'cancelled',
            Trip.is_deleted == False
        ).distinct().count()
        
        buses_count = Bus.query.filter_by(is_deleted=False).count()
        buses_active = Bus.query.filter_by(status='active', is_deleted=False).count()
        buses_maint = Bus.query.filter_by(status='maintenance', is_deleted=False).count()
        drivers_active = Driver.query.filter_by(status='on_trip', is_deleted=False).count()
        promo_count = Bus.query.filter_by(is_promo=True, is_deleted=False).count()

    total_clients_all = User.query.filter_by(role='client', is_deleted=False).count()
    apartments_count = Apartment.query.filter_by(is_deleted=False).count()
    available_apartments = Apartment.query.filter_by(status='Disponible', is_deleted=False).count()

    # Calculate metrics
    # 1. Revenue
    revenue = db.session.query(func.sum(Booking.price_paid)).filter(
        Booking.trip_id.in_(db.session.query(Trip.id).filter(Trip.is_deleted == False)) if not agency_id else Booking.trip_id.in_(trip_ids_query),
        Booking.booking_date.between(start_dt, end_dt),
        Booking.status == 'confirmed',
        Booking.payment_method.in_(['momo', 'orange']),
        Booking.is_deleted == False
    ).scalar() or 0.0
    
    # 1b. Parcel Revenue
    if agency_id:
        parcel_revenue = db.session.query(func.sum(Parcel.price)).filter(
            Parcel.agency_id == agency_id,
            Parcel.created_at.between(start_dt, end_dt),
            Parcel.payment_status == 'paid',
            Parcel.status != 'cancelled'
        ).scalar() or 0.0
    else:
        parcel_revenue = db.session.query(func.sum(Parcel.price)).filter(
            Parcel.created_at.between(start_dt, end_dt),
            Parcel.payment_status == 'paid',
            Parcel.status != 'cancelled'
        ).scalar() or 0.0
    
    # 1c. Collected revenue, all payment methods (cash, MoMo, OM, card, transfer),
    #     and the amount still to collect on confirmed but unpaid bookings.
    period_confirmed = bookings_query.filter(
        Booking.booking_date.between(start_dt, end_dt),
        Booking.status == 'confirmed'
    )
    revenue_collected = period_confirmed.filter(Booking.payment_status == 'paid') \
        .with_entities(func.coalesce(func.sum(Booking.price_paid), 0)).scalar() or 0.0
    revenue_outstanding = period_confirmed.filter(Booking.payment_status != 'paid') \
        .with_entities(func.coalesce(func.sum(Booking.price_paid), 0)).scalar() or 0.0

    # 2. Operations / Trips
    trips_count = trips_in_period.count()
    active_trips = active_trips_query.count()
    upcoming_trips = upcoming_trips_query.count()
    cancelled_trips = cancelled_trips_query.count()
    
    # 3. Bookings
    bookings_in_period_query = bookings_query.filter(Booking.booking_date.between(start_dt, end_dt))
    bookings_count = bookings_in_period_query.count()
    pending_bookings = bookings_in_period_query.filter((Booking.status == 'locked') | (Booking.payment_status == 'pending')).count()
    confirmed_bookings = bookings_in_period_query.filter(Booking.status == 'confirmed').count()
    cancelled_bookings = bookings_in_period_query.filter(Booking.status == 'cancelled').count()
    
    # 4. Customers
    if agency_id:
        new_customers = User.query.filter(
            User.role == 'client',
            User.created_at.between(start_dt, end_dt),
            User.is_deleted == False
        ).filter(User.id.in_(
            db.session.query(Booking.user_id).filter(Booking.trip_id.in_(trip_ids_query))
        )).count()
        
        active_customers = db.session.query(Booking.user_id).filter(
            Booking.trip_id.in_(trip_ids_query),
            Booking.booking_date.between(start_dt, end_dt),
            Booking.is_deleted == False
        ).distinct().count()
        
        repeat_customers_subquery = db.session.query(Booking.user_id).filter(
            Booking.trip_id.in_(trip_ids_query),
            Booking.booking_date.between(start_dt, end_dt),
            Booking.is_deleted == False
        ).group_by(Booking.user_id).having(func.count(Booking.id) > 1).subquery()
        repeat_customers = db.session.query(repeat_customers_subquery).count()
    else:
        new_customers = User.query.filter(
            User.role == 'client',
            User.created_at.between(start_dt, end_dt),
            User.is_deleted == False
        ).count()
        
        active_customers = db.session.query(Booking.user_id).filter(
            Booking.booking_date.between(start_dt, end_dt),
            Booking.is_deleted == False
        ).distinct().count()
        
        repeat_customers_subquery = db.session.query(Booking.user_id).filter(
            Booking.booking_date.between(start_dt, end_dt),
            Booking.is_deleted == False
        ).group_by(Booking.user_id).having(func.count(Booking.id) > 1).subquery()
        repeat_customers = db.session.query(repeat_customers_subquery).count()
        
    return {
        'revenue': float(revenue),
        'parcel_revenue': float(parcel_revenue),
        'revenue_collected': float(revenue_collected),
        'revenue_outstanding': float(revenue_outstanding),
        'trips_count': trips_count,
        'active_trips': active_trips,
        'upcoming_trips': upcoming_trips,
        'cancelled_trips': cancelled_trips,
        'cars_out': cars_out_now,
        'cars_out_period': cars_out_period,
        'total_clients': total_clients_all,
        'new_customers': new_customers,
        'active_customers': active_customers,
        'repeat_customers': repeat_customers,
        'bookings_count': bookings_count,
        'pending_bookings': pending_bookings,
        'confirmed_bookings': confirmed_bookings,
        'cancelled_bookings': cancelled_bookings,
        'buses_count': buses_count,
        'buses_active': buses_active,
        'buses_maint': buses_maint,
        'drivers_active': drivers_active,
        'apartments_count': apartments_count,
        'available_apartments': available_apartments,
        'promo_count': promo_count
    }

# Background jobs the dashboard used to run on *every* page load. They write to
# the database, so we run them at most once every few minutes per process.
_DASHBOARD_JOB_LAST_RUN = {}
_DASHBOARD_JOB_INTERVAL_SECONDS = 300


def _run_dashboard_job_throttled(key, job):
    now_ts = time.monotonic()
    last = _DASHBOARD_JOB_LAST_RUN.get(key)
    if last is not None and now_ts - last < _DASHBOARD_JOB_INTERVAL_SECONDS:
        return
    _DASHBOARD_JOB_LAST_RUN[key] = now_ts
    job()


# Trip statuses that mean the vehicle has been handed back or the mission is over.
_TRIP_CLOSED_STATUSES = ('cancelled', 'completed', 'arrived', 'archived')


def _trip_client_label(trip):
    """Best available client name for a mission, without inventing one."""
    if trip.contact_person:
        return trip.contact_person
    booking = trip.bookings.filter_by(is_deleted=False).first()
    if booking:
        if booking.passenger_name:
            return booking.passenger_name
        if booking.user:
            return booking.user.real_name or booking.user.username
    return None


@admin.route('/admin', strict_slashes=False)
@admin.route('/admin/dashboard')
@login_required
@admin_required
def dashboard():
    _run_dashboard_job_throttled('restitutions', check_due_vehicle_restitutions)
    _run_dashboard_job_throttled('visitor_sync', sync_visitors_and_customers_from_db_json)

    is_super = current_user.role == 'super_admin'
    agency = None
    agency_id = None
    if not is_super:
        agency = current_user.agency
        if not agency:
            # Rattache automatiquement l'agence principale par défaut pour ne jamais rediriger un admin vers le site client
            agency = Agency.query.first()
            if agency:
                current_user.agency_id = agency.id
                db.session.commit()
        if not agency:
            flash('Erreur: Aucune agence associée à votre compte.', 'danger')
            return redirect(url_for('auth.admin_login'))
        agency_id = agency.id

    now = datetime.now()
    today = now.date()
    day_start = datetime.combine(today, datetime.min.time())
    day_end = datetime.combine(today, datetime.max.time())
    week_start = day_start - timedelta(days=6)
    month_start = day_start - timedelta(days=29)

    # ── Period KPIs (Today / 7 days / 30 days / All) ─────────────────────
    stats_day = get_dashboard_stats(agency_id, day_start, day_end)
    stats_week = get_dashboard_stats(agency_id, week_start, day_end)
    stats_month = get_dashboard_stats(agency_id, month_start, day_end)
    stats_all = get_dashboard_stats(agency_id, datetime(2000, 1, 1), datetime(2100, 1, 1))

    # ── Scoped base queries (global for super admin, agency otherwise) ───
    trip_q = Trip.query.filter(Trip.is_deleted == False)
    bus_q = Bus.query.filter(Bus.is_deleted == False)
    booking_q = Booking.query.filter(Booking.is_deleted == False)
    if agency_id:
        agency_trip_ids = db.session.query(Trip.id).join(Route).filter(
            Route.agency_id == agency_id, Trip.is_deleted == False)
        trip_q = trip_q.join(Route).filter(Route.agency_id == agency_id)
        bus_q = bus_q.filter(Bus.agency_id == agency_id)
        booking_q = booking_q.filter(Booking.trip_id.in_(agency_trip_ids))

    # ── Live fleet status ────────────────────────────────────────────────
    rented_bus_ids = [bid for (bid,) in trip_q.filter(
        Trip.departure_time <= now,
        Trip.arrival_time >= now,
        Trip.status.notin_(_TRIP_CLOSED_STATUSES)
    ).with_entities(Trip.bus_id).distinct()]
    fleet_total = bus_q.count()
    fleet_maintenance = bus_q.filter(Bus.status == 'maintenance').count()
    fleet_rented = bus_q.filter(Bus.status != 'maintenance', Bus.id.in_(rented_bus_ids)).count() if rented_bus_ids else 0
    fleet = {
        'total': fleet_total,
        'available': max(0, fleet_total - fleet_maintenance - fleet_rented),
        'rented': fleet_rented,
        'maintenance': fleet_maintenance,
        'promo': bus_q.filter(Bus.is_promo == True).count(),
    }

    # ── Pickups & returns in the next 48 h, plus overdue returns ─────────
    horizon = now + timedelta(hours=48)
    open_trips = trip_q.filter(Trip.status.notin_(_TRIP_CLOSED_STATUSES))
    movements = []
    for t in open_trips.filter(Trip.departure_time.between(now, horizon)).order_by(Trip.departure_time).limit(15):
        movements.append({'kind': 'pickup', 'at': t.departure_time, 'trip': t})
    for t in open_trips.filter(Trip.arrival_time.between(now, horizon)).order_by(Trip.arrival_time).limit(15):
        movements.append({'kind': 'return', 'at': t.arrival_time, 'trip': t})
    overdue_trips = open_trips.filter(Trip.arrival_time < now).order_by(Trip.arrival_time).limit(50).all()
    overdue_details = []
    for t in overdue_trips:
        movements.append({'kind': 'overdue', 'at': t.arrival_time, 'trip': t})
        delta = now - t.arrival_time
        total_hours = max(1, int(delta.total_seconds() // 3600))
        days_over = total_hours // 24
        rem_hours = total_hours % 24
        delay_label = f"{days_over}j {rem_hours}h" if days_over else f"{rem_hours}h"
        client_phone = ''
        try:
            first_bk = next((b for b in (t.bookings or []) if not b.is_deleted and b.status != 'cancelled'), None)
            if first_bk:
                client_phone = getattr(first_bk, 'passenger_phone', '') or (first_bk.user.phone if first_bk.user else '') or ''
        except Exception:
            pass
        overdue_details.append({
            'trip': t,
            'client': _trip_client_label(t),
            'client_phone': client_phone,
            'delay_label': delay_label,
        })
    kind_order = {'overdue': 0, 'pickup': 1, 'return': 1}
    movements.sort(key=lambda m: (kind_order[m['kind']], m['at']))
    for m in movements:
        m['client'] = _trip_client_label(m['trip'])

    # ── 30-day series: bookings count and collected revenue per day ──────
    day_col = func.date(Booking.booking_date)
    paid_amount = case(
        (and_(Booking.status == 'confirmed', Booking.payment_status == 'paid'), Booking.price_paid),
        else_=0)
    series_rows = booking_q.filter(Booking.booking_date >= month_start) \
        .with_entities(day_col, func.count(Booking.id), func.coalesce(func.sum(paid_amount), 0)) \
        .group_by(day_col).all()
    by_day = {str(d)[:10]: (int(c or 0), float(r or 0)) for d, c, r in series_rows}
    chart_labels, chart_bookings, chart_revenue = [], [], []
    for i in range(30):
        d = today - timedelta(days=29 - i)
        c, r = by_day.get(d.isoformat(), (0, 0.0))
        chart_labels.append(d.strftime('%d/%m'))
        chart_bookings.append(c)
        chart_revenue.append(r)

    # ── Top vehicles over the last 30 days (missions & mission value) ───
    top_rows = trip_q.filter(
        Trip.departure_time >= month_start,
        Trip.status != 'cancelled'
    ).with_entities(Trip.bus_id, func.count(Trip.id), func.coalesce(func.sum(Trip.price), 0)) \
        .group_by(Trip.bus_id).order_by(func.count(Trip.id).desc()).limit(5).all()
    top_bus_map = {b.id: b for b in Bus.query.filter(Bus.id.in_([r[0] for r in top_rows])).all()} if top_rows else {}
    top_vehicles = [
        {'bus': top_bus_map.get(bid), 'missions': int(cnt), 'value': float(val)}
        for bid, cnt, val in top_rows if top_bus_map.get(bid)
    ]

    # ── Tables ───────────────────────────────────────────────────────────
    recent_bookings = booking_q.order_by(Booking.booking_date.desc().nulls_last()).limit(50).all()
    recent_visitors = User.query.filter_by(role='client', is_deleted=False) \
        .order_by(User.created_at.desc(), User.id.desc()).limit(8).all()
    recent_audit_logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(20).all() if is_super else []

    total_apartments = Apartment.query.filter_by(is_deleted=False).count()
    available_apartments = Apartment.query.filter_by(status='Disponible', is_deleted=False).count()

    # ── Indicateurs métier par période (réservations, clients, appartements, CA encaissé) ──
    from app.services.dashboard_kpis import build_dashboard_kpis, resolve_period, PERIODS
    try:
        kp = build_dashboard_kpis(agency_id, request.args)
        kp_error = None
    except Exception as exc:  # état d'erreur explicite plutôt qu'une page 500
        db.session.rollback()
        current_app.logger.exception("Calcul des indicateurs du tableau de bord impossible")
        kp, kp_error = {'period': resolve_period(request.args), 'periods': PERIODS}, str(exc)
    export_range = {'today': 'day', '7d': 'week', '30d': 'month'}.get(kp['period']['key'], 'all')

    from app.routes.missions import build_quick_actions_context
    return render_template('admin/dashboard.html',
                           kp=kp, kp_error=kp_error, export_range=export_range,
                           is_super=is_super,
                           agency=agency,
                           stats_day=stats_day,
                           stats_week=stats_week,
                           stats_month=stats_month,
                           stats_all=stats_all,
                           fleet=fleet,
                           movements=movements,
                           overdue_count=len(overdue_trips),
                           overdue_details=overdue_details,
                           chart_labels=chart_labels,
                           chart_bookings=chart_bookings,
                           chart_revenue=chart_revenue,
                           top_vehicles=top_vehicles,
                           recent_bookings=recent_bookings,
                           recent_visitors=recent_visitors,
                           recent_audit_logs=recent_audit_logs,
                           total_apartments=total_apartments,
                           available_apartments=available_apartments,
                           public_site_url=current_app.config.get('PUBLIC_SITE_URL'),
                           today_date=today,
                           tomorrow_date=today + timedelta(days=1),
                           **build_quick_actions_context())


# === EXPORTS FOR DASHBOARD GROUPED STATS ===
@admin.route('/admin/dashboard/export/csv')
@login_required
@admin_required
def export_dashboard_csv():
    time_range = request.args.get('range', 'day')
    today = date.today()
    day_end = datetime.combine(today, datetime.max.time())
    
    if time_range == 'day':
        start_dt = datetime.combine(today, datetime.min.time())
        label = "Aujourd'hui"
    elif time_range == 'week':
        start_dt = datetime.combine(today - timedelta(days=6), datetime.min.time())
        label = "Cette Semaine"
    else:
        start_dt = datetime.combine(today - timedelta(days=29), datetime.min.time())
        label = "Ce Mois"
        
    agency_id = None if current_user.role == 'super_admin' else current_user.agency_id
    stats = get_dashboard_stats(agency_id, start_dt, day_end)
    
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(["RAPPORT D'ACTIVITE - 3M SERVICES"])
    writer.writerow([f"Periode: {label} (de {start_dt.strftime('%d/%m/%Y')} a {day_end.strftime('%d/%m/%Y')})"])
    if current_user.role == 'super_admin':
        writer.writerow(["Agence: Plateforme Globale (Toutes)"])
    else:
        writer.writerow([f"Agence: {current_user.agency.name}"])
    writer.writerow([])
    
    writer.writerow(["CATEGORIE", "INDICATEUR", "VALEUR"])
    writer.writerow(["Revenue", "Chiffre d'Affaires", f"{stats['revenue']:.0f} FCFA"])
    
    writer.writerow(["Operations", "Voyages Total", stats['trips_count']])
    writer.writerow(["Operations", "Voyages Actifs", stats['active_trips']])
    writer.writerow(["Operations", "Voyages A Venir", stats['upcoming_trips']])
    writer.writerow(["Operations", "Voyages Annules", stats['cancelled_trips']])
    
    writer.writerow(["Customers", "Nouveaux Clients", stats['new_customers']])
    writer.writerow(["Customers", "Clients Actifs", stats['active_customers']])
    writer.writerow(["Customers", "Clients Fidele (Repeat)", stats['repeat_customers']])
    
    writer.writerow(["Bookings", "Reservations Total", stats['bookings_count']])
    writer.writerow(["Bookings", "Reservations En Attente", stats['pending_bookings']])
    writer.writerow(["Bookings", "Reservations Confirmees", stats['confirmed_bookings']])
    writer.writerow(["Bookings", "Reservations Annulees", stats['cancelled_bookings']])
    
    writer.writerow(["Fleet", "Bus Disponibles", stats['buses_active']])
    writer.writerow(["Fleet", "Bus en Maintenance", stats['buses_maint']])
    writer.writerow(["Fleet", "Chauffeurs Actifs (En Trajet)", stats['drivers_active']])
    
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = f"attachment; filename=dashboard_report_{time_range}.csv"
    output.headers["Content-type"] = "text/csv"
    return output


@admin.route('/admin/dashboard/export/pdf')
@login_required
@admin_required
def export_dashboard_pdf():
    time_range = request.args.get('range', 'day')
    today = date.today()
    day_end = datetime.combine(today, datetime.max.time())
    
    if time_range == 'day':
        start_dt = datetime.combine(today, datetime.min.time())
        label = "Aujourd'hui"
    elif time_range == 'week':
        start_dt = datetime.combine(today - timedelta(days=6), datetime.min.time())
        label = "Cette Semaine"
    else:
        start_dt = datetime.combine(today - timedelta(days=29), datetime.min.time())
        label = "Ce Mois"
        
    agency_id = None if current_user.role == 'super_admin' else current_user.agency_id
    stats = get_dashboard_stats(agency_id, start_dt, day_end)
    
    try:
        import io
        from flask import send_file
        from reportlab.lib.pagesizes import letter
        from reportlab.pdfgen import canvas
        
        buffer = io.BytesIO()
        p = canvas.Canvas(buffer, pagesize=letter)
        
        draw_pdf_header(p, "3M SERVICES — RAPPORT D'ACTIVITE")
        
        p.setFont("Helvetica", 10)
        p.setFillColorRGB(0.2, 0.2, 0.2)
        p.drawString(50, 720, f"Periode: {label} (du {start_dt.strftime('%d/%m/%Y')} au {day_end.strftime('%d/%m/%Y')})")
        agency_name = "Plateforme Globale (Toutes)" if current_user.role == 'super_admin' else current_user.agency.name
        p.drawString(50, 705, f"Agence: {agency_name}")
        p.drawString(50, 690, f"Genere le: {datetime.now().strftime('%d/%m/%Y %H:%M')}")
        p.line(50, 680, 560, 680)
        
        # Render sections
        y = 650
        sections = [
            ("Revenue", [
                ("Chiffre d'Affaires", f"{stats['revenue']:.0f} FCFA")
            ]),
            ("Operations", [
                ("Voyages Total", str(stats['trips_count'])),
                ("Voyages Actifs (En Cours)", str(stats['active_trips'])),
                ("Voyages A Venir", str(stats['upcoming_trips'])),
                ("Voyages Annules", str(stats['cancelled_trips']))
            ]),
            ("Customers", [
                ("Nouveaux Clients", str(stats['new_customers'])),
                ("Clients Actifs", str(stats['active_customers'])),
                ("Clients Fideles (Repeat)", str(stats['repeat_customers']))
            ]),
            ("Bookings", [
                ("Reservations Total", str(stats['bookings_count'])),
                ("Reservations En Attente", str(stats['pending_bookings'])),
                ("Reservations Confirmees", str(stats['confirmed_bookings'])),
                ("Reservations Annulees", str(stats['cancelled_bookings']))
            ]),
            ("Fleet & Drivers", [
                ("Bus Disponibles", str(stats['buses_active'])),
                ("Bus en Maintenance", str(stats['buses_maint'])),
                ("Chauffeurs Actifs (En Trajet)", str(stats['drivers_active']))
            ])
        ]
        
        for sec_title, items in sections:
            if y < 100:
                p.showPage()
                y = 750
                p.setFont("Helvetica-Bold", 12)
                p.setFillColorRGB(0.79, 0.16, 0.16)
                p.drawString(50, y, f"Suite du Rapport - {label}")
                p.line(50, y-10, 560, y-10)
                y -= 30
                
            p.setFont("Helvetica-Bold", 12)
            p.setFillColorRGB(0.79, 0.16, 0.16)
            p.drawString(50, y, sec_title.upper())
            p.line(50, y-5, 560, y-5)
            y -= 20
            
            p.setFont("Helvetica", 10)
            p.setFillColorRGB(0, 0, 0)
            for name, value in items:
                p.drawString(70, y, name)
                p.drawRightString(540, y, value)
                y -= 15
            y -= 10
            
        p.showPage()
        p.save()
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f"dashboard_report_{time_range}.pdf", mimetype='application/pdf')
    except Exception as e:
        import logging
        logging.error(f"Error exporting dashboard to PDF: {e}")
        flash("Erreur lors de l'export PDF.", "danger")
        return redirect(url_for('admin.dashboard'))

# === SUPER ADMIN: CRUD AGENCIES ===
@admin.route('/admin/agencies')
@login_required
@super_admin_required
def agencies():
    agencies = Agency.query.filter_by(is_deleted=False).all()
    return render_template('admin/agencies.html', agencies=agencies)

@admin.route('/manage_contact_message/<int:msg_id>', methods=['POST'])
@login_required
@admin_required
def manage_contact_message(msg_id):
    from app.models import ContactMessage
    msg = ContactMessage.query.get_or_404(msg_id)
    action = request.form.get('action')
    if action == 'mark_read':
        msg.is_read = True
    elif action == 'delete':
        msg.is_deleted = True
    db.session.commit()
    return jsonify({"success": True})
@admin.route('/admin/add_agency', methods=['GET', 'POST'])
@login_required
@super_admin_required
def add_agency():
    if request.method == 'POST':
        name = request.form.get('name')
        city = request.form.get('city')
        address = request.form.get('address')
        phone = request.form.get('phone')
        email = request.form.get('email')
        
        if not name or not city:
            flash('Le nom et la ville de l\'agence sont obligatoires.', 'danger')
            return redirect(url_for('admin.add_agency'))
            
        agency = Agency(name=name, city=city, address=address, phone=phone, email=email)
        db.session.add(agency)
        db.session.commit()
        
        log_audit("AGENCY_CREATED", "Agency", agency.id, f"Created new agency: {agency.name}")
        trigger_notification(
            "🏢 Nouvelle Agence Enregistrée",
            f"L'agence '{agency.name}' (Ville: {agency.city}) a été enregistrée sur la plateforme.",
            "success", category='agency_mgmt', role_target='super_admin'
        )
        
        flash('Agence ajoutée avec succès !', 'success')
        return redirect(url_for('admin.agencies'))
        
    return render_template('admin/add_agency.html')

@admin.route('/admin/agency/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@super_admin_required
def edit_agency(id):
    agency = Agency.query.filter_by(id=id, is_deleted=False).first_or_404()
    if request.method == 'POST':
        agency.name = request.form.get('name')
        agency.city = request.form.get('city')
        agency.address = request.form.get('address')
        agency.phone = request.form.get('phone')
        agency.email = request.form.get('email')
        
        db.session.commit()
        log_audit("AGENCY_EDITED", "Agency", agency.id, f"Updated details for agency: {agency.name}")
        trigger_notification(
            "✏️ Profil Agence Modifié",
            f"Le profil de l'agence '{agency.name}' a été mis à jour.",
            "info", category='agency_mgmt', role_target='super_admin'
        )
        flash('Agence modifiée avec succès !', 'success')
        return redirect(url_for('admin.agencies'))
        
    return render_template('admin/edit_agency.html', agency=agency)

@admin.route('/admin/agency/toggle_status/<int:id>', methods=['POST'])
@login_required
@super_admin_required
@csrf_protect
def toggle_agency_status(id):
    agency = Agency.query.filter_by(id=id, is_deleted=False).first_or_404()
    agency.is_suspended = not agency.is_suspended
    db.session.commit()
    
    status_str = "SUSPENDUE" if agency.is_suspended else "ACTIVÉE"
    alert_type = "danger" if agency.is_suspended else "success"
    log_audit("AGENCY_STATUS_TOGGLED", "Agency", agency.id, f"Toggled suspension status of {agency.name} to {agency.is_suspended}")
    trigger_notification(
        f"{'🔴' if agency.is_suspended else '🟢'} Agence {status_str}",
        f"L'agence '{agency.name}' a été {status_str.lower()} sur la plateforme.",
        alert_type, category='agency_mgmt', role_target='super_admin'
    )
    
    flash(f"L'agence a été {status_str.lower()} avec succès !", 'success')
    return redirect(url_for('admin.agencies'))

@admin.route('/admin/agency/delete/<int:id>', methods=['POST'])
@login_required
@super_admin_required
@csrf_protect
def delete_agency(id):
    agency = Agency.query.filter_by(id=id, is_deleted=False).first_or_404()
    
    # Dependency Check: Do not delete if active buses/routes exist
    active_buses = Bus.query.filter_by(agency_id=agency.id, is_deleted=False).count()
    active_routes = Route.query.filter_by(agency_id=agency.id, is_deleted=False).count()
    if active_buses > 0 or active_routes > 0:
        flash(f"Impossible de supprimer l'agence '{agency.name}' car elle contient {active_buses} bus et {active_routes} lignes actifs. Supprimez ou réassignez ces ressources d'abord.", 'danger')
        return redirect(url_for('admin.agencies'))
        
    agency.is_deleted = True
    agency.deleted_at = datetime.utcnow()
    db.session.commit()
    
    log_audit("AGENCY_DELETED", "Agency", agency.id, f"Soft-deleted agency: {agency.name}")
    trigger_notification(
        "🗑️ Agence Supprimée",
        f"L'agence '{agency.name}' a été supprimée (Soft Delete). Données conservées pour audit.",
        "warning", category='agency_mgmt', role_target='super_admin'
    )
    
    flash('Agence supprimée avec succès (Soft Delete) !', 'success')
    return redirect(url_for('admin.agencies'))

# === SUPER ADMIN: CRUD AGENCY ADMINS ===
@admin.route('/admin/admins')
@login_required
@super_admin_required
def admins():
    admins = User.query.filter_by(role='admin_agence', is_deleted=False).all()
    return render_template('admin/admins.html', admins=admins)

@admin.route('/admin/add_admin', methods=['GET', 'POST'])
@login_required
@admin_required
def add_admin():
    if request.method == 'POST':
        username = request.form.get('username')
        email = request.form.get('email')
        phone = request.form.get('phone')
        password = request.form.get('password')
        
        role = request.form.get('role', 'admin_agence')
        
        # Enforce agency logic based on creator's role
        if current_user.role == 'super_admin':
            agency_id = request.form.get('agency_id')
        else:
            agency_id = current_user.agency_id
            
        if not all([username, email, password, agency_id]):
            flash('Veuillez remplir tous les champs obligatoires.', 'danger')
            return redirect(url_for('admin.add_admin'))
            
        user = User.query.filter_by(username=username).first()
        if user:
            flash('Ce nom d\'utilisateur est déjà pris.', 'danger')
            return redirect(url_for('admin.add_admin'))
            
        existing_email = User.query.filter_by(email=email).first()
        if existing_email:
            flash('Cette adresse email est déjà enregistrée. Veuillez en utiliser une autre.', 'danger')
            return redirect(url_for('admin.add_admin'))
            
        from app.utils.validators import is_valid_password, is_valid_phone
        if phone and not is_valid_phone(phone):
            flash('Format de numéro de téléphone invalide.', 'danger')
            return redirect(url_for('admin.add_admin'))
            
        if not is_valid_password(password, username=username, email=email):
            flash('Le mot de passe doit contenir au moins 8 caractères, 1 minuscule, 1 chiffre et 1 caractère spécial.', 'danger')
            return redirect(url_for('admin.add_admin'))
            
        try:
            new_admin = User(
                username=username,
                email=email,
                phone=phone,
                role=role,
                agency_id=int(agency_id)
            )
            new_admin.set_password(password)
            db.session.add(new_admin)
            db.session.commit()
            
            log_audit("STAFF_CREATED", "User", new_admin.id, f"Created {role} user: {new_admin.username}")
            trigger_notification(
                "🔐 Nouveau Compte Admin Créé",
                f"Un compte '{role}' a été créé pour '{new_admin.username}' ({new_admin.email}) par {current_user.username}.",
                "warning", category='security', role_target='super_admin'
            )
            
            flash('Membre du personnel créé avec succès !', 'success')
            return redirect(url_for('admin.admins'))
        except Exception as e:
            db.session.rollback()
            import logging
            logging.error(f"Error creating admin: {e}")
            flash('Une erreur est survenue lors de la création du personnel.', 'danger')
            return redirect(url_for('admin.add_admin'))
        
    agencies = Agency.query.filter_by(is_deleted=False).all() if current_user.role == 'super_admin' else []
    return render_template('admin/add_admin.html', agencies=agencies)

@admin.route('/admin/admin/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@super_admin_required
def edit_admin(id):
    admin_user = User.query.filter(User.id == id, User.role != 'client', User.is_deleted == False).first_or_404()
    if request.method == 'POST':
        admin_user.username = request.form.get('username')
        
        new_email = request.form.get('email')
        if new_email and new_email != admin_user.email:
            existing = User.query.filter_by(email=new_email).first()
            if existing:
                flash(f"L'adresse email {new_email} est déjà utilisée.", 'danger')
                return redirect(url_for('admin.edit_admin', id=id))
            admin_user.email = new_email
            
        admin_user.phone = request.form.get('phone')
        admin_user.agency_id = int(request.form.get('agency_id'))
        
        password = request.form.get('password')
        if password:
            from app.utils.validators import is_valid_password
            if not is_valid_password(password, username=admin_user.username, email=admin_user.email):
                flash('Le mot de passe doit contenir au moins 8 caractères, 1 minuscule, 1 chiffre et 1 caractère spécial.', 'danger')
                return redirect(url_for('admin.edit_admin', id=id))
            admin_user.set_password(password)
            
        db.session.commit()
        log_audit("ADMIN_EDITED", "User", admin_user.id, f"Updated admin user: {admin_user.username}")
        flash('Administrateur modifié avec succès !', 'success')
        return redirect(url_for('admin.admins'))
        
    agencies = Agency.query.filter_by(is_deleted=False).all()
    return render_template('admin/edit_admin.html', admin=admin_user, agencies=agencies)

@admin.route('/admin/admin/toggle_status/<int:id>', methods=['POST'])
@login_required
@super_admin_required
@csrf_protect
def toggle_admin_status(id):
    admin_user = User.query.filter(User.id == id, User.role != 'client', User.is_deleted == False).first_or_404()
    admin_user.is_suspended = not admin_user.is_suspended
    db.session.commit()
    
    status_str = "SUSPENDU" if admin_user.is_suspended else "ACTIVÉ"
    log_audit("ADMIN_STATUS_TOGGLED", "User", admin_user.id, f"Toggled administrator account status to {admin_user.is_suspended}")
    
    flash(f"Compte administrateur {status_str.lower()} avec succès !", 'success')
    return redirect(url_for('admin.admins'))

@admin.route('/admin/admin/delete/<int:id>', methods=['POST'])
@login_required
@super_admin_required
@csrf_protect
def delete_admin(id):
    admin_user = User.query.filter(User.id == id, User.role != 'client', User.is_deleted == False).first_or_404()
    admin_user.is_deleted = True
    admin_user.deleted_at = datetime.utcnow()
    db.session.commit()
    
    log_audit("ADMIN_DELETED", "User", admin_user.id, f"Soft-deleted admin user: {admin_user.username}")
    flash('Compte administrateur supprimé avec succès !', 'success')
    return redirect(url_for('admin.admins'))

def _upsert_visitor_user(name, phone='', location='', city='', email='', ip_addr=None):
    """Upsert a site visitor/customer into the Flask User table (role='client')."""
    clean_name = (name or '').strip()
    clean_phone = (phone or '').strip()
    clean_loc = (location or city or '').strip()
    clean_city = (city or clean_loc or 'Yaoundé').strip()
    clean_email = (email or '').strip()

    if not clean_name and not clean_phone:
        return None

    user = None
    if clean_email:
        user = User.query.filter_by(email=clean_email, is_deleted=False).first()

    if not user and clean_phone:
        phone_digits = "".join(c for c in clean_phone if c.isdigit())
        user = User.query.filter_by(phone=clean_phone, is_deleted=False).first()
        if not user and len(phone_digits) >= 8:
            suffix = phone_digits[-8:]
            for cand in User.query.filter_by(role='client', is_deleted=False).all():
                c_digits = "".join(c for c in (cand.phone or '') if c.isdigit())
                if c_digits and c_digits.endswith(suffix):
                    user = cand
                    break

    if not user and clean_name:
        user = User.query.filter_by(role='client', real_name=clean_name, is_deleted=False).first()

    if user:
        if clean_name and (not user.real_name or clean_name != 'Visiteur Site 3M'):
            user.real_name = clean_name
            parts = clean_name.split(' ', 1)
            user.first_name = parts[0]
            user.last_name = parts[1] if len(parts) > 1 else (user.last_name or '')
        if clean_phone:
            user.phone = clean_phone
        if clean_loc:
            user.address = clean_loc
        if clean_city:
            user.city = clean_city
        if ip_addr:
            user.last_login_ip = ip_addr
    else:
        base_slug = "".join(c for c in (clean_name or 'visiteur').lower() if c.isalnum())[:12] or "visiteur"
        uname = f"{base_slug}_{random.randint(1000, 9999)}"
        while User.query.filter_by(username=uname).first():
            uname = f"{base_slug}_{random.randint(1000, 99999)}"

        uemail = clean_email if (clean_email and not User.query.filter_by(email=clean_email).first()) else f"{uname}@visiteur.3mservices.cm"
        parts = (clean_name or 'Visiteur VIP').split(' ', 1)
        user = User(
            username=uname,
            email=uemail,
            phone=clean_phone or '+237 690 00 00 00',
            real_name=clean_name or 'Visiteur VIP',
            first_name=parts[0],
            last_name=parts[1] if len(parts) > 1 else '',
            city=clean_city,
            address=clean_loc or clean_city,
            role='client',
            last_login_ip=ip_addr
        )
        user.set_password(clean_phone or '3MServices2026!')
        db.session.add(user)

    db.session.flush()
    return user


def _sync_visitor_to_db_json(name, phone, location, city='', email='', page='/', ip_addr=None):
    """Persist visitor entry into Express server/data/db.json (`visitors` and `customers`)."""
    db_path = current_app.config['EXPRESS_DB_JSON']
    try:
        exp_db = {}
        if os.path.exists(db_path):
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = json.load(f)

        visitors = exp_db.setdefault('visitors', [])
        customers = exp_db.setdefault('customers', [])
        now_iso = datetime.utcnow().isoformat() + 'Z'
        phone_digits = "".join(c for c in (phone or '') if c.isdigit())

        # Upsert visitor entry
        existing_v = next(
            (v for v in visitors if (phone_digits and "".join(c for c in (v.get('phone') or '') if c.isdigit()).endswith(phone_digits[-8:])) or (name and v.get('name', '').lower() == name.lower())),
            None
        )
        if existing_v:
            existing_v['name'] = name or existing_v.get('name')
            existing_v['phone'] = phone or existing_v.get('phone')
            existing_v['location'] = location or existing_v.get('location')
            existing_v['city'] = city or location or existing_v.get('city')
            existing_v['lastPage'] = page or existing_v.get('lastPage', '/')
            existing_v['visitCount'] = int(existing_v.get('visitCount', 1)) + 1
            existing_v['lastVisitedAt'] = now_iso
        else:
            visitors.insert(0, {
                'id': f"VIS-{random.randint(100000, 999999)}",
                'name': name,
                'phone': phone,
                'location': location or city or 'Yaoundé',
                'city': city or location or 'Yaoundé',
                'email': email or '',
                'lastPage': page or '/',
                'ip': ip_addr or '',
                'visitCount': 1,
                'createdAt': now_iso,
                'lastVisitedAt': now_iso
            })

        # Upsert customer summary entry
        existing_c = next(
            (c for c in customers if (phone_digits and "".join(c for c in (c.get('phone') or '') if c.isdigit()).endswith(phone_digits[-8:])) or (email and c.get('email', '').lower() == email.lower())),
            None
        )
        if existing_c:
            existing_c['name'] = name or existing_c.get('name')
            existing_c['phone'] = phone or existing_c.get('phone')
            existing_c['address'] = location or existing_c.get('address')
            existing_c['city'] = city or location or existing_c.get('city', 'Yaoundé')
        else:
            customers.insert(0, {
                'id': f"CUST-{random.randint(100000, 999999)}",
                'accountNumber': f"3M-CLI-{random.randint(1000, 9999)}",
                'name': name,
                'phone': phone,
                'email': email or '',
                'city': city or location or 'Yaoundé',
                'address': location or city or 'Yaoundé',
                'type': 'Visiteur Site VIP',
                'tier': 'Bronze VIP',
                'status': 'Actif VIP',
                'createdAt': now_iso
            })

        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        with atomic_write(db_path) as f:
            json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        current_app.logger.warning(f"Error syncing visitor to db.json: {e}")


def sync_visitors_and_customers_from_db_json():
    """Ensure visitors and customers recorded on the React portal appear in Flask User table."""
    db_path = current_app.config['EXPRESS_DB_JSON']
    if not os.path.exists(db_path):
        return
    try:
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = json.load(f)
        combined = (
            exp_db.get('visitorProfiles', [])
            + exp_db.get('visitors', [])
            + exp_db.get('customers', [])
        )
        for entry in combined:
            if not isinstance(entry, dict):
                continue
            v_name = (entry.get('name') or entry.get('clientName') or entry.get('fullName') or '').strip()
            v_phone = (entry.get('phone') or '').strip()
            v_loc = (entry.get('location') or entry.get('address') or entry.get('city') or '').strip()
            v_city = (entry.get('city') or v_loc or 'Yaoundé').strip()
            v_email = (entry.get('email') or '').strip()
            if v_name or v_phone or v_email:
                u = _upsert_visitor_user(v_name, v_phone, v_loc, v_city, v_email)
                raw_seen = entry.get('lastSeenAt') or entry.get('lastVisitedAt') or entry.get('updatedAt')
                if u and raw_seen:
                    try:
                        seen_dt = datetime.fromisoformat(str(raw_seen).replace('Z', '+00:00'))
                        if seen_dt.tzinfo is not None:
                            seen_dt = seen_dt.replace(tzinfo=None)
                        if not u.last_seen_at or seen_dt > u.last_seen_at:
                            u.last_seen_at = seen_dt
                    except Exception:
                        pass
        # _upsert_visitor_user flushes as it goes; commit whatever it wrote.
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.warning(f"Error syncing visitors from db.json: {e}")


def _load_live_site_visitors(limit=100):
    """Return recent live site visitors from Express db.json (visitorProfiles + visitors), newest first."""
    db_path = current_app.config.get('EXPRESS_DB_JSON', '')
    if not db_path or not os.path.exists(db_path):
        return []
    try:
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = json.load(f)
    except Exception:
        return []

    seen_keys = set()
    rows = []

    def _fmt_wat(iso_str):
        if not iso_str:
            return ''
        try:
            dt = datetime.fromisoformat(str(iso_str).replace('Z', '+00:00'))
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            dt_wat = dt + timedelta(hours=1)
            return dt_wat.strftime('%d/%m/%Y %H:%M')
        except Exception:
            return str(iso_str)[:16]

    for src, bucket in [('profile', exp_db.get('visitorProfiles', [])), ('checkin', exp_db.get('visitors', []))]:
        for entry in (bucket or []):
            if not isinstance(entry, dict):
                continue
            vid = str(entry.get('visitorId') or entry.get('id') or '').strip()
            email = (entry.get('email') or '').strip().lower()
            phone = (entry.get('phone') or '').strip()
            name = (entry.get('name') or entry.get('clientName') or entry.get('fullName') or '').strip()
            dedup_key = vid or email or phone or f"{src}:{len(rows)}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            raw_last = entry.get('lastSeenAt') or entry.get('lastVisitedAt') or entry.get('updatedAt') or entry.get('createdAt') or ''
            dev = entry.get('deviceMetadata') if isinstance(entry.get('deviceMetadata'), dict) else {}
            loc = (entry.get('location') or entry.get('city') or dev.get('timezone') or 'Cameroun').strip()
            rows.append({
                'id': vid or f"VIS-{len(rows)+1}",
                'name': name,
                'email': email,
                'phone': phone,
                'location': loc,
                'last_page': (entry.get('lastPage') or '/').strip() or '/',
                'visit_count': int(entry.get('visitCount') or 1),
                'state': entry.get('state') or ('identified_unverified' if (name or email or phone) else 'anonymous_visitor'),
                'language': (dev.get('language') or 'fr'),
                'last_seen_raw': str(raw_last),
                'last_seen_wat': _fmt_wat(raw_last),
                'has_email': bool(email and '@' in email and not email.endswith('@visitor.3mservices.local')),
            })

    rows.sort(key=lambda r: r.get('last_seen_raw') or '', reverse=True)
    return rows[:limit]


@admin.route('/api/visitor-checkin', methods=['POST', 'OPTIONS'])
def api_visitor_checkin():
    """Public CORS endpoint capturing client name, number, and location when visiting the site."""
    cors_headers = {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Headers': 'Content-Type, Authorization',
        'Access-Control-Allow-Methods': 'POST, OPTIONS'
    }
    if request.method == 'OPTIONS':
        return ('', 200, cors_headers)

    data = request.get_json(silent=True) or request.form or {}
    name = (data.get('name') or data.get('clientName') or '').strip()
    phone = (data.get('phone') or data.get('number') or '').strip()
    location = (data.get('location') or data.get('address') or data.get('city') or '').strip()
    city = (data.get('city') or location or 'Yaoundé').strip()
    email = (data.get('email') or '').strip()
    page = (data.get('page') or '/').strip()

    if not name or not phone or not location:
        return (jsonify({'error': 'Veuillez renseigner votre nom, numéro et localisation.'}), 400, cors_headers)

    user = _upsert_visitor_user(name, phone, location, city, email, ip_addr=request.remote_addr)
    db.session.commit()
    _sync_visitor_to_db_json(name, phone, location, city, email, page=page, ip_addr=request.remote_addr)

    log_audit("VISITOR_CHECKIN", "User", user.id if user else 0, f"Site visitor check-in: {name} | {phone} | {location}")
    trigger_notification(
        title=f"👋 Visiteur Client sur le Site : {name}",
        message=f"• Nom : {name}\n• Numéro : {phone}\n• Localisation : {location}\n• Page visitée : {page}",
        type="info",
        category="booking",
        role_target="super_admin"
    )

    resp_data = {
        'status': 'ok',
        'client': {
            'id': user.id if user else None,
            'name': user.real_name if user else name,
            'phone': user.phone if user else phone,
            'location': (user.address or user.city) if user else location
        }
    }
    return (jsonify(resp_data), 200, cors_headers)


# === COMMON ADMIN: VIEW USERS ===
@admin.route('/admin/users', methods=['GET', 'POST'])
@login_required
@admin_required
def users():
    if request.method == 'POST':
        v_name = (request.form.get('name') or '').strip()
        v_phone = (request.form.get('phone') or '').strip()
        v_location = (request.form.get('location') or '').strip()
        v_email = (request.form.get('email') or '').strip()
        if not v_name or not v_phone or not v_location:
            flash("Veuillez renseigner le nom, le numéro et la localisation du client.", "danger")
            return redirect(url_for('admin.users'))
        user = _upsert_visitor_user(v_name, v_phone, v_location, v_location, v_email, ip_addr=request.remote_addr)
        db.session.commit()
        _sync_visitor_to_db_json(v_name, v_phone, v_location, v_location, v_email, page='/admin/users', ip_addr=request.remote_addr)
        log_audit("VISITOR_ADDED", "User", user.id if user else 0, f"Admin added client/visitor: {v_name} ({v_phone}, {v_location})")
        flash(f"Client '{v_name}' enregistré avec succès ({v_location}).", "success")
        return redirect(url_for('admin.users'))

    sync_visitors_and_customers_from_db_json()
    if current_user.role == 'super_admin':
        users = User.query.filter_by(role='client', is_deleted=False).order_by(User.created_at.desc(), User.id.desc()).all()
    else:
        # Scoped view of users who booked with current admin's agency or visited recently
        trip_ids_query = db.session.query(Trip.id).join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False)
        users = User.query.join(Booking).filter(
            Booking.trip_id.in_(trip_ids_query),
            Booking.is_deleted == False,
            User.is_deleted == False,
            User.role == 'client'
        ).distinct().all()
    user_avatars, user_identities = _build_user_profile_meta(users)
    site_visitors = _load_live_site_visitors(limit=100)
    return render_template(
        'admin/users.html',
        users=users,
        user_avatars=user_avatars,
        user_identities=user_identities,
        site_visitors=site_visitors,
    )

@admin.route('/admin/user/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_user(id):
    user = User.query.filter_by(id=id, is_deleted=False).first_or_404()
    
    # Redirect if it's an admin/staff being edited through the user route
    if user.role != 'client':
        if current_user.role == 'super_admin':
            return redirect(url_for('admin.edit_admin', id=id))
        else:
            flash("Accès refusé.", "danger")
            return redirect(url_for('admin.users'))

    if request.method == 'POST':
        user.username = request.form.get('username')
        user.email = request.form.get('email')
        real_name_val = (request.form.get('real_name') or '').strip()
        if real_name_val:
            user.real_name = real_name_val
        city_val = (request.form.get('city') or '').strip()
        address_val = (request.form.get('address') or request.form.get('location') or '').strip()
        if city_val:
            user.city = city_val
        if address_val:
            user.address = address_val

        phone_val = request.form.get('phone')
        from app.utils.validators import is_valid_phone
        if phone_val and not is_valid_phone(phone_val):
            flash('Format de numéro de téléphone invalide.', 'danger')
            return redirect(url_for('admin.edit_user', id=id))
        user.phone = phone_val
        
        password = request.form.get('password')
        if password:
            from app.utils.validators import is_valid_password
            if not is_valid_password(password, username=user.username, email=user.email):
                flash('Le mot de passe doit contenir au moins 8 caractères, 1 minuscule, 1 chiffre et 1 caractère spécial.', 'danger')
                return redirect(url_for('admin.edit_user', id=id))
            user.set_password(password)

        # Client Promo VIP settings
        if 'promo_form_present' in request.form:
            user.is_promo_active = ('is_promo_active' in request.form)
            disc_val = request.form.get('promo_discount', type=int) or 0
            user.promo_discount = max(0, min(90, disc_val)) if user.is_promo_active else 0
            label_val = (request.form.get('promo_label') or '').strip()[:120]
            user.promo_label = (label_val or f"Promo VIP -{user.promo_discount}%") if user.is_promo_active else None
            exp_raw = (request.form.get('promo_expires_at') or '').strip()
            if user.is_promo_active and exp_raw:
                try:
                    user.promo_expires_at = datetime.strptime(exp_raw[:10], '%Y-%m-%d').replace(hour=23, minute=59, second=59)
                except ValueError:
                    user.promo_expires_at = None
            else:
                user.promo_expires_at = None
            _sync_client_promo_to_db_json(user)
            if user.is_promo_active:
                _notify_client_promo_in_chat(user)

        db.session.commit()
        log_audit("CLIENT_EDITED", "User", user.id, f"Edited client user details: {user.username}")
        flash('Compte client modifié avec succès !', 'success')
        return redirect(url_for('admin.users'))
        
    chat = None
    try:
        import json as _json
        db_path = current_app.config['EXPRESS_DB_JSON']
        if os.path.exists(db_path):
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chats = exp_db.get('chats', [])
            raw_id = user.username
            chat = next((c for c in chats if c.get('id') == raw_id or c.get('clientId') == raw_id or (user.phone and user.phone in (c.get('clientPhone') or '')) or (user.email and user.email == c.get('clientEmail'))), None)
    except Exception as e:
        logger.warning(f"Error loading client chat in edit_user: {e}")

    u_avatars, u_identities = _build_user_profile_meta([user])
    client_avatar = u_avatars.get(user.id) or (chat.get('clientAvatar') if chat else '')
    visitor_profile = u_identities.get(user.id)
    return render_template(
        'admin/edit_user.html',
        user=user,
        chat=chat,
        client_avatar=client_avatar,
        visitor_profile=visitor_profile,
        is_super_admin=(current_user.role == 'super_admin'),
    )


@admin.route('/admin/visitors/<visitor_id>/correct', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def admin_correct_visitor_attribute(visitor_id):
    field = (request.form.get('field') or '').strip()
    value = (request.form.get('value') or '').strip()
    verified = request.form.get('verified') == '1'
    redirect_user_id = request.form.get('user_id', type=int)

    allowed = {'fullName', 'phone', 'email', 'companyName', 'companyWebsite'}
    if field not in allowed or not value:
        flash("Champ ou valeur de correction invalide.", "danger")
        return redirect(url_for('admin.edit_user', id=redirect_user_id) if redirect_user_id else url_for('admin.users'))

    if field in {'email', 'phone'} and current_user.role != 'super_admin':
        flash("Seul le Super Administrateur peut modifier un email ou téléphone vérifié.", "danger")
        return redirect(url_for('admin.edit_user', id=redirect_user_id) if redirect_user_id else url_for('admin.users'))

    try:
        import json as _json
        db_path = current_app.config['EXPRESS_DB_JSON']
        if os.path.exists(db_path):
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            vprofiles = exp_db.get('visitorProfiles', [])
            vp = next((v for v in vprofiles if v.get('visitorId') == visitor_id or v.get('clientId') == visitor_id), None)
            if vp:
                now_iso = datetime.utcnow().isoformat() + 'Z'
                attrs = vp.setdefault('identityAttributes', {})
                old_val = (attrs.get(field) or {}).get('value', '')
                attrs[field] = {
                    'value': value,
                    'source': 'admin_manual',
                    'verificationStatus': 'verified' if verified else 'unverified',
                    'updatedAt': now_iso,
                }
                hist = vp.setdefault('profileHistory', [])
                hist.insert(0, {
                    'timestamp': now_iso,
                    'actor': f"admin:{current_user.username}",
                    'action': 'admin_correction',
                    'field': field,
                    'oldValue': old_val,
                    'newValue': value,
                    'source': 'admin_manual',
                    'verificationStatus': 'verified' if verified else 'unverified',
                })
                vp['profileHistory'] = hist[:60]
                vp['lastActivity'] = now_iso
                with atomic_write(db_path) as f:
                    _json.dump(exp_db, f, indent=2, ensure_ascii=False)
                log_audit("VISITOR_IDENTITY_CORRECTED", "VisitorProfile", redirect_user_id or 0,
                          f"Corrected {field} on {visitor_id} (verified={verified})")
                flash(f"Attribut '{field}' mis à jour avec journalisation d'audit.", "success")
            else:
                flash("Profil visiteur introuvable.", "warning")
    except Exception as e:
        current_app.logger.warning(f"admin_correct_visitor_attribute error: {e}")
        flash("Erreur lors de la mise à jour de l'attribut visiteur.", "danger")

    return redirect(url_for('admin.edit_user', id=redirect_user_id) if redirect_user_id else url_for('admin.users'))

@admin.route('/admin/user/toggle_status/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def toggle_user_status(id):
    user = User.query.filter_by(id=id, role='client', is_deleted=False).first_or_404()
    user.is_suspended = not user.is_suspended
    db.session.commit()
    
    status_str = "SUSPENDU" if user.is_suspended else "ACTIVÉ"
    log_audit("CLIENT_STATUS_TOGGLED", "User", user.id, f"Toggled client user suspension status to {user.is_suspended}")
    
    flash(f"Compte client {status_str.lower()} avec succès !", 'success')
    return redirect(url_for('admin.users'))

@admin.route('/admin/user/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_user(id):
    user = User.query.filter_by(id=id, role='client', is_deleted=False).first_or_404()
    
    # Capture PII for Super Admin Audit & Notification before wiping
    pii_details = (
        f"Nom: {user.first_name} {user.last_name} | "
        f"Tel: {user.phone} | Momo: {user.momo_number} | "
        f"Ville: {user.city} | Adresse: {user.address} | "
        f"Email: {user.email}"
    )

    # GDPR Anonymization to preserve booking statistics without storing PII
    user.is_deleted = True
    user.deleted_at = datetime.utcnow()
    user.username = f"anonyme_client_{user.id}"
    user.email = f"anonyme_{user.id}@3mservice.shop"
    user.phone = None
    user.real_name = None
    user.first_name = None
    user.last_name = None
    user.address = None
    user.city = None
    user.momo_number = None
    user.orange_number = None
    user.profile_picture = None
    
    if user.firebase_uid:
        import firebase_admin
        from firebase_admin import auth as firebase_auth
        try:
            firebase_auth.delete_user(user.firebase_uid)
        except Exception as e:
            import logging
            logging.error(f"Failed to delete user {user.firebase_uid} from Firebase: {e}")
        user.firebase_uid = None
    
    # Anonymize booking passenger names to strictly remove PII from the agency UI
    from app.models import Booking
    for booking in user.bookings:
        booking.passenger_name = f"Anonyme #{user.id}"
        
    db.session.commit()
    
    # Log audit with PII details
    log_audit("CLIENT_ANONYMIZED_GDPR", "User", user.id, f"Client supprimé. Infos originales: {pii_details}")
    
    # Notify super admin with the PII
    from app.routes.admin import trigger_notification
    trigger_notification(
        title="Client Supprimé (RGPD)",
        message=f"Le compte client #{user.id} a été supprimé. Données effacées: {pii_details}",
        type="warning",
        category="security",
        role_target="super_admin"
    )
    
    flash('Compte client supprimé et anonymisé (RGPD) avec succès !', 'success')
    return redirect(url_for('admin.users'))

# === AGENCY ADMIN: CRUD DRIVERS ===
@admin.route('/admin/drivers')
@login_required
@admin_required
def drivers():
    if current_user.role == 'super_admin':
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
    return render_template('admin/drivers.html', drivers=drivers)

def _resolve_agency_id(agency_id):
    """Agence choisie, sinon la seule agence existante (champ vide ne doit pas faire planter l'enregistrement)."""
    try:
        if agency_id:
            return int(agency_id)
    except (TypeError, ValueError):
        return None
    only = Agency.query.filter_by(is_deleted=False).all()
    return only[0].id if len(only) == 1 else None


def _driver_errors(name, phone, license_number, agency_id, driver_id=None):
    errors = []
    if not (name or '').strip():
        errors.append('Le nom du chauffeur est obligatoire.')
    if not (phone or '').strip():
        errors.append('Le téléphone du chauffeur est obligatoire.')
    license_number = (license_number or '').strip()
    if not license_number:
        errors.append('Le numéro de permis est obligatoire.')
    else:
        other = Driver.query.filter(Driver.license_number == license_number)
        if driver_id:
            other = other.filter(Driver.id != driver_id)
        if other.first():
            errors.append(f'Le permis « {license_number} » est déjà enregistré pour un autre chauffeur.')
    if not agency_id:
        errors.append('Choisissez une agence.')
    return errors


@admin.route('/admin/add_driver', methods=['GET', 'POST'])
@login_required
@admin_required
def add_driver():
    if request.method == 'POST':
        name = request.form.get('name')
        phone = request.form.get('phone')
        license_number = request.form.get('license_number')
        license_expiration_str = request.form.get('license_expiration')
        agency_id = request.form.get('agency_id') if current_user.role == 'super_admin' else current_user.agency_id
        
        license_expiration = None
        if license_expiration_str:
            try:
                license_expiration = datetime.strptime(license_expiration_str, '%Y-%m-%d').date()
            except ValueError:
                flash('Format de date invalide.', 'danger')
                return redirect(url_for('admin.add_driver'))
                
        from app.utils.validators import is_valid_phone
        name, phone, license_number = (name or '').strip(), (phone or '').strip(), (license_number or '').strip()
        if phone and not is_valid_phone(phone):
            flash('Format de numéro de téléphone invalide.', 'danger')
            return redirect(url_for('admin.add_driver'))

        agency_id = _resolve_agency_id(agency_id)
        errors = _driver_errors(name, phone, license_number, agency_id)
        if errors:
            for err in errors:
                flash(err, 'danger')
            return redirect(url_for('admin.add_driver'))

        driver = Driver(
            name=name,
            phone=phone,
            license_number=license_number,
            license_expiration=license_expiration,
            agency_id=agency_id,
            rating=request.form.get('rating', type=float) or 4.9
        )
        db.session.add(driver)
        db.session.commit()
        log_audit("DRIVER_CREATED", "Driver", driver.id, f"Added driver {name}")
        flash('Chauffeur ajouté avec succès!', 'success')
        return redirect(url_for('admin.drivers'))
        
    agencies = Agency.query.filter_by(is_deleted=False).all() if current_user.role == 'super_admin' else []
    return render_template('admin/add_driver.html', agencies=agencies)

@admin.route('/admin/edit_driver/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_driver(id):
    driver = Driver.query.get_or_404(id)
    if current_user.role != 'super_admin' and driver.agency_id != current_user.agency_id:
        flash('Accès refusé.', 'danger')
        return redirect(url_for('admin.drivers'))
        
    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        phone = (request.form.get('phone') or '').strip()
        license_number = (request.form.get('license_number') or '').strip()
        errors = _driver_errors(name, phone, license_number, driver.agency_id, driver_id=driver.id)
        if errors:
            for err in errors:
                flash(err, 'danger')
            return redirect(url_for('admin.edit_driver', id=driver.id))
        driver.name = name
        driver.phone = phone
        driver.license_number = license_number
        driver.status = request.form.get('status', 'available')
        rating_input = request.form.get('rating', type=float)
        if rating_input is not None:
            driver.rating = rating_input
        license_expiration_str = request.form.get('license_expiration')
        
        if current_user.role == 'super_admin':
            driver.agency_id = request.form.get('agency_id', type=int) or driver.agency_id
            
        if license_expiration_str:
            try:
                driver.license_expiration = datetime.strptime(license_expiration_str, '%Y-%m-%d').date()
            except ValueError:
                pass
                
        db.session.commit()
        log_audit("DRIVER_UPDATED", "Driver", driver.id, f"Updated driver {driver.name}")
        flash('Chauffeur mis à jour!', 'success')
        return redirect(url_for('admin.drivers'))
        
    agencies = Agency.query.filter_by(is_deleted=False).all() if current_user.role == 'super_admin' else []
    return render_template('admin/edit_driver.html', driver=driver, agencies=agencies)

@admin.route('/admin/delete_driver/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_driver(id):
    driver = Driver.query.get_or_404(id)
    if current_user.role != 'super_admin' and driver.agency_id != current_user.agency_id:
        flash('Accès refusé.', 'danger')
        return redirect(url_for('admin.drivers'))
        
    driver.is_deleted = True
    driver.deleted_at = datetime.utcnow()
    db.session.commit()
    log_audit("DRIVER_DELETED", "Driver", driver.id, f"Soft deleted driver {driver.name}")
    flash('Chauffeur supprimé de la base.', 'success')
    return redirect(url_for('admin.drivers'))

# === AGENCY ADMIN: CRUD BUSES ===
ALLOWED_VEHICLE_PHOTO_EXTS = {'png', 'jpg', 'jpeg', 'webp', 'gif', 'avif'}
_BUS_PHOTO_SCHEMA_CHECKED = False


def _ensure_bus_photo_columns():
    """Ensure image_url and photos_json exist on the bus table without breaking existing SQLite DBs."""
    global _BUS_PHOTO_SCHEMA_CHECKED
    if _BUS_PHOTO_SCHEMA_CHECKED:
        return
    try:
        cols = {
            row[1] for row in db.session.execute(db.text("PRAGMA table_info(bus)")).fetchall()
        }
        changed = False
        if 'image_url' not in cols:
            db.session.execute(db.text("ALTER TABLE bus ADD COLUMN image_url VARCHAR(500)"))
            changed = True
        if 'photos_json' not in cols:
            db.session.execute(db.text("ALTER TABLE bus ADD COLUMN photos_json TEXT"))
            changed = True
        if changed:
            db.session.commit()
        _BUS_PHOTO_SCHEMA_CHECKED = True
    except Exception as _e:
        db.session.rollback()
        current_app.logger.warning(f"[_ensure_bus_photo_columns] {_e}")


def _vehicle_uploads_dir():
    project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    d = os.path.join(project_root, 'public', 'uploads', 'vehicles')
    os.makedirs(d, exist_ok=True)
    return d


def _save_vehicle_photo_file(file_storage, prefix='veh'):
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return None
    import uuid as _uuid
    from werkzeug.utils import secure_filename
    raw_name = secure_filename(file_storage.filename)
    if '.' not in raw_name:
        return None
    ext = raw_name.rsplit('.', 1)[1].lower()
    if ext not in ALLOWED_VEHICLE_PHOTO_EXTS:
        return None
    unique_name = f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S')}_{_uuid.uuid4().hex[:8]}.{ext}"
    dest = os.path.join(_vehicle_uploads_dir(), unique_name)
    file_storage.save(dest)
    return f"/uploads/vehicles/{unique_name}"


def _load_express_cars():
    try:
        import json as _json
        db_path = current_app.config.get('EXPRESS_DB_JSON')
        if db_path and os.path.exists(db_path):
            with open(db_path, 'r', encoding='utf-8') as f:
                return _json.load(f).get('cars', []) or []
    except Exception:
        pass
    return []


def _match_express_car(bus, exp_cars):
    target_id = f"bus-{bus.id}"
    target_plate = (bus.bus_number or '').strip().lower()
    target_model = (bus.model or '').strip().lower()
    for car in exp_cars:
        if str(car.get('id') or '').lower() == target_id:
            return car
    if target_plate:
        for car in exp_cars:
            if (car.get('plate') or '').strip().lower() == target_plate:
                return car
    if target_model:
        for car in exp_cars:
            c_name = (car.get('name') or '').lower()
            c_model = (car.get('model') or '').lower()
            if target_model in c_name or c_name in target_model or target_model in c_model:
                return car
    return None


def _get_bus_photos_info(bus, exp_cars=None):
    """Return (main_photo_url, gallery_urls_list) combining Bus DB columns and db.json fallback."""
    main_photo = (bus.image_url or '').strip()
    gallery = list(bus.photo_list)
    if not main_photo or not gallery:
        cars = exp_cars if exp_cars is not None else _load_express_cars()
        matched = _match_express_car(bus, cars)
        if matched:
            if not main_photo:
                main_photo = (matched.get('img') or matched.get('image') or '').strip()
            for u in (matched.get('photos') or []):
                if isinstance(u, str) and u.strip() and u.strip() not in gallery:
                    gallery.append(u.strip())
    if main_photo and main_photo not in gallery:
        gallery.insert(0, main_photo)
    return main_photo, gallery


def _sync_bus_to_express_db(bus):
    """Synchronize vehicle specs, promo fields, and photos into Express server/data/db.json."""
    try:
        import json as _json
        db_path = current_app.config.get('EXPRESS_DB_JSON')
        if not db_path or not os.path.exists(db_path):
            return
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = _json.load(f)
        cars = exp_db.setdefault('cars', [])
        matched = _match_express_car(bus, cars)

        main_photo = (bus.image_url or '').strip()
        gallery = list(bus.photo_list)
        if main_photo and main_photo not in gallery:
            gallery.insert(0, main_photo)

        display_name = f"{bus.brand or ''} {bus.model or ''}".strip() or bus.model or bus.bus_number
        price_val = bus.promo_price or bus.regular_price or 100000
        status_label = 'Disponible' if bus.status == 'active' else 'Maintenance'

        if matched is not None:
            matched['plate'] = bus.bus_number
            matched['brand'] = bus.brand or matched.get('brand') or 'Toyota'
            matched['mark'] = bus.brand or matched.get('mark') or 'Toyota'
            matched['model'] = bus.model or matched.get('model')
            matched['seats'] = f"{bus.capacity} places"
            matched['status'] = status_label
            matched['isPromo'] = bool(bus.is_promo)
            if bus.promo_price:
                matched['promoPrice'] = bus.promo_price
                matched['pricePerDay'] = bus.promo_price
                matched['price'] = f"{bus.promo_price:,}".replace(',', ' ') + " FCFA / jour"
            if bus.regular_price:
                matched['regularPrice'] = bus.regular_price
                if not bus.promo_price:
                    matched['pricePerDay'] = bus.regular_price
                    matched['price'] = f"{bus.regular_price:,}".replace(',', ' ') + " FCFA / jour"
            if bus.promo_badge:
                matched['promoBadge'] = bus.promo_badge
            if main_photo:
                matched['img'] = main_photo
                matched['image'] = main_photo
            if gallery:
                matched['photos'] = gallery
        else:
            fallback_img = main_photo or '/images/cars/toyota-landcruiser-v8-black.webp'
            cars.append({
                'id': f"bus-{bus.id}",
                'name': display_name,
                'model': bus.model or display_name,
                'brand': bus.brand or 'Toyota',
                'mark': bus.brand or 'Toyota',
                'category': 'SUV 4x4',
                'price': f"{price_val:,}".replace(',', ' ') + " FCFA / jour",
                'pricePerDay': price_val,
                'seats': f"{bus.capacity} places",
                'status': status_label,
                'plate': bus.bus_number,
                'img': fallback_img,
                'image': fallback_img,
                'photos': gallery or [fallback_img],
                'isPromo': bool(bus.is_promo),
                'promoPrice': bus.promo_price,
                'regularPrice': bus.regular_price,
                'promoBadge': bus.promo_badge or '',
                'description': f"{display_name} — {price_val:,}".replace(',', ' ') + " FCFA / jour.",
            })

        with atomic_write(db_path) as f:
            _json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as _e:
        current_app.logger.warning(f"Error syncing bus to db.json: {_e}")


@admin.route('/admin/buses')
@login_required
@admin_required
def buses():
    _ensure_bus_photo_columns()
    if current_user.role == 'super_admin':
        buses = Bus.query.filter_by(is_deleted=False).all()
    else:
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
    exp_cars = _load_express_cars()
    bus_photos = {}
    for b in buses:
        main_p, _gal = _get_bus_photos_info(b, exp_cars)
        bus_photos[b.id] = main_p
    return render_template('admin/buses.html', buses=buses, bus_photos=bus_photos)

@admin.route('/admin/add_bus', methods=['GET', 'POST'])
@login_required
@admin_required
def add_bus():
    _ensure_bus_photo_columns()
    if request.method == 'POST':
        bus_number = request.form.get('bus_number')
        brand = request.form.get('brand')
        model = request.form.get('model')
        capacity = request.form.get('capacity')
        driver_name = request.form.get('driver_name')
        last_maintenance_date_str = request.form.get('last_maintenance_date')
        maintenance_notes = request.form.get('maintenance_notes')
        agency_id = request.form.get('agency_id') if current_user.role == 'super_admin' else current_user.agency_id
        
        if not all([bus_number, model, capacity, agency_id]):
            flash('Veuillez remplir tous les champs.', 'danger')
            return redirect(url_for('admin.add_bus'))
        
        try:
            import json as _json
            capacity = int(capacity)
            last_maintenance_date = datetime.strptime(last_maintenance_date_str, '%Y-%m-%d') if last_maintenance_date_str else None
            division = request.form.get('division', 'LOCATION').strip()
            release_date = request.form.get('release_date', '').strip()

            # Handle vehicle photos upload
            main_photo_url = _save_vehicle_photo_file(request.files.get('vehicle_photo'), prefix='veh_main')
            gallery_urls = []
            if main_photo_url:
                gallery_urls.append(main_photo_url)
            for extra_file in request.files.getlist('vehicle_gallery_photos'):
                saved_url = _save_vehicle_photo_file(extra_file, prefix='veh_gal')
                if saved_url and saved_url not in gallery_urls:
                    gallery_urls.append(saved_url)
            if not main_photo_url and gallery_urls:
                main_photo_url = gallery_urls[0]

            bus = Bus(
                bus_number=bus_number, 
                brand=brand, 
                model=model, 
                capacity=capacity,
                driver_name=driver_name,
                last_maintenance_date=last_maintenance_date,
                maintenance_notes=maintenance_notes,
                agency_id=int(agency_id),
                division=division,
                release_date=release_date,
                image_url=main_photo_url,
                photos_json=_json.dumps(gallery_urls) if gallery_urls else None,
                is_promo=('is_promo' in request.form),
                promo_price=request.form.get('promo_price', type=int),
                regular_price=request.form.get('regular_price', type=int),
                promo_badge=request.form.get('promo_badge', '').strip()
            )
            db.session.add(bus)
            db.session.flush() # Populate bus ID to link the driver
            if driver_name:
                driver = Driver.query.filter_by(name=driver_name, agency_id=bus.agency_id, is_deleted=False).first()
                if driver:
                    driver.current_bus_id = bus.id
            db.session.commit()

            _sync_bus_to_express_db(bus)
            log_audit("BUS_CREATED", "Bus", bus.id, f"Registered VIP vehicle: {bus.bus_number} under agency {bus.agency_id}")
            
            flash(f"Véhicule VIP {bus.brand or ''} {bus.model} ({bus.bus_number}) ajouté avec succès à la flotte 3M !", 'success')
            return redirect(url_for('admin.buses'))
        except ValueError:
            flash('Valeur de capacité invalide.', 'danger')
            return redirect(url_for('admin.add_bus'))
            
    if current_user.role == 'super_admin':
        drivers = Driver.query.filter_by(is_deleted=False).all()
        agencies = Agency.query.filter_by(is_deleted=False).all()
    else:
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        agencies = []
    return render_template('admin/add_bus.html', agencies=agencies, drivers=drivers)

@admin.route('/admin/bus/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_bus(id):
    _ensure_bus_photo_columns()
    bus = Bus.query.filter_by(id=id, is_deleted=False).first_or_404()
    
    # Scope check
    if current_user.role != 'super_admin' and bus.agency_id != current_user.agency_id:
        flash("Vous n'avez pas la permission de modifier ce bus.", 'danger')
        return redirect(url_for('admin.buses'))
        
    if request.method == 'POST':
        import json as _json
        bus.bus_number = request.form.get('bus_number')
        bus.brand = request.form.get('brand')
        bus.model = request.form.get('model')
        bus.capacity = int(request.form.get('capacity'))
        bus.division = request.form.get('division', 'LOCATION').strip()
        bus.release_date = request.form.get('release_date', '').strip()
        old_driver_name = bus.driver_name
        bus.driver_name = request.form.get('driver_name')
        bus.maintenance_notes = request.form.get('maintenance_notes')
        
        last_maintenance_date_str = request.form.get('last_maintenance_date')
        if last_maintenance_date_str:
            bus.last_maintenance_date = datetime.strptime(last_maintenance_date_str, '%Y-%m-%d')
        else:
            bus.last_maintenance_date = None
            
        if current_user.role == 'super_admin':
            bus.agency_id = int(request.form.get('agency_id'))
            
        # Promo fields
        bus.is_promo = ('is_promo' in request.form) or (request.form.get('is_promo') in ['1', 'true', 'on'])
        promo_price_val = request.form.get('promo_price', type=int)
        if promo_price_val:
            bus.promo_price = promo_price_val
        regular_price_val = request.form.get('regular_price', type=int)
        if regular_price_val:
            bus.regular_price = regular_price_val
        promo_badge_val = request.form.get('promo_badge', '').strip()
        if promo_badge_val:
            bus.promo_badge = promo_badge_val

        # Vehicle photo updates (add / replace / remove)
        current_main, current_gallery = _get_bus_photos_info(bus)
        removed_set = set(request.form.getlist('remove_photos'))
        updated_gallery = [u for u in current_gallery if u not in removed_set]

        if request.form.get('clear_main_photo') == '1' and current_main in updated_gallery:
            updated_gallery = [u for u in updated_gallery if u != current_main]
            current_main = ''
        elif current_main in removed_set:
            current_main = ''

        new_main_url = _save_vehicle_photo_file(request.files.get('vehicle_photo'), prefix='veh_main')
        if new_main_url:
            current_main = new_main_url
            updated_gallery = [new_main_url] + [u for u in updated_gallery if u != new_main_url]

        new_gallery_added = False
        for extra_file in request.files.getlist('vehicle_gallery_photos'):
            saved_url = _save_vehicle_photo_file(extra_file, prefix='veh_gal')
            if saved_url and saved_url not in updated_gallery:
                updated_gallery.append(saved_url)
                new_gallery_added = True

        set_main = (request.form.get('set_main_photo') or '').strip()
        if set_main and set_main in updated_gallery and not new_main_url:
            current_main = set_main
            updated_gallery = [set_main] + [u for u in updated_gallery if u != set_main]

        if not current_main and updated_gallery:
            current_main = updated_gallery[0]

        if new_main_url or removed_set or new_gallery_added or set_main or request.form.get('clear_main_photo') == '1':
            bus.image_url = current_main or None
            bus.photos_json = _json.dumps(updated_gallery) if updated_gallery else None

        # Sync Driver's current_bus_id
        if old_driver_name != bus.driver_name:
            if old_driver_name:
                old_driver = Driver.query.filter_by(name=old_driver_name, agency_id=bus.agency_id, is_deleted=False).first()
                if old_driver and old_driver.current_bus_id == bus.id:
                    old_driver.current_bus_id = None
            if bus.driver_name:
                new_driver = Driver.query.filter_by(name=bus.driver_name, agency_id=bus.agency_id, is_deleted=False).first()
                if new_driver:
                    new_driver.current_bus_id = bus.id

        db.session.commit()

        _sync_bus_to_express_db(bus)
        log_audit("BUS_EDITED", "Bus", bus.id, f"Modified VIP vehicle specs: {bus.bus_number}")
        flash(f"Véhicule VIP {bus.brand or ''} {bus.model} ({bus.bus_number}) modifié avec succès !", 'success')
        return redirect(url_for('admin.buses'))
        
    if current_user.role == 'super_admin':
        drivers = Driver.query.filter_by(is_deleted=False).all()
        agencies = Agency.query.filter_by(is_deleted=False).all()
    else:
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        agencies = []
    current_photo, current_gallery = _get_bus_photos_info(bus)
    return render_template(
        'admin/edit_bus.html',
        bus=bus,
        agencies=agencies,
        drivers=drivers,
        current_photo=current_photo,
        current_gallery=current_gallery,
    )

@admin.route('/admin/bus/toggle_maintenance/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def toggle_bus_maintenance(id):
    bus = Bus.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and bus.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.buses'))
        
    bus.status = 'maintenance' if bus.status == 'active' else 'active'
    db.session.commit()
    
    log_audit("BUS_MAINTENANCE_TOGGLED", "Bus", bus.id, f"Toggled maintenance status of bus {bus.bus_number} to {bus.status}")
    flash(f"Le bus {bus.bus_number} est désormais en status '{bus.status}'.", 'success')
    return redirect(url_for('admin.buses'))

@admin.route('/admin/bus/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_bus(id):
    bus = Bus.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and bus.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.buses'))
        
    # Dependency Check: Cannot delete if assigned to future departures
    active_trips = Trip.query.filter(Trip.bus_id == bus.id, Trip.departure_time >= datetime.utcnow(), Trip.is_deleted == False).count()
    if active_trips > 0:
        flash(f"Impossible de supprimer ce bus car {active_trips} voyages futurs y sont affectés. Veuillez réassigner ces voyages.", 'danger')
        return redirect(url_for('admin.buses'))
        
    bus.is_deleted = True
    bus.deleted_at = datetime.utcnow()
    db.session.commit()
    
    log_audit("BUS_DELETED", "Bus", bus.id, f"Soft-deleted bus: {bus.bus_number}")
    flash('Bus supprimé de la flotte avec succès (Soft Delete) !', 'success')
    return redirect(url_for('admin.buses'))

# === AGENCY ADMIN: CRUD ROUTES (LIGNES) ===
@admin.route('/admin/routes')
@login_required
@admin_required
def routes():
    filter_val = request.args.get('filter', 'all')
    if current_user.role == 'super_admin':
        query = Route.query.filter_by(is_deleted=False)
    else:
        query = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False)

    if filter_val in ['day', 'week', 'month']:
        today = date.today()
        if filter_val == 'day':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'week':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today + timedelta(days=6), datetime.max.time())
        elif filter_val == 'month':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today + timedelta(days=29), datetime.max.time())
            
        query = query.join(Trip).filter(
            Trip.departure_time.between(start_dt, end_dt),
            Trip.is_deleted == False
        ).distinct()

    routes = query.all()
    return render_template('admin/routes.html', routes=routes, current_filter=filter_val)

@admin.route('/admin/add_route', methods=['GET', 'POST'])
@login_required
@admin_required
def add_route():
    if request.method == 'POST':
        origin = request.form.get('origin')
        destination = request.form.get('destination')
        distance = request.form.get('distance')
        duration = request.form.get('duration')
        base_price_raw = request.form.get('base_price')
        stops = request.form.get('stops')
        agency_id = request.form.get('agency_id') if current_user.role == 'super_admin' else current_user.agency_id
        
        if not all([origin, destination, agency_id]):
            flash('Veuillez remplir les champs obligatoires.', 'danger')
            return redirect(url_for('admin.add_route'))
        
        try:
            parsed_price = float(base_price_raw) if (base_price_raw and base_price_raw.strip() != "" and base_price_raw != "None") else None
            route = Route(
                origin=origin,
                destination=destination,
                distance=float(distance) if distance else None,
                duration=duration,
                base_price=parsed_price,
                stops=stops,
                agency_id=int(agency_id)
            )
            db.session.add(route)
            db.session.commit()
            
            log_audit("ROUTE_CREATED", "Route", route.id, f"Created route: {route.origin} -> {route.destination}")
            
            # NOTIFICATION: Notify Super Admin about new route; also notify agency admin if created by super admin
            price_str = f"{int(route.base_price)} FCFA" if route.base_price is not None else "tarif non défini"
            if current_user.is_agency_scoped:
                trigger_notification(
                    title="🚦 Nouvelle Ligne Créée",
                    message=f"L'agence {current_user.agency.name} a créé la ligne {route.origin} → {route.destination} ({price_str}).",
                    type="info", category='operations', role_target='super_admin'
                )
            else:
                trigger_notification(
                    title="🚦 Nouvelle Ligne Créée",
                    message=f"Nouvelle ligne planifiée : {route.origin} → {route.destination} ({price_str}).",
                    type="info", category='operations', role_target='super_admin'
                )
            
            flash('Ligne de transport ajoutée avec succès !', 'success')
            return redirect(url_for('admin.routes'))
        except ValueError:
            flash('Tarifs ou distances invalides.', 'danger')
            return redirect(url_for('admin.add_route'))
            
    agencies = Agency.query.filter_by(is_deleted=False).all() if current_user.role == 'super_admin' else []
    return render_template('admin/add_route.html', agencies=agencies)

@admin.route('/admin/route/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_route(id):
    route = Route.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.routes'))
        
    if request.method == 'POST':
        origin = request.form.get('origin')
        destination = request.form.get('destination')
        distance = request.form.get('distance')
        duration = request.form.get('duration')
        base_price_raw = request.form.get('base_price')
        stops = request.form.get('stops')
        
        if not all([origin, destination]):
            flash('Veuillez remplir les champs obligatoires.', 'danger')
            return redirect(url_for('admin.edit_route', id=id))
            
        try:
            route.origin = origin
            route.destination = destination
            route.distance = float(distance) if distance else None
            route.duration = duration
            route.base_price = float(base_price_raw) if (base_price_raw and base_price_raw.strip() != "" and base_price_raw != "None") else None
            route.stops = stops
            if current_user.role == 'super_admin':
                route.agency_id = int(request.form.get('agency_id'))
                
            db.session.commit()
            log_audit("ROUTE_EDITED", "Route", route.id, f"Modified route variables: {route.origin} - {route.destination}")
            flash('Ligne de transport modifiée avec succès !', 'success')
            return redirect(url_for('admin.routes'))
        except ValueError:
            flash('Tarifs ou distances invalides.', 'danger')
            return redirect(url_for('admin.edit_route', id=id))
        
    agencies = Agency.query.filter_by(is_deleted=False).all() if current_user.role == 'super_admin' else []
    return render_template('admin/edit_route.html', route=route, agencies=agencies)

@admin.route('/admin/route/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_route(id):
    route = Route.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.routes'))
        
    # Dependency Check: Verify if active scheduled trips exist
    active_trips = Trip.query.filter(Trip.route_id == route.id, Trip.departure_time >= datetime.utcnow(), Trip.is_deleted == False).count()
    if active_trips > 0:
        flash(f"Impossible de supprimer cette ligne car {active_trips} voyages y sont programmés. Supprimez ou réassignez ces voyages d'abord.", 'danger')
        return redirect(url_for('admin.routes'))
        
    route.is_deleted = True
    route.deleted_at = datetime.utcnow()
    db.session.commit()
    
    log_audit("ROUTE_DELETED", "Route", route.id, f"Soft-deleted route: {route.origin} -> {route.destination}")
    flash('Ligne de transport supprimée avec succès !', 'success')
    return redirect(url_for('admin.routes'))

# === AGENCY ADMIN: CRUD TRIPS (TRAJETS) ===
def check_due_vehicle_restitutions():
    """
    Vérifie les sorties de véhicules arrivées à terme ou dont la restitution est imminente.
    Envoie une notification officielle à l'administration contenant :
    - Nom du client VIP
    - Véhicule (Marque, Modèle, Immat)
    - Date de Restitution
    """
    try:
        now = datetime.now()
        # Trips reaching return date (due now or within next 2 hours)
        trips_due = Trip.query.filter(
            Trip.arrival_time <= now + timedelta(hours=2),
            Trip.status.in_(['scheduled', 'departed', 'boarding']),
            Trip.is_deleted == False
        ).all()

        for t in trips_due:
            ref_tag = f"[TRIP_RESTITUTION:{t.id}]"
            existing = SystemNotification.query.filter(
                SystemNotification.message.like(f"%{ref_tag}%")
            ).first()

            if not existing:
                # Find client name & phone
                booking = t.bookings.filter_by(is_deleted=False).first()
                client_name = "Client VIP 3M"
                client_phone = ""
                if booking:
                    client_name = booking.passenger_name or (booking.user.real_name if (booking.user and booking.user.real_name) else (booking.user.username if booking.user else "Client VIP 3M"))
                    if booking.user and booking.user.phone:
                        client_phone = booking.user.phone
                    elif booking.special_instructions:
                        client_phone = booking.special_instructions
                elif t.bus and t.bus.driver_name:
                    client_name = f"Mission Chauffeur {t.bus.driver_name}"

                car_name = f"{t.bus.brand} {t.bus.model}" if t.bus else "Véhicule VIP"
                car_plate = f"({t.bus.bus_number})" if (t.bus and t.bus.bus_number) else ""
                car_desc = f"{car_name} {car_plate}".strip()
                restitution_date = t.arrival_time.strftime("%d/%m/%Y à %H:%M")

                title = f"🔔 Restitution Véhicule VIP : {car_desc} — {client_name}"
                message = (
                    f"Alerte Restitution Véhicule VIP 3M SERVICES :\n"
                    f"• Client VIP : {client_name}" + (f" ({client_phone})" if client_phone else "") + "\n"
                    f"• Véhicule : {car_desc}\n"
                    f"• Date & Heure de Restitution : {restitution_date}\n"
                    f"• Mission / Destination : {t.route.origin if t.route else 'Yaoundé'} → {t.route.destination if t.route else 'Parc VIP'}\n"
                    f"Le véhicule est attendu au parc VIP. Veuillez effectuer l'état des lieux de retour. {ref_tag}"
                )

                trigger_notification(
                    title=title,
                    message=message,
                    type="warning",
                    category="operations",
                    role_target="super_admin"
                )
    except Exception as e:
        current_app.logger.warning(f"Error in check_due_vehicle_restitutions: {e}")

# ==============================================================================
# LOCATIONS D'APPARTEMENTS MEUBLÉS VIP 3M SERVICES (TSINGA & YAOUNDÉ)
# ==============================================================================

DEFAULT_EQUIPMENT_OPTIONS = [
    "Climatisation intégrale",
    "WiFi Fibre Optique illimité",
    "Smart TV 55 pouces HD (Netflix / Canal+)",
    "Cuisine américaine tout équipée",
    "Literie King Size Grand Confort",
    "Salle de bain design à l'italienne",
    "Balcon privé avec vue dégagée",
    "Forage d'eau & suppresseur automatique",
    "Machine à laver & espace buanderie",
    "Micro-ondes & réfrigérateur combiné",
    "Chauffe-eau électrique permanent"
]

DEFAULT_VIP_SERVICES_OPTIONS = [
    "Groupe électrogène automatique 24/7 (Zéro coupure)",
    "Gardiennage & vigiles 24/7 (Caméras de surveillance)",
    "Ménage régulier & conciergerie hôtelière 3M",
    "Parking privé sécurisé et fermé",
    "Chauffeur privé VIP dédié (sur demande)",
    "Navette accueil aéroport Nsimalen",
    "Assistance & conciergerie privée 24/7"
]

DEFAULT_APARTMENT_GALLERY = [
    {"url": "/Asset/appartements/appartement-meuble-suite-parentale.webp", "label": "Suite Parentale Prestige"},
    {"url": "/Asset/appartements/appartement-meuble-chambre-bleue.webp", "label": "Chambre Cosy Contemporaine"},
    {"url": "/Asset/appartements/appartement-meuble-chambre-confort.webp", "label": "Chambre Grand Standing"},
    {"url": "/Asset/appartements/appartement-meuble-salon-standing.webp", "label": "Grand Salon avec Balcon"},
    {"url": "/Asset/appartements/appartement-meuble-cuisine-equipee.webp", "label": "Cuisine Américaine Laquée"}
]

def sync_apartment_to_express_db(apt_dict, action='upsert'):
    """Synchronize apartment records into server/data/db.json for real-time frontend parity."""
    try:
        db_path = current_app.config['EXPRESS_DB_JSON']
        if not os.path.exists(db_path):
            return
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = json.load(f)
        apts = exp_db.setdefault('apartments', [])
        idx = next((i for i, a in enumerate(apts) if a.get('id') == apt_dict.get('id')), -1)
        if action == 'delete':
            if idx >= 0:
                apts.pop(idx)
        else:
            if idx >= 0:
                apts[idx].update(apt_dict)
            else:
                apts.insert(0, apt_dict)
        with atomic_write(db_path) as f:
            json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Error syncing apartment to express db.json: {e}")

def sync_booking_to_express_db(booking_dict):
    """Synchronize counter VIP booking into server/data/db.json."""
    try:
        db_path = current_app.config['EXPRESS_DB_JSON']
        if not os.path.exists(db_path):
            return
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = json.load(f)
        bookings = exp_db.setdefault('bookings', [])
        idx = next((i for i, b in enumerate(bookings) if b.get('id') == booking_dict.get('id')), -1)
        if idx >= 0:
            bookings[idx].update(booking_dict)
        else:
            bookings.insert(0, booking_dict)
        with atomic_write(db_path) as f:
            json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Error syncing booking to express db.json: {e}")

@admin.route('/admin/apartments')
@admin.route('/admin/locations')
@login_required
@admin_required
def apartments():
    """Locations d'Appartements Meublés VIP 3M SERVICES - Overview and Management"""
    q = request.args.get('q', '').strip().lower()
    status_filter = request.args.get('status', '').strip()
    
    query = Apartment.query.filter_by(is_deleted=False)
    all_apts = query.order_by(Apartment.id.asc()).all()
    
    filtered_apts = all_apts
    if q:
        filtered_apts = [a for a in filtered_apts if q in (a.title or '').lower() or q in (a.location or '').lower() or q in (a.type or '').lower()]
    if status_filter:
        filtered_apts = [a for a in filtered_apts if (a.status or '').lower() == status_filter.lower()]
        
    total_count = len(all_apts)
    available_count = sum(1 for a in all_apts if a.status == 'Disponible')
    occupied_count = sum(1 for a in all_apts if a.status in ['Occupé', 'Réservé'])
    maintenance_count = sum(1 for a in all_apts if a.status == 'Maintenance')
    
    return render_template(
        'admin/apartments.html',
        apartments=filtered_apts,
        total_count=total_count,
        available_count=available_count,
        occupied_count=occupied_count,
        maintenance_count=maintenance_count,
        current_status=status_filter,
        current_q=request.args.get('q', '')
    )

@admin.route('/admin/apartments/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_apartment():
    """Create a new furnished property using the 6-step Property Listing & Management Form."""
    from app.routes.properties import save_property_from_request, render_property_form
    if request.method == 'POST':
        apt, errs = save_property_from_request(apt=None)
        for err in errs:
            flash(err, 'warning')
        if apt:
            flash(f"Bien meublé « {apt.title} » ({apt.reference}) enregistré avec succès ({apt.photos_count} photo(s)) !", 'success')
            return redirect(url_for('admin.apartments'))
    return render_property_form(apt=None)

@admin.route('/admin/apartments/edit/<id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_apartment(id):
    """Edit an existing furnished property using the 6-step Property Listing & Management Form."""
    from app.routes.properties import save_property_from_request, render_property_form
    apt = Apartment.query.filter_by(id=id, is_deleted=False).first_or_404()
    if request.method == 'POST':
        apt, errs = save_property_from_request(apt=apt)
        for err in errs:
            flash(err, 'warning')
        flash(f"Bien meublé « {apt.title} » mis à jour et synchronisé avec le site client !", 'success')
        return redirect(url_for('admin.apartments'))
    return render_property_form(apt=apt)

@admin.route('/admin/apartments/delete/<id>', methods=['POST'])
@login_required
@admin_required
def delete_apartment(id):
    """Soft delete a property and synchronize published list with db.json"""
    from app.routes.properties import sync_published_properties_to_express
    apt = Apartment.query.filter_by(id=id, is_deleted=False).first_or_404()
    apt.is_deleted = True
    db.session.commit()
    sync_published_properties_to_express()
    log_audit("APARTMENT_DELETED", "Apartment", 0, f"Deleted property {apt.id}: {apt.title}")
    flash(f"Bien meublé « {apt.title} » supprimé avec succès.", 'warning')
    return redirect(url_for('admin.apartments'))

@admin.route('/admin/apartments/toggle_status/<id>', methods=['POST'])
@login_required
@admin_required
def toggle_apartment_status(id):
    """Quickly toggle property status and synchronize published listings"""
    from app.routes.properties import sync_published_properties_to_express
    apt = Apartment.query.filter_by(id=id, is_deleted=False).first_or_404()
    new_status = request.form.get('status', '').strip()
    if new_status in ['Disponible', 'Réservé', 'Occupé', 'En maintenance', 'Maintenance', 'Non publié']:
        apt.status = new_status
        if new_status == 'Non publié':
            apt.is_published = False
        db.session.commit()
        sync_published_properties_to_express()
        flash(f"Statut du bien « {apt.title} » changé à : {new_status}", 'success')
    return redirect(url_for('admin.apartments'))

@admin.route('/admin/trips')
@login_required
@admin_required
def trips():
    check_due_vehicle_restitutions()
    if current_user.role == 'super_admin':
        trips = Trip.query.filter_by(is_deleted=False).order_by(Trip.departure_time.desc()).all()
        routes = Route.query.filter_by(is_deleted=False).all()
        buses = Bus.query.filter_by(status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        trips = Trip.query.join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False).order_by(Trip.departure_time.desc()).all()
        routes = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
    clients = User.query.filter_by(is_deleted=False).order_by(User.real_name, User.username).all()
    return render_template('admin/trips.html', trips=trips, routes=routes, buses=buses, drivers=drivers, clients=clients, now=datetime.now())

@admin.route('/admin/add_trip', methods=['GET', 'POST'])
@login_required
@admin_required
def add_trip():
    check_due_vehicle_restitutions()
    if request.method == 'POST':
        route_id = request.form.get('route_id')
        bus_id = request.form.get('bus_id')
        departure_time = request.form.get('departure_time')
        arrival_time = request.form.get('arrival_time')
        price = request.form.get('price')
        redirect_to = (request.form.get('redirect_to') or 'trips').strip()

        if not all([route_id, bus_id, departure_time, arrival_time, price]):
            flash('Veuillez remplir tous les champs obligatoires.', 'danger')
            return redirect(url_for('admin.add_trip'))

        try:
            dep_time = datetime.strptime(departure_time, '%Y-%m-%dT%H:%M')
            arr_time = datetime.strptime(arrival_time, '%Y-%m-%dT%H:%M')

            if arr_time <= dep_time:
                flash('La date et heure de restitution (arrivée) doit être postérieure à la date de sortie (départ).', 'danger')
                return redirect(url_for('admin.add_trip'))

            # Form fields
            booking_cutoff = request.form.get('booking_cutoff_minutes', 30, type=int)
            capacity_val = request.form.get('capacity', 0, type=int)
            driver_id_val = request.form.get('driver_id', type=int)

            # Enforce strict same-day / overlapping conflict check for both vehicle and driver
            from app.routes.missions import check_vehicle_availability, check_driver_availability
            veh_ok, veh_err = check_vehicle_availability(int(bus_id), dep_time, arr_time)
            if not veh_ok:
                flash(veh_err, 'danger')
                return redirect(url_for('admin.add_trip'))
            if driver_id_val:
                drv_ok, drv_err, drv_warn = check_driver_availability(driver_id_val, dep_time, arr_time)
                if not drv_ok:
                    flash(drv_err, 'danger')
                    return redirect(url_for('admin.add_trip'))
                if drv_warn:
                    flash(drv_warn, 'warning')

            client_user_id = request.form.get('client_user_id', type=int)
            client_name = (request.form.get('client_name') or '').strip()
            client_phone = (request.form.get('client_phone') or '').strip()
            client_email = (request.form.get('client_email') or '').strip()
            formula = (request.form.get('formula') or 'Chauffeur VIP Inclus').strip()
            payment_method = (request.form.get('payment_method') or 'momo').strip()
            payment_status = (request.form.get('payment_status') or ('pending' if payment_method == 'pending' else 'paid')).strip()
            notify_restitution = request.form.get('notify_restitution', 'on') == 'on'

            trip = Trip(
                route_id=int(route_id),
                bus_id=int(bus_id),
                driver_id=driver_id_val if driver_id_val else None,
                departure_time=dep_time,
                arrival_time=arr_time,
                price=float(price),
                booking_cutoff_minutes=booking_cutoff,
                capacity=capacity_val,
            )
            db.session.add(trip)
            db.session.flush()

            # Resolve or create client User
            client_user = User.query.get(client_user_id) if client_user_id else None
            if not client_user and client_phone:
                client_user = User.query.filter_by(phone=client_phone, is_deleted=False).first()
            if not client_user and client_email:
                client_user = User.query.filter_by(email=client_email, is_deleted=False).first()

            if not client_user and client_name:
                clean_slug = "".join(c for c in client_name.lower() if c.isalnum())[:12] or "client"
                gen_phone = client_phone or f"69{random.randint(1000000, 9999999)}"
                gen_email = client_email or f"{clean_slug}.{random.randint(100, 9999)}@3mservices.vip"
                name_parts = client_name.split(' ', 1)
                client_user = User(
                    username=f"{clean_slug}_{random.randint(100, 999)}",
                    email=gen_email,
                    phone=gen_phone,
                    first_name=name_parts[0],
                    last_name=name_parts[1] if len(name_parts) > 1 else '',
                    real_name=client_name,
                    role='client'
                )
                client_user.set_password(gen_phone)
                db.session.add(client_user)
                db.session.flush()

            if client_user and not client_name:
                client_name = client_user.real_name or client_user.username
            if client_user and not client_phone and client_user.phone:
                client_phone = client_user.phone

            target_user = client_user or User.query.filter_by(role='client', is_deleted=False).first() or current_user
            final_client = client_name or (target_user.real_name or target_user.username if target_user else "Client VIP 3M")

            b_code = f"3M-MIS-{datetime.utcnow().strftime('%y%m%d')}-{random.randint(100, 999)}"
            booking = Booking(
                user_id=target_user.id,
                trip_id=trip.id,
                seat_number="VIP-CAR",
                passenger_category=formula[:50],
                passenger_name=final_client,
                booking_code=b_code,
                price_paid=float(price),
                status="confirmed",
                payment_status=payment_status,
                payment_method=payment_method,
                booking_date=datetime.utcnow(),
                return_date=arr_time,
                num_persons=1,
                special_instructions=client_phone or ""
            )
            db.session.add(booking)
            trip.occupied_seats = 1
            db.session.commit()

            log_audit("TRIP_CREATED", "Trip", trip.id, f"Scheduled VIP sortie on route {trip.route_id} with bus {trip.bus_id} for {final_client}")

            bus_obj = Bus.query.get(trip.bus_id)
            car_label = f"{bus_obj.brand} {bus_obj.model} ({bus_obj.bus_number})" if bus_obj else "Véhicule VIP"

            route = Route.query.get(trip.route_id)
            if current_user.is_agency_scoped and route and trip.price != route.base_price:
                trigger_notification(
                    title="⚠️ Tarif Modifié sur Sortie VIP",
                    message=f"L'agence {current_user.agency.name} a planifié une sortie ({route.origin} → {route.destination}) au tarif de {trip.price:.0f} FCFA.",
                    type="warning", category='operations', role_target='super_admin'
                )

            if notify_restitution:
                trigger_notification(
                    title=f"🚗 Sortie VIP Planifiée : {car_label}",
                    message=f"Nouvelle sortie programmée pour {final_client}.\n• Sortie : {dep_time.strftime('%d/%m/%Y %H:%M')}\n• Restitution attendue : {arr_time.strftime('%d/%m/%Y %H:%M')}\nNotification Restitution Automatique Active : l'administrateur sera alerté automatiquement au retour du véhicule.",
                    type="info", category='operations', role_target='super_admin'
                )
                check_due_vehicle_restitutions()

            flash(f'Mission / Sortie du véhicule {car_label} planifiée avec succès pour {final_client} ! Restitution prévue le {arr_time.strftime("%d/%m/%Y à %H:%M")}.', 'success')
            if redirect_to == 'bookings':
                return redirect(url_for('admin.bookings'))
            return redirect(url_for('admin.trips'))
        except ValueError:
            flash('Valeurs de saisie ou formats de date incorrects.', 'danger')
            return redirect(url_for('admin.add_trip'))
            
    if current_user.role == 'super_admin':
        routes = Route.query.filter_by(is_deleted=False).all()
        buses = Bus.query.filter_by(status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        routes = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        
    clients = User.query.filter_by(is_deleted=False).order_by(User.real_name, User.username).all()
    return render_template('admin/add_trip.html', routes=routes, buses=buses, drivers=drivers, clients=clients)

@admin.route('/admin/trip/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_trip(id):
    check_due_vehicle_restitutions()
    trip = Trip.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.trips'))
        
    if request.method == 'POST':
        trip.route_id = int(request.form.get('route_id'))
        trip.bus_id = int(request.form.get('bus_id'))
        dep_time = datetime.strptime(request.form.get('departure_time'), '%Y-%m-%dT%H:%M')
        arr_time = datetime.strptime(request.form.get('arrival_time'), '%Y-%m-%dT%H:%M')
        if arr_time <= dep_time:
            flash('La date et heure de restitution (arrivée) doit être postérieure à la date de sortie (départ).', 'danger')
            return redirect(url_for('admin.edit_trip', id=id))
        new_bus_id = int(request.form.get('bus_id'))
        new_driver_id = request.form.get('driver_id', type=int)
        new_status = request.form.get('status')
        closed_statuses = {'cancelled', 'rejected', 'interrupted', 'no_show', 'completed', 'closed', 'returned', 'archived'}
        if (new_status or '').lower() not in closed_statuses:
            from app.routes.missions import check_vehicle_availability, check_driver_availability
            veh_ok, veh_err = check_vehicle_availability(new_bus_id, dep_time, arr_time, exclude_trip_id=trip.id)
            if not veh_ok:
                flash(veh_err, 'danger')
                return redirect(url_for('admin.edit_trip', id=id))
            check_drv_id = new_driver_id if 'driver_id' in request.form else trip.driver_id
            if check_drv_id:
                drv_ok, drv_err, drv_warn = check_driver_availability(check_drv_id, dep_time, arr_time, exclude_trip_id=trip.id)
                if not drv_ok:
                    flash(drv_err, 'danger')
                    return redirect(url_for('admin.edit_trip', id=id))
                if drv_warn:
                    flash(drv_warn, 'warning')
        if 'driver_id' in request.form:
            trip.driver_id = new_driver_id if new_driver_id else None
        trip.departure_time = dep_time
        trip.arrival_time = arr_time
        trip.price = float(request.form.get('price'))
        prev_status = trip.status
        trip.status = new_status
        driver_id_val = request.form.get('driver_id', type=int)
        trip.driver_id = driver_id_val if driver_id_val else None

        # Update or create client VIP booking details
        client_user_id = request.form.get('client_user_id', type=int)
        client_name = (request.form.get('client_name') or '').strip()
        client_phone = (request.form.get('client_phone') or '').strip()
        formula = (request.form.get('formula') or 'Chauffeur VIP Inclus').strip()
        payment_method = (request.form.get('payment_method') or '').strip()
        payment_status = (request.form.get('payment_status') or '').strip()

        booking = trip.bookings.filter_by(is_deleted=False).first()
        if booking:
            if client_user_id:
                booking.user_id = client_user_id
            if client_name:
                booking.passenger_name = client_name
            if client_phone:
                booking.special_instructions = client_phone
            if formula:
                booking.passenger_category = formula[:50]
            if payment_method:
                booking.payment_method = payment_method
            if payment_status:
                booking.payment_status = payment_status
            booking.price_paid = trip.price
            booking.return_date = arr_time
        elif client_name or client_user_id:
            target_user = User.query.get(client_user_id) if client_user_id else (User.query.filter_by(role='client', is_deleted=False).first() or current_user)
            final_client = client_name or (target_user.real_name or target_user.username)
            b_code = f"3M-MIS-{datetime.utcnow().strftime('%y%m%d')}-{random.randint(100, 999)}"
            booking = Booking(
                user_id=target_user.id,
                trip_id=trip.id,
                seat_number="VIP-CAR",
                passenger_category=formula[:50],
                passenger_name=final_client,
                booking_code=b_code,
                price_paid=trip.price,
                status="confirmed" if new_status != "cancelled" else "cancelled",
                payment_status=payment_status or "paid",
                payment_method=payment_method or "momo",
                booking_date=datetime.utcnow(),
                return_date=arr_time,
                num_persons=1,
                special_instructions=client_phone or ""
            )
            db.session.add(booking)
            trip.occupied_seats = 1

        # If status marked as arrived / completed: send restitution confirmation notification
        if new_status in ['arrived', 'completed'] and prev_status not in ['arrived', 'completed']:
            car_label = f"{trip.bus.brand} {trip.bus.model} ({trip.bus.bus_number})" if trip.bus else "Véhicule VIP"
            client_label = (booking.passenger_name if booking else None) or client_name or "Client VIP 3M"
            restitution_time = datetime.now().strftime("%d/%m/%Y à %H:%M")
            trigger_notification(
                title=f"✅ Véhicule Restitué : {trip.bus.brand if trip.bus else 'Flotte'} ({client_label})",
                message=f"Le véhicule {car_label} loué par {client_label} a été restitué au parc 3M SERVICES le {restitution_time}.\nL'inspection de retour a été validée avec succès.",
                type="success", category="operations", role_target="super_admin"
            )
        
        db.session.commit()
        check_due_vehicle_restitutions()
        log_audit("TRIP_EDITED", "Trip", trip.id, f"Modified sortie/trip schedule: #{trip.id}")
        flash('Sortie de véhicule VIP modifiée avec succès !', 'success')
        return redirect(url_for('admin.trips'))
        
    if current_user.role == 'super_admin':
        routes = Route.query.filter_by(is_deleted=False).all()
        buses = Bus.query.filter_by(status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        routes = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        
    clients = User.query.filter_by(is_deleted=False).order_by(User.real_name, User.username).all()
    existing_booking = trip.bookings.filter_by(is_deleted=False).first()
    return render_template('admin/edit_trip.html', trip=trip, routes=routes, buses=buses, drivers=drivers, clients=clients, existing_booking=existing_booking)

@admin.route('/admin/trip/toggle_status/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def toggle_trip_status(id):
    trip = Trip.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.trips'))
        
    if trip.status == 'scheduled':
        trip.status = 'cancelled'
        # Refund active passenger bookings associated with this trip
        affected_bookings = Booking.query.filter_by(trip_id=trip.id, status='confirmed', is_deleted=False).all()
        for booking in affected_bookings:
            booking.status = 'cancelled'
            booking.payment_status = 'refunded'
            booking.refund_amount = booking.price_paid
            # Client notification: their booking was cancelled + refund issued
            if booking.user_id:
                trigger_notification(
                    title="🛠️ Voyage Annulé — Remboursement Initialisé",
                    message=f"Votre réservation #{booking.booking_code} ({trip.route.origin} → {trip.route.destination}) a été annulée. Un remboursement de {booking.price_paid:.0f} FCFA est en cours.",
                    type="warning", category='passenger', role_target='client',
                    user_id=booking.user_id
                )
        db.session.commit()
        log_audit("TRIP_CANCELLED", "Trip", trip.id, f"Cancelled trip #{trip.id} and refunded {len(affected_bookings)} bookings.")
        # Super Admin + Agency Admin notification
        trigger_notification(
            title="🔴 Voyage Annulé",
            message=f"Le trajet #{trip.id} ({trip.route.origin} → {trip.route.destination}) du {trip.departure_time.strftime('%d/%m/%Y %H:%M')} a été annulé. {len(affected_bookings)} passager(s) remboursé(s).",
            type="danger", category='operations', role_target='super_admin'
        )
        trigger_notification(
            title="🔴 Voyage Annulé — Votre Agence",
            message=f"Le trajet #{trip.id} ({trip.route.origin} → {trip.route.destination}) a été annulé. {len(affected_bookings)} réservation(s) remboursée(s).",
            type="danger", category='ops_agency', role_target='admin_agence',
            agency_id=trip.route.agency_id
        )
        flash('Voyage annulé et passagers notifiés/remboursés !', 'warning')
    else:
        trip.status = 'scheduled'
        db.session.commit()
        log_audit("TRIP_RESTORED", "Trip", trip.id, f"Restored trip #{trip.id} status to scheduled.")
        flash('Voyage replanifié avec succès !', 'success')
        
    return redirect(url_for('admin.trips'))

@admin.route('/admin/trip/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_trip(id):
    trip = Trip.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.trips'))
        
    # Dependency Check: Check if there are active bookings
    active_bookings = Booking.query.filter_by(trip_id=trip.id, is_deleted=False).count()
    if active_bookings > 0:
        flash(f"Impossible de supprimer définitivement ce voyage car {active_bookings} réservations y sont attachées. Veuillez d'abord annuler le voyage pour initier les remboursements.", 'danger')
        return redirect(url_for('admin.trips'))
        
    trip.is_deleted = True
    trip.deleted_at = datetime.utcnow()
    db.session.commit()
    
    log_audit("TRIP_DELETED", "Trip", trip.id, f"Soft-deleted trip: #{trip.id}")
    flash('Voyage supprimé avec succès (Soft Delete) !', 'success')
    return redirect(url_for('admin.trips'))

@admin.route('/admin/trip/archive/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def archive_trip(id):
    trip = Trip.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.trips'))
        
    trip.is_archived = True
    db.session.commit()
    log_audit("TRIP_ARCHIVED", "Trip", trip.id, f"Archived trip #{trip.id}")
    flash('Voyage archivé avec succès !', 'success')
    return redirect(url_for('admin.trips'))

@admin.route('/admin/trip/restore/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def restore_trip(id):
    trip = Trip.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.trips'))
        
    trip.is_archived = False
    db.session.commit()
    log_audit("TRIP_RESTORED_ARCHIVE", "Trip", trip.id, f"Restored archived trip #{trip.id}")
    flash('Voyage restauré avec succès !', 'success')
    return redirect(url_for('admin.trips'))

# === COMMON ADMIN: MANAGE BOOKINGS ===
@admin.route('/admin/bookings')
@login_required
@admin_required
def bookings():
    check_due_vehicle_restitutions()
    from app.routes.missions import build_mission_hub_context
    filter_val = request.args.get('filter', 'all')
    active_tab = request.args.get('tab', 'overview')
    ctx = build_mission_hub_context(filter_val=filter_val)
    ctx['active_tab'] = active_tab
    return render_template('admin/bookings.html', **ctx)

@admin.route('/admin/booking/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_booking(id):
    booking = Booking.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and booking.trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.bookings'))
        
    if request.method == 'POST':
        booking.seat_number = request.form.get('seat_number')
        booking.passenger_name = request.form.get('passenger_name')
        booking.payment_status = request.form.get('payment_status')
        booking.status = request.form.get('status')
        booking.payment_method = request.form.get('payment_method')
        booking.upi_reference = request.form.get('upi_reference')
        
        price_paid = request.form.get('price_paid')
        if price_paid:
            try:
                booking.price_paid = float(price_paid)
            except ValueError:
                pass
                
        refund_amount = request.form.get('refund_amount')
        if refund_amount:
            try:
                booking.refund_amount = float(refund_amount)
            except ValueError:
                pass
        
        db.session.commit()
        log_audit("BOOKING_EDITED", "Booking", booking.id, f"Edited booking and financial details for LV-{booking.id} ({booking.passenger_name})")
        flash('Réservation et données financières modifiées avec succès !', 'success')
        return redirect(url_for('admin.bookings'))
        
    return render_template('admin/edit_booking.html', booking=booking)

@admin.route('/admin/booking/cancel/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def cancel_booking(id):
    booking = Booking.query.filter_by(id=id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and booking.trip.route.agency_id != current_user.agency_id:
        flash("Accès non autorisé.", 'danger')
        return redirect(url_for('admin.bookings'))
        
    booking.status = 'cancelled'
    booking.payment_status = 'refunded'
    booking.refund_amount = booking.price_paid
    db.session.commit()
    
    log_audit("BOOKING_CANCELLED", "Booking", booking.id, f"Cancelled and refunded booking LV-{booking.id}")
    flash('Réservation annulée et remboursée avec succès !', 'success')
    return redirect(url_for('admin.bookings'))

# === NEW: BULK OPERATIONS ON BUSES ===
@admin.route('/admin/buses/bulk', methods=['POST'])
@login_required
@admin_required
def bulk_buses():
    bus_ids = request.form.getlist('bus_ids')
    action = request.form.get('action')
    if not bus_ids or not action:
        flash('Aucun bus sélectionné ou action invalide.', 'warning')
        return redirect(url_for('admin.buses'))
        
    count = 0
    for bus_id in bus_ids:
        bus = Bus.query.filter_by(id=int(bus_id), is_deleted=False).first()
        if not bus:
            continue
        if current_user.role != 'super_admin' and bus.agency_id != current_user.agency_id:
            continue
            
        if action == 'maintenance':
            bus.status = 'maintenance'
            count += 1
        elif action == 'active':
            bus.status = 'active'
            count += 1
        elif action == 'delete':
            # Check dependencies
            active_trips = Trip.query.filter(Trip.bus_id == bus.id, Trip.departure_time >= datetime.utcnow(), Trip.is_deleted == False).count()
            if active_trips == 0:
                bus.is_deleted = True
                bus.deleted_at = datetime.utcnow()
                count += 1
                
    db.session.commit()
    log_audit(f"BUS_BULK_{action.upper()}", "Bus", None, f"Executed bulk {action} on {count} buses.")
    flash(f"Action '{action}' exécutée avec succès sur {count} bus !", 'success')
    return redirect(url_for('admin.buses'))

# === NEW: AUDIT LOGS & NOTIFICATIONS VIEWS ===

@admin.route('/admin/logs')
@login_required
@super_admin_required
def logs():
    audit_logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(150).all()
    return render_template('admin/logs.html', logs=audit_logs)


@admin.route('/admin/logs/export/csv')
@login_required
@admin_required
def export_logs_csv():
    if current_user.role == 'super_admin':
        logs = AuditLog.query.order_by(AuditLog.created_at.desc()).all()
    elif current_user.is_agency_scoped and current_user.agency_id:
        logs = AuditLog.query.join(User).filter(User.agency_id == current_user.agency_id).order_by(AuditLog.created_at.desc()).all()
    else:
        flash("Accès refusé.", "danger")
        return redirect(url_for('main.index'))
        
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(["DATE ET HEURE", "ACTEUR", "ACTION", "CIBLE", "DETAILS", "ADRESSE IP"])
    
    for l in logs:
        writer.writerow([
            l.created_at.strftime('%d/%m/%Y %H:%M:%S'),
            l.user.username if l.user else 'Système',
            l.action,
            f"{l.target_type or ''} #{l.target_id or ''}".strip(),
            l.details or '',
            l.ip_address or ''
        ])
        
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = "attachment; filename=system_audit_logs.csv"
    output.headers["Content-type"] = "text/csv"
    return output


@admin.route('/admin/logs/export/pdf')
@login_required
@admin_required
def export_logs_pdf():
    if current_user.role == 'super_admin':
        logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(150).all()
    elif current_user.is_agency_scoped and current_user.agency_id:
        logs = AuditLog.query.join(User).filter(User.agency_id == current_user.agency_id).order_by(AuditLog.created_at.desc()).limit(150).all()
    else:
        flash("Accès refusé.", "danger")
        return redirect(url_for('main.index'))
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    # Title
    draw_pdf_header(p, "3M SERVICES — JOURNAL D'AUDIT SYSTEME")
    
    # Table headers
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "Date")
    p.drawString(150, 715, "Acteur")
    p.drawString(230, 715, "Action")
    p.drawString(330, 715, "Cible")
    p.drawString(410, 715, "Détails")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 8)
    for l in logs:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "Date")
            p.drawString(150, 750, "Acteur")
            p.drawString(230, 750, "Action")
            p.drawString(330, 750, "Cible")
            p.drawString(410, 750, "Détails")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 8)
            y = 720
            
        p.drawString(50, y, l.created_at.strftime('%d/%m/%Y %H:%M:%S'))
        p.drawString(150, y, (l.user.username if l.user else 'Système')[:15])
        p.drawString(230, y, l.action[:20])
        p.drawString(330, y, f"{l.target_type or ''} #{l.target_id or ''}"[:15])
        
        details_str = l.details or ''
        p.drawString(410, y, details_str[:35])
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name="system_audit_logs.pdf", mimetype='application/pdf')

# ── Notifications : périmètre, lu/non lu, retour ──
def scoped_notifications_query(user):
    """Notifications visibles par l'utilisateur (non supprimées, catégories non désactivées)."""
    q = SystemNotification.query.filter_by(is_deleted=False)
    try:
        from app.models import NotificationPreference
        off = [p.category for p in NotificationPreference.query.filter_by(user_id=user.id, enabled=False).all()]
        if off:
            q = q.filter(db.or_(SystemNotification.category.notin_(off), SystemNotification.category == None))  # noqa: E711
    except Exception:
        db.session.rollback()
    if user.role == 'super_admin':
        return q.filter(db.or_(
            SystemNotification.role_target == 'super_admin',
            SystemNotification.role_target == None,  # noqa: E711
            SystemNotification.user_id == user.id,
        ))
    return q.filter(db.or_(
        db.and_(
            db.or_(SystemNotification.role_target == user.role, SystemNotification.role_target == None),  # noqa: E711
            db.or_(SystemNotification.agency_id == user.agency_id, SystemNotification.agency_id == None),  # noqa: E711
        ),
        SystemNotification.user_id == user.id,
    ))


def _read_ids_for(user):
    from app.models import NotificationRead
    return {r.notification_id for r in NotificationRead.query.filter_by(user_id=user.id).all()}


def _is_unread(notif, read_ids):
    return not notif.is_read and notif.id not in read_ids


def _mark_read(notif, user, read_ids=None):
    from app.models import NotificationRead
    read_ids = read_ids if read_ids is not None else _read_ids_for(user)
    if notif.id not in read_ids:
        db.session.add(NotificationRead(notification_id=notif.id, user_id=user.id))
        read_ids.add(notif.id)
    # Notification personnelle (ou globale pour le super admin) : drapeau partagé
    if notif.user_id == user.id or (user.role == 'super_admin' and not notif.user_id):
        notif.is_read = True


def _time_ago(dt):
    if not dt:
        return ''
    secs = max(0, int((datetime.utcnow() - dt).total_seconds()))
    if secs < 60:
        return "à l'instant"
    if secs < 3600:
        return f"il y a {secs // 60} min"
    if secs < 86400:
        return f"il y a {secs // 3600} h"
    days = secs // 86400
    if days < 7:
        return f"il y a {days} j"
    return (dt + timedelta(hours=1)).strftime('%d/%m/%Y')


def _back_to_notifications():
    ref = request.referrer or ''
    if ref.startswith(request.host_url) and '/admin/' in ref:
        return redirect(ref)
    return redirect(url_for('admin.notifications'))


def _can_manage_notification(notif, user):
    if user.role == 'super_admin':
        return True
    return notif.user_id == user.id or (notif.agency_id and notif.agency_id == user.agency_id)


@admin.route('/admin/notifications/feed')
@login_required
@admin_required
def notifications_feed():
    """Dernières notifications pour le menu de la cloche."""
    limit = min(request.args.get('limit', 6, type=int) or 6, 20)
    if current_user.role == 'super_admin':
        try:
            from app.services.conversations import check_unanswered
            _run_dashboard_job_throttled('unanswered_check', check_unanswered)
        except Exception:
            db.session.rollback()
    read_ids = _read_ids_for(current_user)
    base = scoped_notifications_query(current_user).filter_by(is_archived=False)
    items = base.order_by(SystemNotification.created_at.desc()).limit(limit).all()
    unread = sum(1 for n in base.all() if _is_unread(n, read_ids))
    return jsonify({
        'unread': unread,
        'items': [{
            'id': n.id, 'title': n.title, 'message': n.message, 'type': n.type or 'info',
            'category': n.category or 'system', 'ago': _time_ago(n.created_at),
            'unread': _is_unread(n, read_ids), 'link': n.link,
        } for n in items],
    })


@admin.route('/admin/notifications/delete-all', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_all_notifications():
    """Suppression (douce) de toutes les notifications que l'utilisateur peut gérer."""
    count = 0
    for n in scoped_notifications_query(current_user).all():
        if _can_manage_notification(n, current_user):
            n.is_deleted = True
            count += 1
    db.session.commit()
    log_audit("NOTIFICATIONS_DELETED_ALL", "SystemNotification", None, f"{count} notification(s) supprimée(s)")
    flash(f"{count} notification(s) supprimée(s).", "success")
    return redirect(url_for('admin.notifications'))


@admin.route('/admin/notifications')
@login_required
@admin_required
def notifications():
    query = scoped_notifications_query(current_user)
    read_ids = _read_ids_for(current_user)

    # Status filter
    status_param = request.args.get('status', 'all')
    if status_param == 'archived':
        query = query.filter_by(is_archived=True)
    else:
        query = query.filter_by(is_archived=False)

    # Category filter
    category_param = request.args.get('category')
    if category_param:
        query = query.filter_by(category=category_param)

    # Type filter
    type_param = request.args.get('type')
    if type_param:
        query = query.filter_by(type=type_param)

    # Date filter
    date_param = request.args.get('date')
    if date_param:
        try:
            parsed_date = datetime.strptime(date_param, '%Y-%m-%d').date()
            query = query.filter(func.date(SystemNotification.created_at) == parsed_date)
        except ValueError:
            pass

    # Agency filter (super admin only)
    agency_param = request.args.get('agency_id', type=int)
    if agency_param and current_user.role == 'super_admin':
        query = query.filter_by(agency_id=agency_param)

    notifs = [
        n for n in query.order_by(SystemNotification.created_at.desc()).all()
        if (n.category or '') not in ('shift', 'shift_admin') and 'auto-clôturé' not in (n.title or '').lower()
    ]
    # Lu / non lu par utilisateur (drapeau partagé + lectures individuelles)
    for n in notifs:
        n.unread_for_me = _is_unread(n, read_ids)
        n.ago = _time_ago(n.created_at)
    unread_total = sum(1 for n in notifs if n.unread_for_me)
    if status_param == 'unread':
        notifs = [n for n in notifs if n.unread_for_me]
    elif status_param == 'read':
        notifs = [n for n in notifs if not n.unread_for_me]
    agencies = Agency.query.filter_by(is_deleted=False).all() if current_user.role == 'super_admin' else []

    # Role-specific category groups for tabbed UI
    if current_user.role == 'super_admin':
        category_groups = [
            ('financial',   '💰 Financier',        'text-success'),
            ('agency_mgmt', '🏢 Agences',           'text-primary'),
            ('operations',  '🚗 Opérations',        'text-info'),
            ('contract',    '📄 Contrats',          'text-danger'),
            ('feedback',    '⭐ Avis clients',      'text-warning'),
            ('security',    '🔐 Sécurité',          'text-danger'),
            ('system',      '⚙️ Système',            'text-muted'),
        ]
    else:
        category_groups = [
            ('booking',    '🎫 Réservations',       'text-success'),
            ('parcel',     '📦 Colis',              'text-primary'),
            ('payment',    '💳 Paiements',          'text-warning'),
            ('wallet',     '👛 Portefeuille',       'text-info'),
            ('ops_agency', '🚗 Opérations',         'text-danger'),
            ('contract',   '📄 Contrats',           'text-danger'),
            ('feedback',   '⭐ Avis clients',       'text-warning'),
        ]

    return render_template(
        'admin/notifications.html',
        notifications=notifs,
        unread_total=unread_total,
        agencies=agencies,
        category_groups=category_groups,
        selected_status=status_param,
        selected_category=category_param,
        selected_type=type_param,
        selected_date=date_param,
        selected_agency=agency_param
    )

@admin.route('/admin/notifications/<int:id>/read', methods=['GET', 'POST'])
@login_required
@admin_required
def read_notification(id):
    notif = SystemNotification.query.filter_by(id=id, is_deleted=False).first_or_404()
    wants_json = request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if not _can_manage_notification(notif, current_user) and not scoped_notifications_query(current_user).filter_by(id=id).first():
        if wants_json:
            return jsonify({'error': 'Accès refusé.'}), 403
        flash("Accès refusé.", "danger")
        return _back_to_notifications()
    _mark_read(notif, current_user)
    db.session.commit()
    if wants_json:
        return jsonify({'success': True})
    return _back_to_notifications()

@admin.route('/admin/notifications/read-all', methods=['POST'])
@login_required
@admin_required
def read_all_notifications():
    read_ids = _read_ids_for(current_user)
    for notif in scoped_notifications_query(current_user).filter_by(is_archived=False).all():
        _mark_read(notif, current_user, read_ids)
    db.session.commit()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True})
    flash("Toutes les notifications ont été marquées comme lues.", "success")
    return _back_to_notifications()

@admin.route('/admin/notifications/<int:id>/archive', methods=['POST'])
@login_required
@admin_required
def archive_notification(id):
    notif = SystemNotification.query.get_or_404(id)
    if not _can_manage_notification(notif, current_user):
        flash("Accès refusé.", "danger")
        return _back_to_notifications()
    notif.is_archived = True
    db.session.commit()
    flash("Notification archivée.", "success")
    return _back_to_notifications()

@admin.route('/admin/notifications/<int:id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_notification(id):
    notif = SystemNotification.query.get_or_404(id)
    if not _can_manage_notification(notif, current_user):
        flash("Accès refusé.", "danger")
        return _back_to_notifications()
    notif.is_deleted = True
    db.session.commit()
    flash("Notification supprimée.", "success")
    return _back_to_notifications()


# ============================================================
# === GOOGLE CALENDAR-STYLE TRIP SCHEDULING SYSTEM ===
# ============================================================

def generate_recurring_instances(trip, horizon_days=90):
    """Expand a recurrence rule into a list of {departure_time, arrival_time} dicts."""
    if not trip.recurrence_rule:
        return []
    try:
        rule = json.loads(trip.recurrence_rule)
    except Exception:
        db.session.rollback()
        return []

    rec_type = rule.get('type', 'none')
    if rec_type == 'none':
        return []

    end_date_str = rule.get('end_date')
    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d')
        except Exception:
            end_date = datetime.utcnow() + timedelta(days=horizon_days)
    else:
        end_date = datetime.utcnow() + timedelta(days=horizon_days)

    duration = trip.arrival_time - trip.departure_time
    days_map = {'MON': 0, 'TUE': 1, 'WED': 2, 'THU': 3, 'FRI': 4, 'SAT': 5, 'SUN': 6}
    instances = []
    current = trip.departure_time + timedelta(days=1)

    while current <= end_date:
        add = False
        if rec_type == 'daily':
            add = True
        elif rec_type == 'weekly':
            selected_days = rule.get('days', [])
            day_nums = [days_map.get(d, -1) for d in selected_days]
            if current.weekday() in day_nums:
                add = True
        elif rec_type == 'monthly':
            if current.day == trip.departure_time.day:
                add = True
        elif rec_type == 'yearly':
            if current.month == trip.departure_time.month and current.day == trip.departure_time.day:
                add = True

        if add:
            instances.append({
                'departure_time': current,
                'arrival_time': current + duration
            })
        current += timedelta(days=1)

    return instances


@admin.route('/admin/calendar')
@login_required
@admin_required
def calendar_view():
    check_due_vehicle_restitutions()
    if current_user.role == 'super_admin':
        routes = Route.query.filter_by(is_deleted=False).order_by(Route.origin).all()
        buses = Bus.query.filter_by(is_deleted=False).order_by(Bus.bus_number).all()
        drivers = Driver.query.filter_by(is_deleted=False).order_by(Driver.name).all()
        agencies = Agency.query.filter_by(is_deleted=False).all()
    else:
        routes = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).order_by(Route.origin).all()
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).order_by(Bus.bus_number).all()
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).order_by(Driver.name).all()
        agencies = []
    clients = User.query.filter_by(role='client', is_deleted=False).order_by(User.real_name, User.username).all()
    return render_template('admin/calendar.html', routes=routes, buses=buses, drivers=drivers, clients=clients, agencies=agencies)


@admin.route('/api/admin/calendar/events')
@login_required
@admin_required
def calendar_events():
    start_str = request.args.get('start', '')
    end_str = request.args.get('end', '')
    bus_filter = request.args.get('bus_id', '')
    route_filter = request.args.get('route_id', '')
    status_filter = request.args.get('status', '')

    try:
        start_dt = datetime.fromisoformat(start_str[:19]) if start_str else datetime.utcnow() - timedelta(days=45)
        end_dt = datetime.fromisoformat(end_str[:19]) if end_str else datetime.utcnow() + timedelta(days=90)
    except Exception:
        start_dt = datetime.utcnow() - timedelta(days=45)
        end_dt = datetime.utcnow() + timedelta(days=90)

    # Overlap filter so multi-day missions are always visible across all their days
    query = Trip.query.filter(
        Trip.is_deleted == False,
        Trip.departure_time <= end_dt,
        db.or_(Trip.arrival_time == None, Trip.arrival_time >= start_dt)
    )

    if current_user.role != 'super_admin' and current_user.agency_id:
        query = query.outerjoin(Route).filter(
            db.or_(Route.agency_id == current_user.agency_id, Trip.route_id == None)
        )

    if bus_filter:
        query = query.filter(Trip.bus_id == int(bus_filter))
    if route_filter:
        query = query.filter(Trip.route_id == int(route_filter))
    if status_filter:
        query = query.filter(Trip.status == status_filter)

    trips = query.all()
    events = []
    now = datetime.utcnow()

    for trip in trips:
        confirmed_count = Booking.query.filter_by(trip_id=trip.id, status='confirmed', is_deleted=False).count()
        locked_count = Booking.query.filter(
            Booking.trip_id == trip.id,
            Booking.status == 'locked',
            Booking.locked_until > now,
            Booking.is_deleted == False
        ).count()

        total_booked = confirmed_count + locked_count
        capacity = trip.capacity if (trip.capacity and trip.capacity > 0) else (trip.bus.capacity if trip.bus and trip.bus.capacity else 1)
        fill_pct = min(100, int((total_booked / capacity) * 100)) if capacity > 0 else 0

        if trip.status == 'cancelled':
            color = '#dc3545'
        elif trip.status == 'completed':
            color = '#64748b'
        elif fill_pct >= 100:
            color = '#fd7e14'
        elif confirmed_count > 0:
            color = '#0d6efd'
        else:
            color = '#198754'

        is_recurring = trip.parent_trip_id is not None or bool(trip.recurrence_rule and trip.recurrence_rule not in ('null', 'None'))
        origin = trip.route.origin if trip.route else (getattr(trip, 'pickup_location', None) or 'Yaoundé')
        dest = trip.route.destination if trip.route else (getattr(trip, 'dropoff_location', None) or 'Mission VIP')
        bus_label = f"{trip.bus.brand or ''} {trip.bus.model or ''} ({trip.bus.bus_number})".strip() if trip.bus else 'Véhicule VIP'
        end_iso = (trip.arrival_time or (trip.departure_time + timedelta(hours=4))).isoformat()

        events.append({
            'id': trip.id,
            'title': f"{origin} → {dest} · {bus_label}",
            'start': trip.departure_time.isoformat(),
            'end': end_iso,
            'backgroundColor': color,
            'borderColor': color,
            'textColor': '#ffffff',
            'extendedProps': {
                'kind': 'trip',
                'bus': bus_label,
                'bus_id': trip.bus_id,
                'route_id': trip.route_id,
                'origin': origin,
                'destination': dest,
                'price': trip.price or 0,
                'capacity': capacity,
                'booked': total_booked,
                'confirmed': confirmed_count,
                'available': max(0, capacity - total_booked),
                'fill_pct': fill_pct,
                'status': trip.status,
                'agency': trip.route.agency.name if (trip.route and trip.route.agency) else '3M SERVICES',
                'is_recurring': is_recurring,
            }
        })

    # Include real RentalRequests (demandes de location) not yet converted to a Trip
    try:
        from app.models import RentalRequest
        rq = RentalRequest.query.filter(
            RentalRequest.trip_id == None,  # noqa: E711
            RentalRequest.departure_at != None,  # noqa: E711
            RentalRequest.departure_at <= end_dt,
            db.or_(RentalRequest.return_at == None, RentalRequest.return_at >= start_dt),  # noqa: E711
            db.or_(RentalRequest.is_test == False, RentalRequest.is_test == None),  # noqa: E711,E712
        )
        if bus_filter:
            rq = rq.filter(RentalRequest.vehicle_id == int(bus_filter))
        for rr in rq.all():
            if status_filter and rr.status != status_filter:
                continue
            rc = '#dc3545' if rr.status == 'cancelled' else ('#D62828' if rr.status == 'confirmed' else '#d97706')
            rr_end = rr.return_at or (rr.departure_at + timedelta(hours=rr.duration_hours or 24))
            events.append({
                'id': f"req-{rr.id}",
                'title': f"📋 {rr.reference} · {rr.customer_name or 'Client VIP'}",
                'start': rr.departure_at.isoformat(),
                'end': rr_end.isoformat(),
                'backgroundColor': rc,
                'borderColor': rc,
                'textColor': '#ffffff',
                'url': url_for('rentals.detail', rid=rr.id),
                'extendedProps': {'kind': 'rental_request', 'status': rr.status, 'reference': rr.reference},
            })
    except Exception:
        pass

    # Include real Express Web Bookings (server/data/db.json) so web reservations appear with real dates
    try:
        db_path = current_app.config.get('EXPRESS_DB_JSON')
        if db_path and os.path.exists(db_path) and not bus_filter and not route_filter:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = json.load(f)
            for wb in (exp_db.get('bookings') or []):
                st = str(wb.get('status') or '')
                if st in ('Annulée', 'Cancelled', 'Rejetée', 'Rejected') and status_filter != 'cancelled':
                    continue
                p_raw = str(wb.get('pickTime') or '').strip()
                d_raw = str(wb.get('dropTime') or p_raw).strip()
                if not p_raw or len(p_raw) < 10:
                    continue
                try:
                    p_dt = datetime.fromisoformat(p_raw[:19])
                    d_dt = datetime.fromisoformat(d_raw[:19]) if len(d_raw) >= 10 else p_dt + timedelta(days=1)
                except Exception:
                    continue
                if p_dt > end_dt or d_dt < start_dt:
                    continue
                w_color = '#D62828' if st in ('Confirmée', 'Confirmed', 'En cours', 'Ongoing') else '#7c3aed'
                events.append({
                    'id': f"web-{wb.get('id')}",
                    'title': f"🚗 {wb.get('carName') or 'Véhicule VIP'} · {wb.get('clientName') or wb.get('name') or 'Client'}",
                    'start': p_dt.isoformat(),
                    'end': (d_dt + timedelta(hours=1) if d_dt <= p_dt else d_dt).isoformat(),
                    'backgroundColor': w_color,
                    'borderColor': w_color,
                    'textColor': '#ffffff',
                    'url': url_for('admin.bookings'),
                    'extendedProps': {'kind': 'web_booking', 'status': st},
                })
    except Exception:
        pass

    return jsonify(events)


@admin.route('/api/admin/trip/<int:trip_id>')
@login_required
@admin_required
def get_trip_detail(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()

    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        return jsonify({'error': 'Accès non autorisé'}), 403

    bookings = Booking.query.filter_by(trip_id=trip.id, is_deleted=False).order_by(Booking.booking_date.desc().nulls_last()).all()
    confirmed = [b for b in bookings if b.status == 'confirmed']
    now = datetime.utcnow()
    locked = [b for b in bookings if b.status == 'locked' and b.locked_until and b.locked_until > now]

    # Load active chat threads from server/data/db.json to match existing in-app client chats
    chat_threads = []
    db_path = current_app.config['EXPRESS_DB_JSON']
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = json.load(f)
            chat_threads = [c for c in exp_db.get('chats', []) if not c.get('mergedInto')]
        except Exception as e:
            current_app.logger.warning(f"Error loading chats for trip detail: {e}")

    def _find_chat_url(client_name, client_phone, client_email, username):
        p_digits = "".join(c for c in (client_phone or '') if c.isdigit())
        c_name_low = (client_name or '').strip().lower()
        c_email_low = (client_email or '').strip().lower()
        u_low = (username or '').strip().lower()

        for th in chat_threads:
            th_id = str(th.get('id') or th.get('clientId') or '')
            th_phone_digits = "".join(c for c in str(th.get('clientPhone') or '') if c.isdigit())
            th_email_low = str(th.get('clientEmail') or '').strip().lower()
            th_name_low = str(th.get('clientName') or '').strip().lower()

            matched = False
            if u_low and th_id.lower() == u_low:
                matched = True
            elif len(p_digits) >= 8 and len(th_phone_digits) >= 8 and th_phone_digits.endswith(p_digits[-8:]):
                matched = True
            elif c_email_low and th_email_low and c_email_low == th_email_low:
                matched = True
            elif c_name_low and th_name_low and (c_name_low == th_name_low or c_name_low in th_name_low or th_name_low in c_name_low):
                matched = True

            if matched and th_id:
                return url_for('admin.chats', client_id=th_id)
        return None

    capacity = trip.capacity if trip.capacity > 0 else (trip.bus.capacity if trip.bus else 1)
    booked_seats = {b.seat_number: b.status for b in bookings if b.status in ['confirmed', 'locked']}

    booking_list = []
    for b in bookings:
        c_name = b.passenger_name or (b.user.real_name if (b.user and b.user.real_name) else (b.user.username if b.user else 'Client VIP 3M'))
        c_phone = (b.user.phone if (b.user and b.user.phone) else (b.special_instructions or ''))
        c_email = b.user.email if b.user else ''
        c_username = b.user.username if b.user else ''
        chat_url = _find_chat_url(c_name, c_phone, c_email, c_username)
        formula_val = b.passenger_category if (b.passenger_category and b.passenger_category != 'Adult') else (b.seat_number if b.seat_number not in ['VIP', 'VIP-CAR'] else 'Chauffeur VIP Inclus')
        booking_list.append({
            'id': b.id,
            'code': b.booking_code or f'3M-MIS-{b.id:04d}',
            'passenger': c_name,
            'phone': c_phone or 'Contact direct',
            'formula': formula_val,
            'seat': b.seat_number,
            'status': b.status,
            'payment_status': b.payment_status,
            'price': b.price_paid if (b.price_paid and b.price_paid > 0) else trip.price,
            'date': b.booking_date.strftime('%d/%m/%Y %H:%M') if b.booking_date else '',
            'has_chat': bool(chat_url),
            'chat_url': chat_url,
            'edit_url': url_for('admin.edit_booking', id=b.id)
        })

    recurrence_info = None
    if trip.recurrence_rule and trip.recurrence_rule not in ('null', 'None'):
        try:
            recurrence_info = json.loads(trip.recurrence_rule)
        except Exception:
            db.session.rollback()
            pass

    driver_label = trip.driver.name if trip.driver else (trip.bus.driver_name if (trip.bus and trip.bus.driver_name) else 'Chauffeur VIP Dédié')

    return jsonify({
        'id': trip.id,
        'origin': trip.route.origin if trip.route else 'Yaoundé',
        'destination': trip.route.destination if trip.route else 'Mission VIP',
        'agency': trip.route.agency.name if (trip.route and trip.route.agency) else '3M SERVICES VIP',
        'driver': driver_label,
        'bus': f"{trip.bus.brand or ''} {trip.bus.model} ({trip.bus.bus_number})".strip() if trip.bus else 'Véhicule VIP',
        'bus_id': trip.bus_id,
        'route_id': trip.route_id,
        'departure': trip.departure_time.strftime('%d/%m/%Y %H:%M'),
        'arrival': trip.arrival_time.strftime('%d/%m/%Y %H:%M'),
        'departure_iso': trip.departure_time.isoformat(),
        'arrival_iso': trip.arrival_time.isoformat(),
        'price': trip.price,
        'status': trip.status,
        'capacity': capacity,
        'confirmed_count': len(confirmed),
        'locked_count': len(locked),
        'bookings': booking_list,
        'booked_seats': booked_seats,
        'is_recurring': trip.parent_trip_id is not None or bool(trip.recurrence_rule and trip.recurrence_rule not in ('null', 'None')),
        'recurrence': recurrence_info,
        'parent_trip_id': trip.parent_trip_id,
    })


@admin.route('/api/admin/trip/<int:trip_id>/move', methods=['POST'])
@login_required
@admin_required
def move_trip(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()

    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        return jsonify({'error': 'Accès non autorisé'}), 403

    data = request.get_json()
    new_start = data.get('start', '')
    new_end = data.get('end', '')

    try:
        new_departure = datetime.fromisoformat(new_start[:19])
        if new_end:
            new_arrival = datetime.fromisoformat(new_end[:19])
        else:
            new_arrival = new_departure + (trip.arrival_time - trip.departure_time)
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Format de date invalide: {e}'}), 400

    conflict = Trip.query.filter(
        Trip.bus_id == trip.bus_id,
        Trip.id != trip.id,
        Trip.is_deleted == False,
        Trip.status != 'cancelled',
        Trip.departure_time < new_arrival,
        Trip.arrival_time > new_departure
    ).first()

    if conflict:
        return jsonify({
            'error': 'Conflit détecté',
            'message': f'Bus déjà assigné: {conflict.route.origin} → {conflict.route.destination} ({conflict.departure_time.strftime("%d/%m %H:%M")}–{conflict.arrival_time.strftime("%H:%M")})'
        }), 409

    old_dt = trip.departure_time
    trip.departure_time = new_departure
    trip.arrival_time = new_arrival
    db.session.commit()
    log_audit("TRIP_RESCHEDULED", "Trip", trip.id,
              f"Trip #{trip.id} glissé de {old_dt} vers {new_departure}")

    return jsonify({'success': True, 'trip_id': trip.id})


@admin.route('/api/admin/trip/create', methods=['POST'])
@login_required
@admin_required
def create_trip_api():
    data = request.get_json() or {}

    route_id = data.get('route_id')
    bus_id = data.get('bus_id')
    driver_id = data.get('driver_id')
    departure_str = data.get('departure_time')
    arrival_str = data.get('arrival_time')
    price = data.get('price')
    capacity = data.get('capacity', 0)
    recurrence = data.get('recurrence')
    client_user_id = data.get('client_user_id')
    client_name = (data.get('client_name') or '').strip()
    client_phone = (data.get('client_phone') or '').strip()
    formula = (data.get('formula') or 'Chauffeur VIP Inclus').strip()
    payment_method = (data.get('payment_method') or 'momo').strip()
    payment_status = (data.get('payment_status') or ('pending' if payment_method == 'pending' else 'paid')).strip()
    notify_restitution = data.get('notify_restitution', True)

    if not all([route_id, bus_id, departure_str, arrival_str, price]):
        return jsonify({'error': 'Champs obligatoires manquants'}), 400

    try:
        departure_dt = datetime.strptime(departure_str[:16], '%Y-%m-%dT%H:%M')
        arrival_dt = datetime.strptime(arrival_str[:16], '%Y-%m-%dT%H:%M')
    except Exception:
        db.session.rollback()
        return jsonify({'error': 'Format de date invalide'}), 400

    if departure_dt >= arrival_dt:
        return jsonify({'error': "La date de sortie doit être avant la date de restitution"}), 400

    route = Route.query.filter_by(id=route_id, is_deleted=False).first()
    if not route:
        return jsonify({'error': 'Mission / Trajet introuvable'}), 404
    if current_user.role != 'super_admin' and route.agency_id != current_user.agency_id:
        return jsonify({'error': 'Accès non autorisé'}), 403

    conflict = Trip.query.filter(
        Trip.bus_id == bus_id,
        Trip.is_deleted == False,
        Trip.status != 'cancelled',
        Trip.departure_time < arrival_dt,
        Trip.arrival_time > departure_dt
    ).first()

    if conflict:
        return jsonify({
            'error': 'Conflit de véhicule VIP détecté',
            'message': f"Véhicule VIP déjà en mission : {conflict.route.origin} → {conflict.route.destination} ({conflict.departure_time.strftime('%d/%m %H:%M')}–{conflict.arrival_time.strftime('%d/%m %H:%M')})"
        }), 409

    recurrence_json = None
    if recurrence and recurrence.get('type', 'none') != 'none':
        recurrence_json = json.dumps(recurrence)

    bus = Bus.query.get(bus_id)
    effective_capacity = int(capacity) if (capacity and int(capacity) > 0) else (bus.capacity if bus else 5)
    driver_id_int = int(driver_id) if driver_id else None

    trip = Trip(
        route_id=int(route_id),
        bus_id=int(bus_id),
        driver_id=driver_id_int,
        departure_time=departure_dt,
        arrival_time=arrival_dt,
        price=float(price),
        capacity=effective_capacity,
        recurrence_rule=recurrence_json,
        status='scheduled'
    )
    db.session.add(trip)
    db.session.flush()

    # Resolve/upsert client VIP and create linked Booking for the 11-column missions table
    client_user = User.query.get(int(client_user_id)) if client_user_id else None
    if not client_user and (client_name or client_phone):
        client_user = _upsert_visitor_user(client_name, client_phone, '', 'Yaoundé')

    if client_user and not client_name:
        client_name = client_user.real_name or client_user.username
    if client_user and not client_phone and client_user.phone:
        client_phone = client_user.phone

    target_user = client_user or User.query.filter_by(role='client', is_deleted=False).first() or current_user
    final_client = client_name or (target_user.real_name or target_user.username if target_user else "Client VIP 3M")

    b_code = f"3M-MIS-{datetime.utcnow().strftime('%y%m%d')}-{random.randint(100, 999)}"
    booking = Booking(
        user_id=target_user.id,
        trip_id=trip.id,
        seat_number="VIP-CAR",
        passenger_category=formula[:50],
        passenger_name=final_client,
        booking_code=b_code,
        price_paid=float(price),
        status="confirmed",
        payment_status=payment_status,
        payment_method=payment_method,
        booking_date=datetime.utcnow(),
        return_date=arrival_dt,
        num_persons=1,
        special_instructions=client_phone or ""
    )
    db.session.add(booking)
    trip.occupied_seats = 1

    created_count = 1

    if recurrence_json:
        instances = generate_recurring_instances(trip, horizon_days=90)
        for inst in instances:
            inst_conflict = Trip.query.filter(
                Trip.bus_id == bus_id,
                Trip.is_deleted == False,
                Trip.status != 'cancelled',
                Trip.departure_time < inst['arrival_time'],
                Trip.arrival_time > inst['departure_time']
            ).first()
            if not inst_conflict:
                child = Trip(
                    route_id=int(route_id),
                    bus_id=int(bus_id),
                    driver_id=driver_id_int,
                    departure_time=inst['departure_time'],
                    arrival_time=inst['arrival_time'],
                    price=float(price),
                    capacity=effective_capacity,
                    parent_trip_id=trip.id,
                    status='scheduled'
                )
                db.session.add(child)
                created_count += 1

    db.session.commit()

    car_label = f"{bus.brand} {bus.model} ({bus.bus_number})" if bus else "Véhicule VIP"
    if notify_restitution:
        trigger_notification(
            title=f"🚗 Mission VIP Planifiée : {car_label}",
            message=f"Mission calendrier créée pour {final_client}.\n• Sortie : {departure_dt.strftime('%d/%m/%Y %H:%M')}\n• Restitution prévue : {arrival_dt.strftime('%d/%m/%Y %H:%M')}\nNotification Restitution Automatique Active.",
            type="info", category='operations', role_target='super_admin'
        )
        check_due_vehicle_restitutions()

    log_audit("TRIP_CREATED_CALENDAR", "Trip", trip.id,
              f"Mission VIP créée via calendrier: #{trip.id} ({car_label} — {final_client}), {created_count} instance(s)")

    return jsonify({'success': True, 'trip_id': trip.id, 'booking_code': b_code, 'instances_created': created_count})


@admin.route('/api/admin/trip/<int:trip_id>/duplicate', methods=['POST'])
@login_required
@admin_required
def duplicate_trip(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()

    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        return jsonify({'error': 'Accès non autorisé'}), 403

    data = request.get_json()
    new_date_str = data.get('date', '')

    try:
        new_date = datetime.strptime(new_date_str, '%Y-%m-%d')
    except Exception:
        db.session.rollback()
        return jsonify({'error': 'Format de date invalide (YYYY-MM-DD attendu)'}), 400

    duration = trip.arrival_time - trip.departure_time
    new_departure = new_date.replace(
        hour=trip.departure_time.hour,
        minute=trip.departure_time.minute,
        second=0
    )
    new_arrival = new_departure + duration

    new_trip = Trip(
        route_id=trip.route_id,
        bus_id=trip.bus_id,
        driver_id=trip.driver_id,
        departure_time=new_departure,
        arrival_time=new_arrival,
        price=trip.price,
        capacity=trip.capacity,
        status='scheduled'
    )
    db.session.add(new_trip)
    db.session.flush()

    # Duplicate primary client VIP contract if one exists on the original mission
    orig_booking = trip.bookings.filter_by(is_deleted=False).first()
    if orig_booking:
        dup_code = f"3M-MIS-{datetime.utcnow().strftime('%y%m%d')}-{random.randint(100, 999)}"
        dup_booking = Booking(
            user_id=orig_booking.user_id,
            trip_id=new_trip.id,
            seat_number=orig_booking.seat_number or 'VIP-CAR',
            passenger_category=orig_booking.passenger_category,
            passenger_name=orig_booking.passenger_name,
            booking_code=dup_code,
            price_paid=orig_booking.price_paid,
            status='confirmed',
            payment_status=orig_booking.payment_status or 'pending',
            payment_method=orig_booking.payment_method or 'momo',
            booking_date=datetime.utcnow(),
            return_date=new_arrival,
            num_persons=orig_booking.num_persons or 1,
            special_instructions=orig_booking.special_instructions or ''
        )
        db.session.add(dup_booking)
        new_trip.occupied_seats = 1

    db.session.commit()

    log_audit("TRIP_DUPLICATED", "Trip", new_trip.id,
              f"Mission VIP dupliquée depuis #{trip.id} vers {new_date_str}")
    return jsonify({'success': True, 'new_trip_id': new_trip.id})


@admin.route('/api/admin/trip/<int:trip_id>/cancel', methods=['POST'])
@login_required
@admin_required
def cancel_trip_api(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        return jsonify({'error': 'Accès non autorisé'}), 403

    trip.status = 'cancelled'
    affected = Booking.query.filter_by(trip_id=trip.id, is_deleted=False).all()
    for b in affected:
        if b.status != 'cancelled':
            b.status = 'cancelled'
            if b.payment_status == 'paid':
                b.payment_status = 'refunded'
                b.refund_amount = b.price_paid

    db.session.commit()
    log_audit("TRIP_CANCELLED_CALENDAR", "Trip", trip.id, f"Mission VIP #{trip.id} annulée depuis le calendrier")
    return jsonify({'success': True, 'trip_id': trip.id, 'status': 'cancelled'})


@admin.route('/api/admin/trip/<int:trip_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_trip_api(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route.agency_id != current_user.agency_id:
        return jsonify({'error': 'Accès non autorisé'}), 403

    now_utc = datetime.utcnow()
    trip.is_deleted = True
    trip.deleted_at = now_utc
    affected = Booking.query.filter_by(trip_id=trip.id, is_deleted=False).all()
    for b in affected:
        b.is_deleted = True
        b.deleted_at = now_utc

    db.session.commit()
    log_audit("TRIP_DELETED_CALENDAR", "Trip", trip.id, f"Mission VIP #{trip.id} supprimée depuis le calendrier")
    return jsonify({'success': True, 'trip_id': trip.id})


@admin.route('/api/admin/conflict-check', methods=['POST'])
@login_required
@admin_required
def conflict_check():
    data = request.get_json(silent=True) or {}
    bus_id = data.get('bus_id')
    driver_id = data.get('driver_id')
    departure_str = data.get('departure_time', '')
    arrival_str = data.get('arrival_time', '')
    exclude_trip_id = data.get('exclude_trip_id')

    if (not bus_id and not driver_id) or not departure_str or not arrival_str:
        return jsonify({'conflict': False})

    try:
        departure_dt = datetime.strptime(departure_str[:16], '%Y-%m-%dT%H:%M')
        arrival_dt = datetime.strptime(arrival_str[:16], '%Y-%m-%dT%H:%M')
    except Exception:
        db.session.rollback()
        return jsonify({'conflict': False})

    from app.routes.missions import check_vehicle_availability, check_driver_availability, suggest_available_alternatives
    messages = []
    vehicle_conflict = None
    driver_conflict = None

    if bus_id:
        veh_ok, veh_err = check_vehicle_availability(int(bus_id), departure_dt, arrival_dt, exclude_trip_id=exclude_trip_id)
        if not veh_ok and veh_err:
            vehicle_conflict = veh_err
            messages.append(veh_err)

    if driver_id:
        drv_ok, drv_err, _ = check_driver_availability(int(driver_id), departure_dt, arrival_dt, exclude_trip_id=exclude_trip_id)
        if not drv_ok and drv_err:
            driver_conflict = drv_err
            messages.append(drv_err)

    if messages:
        alt_vehicles, alt_drivers = suggest_available_alternatives(
            departure_dt, arrival_dt,
            exclude_bus_id=bus_id, exclude_driver_id=driver_id, exclude_trip_id=exclude_trip_id
        )
        return jsonify({
            'conflict': True,
            'vehicle_conflict': vehicle_conflict,
            'driver_conflict': driver_conflict,
            'suggested_vehicles': alt_vehicles,
            'suggested_drivers': alt_drivers,
            'message': ' • '.join(messages)
        })

    return jsonify({'conflict': False})
@admin.route('/api/booking/<int:booking_id>/change_seat', methods=['POST'])
@login_required
@teller_required
def change_seat(booking_id):
    booking = Booking.query.get_or_404(booking_id)
    if current_user.role != 'super_admin' and booking.trip.route.agency_id != current_user.agency_id:
        from flask import jsonify
        return jsonify({'success': False, 'message': 'Accès refusé'}), 403
        
    data = request.get_json()
    new_seat = data.get('new_seat')
    if not new_seat:
        from flask import jsonify
        return jsonify({'success': False, 'message': 'Siège manquant'}), 400
        
    # Verify seat is not occupied
    trip = booking.trip
    existing_booking = Booking.query.filter_by(trip_id=trip.id, seat_number=new_seat, status='confirmed').first()
    if existing_booking and existing_booking.id != booking.id:
        from flask import jsonify
        return jsonify({'success': False, 'message': 'Siège déjà occupé'}), 400
        
    old_seat = booking.seat_number
    booking.seat_number = new_seat
    db.session.commit()
    
    log_audit("TELLER_SEAT_CHANGE", "Booking", booking.id, f"Seat changed from {old_seat} to {new_seat}")
    
    # Notify if caisse is closed
    caisse = get_current_caisse(current_user.agency_id)
    if not caisse:
        from app.models import SystemNotification
        notif = SystemNotification(
            title="Modification Hors Caisse",
            message=f"Le guichetier {current_user.username} a modifié le siège du passager {booking.passenger_name} (Réservation: {booking.booking_code}) alors que la caisse était fermée.",
            type="warning",
            agency_id=current_user.agency_id
        )
        db.session.add(notif)
        db.session.commit()
        
    from flask import jsonify
    return jsonify({'success': True})

@admin.route('/admin/caisse/toggle', methods=['POST'])
@login_required
@teller_required
@csrf_protect
def toggle_caisse():
    # Determine agency – for super_admin allow passing via query string or form
    if request.method == 'POST':
        agency_id = current_user.agency_id if current_user.role != 'super_admin' else request.form.get('agency_id', type=int)
    else:
        agency_id = current_user.agency_id if current_user.role != 'super_admin' else request.args.get('agency_id', type=int)
    caisse = get_current_caisse(agency_id)
    
    if caisse:
        # Close the caisse
        caisse.status = 'closed'
        caisse.closed_by_id = current_user.id
        caisse.closed_at = datetime.utcnow()
        
        # Calculate totals from bookings made while caisse was open
        bookings = Booking.query.filter(
            Booking.booking_date >= caisse.opened_at,
            Booking.booking_date <= caisse.closed_at,
            Booking.status == 'confirmed',
            Booking.is_deleted == False
        )
        
        if agency_id:
            bookings = bookings.join(Trip).join(Route).filter(Route.agency_id == agency_id)
            
        bookings = bookings.all()
        
        # Aggregate amounts
        total_cash = sum(b.price_paid for b in bookings if b.payment_method == 'Cash')
        total_momo = sum(b.price_paid for b in bookings if b.payment_method == 'Mobile Money (Guichet)' or b.payment_method == 'Carte Bancaire')
        
        # Optional manual entry from form
        caisse.actual_cash = request.form.get('actual_cash', type=float) or total_cash
        caisse.actual_momo = request.form.get('actual_momo', type=float) or total_momo
        
        caisse.expected_cash = total_cash
        caisse.expected_momo = total_momo
        
        db.session.commit()
        log_audit("CAISSE_CLOSED", "CaisseSession", caisse.id, f"Closed caisse for agency {agency_id}. Expected Cash: {total_cash}, Actual Cash: {caisse.actual_cash}. Expected MOMO: {total_momo}, Actual MOMO: {caisse.actual_momo}")
        trigger_notification("Caisse Fermée", f"La caisse de l'agence a été fermée par {current_user.username}.", "info", agency_id=agency_id)
        flash(f"Caisse fermée. Recette Cash: {total_cash} FCFA | Recette OM/MOMO: {total_momo} FCFA", "success")
        
    else:
        # No existing open caisse – open a new one
        # Open a new caisse
        new_caisse = CaisseSession(
            agency_id=agency_id,
            opened_by_id=current_user.id,
            status='open'
        )
        db.session.add(new_caisse)
        db.session.commit()
        log_audit("CAISSE_OPENED", "CaisseSession", new_caisse.id, f"Opened caisse for agency {agency_id}")
        trigger_notification("Caisse Ouverte", f"La caisse de l'agence a été ouverte par {current_user.username}.", "success", agency_id=agency_id)
        flash("La caisse a été ouverte avec succès. Les guichetiers peuvent maintenant vendre.", "success")

    # Redirect to teller dashboard after toggle
    if agency_id:
        return redirect(url_for('admin.teller_dashboard', agency_id=agency_id))
    return redirect(url_for('admin.teller_dashboard'))

# === SHIFT MANAGEMENT (Daily Shift Reconciliation - EPIC 10) ===

from app.models import Shift, Parcel, Withdrawal, Booking, Trip, Route, User, Agency, AuditLog, SystemNotification

def aggregate_shift_metrics(agency_id, shift_date):
    start_dt = datetime.combine(shift_date, datetime.min.time())
    end_dt = datetime.combine(shift_date, datetime.max.time())
    
    # Bookings
    bookings_q = Booking.query.filter(
        Booking.booking_date >= start_dt,
        Booking.booking_date <= end_dt,
        Booking.is_deleted == False
    )
    if agency_id:
        bookings_q = bookings_q.join(Trip).join(Route).filter(Route.agency_id == agency_id)
    bookings = bookings_q.all()
    
    tickets_count = len([b for b in bookings if b.status == 'confirmed'])
    tickets_revenue = sum(b.price_paid for b in bookings if b.status == 'confirmed')
    passenger_count = sum(b.num_persons for b in bookings if b.status == 'confirmed')
    cancelled_tickets = len([b for b in bookings if b.status == 'cancelled'])
    
    # Refunds
    refund_amount = sum(b.refund_amount for b in bookings)
    
    # Parcels
    parcels_q = Parcel.query.filter(
        Parcel.created_at >= start_dt,
        Parcel.created_at <= end_dt,
        Parcel.status != 'cancelled'
    )
    if agency_id:
        parcels_q = parcels_q.filter(Parcel.agency_id == agency_id)
    parcels = parcels_q.all()
    
    parcels_count = len(parcels)
    parcels_revenue = sum(p.price for p in parcels)
    
    # Withdrawals
    withdrawals_q = Withdrawal.query.filter(
        Withdrawal.created_at >= start_dt,
        Withdrawal.created_at <= end_dt,
        Withdrawal.status == 'approved'
    )
    if agency_id:
        withdrawals_q = withdrawals_q.filter(Withdrawal.agency_id == agency_id)
    withdrawals = withdrawals_q.all()
    
    withdrawal_amount = sum(w.amount for w in withdrawals)
    
    # Commission and Earnings
    total_revenue = tickets_revenue + parcels_revenue
    commission_amount = 0.0
    agency_earnings = total_revenue - refund_amount
    
    # MoMo and Orange breakdown
    momo_rev = sum(b.price_paid for b in bookings if b.status == 'confirmed' and (b.payment_method == 'momo' or 'momo' in (b.payment_method or '').lower() or 'mobile money' in (b.payment_method or '').lower()))
    orange_rev = sum(b.price_paid for b in bookings if b.status == 'confirmed' and (b.payment_method == 'orange' or 'orange' in (b.payment_method or '').lower()))
    
    momo_rev += sum(p.price for p in parcels if p.payment_method == 'momo')
    orange_rev += sum(p.price for p in parcels if p.payment_method == 'orange')
    
    return {
        'tickets_count': tickets_count,
        'tickets_revenue': tickets_revenue,
        'passenger_count': passenger_count,
        'cancelled_tickets': cancelled_tickets,
        'refund_amount': refund_amount,
        'parcels_count': parcels_count,
        'parcels_revenue': parcels_revenue,
        'withdrawal_amount': withdrawal_amount,
        'total_revenue': total_revenue,
        'commission_amount': commission_amount,
        'agency_earnings': agency_earnings,
        'momo_revenue': momo_rev,
        'orange_revenue': orange_rev
    }

@admin.before_request
def check_and_manage_shifts():
    """Auto-manage shifts on each admin request.
    
    IMPORTANT: This runs before EVERY admin request including login.
    Never raise unhandled exceptions here — wrap everything in try/except
    so that login continues working even if the DB is partially migrated.
    """
    from flask import has_request_context, current_app as _app
    if not has_request_context():
        return
    if not request.endpoint or not request.endpoint.startswith('admin.'):
        return
    # Skip for static files
    if 'static' in request.endpoint:
        return

    try:
        today = datetime.utcnow().date()
        agencies = Agency.query.filter_by(is_deleted=False).all()

        for agency in agencies:
            # 1. Auto-close overdue open shifts
            overdue_shifts = Shift.query.filter(
                Shift.agency_id == agency.id,
                Shift.status == 'open',
                Shift.date < today
            ).all()

            for shift in overdue_shifts:
                try:
                    metrics = aggregate_shift_metrics(shift.agency_id, shift.date)
                    shift.tickets_sold = metrics['tickets_count']
                    shift.tickets_count = metrics['tickets_count']
                    shift.tickets_revenue = metrics['tickets_revenue']
                    shift.total_revenue = metrics['total_revenue']
                    shift.momo_revenue = metrics['momo_revenue']
                    shift.orange_revenue = metrics['orange_revenue']
                    shift.passenger_count = metrics['passenger_count']
                    shift.cancelled_tickets = metrics['cancelled_tickets']
                    shift.parcels_count = metrics['parcels_count']
                    shift.parcels_revenue = metrics['parcels_revenue']
                    shift.refund_amount = metrics['refund_amount']
                    shift.commission_amount = metrics['commission_amount']
                    shift.agency_earnings = metrics['agency_earnings']
                    shift.withdrawal_amount = metrics['withdrawal_amount']
                    shift.status = 'auto_closed'
                    shift.closed_at = datetime.combine(shift.date, datetime.max.time())
                    shift.summary_notes = "Shift closed automatically by System. Admin forgot to close manually."
                    db.session.flush()  # Flush the shift update silently (no auto-close notification spam)
                except Exception as shift_err:
                    db.session.rollback()
                    _app.logger.error(f"[ShiftAutoClose] Failed to close shift {shift.id}: {shift_err}")
                    continue

            # 2. Auto-open today's shift if not exists
            try:
                today_shift = Shift.query.filter_by(
                    agency_id=agency.id,
                    date=today
                ).first()

                if not today_shift:
                    new_shift = Shift(
                        agency_id=agency.id,
                        date=today,
                        status='open',
                        opened_at=datetime.combine(today, datetime.min.time()),
                        tickets_sold=0,
                        tickets_count=0,
                        tickets_revenue=0.0,
                        total_revenue=0.0,
                        momo_revenue=0.0,
                        orange_revenue=0.0,
                        passenger_count=0,
                        cancelled_tickets=0,
                        parcels_count=0,
                        parcels_revenue=0.0,
                        refund_amount=0.0,
                        commission_amount=0.0,
                        agency_earnings=0.0,
                        withdrawal_amount=0.0
                    )
                    db.session.add(new_shift)
                    db.session.flush()
            except Exception as open_err:
                db.session.rollback()
                _app.logger.error(f"[ShiftAutoOpen] Failed for agency {agency.id}: {open_err}")
                continue

        db.session.commit()

    except Exception as e:
        db.session.rollback()
        try:
            from flask import current_app as _ca
            _ca.logger.error(f"[check_and_manage_shifts] Unhandled error: {e}")
        except Exception:
            import logging
            logging.getLogger(__name__).error(f"[check_and_manage_shifts] Unhandled error: {e}")

@admin.route('/admin/shifts', methods=['GET', 'POST'])
@admin.route('/admin/reports', methods=['GET', 'POST'])
@login_required
@admin_required
def shifts():
    check_due_vehicle_restitutions()

    if request.method == 'POST':
        op_date_str = (request.form.get('operation_date') or date.today().strftime('%Y-%m-%d')).strip()
        mission_summary = (request.form.get('mission_summary') or '').strip()
        messages_summary = (request.form.get('messages_summary') or '').strip()
        apartment_summary = (request.form.get('apartment_summary') or '').strip()
        driver_summary = (request.form.get('driver_summary') or '').strip()
        rating_val = request.form.get('rating', 4.9, type=float)
        rep_agency_id = request.form.get('agency_id', type=int) or current_user.agency_id
        notes = (request.form.get('notes') or '').strip()

        summary_text = (
            f"Opérations du {op_date_str} | "
            f"Sorties & Missions VIP: {mission_summary or 'RAS'} | "
            f"Messages: {messages_summary or 'RAS'} | "
            f"Appartements VIP (Tsinga / Face FECAFOOT): {apartment_summary or 'RAS'} | "
            f"Drivers: {driver_summary or 'RAS'} | "
            f"Note VIP: {rating_val:.1f}/5.0"
            + (f" | Notes: {notes}" if notes else "")
        )

        log_audit("DAILY_OPERATION_REPORT", "DailyReport", rep_agency_id or 0, summary_text)
        trigger_notification(
            title=f"📋 Rapport des Opérations du Jour — {op_date_str}",
            message=summary_text,
            type="success",
            agency_id=rep_agency_id,
            category="operations",
            role_target="super_admin"
        )
        flash("Rapport des opérations du jour enregistré avec succès !", "success")
        return redirect(url_for('admin.shifts'))

    agencies = []
    selected_agency = None

    if current_user.role == 'super_admin':
        agencies = Agency.query.filter_by(is_deleted=False).all()
        agency_id_param = request.args.get('agency_id', type=int)
        if agency_id_param:
            selected_agency = Agency.query.get(agency_id_param)
            agency_id = agency_id_param
        else:
            agency_id = None
    else:
        agency_id = current_user.agency_id
        selected_agency = current_user.agency

    today = date.today()
    now_dt = datetime.now()

    # Date & Period for Daily Operations Report
    period = request.args.get('period', 'day').strip()
    date_param = request.args.get('date')
    report_date = today
    if date_param:
        try:
            report_date = datetime.strptime(date_param, '%Y-%m-%d').date()
        except ValueError:
            report_date = today

    # Active shift for current agency
    active_shift = None
    active_metrics = None
    if agency_id:
        active_shift = Shift.query.filter_by(agency_id=agency_id, date=today, status='open').first()
        if active_shift:
            active_metrics = aggregate_shift_metrics(agency_id, today)
    else:
        active_metrics = aggregate_shift_metrics(None, today)

    # ── PILLAR 1: Sorties & Missions de Flotte VIP ──
    b_query = Booking.query.filter_by(is_deleted=False)
    if current_user.role != 'super_admin':
        trip_ids_q = db.session.query(Trip.id).join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False)
        b_query = b_query.filter(Booking.trip_id.in_(trip_ids_q))
    elif agency_id:
        trip_ids_q = db.session.query(Trip.id).join(Route).filter(Route.agency_id == agency_id, Trip.is_deleted == False)
        b_query = b_query.filter(Booking.trip_id.in_(trip_ids_q))

    all_bookings = b_query.order_by(Booking.booking_date.desc().nulls_last()).all()

    def _is_booking_on_date(b, target_d):
        if b.booking_date and b.booking_date.date() == target_d:
            return True
        if b.trip and b.trip.departure_time and b.trip.arrival_time:
            if b.trip.departure_time.date() <= target_d <= b.trip.arrival_time.date():
                return True
        elif b.trip and b.trip.departure_time and b.trip.departure_time.date() == target_d:
            return True
        return False

    today_bookings = [b for b in all_bookings if _is_booking_on_date(b, report_date)]

    if period == 'day':
        report_bookings = today_bookings if today_bookings else all_bookings
        is_today_fallback = (len(today_bookings) == 0 and len(all_bookings) > 0)
    elif period == 'week':
        cutoff_w = report_date - timedelta(days=6)
        report_bookings = [
            b for b in all_bookings
            if (b.booking_date and cutoff_w <= b.booking_date.date() <= report_date)
            or (b.trip and b.trip.departure_time and cutoff_w <= b.trip.departure_time.date() <= report_date + timedelta(days=7))
        ]
        is_today_fallback = False
    elif period == 'month':
        cutoff_m = report_date - timedelta(days=29)
        report_bookings = [
            b for b in all_bookings
            if (b.booking_date and cutoff_m <= b.booking_date.date() <= report_date)
            or (b.trip and b.trip.departure_time and cutoff_m <= b.trip.departure_time.date() <= report_date + timedelta(days=30))
        ]
        is_today_fallback = False
    else:
        report_bookings = all_bookings
        is_today_fallback = False

    cars_out_count = sum(
        1 for b in report_bookings
        if b.status != 'cancelled' and b.trip and b.trip.status in ['scheduled', 'departed', 'boarding']
    )
    missions_confirmed_count = sum(1 for b in report_bookings if b.status == 'confirmed')
    restitutions_due_count = sum(
        1 for b in report_bookings
        if b.status != 'cancelled' and b.trip and b.trip.arrival_time and b.trip.arrival_time <= now_dt and b.trip.status in ['scheduled', 'departed', 'boarding']
    )
    missions_revenue = sum(
        float(b.price_paid if (b.price_paid and b.price_paid > 0) else (b.trip.price if b.trip else 0))
        for b in report_bookings if b.status != 'cancelled'
    )

    # ── PILLAR 2: Messages & Chat Privé 3M ──
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    chat_threads = []
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chat_threads = [c for c in exp_db.get('chats', []) if not c.get('mergedInto')]
        except Exception as e:
            current_app.logger.warning(f"Error reading chats in reports: {e}")

    total_chats = len(chat_threads)
    unread_chats_count = sum(int(c.get('unreadAdmin', 0) or 0) for c in chat_threads)
    total_messages_count = sum(len(c.get('messages', [])) for c in chat_threads)

    # ── PILLAR 3: Appartements VIP (/admin/locations) ──
    apartments_list = Apartment.query.filter_by(is_deleted=False).order_by(Apartment.id.asc()).all()
    apartments_total = len(apartments_list)
    apartments_available = sum(1 for a in apartments_list if a.status == 'Disponible')
    apartments_occupied = sum(1 for a in apartments_list if a.status in ['Occupé', 'Réservé'])

    # ── PILLAR 4: Chauffeurs VIP (Drivers) ──
    if current_user.role == 'super_admin' and not agency_id:
        drivers_list = Driver.query.filter_by(is_deleted=False).order_by(Driver.id.asc()).all()
    else:
        target_aid = agency_id or current_user.agency_id
        drivers_list = Driver.query.filter_by(agency_id=target_aid, is_deleted=False).order_by(Driver.id.asc()).all()

    driver_missions = {}
    for drv in drivers_list:
        latest_trip = Trip.query.filter_by(driver_id=drv.id, is_deleted=False).order_by(Trip.departure_time.desc()).first()
        driver_missions[drv.id] = latest_trip

    drivers_total = len(drivers_list)
    drivers_active_count = sum(1 for d in drivers_list if (d.status or 'available').lower() in ['available', 'active', 'on_trip'])
    drivers_avg_rating = round(sum((d.rating or 5.0) for d in drivers_list) / len(drivers_list), 1) if drivers_list else 5.0

    # Build filter query for historical shift list
    query = Shift.query
    if current_user.role == 'super_admin':
        if agency_id:
            query = query.filter(Shift.agency_id == agency_id)
    else:
        query = query.filter(Shift.agency_id == agency_id)

    status_param = request.args.get('status')
    if status_param:
        query = query.filter(Shift.status == status_param)

    if date_param:
        try:
            parsed_date = datetime.strptime(date_param, '%Y-%m-%d').date()
            query = query.filter(Shift.date == parsed_date)
        except ValueError:
            pass

    month_param = request.args.get('month', type=int)
    if month_param:
        query = query.filter(db.extract('month', Shift.date) == month_param)

    year_param = request.args.get('year', type=int)
    if year_param:
        query = query.filter(db.extract('year', Shift.date) == year_param)

    past_shifts = query.order_by(Shift.date.desc(), Shift.opened_at.desc()).all()
    daily_reports = AuditLog.query.filter_by(action='DAILY_OPERATION_REPORT').order_by(AuditLog.id.desc()).limit(10).all()
    years = [today.year - i for i in range(5)]

    return render_template(
        'admin/shifts.html',
        active_shift=active_shift,
        active_metrics=active_metrics,
        past_shifts=past_shifts,
        daily_reports=daily_reports,
        agencies=agencies,
        selected_agency=selected_agency,
        years=years,
        selected_status=status_param,
        selected_date=date_param,
        selected_month=month_param,
        selected_year=year_param,
        now=now_dt,
        report_date=report_date,
        period=period,
        is_today_fallback=is_today_fallback,
        report_bookings=report_bookings,
        today_bookings_count=len(today_bookings),
        cars_out_count=cars_out_count,
        missions_confirmed_count=missions_confirmed_count,
        restitutions_due_count=restitutions_due_count,
        missions_revenue=missions_revenue,
        chat_threads=chat_threads,
        total_chats=total_chats,
        unread_chats_count=unread_chats_count,
        total_messages_count=total_messages_count,
        apartments_list=apartments_list,
        apartments_total=apartments_total,
        apartments_available=apartments_available,
        apartments_occupied=apartments_occupied,
        drivers_list=drivers_list,
        driver_missions=driver_missions,
        drivers_total=drivers_total,
        drivers_active_count=drivers_active_count,
        drivers_avg_rating=drivers_avg_rating
    )

@admin.route('/admin/shifts/open', methods=['POST'])
@login_required
@admin_required
def open_shift():
    agency_id = request.form.get('agency_id', type=int) if current_user.role == 'super_admin' else current_user.agency_id
    if current_user.role == 'super_admin' and not agency_id:
        flash("Veuillez sélectionner une agence.", "danger")
        return redirect(url_for('admin.shifts'))
        
    today = datetime.utcnow().date()
    existing = Shift.query.filter_by(agency_id=agency_id, date=today).first()
    if existing:
        if existing.status == 'open':
            flash("Un quart de travail (shift) est déjà ouvert pour cette agence.", "warning")
        else:
            flash(f"Le shift d'aujourd'hui est déjà dans l'état: {existing.status}.", "info")
        return redirect(url_for('admin.shifts', agency_id=agency_id))
        
    shift = Shift(
        agency_id=agency_id,
        date=today,
        opened_by_id=current_user.id,
        status='open',
        opened_at=datetime.utcnow(),
        tickets_sold=0,
        tickets_count=0,
        tickets_revenue=0.0,
        total_revenue=0.0,
        momo_revenue=0.0,
        orange_revenue=0.0,
        passenger_count=0,
        cancelled_tickets=0,
        parcels_count=0,
        parcels_revenue=0.0,
        refund_amount=0.0,
        commission_amount=0.0,
        agency_earnings=0.0,
        withdrawal_amount=0.0
    )
    db.session.add(shift)
    db.session.commit()
    
    log_audit("SHIFT_OPENED", "Shift", shift.id, f"Shift manually opened by {current_user.username} for agency {agency_id}")
    agency = Agency.query.get(agency_id)
    # Notify agency admin that shift is open
    trigger_notification(
        title="🟢 Shift Ouvert",
        message=f"Le shift du {today.strftime('%d/%m/%Y')} a été ouvert pour votre agence. Vous pouvez commencer à enregistrer des transactions.",
        type="success", category='shift', role_target='admin_agence',
        agency_id=agency_id
    )
    flash("Le quart de travail (shift) a été ouvert avec succès.", "success")
    return redirect(url_for('admin.shifts', agency_id=agency_id))

@admin.route('/admin/shifts/close', methods=['POST'])
@login_required
@admin_required
def close_shift():
    agency_id = request.form.get('agency_id', type=int) if current_user.role == 'super_admin' else current_user.agency_id
    if current_user.role == 'super_admin' and not agency_id:
        flash("Veuillez spécifier une agence.", "danger")
        return redirect(url_for('admin.shifts'))
        
    today = datetime.utcnow().date()
    shift = Shift.query.filter_by(agency_id=agency_id, date=today, status='open').first()
    if not shift:
        flash("Aucun quart de travail (shift) ouvert trouvé pour aujourd'hui.", "danger")
        return redirect(url_for('admin.shifts', agency_id=agency_id))
        
    metrics = aggregate_shift_metrics(agency_id, today)
    
    # Save metrics
    shift.tickets_sold = metrics['tickets_count']
    shift.tickets_count = metrics['tickets_count']
    shift.tickets_revenue = metrics['tickets_revenue']
    shift.total_revenue = metrics['total_revenue']
    shift.momo_revenue = metrics['momo_revenue']
    shift.orange_revenue = metrics['orange_revenue']
    shift.passenger_count = metrics['passenger_count']
    shift.cancelled_tickets = metrics['cancelled_tickets']
    shift.parcels_count = metrics['parcels_count']
    shift.parcels_revenue = metrics['parcels_revenue']
    shift.refund_amount = metrics['refund_amount']
    shift.commission_amount = metrics['commission_amount']
    shift.agency_earnings = metrics['agency_earnings']
    shift.withdrawal_amount = metrics['withdrawal_amount']
    shift.summary_notes = request.form.get('summary_notes')
    
    # Close shift
    shift.status = 'closed'
    shift.closed_at = datetime.utcnow()
    shift.closed_by_id = current_user.id
    
    db.session.commit()
    
    log_audit("SHIFT_CLOSED", "Shift", shift.id, f"Shift manually closed. Total Rev: {shift.total_revenue}, Tickets: {shift.tickets_count}")
    # Calculate Cash
    cash_revenue = shift.total_revenue - (shift.momo_revenue + shift.orange_revenue)
    
    # Notify Super Admin: shift submitted
    agency_name = shift.agency.name if shift.agency else f"Agence #{agency_id}"
    trigger_notification(
        title="📄 Rapport de Caisse Soumis",
        message=f"L'agence '{agency_name}' a clôturé sa caisse du {today.strftime('%d/%m/%Y')}.\nRecette Nette : {shift.agency_earnings:,.0f} FCFA\nBillets : {shift.tickets_count} | Colis : {shift.parcels_count}\nEspèces : {cash_revenue:,.0f} FCFA | MoMo : {shift.momo_revenue:,.0f} FCFA | OM : {shift.orange_revenue:,.0f} FCFA.",
        type="success", category='shift_admin', role_target='super_admin',
        agency_id=agency_id
    )
    # Notify agency admin: confirmation
    trigger_notification(
        title="✅ Caisse Clôturée",
        message=f"Votre caisse du {today.strftime('%d/%m/%Y')} a été clôturée. Recette nette : {shift.agency_earnings:,.0f} FCFA (Espèces: {cash_revenue:,.0f} FCFA).",
        type="success", category='shift', role_target='admin_agence',
        agency_id=agency_id
    )
    flash(f"Shift clôturé avec succès. Recette totale : {shift.total_revenue} FCFA.", "success")
    return redirect(url_for('admin.shifts', agency_id=agency_id))

@admin.route('/admin/shifts/<int:shift_id>')
@login_required
@admin_required
def shift_detail(shift_id):
    shift = Shift.query.get_or_404(shift_id)
    if current_user.role != 'super_admin' and shift.agency_id != current_user.agency_id:
        flash("Accès refusé.", "danger")
        return redirect(url_for('admin.shifts'))
        
    # Get the metrics for this shift's day
    start_dt = datetime.combine(shift.date, datetime.min.time())
    end_dt = datetime.combine(shift.date, datetime.max.time())
    
    # Fetch lists of activity elements
    bookings_q = Booking.query.filter(
        Booking.booking_date >= start_dt,
        Booking.booking_date <= end_dt,
        Booking.is_deleted == False
    )
    if shift.agency_id:
        bookings_q = bookings_q.join(Trip).join(Route).filter(Route.agency_id == shift.agency_id)
    bookings = bookings_q.order_by(Booking.booking_date.asc().nulls_last()).all()
    
    parcels_q = Parcel.query.filter(
        Parcel.created_at >= start_dt,
        Parcel.created_at <= end_dt
    )
    if shift.agency_id:
        parcels_q = parcels_q.filter(Parcel.agency_id == shift.agency_id)
    parcels = parcels_q.order_by(Parcel.created_at.asc()).all()
    
    withdrawals_q = Withdrawal.query.filter(
        Withdrawal.created_at >= start_dt,
        Withdrawal.created_at <= end_dt
    )
    if shift.agency_id:
        withdrawals_q = withdrawals_q.filter(Withdrawal.agency_id == shift.agency_id)
    withdrawals = withdrawals_q.order_by(Withdrawal.created_at.asc()).all()
    
    logs_q = AuditLog.query.filter(
        AuditLog.created_at >= start_dt,
        AuditLog.created_at <= end_dt
    )
    if shift.agency_id:
        logs_q = logs_q.join(User).filter(User.agency_id == shift.agency_id)
    logs = logs_q.order_by(AuditLog.created_at.asc()).all()
    
    if shift.status == 'open':
        metrics = aggregate_shift_metrics(shift.agency_id, shift.date)
    else:
        metrics = {
            'tickets_count': shift.tickets_count,
            'tickets_revenue': shift.tickets_revenue,
            'passenger_count': shift.passenger_count,
            'cancelled_tickets': shift.cancelled_tickets,
            'refund_amount': shift.refund_amount,
            'parcels_count': shift.parcels_count,
            'parcels_revenue': shift.parcels_revenue,
            'withdrawal_amount': shift.withdrawal_amount,
            'total_revenue': shift.total_revenue,
            'commission_amount': shift.commission_amount,
            'agency_earnings': shift.agency_earnings,
            'momo_revenue': shift.momo_revenue,
            'orange_revenue': shift.orange_revenue
        }
        
    return render_template(
        'admin/shift_detail.html',
        shift=shift,
        bookings=bookings,
        parcels=parcels,
        withdrawals=withdrawals,
        logs=logs,
        metrics=metrics
    )

@admin.route('/admin/shifts/<int:shift_id>/review', methods=['POST'])
@login_required
@admin_required
def review_shift(shift_id):
    if current_user.role != 'super_admin':
        flash("Accès réservé au Super Administrateur.", "danger")
        return redirect(url_for('admin.shifts'))
        
    shift = Shift.query.get_or_404(shift_id)
    notes = request.form.get('notes')
    
    shift.status = 'reviewed'
    shift.reviewed_by_id = current_user.id
    
    if notes:
        existing_notes = shift.summary_notes or ""
        shift.summary_notes = f"{existing_notes}\n\n[Rapport validé par le Super Admin ({current_user.username}) le {datetime.utcnow().strftime('%d/%m/%Y')}]: {notes}"
        
    db.session.commit()
    
    log_audit("SHIFT_REVIEWED", "Shift", shift.id, f"Shift reviewed and validated by {current_user.username}")
    # Notify agency admin that their shift was reviewed
    trigger_notification(
        title="✅ Shift Validé par le Super Admin",
        message=f"Votre rapport de shift du {shift.date.strftime('%d/%m/%Y')} a été validé par {current_user.username}.",
        type="success", category='shift', role_target='admin_agence',
        agency_id=shift.agency_id
    )
    flash("Le rapport de shift a été validé et marqué comme révisé.", "success")
    return redirect(url_for('admin.shift_detail', shift_id=shift.id))

@admin.route('/admin/shifts/<int:shift_id>/reopen', methods=['POST'])
@login_required
@admin_required
def reopen_shift(shift_id):
    if current_user.role != 'super_admin':
        flash("Accès réservé au Super Administrateur.", "danger")
        return redirect(url_for('admin.shifts'))
        
    shift = Shift.query.get_or_404(shift_id)
    
    shift.status = 'open'
    shift.closed_at = None
    shift.closed_by_id = None
    shift.reviewed_by_id = None
    
    db.session.commit()
    
    log_audit("SHIFT_REOPENED", "Shift", shift.id, f"Shift reopened by {current_user.username}")
    # Notify agency admin: shift was reopened
    trigger_notification(
        title="🔄 Shift Réouvert",
        message=f"Votre shift du {shift.date.strftime('%d/%m/%Y')} a été réouvert par {current_user.username}. Vous pouvez apporter des corrections.",
        type="info", category='shift', role_target='admin_agence',
        agency_id=shift.agency_id
    )
    flash("Le shift a été réouvert avec succès.", "success")
    return redirect(url_for('admin.shift_detail', shift_id=shift.id))

@admin.route('/admin/shifts/<int:shift_id>/export/csv')
@login_required
@admin_required
def export_shift_csv(shift_id):
    shift = Shift.query.get_or_404(shift_id)
    if current_user.role != 'super_admin' and shift.agency_id != current_user.agency_id:
        flash("Accès refusé.", "danger")
        return redirect(url_for('admin.shifts'))
        
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    
    writer.writerow(["RAPPORT DE SHIFT 3M SERVICES"])
    writer.writerow([])
    writer.writerow(["ID du Shift", shift.id])
    writer.writerow(["Date du Shift", shift.date.strftime('%d/%m/%Y')])
    writer.writerow(["Agence", shift.agency.name if shift.agency else "Globale"])
    writer.writerow(["Statut", shift.status.upper()])
    writer.writerow(["Ouvert par", shift.opened_by.username if shift.opened_by else "Système"])
    writer.writerow(["Ouvert le", shift.opened_at.strftime('%d/%m/%Y %H:%M:%S')])
    writer.writerow(["Fermé par", shift.closed_by.username if shift.closed_by else ("Système" if shift.status == 'auto_closed' else "-")])
    writer.writerow(["Fermé le", shift.closed_at.strftime('%d/%m/%Y %H:%M:%S') if shift.closed_at else "-"])
    writer.writerow(["Validé par", shift.reviewed_by.username if shift.reviewed_by else "-"])
    writer.writerow([])
    writer.writerow(["METRIQUES DE VENTES & TRANSACTIONS"])
    writer.writerow(["Tickets vendus", shift.tickets_count])
    writer.writerow(["Chiffre d'Affaires Tickets (FCFA)", shift.tickets_revenue])
    writer.writerow(["Parcelles / Colis envoyés", shift.parcels_count])
    writer.writerow(["Chiffre d'Affaires Colis (FCFA)", shift.parcels_revenue])
    writer.writerow(["Remboursements effectués (FCFA)", shift.refund_amount])
    writer.writerow(["Retraits effectués (FCFA)", shift.withdrawal_amount])
    writer.writerow(["Chiffre d'Affaires Total (FCFA)", shift.total_revenue])
    writer.writerow(["Gains Net Agence (FCFA)", shift.agency_earnings])
    writer.writerow(["Revenus MTN Mobile Money (FCFA)", shift.momo_revenue])
    writer.writerow(["Revenus Orange Money (FCFA)", shift.orange_revenue])
    writer.writerow(["Passagers embarqués", shift.passenger_count])
    writer.writerow(["Tickets annulés", shift.cancelled_tickets])
    writer.writerow([])
    writer.writerow(["Notes / Réconciliation", shift.summary_notes or "Aucune note."])
    
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = f"attachment; filename=shift_{shift.id}_{shift.date.strftime('%Y%m%d')}_report.csv"
    output.headers["Content-type"] = "text/csv"
    return output

@admin.route('/admin/shifts/<int:shift_id>/export/pdf')
@login_required
@admin_required
def export_shift_pdf(shift_id):
    shift = Shift.query.get_or_404(shift_id)
    if current_user.role != 'super_admin' and shift.agency_id != current_user.agency_id:
        flash("Accès refusé.", "danger")
        return redirect(url_for('admin.shifts'))
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    draw_pdf_header(p, "3M SERVICES — RAPPORT DE SHIFT DETAILLE")
    
    p.setFillColorRGB(0, 0, 0)
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, 700, "INFORMATIONS GENERALES")
    p.setFont("Helvetica", 10)
    p.drawString(60, 680, f"ID du Shift : #{shift.id}")
    p.drawString(60, 665, f"Date : {shift.date.strftime('%d/%m/%Y')}")
    p.drawString(60, 650, f"Agence : {shift.agency.name if shift.agency else 'Globale'}")
    p.drawString(60, 635, f"Statut : {shift.status.upper()}")
    p.drawString(60, 620, f"Ouvert le : {shift.opened_at.strftime('%d/%m/%Y à %H:%M:%S')} ({shift.opened_by.username if shift.opened_by else 'Système'})")
    p.drawString(60, 605, f"Fermé le : {shift.closed_at.strftime('%d/%m/%Y à %H:%M:%S') if shift.closed_at else 'Active'} ({shift.closed_by.username if shift.closed_by else ('Système' if shift.status == 'auto_closed' else '-')})")
    
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, 560, "STATISTIQUES DE L'ACTIVITE")
    p.setFont("Helvetica", 10)
    p.drawString(60, 540, f"Tickets vendus : {shift.tickets_count}")
    p.drawString(60, 525, f"Passagers embarqués : {shift.passenger_count}")
    p.drawString(60, 510, f"Colis / Colis envoyés : {shift.parcels_count}")
    p.drawString(60, 495, f"Tickets annulés : {shift.cancelled_tickets}")
    
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, 450, "BREAKDOWN FINANCIER RECONCILIE")
    p.setFont("Helvetica", 10)
    p.drawString(60, 430, f"Recettes Tickets : {shift.tickets_revenue:,.0f} FCFA")
    p.drawString(60, 415, f"Recettes Colis / Parcels : {shift.parcels_revenue:,.0f} FCFA")
    p.drawString(60, 400, f"Remboursements : {shift.refund_amount:,.0f} FCFA")
    p.drawString(60, 385, f"Retraits Agence : {shift.withdrawal_amount:,.0f} FCFA")
    p.setStrokeColorRGB(0.7, 0.7, 0.7)
    p.line(55, 375, 300, 375)
    p.drawString(60, 360, f"Chiffre d'Affaires Total : {shift.total_revenue:,.0f} FCFA")
    p.setFont("Helvetica-Bold", 10)
    p.drawString(60, 345, f"Gains Net Agence : {shift.agency_earnings:,.0f} FCFA")
    p.setFont("Helvetica", 10)
    p.drawString(60, 330, f"Payé par MTN MoMo : {shift.momo_revenue:,.0f} FCFA")
    p.drawString(60, 315, f"Payé par Orange Money : {shift.orange_revenue:,.0f} FCFA")
    
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, 250, "NOTES DE CLÔTURE ET DE VALIDATION")
    p.setFont("Helvetica-Oblique", 10)
    
    notes = shift.summary_notes or "Aucune note."
    y_pos = 230
    for line in notes.split('\n'):
        if len(line) > 80:
            p.drawString(60, y_pos, line[:80])
            y_pos -= 15
            p.drawString(60, y_pos, line[80:160])
        else:
            p.drawString(60, y_pos, line)
        y_pos -= 15
        if y_pos < 50:
            break
            
    p.showPage()
    p.save()
    
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"shift_{shift.id}_report.pdf", mimetype='application/pdf')


# === EXPORTS FOR CLIENTS, FLEET, DRIVERS, ROUTES, AND BOOKINGS ===

from app.models import Bus, Driver, Route, Booking

# 1. CLIENTS EXPORTS
@admin.route('/admin/clients/export/csv')
@login_required
@admin_required
def export_clients_csv():
    if current_user.role == 'super_admin':
        clients = User.query.filter_by(role='client').all()
    else:
        # Clients who have booked at least one trip with this agency
        clients = User.query.filter_by(role='client').join(Booking).join(Trip).join(Route).filter(Route.agency_id == current_user.agency_id).all()
        
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(["ID", "NOM D'UTILISATEUR", "NOM REEL", "EMAIL", "TELEPHONE", "MOMO NUMBER", "ORANGE NUMBER", "LANGUE", "PAIEMENT PREFERE", "DATE D'INSCRIPTION"])
    
    for c in clients:
        writer.writerow([
            c.id,
            c.username,
            c.real_name or '',
            c.email,
            c.phone or '',
            c.momo_number or '',
            c.orange_number or '',
            c.language or 'fr',
            c.preferred_payment_method or '',
            c.created_at.strftime('%d/%m/%Y') if c.created_at else ''
        ])
        
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = "attachment; filename=clients_list.csv"
    output.headers["Content-type"] = "text/csv"
    return output


@admin.route('/admin/clients/export/pdf')
@login_required
@admin_required
def export_clients_pdf():
    if current_user.role == 'super_admin':
        clients = User.query.filter_by(role='client').all()
    else:
        clients = User.query.filter_by(role='client').join(Booking).join(Trip).join(Route).filter(Route.agency_id == current_user.agency_id).all()
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    # Title
    draw_pdf_header(p, "3M SERVICES — LISTE DES CLIENTS")
    
    # Headers
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "ID")
    p.drawString(90, 715, "Nom d'utilisateur")
    p.drawString(200, 715, "Nom Réel")
    p.drawString(320, 715, "Email")
    p.drawString(450, 715, "Téléphone")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 9)
    for c in clients:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "ID")
            p.drawString(90, 750, "Nom d'utilisateur")
            p.drawString(200, 750, "Nom Réel")
            p.drawString(320, 750, "Email")
            p.drawString(450, 750, "Téléphone")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 9)
            y = 720
            
        p.drawString(50, y, str(c.id))
        p.drawString(90, y, c.username[:20])
        p.drawString(200, y, (c.real_name or '')[:20])
        p.drawString(320, y, c.email[:25])
        p.drawString(450, y, (c.phone or '')[:15])
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name="clients_list.pdf", mimetype='application/pdf')


# 2. FLOTTE (BUS) EXPORTS
@admin.route('/admin/buses/export/csv')
@login_required
@admin_required
def export_buses_csv():
    if current_user.role == 'super_admin':
        buses = Bus.query.filter_by(is_deleted=False).all()
    else:
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(["ID", "IMMATRICULATION", "MARQUE", "MODELE", "CAPACITE", "STATUT", "CHAUFFEUR ASSIGNE", "AGENCE"])
    
    for b in buses:
        writer.writerow([
            b.id,
            b.bus_number,
            b.brand or '',
            b.model,
            b.capacity,
            b.status,
            b.driver_name or '',
            b.agency.name if b.agency else ''
        ])
        
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = "attachment; filename=fleet_list.csv"
    output.headers["Content-type"] = "text/csv"
    return output


@admin.route('/admin/buses/export/pdf')
@login_required
@admin_required
def export_buses_pdf():
    if current_user.role == 'super_admin':
        buses = Bus.query.filter_by(is_deleted=False).all()
    else:
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    draw_pdf_header(p, "3M SERVICES — FLOTTE DE BUS")
    
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "ID")
    p.drawString(80, 715, "Immatriculation")
    p.drawString(180, 715, "Marque / Modèle")
    p.drawString(300, 715, "Capacité")
    p.drawString(360, 715, "Chauffeur")
    p.drawString(460, 715, "Statut")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 9)
    for b in buses:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "ID")
            p.drawString(80, 750, "Immatriculation")
            p.drawString(180, 750, "Marque / Modèle")
            p.drawString(300, 750, "Capacité")
            p.drawString(360, 750, "Chauffeur")
            p.drawString(460, 750, "Statut")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 9)
            y = 720
            
        p.drawString(50, y, str(b.id))
        p.drawString(80, y, b.bus_number)
        p.drawString(180, y, f"{b.brand or ''} {b.model}"[:20])
        p.drawString(300, y, f"{b.capacity} places")
        p.drawString(360, y, (b.driver_name or '')[:20])
        p.drawString(460, y, b.status)
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name="fleet_list.pdf", mimetype='application/pdf')


# 3. CHAUFFEURS (DRIVERS) EXPORTS
@admin.route('/admin/drivers/export/csv')
@login_required
@admin_required
def export_drivers_csv():
    if current_user.role == 'super_admin':
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        
    try:
        import csv
        from io import StringIO
        from flask import make_response
        
        f = StringIO()
        writer = csv.writer(f)
        writer.writerow(["ID", "NOM COMPLET", "TELEPHONE", "PERMIS DE CONDUIRE", "EXPIRATION PERMIS", "STATUT", "BUS ASSIGNE", "AGENCE"])
        
        for d in drivers:
            writer.writerow([
                d.id,
                d.name,
                d.phone or '',
                d.license_number,
                d.license_expiration.strftime('%d/%m/%Y') if d.license_expiration else '',
                d.status,
                d.current_bus.bus_number if d.current_bus else '',
                d.agency.name if d.agency else ''
            ])
            
        output = make_response(f.getvalue())
        output.headers["Content-Disposition"] = "attachment; filename=drivers_list.csv"
        output.headers["Content-type"] = "text/csv"
        return output
    except Exception as e:
        import logging
        logging.error(f"Error exporting drivers to CSV: {e}")
        flash("Erreur lors de l'export CSV.", "danger")
        return redirect(url_for('admin.drivers'))


@admin.route('/admin/drivers/export/pdf')
@login_required
@admin_required
def export_drivers_pdf():
    if current_user.role == 'super_admin':
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    draw_pdf_header(p, "3M SERVICES — CONVOYEURS / CHAUFFEURS")
    
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "ID")
    p.drawString(80, 715, "Nom complet")
    p.drawString(200, 715, "Téléphone")
    p.drawString(300, 715, "N° Permis")
    p.drawString(400, 715, "Bus assigné")
    p.drawString(480, 715, "Statut")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 9)
    for d in drivers:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "ID")
            p.drawString(80, 750, "Nom complet")
            p.drawString(200, 750, "Téléphone")
            p.drawString(300, 750, "N° Permis")
            p.drawString(400, 750, "Bus assigné")
            p.drawString(480, 750, "Statut")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 9)
            y = 720
            
        p.drawString(50, y, str(d.id))
        p.drawString(80, y, d.name[:25])
        p.drawString(200, y, d.phone or '-')
        p.drawString(300, y, d.license_number)
        p.drawString(400, y, d.current_bus.bus_number if d.current_bus else 'Non assigné')
        p.drawString(480, y, d.status or 'Active')
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name="drivers_list.pdf", mimetype='application/pdf')


# 4. LIGNES (ROUTES) EXPORTS
@admin.route('/admin/routes/export/csv')
@login_required
@admin_required
def export_routes_csv():
    filter_val = request.args.get('filter', 'all')
    if current_user.role == 'super_admin':
        query = Route.query.filter_by(is_deleted=False)
    else:
        query = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False)

    if filter_val in ['day', 'week', 'month']:
        today = date.today()
        if filter_val == 'day':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'week':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today + timedelta(days=6), datetime.max.time())
        elif filter_val == 'month':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today + timedelta(days=29), datetime.max.time())
            
        query = query.join(Trip).filter(
            Trip.departure_time.between(start_dt, end_dt),
            Trip.is_deleted == False
        ).distinct()

    routes = query.all()
        
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(["ID", "VILLE DE DEPART", "VILLE D'ARRIVEE", "DISTANCE (KM)", "DUREE ESTIMEE", "TARIF DE BASE (FCFA)", "AGENCE"])
    
    for r in routes:
        writer.writerow([
            r.id,
            r.origin,
            r.destination,
            r.distance or '',
            r.duration or '',
            r.base_price,
            r.agency.name if r.agency else ''
        ])
        
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = "attachment; filename=routes_list.csv"
    output.headers["Content-type"] = "text/csv"
    return output


@admin.route('/admin/routes/export/pdf')
@login_required
@admin_required
def export_routes_pdf():
    filter_val = request.args.get('filter', 'all')
    if current_user.role == 'super_admin':
        query = Route.query.filter_by(is_deleted=False)
    else:
        query = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False)

    if filter_val in ['day', 'week', 'month']:
        today = date.today()
        if filter_val == 'day':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'week':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today + timedelta(days=6), datetime.max.time())
        elif filter_val == 'month':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today + timedelta(days=29), datetime.max.time())
            
        query = query.join(Trip).filter(
            Trip.departure_time.between(start_dt, end_dt),
            Trip.is_deleted == False
        ).distinct()

    routes = query.all()
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    draw_pdf_header(p, "3M SERVICES — LIGNES DE TRANSPORT")
    
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "ID")
    p.drawString(80, 715, "Origine")
    p.drawString(200, 715, "Destination")
    p.drawString(320, 715, "Distance")
    p.drawString(390, 715, "Durée")
    p.drawString(460, 715, "Tarif de base")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 9)
    for r in routes:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "ID")
            p.drawString(80, 750, "Origine")
            p.drawString(200, 750, "Destination")
            p.drawString(320, 750, "Distance")
            p.drawString(390, 750, "Durée")
            p.drawString(460, 750, "Tarif de base")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 9)
            y = 720
            
        p.drawString(50, y, str(r.id))
        p.drawString(80, y, r.origin)
        p.drawString(200, y, r.destination)
        p.drawString(320, y, f"{r.distance or '-'} km")
        p.drawString(390, y, r.duration or '-')
        price_display = f"{int(r.base_price)} FCFA" if r.base_price is not None else "Aucun"
        p.drawString(460, y, price_display)
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name="routes_list.pdf", mimetype='application/pdf')


# 5. RESERVATIONS (BOOKINGS) EXPORTS
@admin.route('/admin/bookings/export/csv')
@login_required
@admin_required
def export_bookings_csv():
    filter_val = request.args.get('filter', 'all')
    if current_user.role == 'super_admin':
        query = Booking.query.filter_by(is_deleted=False)
    else:
        query = Booking.query.join(Trip).join(Route).filter(Route.agency_id == current_user.agency_id, Booking.is_deleted == False)

    if filter_val in ['day', 'week', 'month']:
        today = date.today()
        if filter_val == 'day':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'week':
            start_dt = datetime.combine(today - timedelta(days=6), datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'month':
            start_dt = datetime.combine(today - timedelta(days=29), datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
            
        query = query.filter(Booking.booking_date.between(start_dt, end_dt))

    bookings = query.all()
        
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(["ID", "REF MISSION VIP", "CLIENT VIP", "MISSION / TRAJET", "VEHICULE VIP", "CHAUFFEUR VIP", "FORMULE / FORFAIT", "MONTANT TOTAL (FCFA)", "MODE PAIEMENT", "STATUT REGLEMENT", "STATUT MISSION", "DATE RESERVATION"])
    
    for b in bookings:
        veh = f"{b.trip.bus.brand} {b.trip.bus.model} ({b.trip.bus.bus_number})" if b.trip and b.trip.bus else ''
        chauffeur = (b.trip.driver.name if (b.trip and b.trip.driver) else (b.trip.bus.driver_name if (b.trip and b.trip.bus) else 'Chauffeur VIP Dédié')) if b.trip else ''
        writer.writerow([
            b.id,
            b.booking_code or f"3M-MIS-{b.id:04d}",
            b.passenger_name or (b.user.username if b.user else ''),
            f"{b.trip.route.origin} -> {b.trip.route.destination} ({b.trip.departure_time.strftime('%d/%m %H:%M')})" if b.trip and b.trip.route else '',
            veh,
            chauffeur,
            b.seat_number or 'Avec Chauffeur VIP',
            b.price_paid,
            b.payment_method or '',
            b.payment_status or '',
            b.status,
            b.booking_date.strftime('%d/%m/%Y %H:%M') if b.booking_date else ''
        ])
        
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = f"attachment; filename=missions_vip_{filter_val}.csv"
    output.headers["Content-type"] = "text/csv; charset=utf-8"
    return output


@admin.route('/admin/bookings/export/pdf')
@login_required
@admin_required
def export_bookings_pdf():
    filter_val = request.args.get('filter', 'all')
    if current_user.role == 'super_admin':
        query = Booking.query.filter_by(is_deleted=False)
    else:
        query = Booking.query.join(Trip).join(Route).filter(Route.agency_id == current_user.agency_id, Booking.is_deleted == False)

    if filter_val in ['day', 'week', 'month']:
        today = date.today()
        if filter_val == 'day':
            start_dt = datetime.combine(today, datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'week':
            start_dt = datetime.combine(today - timedelta(days=6), datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
        elif filter_val == 'month':
            start_dt = datetime.combine(today - timedelta(days=29), datetime.min.time())
            end_dt = datetime.combine(today, datetime.max.time())
            
        query = query.filter(Booking.booking_date.between(start_dt, end_dt))

    bookings = query.all()
        
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    draw_pdf_header(p, "3M SERVICES — SORTIES & MISSIONS DE FLOTTE VIP")
    
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "Réf Mission")
    p.drawString(130, 715, "Client VIP")
    p.drawString(240, 715, "Mission / Trajet")
    p.drawString(380, 715, "Forfait")
    p.drawString(420, 715, "Tarif")
    p.drawString(485, 715, "Statut")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 9)
    for b in bookings:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "Réf Mission")
            p.drawString(130, 750, "Client VIP")
            p.drawString(240, 750, "Mission / Trajet")
            p.drawString(380, 750, "Forfait")
            p.drawString(420, 750, "Tarif")
            p.drawString(485, 750, "Statut")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 9)
            y = 720
            
        p.drawString(50, y, b.booking_code or f"#{b.id}")
        p.drawString(130, y, (b.passenger_name or (b.user.username if b.user else 'Client Comptoir'))[:18])
        
        trip_str = f"{b.trip.route.origin[:10]}->{b.trip.route.destination[:10]}" if b.trip and b.trip.route else ''
        p.drawString(240, y, trip_str)
        p.drawString(380, y, (b.seat_number or 'VIP')[:8])
        p.drawString(420, y, f"{b.price_paid:.0f} F")
        p.drawString(485, y, b.status)
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"missions_vip_{filter_val}.pdf", mimetype='application/pdf')


# 6. TRIPS (TRAJETS) EXPORTS
@admin.route('/admin/trips/export/csv')
@login_required
@admin_required
def export_trips_csv():
    if current_user.role == 'super_admin':
        query = Trip.query.filter_by(is_deleted=False)
    else:
        query = Trip.query.join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False)
        
    timeframe = request.args.get('range', 'all')
    from datetime import datetime, time, date, timedelta
    today = date.today()
    
    if timeframe == 'day':
        start_dt = datetime.combine(today, time.min)
        end_dt = datetime.combine(today, time.max)
        query = query.filter(Trip.departure_time >= start_dt, Trip.departure_time <= end_dt)
    elif timeframe == 'week':
        start_dt = datetime.combine(today, time.min)
        end_dt = datetime.combine(today + timedelta(days=7), time.max)
        query = query.filter(Trip.departure_time >= start_dt, Trip.departure_time <= end_dt)
    elif timeframe == 'month':
        start_dt = datetime.combine(today, time.min)
        end_dt = datetime.combine(today + timedelta(days=30), time.max)
        query = query.filter(Trip.departure_time >= start_dt, Trip.departure_time <= end_dt)
        
    trips = query.order_by(Trip.departure_time.desc()).all()
    
    import csv
    from io import StringIO
    from flask import make_response
    
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow([
        "ID", "DEPART", "ARRIVEE", "LIGNE", "AGENCE", 
        "AUTOCAR", "MATRICULE", "PRIX (FCFA)", 
        "PLACES OCCUPEES", "CAPACITE", "TAUX OCCUPATION", "STATUT"
    ])
    
    for t in trips:
        occupy_count = t.bookings.filter_by(status='confirmed', is_deleted=False).count() if t.bus else 0
        capacity = t.bus.capacity if t.bus else 0
        occupy_rate = f"{(occupy_count / capacity * 100):.0f}%" if capacity > 0 else "0%"
        
        writer.writerow([
            t.id,
            t.departure_time.strftime('%Y-%m-%d %H:%M'),
            t.arrival_time.strftime('%Y-%m-%d %H:%M'),
            f"{t.route.origin} -> {t.route.destination}" if t.route else 'N/A',
            t.route.agency.name if t.route and t.route.agency else 'N/A',
            f"{t.bus.brand} {t.bus.model}" if t.bus else 'N/A',
            t.bus.bus_number if t.bus else 'N/A',
            t.price,
            occupy_count,
            capacity,
            occupy_rate,
            t.status
        ])
        
    output = make_response(f.getvalue())
    output.headers["Content-Disposition"] = f"attachment; filename=trips_{timeframe}.csv"
    output.headers["Content-type"] = "text/csv"
    return output


@admin.route('/admin/trips/export/pdf')
@login_required
@admin_required
def export_trips_pdf():
    if current_user.role == 'super_admin':
        query = Trip.query.filter_by(is_deleted=False)
    else:
        query = Trip.query.join(Route).filter(Route.agency_id == current_user.agency_id, Trip.is_deleted == False)
        
    timeframe = request.args.get('range', 'all')
    from datetime import datetime, time, date, timedelta
    today = date.today()
    
    if timeframe == 'day':
        start_dt = datetime.combine(today, time.min)
        end_dt = datetime.combine(today, time.max)
        query = query.filter(Trip.departure_time >= start_dt, Trip.departure_time <= end_dt)
    elif timeframe == 'week':
        start_dt = datetime.combine(today, time.min)
        end_dt = datetime.combine(today + timedelta(days=7), time.max)
        query = query.filter(Trip.departure_time >= start_dt, Trip.departure_time <= end_dt)
    elif timeframe == 'month':
        start_dt = datetime.combine(today, time.min)
        end_dt = datetime.combine(today + timedelta(days=30), time.max)
        query = query.filter(Trip.departure_time >= start_dt, Trip.departure_time <= end_dt)
        
    trips = query.order_by(Trip.departure_time.desc()).all()
    
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    
    draw_pdf_header(p, f"3M SERVICES — DEPARTS ({timeframe.upper()})")
    
    p.setFont("Helvetica-Bold", 10)
    p.setFillColorRGB(0, 0, 0)
    p.drawString(50, 715, "ID")
    p.drawString(80, 715, "Trajet")
    p.drawString(200, 715, "Bus / Immat")
    p.drawString(320, 715, "Départ")
    p.drawString(410, 715, "Tarif")
    p.drawString(470, 715, "Occ. (%)")
    p.drawString(520, 715, "Statut")
    p.line(50, 705, 560, 705)
    
    y = 685
    p.setFont("Helvetica", 9)
    for t in trips:
        if y < 50:
            p.showPage()
            p.setFont("Helvetica-Bold", 10)
            p.drawString(50, 750, "ID")
            p.drawString(80, 750, "Trajet")
            p.drawString(200, 750, "Bus / Immat")
            p.drawString(320, 750, "Départ")
            p.drawString(410, 750, "Tarif")
            p.drawString(470, 750, "Occ. (%)")
            p.drawString(520, 750, "Statut")
            p.line(50, 740, 560, 740)
            p.setFont("Helvetica", 9)
            y = 720
            
        p.drawString(50, y, str(t.id))
        
        route_str = f"{t.route.origin[:10]}->{t.route.destination[:10]}" if t.route else 'N/A'
        p.drawString(80, y, route_str)
        
        bus_str = f"{t.bus.brand[:8]} ({t.bus.bus_number})" if t.bus else 'N/A'
        p.drawString(200, y, bus_str)
        
        dep_str = t.departure_time.strftime('%d/%m/%Y %H:%M')
        p.drawString(320, y, dep_str)
        
        p.drawString(410, y, f"{t.price:.0f} F")
        
        # calculate occupancy
        occupy_count = t.bookings.filter_by(status='confirmed', is_deleted=False).count() if t.bus else 0
        capacity = t.bus.capacity if t.bus else 0
        occupy_rate = f"{(occupy_count / capacity * 100):.0f}%" if capacity > 0 else "0%"
        p.drawString(470, y, occupy_rate)
        
        p.drawString(520, y, t.status)
        y -= 20
        
    p.showPage()
    p.save()
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"trips_{timeframe}.pdf", mimetype='application/pdf')


@admin.route('/admin/scanner')
@login_required
@teller_required
def scanner():
    caisse = get_current_caisse(current_user.agency_id)
    return render_template('admin/scanner.html', caisse=caisse)

# Import logistics/parcel system routes
from app.routes.parcels_admin import *



# ============================================================
# === TRIP SCHEDULE MANAGEMENT (Recurring Trips) ===
# ============================================================

@admin.route('/admin/trip_schedules')
@login_required
@admin_required
def trip_schedules():
    if current_user.role == 'super_admin':
        schedules = TripSchedule.query.order_by(TripSchedule.created_at.desc()).all()
    else:
        schedules = TripSchedule.query.filter_by(agency_id=current_user.agency_id).order_by(TripSchedule.created_at.desc()).all()
    return render_template('admin/trip_schedules.html', schedules=schedules)

@admin.route('/admin/add_trip_schedule', methods=['GET', 'POST'])
@login_required
@admin_required
def add_trip_schedule():
    if request.method == 'POST':
        route_id = request.form.get('route_id', type=int)
        bus_id = request.form.get('bus_id', type=int)
        driver_id = request.form.get('driver_id', type=int)
        departure_time_of_day = request.form.get('departure_time_of_day', '')
        duration_minutes = request.form.get('duration_minutes', type=int)
        price = request.form.get('price', type=float)
        capacity = request.form.get('capacity', 50, type=int)
        booking_cutoff = request.form.get('booking_cutoff_minutes', 30, type=int)
        recurrence_type = request.form.get('recurrence_type', 'daily')
        recurrence_days = request.form.getlist('recurrence_days')
        effective_from = request.form.get('effective_from', '')
        effective_until = request.form.get('effective_until', '')
        
        if not all([route_id, bus_id, departure_time_of_day, duration_minutes, price]):
            flash('Veuillez remplir tous les champs obligatoires.', 'danger')
            return redirect(url_for('admin.add_trip_schedule'))
        
        # Determine agency_id
        route = Route.query.get(route_id)
        if not route:
            flash('Ligne introuvable.', 'danger')
            return redirect(url_for('admin.add_trip_schedule'))
        agency_id = route.agency_id
        
        try:
            eff_from = datetime.strptime(effective_from, '%Y-%m-%d').date() if effective_from else date.today()
            eff_until = datetime.strptime(effective_until, '%Y-%m-%d').date() if effective_until else None
        except ValueError:
            flash('Format de date invalide.', 'danger')
            return redirect(url_for('admin.add_trip_schedule'))
        
        import json as _json
        schedule = TripSchedule(
            route_id=route_id,
            bus_id=bus_id,
            driver_id=driver_id if driver_id else None,
            agency_id=agency_id,
            departure_time_of_day=departure_time_of_day,
            duration_minutes=duration_minutes,
            price=price,
            capacity=capacity,
            booking_cutoff_minutes=booking_cutoff,
            recurrence_type=recurrence_type,
            recurrence_days=_json.dumps(recurrence_days) if recurrence_days else None,
            effective_from=eff_from,
            effective_until=eff_until,
            is_active=True
        )
        db.session.add(schedule)
        db.session.commit()
        
        log_audit("SCHEDULE_CREATED", "TripSchedule", schedule.id, f"Created schedule: {schedule.departure_time_of_day} ({schedule.recurrence_type})")
        
        # Auto-generate trips immediately
        from app.services.trip_service import generate_scheduled_trips
        generated = generate_scheduled_trips(horizon_days=14)
        
        flash(f'Programme cr\u00e9\u00e9 avec succ\u00e8s ! {generated} voyage(s) g\u00e9n\u00e9r\u00e9(s) automatiquement.', 'success')
        return redirect(url_for('admin.trip_schedules'))
    
    # GET: load form data
    if current_user.role == 'super_admin':
        routes = Route.query.filter_by(is_deleted=False).all()
        buses = Bus.query.filter_by(status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(is_deleted=False).all()
    else:
        routes = Route.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
        buses = Bus.query.filter_by(agency_id=current_user.agency_id, status='active', is_deleted=False).all()
        drivers = Driver.query.filter_by(agency_id=current_user.agency_id, is_deleted=False).all()
    
    return render_template('admin/add_trip_schedule.html', routes=routes, buses=buses, drivers=drivers)

@admin.route('/admin/trip_schedule/toggle/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def toggle_schedule(id):
    schedule = TripSchedule.query.get_or_404(id)
    if current_user.role != 'super_admin' and schedule.agency_id != current_user.agency_id:
        flash("Acc\u00e8s non autoris\u00e9.", 'danger')
        return redirect(url_for('admin.trip_schedules'))
    
    schedule.is_active = not schedule.is_active
    db.session.commit()
    
    status_msg = 'activ\u00e9' if schedule.is_active else 'mis en pause'
    log_audit("SCHEDULE_TOGGLED", "TripSchedule", schedule.id, f"Schedule {status_msg}")
    flash(f'Programme {status_msg} avec succ\u00e8s !', 'success')
    return redirect(url_for('admin.trip_schedules'))

@admin.route('/admin/trip_schedule/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def delete_schedule(id):
    schedule = TripSchedule.query.get_or_404(id)
    if current_user.role != 'super_admin' and schedule.agency_id != current_user.agency_id:
        flash("Acc\u00e8s non autoris\u00e9.", 'danger')
        return redirect(url_for('admin.trip_schedules'))
    
    # Check if generated trips have bookings
    linked_trips_with_bookings = Trip.query.filter(
        Trip.schedule_id == schedule.id,
        Trip.is_deleted == False
    ).join(Booking, Booking.trip_id == Trip.id, isouter=True).filter(
        Booking.id != None,
        Booking.status != 'cancelled'
    ).count()
    
    if linked_trips_with_bookings > 0:
        flash(f'Impossible de supprimer : {linked_trips_with_bookings} voyage(s) li\u00e9(s) ont des r\u00e9servations actives.', 'danger')
        return redirect(url_for('admin.trip_schedules'))
    
    schedule_id = schedule.id
    db.session.delete(schedule)
    db.session.commit()
    
    log_audit("SCHEDULE_DELETED", "TripSchedule", schedule_id, "Deleted trip schedule")
    flash('Programme supprim\u00e9 avec succ\u00e8s !', 'success')
    return redirect(url_for('admin.trip_schedules'))

@admin.route('/admin/trip_schedule/generate/<int:id>')
@login_required
@admin_required
def generate_from_schedule(id):
    """Manually trigger trip generation for a specific schedule."""
    schedule = TripSchedule.query.get_or_404(id)
    if current_user.role != 'super_admin' and schedule.agency_id != current_user.agency_id:
        flash("Acc\u00e8s non autoris\u00e9.", 'danger')
        return redirect(url_for('admin.trip_schedules'))
    
    from app.services.trip_service import generate_scheduled_trips
    generated = generate_scheduled_trips(horizon_days=14)
    
    flash(f'{generated} voyage(s) g\u00e9n\u00e9r\u00e9(s) avec succ\u00e8s !', 'success')
    return redirect(url_for('admin.trip_schedules'))


@admin.route('/admin/profile', methods=['GET', 'POST'])
@login_required
@admin_required
def profile():
    if current_user.role == 'client':
        return redirect(url_for('client.profile'))
    
    import json
    
    if request.method == 'POST':
        action = request.form.get('action')
        
        # 1. Update Agency Profile (Agency Admin)
        if action == 'update_agency' and current_user.is_agency_scoped and current_user.agency:
            agency = current_user.agency
            agency.name = request.form.get('agency_name')
            agency.city = request.form.get('agency_city')
            agency.email = request.form.get('agency_email')
            agency.phone = request.form.get('agency_phone')
            agency.address = request.form.get('agency_address')
            
            # Handle logo upload
            if 'agency_logo' in request.files:
                file = request.files['agency_logo']
                if file and file.filename:
                    from werkzeug.utils import secure_filename
                    filename = secure_filename(f"agency_{agency.id}_{file.filename}")
                    uploads_dir = os.path.join(current_app.root_path, 'static', 'uploads')
                    os.makedirs(uploads_dir, exist_ok=True)
                    upload_path = os.path.join(uploads_dir, filename)
                    file.save(upload_path)
                    agency.logo = filename
                    
            db.session.commit()
            flash('Profil de l\'agence mis à jour avec succès.', 'success')
            return redirect(url_for('admin.profile'))
            
        # 2-3. Anciens formulaires (maintenance / clés de paiement) retirés : ils n'avaient aucun effet
        elif action in ('update_global', 'update_payments'):
            flash('Ces réglages se font désormais dans Super Admin → Paramètres système.', 'info')
            return redirect(url_for('admin.profile'))

        # 4. Password Change Request
        current_password = request.form.get('current_password')
        new_password = request.form.get('new_password')
        confirm_password = request.form.get('confirm_password')
        
        if current_password and new_password:
            if not current_user.check_password(current_password):
                flash('Le mot de passe actuel est incorrect.', 'danger')
                return redirect(url_for('admin.profile'))
            import re
            if len(new_password) < 8 or not re.search(r'[a-z]', new_password) or not re.search(r'\d', new_password) or not re.search(r'[^a-zA-Z0-9]', new_password):
                flash('Le mot de passe doit contenir au moins 8 caractères, 1 minuscule, 1 chiffre et 1 caractère spécial.', 'danger')
                return redirect(url_for('admin.profile'))
            if new_password != confirm_password:
                flash('Les nouveaux mots de passe ne correspondent pas.', 'danger')
                return redirect(url_for('admin.profile'))
            current_user.set_password(new_password)
            db.session.commit()
            flash('Votre mot de passe a été modifié avec succès.', 'success')
            return redirect(url_for('admin.profile'))

        # 5. Personal Information Update
        new_email = request.form.get('email')
        if new_email and new_email != current_user.email:
            existing = User.query.filter_by(email=new_email).first()
            if existing:
                flash(f"L'adresse email {new_email} est déjà utilisée par un autre compte.", 'danger')
                return redirect(url_for('admin.profile'))
            current_user.email = new_email
            
        current_user.phone = request.form.get('phone')
        
        real_name = request.form.get('real_name')
        if real_name:
            import re
            if not re.match(r"^[a-zA-ZÀ-ÿ\s\-\']+$", real_name):
                flash('Le nom ne doit contenir que des lettres, espaces, traits d\'union et apostrophes.', 'danger')
                return redirect(url_for('admin.profile'))
            current_user.real_name = real_name
        current_user.language = request.form.get('language')
        if current_user.language:
            session['lang'] = current_user.language
        
        # Profile picture removal or upload
        if request.form.get('remove_profile_picture') == 'true':
            # Wipe the base64 string from DB — no filesystem to touch
            current_user.profile_picture = None
        elif 'profile_picture' in request.files:
            file = request.files['profile_picture']
            if file and file.filename:
                import base64
                img_bytes = file.read()
                # Guard: max 3 MB before encoding
                if len(img_bytes) > 3 * 1024 * 1024:
                    flash('La photo est trop volumineuse (max 3 Mo). Veuillez choisir une image plus petite.', 'danger')
                    return redirect(url_for('admin.profile'))
                if img_bytes:
                    try:
                        from PIL import Image
                        import io
                        img = Image.open(io.BytesIO(img_bytes))
                        if img.mode not in ('RGB', 'L'):
                            img = img.convert('RGB')
                        img.thumbnail((400, 400), Image.LANCZOS)
                        buf = io.BytesIO()
                        img.save(buf, format='JPEG', quality=82, optimize=True)
                        img_bytes = buf.getvalue()
                        mime_type = 'image/jpeg'
                    except Exception:
                        mime_type = file.mimetype or 'image/jpeg'
                    b64_str = base64.b64encode(img_bytes).decode('utf-8')
                    current_user.profile_picture = f"data:{mime_type};base64,{b64_str}"

        
        # Client‑specific fields
        if current_user.role == 'client':
            current_user.momo_number = request.form.get('momo_number')
            current_user.orange_number = request.form.get('orange_number')
            current_user.preferred_payment_method = request.form.get('preferred_payment_method')
        
        db.session.commit()
        flash('Profil mis à jour avec succès.', 'success')
        return redirect(url_for('admin.profile'))
    
    # --- Fetch Dashboard Data ---
    
    # 1. Metrics
    if current_user.is_admin:
        # Super admin sees global stats
        total_bookings = Booking.query.count()
        total_revenue = db.session.query(func.sum(Booking.price_paid)).scalar() or 0
        total_trips = Trip.query.count()
        cancellations = Booking.query.filter_by(status='cancelled').count()
    else:
        # Agency admin sees only their agency's stats
        if current_user.agency_id:
            total_trips = Trip.query.join(Trip.bus).filter_by(agency_id=current_user.agency_id).count()
            bookings_query = Booking.query.join(Booking.trip).join(Trip.bus).filter_by(agency_id=current_user.agency_id)
            total_bookings = bookings_query.count()
            total_revenue = db.session.query(func.sum(Booking.price_paid)).join(Booking.trip).join(Trip.bus).filter_by(agency_id=current_user.agency_id).scalar() or 0
            cancellations = bookings_query.filter(Booking.status == 'cancelled').count()
        else:
            total_bookings, total_revenue, total_trips, cancellations = 0, 0, 0, 0
    
    # 2. Audit Logs
    if current_user.is_admin:
        audit_logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(100).all()
    elif current_user.is_agency_scoped and current_user.agency_id:
        # Agency Admin sees logs related to their agency's users
        audit_logs = AuditLog.query.join(User).filter(User.agency_id == current_user.agency_id).order_by(AuditLog.created_at.desc()).limit(100).all()
    else:
        audit_logs = []
        
    # 3. Staff / Users 
    if current_user.is_admin:
        staff_members = User.query.filter(User.role.in_(['super_admin', 'admin_agence', 'teller', 'finance_officer'])).all()
    elif current_user.is_agency_scoped and current_user.agency_id:
        # Agency Admin sees staff in their own agency
        staff_members = User.query.filter(User.role.in_(['admin_agence', 'teller', 'finance_officer']), User.agency_id == current_user.agency_id).all()
    else:
        staff_members = []
        
            # 4. Notifications & Alerts — unified logic from main.py
    from app.models import NotificationRead, Agency
    dismissed_records = NotificationRead.query.filter_by(user_id=current_user.id).all()
    dismissed_ids = [r.notification_id for r in dismissed_records]
    
    base_query_all = SystemNotification.query.filter_by(is_deleted=False)
        
    if current_user.role == 'super_admin':
        query_all = base_query_all.filter(
            db.or_(
                SystemNotification.role_target == 'super_admin',
                SystemNotification.role_target == None,
                SystemNotification.user_id == current_user.id
            )
        )
    elif current_user.role == 'client':
        query_all = base_query_all.filter(SystemNotification.user_id == current_user.id)
    else:
        query_all = base_query_all.filter(
            db.or_(
                db.and_(
                    db.or_(SystemNotification.role_target == current_user.role, SystemNotification.role_target == None),
                    db.or_(SystemNotification.agency_id == current_user.agency_id, SystemNotification.agency_id == None)
                ),
                SystemNotification.user_id == current_user.id
            )
        )
        
    notifications = query_all.order_by(SystemNotification.created_at.desc()).limit(50).all()
    
    # Tag read status and agency name
    # Cache agencies
    agencies_cache = {a.id: a.name for a in Agency.query.all()}
    for n in notifications:
        n.is_read_by_user = (n.id in dismissed_ids)
        n.agency_name = agencies_cache.get(n.agency_id, 'Globale') if n.agency_id else 'Globale'
        
    if dismissed_ids:
        unread_count = query_all.filter(SystemNotification.id.notin_(dismissed_ids)).count()
    else:
        unread_count = query_all.count()
    
    # Calculate alert badges for Quick Actions
    alerts = {
        'dashboard': unread_count,
        'calendar': Trip.query.filter(Trip.departure_time >= func.current_date()).count() if current_user.is_admin else 0,
        'bookings': Booking.query.filter_by(status='locked').count() if current_user.is_admin else 0,
        'agency': 0
    }

    # 5. Global & Payment Configurations
    global_settings_path = os.path.join(current_app.instance_path, 'global_settings.json')
    if os.path.exists(global_settings_path):
        try:
            with open(global_settings_path, 'r') as f:
                global_settings = json.load(f)
        except Exception:
            global_settings = {}
    else:
        global_settings = {}
        
    global_settings.setdefault('platform_name', '3M SERVICES')
    global_settings.setdefault('support_email', 'contact@3mservice.shop')
    global_settings.setdefault('maintenance_mode', False)
        
    pay_settings_path = os.path.join(current_app.instance_path, 'payment_settings.json')
    if os.path.exists(pay_settings_path):
        try:
            with open(pay_settings_path, 'r') as f:
                payment_settings = json.load(f)
        except Exception:
            payment_settings = {}
    else:
        payment_settings = {}
        
    payment_settings.setdefault('momo_merchant', 'MOMO_123456')
    payment_settings.setdefault('momo_secret', 'xxxxxxxxxxxxxxxxxxxx')
    payment_settings.setdefault('stripe_public', 'pk_live_xxxxxxxxxxx')
    payment_settings.setdefault('stripe_secret', 'sk_live_xxxxxxxxxxx')
    # 6. Contact Messages
    from app.models import ContactMessage
    if current_user.is_staff:
        contact_messages = ContactMessage.query.filter_by(is_deleted=False).order_by(ContactMessage.created_at.desc()).all()
        for msg in contact_messages:
            msg.associated_user = User.query.filter_by(email=msg.email).first()
    else:
        contact_messages = []

    return render_template(
        'admin/profile.html', 
        total_bookings=total_bookings,
        total_revenue=total_revenue,
        total_trips=total_trips,
        cancellations=cancellations,
        audit_logs=audit_logs,
        staff_members=staff_members,
        notifications=notifications,
        alerts=alerts,
        global_settings=global_settings,
        payment_settings=payment_settings,
        contact_messages=contact_messages
    )

# =========================================================================
# 3M SERVICES PROMO VEHICLES MANAGEMENT & 3M PERSONAL PRIVATE CHAT
# =========================================================================

@admin.route('/admin/buses/<int:id>/toggle_promo', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def toggle_bus_promo(id):
    bus = Bus.query.filter_by(id=id, is_deleted=False).first_or_404()
    
    action = request.form.get('action') or request.args.get('action')
    promo_price = request.form.get('promo_price', type=int)
    regular_price = request.form.get('regular_price', type=int)
    promo_badge = request.form.get('promo_badge', '').strip()
    promo_description = request.form.get('promo_description', '').strip()
    
    if action == 'remove' or request.args.get('remove') == 'true':
        bus.is_promo = False
    else:
        bus.is_promo = True
        if promo_price:
            bus.promo_price = promo_price
        if regular_price:
            bus.regular_price = regular_price
        if promo_badge:
            bus.promo_badge = promo_badge
        if promo_description:
            bus.promo_description = promo_description

    db.session.commit()
    
    # Synchronize with Express backend server/data/db.json
    try:
        import json as _json
        db_path = current_app.config['EXPRESS_DB_JSON']
        if os.path.exists(db_path):
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            cars = exp_db.get('cars', [])
            
            target_model = (bus.model or '').lower().strip()
            found = False
            for car in cars:
                c_name = (car.get('name') or '').lower()
                c_model = (car.get('model') or '').lower()
                if (target_model and (target_model in c_name or c_name in target_model or target_model in c_model)) or (car.get('plate') and car.get('plate') == bus.bus_number):
                    car['isPromo'] = bus.is_promo
                    if bus.is_promo:
                        if bus.promo_price:
                            car['promoPrice'] = bus.promo_price
                            car['pricePerDay'] = bus.promo_price
                        if bus.regular_price:
                            car['regularPrice'] = bus.regular_price
                        if bus.promo_badge:
                            car['promoBadge'] = bus.promo_badge
                        if bus.promo_description:
                            car['promoDescription'] = bus.promo_description
                    found = True
                    break
            
            # If not already in db.json cars array, add it so it appears on client site!
            if not found and bus.is_promo:
                new_car = {
                    "id": f"bus-{bus.id}",
                    "name": f"{bus.brand or 'Toyota'} {bus.model}",
                    "model": bus.model,
                    "mark": bus.brand or "Toyota",
                    "brand": bus.brand or "Toyota",
                    "category": "4x4 & SUV VIP",
                    "year": "2023",
                    "condition": "Prestige VIP",
                    "mileage": "Certifié Faible Km",
                    "price": f"{bus.promo_price or 100000:,} FCFA / jour".replace(',', ' '),
                    "pricePerDay": bus.promo_price or 100000,
                    "doors": "5",
                    "seats": f"{bus.capacity} places cuir VIP",
                    "transmission": "Automatique 4x4",
                    "fuel": "Diesel",
                    "air": "Oui (Intégrale bi-zone)",
                    "status": "Disponible",
                    "plate": bus.bus_number,
                    "img": "/images/cars/toyota-landcruiser-v8-black.webp",
                    "image": "/images/cars/toyota-landcruiser-v8-black.webp",
                    "description": bus.promo_description or f"{bus.brand} {bus.model} • {bus.capacity} places cuir VIP.",
                    "isPromo": True,
                    "regularPrice": bus.regular_price or int((bus.promo_price or 100000) * 1.18),
                    "promoPrice": bus.promo_price or 100000,
                    "promoBadge": bus.promo_badge or "OFFRE SPÉCIALE VIP",
                    "promoDescription": bus.promo_description or f"{bus.model} • {bus.capacity} places cuir VIP • Climatisation intégrale"
                }
                cars.append(new_car)

            with atomic_write(db_path) as f:
                _json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Error syncing promo to db.json: {e}")

    log_audit("BUS_PROMO_TOGGLED", "Bus", bus.id, f"Bus {bus.bus_number} promo status set to {bus.is_promo}")
    
    if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'is_promo': bus.is_promo, 'promo_price': bus.promo_price})

    flash(f"Offre promotionnelle {'activée' if bus.is_promo else 'retirée'} pour le véhicule {bus.brand} {bus.model} !", 'success')
    return redirect(url_for('admin.buses'))

def _extract_avatar(obj):
    if not isinstance(obj, dict):
        return ''
    for key in ('avatar', 'clientAvatar', 'photoURL', 'profilePicture', 'picture'):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    attrs = obj.get('identityAttributes')
    if isinstance(attrs, dict):
        av_attr = attrs.get('avatar')
        if isinstance(av_attr, dict) and isinstance(av_attr.get('value'), str) and av_attr['value'].strip():
            return av_attr['value'].strip()
    return ''


def _build_user_profile_meta(users_list):
    """Resolve client profile avatars and visitor recognition profiles from Express db.json."""
    user_avatars = {}
    user_identities = {}
    try:
        import json as _json
        db_path = current_app.config.get('EXPRESS_DB_JSON')
        if not db_path or not os.path.exists(db_path):
            return user_avatars, user_identities
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = _json.load(f)
        customers = exp_db.get('customers', []) or []
        chats_list = exp_db.get('chats', []) or []
        vprofiles = exp_db.get('visitorProfiles', []) or []

        def _digits(s):
            return ''.join(ch for ch in str(s or '') if ch.isdigit())

        for u in users_list:
            uname = str(u.username or '').strip().upper()
            uemail = str(u.email or '').strip().lower()
            uphone = _digits(u.phone)
            avatar = ''
            vprof = None

            # 1. Check customers
            for c in customers:
                if not isinstance(c, dict):
                    continue
                acct = str(c.get('accountNumber') or c.get('id') or '').strip().upper()
                em = str(c.get('email') or '').strip().lower()
                gem = str(c.get('googleEmail') or '').strip().lower()
                ph = _digits(c.get('phone'))
                if (
                    (uname and acct and uname == acct)
                    or (uemail and (uemail == em or uemail == gem))
                    or (len(uphone) >= 8 and len(ph) >= 8 and uphone[-8:] == ph[-8:])
                ):
                    av = _extract_avatar(c)
                    if av:
                        avatar = av
                        break

            # 2. Fallback to chats for avatar
            if not avatar:
                for ch in chats_list:
                    if not isinstance(ch, dict):
                        continue
                    cid = str(ch.get('clientId') or ch.get('id') or '').strip().upper()
                    em = str(ch.get('clientEmail') or '').strip().lower()
                    ph = _digits(ch.get('clientPhone'))
                    if (
                        (uname and cid and uname == cid)
                        or (uemail and em and uemail == em)
                        or (len(uphone) >= 8 and len(ph) >= 8 and uphone[-8:] == ph[-8:])
                    ):
                        av = _extract_avatar(ch)
                        if av:
                            avatar = av
                            break

            # 3. Match visitorProfiles for recognition state & identity provenance
            for vp in vprofiles:
                if not isinstance(vp, dict):
                    continue
                v_cid = str(vp.get('clientId') or '').strip().upper()
                v_vid = str(vp.get('visitorId') or '').strip().upper()
                attrs = vp.get('identityAttributes') or {}
                v_em = str((attrs.get('email') or {}).get('value') or '').strip().lower()
                v_ph = _digits((attrs.get('phone') or {}).get('value'))
                if (
                    (uname and (uname == v_cid or uname == v_vid))
                    or (uemail and v_em and uemail == v_em)
                    or (len(uphone) >= 8 and len(v_ph) >= 8 and uphone[-8:] == v_ph[-8:])
                ):
                    vprof = vp
                    if not avatar:
                        avatar = _extract_avatar(vp)
                    break

            if avatar:
                user_avatars[u.id] = avatar
            if vprof:
                user_identities[u.id] = vprof
    except Exception as e:
        logger.warning(f"Error building user profile meta: {e}")
    return user_avatars, user_identities


def _enrich_chat_profile(chat, customers, visitor_profiles=None):
    """Hydrate clientAvatar / clientCity / clientAddress & visitorProfile from exp_db."""
    if not chat:
        return
    cid = str(chat.get('clientId') or chat.get('id') or '').strip().upper()
    vid = str(chat.get('visitorId') or '').strip().upper()
    cemail = str(chat.get('clientEmail') or '').strip().lower()
    cphone = ''.join(ch for ch in str(chat.get('clientPhone') or '') if ch.isdigit())

    if isinstance(customers, list):
        for cust in customers:
            if not isinstance(cust, dict):
                continue
            acct = str(cust.get('accountNumber') or cust.get('id') or '').strip().upper()
            em = str(cust.get('email') or '').strip().lower()
            gem = str(cust.get('googleEmail') or '').strip().lower()
            ph = ''.join(ch for ch in str(cust.get('phone') or '') if ch.isdigit())
            matched = (
                (cid and acct and cid == acct) or
                (cemail and (cemail == em or cemail == gem)) or
                (len(cphone) >= 8 and len(ph) >= 8 and cphone[-8:] == ph[-8:])
            )
            if matched:
                av = _extract_avatar(cust)
                if av:
                    chat['clientAvatar'] = av
                if not chat.get('clientCity') and cust.get('city'):
                    chat['clientCity'] = cust.get('city')
                if not chat.get('clientAddress') and cust.get('address'):
                    chat['clientAddress'] = cust.get('address')
                if not chat.get('clientEmail') and (cust.get('googleEmail') or cust.get('email')):
                    chat['clientEmail'] = cust.get('googleEmail') or cust.get('email')
                break

    if isinstance(visitor_profiles, list):
        for vp in visitor_profiles:
            if not isinstance(vp, dict):
                continue
            v_cid = str(vp.get('clientId') or '').strip().upper()
            v_vid = str(vp.get('visitorId') or '').strip().upper()
            attrs = vp.get('identityAttributes') or {}
            v_em = str((attrs.get('email') or {}).get('value') or '').strip().lower()
            v_ph = ''.join(ch for ch in str((attrs.get('phone') or {}).get('value') or '') if ch.isdigit())
            if (
                (vid and vid == v_vid)
                or (cid and (cid == v_cid or cid == v_vid))
                or (cemail and v_em and cemail == v_em)
                or (len(cphone) >= 8 and len(v_ph) >= 8 and cphone[-8:] == v_ph[-8:])
            ):
                chat['visitorProfile'] = vp
                if not chat.get('clientAvatar'):
                    av = _extract_avatar(vp)
                    if av:
                        chat['clientAvatar'] = av
                break


def _is_client_online(chat_dict, window_seconds=60):
    """Vrai si le client a été actif (polling/message) dans les dernières `window_seconds` secondes."""
    if not isinstance(chat_dict, dict):
        return False
    ts_str = chat_dict.get('clientLastSeenAt')
    if not ts_str:
        return False
    try:
        dt = datetime.fromisoformat(str(ts_str).replace('Z', '+00:00'))
        now_utc = datetime.utcnow().replace(tzinfo=dt.tzinfo)
        return (now_utc - dt).total_seconds() <= window_seconds
    except Exception:
        return False


def _sanitize_messages_for_role(messages, is_super_admin):
    cleaned = []
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        if str(m.get('id') or '').startswith('msg-welcome'):
            continue
        item = dict(m)
        if not is_super_admin:
            item.pop('originalText', None)
            item.pop('originalAttachment', None)
            item.pop('deletedBy', None)
            item.pop('deletedByName', None)
        cleaned.append(item)
    return cleaned


def _collect_deleted_messages_audit(exp_db):
    """Collecte tous les messages supprimés (par les clients ET par les admins) pour le Super Admin."""
    by_key = {}
    audit_list = exp_db.get('deletedMessagesAudit') or []
    for entry in audit_list:
        if not isinstance(entry, dict):
            continue
        key = (str(entry.get('chatId') or entry.get('clientId') or ''), str(entry.get('id') or ''))
        if not key[1]:
            key = (key[0], str(entry.get('deletedAt') or len(by_key)))
        existing = by_key.get(key)
        if not existing or (entry.get('originalText') and not existing.get('originalText')):
            by_key[key] = dict(entry)

    for th in (exp_db.get('chats') or []):
        chat_id = th.get('id') or th.get('clientId') or ''
        client_name = th.get('clientName') or 'Client'
        client_phone = th.get('clientPhone') or ''
        for m in (th.get('messages') or []):
            if not isinstance(m, dict) or not m.get('isDeleted'):
                continue
            key = (str(chat_id), str(m.get('id') or ''))
            if key in by_key and by_key[key].get('originalText'):
                continue
            deleted_by = m.get('deletedBy') or ('admin' if m.get('sender') == 'admin' else 'client')
            deleted_by_name = m.get('deletedByName') or (
                client_name if deleted_by == 'client' else (m.get('senderName') or 'Administration')
            )
            by_key[key] = {
                'id': m.get('id') or '',
                'chatId': chat_id,
                'clientId': th.get('clientId') or chat_id,
                'clientName': client_name,
                'clientPhone': client_phone,
                'sender': m.get('sender') or 'client',
                'senderName': m.get('senderName') or client_name,
                'originalText': m.get('originalText') or '',
                'originalAttachment': m.get('originalAttachment'),
                'deletedBy': deleted_by,
                'deletedByName': deleted_by_name,
                'deletedAt': m.get('deletedAt') or m.get('timestamp') or '',
                'sentAt': m.get('timestamp') or '',
                'reason': 'message_deleted',
            }

    results = list(by_key.values())
    results.sort(key=lambda x: str(x.get('deletedAt') or x.get('sentAt') or ''), reverse=True)
    return results


@admin.route('/admin/chats')
@login_required
@admin_required
def chats():
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    exp_db = {}
    chat_threads = []
    customers = []
    visitor_profiles = []
    is_super_admin = (current_user.role == 'super_admin')
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chat_threads = exp_db.get('chats', [])
            customers = exp_db.get('customers', [])
            visitor_profiles = exp_db.get('visitorProfiles', [])
        except Exception as e:
            current_app.logger.warning(f"Error reading chats from db.json: {e}")
    # Conversations fusionnées ou sans message client réel : on garde uniquement les vrais échanges clients
    merged_into = {c.get('id'): c.get('mergedInto') for c in chat_threads if c.get('mergedInto')}
    selected_client_id = request.args.get('client_id')
    if selected_client_id in merged_into:
        selected_client_id = merged_into[selected_client_id]

    def _is_real_thread(th):
        if th.get('mergedInto'):
            return False
        msgs = [m for m in (th.get('messages') or []) if not str(m.get('id') or '').startswith('msg-welcome')]
        if any(m.get('sender') == 'client' for m in msgs):
            return True
        return bool(selected_client_id and (th.get('id') == selected_client_id or th.get('clientId') == selected_client_id))

    chat_threads = [c for c in chat_threads if _is_real_thread(c)]
    for th in chat_threads:
        th['messages'] = [m for m in (th.get('messages') or []) if not str(m.get('id') or '').startswith('msg-welcome')]
        _enrich_chat_profile(th, customers, visitor_profiles)
        if th['messages']:
            last_m = th['messages'][-1]
            if last_m.get('timestamp') and (not th.get('lastMessageAt') or str(last_m.get('timestamp')) > str(th.get('lastMessageAt'))):
                th['lastMessageAt'] = last_m.get('timestamp')
                th['lastMessage'] = last_m.get('text') or th.get('lastMessage') or ''

    # Always sort conversations with the most recent message at the very top
    chat_threads.sort(
        key=lambda t: str(t.get('lastMessageAt') or (t['messages'][-1].get('timestamp') if t.get('messages') else '') or t.get('createdAt') or ''),
        reverse=True,
    )

    # Conversations centralisées : un administrateur ne voit que celles qu'il a le droit de voir
    from app.models import Conversation as _Conv
    conv_map = {c.thread_id: c for c in _Conv.query.filter(
        _Conv.thread_id.in_([t.get('id') for t in chat_threads if t.get('id')])).all()} if chat_threads else {}
    chat_threads = [t for t in chat_threads if _can_access_thread(t.get('id'), conv_map.get(t.get('id')))]
    if selected_client_id and not any(t.get('id') == selected_client_id or t.get('clientId') == selected_client_id
                                      for t in chat_threads):
        selected_client_id = None

    active_chat = None
    if selected_client_id and chat_threads:
        active_chat = next((c for c in chat_threads if c.get('id') == selected_client_id or c.get('clientId') == selected_client_id), None)
    if not active_chat and chat_threads:
        active_chat = chat_threads[0]

    # Also mark as read for admin when viewing active chat
    if active_chat:
        active_chat['unreadAdmin'] = 0
        try:
            from app.services.conversations import mark_opened
            mark_opened(active_chat.get('id'), current_user)
        except Exception as e:
            db.session.rollback()
            current_app.logger.warning(f"[conversation] ouverture non journalisée : {e}")
        try:
            with atomic_write(db_path) as f:
                _json.dump(exp_db, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    available_buses = Bus.query.filter(Bus.status != 'maintenance').all()

    # Sanitize messages for view rendering without mutating exp_db on disk
    view_threads = []
    view_active_chat = None
    for th in chat_threads:
        copy_th = dict(th)
        copy_th['isOnline'] = _is_client_online(th)
        copy_th['messages'] = _sanitize_messages_for_role(th.get('messages') or [], is_super_admin)
        view_threads.append(copy_th)
        if active_chat and (th.get('id') == active_chat.get('id') and th.get('clientId') == active_chat.get('clientId')):
            view_active_chat = copy_th

    deleted_messages_all = _collect_deleted_messages_audit(exp_db) if is_super_admin else []

    active_conv = conv_map.get(active_chat.get('id')) if active_chat else None
    live_location = active_live_location(active_chat) if active_chat else None
    return render_template('admin/chats.html', chat_threads=view_threads, active_chat=view_active_chat,
                           available_buses=available_buses, conv_map=conv_map, active_conv=active_conv,
                           live_location=live_location, is_super_admin=is_super_admin,
                           deleted_messages_all=deleted_messages_all)


@admin.route('/admin/chats/deleted-messages')
@login_required
@super_admin_required
def admin_deleted_messages_audit():
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    exp_db = {}
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500
    items = _collect_deleted_messages_audit(exp_db)
    return jsonify({'success': True, 'deleted_messages': items, 'total': len(items)})


@admin.route('/admin/chats/poll-threads')
@login_required
@admin_required
def poll_chat_threads():
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    chat_threads = []
    customers = []
    visitor_profiles = []
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chat_threads = exp_db.get('chats', [])
            customers = exp_db.get('customers', [])
            visitor_profiles = exp_db.get('visitorProfiles', [])
        except Exception:
            pass

    from app.models import Conversation as _Conv
    valid = []
    for th in chat_threads:
        if th.get('mergedInto'):
            continue
        msgs = [m for m in (th.get('messages') or []) if not str(m.get('id') or '').startswith('msg-welcome')]
        if not any(m.get('sender') == 'client' for m in msgs):
            continue
        _enrich_chat_profile(th, customers, visitor_profiles)
        last_m = msgs[-1] if msgs else {}
        last_ts = str(th.get('lastMessageAt') or last_m.get('timestamp') or th.get('createdAt') or '')
        if last_m.get('timestamp') and str(last_m.get('timestamp')) > last_ts:
            last_ts = str(last_m.get('timestamp'))
        valid.append({
            'id': th.get('id') or th.get('clientId'),
            'clientId': th.get('clientId') or th.get('id'),
            'clientName': th.get('clientName') or 'Client VIP',
            'clientAvatar': th.get('clientAvatar') or '',
            'lastMessage': (last_m.get('text') if last_m else th.get('lastMessage')) or '',
            'lastSender': last_m.get('sender') or 'client',
            'lastMessageAt': last_ts,
            'unreadAdmin': int(th.get('unreadAdmin') or 0),
            'isOnline': _is_client_online(th),
        })

    conv_map = {c.thread_id: c for c in _Conv.query.filter(
        _Conv.thread_id.in_([t['id'] for t in valid if t['id']])).all()} if valid else {}
    valid = [t for t in valid if _can_access_thread(t['id'], conv_map.get(t['id']))]
    valid.sort(key=lambda t: t['lastMessageAt'], reverse=True)
    return jsonify({'threads': valid})


def _can_access_thread(thread_id, conv=None):
    """Super Admin : tout. Administrateur : ses conversations (+ non assignées / toutes selon ses permissions)."""
    from app.services.permissions import has_perm
    if current_user.role == 'super_admin' or has_perm(current_user, 'conversations.view_all'):
        return True
    if conv is None and thread_id:
        from app.models import Conversation as _Conv
        conv = _Conv.query.filter_by(thread_id=thread_id).first()
    if conv is None or conv.assigned_admin_id is None:
        return has_perm(current_user, 'conversations.view_unassigned')
    return conv.assigned_admin_id == current_user.id and has_perm(current_user, 'conversations.view_assigned')


def _thread_forbidden(client_id):
    if _can_access_thread(client_id):
        return None
    return jsonify({'error': "Cette conversation n'est pas assignée à votre compte."}), 403

# ── Pièces jointes du chat (photo / position / contact) ──
CHAT_UPLOAD_SUBDIR = os.path.join('uploads', 'chat')
CHAT_IMAGE_EXTS = {'jpg', 'jpeg', 'png', 'webp'}
CHAT_IMAGE_MAX_BYTES = 8 * 1024 * 1024


def _chat_image_signature_ok(head, ext):
    """Vérifie les octets réels du fichier (pas seulement l'extension)."""
    if ext in ('jpg', 'jpeg'):
        return head.startswith(b'\xff\xd8\xff')
    if ext == 'png':
        return head.startswith(b'\x89PNG\r\n\x1a\n')
    if ext == 'webp':
        return len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == b'WEBP'
    return False


def _clean_chat_attachment(raw):
    """Ne garde qu'une pièce jointe valide ; renvoie None sinon."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get('type')
    if kind == 'image':
        url = str(raw.get('url') or '')
        # Seuls les fichiers déposés via notre endpoint d'upload sont acceptés
        marker = '/static/uploads/chat/'
        if marker not in url:
            return None
        filename = url.rsplit('/', 1)[-1]
        if not re.fullmatch(r'[a-f0-9]{32}\.(jpg|jpeg|png|webp)', filename):
            return None
        return {'type': 'image', 'url': current_app.config['APP_BASE_URL'] + '/static/uploads/chat/' + filename}
    if kind == 'location':
        try:
            lat, lng = float(raw.get('lat')), float(raw.get('lng'))
        except (TypeError, ValueError):
            return None
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return None
        return {'type': 'location', 'lat': round(lat, 6), 'lng': round(lng, 6),
                'label': str(raw.get('label') or 'Position partagée')[:80]}
    if kind == 'contact':
        name = str(raw.get('name') or '').strip()[:80]
        phone = re.sub(r'[^0-9+ ]', '', str(raw.get('phone') or ''))[:25].strip()
        if not name or len(re.sub(r'\D', '', phone)) < 6:
            return None
        return {'type': 'contact', 'name': name, 'phone': phone}
    return None


CHAT_ATTACHMENT_PREVIEW = {'image': '📷 Photo', 'location': '📍 Position', 'contact': '👤 Contact'}


@admin.route('/admin/chats/<client_id>/upload', methods=['POST'])
@login_required
@admin_required
@csrf_protect
def upload_chat_attachment(client_id):
    _deny = _thread_forbidden(client_id)
    if _deny:
        return _deny
    import uuid as _uuid
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'Aucun fichier reçu.'}), 400
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
    if ext not in CHAT_IMAGE_EXTS:
        return jsonify({'error': 'Format non accepté (JPG, PNG ou WebP).'}), 400
    data = f.read(CHAT_IMAGE_MAX_BYTES + 1)
    if len(data) > CHAT_IMAGE_MAX_BYTES:
        return jsonify({'error': 'Image trop lourde (8 Mo maximum).'}), 400
    if not _chat_image_signature_ok(data[:16], ext):
        return jsonify({'error': "Le fichier n'est pas une image valide."}), 400
    folder = os.path.join(current_app.static_folder, CHAT_UPLOAD_SUBDIR)
    os.makedirs(folder, exist_ok=True)
    name = f"{_uuid.uuid4().hex}.{'jpg' if ext == 'jpeg' else ext}"
    with open(os.path.join(folder, name), 'wb') as out:
        out.write(data)
    log_audit("CHAT_ATTACHMENT_UPLOADED", "Chat", None, f"Image {name} pour la discussion {client_id}")
    return jsonify({'success': True, 'url': current_app.config['APP_BASE_URL'] + '/static/uploads/chat/' + name})


def _send_reply_email_async(app_obj, to_email, subject, html_body, text_body, send_fn):
    with app_obj.app_context():
        try:
            send_fn(to_email=to_email, subject=subject, html_content=html_body, text_content=text_body)
        except Exception:
            app_obj.logger.debug("Async concierge reply email failed", exc_info=True)


@admin.route('/admin/chats/<client_id>/send', methods=['POST'])
@login_required
@admin_required
def send_admin_chat_reply(client_id):
    _deny = _thread_forbidden(client_id)
    if _deny:
        return _deny
    import json as _json
    data = request.get_json(silent=True) or {}
    text = (data.get('text') or request.form.get('text') or '').strip()
    attachment = _clean_chat_attachment(data.get('attachment'))
    if data.get('attachment') and not attachment:
        return jsonify({'error': 'Pièce jointe invalide.'}), 400
    if not text and not attachment:
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'error': 'Message vide'}), 400
        flash('Le message ne peut pas être vide.', 'danger')
        return redirect(url_for('admin.chats', client_id=client_id))

    car_info = data.get('carInfo')
    if not car_info and request.form.get('car_name'):
        car_info = {
            'id': request.form.get('car_id'),
            'name': request.form.get('car_name'),
            'price': request.form.get('car_price'),
            'badge': request.form.get('car_badge') or 'VIP FLOTTE'
        }

    db_path = current_app.config['EXPRESS_DB_JSON']
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chats = exp_db.get('chats', [])
            chat = next((c for c in chats if c.get('id') == client_id or c.get('clientId') == client_id), None)
            now = datetime.utcnow().isoformat() + "Z"
            staff_display_name = (current_user.real_name or current_user.username or 'Conciergerie VIP 3M').strip()
            new_msg = {
                'id': f"msg-admin-{int(datetime.utcnow().timestamp()*1000)}",
                'sender': 'admin',
                'senderName': staff_display_name,
                'text': text,
                'timestamp': now,
                'carInfo': car_info
            }
            if attachment:
                new_msg['attachment'] = attachment
            preview = text or CHAT_ATTACHMENT_PREVIEW.get(attachment['type'] if attachment else '', '')
            if chat:
                chat['messages'] = chat.get('messages', [])
                chat['messages'].append(new_msg)
                chat['lastMessage'] = preview
                chat['lastMessageAt'] = now
                chat['unreadClient'] = chat.get('unreadClient', 0) + 1
                chat['unreadAdmin'] = 0
                chats = [c for c in chats if c is not chat]
                chats.insert(0, chat)
                exp_db['chats'] = chats
            else:
                chat = {
                    'id': client_id,
                    'clientId': client_id,
                    'clientName': data.get('client_name') or request.form.get('client_name') or 'Client VIP 3M',
                    'clientPhone': data.get('client_phone') or request.form.get('client_phone') or '',
                    'unreadAdmin': 0,
                    'unreadClient': 1,
                    'lastMessage': preview,
                    'lastMessageAt': now,
                    'messages': [new_msg]
                }
                chats.insert(0, chat)
                exp_db['chats'] = chats

            from app.services.client_notifications import push_client_notification
            push_client_notification(
                chat,
                new_msg['id'],
                "Nouveau message — Conciergerie 3M",
                preview,
                new_msg['senderName'],
                notif_type='chat',
                created_at=now,
            )

            with atomic_write(db_path) as f:
                _json.dump(exp_db, f, indent=2, ensure_ascii=False)

            # Optional non-blocking email notification when SMTP is configured and client has a real email
            client_email = (chat.get('clientEmail') or '').strip()
            if (
                client_email
                and '@' in client_email
                and not client_email.lower().endswith('.local')
                and not client_email.lower().endswith('@visiteur.3mservices.cm')
                and current_app.config.get('MAIL_SERVER')
                and current_app.config.get('MAIL_USERNAME')
                and current_app.config.get('MAIL_PASSWORD')
            ):
                try:
                    import threading
                    from html import escape as _html_escape
                    from app.services.email_service import send_email
                    app_obj = current_app._get_current_object()
                    public_url = (current_app.config.get('PUBLIC_SITE_URL') or '').rstrip('/')
                    chat_link = f"{public_url}/chat" if public_url else ''
                    safe_name = _html_escape(chat.get('clientName') or 'Client')
                    safe_preview = _html_escape(preview[:400])
                    html_body = (
                        f"<p>Bonjour {safe_name},</p>"
                        f"<p>La conciergerie <strong>3M SERVICES</strong> vient de vous répondre :</p>"
                        f"<blockquote style='border-left:3px solid #D62828;padding:8px 12px;background:#f8fafc;'>{safe_preview}</blockquote>"
                        + (f"<p><a href='{_html_escape(chat_link)}'>Ouvrir la discussion Conciergerie</a></p>" if chat_link else "")
                    )
                    text_body = f"Bonjour {chat.get('clientName') or 'Client'},\n\nRéponse 3M SERVICES : {preview}\n" + (f"\nOuvrir la discussion : {chat_link}" if chat_link else "")
                    threading.Thread(
                        target=lambda: _send_reply_email_async(app_obj, client_email, "Nouvelle réponse de la conciergerie 3M SERVICES", html_body, text_body, send_email),
                        daemon=True,
                    ).start()
                except Exception:
                    current_app.logger.debug("Optional concierge reply email skipped", exc_info=True)

            try:   # délais de réponse + journal (sans le contenu du message)
                from app.services.conversations import record_admin_reply
                record_admin_reply(chat.get('id') or client_id, current_user)
            except Exception as e:
                db.session.rollback()
                current_app.logger.warning(f"[conversation] réponse non suivie : {e}")

            if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': True, 'message': new_msg, 'unreadClient': chat.get('unreadClient', 0)})

            flash('Réponse transmise avec succès au client !', 'success')
            return redirect(url_for('admin.chats', client_id=client_id))
        except Exception as e:
            current_app.logger.error(f"Error saving chat reply: {e}")
            if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'error': str(e)}), 500

    return redirect(url_for('admin.chats', client_id=client_id))

def active_live_location(chat):
    """Position partagée en cours (None si arrêtée ou expirée)."""
    live = (chat or {}).get('liveLocation') or {}
    if not live.get('active') or live.get('lat') is None:
        return None
    try:
        expires = datetime.strptime(str(live.get('expiresAt', ''))[:19], '%Y-%m-%dT%H:%M:%S')
        updated = datetime.strptime(str(live.get('updatedAt', ''))[:19], '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None
    if expires <= datetime.utcnow():
        return None
    return {'lat': float(live['lat']), 'lng': float(live['lng']), 'accuracy': live.get('accuracy'),
            'updatedSeconds': max(0, int((datetime.utcnow() - updated).total_seconds()))}


@admin.route('/admin/chats/<client_id>/api/messages', methods=['GET'])
@login_required
@admin_required
def get_admin_chat_messages(client_id):
    _deny = _thread_forbidden(client_id)
    if _deny:
        return _deny
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chats = exp_db.get('chats', [])
            chat = next((c for c in chats if c.get('id') == client_id or c.get('clientId') == client_id), None)
            if chat:
                # Mark as read and hide legacy synthetic welcome bubbles
                chat['unreadAdmin'] = 0
                with atomic_write(db_path) as f:
                    _json.dump(exp_db, f, indent=2, ensure_ascii=False)
                clean_chat = dict(chat)
                _enrich_chat_profile(clean_chat, exp_db.get('customers', []))
                clean_chat['isOnline'] = _is_client_online(chat)
                clean_chat['liveLocation'] = active_live_location(chat)
                clean_chat['messages'] = _sanitize_messages_for_role(
                    chat.get('messages') or [],
                    current_user.role == 'super_admin'
                )
                return jsonify({'success': True, 'chat': clean_chat})
            return jsonify({'success': False, 'error': 'Conversation introuvable'}), 404
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': False, 'error': 'Base db.json introuvable'}), 404

@admin.route('/admin/chats/<client_id>/api/edit/<msg_id>', methods=['POST'])
@login_required
@admin_required
def edit_admin_chat_message(client_id, msg_id):
    _deny = _thread_forbidden(client_id)
    if _deny:
        return _deny
    import json as _json
    data = request.get_json(silent=True) or {}
    text = (data.get('text') or request.form.get('text') or '').strip()
    if not text:
        return jsonify({'error': 'Texte requis'}), 400

    db_path = current_app.config['EXPRESS_DB_JSON']
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chats = exp_db.get('chats', [])
            chat = next((c for c in chats if c.get('id') == client_id or c.get('clientId') == client_id), None)
            if not chat:
                return jsonify({'error': 'Conversation introuvable'}), 404
            msg = next((m for m in chat.get('messages', []) if m.get('id') == msg_id), None)
            if not msg:
                return jsonify({'error': 'Message introuvable'}), 404

            msg['text'] = text
            msg['isEdited'] = True
            msg['editedAt'] = datetime.utcnow().isoformat() + "Z"
            chat['lastMessage'] = text

            with atomic_write(db_path) as f:
                _json.dump(exp_db, f, indent=2, ensure_ascii=False)
            return jsonify({'success': True, 'message': msg})
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    return jsonify({'error': 'Base introuvable'}), 500

@admin.route('/admin/chats/<client_id>/api/delete/<msg_id>', methods=['POST'])
@login_required
@admin_required
def delete_admin_chat_message(client_id, msg_id):
    _deny = _thread_forbidden(client_id)
    if _deny:
        return _deny
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chats = exp_db.get('chats', [])
            chat = next((c for c in chats if c.get('id') == client_id or c.get('clientId') == client_id), None)
            if not chat:
                return jsonify({'error': 'Conversation introuvable'}), 404
            msg = next((m for m in chat.get('messages', []) if m.get('id') == msg_id), None)
            if not msg:
                return jsonify({'error': 'Message introuvable'}), 404

            now_iso = datetime.utcnow().isoformat() + "Z"
            actor_name = current_user.real_name or current_user.username or 'Administration'
            if not msg.get('isDeleted'):
                msg['originalText'] = msg.get('originalText') or msg.get('text') or ''
                if msg.get('attachment') and not msg.get('originalAttachment'):
                    msg['originalAttachment'] = msg.get('attachment')

            msg['isDeleted'] = True
            msg['text'] = "Ce message a été supprimé par l'administration."
            msg['attachment'] = None
            msg['deletedBy'] = 'admin'
            msg['deletedByName'] = actor_name
            msg['deletedAt'] = now_iso

            audit_list = exp_db.setdefault('deletedMessagesAudit', [])
            audit_list.insert(0, {
                'id': msg.get('id') or msg_id,
                'chatId': chat.get('id') or chat.get('clientId') or client_id,
                'clientId': chat.get('clientId') or chat.get('id') or client_id,
                'clientName': chat.get('clientName') or 'Client',
                'clientPhone': chat.get('clientPhone') or '',
                'sender': msg.get('sender') or 'admin',
                'senderName': msg.get('senderName') or actor_name,
                'originalText': msg.get('originalText') or '',
                'originalAttachment': msg.get('originalAttachment'),
                'deletedBy': 'admin',
                'deletedByName': actor_name,
                'deletedAt': now_iso,
                'sentAt': msg.get('timestamp') or now_iso,
                'reason': 'message_deleted',
            })
            if len(audit_list) > 2000:
                del audit_list[2000:]

            with atomic_write(db_path) as f:
                _json.dump(exp_db, f, indent=2, ensure_ascii=False)
            resp_msg = _sanitize_messages_for_role([msg], current_user.role == 'super_admin')[0]
            return jsonify({'success': True, 'message': resp_msg})
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    return jsonify({'error': 'Base introuvable'}), 500

@admin.route('/admin/chats/<client_id>/api/clear', methods=['POST'])
@login_required
@admin_required
def clear_admin_chat_thread(client_id):
    _deny = _thread_forbidden(client_id)
    if _deny:
        return _deny
    import json as _json
    db_path = current_app.config['EXPRESS_DB_JSON']
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                exp_db = _json.load(f)
            chats = exp_db.get('chats', [])
            chat = next((c for c in chats if c.get('id') == client_id or c.get('clientId') == client_id), None)
            if chat:
                now_iso = datetime.utcnow().isoformat() + "Z"
                actor_name = current_user.real_name or current_user.username or 'Administration'
                audit_list = exp_db.setdefault('deletedMessagesAudit', [])
                for m in (chat.get('messages') or []):
                    if not isinstance(m, dict) or str(m.get('id') or '').startswith('msg-welcome'):
                        continue
                    audit_list.insert(0, {
                        'id': m.get('id') or '',
                        'chatId': chat.get('id') or chat.get('clientId') or client_id,
                        'clientId': chat.get('clientId') or chat.get('id') or client_id,
                        'clientName': chat.get('clientName') or 'Client',
                        'clientPhone': chat.get('clientPhone') or '',
                        'sender': m.get('sender') or 'client',
                        'senderName': m.get('senderName') or chat.get('clientName') or 'Client',
                        'originalText': m.get('originalText') or m.get('text') or '',
                        'originalAttachment': m.get('originalAttachment') or m.get('attachment'),
                        'deletedBy': 'admin',
                        'deletedByName': actor_name,
                        'deletedAt': now_iso,
                        'sentAt': m.get('timestamp') or now_iso,
                        'reason': 'thread_cleared',
                    })
                if len(audit_list) > 2000:
                    del audit_list[2000:]
                chat['messages'] = []
                chat['lastMessage'] = "Discussion réinitialisée"
                with atomic_write(db_path) as f:
                    _json.dump(exp_db, f, indent=2, ensure_ascii=False)
                return jsonify({'success': True})
            return jsonify({'error': 'Conversation introuvable'}), 404
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    return jsonify({'error': 'Base introuvable'}), 500


# ==============================================================================
# OVERDUE VEHICLE RETURNS MANAGEMENT (Dashboard & Missions)
# ==============================================================================
@admin.route('/admin/trips/<int:trip_id>/mark-returned', methods=['POST'])
@login_required
@admin_required
def mark_trip_returned(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route and trip.route.agency_id != current_user.agency_id:
        flash("Accès refusé à cette mission.", "danger")
        return redirect(url_for('admin.dashboard'))

    trip.status = 'completed'
    trip.actual_arrival = datetime.now()
    cond_state = (request.form.get('condition_state') or '').strip().lower()
    needs_maint = (request.form.get('needs_maintenance') == '1') or (cond_state in ('damaged', 'maintenance', 'endommagé'))
    if trip.bus:
        if needs_maint:
            trip.bus.status = 'maintenance'
        elif trip.bus.status != 'maintenance':
            trip.bus.status = 'active'

    car_label = f"{trip.bus.brand or ''} {trip.bus.model or ''} ({trip.bus.bus_number})".strip() if trip.bus else f"Mission #{trip.id}"
    client_label = _trip_client_label(trip) or 'Client'
    now_str = datetime.now().strftime("%d/%m/%Y à %H:%M")

    db.session.commit()
    log_audit("VEHICLE_RETURNED", "Trip", trip.id, f"Véhicule restitué: {car_label} — Client: {client_label}")
    try:
        trigger_notification(
            title=f"Restitution validée : {car_label}",
            message=f"Le véhicule {car_label} ({client_label}) a été marqué comme restitué le {now_str} par {current_user.real_name or current_user.username}.",
            category="booking",
            agency_id=trip.route.agency_id if trip.route else current_user.agency_id,
        )
    except Exception:
        pass
    flash(f"Restitution validée pour {car_label} ({client_label}). Le véhicule est désormais disponible.", "success")
    return redirect(request.referrer or url_for('admin.dashboard'))


@admin.route('/admin/trips/<int:trip_id>/extend-return', methods=['POST'])
@login_required
@admin_required
def extend_trip_return(trip_id):
    trip = Trip.query.filter_by(id=trip_id, is_deleted=False).first_or_404()
    if current_user.role != 'super_admin' and trip.route and trip.route.agency_id != current_user.agency_id:
        flash("Accès refusé à cette mission.", "danger")
        return redirect(url_for('admin.dashboard'))

    now = datetime.now()
    new_arrival_str = (request.form.get('new_arrival_time') or '').strip()
    extend_days = request.form.get('extend_days', type=int)

    new_dt = None
    if new_arrival_str:
        for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                new_dt = datetime.strptime(new_arrival_str[:16], fmt)
                break
            except ValueError:
                continue
    elif extend_days and extend_days > 0:
        base_dt = max(now, trip.arrival_time) if trip.arrival_time else now
        new_dt = base_dt + timedelta(days=min(extend_days, 90))

    if not new_dt:
        flash("Veuillez choisir une nouvelle date de restitution valide.", "danger")
        return redirect(request.referrer or url_for('admin.dashboard'))

    if trip.departure_time and new_dt <= trip.departure_time:
        flash("La nouvelle date de restitution doit être postérieure au départ.", "danger")
        return redirect(request.referrer or url_for('admin.dashboard'))

    old_str = trip.arrival_time.strftime('%d/%m/%Y %H:%M') if trip.arrival_time else '—'
    trip.arrival_time = new_dt
    db.session.commit()
    car_label = f"{trip.bus.brand or ''} {trip.bus.model or ''} ({trip.bus.bus_number})".strip() if trip.bus else f"Mission #{trip.id}"
    log_audit("TRIP_EXTENDED", "Trip", trip.id, f"Restitution prolongée ({car_label}): {old_str} -> {new_dt.strftime('%d/%m/%Y %H:%M')}")
    flash(f"Restitution prolongée pour {car_label} jusqu'au {new_dt.strftime('%d/%m/%Y à %H:%M')}.", "success")
    return redirect(request.referrer or url_for('admin.dashboard'))


# ==============================================================================
# ADMIN CLIENT PROMO ACTIVATION
# ==============================================================================
def _sync_client_promo_to_db_json(user):
    """Synchronise le statut Promo VIP d'un client vers Express db.json (customers)."""
    import json as _json
    db_path = current_app.config.get('EXPRESS_DB_JSON')
    if not db_path or not os.path.exists(db_path):
        return
    try:
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = _json.load(f)
        customers = exp_db.setdefault('customers', [])
        u_email = (user.email or '').strip().lower()
        u_phone_digits = ''.join(ch for ch in (user.phone or '') if ch.isdigit())
        u_phone_tail = u_phone_digits[-8:] if len(u_phone_digits) >= 8 else ''
        u_acct = (user.external_account or user.username or '').strip().lower()

        matched = None
        for c in customers:
            c_email = str(c.get('email') or '').strip().lower()
            c_acct = str(c.get('accountNumber') or c.get('id') or '').strip().lower()
            c_digits = ''.join(ch for ch in str(c.get('phone') or '') if ch.isdigit())
            c_tail = c_digits[-8:] if len(c_digits) >= 8 else ''
            if (u_acct and c_acct == u_acct) or (u_email and c_email == u_email) or (u_phone_tail and c_tail == u_phone_tail):
                matched = c
                break

        promo_payload = {
            'isPromoActive': bool(user.is_promo_active),
            'promoDiscount': int(user.promo_discount or 0) if user.is_promo_active else 0,
            'promoLabel': (user.promo_label or '') if user.is_promo_active else '',
            'promoExpiresAt': user.promo_expires_at.isoformat() if (user.is_promo_active and user.promo_expires_at) else None,
        }
        if matched is not None:
            matched.update(promo_payload)
            if user.is_promo_active:
                matched['tier'] = f"Promo VIP -{promo_payload['promoDiscount']}%" if promo_payload['promoDiscount'] else 'Promo VIP'
            elif str(matched.get('tier') or '').startswith('Promo VIP'):
                matched['tier'] = 'Bronze VIP'
            matched['updatedAt'] = datetime.utcnow().isoformat() + 'Z'
        else:
            customers.insert(0, {
                'id': f"CUST-{user.id}",
                'accountNumber': user.external_account or user.client_code or user.username,
                'name': user.real_name or user.username,
                'username': user.username,
                'email': user.email or '',
                'phone': user.phone or '',
                'city': user.city or 'Yaoundé',
                'status': 'Actif VIP',
                'tier': f"Promo VIP -{promo_payload['promoDiscount']}%" if user.is_promo_active else 'Bronze VIP',
                **promo_payload,
                'createdAt': datetime.utcnow().isoformat() + 'Z',
                'updatedAt': datetime.utcnow().isoformat() + 'Z',
            })

        with atomic_write(db_path) as f:
            _json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as exc:
        current_app.logger.warning(f"Error syncing client promo to db.json: {exc}")


def _notify_client_promo_in_chat(user):
    """Envoie un message automatique dans le chat du client lorsqu'une promo est activée."""
    if not user or not user.is_promo_active:
        return
    import json as _json
    db_path = current_app.config.get('EXPRESS_DB_JSON')
    if not db_path or not os.path.exists(db_path):
        return
    try:
        with open(db_path, 'r', encoding='utf-8') as f:
            exp_db = _json.load(f)
        chats = exp_db.setdefault('chats', [])
        u_email = (user.email or '').strip().lower()
        u_phone_digits = ''.join(ch for ch in (user.phone or '') if ch.isdigit())
        u_phone_tail = u_phone_digits[-8:] if len(u_phone_digits) >= 8 else ''
        u_keys = {
            str(k).strip().lower()
            for k in (user.external_account, user.client_code, user.username)
            if k
        }

        target_chat = None
        for ch in chats:
            if ch.get('mergedInto'):
                continue
            c_id = str(ch.get('id') or '').strip().lower()
            c_cid = str(ch.get('clientId') or '').strip().lower()
            c_email = str(ch.get('clientEmail') or '').strip().lower()
            c_digits = ''.join(ch_c for ch_c in str(ch.get('clientPhone') or '') if ch_c.isdigit())
            c_tail = c_digits[-8:] if len(c_digits) >= 8 else ''
            if (c_id in u_keys) or (c_cid in u_keys) or (u_email and c_email == u_email) or (u_phone_tail and c_tail == u_phone_tail):
                target_chat = ch
                break

        now_iso = datetime.utcnow().isoformat() + 'Z'
        disc = int(user.promo_discount or 10)
        label = user.promo_label or f"Promo VIP -{disc}%"
        exp_note = f"\n• Valable jusqu'au : {user.promo_expires_at.strftime('%d/%m/%Y')}" if user.promo_expires_at else ""
        client_display = user.real_name or user.username or "Client VIP"

        msg_text = (
            f"🎉 Offre Promo VIP Activée !\n"
            f"Bonjour {client_display}, l'administration 3M SERVICES vient d'activer votre offre « {label} » (-{disc}%).{exp_note}\n"
            f"✅ Cette réduction sera appliquée automatiquement lors de votre prochaine réservation sur le site."
        )
        new_msg = {
            'id': f"msg-promo-{int(datetime.utcnow().timestamp() * 1000)}",
            'sender': 'admin',
            'senderName': 'Conciergerie VIP 3M',
            'text': msg_text,
            'promoInfo': {
                'isPromoActive': True,
                'promoDiscount': disc,
                'promoLabel': label,
                'promoExpiresAt': user.promo_expires_at.isoformat() if user.promo_expires_at else None,
            },
            'timestamp': now_iso,
        }
        notif_entry = {
            'id': f"notif-promo-{int(datetime.utcnow().timestamp() * 1000)}",
            'msgId': new_msg['id'],
            'title': f"🎉 Promo VIP -{disc}% activée !",
            'message': f"Votre offre « {label} » (-{disc}%) sera appliquée automatiquement sur vos réservations.",
            'senderName': 'Conciergerie VIP 3M',
            'type': 'promo',
            'read': False,
            'createdAt': now_iso,
        }

        if target_chat is None:
            chat_key = user.external_account or user.client_code or user.username
            target_chat = {
                'id': chat_key,
                'clientId': chat_key,
                'clientName': client_display,
                'clientPhone': user.phone or '',
                'clientEmail': user.email or '',
                'unreadAdmin': 0,
                'unreadClient': 1,
                'createdAt': now_iso,
                'lastMessageAt': now_iso,
                'lastMessage': new_msg['text'],
                'messages': [new_msg],
                'clientNotifications': [notif_entry],
            }
            chats.insert(0, target_chat)
        else:
            target_chat.setdefault('messages', []).append(new_msg)
            target_chat.setdefault('clientNotifications', []).insert(0, notif_entry)
            target_chat['unreadClient'] = int(target_chat.get('unreadClient') or 0) + 1
            target_chat['lastMessage'] = new_msg['text']
            target_chat['lastMessageAt'] = now_iso

        with atomic_write(db_path) as f:
            _json.dump(exp_db, f, indent=2, ensure_ascii=False)
    except Exception as exc:
        current_app.logger.warning(f"Error sending promo chat notification: {exc}")


@admin.route('/admin/users/<int:id>/toggle-promo', methods=['POST'])
@login_required
@admin_required
def toggle_client_promo(id):
    user = User.query.filter_by(id=id, role='client', is_deleted=False).first_or_404()
    action = (request.form.get('action') or 'activate').strip().lower()

    if action == 'deactivate':
        user.is_promo_active = False
        user.promo_discount = 0
        user.promo_label = None
        user.promo_expires_at = None
        db.session.commit()
        _sync_client_promo_to_db_json(user)
        log_audit("CLIENT_PROMO_DEACTIVATED", "User", user.id, f"Promo désactivée pour {user.real_name or user.username}")
        flash(f"Promotion désactivée pour {user.real_name or user.username}.", "info")
    else:
        discount = request.form.get('promo_discount', type=int)
        if discount is None or discount <= 0:
            discount = 10
        discount = max(1, min(90, discount))
        label = (request.form.get('promo_label') or '').strip()[:120] or f"Promo VIP -{discount}%"
        exp_raw = (request.form.get('promo_expires_at') or '').strip()
        exp_dt = None
        if exp_raw:
            try:
                exp_dt = datetime.strptime(exp_raw[:10], '%Y-%m-%d').replace(hour=23, minute=59, second=59)
            except ValueError:
                exp_dt = None

        user.is_promo_active = True
        user.promo_discount = discount
        user.promo_label = label
        user.promo_expires_at = exp_dt
        db.session.commit()
        _sync_client_promo_to_db_json(user)
        _notify_client_promo_in_chat(user)
        log_audit("CLIENT_PROMO_ACTIVATED", "User", user.id, f"Promo activée ({discount}% — {label}) pour {user.real_name or user.username}")
        flash(f"Promo VIP (-{discount}% · {label}) activée pour {user.real_name or user.username} et message envoyé dans le chat !", "success")

    return redirect(request.referrer or url_for('admin.users'))
