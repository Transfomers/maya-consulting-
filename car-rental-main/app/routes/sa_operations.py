"""Super Admin & General Admin — Rapports & Exploitation (3M-OPS) routes & server-side RBAC."""
import csv
import io
import json
from datetime import datetime, timedelta
from functools import wraps

from flask import Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.models import Agency, DailyOperationReport
from app.routes.superadmin import _check_csrf, superadmin_bp
from app.services.daily_operations import (
    SHIFT_PRESETS,
    WAT,
    WORKFLOW_STATUSES,
    aggregate_and_reconcile,
    archive_report,
    create_corrected_version,
    ensure_operations_schema,
    generate_daily_report,
    reject_report,
    render_operation_report_pdf,
    submit_report_for_validation,
    update_report_observations,
    validate_report,
)
from app.services.permissions import super_admin_only

AUTHORIZED_REPORT_ROLES = {'super_admin', 'admin', 'manager', 'agency_admin', 'general_admin'}


def _ops_staff_required(fn):
    """Server-side RBAC: allow Super Admin and General/Agency Administrators; block clients/unauthorized roles."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role not in AUTHORIZED_REPORT_ROLES:
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def _agency_scope_id():
    """Enforce agency-level isolation for non-Super Admin users."""
    if current_user.role == 'super_admin':
        raw = request.args.get('agency_id', type=int) or request.form.get('agency_id', type=int)
        return raw or None
    return current_user.agency_id


def _assert_can_access_report(doc: DailyOperationReport):
    if current_user.role != 'super_admin' and current_user.agency_id and doc.agency_id and doc.agency_id != current_user.agency_id:
        abort(403)


def _resolve_date_filter(preset: str, date_from: str, date_to: str):
    today_wat = (datetime.utcnow() + WAT).date()
    if preset == 'yesterday':
        d1 = d2 = today_wat - timedelta(days=1)
    elif preset == '7d':
        d1, d2 = today_wat - timedelta(days=6), today_wat
    elif preset == 'month':
        d1, d2 = today_wat.replace(day=1), today_wat
    elif preset == 'custom' and date_from and date_to:
        try:
            d1 = datetime.strptime(date_from, '%Y-%m-%d').date()
            d2 = datetime.strptime(date_to, '%Y-%m-%d').date()
        except Exception:
            d1 = d2 = today_wat
    else:
        d1 = d2 = today_wat
    p_start = datetime(d1.year, d1.month, d1.day, 0, 0, 0) - WAT
    p_end = datetime(d2.year, d2.month, d2.day, 23, 59, 59) - WAT
    return d1, d2, p_start, p_end


@superadmin_bp.route('/superadmin/operations', methods=['GET'])
@login_required
@_ops_staff_required
def operations():
    ensure_operations_schema()
    today_wat = (datetime.utcnow() + WAT).date()
    agency_id = _agency_scope_id()

    # Live KPI summary for selected period (real DB records)
    period_preset = (request.args.get('period') or 'today').strip()
    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()
    d1, d2, p_start, p_end = _resolve_date_filter(period_preset, date_from, date_to)
    live_snap = aggregate_and_reconcile(p_start, p_end, agency_id=agency_id)

    # Searchable historical archive query
    q_ref = (request.args.get('q') or '').strip()
    q_type = (request.args.get('type') or '').strip()
    q_status = (request.args.get('status') or '').strip()
    q_operator = (request.args.get('operator') or '').strip()

    query = DailyOperationReport.query
    if agency_id:
        query = query.filter(DailyOperationReport.agency_id == agency_id)
    if q_ref:
        query = query.filter(DailyOperationReport.reference.ilike(f'%{q_ref}%'))
    if q_type in ('daily', 'shift'):
        query = query.filter_by(report_type=q_type)
    if q_status in WORKFLOW_STATUSES:
        query = query.filter_by(status=q_status)
    if q_operator:
        query = query.filter(DailyOperationReport.operator_name.ilike(f'%{q_operator}%'))

    reports = query.order_by(DailyOperationReport.period_start.desc(), DailyOperationReport.version.desc(), DailyOperationReport.id.desc()).all()

    enriched = []
    for r in reports:
        try:
            snap = json.loads(r.snapshot_json or '{}')
        except Exception:
            snap = {}
        enriched.append({'report': r, 'kpis': snap.get('kpis', {}), 'discrepancies': snap.get('discrepancies', [])})

    # Optional CSV export for Super Admin
    if request.args.get('export') == 'csv' and current_user.role == 'super_admin':
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(['Reference', 'Version', 'Date', 'Quart', 'Agence', 'Operateur', 'Statut', 'Operations', 'Facture_FCFA', 'Encaisse_FCFA', 'Depenses_FCFA', 'Flux_Net_FCFA'])
        for row in enriched:
            r, k = row['report'], row['kpis']
            w.writerow([
                r.reference, r.version, r.report_date or '', r.shift_label, r.agency_name,
                r.operator_name or '', r.status, k.get('total_operations', 0),
                k.get('total_invoiced', 0), k.get('total_collected', 0),
                k.get('total_expenses', 0), k.get('net_cash_movement', 0),
            ])
        return Response(
            out.getvalue(),
            mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename="3M-OPS-Archive-{today_wat.isoformat()}.csv"'},
        )

    agencies = Agency.query.order_by(Agency.name.asc()).all()
    return render_template(
        'superadmin/operations_list.html',
        reports=enriched,
        live_kpis=live_snap.get('kpis', {}),
        live_discrepancies=live_snap.get('discrepancies', []),
        shift_presets=SHIFT_PRESETS,
        status_labels=WORKFLOW_STATUSES,
        agencies=agencies,
        selected_agency_id=agency_id,
        period_preset=period_preset,
        date_from=d1.strftime('%Y-%m-%d'),
        date_to=d2.strftime('%Y-%m-%d'),
        today_str=today_wat.strftime('%Y-%m-%d'),
    )


@superadmin_bp.route('/superadmin/operations/generate', methods=['POST'])
@login_required
@_ops_staff_required
def operations_generate():
    ensure_operations_schema()
    _check_csrf()
    date_raw = (request.form.get('report_date') or '').strip()
    preset_key = (request.form.get('shift_preset') or 'daily').strip()
    notes = (request.form.get('notes') or '').strip()[:1500]
    operator_name = (request.form.get('operator_name') or current_user.real_name or current_user.username).strip()[:120]
    agency_id = _agency_scope_id()

    try:
        day = datetime.strptime(date_raw, '%Y-%m-%d').date()
    except Exception:
        day = (datetime.utcnow() + WAT).date()

    doc, created = generate_daily_report(
        target_date=day,
        preset_key=preset_key,
        agency_id=agency_id,
        operator=current_user,
        operator_name=operator_name,
        notes=notes,
    )
    if created:
        flash(f"Rapport d'exploitation « {doc.reference} » généré avec succès.", 'success')
    else:
        flash(f"Le rapport « {doc.reference} » existe déjà pour cette période (idempotence préservée).", 'info')
    return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>', methods=['GET'])
@login_required
@_ops_staff_required
def operation_doc(rid):
    ensure_operations_schema()
    doc = DailyOperationReport.query.get_or_404(rid)
    _assert_can_access_report(doc)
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

    root_id = doc.parent_report_id or doc.id
    versions = DailyOperationReport.query.filter(
        (DailyOperationReport.id == root_id) | (DailyOperationReport.parent_report_id == root_id)
    ).order_by(DailyOperationReport.version.asc()).all()

    return render_template(
        'superadmin/operations_doc.html',
        doc=doc,
        snap=snap,
        obs=obs,
        history=history,
        versions=versions,
        status_labels=WORKFLOW_STATUSES,
    )


@superadmin_bp.route('/superadmin/operations/<int:rid>/observations', methods=['POST'])
@login_required
@_ops_staff_required
def operation_observations(rid):
    ensure_operations_schema()
    _check_csrf()
    doc = DailyOperationReport.query.get_or_404(rid)
    _assert_can_access_report(doc)
    try:
        update_report_observations(doc, current_user, request.form)
        flash('Observations de quart enregistrées.', 'success')
    except ValueError as exc:
        flash(str(exc), 'danger')
    return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>/submit', methods=['POST'])
@login_required
@_ops_staff_required
def operation_submit(rid):
    ensure_operations_schema()
    _check_csrf()
    doc = DailyOperationReport.query.get_or_404(rid)
    _assert_can_access_report(doc)
    try:
        submit_report_for_validation(doc, current_user)
        flash(f'Rapport {doc.reference} soumis pour validation Super Admin.', 'success')
    except ValueError as exc:
        flash(str(exc), 'warning')
    return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>/validate', methods=['POST'])
@login_required
@super_admin_only
def operation_validate(rid):
    ensure_operations_schema()
    _check_csrf()
    doc = DailyOperationReport.query.get_or_404(rid)
    try:
        validate_report(doc, current_user)
        flash(f'Rapport {doc.reference} validé par le Super Admin.', 'success')
    except (ValueError, PermissionError) as exc:
        flash(str(exc), 'danger')
    return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>/reject', methods=['POST'])
@login_required
@super_admin_only
def operation_reject(rid):
    ensure_operations_schema()
    _check_csrf()
    doc = DailyOperationReport.query.get_or_404(rid)
    reason = request.form.get('rejection_reason') or ''
    try:
        reject_report(doc, current_user, reason)
        flash(f'Rapport {doc.reference} renvoyé en révision (Brouillon).', 'warning')
    except (ValueError, PermissionError) as exc:
        flash(str(exc), 'danger')
    return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>/archive', methods=['POST'])
@login_required
@super_admin_only
def operation_archive(rid):
    ensure_operations_schema()
    _check_csrf()
    doc = DailyOperationReport.query.get_or_404(rid)
    try:
        archive_report(doc, current_user)
        flash(f'Rapport {doc.reference} archivé officiellement (lecture seule).', 'success')
    except (ValueError, PermissionError) as exc:
        flash(str(exc), 'danger')
    return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>/correct', methods=['POST'])
@login_required
@super_admin_only
def operation_correct(rid):
    ensure_operations_schema()
    _check_csrf()
    doc = DailyOperationReport.query.get_or_404(rid)
    reason = request.form.get('correction_reason') or ''
    try:
        new_doc = create_corrected_version(doc, current_user, reason)
        flash(f'Version corrective {new_doc.reference} créée avec piste d’audit complète.', 'success')
        return redirect(url_for('superadmin.operation_doc', rid=new_doc.id))
    except (ValueError, PermissionError) as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('superadmin.operation_doc', rid=doc.id))


@superadmin_bp.route('/superadmin/operations/<int:rid>/pdf', methods=['GET'])
@login_required
@_ops_staff_required
def operation_pdf(rid):
    ensure_operations_schema()
    doc = DailyOperationReport.query.get_or_404(rid)
    _assert_can_access_report(doc)
    pdf_bytes = render_operation_report_pdf(doc)
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'attachment; filename="{doc.reference}.pdf"'},
    )
