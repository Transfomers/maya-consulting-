"""End-to-end tests for Super Admin Authentication & Emails (Resend) Module."""
import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch

from app import create_app, db
from app.models import EmailLog, EmailTemplate, User
from app.services import email_service


class AuthResendModuleTestCase(unittest.TestCase):
    def setUp(self):
        os.environ["RESEND_API_KEY"] = "re_test_secret_never_expose_12345"
        os.environ["RESEND_FROM_EMAIL"] = "3M Services <support@3mservice.shop>"
        os.environ["RESEND_WEBHOOK_SECRET"] = "whsec_dGVzdF9zZWNyZXRfa2V5XzMyX2J5dGVz"
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        self.app.config["WTF_CSRF_ENABLED"] = False
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        email_service.ensure_email_schema(db.engine)

        self.sa = User(username="sa_test", email="sa@3mservice.shop", role="super_admin", real_name="Super Admin", is_verified=True)
        self.sa.set_password("SuperPass123!")
        self.staff = User(username="staff_test", email="staff@3mservice.shop", role="admin", real_name="Regular Admin", is_verified=True)
        self.staff.set_password("StaffPass123!")
        db.session.add_all([self.sa, self.staff])
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _login_as(self, user):
        from app.utils.security import _SESSION_KEY
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
            sess[_SESSION_KEY] = "test-csrf-token"

    def test_unauthorized_admin_cannot_access_superadmin_auth_emails(self):
        self._login_as(self.staff)
        res = self.client.get("/superadmin/settings/auth-emails")
        self.assertEqual(res.status_code, 403)

    def test_superadmin_tabs_render_without_exposing_api_key(self):
        self._login_as(self.sa)
        for tab in ("provider", "templates", "activity", "invitations", "security"):
            res = self.client.get(f"/superadmin/settings/auth-emails?tab={tab}")
            self.assertEqual(res.status_code, 200, f"Tab {tab} failed")
            html = res.get_data(as_text=True)
            self.assertNotIn("re_test_secret_never_expose_12345", html)

    def test_template_sanitization_and_variable_validation(self):
        cleaned = email_service.sanitize_template_html('<p onclick="alert(1)">Hi {{name}}</p><script>evil()</script>')
        self.assertNotIn("<script>", cleaned)
        self.assertNotIn("onclick", cleaned)
        unknown = email_service.validate_template_variables("otp_verification", "Hi {{name}}", "<p>{{bad_var}}</p>")
        self.assertEqual(unknown, ["bad_var"])
        valid = email_service.validate_template_variables("otp_verification", "Hi {{name}}", "<p>{{otp_code}} {{expires_minutes}}</p>")
        self.assertEqual(valid, [])

    def test_resend_webhook_signature_verification_and_status_update(self):
        log = EmailLog(
            email="client@example.com",
            email_type="registration_verification",
            subject="Verify",
            provider="resend",
            provider_message_id="msg_live_999",
            status="sent",
        )
        db.session.add(log)
        db.session.commit()

        payload = json.dumps({
            "type": "email.delivered",
            "data": {"email_id": "msg_live_999"},
        }).encode("utf-8")

        # 1. Invalid signature must be rejected (401)
        bad_res = self.client.post(
            "/api/webhooks/resend",
            data=payload,
            content_type="application/json",
            headers={"svix-id": "msg_1", "svix-timestamp": str(int(time.time())), "svix-signature": "v1,invalid"},
        )
        self.assertEqual(bad_res.status_code, 401)

        # 2. Valid Svix HMAC-SHA256 signature updates status to delivered
        svix_id = "msg_valid_1"
        svix_ts = str(int(time.time()))
        secret_bytes = base64.b64decode("dGVzdF9zZWNyZXRfa2V5XzMyX2J5dGVz")
        signed = f"{svix_id}.{svix_ts}.".encode("utf-8") + payload
        sig_b64 = base64.b64encode(hmac.new(secret_bytes, signed, hashlib.sha256).digest()).decode("utf-8")

        ok_res = self.client.post(
            "/api/webhooks/resend",
            data=payload,
            content_type="application/json",
            headers={"svix-id": svix_id, "svix-timestamp": svix_ts, "svix-signature": f"v1,{sig_b64}"},
        )
        self.assertEqual(ok_res.status_code, 200)
        refreshed = db.session.get(EmailLog, log.id)
        self.assertEqual(refreshed.status, "delivered")

    @patch.object(email_service, "resend")
    def test_superadmin_invitation_create_and_revoke(self, mock_resend):
        mock_resend.Emails.send.return_value = {"id": "re_inv_555"}
        self._login_as(self.sa)
        from app.services.permissions import staff_roles
        assignable = [r for r in staff_roles() if r != "super_admin"][0]
        res = self.client.post(
            "/superadmin/settings/auth-emails/invitations/create",
            data={
                "csrf_token": "test-csrf-token",
                "real_name": "Invited Ops",
                "email": "ops@3mservice.shop",
                "role": assignable,
                "modules": ["missions", "fleet"],
            },
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)
        invited = User.query.filter_by(email="ops@3mservice.shop").first()
        self.assertIsNotNone(invited)
        self.assertEqual(invited.account_status, "invited")
        self.assertIsNotNone(invited.reset_token_hash)

        # Revoke invitation
        rev = self.client.post(
            f"/superadmin/settings/auth-emails/invitations/{invited.id}/revoke",
            data={"csrf_token": "test-csrf-token"},
            follow_redirects=False,
        )
        self.assertEqual(rev.status_code, 302)
        db.session.refresh(invited)
        self.assertIsNone(invited.reset_token_hash)
        self.assertEqual(invited.account_status, "deactivated")


if __name__ == "__main__":
    unittest.main()
