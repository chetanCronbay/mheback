"""Signup OTP: send and verify.

Django's test runner uses the in-memory mail backend (mail.outbox); no real email is sent.
Run: python manage.py test users.test_otp
"""
import json
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings

from users.models import Role

User = get_user_model()

LOCMEM_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


@override_settings(CACHES=LOCMEM_CACHE, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SignupOtpTests(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox = []

    def _post(self, path, data):
        return self.client.post(path, json.dumps(data), content_type="application/json")

    def _send(self, email):
        return self._post("/api/sendotp/", {"email": email})

    def _verify(self, email, otp):
        return self._post("/api/verifyotp/", {"email": email, "otp": otp})

    def _last_otp(self):
        return re.search(r"\b(\d{6})\b", mail.outbox[-1].body).group(1)

    def test_correct_otp_verifies(self):
        self.assertTrue(self._send("buyer@example.com").json()["success"])
        r = self._verify("buyer@example.com", self._last_otp())
        self.assertTrue(r.json()["success"], r.json())

    def test_email_case_and_spaces_do_not_matter(self):
        self._send(" Buyer@Example.COM ")
        self.assertEqual(mail.outbox[-1].to, ["buyer@example.com"])
        r = self._verify("buyer@example.com", f" {self._last_otp()} ")
        self.assertTrue(r.json()["success"], r.json())

    def test_wrong_otp_counts_attempts_instead_of_crashing(self):
        self._send("buyer@example.com")
        otp = self._last_otp()
        wrong = "000000" if otp != "000000" else "111111"
        r = self._verify("buyer@example.com", wrong)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"success": False, "message": "Invalid OTP. 4 attempt(s) left."})
        # still verifies with the right code afterwards
        self.assertTrue(self._verify("buyer@example.com", otp).json()["success"])

    def test_too_many_wrong_attempts_then_resend_gives_a_working_code(self):
        self._send("buyer@example.com")
        wrong = "000000" if self._last_otp() != "000000" else "111111"
        for _ in range(5):
            self._verify("buyer@example.com", wrong)
        r = self._verify("buyer@example.com", wrong)
        self.assertEqual(r.json()["message"], "Too many failed attempts. Please resend OTP.")
        self._send("buyer@example.com")
        self.assertTrue(self._verify("buyer@example.com", self._last_otp()).json()["success"])

    def test_resend_while_valid_sends_the_same_code(self):
        self._send("buyer@example.com")
        first = self._last_otp()
        self._send("buyer@example.com")
        self.assertEqual(self._last_otp(), first)
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(self._verify("buyer@example.com", first).json()["success"])

    def test_existing_account_is_told_to_login(self):
        role = Role.objects.create(id=Role.USER, name="User")
        User.objects.create(username="buyer", email="buyer@example.com", role=role)
        r = self._send("Buyer@Example.com")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["message"], "Email already exists. Please login.")
        self.assertEqual(mail.outbox, [])

    def test_email_failure_returns_a_message_not_a_500(self):
        with mock.patch("users.views.EmailMultiAlternatives.send", side_effect=OSError("smtp down")):
            r = self._send("buyer@example.com")
        self.assertEqual(r.status_code, 503)
        self.assertFalse(r.json()["success"])
