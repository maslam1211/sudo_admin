"""Email sign-in codes (port of functions/email_otp.js)."""

from __future__ import annotations

from unittest import mock

from django.core import mail
from django.test import override_settings

from api import email_otp
from api.tests.fakes import FakeUser, fake_run_transaction

from .test_api import ApiTestBase

EMAIL = 'asha@example.com'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailOtpTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        p = mock.patch('api.firebase.run_transaction', side_effect=fake_run_transaction)
        p.start()
        self.addCleanup(p.stop)
        self.now = 1_000_000_000_000
        t = mock.patch('api.email_otp.time.time', side_effect=lambda: self.now / 1000)
        t.start()
        self.addCleanup(t.stop)
        c = mock.patch('api.email_otp._generate_code', return_value='123456')
        c.start()
        self.addCleanup(c.stop)

    def send(self, email=EMAIL):
        return self.post('/api/v1/auth/email-otp/send', {'email': email})

    def verify(self, code='123456', email=EMAIL):
        return self.post('/api/v1/auth/email-otp/verify', {'email': email, 'otp': code})

    def test_send_then_verify_creates_verified_account(self):
        r = self.send(' Asha@Example.com ')
        self.assertEqual(r.json(), {'sent': True, 'codeLength': 6})
        self.assertEqual(mail.outbox[0].to, [EMAIL])
        self.assertIn('123456', mail.outbox[0].subject)
        record = self.db.docs[f'email_otps/{email_otp._sha256(EMAIL)}']
        self.assertNotIn('123456', str(record))            # only the hash is stored
        token = self.verify().json()['customToken']
        uid = token.removeprefix('token-for-')
        self.assertTrue(self.auth.users[uid].email_verified)
        self.assertIn('expired', self.verify().json()['error']['message'])   # single use

    def test_existing_account_by_auth_email_only(self):
        self.auth.users['u1'] = FakeUser('u1', email=EMAIL, email_verified=False)
        self.db.put('users/u2', {'emailAddress': EMAIL})   # typed-in profile email is ignored
        self.send()
        self.assertEqual(self.verify().json()['customToken'], 'token-for-u1')
        self.assertTrue(self.auth.users['u1'].email_verified)

    def test_disabled_account_refused(self):
        self.auth.users['u1'] = FakeUser('u1', email=EMAIL, disabled=True)
        self.send()
        self.assertEqual(self.verify().status_code, 403)

    def test_wrong_codes_count_and_lock(self):
        self.send()
        for _ in range(5):
            self.assertIn('incorrect', self.verify('000000').json()['error']['message'])
        self.assertIn('Too many wrong', self.verify('123456').json()['error']['message'])

    def test_expiry_cooldown_and_hourly_limit(self):
        self.send()
        self.assertEqual(self.send().status_code, 429)                       # one a minute
        self.now += 11 * 60 * 1000
        self.assertIn('expired', self.verify().json()['error']['message'])
        for _ in range(4):
            self.assertEqual(self.send().status_code, 200)
            self.now += 61 * 1000
        self.assertIn('an hour', self.send().json()['error']['message'])     # 5 per email an hour

    def test_failed_delivery_lets_user_retry_at_once(self):
        with mock.patch('api.email_otp._send_mail', side_effect=OSError('smtp down')):
            self.assertEqual(self.send().status_code, 503)
        self.assertEqual(self.send().status_code, 200)

    def test_bad_input(self):
        self.assertEqual(self.send('not-an-email').status_code, 400)
        self.assertEqual(self.verify('12ab').status_code, 400)

    def test_code_from_old_cloud_function_record_verifies(self):
        # Same record shape and hashing as functions/email_otp.js.
        salt = 'abc'
        self.db.put(f'email_otps/{email_otp._sha256(EMAIL)}', {
            'codeHash': email_otp._sha256(f'{salt}:654321'), 'salt': salt, 'attempts': 0,
            'expiresMs': self.now + 60_000, 'lastSentMs': self.now, 'windowStartMs': self.now, 'sendCount': 1})
        self.assertIn('customToken', self.verify('654321').json())
