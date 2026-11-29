import os
import io
import qrcode
import base64
from datetime import datetime
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Image, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from flask import current_app

def generate_ticket_qr(booking):
    """Generates a base64 encoded QR code string for the booking"""
    agency_name = booking.trip.route.agency.name if booking.trip and booking.trip.route and booking.trip.route.agency else '3M SERVICES'
    client_ref = f"REF-{booking.user.id:05d}" if booking.user else "N/A"
    
    # Rich, human-readable QR code content
    qr_data = "\n".join([
        f"=== 3M SERVICES - BILLET ELECTRONIQUE ===",
        f"Agence       : {agency_name}",
        f"Code Billet  : {booking.booking_code or booking.id}",
        f"Ref. Client  : {client_ref}",
        f"Passager     : {booking.passenger_name or 'N/A'}",
        f"Trajet       : {booking.trip.route.origin} → {booking.trip.route.destination}",
        f"Depart       : {booking.trip.departure_time.strftime('%d/%m/%Y a %H:%M')}",
        f"Arrivee      : {booking.trip.arrival_time.strftime('%d/%m/%Y a %H:%M') if booking.trip.arrival_time else 'N/A'}",
        f"Siege        : {booking.seat_number or 'N/A'}",
        f"Statut Pmt   : {(booking.payment_status or '').upper()}",
        f"Prix         : {int(booking.price_paid or 0):,} FCFA",
        f"=====================================",
    ])
    
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(qr_data)
    qr.make(fit=True)
    
    img = qr.make_image(fill_color="black", back_color="white")
    
    # Save to bytes
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
    
    return img_str, buffered.getvalue()

def generate_pdf_ticket(booking):
    """Generates a professional branded PDF ticket/receipt matching the official 3M SERVICES design."""
    from app.utils.pdf_branding import BRAND_BORDER, BRAND_CRIMSON, BRAND_TEXT, make_platypus_page_decorator
    buffer = io.BytesIO()

    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=46, leftMargin=46, topMargin=135, bottomMargin=68)
    styles = getSampleStyleSheet()

    normal_style = ParagraphStyle('BrandedNormal', parent=styles['Normal'], fontName='Courier', fontSize=8.8, leading=13, textColor=BRAND_TEXT)

    elements = []

    # Generate QR Code
    b64_str, qr_bytes = generate_ticket_qr(booking)
    qr_img = Image(io.BytesIO(qr_bytes), width=1.4*inch, height=1.4*inch)
    qr_img.hAlign = 'RIGHT'

    # Information Table Data
    bus = booking.trip.bus if booking.trip else None
    vehicle_info = f"{getattr(bus, 'brand', '') or ''} {getattr(bus, 'model', '') or getattr(bus, 'bus_number', '')}".strip() if bus else 'SUV VIP 4x4'
    plate = getattr(bus, 'bus_number', None) or getattr(bus, 'license_plate', None)
    if plate and plate not in vehicle_info:
        vehicle_info += f" ({plate})"

    data = [
        ['Référence du contrat', str(booking.booking_code or booking.id or '')],
        ['Client VIP', str(booking.passenger_name or (booking.user.real_name if booking.user else '') or (booking.user.username if booking.user else '') or 'Non spécifié')],
        ['Téléphone Client', str((booking.user.phone if booking.user else None) or "Non spécifié")],
        ['Mission / Itinéraire', f"{booking.trip.route.origin if booking.trip and booking.trip.route else ''} -> {booking.trip.route.destination if booking.trip and booking.trip.route else ''}"],
        ['Départ', booking.trip.departure_time.strftime('%d/%m/%Y à %H:%M') if booking.trip and booking.trip.departure_time else '—'],
        ['Restitution', booking.trip.arrival_time.strftime('%d/%m/%Y à %H:%M') if booking.trip and booking.trip.arrival_time else '—'],
        ['Véhicule VIP', vehicle_info],
        ['Statut Paiement', 'PAYÉ' if booking.payment_status == 'paid' else str(booking.payment_status or '').upper()],
        ['TOTAL', f"{int(booking.price_paid or 0):,} FCFA".replace(',', ' ')]
    ]

    # Crisp red-bordered table matching reference design
    t = Table(data, colWidths=[145, 235])
    t.setStyle(TableStyle([
        ('TEXTCOLOR', (0, 0), (0, -1), BRAND_CRIMSON),
        ('TEXTCOLOR', (1, 0), (1, -2), BRAND_TEXT),
        ('TEXTCOLOR', (1, -1), (1, -1), BRAND_CRIMSON),
        ('FONTNAME', (0, 0), (0, -1), 'Times-Italic'),
        ('FONTNAME', (1, 0), (1, -2), 'Courier'),
        ('FONTNAME', (1, -1), (1, -1), 'Courier-Bold'),
        ('FONTSIZE', (0, 0), (0, -1), 10),
        ('FONTSIZE', (1, 0), (1, -1), 9.2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 8),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.7, BRAND_BORDER),
    ]))

    outer_table = Table([[t, qr_img]], colWidths=[385, 118])
    outer_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
    ]))

    elements.append(outer_table)
    elements.append(Spacer(1, 22))

    terms_text = (
        "<b>Conditions de location &amp; conciergerie VIP :</b><br/>"
        "1. Présentation d'une pièce d'identité valide ou passeport requise lors de la remise des clés.<br/>"
        "2. Assurance tous risques et assistance routière 24h/24 incluses.<br/>"
        "3. Le QR Code certifie l'authenticité du contrat officiel 3M SERVICES SARL."
    )
    elements.append(Paragraph(terms_text, normal_style))

    on_first, on_later = make_platypus_page_decorator(
        title="Facture & Reçu",
        doc_ref=f"Réf  n°{booking.booking_code or booking.id}",
        date_str=datetime.utcnow().strftime('%d/%m/%y'),
    )
    doc.build(elements, onFirstPage=on_first, onLaterPages=on_later)

    pdf_bytes = buffer.getvalue()
    buffer.close()

    return pdf_bytes, b64_str


