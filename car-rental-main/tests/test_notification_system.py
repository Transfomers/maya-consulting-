"""Comprehensive 15-workflow tests for 3M SERVICES Automated Email Notification System."""
import os
import unittest
from unittest.mock import patch

from app import create_app, db
from app.models import EmailNotificationOutbox, User
from app.services import email_service
from app.services.notification_engine import (
    emit_notification,
    generate_unsubscribe_token,
    retry_outbox_item,
    verify_unsubscribe_token,
)
from app.services.reminder_scheduler import run_scheduled_reminders


class AutomatedNotificationSystemTestCase(unittest.TestCase):
    def setUp(self):
        os.environ["RESEND_API_KEY"] = "re_test_key_automated_notif"
        os.environ["RESEND_FROM_EMAIL"] = "3M Services <support@3mservice.shop>"
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        email_service.ensure_email_schema(db.engine)

        self.sa = User(username="sa_notif", email="sa@3mservice.shop", role="super_admin", real_name="Super Admin", is_verified=True)
        self.sa.set_password("SuperPass123!")
        self.staff = User(username="staff_notif", email="staff@3mservice.shop", role="admin", real_name="Admin", is_verified=True)
        self.staff.set_password("StaffPass123!")
        db.session.add_all([self.sa, self.staff])
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    @patch.object(email_service, "resend")
    def test_core_business_events_and_bilingual_templates(self, mock_resend):
        mock_resend.Emails.send.return_value = {"id": "re_evt_001"}

        events = [
            ("account_welcome", "fr", "REQ-W1"),
            ("booking_request_received", "fr", "BK-101"),
            ("booking_confirmed", "en", "BK-101"),
            ("quotation_sent", "fr", "QT-201"),
            ("booking_modified", "en", "BK-101"),
            ("payment_successful", "fr", "PAY-301"),
            ("payment_failed", "en", "PAY-302"),
            ("payment_refunded", "fr", "PAY-303"),
            ("apartment_confirmed", "fr", "APT-401"),
            ("support_admin_response", "en", "CHAT-501"),
        ]
        for ev, lang, ref in events:
            res = emit_notification(
                ev,
                "client@example.com",
                {"name": "Jean Client", "reference": ref, "amount": "100 000 FCFA", "change_summary": "Date updated"},
                reference=ref,
                lang=lang,
                idempotency_key=f"test:{ev}:{ref}:{lang}",
            )
            self.assertTrue(res["ok"], f"Event {ev} failed: {res}")
            self.assertEqual(res["provider_message_id"], "re_evt_001")

        self.assertEqual(EmailNotificationOutbox.query.count(), len(events))
        # Verify EN template actually rendered English greeting
        en_row = EmailNotificationOutbox.query.filter_by(event_type="booking_confirmed", lang="en").first()
        self.assertIn("Hello", en_row.html_content)

    @patch.object(email_service, "resend")
    def test_duplicate_event_idempotency_blocks_duplicate_send(self, mock_resend):
        mock_resend.Emails.send.return_value = {"id": "re_idem_1"}
        r1 = emit_notification("booking_confirmed", "dup@example.com", {"reference": "BK-99"}, idempotency_key="bk:99:confirmed")
        r2 = emit_notification("booking_confirmed", "dup@example.com", {"reference": "BK-99"}, idempotency_key="bk:99:confirmed")
        self.assertTrue(r1["ok"])
        self.assertTrue(r2.get("duplicate"))
        self.assertEqual(mock_resend.Emails.send.call_count, 1)

    @patch.object(email_service, "resend")
    def test_failed_delivery_then_retry_succeeds_and_prevents_double_retry(self, mock_resend):
        mock_resend.Emails.send.side_effect = RuntimeError("Temporary Resend 503")
        r1 = emit_notification("invoice_generated", "retry@example.com", {"reference": "INV-77"}, idempotency_key="inv:77")
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["status"], "failed")

        # Now Resend recovers -> retry succeeds
        mock_resend.Emails.send.side_effect = None
        mock_resend.Emails.send.return_value = {"id": "re_retry_ok"}
        r2 = retry_outbox_item(r1["outbox_id"])
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["status"], "sent")

        # Retrying an already-sent notification must be blocked
        r3 = retry_outbox_item(r1["outbox_id"])
        self.assertFalse(r3["ok"])

    @patch.object(email_service, "resend")
    def test_marketing_unsubscribe_suppresses_promo_but_allows_security(self, mock_resend):
        mock_resend.Emails.send.return_value = {"id": "re_sec_1"}
        tok = generate_unsubscribe_token("optout@example.com")
        self.assertEqual(verify_unsubscribe_token(tok), "optout@example.com")
        self.assertIsNone(verify_unsubscribe_token(tok + "tampered"))

        prefs = {"marketingConsent": False, "promoOffers": False, "unsubscribedMarketing": True}
        promo = emit_notification("promotional_offer", "optout@example.com", {"name": "Paul"}, preferences=prefs, idempotency_key="promo:1")
        self.assertTrue(promo.get("suppressed"))
        self.assertEqual(mock_resend.Emails.send.call_count, 0)

        # Mandatory security/financial email MUST still be sent
        sec = emit_notification("payment_successful", "optout@example.com", {"name": "Paul", "amount": "50 000 FCFA"}, preferences=prefs, idempotency_key="pay:1")
        self.assertTrue(sec["ok"])
        self.assertEqual(mock_resend.Emails.send.call_count, 1)

    def test_superadmin_email_notifications_rbac_and_scheduler(self):
        staff_client = self.app.test_client()
        with staff_client.session_transaction() as sess:
            sess["_user_id"] = str(self.staff.id)
            sess["_fresh"] = True
        self.assertEqual(staff_client.get("/superadmin/communication/email-notifications").status_code, 403)

        sa_client = self.app.test_client()
        with sa_client.session_transaction() as sess:
            sess["_user_id"] = str(self.sa.id)
            sess["_fresh"] = True
        self.assertEqual(sa_client.get("/superadmin/communication/email-notifications").status_code, 200)

        summary = run_scheduled_reminders()
        self.assertIn("ran_at_wat", summary)


if __name__ == "__main__":
    unittest.main()
