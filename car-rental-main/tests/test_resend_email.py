"""Unit tests for the centralized Resend email service, OTP flow, and Super Admin invitations."""
import os
import unittest
from unittest.mock import patch

from app import create_app, db
from app.models import EmailLog, User
from app.services import email_service
from app.services.otp_service import OTPRateLimitError, send_otp_email, verify_otp
from app.routes.sa_admins import _send_setup_email


class ResendIntegrationTestCase(unittest.TestCase):
    def setUp(self):
        os.environ["RESEND_API_KEY"] = "re_test_dummy_key_not_real"
        os.environ["RESEND_FROM_EMAIL"] = "3M SERVICES <no-reply@3mservice.shop>"
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        self.app.config["MAIL_PASSWORD"] = ""
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    @patch.object(email_service, "resend")
    def test_send_verification_email_bilingual_and_logs(self, mock_resend):
        mock_resend.Emails.send.return_value = {"id": "re_msg_12345"}

        ok_fr = email_service.send_verification_email(
            to_email="client.fr@example.com",
            otp_code="482910",
            user_name="Jean Dupont",
            lang="fr",
            purpose="email_verification",
        )
        ok_en = email_service.send_verification_email(
            to_email="client.en@example.com",
            otp_code="739104",
            user_name="Jane Doe",
            lang="en",
            purpose="password_reset",
        )

        self.assertTrue(ok_fr)
        self.assertTrue(ok_en)
        self.assertEqual(mock_resend.Emails.send.call_count, 2)

        fr_call = mock_resend.Emails.send.call_args_list[0][0][0]
        en_call = mock_resend.Emails.send.call_args_list[1][0][0]
        self.assertEqual(fr_call["from"], "3M SERVICES <no-reply@3mservice.shop>")
        self.assertIn("482910", fr_call["html"])
        self.assertIn("Vérifiez", fr_call["subject"])
        self.assertIn("739104", en_call["html"])
        self.assertIn("Reset your password", en_call["subject"])

        logs = EmailLog.query.all()
        self.assertEqual(len(logs), 2)
        self.assertTrue(all(l.status == "sent" for l in logs))

    @patch.object(email_service, "resend")
    def test_delivery_error_is_logged_cleanly(self, mock_resend):
        mock_resend.Emails.send.side_effect = RuntimeError("Resend API 422 invalid domain")
        result = email_service.send_email_detailed(
            to_email="fail@example.com",
            subject="Test Failure",
            html_content="<p>Hello</p>",
        )
        self.assertFalse(result["ok"])
        self.assertIn("422", result["error"])
        log = EmailLog.query.filter_by(email="fail@example.com").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, "failed")
        self.assertIn("Resend error", log.error_message)

    @patch.object(email_service, "resend")
    def test_otp_send_cooldown_and_verify(self, mock_resend):
        captured = {}

        def _capture(params):
            captured["params"] = params
            return {"id": "re_otp_99"}

        mock_resend.Emails.send.side_effect = _capture

        user = User(username="alice_test", email="alice@example.com", role="client", language="en")
        user.set_password("StrongPass123!")
        db.session.add(user)
        db.session.commit()

        self.assertTrue(send_otp_email(user, "email_verification"))
        self.assertIn("Verify your email address", captured["params"]["subject"])

        # Immediate resend must hit the 60s cooldown
        with self.assertRaises(OTPRateLimitError):
            send_otp_email(user, "email_verification")

        # Extract 6-digit code from text body and verify
        import re
        match = re.search(r"\b(\d{6})\b", captured["params"]["text"])
        self.assertIsNotNone(match)
        ok, _ = verify_otp(user, match.group(1), "email_verification")
        self.assertTrue(ok)

    @patch.object(email_service, "resend")
    def test_superadmin_invitation_uses_resend_without_smtp(self, mock_resend):
        mock_resend.Emails.send.return_value = {"id": "re_invite_77"}
        admin = User(username="new_admin", email="newadmin@3mservice.shop", role="admin", real_name="Paul Manager")
        admin.set_password("TempPass1234!")
        db.session.add(admin)
        db.session.commit()

        sent = _send_setup_email(admin, "https://3mservice.shop/auth/setup-password/1/tok", kind="invitation")
        self.assertTrue(sent)
        payload = mock_resend.Emails.send.call_args[0][0]
        self.assertEqual(payload["to"], ["newadmin@3mservice.shop"])
        self.assertIn("administrateur", payload["subject"].lower())


if __name__ == "__main__":
    unittest.main()
