"""
Unified 3M SERVICES SARL PDF Branding Helper
Matches the official clean red-accented invoice/document design:
- Top-left red italic serif title
- Top-right 3M SERVICES logo (logorv.png)
- Crisp crimson-bordered tables on pure white background
- Full-bleed solid 3M red footer bar (#E20713) with white italic contact info
"""
import os
from datetime import datetime
from flask import current_app
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader

BRAND_RED = colors.HexColor('#E20713')
BRAND_CRIMSON = colors.HexColor('#9B1B1B')
BRAND_TEXT = colors.HexColor('#6E2323')
BRAND_BORDER = colors.HexColor('#B43A3A')
BRAND_MUTED = colors.HexColor('#7A4B4B')

FOOTER_HEIGHT = 50
COMPANY_NAME = "3M SERVICES SARL"
COMPANY_ADDRESS = "Tsinga Face FECAFOOT, Yaoundé"
COMPANY_PHONE = "+237 698 66 87 61"
COMPANY_EMAIL = "contact@3mservice.shop"
COMPANY_WEB = "www.3mservice.shop"


def get_logo_path():
    try:
        p = os.path.join(current_app.static_folder, 'logorv.png')
        if os.path.exists(p):
            return p
        p2 = os.path.join(current_app.root_path, 'static', 'logorv.png')
        if os.path.exists(p2):
            return p2
    except Exception:
        pass
    return None


def draw_red_footer(c, page_w):
    """Draw the signature full-bleed solid red bottom bar with white italic contact info."""
    c.saveState()
    c.setFillColor(BRAND_RED)
    c.rect(0, 0, page_w, FOOTER_HEIGHT, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont('Times-Italic', 10.5)
    y_text = FOOTER_HEIGHT * 0.42
    c.drawString(42, y_text, COMPANY_PHONE)
    c.drawCentredString(page_w / 2.0, y_text, COMPANY_EMAIL)
    c.drawRightString(page_w - 42, y_text, COMPANY_WEB)
    c.restoreState()


def draw_branded_header(c, page_w, page_h, title="Facture", date_str=None, doc_ref=None):
    """Draw top-left red italic title + top-right 3M logo + optional date/ref metadata."""
    c.saveState()
    # Top-left title
    title_size = 30 if len(title) <= 14 else (22 if len(title) <= 28 else 16)
    c.setFillColor(BRAND_RED)
    c.setFont('Times-BoldItalic', title_size)
    c.drawString(46, page_h - 68, title)

    # Top-right 3M Services logo
    logo_path = get_logo_path()
    if logo_path:
        try:
            c.drawImage(
                ImageReader(logo_path),
                page_w - 118,
                page_h - 102,
                width=72,
                height=72,
                mask='auto',
                preserveAspectRatio=True,
            )
        except Exception:
            pass

    # Optional date & ref under title
    y_meta = page_h - 104
    c.setFillColor(BRAND_TEXT)
    c.setFont('Courier', 9.5)
    if date_str:
        c.drawString(46, y_meta, date_str)
        y_meta -= 14
    if doc_ref:
        c.drawString(46, y_meta, doc_ref)
        y_meta -= 14

    c.restoreState()
    return y_meta


def make_platypus_page_decorator(title="Document 3M", doc_ref=None, date_str=None):
    """Return an onFirstPage/onLaterPages callback for ReportLab SimpleDocTemplate."""
    dt = date_str or datetime.utcnow().strftime('%d/%m/%y')

    def _on_first_page(c, doc):
        page_w, page_h = doc.pagesize
        draw_branded_header(c, page_w, page_h, title=title, date_str=dt, doc_ref=doc_ref)
        draw_red_footer(c, page_w)

    def _on_later_pages(c, doc):
        page_w, page_h = doc.pagesize
        c.saveState()
        c.setFillColor(BRAND_CRIMSON)
        c.setFont('Times-Italic', 10)
        c.drawString(46, page_h - 32, f"{title} — {doc_ref or COMPANY_NAME}")
        c.setStrokeColor(BRAND_BORDER)
        c.setLineWidth(0.6)
        c.line(46, page_h - 38, page_w - 46, page_h - 38)
        c.restoreState()
        draw_red_footer(c, page_w)

    return _on_first_page, _on_later_pages
