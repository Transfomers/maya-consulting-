"""Comprehensive 10-scenario QA test suite for 3M SERVICES — Rapports & Exploitation (3M-OPS)."""
import json
import os
import unittest
from datetime import date, datetime, timedelta

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

from app import create_app, db  # noqa: E402
from app.models import (  # noqa: E402
    Agency,
    Apartment,
    ApartmentBooking,
    Booking,
    Bus,
    Contract,
    ContractPayment,
    Conversation,
    DailyOperationReport,
    Invoice,
    MissionExpense,
    Payment,
    RentalRequest,
    User,
)
from app.services.daily_operations import (  # noqa: E402
    WAT,
    archive_report,
    create_corrected_version,
    generate_daily_report,
    reject_report,
    render_operation_report_pdf,
    submit_report_for_validation,
    update_report_observations,
    validate_report,
)


class DailyOperationsLifecycleTest(unittest.TestCase):
    def setUp(self):
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        self.agency = Agency(name="3M SERVICES — Agence Omnisports, Yaoundé", city="Yaoundé", address="Nouvelle Route Omnisports")
        db.session.add(self.agency)
        db.session.flush()

        self.super_admin = User(username="sa_ops", email="sa@3m.test", role="super_admin", real_name="Super Admin 3M", agency_id=self.agency.id)
        self.super_admin.set_password("StrongPass@2026")
        self.general_admin = User(username="admin_ops", email="admin@3m.test", role="admin", real_name="Admin Général", agency_id=self.agency.id)
        self.general_admin.set_password("StrongPass@2026")
        self.client_user = User(username="cli_ops", email="client@3m.test", role="client", real_name="Jean Client", agency_id=self.agency.id)
        self.client_user.set_password("StrongPass@2026")
        db.session.add_all([self.super_admin, self.general_admin, self.client_user])
        db.session.commit()

        self.target_day = date(2026, 12, 1)
        self.ts_in_day = datetime(2026, 12, 1, 10, 0, 0) - WAT

    def _make_trip_and_booking(self):
        from app.models import Route, Trip
        bus = Bus(bus_number="CE-BASE-3M", brand="Toyota", model="Prado", capacity=5, status="active", agency_id=self.agency.id)
        route = Route(origin="Yaoundé", destination="Douala", agency_id=self.agency.id)
        db.session.add_all([bus, route])
        db.session.flush()
        trip = Trip(
            route_id=route.id, bus_id=bus.id, departure_time=self.ts_in_day,
            arrival_time=self.ts_in_day + timedelta(hours=3), price=150000, status="scheduled",
        )
        db.session.add(trip)
        db.session.flush()
        bk = Booking(
            user_id=self.client_user.id, trip_id=trip.id, seat_number="1",
            booking_date=self.ts_in_day, status="confirmed", payment_status="paid",
            price_paid=150000, passenger_name="Paul VIP", booking_code="BK-BASE-01",
        )
        db.session.add(bk)
        db.session.flush()
        return trip, bk

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _login(self, client, user):
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True

    # Scenario 1: Empty day
    def test_01_empty_day(self):
        doc, created = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        self.assertTrue(created)
        self.assertEqual(doc.reference, "3M-OPS-2026-12-01")
        snap = json.loads(doc.snapshot_json)
        self.assertEqual(snap["kpis"]["total_operations"], 0)
        self.assertEqual(snap["kpis"]["total_invoiced"], 0)
        self.assertEqual(snap["kpis"]["total_collected"], 0)
        self.assertEqual(snap["kpis"]["net_cash_movement"], 0)

    # Scenario 2: Vehicle rental + payment + chat
    def test_02_vehicle_rental_and_chat(self):
        from app.models import LocCity
        trip, bk = self._make_trip_and_booking()
        city = LocCity.query.first()
        if not city:
            city = LocCity(name="Yaoundé")
            db.session.add(city)
        bus = Bus(bus_number="CE-101-3M", brand="Toyota", model="Land Cruiser V8", capacity=7, status="rented", agency_id=self.agency.id)
        db.session.add(bus)
        db.session.flush()
        req = RentalRequest(
            reference="3M-REQ-001", trip_type="disposal", status="confirmed", vehicle_id=bus.id,
            pickup_city_id=city.id, destination_city_id=city.id, departure_at=self.ts_in_day,
            estimated_price=150000, customer_name="Paul VIP", customer_phone="+237691786447",
            created_at=self.ts_in_day,
        )
        pay = Payment(booking_id=bk.id, amount=150000, status="completed", payment_method="MTN Mobile Money", transaction_id="MOMO-001", created_at=self.ts_in_day)
        conv = Conversation(thread_id="THR-001", client_id=self.client_user.id, status="open", unread_admin=2, last_message_preview="Bonjour 3M", created_at=self.ts_in_day)
        db.session.add_all([req, pay, conv])
        db.session.commit()

        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        snap = json.loads(doc.snapshot_json)
        self.assertGreaterEqual(snap["kpis"]["total_operations"], 1)
        self.assertEqual(snap["kpis"]["total_collected"], 150000)
        self.assertEqual(snap["revenue_by_method"]["MTN Mobile Money"], 150000)
        self.assertEqual(snap["kpis"]["fleet_rented"], 1)
        self.assertGreaterEqual(snap["kpis"]["chat_requests"], 1)

    # Scenario 3: Apartment booking + occupancy + deposit
    def test_03_apartment_booking(self):
        apt = Apartment(
            id="apt-01", reference="APT-01", title="Suite Omnisports VIP",
            type="Appartement Meublé", location="Yaoundé — Omnisports",
            price="65 000 FCFA / nuit", status="occupied", agency_id=self.agency.id,
        )
        db.session.add(apt)
        db.session.flush()
        ab = ApartmentBooking(
            booking_ref="3M-APT-001", apartment_id=apt.id, guest_name="Marie VIP", guest_phone="+237691786447",
            check_in=self.target_day, check_out=self.target_day + timedelta(days=2),
            total_amount=120000, deposit_paid=60000, payment_method="Orange Money",
            payment_status="partial", status="confirmed", created_at=self.ts_in_day,
        )
        db.session.add(ab)
        db.session.commit()

        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        snap = json.loads(doc.snapshot_json)
        self.assertEqual(snap["kpis"]["apartments_total"], 1)
        self.assertEqual(snap["kpis"]["apartments_occupied"], 1)
        self.assertEqual(snap["kpis"]["apartments_checkins"], 1)
        self.assertEqual(snap["kpis"]["apartments_occupancy_pct"], 100.0)
        self.assertEqual(snap["kpis"]["total_collected"], 60000)

    # Scenario 4: MUPOCAM / Contract instalments
    def test_04_mupocam_instalments(self):
        c = Contract(
            reference="MUP-2026-01", subject="Leasing MUPOCAM Prado", contract_type="leasing",
            status="active", client_id=self.client_user.id, total_value=500000, agency_id=self.agency.id,
            start_date=self.ts_in_day, end_date=self.ts_in_day + timedelta(days=30), created_at=self.ts_in_day,
        )
        db.session.add(c)
        db.session.flush()
        cp = ContractPayment(contract_id=c.id, amount=200000, method="Virement", reference="VIR-MUP-01", paid_at=self.ts_in_day, is_void=False)
        db.session.add(cp)
        db.session.commit()

        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        snap = json.loads(doc.snapshot_json)
        self.assertEqual(snap["kpis"]["mupocam_expected"], 500000)
        self.assertEqual(snap["kpis"]["mupocam_received"], 200000)
        self.assertEqual(snap["kpis"]["mupocam_outstanding"], 300000)

    # Scenario 5: Partial payment on invoice
    def test_05_partial_payment(self):
        _, bk = self._make_trip_and_booking()
        inv = Invoice(
            reference="FAC-2026-001", bill_to="Entreprise XYZ", ship_to="Yaoundé — Omnisports", status="partial",
            issue_date=self.target_day, due_date=self.target_day + timedelta(days=7),
            total_amount=250000, amount_paid=100000, payment_method="Espèces",
            agency_id=self.agency.id, created_at=self.ts_in_day,
        )
        pay = Payment(booking_id=bk.id, amount=100000, status="completed", payment_method="Espèces", transaction_id="CASH-001", created_at=self.ts_in_day)
        db.session.add_all([inv, pay])
        db.session.commit()

        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        snap = json.loads(doc.snapshot_json)
        self.assertEqual(snap["kpis"]["total_invoiced"], 250000)
        self.assertEqual(snap["kpis"]["total_collected"], 100000)
        self.assertEqual(snap["kpis"]["total_outstanding"], 150000)
        self.assertEqual(snap["invoice_counts"]["partial"], 1)

    # Scenario 6: Refund + Expense -> Net Cash Movement
    def test_06_refund_and_net_cash(self):
        trip, bk = self._make_trip_and_booking()
        pay_ok = Payment(booking_id=bk.id, amount=200000, status="completed", payment_method="Espèces", transaction_id="TX-1", created_at=self.ts_in_day)
        pay_ref = Payment(booking_id=bk.id, amount=40000, status="refunded", payment_method="Espèces", transaction_id="TX-REF-1", created_at=self.ts_in_day)
        exp = MissionExpense(trip_id=trip.id, category="Carburant", description="Plein V8", amount=30000, created_at=self.ts_in_day)
        db.session.add_all([pay_ok, pay_ref, exp])
        db.session.commit()

        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        snap = json.loads(doc.snapshot_json)
        self.assertEqual(snap["kpis"]["total_collected"], 200000)
        self.assertEqual(snap["kpis"]["total_expenses"], 30000)
        self.assertEqual(snap["kpis"]["total_refunds"], 40000)
        self.assertEqual(snap["kpis"]["net_cash_movement"], 130000)

    # Scenario 7: Validation, Rejection & Archiving + PDF
    def test_07_validation_rejection_archiving_and_pdf(self):
        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        submit_report_for_validation(doc, self.general_admin)
        self.assertEqual(doc.status, "PENDING_VALIDATION")

        # Reject without reason must fail
        with self.assertRaises(ValueError):
            reject_report(doc, self.super_admin, "ok")

        reject_report(doc, self.super_admin, "Veuillez vérifier l'écart de caisse")
        self.assertEqual(doc.status, "DRAFT")
        self.assertIn("écart", doc.rejection_reason)

        # Re-submit, validate & archive
        submit_report_for_validation(doc, self.general_admin)
        validate_report(doc, self.super_admin)
        self.assertEqual(doc.status, "VALIDATED")
        archive_report(doc, self.super_admin)
        self.assertEqual(doc.status, "ARCHIVED")
        self.assertTrue(doc.is_archived)

        pdf_bytes = render_operation_report_pdf(doc)
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))
        self.assertGreater(len(pdf_bytes), 1500)

    # Scenario 8: Archived report immutability & auditable v2 correction
    def test_08_archived_immutability_and_correction_v2(self):
        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        archive_report(doc, self.super_admin)

        with self.assertRaises(ValueError):
            update_report_observations(doc, self.super_admin, {"general": "Modification directe interdite"})

        v2 = create_corrected_version(doc, self.super_admin, "Ajout paiement tardif confirmé par banque")
        self.assertEqual(v2.version, 2)
        self.assertEqual(v2.reference, "3M-OPS-2026-12-01-V2")
        self.assertEqual(v2.parent_report_id, doc.id)
        self.assertEqual(doc.status, "ARCHIVED")  # v1 untouched

    # Scenario 9: Server-side RBAC security enforcement
    def test_09_security_rbac(self):
        doc, _ = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        with self.app.test_client() as client:
            # Client user blocked from dashboard & report
            self._login(client, self.client_user)
            self.assertEqual(client.get("/superadmin/operations").status_code, 403)
            self.assertEqual(client.get(f"/superadmin/operations/{doc.id}").status_code, 403)

        from flask import g
        g.pop("_login_user", None)
        with self.app.test_client() as admin_client:
            # General Admin can view report, CANNOT validate or archive
            self._login(admin_client, self.general_admin)
            self.assertEqual(admin_client.get(f"/superadmin/operations/{doc.id}").status_code, 200)
            with self.assertRaises(PermissionError):
                validate_report(doc, self.general_admin)
            with self.assertRaises(PermissionError):
                archive_report(doc, self.general_admin)

    # Scenario 10: Duplicate generation idempotency
    def test_10_duplicate_generation_idempotency(self):
        doc1, created1 = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        doc2, created2 = generate_daily_report(self.target_day, agency_id=self.agency.id, operator=self.general_admin)
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(doc1.id, doc2.id)
        self.assertEqual(DailyOperationReport.query.count(), 1)


if __name__ == "__main__":
    unittest.main()