def generate_parcel_qr(parcel):
    """Generates a base64 encoded QR code string for the parcel"""
    qr_data = f"PARCEL:{parcel.tracking_number}|SENDER:{parcel.sender_name}|RECEIVER:{parcel.receiver_name}|ROUTE:{parcel.trip.route.origin if parcel.trip else parcel.agency.city}-{parcel.receiver_city}|WT:{parcel.weight}kg|PRICE:{parcel.price}|STATUS:{parcel.status}"
    
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=4,
    )
    qr.add_data(qr_data)
    qr.make(fit=True)
    
    img = qr.make_image(fill_color="black", back_color="white")
    
    # Save to bytes
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
    
    return img_str, buffered.getvalue()


def generate_pdf_parcel(parcel):
    """Generates a professional PDF bordereau for the parcel using ReportLab"""
    buffer = io.BytesIO()
    
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40)
    styles = getSampleStyleSheet()
    
    # Custom Styles
    title_style = ParagraphStyle(
        'CustomTitle', parent=styles['Heading1'], fontSize=22, textColor=colors.HexColor('#C92A2A'), spaceAfter=20, alignment=1
    )
    normal_style = styles['Normal']
    
    elements = []
    
    # Header: Logo & Title
    logo_path = os.path.join(current_app.root_path, 'static', 'logorv.png')
    if os.path.exists(logo_path):
        img = Image(logo_path, width=2.5*inch, height=0.8*inch, kind='proportional')
        img.hAlign = 'CENTER'
        elements.append(img)
        elements.append(Spacer(1, 10))
    
    elements.append(Paragraph("Bordereau d'Expédition de Colis", title_style))
    elements.append(Spacer(1, 10))
    
    # Generate QR Code
    b64_str, qr_bytes = generate_parcel_qr(parcel)
    qr_img = Image(io.BytesIO(qr_bytes), width=1.5*inch, height=1.5*inch)
    qr_img.hAlign = 'RIGHT'
    
    # Information Table Data
    data = [
        ['CODE DE SUIVI (TRACKING):', str(parcel.tracking_number)],
        ['EXPÉDITEUR:', f"{parcel.sender_name} ({parcel.sender_phone or ''})"],
        ['DESTINATAIRE:', f"{parcel.receiver_name} ({parcel.receiver_phone})"],
        ['ADRESSE LIVRAISON:', parcel.receiver_address or "Non spécifiée"],
        ['ITINÉRAIRE:', f"{parcel.trip.route.origin if parcel.trip else parcel.agency.city} ➔ {parcel.receiver_city}"],
        ['DATE D\'EXPÉDITION:', parcel.created_at.strftime('%d/%m/%Y')],
        ['TYPE DE COLIS:', parcel.parcel_type],
        ['DESCRIPTION:', parcel.description],
        ['POIDS / QUANTITÉ:', f"{parcel.weight} kg / {parcel.num_items} pièce(s)"],
        ['ASSURANCE:', 'OUI' if parcel.has_insurance else 'NON'],
        ['FRAIS D\'EXPÉDITION:', f"{int(parcel.price)} FCFA"],
        ['STATUT DU PAIEMENT:', 'PAYÉ' if parcel.payment_status == 'paid' else parcel.payment_status.upper()]
    ]
    
    # Create Table
    t = Table(data, colWidths=[200, 250])
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8f9fa')),
        ('TEXTCOLOR', (0, 0), (0, -1), colors.HexColor('#6c757d')),
        ('TEXTCOLOR', (1, 0), (1, -1), colors.black),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTNAME', (1, 0), (1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 8),
        ('LINEBELOW', (0, 0), (-1, -2), 0.5, colors.lightgrey),
    ]))
    
    # Add Table and QR Code side by side (using an outer table)
    outer_data = [
        [t, qr_img]
    ]
    outer_table = Table(outer_data, colWidths=[400, 120])
    outer_table.setStyle(TableStyle([
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ('ALIGN', (1,0), (1,0), 'RIGHT')
    ]))
    
    elements.append(outer_table)
    elements.append(Spacer(1, 20))
    
    # Footer info
    terms_text = (
        "<b>Conditions d'expédition :</b><br/>"
        "1. Le destinataire doit présenter une pièce d'identité valide et le code de suivi pour retirer le colis.<br/>"
        "2. Les colis fragiles doivent être signalés à l'enregistrement.<br/>"
        "3. 3M SERVICES n'est pas responsable des articles de valeur non déclarés ou non assurés.<br/>"
        "4. Suivi disponible en temps réel sur notre application web."
    )
    elements.append(Paragraph(terms_text, normal_style))
    
    elements.append(Spacer(1, 30))
    elements.append(Paragraph("<b>Contactez-nous :</b> contact@3mservice.shop | +237 698 103 282", ParagraphStyle('CenterBold', parent=normal_style, alignment=1)))
    
    # Build PDF
    doc.build(elements)
    
    pdf_bytes = buffer.getvalue()
    buffer.close()
    
    return pdf_bytes, b64_str

