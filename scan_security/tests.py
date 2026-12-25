import json
import time
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from . import service
from .models import ScanEvent, ScanSession, SecuritySettings

_MODULE_PATCHES = []


def setUpModule():
    # Never touch the real Firestore from tests; individual tests override these as needed.
    for target, value in (('scan_security.service.load_parking', None),
                          ('scan_security.service.owner_for_qr', ('o1', 'v1')),
                          ('scan_security.service.qr_for_vehicle', '')):
        p = patch(target, return_value=value)
        p.start()
        _MODULE_PATCHES.append(p)


def tearDownModule():
    for p in _MODULE_PATCHES:
        p.stop()


URL = '/admin/scan/session/'
HOME = {'lat': 10.0, 'lng': 76.0}


def parked(minutes_ago=5, **loc):
    return {**HOME, **loc, 'saved_at': timezone.now() - timedelta(minutes=minutes_ago)}


def post(client, **body):
    return client.post(URL, data=json.dumps(body), content_type='application/json')


def fix(lat=10.0, lng=76.0, acc=20, ts=None):
    return {'qr_id': 'QRTEST1', 'lat': lat, 'lng': lng, 'accuracy': acc,
            'ts': ts if ts is not None else int(time.time() * 1000)}


class HaversineTests(TestCase):
    def test_distances(self):
        self.assertAlmostEqual(service.haversine_m(10, 76, 10, 76), 0, places=3)
        d = service.haversine_m(10.0, 76.0, 10.0009, 76.0)   # ~100 m north
        self.assertTrue(95 < d < 105)


class SessionTests(TestCase):
    @patch('scan_security.service.load_parking', return_value=parked())
    def test_genuine_scan_near_parked_vehicle_is_verified(self, _):
        r = post(self.client, **fix(10.0003, 76.0))   # ~33 m away
        d = r.json()
        self.assertEqual(d['state'], service.VERIFIED)
        self.assertTrue(d['verified'])
        self.assertIn('Location verified', d['message'])
        self.assertIn(service.COOKIE_NAME, r.cookies)
        self.assertTrue(r.cookies[service.COOKIE_NAME]['httponly'])

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_photo_scanned_from_home_is_unverified(self, _):
        d = post(self.client, **fix(10.05, 76.05)).json()   # km away
        self.assertEqual(d['state'], service.UNVERIFIED)
        self.assertFalse(d['verified'])
        self.assertEqual(ScanSession.objects.get().reasons, 'far_from_vehicle')

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_no_location_is_unverified_never_verified(self, _):
        d = post(self.client, qr_id='QRTEST1').json()
        self.assertEqual(d['state'], service.UNVERIFIED)
        self.assertEqual(ScanSession.objects.get().reasons, 'no_location')

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_inaccurate_indoor_fix_is_not_verified(self, _):
        d = post(self.client, **fix(acc=900)).json()
        self.assertFalse(d['verified'])
        self.assertEqual(ScanSession.objects.get().reasons, 'low_accuracy')

    @patch('scan_security.service.load_parking', return_value=None)
    def test_no_parking_location_is_unverified_not_falsely_verified(self, _):
        d = post(self.client, **fix()).json()
        self.assertFalse(d['verified'])
        self.assertEqual(ScanSession.objects.get().reasons, 'no_parking_location')

    @patch('scan_security.service.load_parking', return_value=parked(minutes_ago=60 * 30))
    def test_stale_parking_location_is_unverified(self, _):
        d = post(self.client, **fix()).json()
        self.assertFalse(d['verified'])
        self.assertEqual(ScanSession.objects.get().reasons, 'parking_location_stale')

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_old_timestamp_fix_is_ignored(self, _):
        old = int((time.time() - 3600) * 1000)
        d = post(self.client, **fix(ts=old)).json()
        self.assertFalse(d['verified'])
        self.assertEqual(ScanSession.objects.get().reasons, 'no_location')

    def test_bad_requests(self):
        self.assertEqual(post(self.client, qr_id='../x').status_code, 400)
        self.assertEqual(post(self.client).status_code, 400)
        self.assertEqual(self.client.get(URL).status_code, 405)
        d = post(self.client, qr_id='QRTEST1', lat=999, lng=0, accuracy=5).json()
        self.assertFalse(d['verified'])

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_location_upgrades_the_same_session(self, _):
        post(self.client, qr_id='QRTEST1')
        post(self.client, **fix())
        self.assertEqual(ScanSession.objects.count(), 1)
        self.assertEqual(ScanSession.objects.get().state, service.VERIFIED)

    def test_repeated_scans_become_high_risk(self):
        limit = SecuritySettings.load().velocity_limit
        last = None
        for _ in range(limit + 1):
            self.client.cookies.clear()
            last = post(self.client, qr_id='QRTEST1').json()
        self.assertEqual(last['state'], service.HIGH_RISK)
        self.assertIn('restricted', last['message'])

    def test_disabled_setting(self):
        s = SecuritySettings.load(); s.enabled = False; s.save()
        self.assertEqual(post(self.client, qr_id='QRTEST1').json()['status'], 'disabled')
        self.assertEqual(ScanSession.objects.count(), 0)

    def test_no_coordinates_are_stored(self):
        post(self.client, **fix())
        names = {f.name for f in ScanSession._meta.get_fields()}
        self.assertFalse(names & {'lat', 'lng', 'latitude', 'longitude'})


class ObserveHookTests(TestCase):
    def _req(self):
        from django.test import RequestFactory
        return RequestFactory().post('/x')

    def test_missing_token_is_logged_and_would_block(self):
        service.observe_contact(self._req(), 'QRTEST1', 'sms')
        e = ScanEvent.objects.get(kind='contact')
        self.assertEqual((e.token_status, e.would_block, e.action), ('none', True, 'sms'))

    def test_valid_token_is_logged_and_would_allow(self):
        r = post(self.client, qr_id='QRTEST1')
        req = self._req(); req.COOKIES[service.COOKIE_NAME] = r.cookies[service.COOKIE_NAME].value
        service.observe_contact(req, 'QRTEST1', 'push')
        e = ScanEvent.objects.get(kind='contact')
        self.assertEqual((e.token_status, e.would_block), ('valid', False))

    def test_token_for_another_qr_and_expired_and_forged(self):
        r = post(self.client, qr_id='QRTEST1')
        tok = r.cookies[service.COOKIE_NAME].value
        req = self._req(); req.COOKIES[service.COOKIE_NAME] = tok
        service.observe_contact(req, 'OTHERQR', 'push')
        ScanSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        service.observe_contact(req, 'QRTEST1', 'push')
        req2 = self._req(); req2.COOKIES[service.COOKIE_NAME] = 'forged'
        service.observe_contact(req2, 'QRTEST1', 'push')
        got = list(ScanEvent.objects.filter(kind='contact').order_by('id').values_list('token_status', flat=True))
        self.assertEqual(got, ['qr_mismatch', 'expired', 'invalid'])

    def test_hook_never_raises(self):
        with patch('scan_security.service.check_token', side_effect=RuntimeError('boom')):
            service.observe_contact(self._req(), 'QRTEST1', 'push')   # must not raise

    def test_multipurpose_contact_response_is_unchanged_in_observe_mode(self):
        with patch('admin_app.views.db') as db:
            db.collection.return_value.document.return_value.get.return_value.exists = False
            r = self.client.post('/admin/mp/QRTEST1/contact/', data='{}', content_type='application/json')
        self.assertEqual(r.status_code, 404)    # same answer as before the hook
        self.assertEqual(ScanEvent.objects.filter(kind='contact', action='mp_unknown').count(), 0)


class PurgeTests(TestCase):
    def test_old_rows_are_deleted(self):
        post(self.client, qr_id='QRTEST1')
        ScanEvent.objects.update(created_at=timezone.now() - timedelta(days=60))
        ScanSession.objects.update(created_at=timezone.now() - timedelta(days=60))
        ev, se = service.purge_old()
        self.assertGreaterEqual(ev, 1); self.assertGreaterEqual(se, 1)
        self.assertEqual(ScanSession.objects.count(), 0)


class ClientIpTests(TestCase):
    def test_uses_proxy_appended_entry_not_the_forgeable_first(self):
        from django.test import RequestFactory
        req = RequestFactory().get('/', HTTP_X_FORWARDED_FOR='1.1.1.1, 203.0.113.9')
        self.assertEqual(service.client_ip(req), '203.0.113.9')


class AskLocationTests(TestCase):
    @patch('scan_security.service.load_parking', return_value=None)
    def test_no_parking_spot_means_no_prompt(self, _):
        self.assertFalse(post(self.client, qr_id='QRTEST1').json()['ask_location'])

    @patch('scan_security.service.load_parking', return_value=parked(minutes_ago=60 * 30))
    def test_stale_parking_spot_means_no_prompt(self, _):
        self.assertFalse(post(self.client, qr_id='QRTEST1').json()['ask_location'])

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_fresh_parking_spot_asks(self, _):
        self.assertTrue(post(self.client, qr_id='QRTEST1').json()['ask_location'])

    @patch('scan_security.service.load_parking', return_value=parked())
    def test_collect_location_switch_off_never_asks(self, _):
        s = SecuritySettings.load(); s.collect_location = False; s.save()
        self.assertFalse(post(self.client, qr_id='QRTEST1').json()['ask_location'])


# ---------------------------------------------------------------------------
# Phone verification after a report, Scan Activity and the owner API
# ---------------------------------------------------------------------------
from django.test import RequestFactory  # noqa: E402

from .models import QrProtection, ScanContact, ScannerFlag  # noqa: E402

PHONE_URL = '/admin/scan/phone/'


def _otp_patches():
    return (patch('admin_app.msg91_otp.send_otp'), patch('admin_app.msg91_otp.verify_otp'))


class PhoneVerificationTests(TestCase):
    def setUp(self):
        from api.models import RateLimitBucket
        RateLimitBucket.objects.all().delete()
        # Phone verification is only offered where the owner needs it.
        self.prot = QrProtection.objects.create(qr_id='QRTEST1', owner_uid='o1', require_phone_verify=True)

    def _scan(self, qr='QRTEST1'):
        return post(self.client, qr_id=qr)

    def test_session_reports_whether_verification_is_required(self):
        self.prot.require_phone_verify = False
        self.prot.save()
        self.assertFalse(self._scan().json()['phone_verify_required'])
        self.prot.require_phone_verify = True
        self.prot.save()
        d = self._scan().json()
        self.assertTrue(d['phone_verify_required'])
        self.assertFalse(d['phone_verified'])

    def test_no_code_is_sent_when_verification_is_not_needed(self):
        self.prot.require_phone_verify = False
        self.prot.save()
        self._scan()
        s, v = _otp_patches()
        with s as send, v:
            r = self.client.post(PHONE_URL + 'send/', data=json.dumps({'phone': '9876543210'}), content_type='application/json')
        self.assertEqual(r.status_code, 403)
        send.assert_not_called()

    def test_send_needs_a_live_session(self):
        r = self.client.post(PHONE_URL + 'send/', data=json.dumps({'phone': '9876543210'}), content_type='application/json')
        self.assertEqual(r.status_code, 401)

    def test_verify_marks_the_session_and_extends_it(self):
        self._scan()
        s, v = _otp_patches()
        with s as send, v as verify:
            r = self.client.post(PHONE_URL + 'send/', data=json.dumps({'phone': '98765 43210'}), content_type='application/json')
            self.assertEqual(r.json()['status'], 'ok')
            send.assert_called_once_with('+919876543210')
            r = self.client.post(PHONE_URL + 'verify/', data=json.dumps({'phone': '9876543210', 'otp': '1234'}), content_type='application/json')
        self.assertEqual(r.json()['status'], 'ok')
        verify.assert_called_once_with('+919876543210', '1234')
        sess = ScanSession.objects.get()
        self.assertEqual(sess.verified_phone, '9876543210')
        self.assertTrue(sess.expires_at > timezone.now() + timedelta(minutes=5))

    def test_wrong_code_does_not_verify(self):
        self._scan()
        s, v = _otp_patches()
        with s, v as verify:
            verify.side_effect = RuntimeError('bad')
            r = self.client.post(PHONE_URL + 'verify/', data=json.dumps({'phone': '9876543210', 'otp': '0000'}), content_type='application/json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(ScanSession.objects.get().verified_phone, '')

    def test_invalid_number_is_rejected_and_sends_are_rate_limited(self):
        self._scan()
        r = self.client.post(PHONE_URL + 'send/', data=json.dumps({'phone': '123'}), content_type='application/json')
        self.assertEqual(r.status_code, 400)
        s, v = _otp_patches()
        codes = []
        with s, v:
            for _ in range(5):
                codes.append(self.client.post(PHONE_URL + 'send/', data=json.dumps({'phone': '9876543210'}),
                                              content_type='application/json').status_code)
        self.assertEqual(codes[:3], [200, 200, 200])
        self.assertEqual(codes[3], 429)


class PhoneGateTests(TestCase):
    def setUp(self):
        QrProtection.objects.create(qr_id='QRTEST1', owner_uid='o1', require_phone_verify=True)

    def _req(self, token=None):
        req = RequestFactory().post('/x')
        if token:
            req.COOKIES[service.COOKIE_NAME] = token
        return req

    def _verified_token(self, phone='9876543210'):
        r = post(self.client, qr_id='QRTEST1')
        ScanSession.objects.update(verified_phone=phone)
        return r.cookies[service.COOKIE_NAME].value

    def test_unreported_qr_is_never_gated(self):
        QrProtection.objects.all().delete()
        self.assertIsNone(service.phone_gate(self._req(), 'QRTEST1', 'call'))

    def test_call_and_sms_need_verification(self):
        for action in ('call', 'sms', 'mp_sms'):
            r = service.phone_gate(self._req(), 'QRTEST1', action)
            self.assertEqual(r.status_code, 403, action)
            self.assertEqual(json.loads(r.content)['error_type'], 'phone_verification_required')

    def test_predefined_alert_and_lost_mode_stay_open(self):
        for action in ('push', 'mp_push', 'lost_mode_sighting', 'lost_mode_sms'):
            self.assertIsNone(service.phone_gate(self._req(), 'QRTEST1', action), action)

    def test_verified_session_is_allowed_and_logged(self):
        tok = self._verified_token()
        self.assertIsNone(service.phone_gate(self._req(tok), 'QRTEST1', 'sms'))
        service.observe_contact(self._req(tok), 'QRTEST1', 'sms')
        self.assertEqual(ScanContact.objects.get().verified_phone, '9876543210')

    def test_call_from_a_different_number_is_refused(self):
        tok = self._verified_token()
        self.assertIsNone(service.phone_gate(self._req(tok), 'QRTEST1', 'call', caller_phone='9876543210'))
        r = service.phone_gate(self._req(tok), 'QRTEST1', 'call', caller_phone='9123456789')
        self.assertEqual(r.status_code, 403)

    def test_token_for_another_qr_or_expired_is_refused(self):
        tok = self._verified_token()
        QrProtection.objects.create(qr_id='OTHERQR', owner_uid='o1', require_phone_verify=True)
        self.assertEqual(service.phone_gate(self._req(tok), 'OTHERQR', 'sms').status_code, 403)
        ScanSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(service.phone_gate(self._req(tok), 'QRTEST1', 'sms').status_code, 403)

    def test_blocked_attempt_is_flagged_in_activity(self):
        req = self._req()
        service.observe_contact(req, 'QRTEST1', 'sms')
        service.phone_gate(req, 'QRTEST1', 'sms')
        self.assertTrue(ScanContact.objects.get().blocked)

    def test_signed_in_app_caller_uses_firebase_phone(self):
        req = self._req()
        req.sdt_signed_in, req.sdt_signed_in_phone = True, ''
        self.assertEqual(service.phone_gate(req, 'QRTEST1', 'call').status_code, 403)
        req.sdt_signed_in_phone = '9876543210'
        self.assertIsNone(service.phone_gate(req, 'QRTEST1', 'call', caller_phone='9876543210'))
        self.assertEqual(service.phone_gate(req, 'QRTEST1', 'call', caller_phone='9123456789').status_code, 403)

    def test_gate_fails_open_on_internal_error(self):
        with patch('scan_security.service.phone_required', side_effect=RuntimeError('db down')):
            self.assertIsNone(service.phone_gate(self._req(), 'QRTEST1', 'sms'))

    def test_signed_in_sms_gate(self):
        from types import SimpleNamespace
        from api.errors import ApiError
        req = self._req()
        with self.assertRaises(ApiError):
            service.gate_signed_in(req, 'QRTEST1', 'sms', SimpleNamespace(phone_number=''))
        service.gate_signed_in(req, 'QRTEST1', 'sms', SimpleNamespace(phone_number='+919876543210'))
        service.gate_signed_in(req, 'QRTEST1', 'push', SimpleNamespace(phone_number=''))
        service.gate_signed_in(req, 'NOPROT', 'sms', SimpleNamespace(phone_number=''))


class OwnerApiTests(TestCase):
    """Calls the router functions directly with a fake authenticated owner."""

    def _req(self, uid='owner1'):
        from types import SimpleNamespace
        return SimpleNamespace(auth=SimpleNamespace(uid=uid, phone_number=''))

    def setUp(self):
        self.a = ScanContact.objects.create(qr_id='QR1', vehicle_id='veh1', owner_uid='owner1', action='sms')
        self.b = ScanContact.objects.create(qr_id='QR2', vehicle_id='veh2', owner_uid='someoneelse', action='call')

    def test_activity_lists_only_my_scans_and_can_filter_by_vehicle(self):
        from api.routers import scan_security as r
        items = r.activity(self._req())['items']
        self.assertEqual([i['id'] for i in items], [self.a.pk])
        self.assertEqual(r.activity(self._req(), vehicleId='veh2')['items'], [])

    def test_report_flags_only_that_scanner_not_the_whole_qr(self):
        from api.routers import scan_security as r
        c = ScanContact.objects.create(qr_id='QR1', owner_uid='owner1', action='call',
                                       dev_hash='devA', ip_hash='ipA', verified_phone='9876543210')
        out = r.report(self._req(), c.pk)
        self.assertTrue(out['scannerFlagged'])
        self.assertFalse(QrProtection.objects.filter(qr_id='QR1').exists())   # QR-wide switch untouched
        kinds = sorted(ScannerFlag.objects.filter(qr_id='QR1').values_list('kind', flat=True))
        self.assertEqual(kinds, ['device', 'ip', 'phone'])
        c.refresh_from_db(); self.assertTrue(c.reported)

    def test_undo_report_removes_the_flags(self):
        from api.routers import scan_security as r
        c = ScanContact.objects.create(qr_id='QR1', owner_uid='owner1', action='call', dev_hash='devA', ip_hash='ipA')
        r.report(self._req(), c.pk)
        r.undo_report(self._req(), c.pk)
        self.assertEqual(ScannerFlag.objects.count(), 0)
        c.refresh_from_db(); self.assertFalse(c.reported)

    def test_cannot_report_someone_elses_scan(self):
        from api.errors import ApiError
        from api.routers import scan_security as r
        with self.assertRaises(ApiError):
            r.report(self._req(), self.b.pk)
        self.assertFalse(QrProtection.objects.filter(qr_id='QR2').exists())

    def test_protection_get_put_require_ownership(self):
        from api.errors import ApiError
        from api.routers import scan_security as r
        with patch('scan_security.service.owner_for_qr', return_value=('owner1', 'veh1')):
            self.assertFalse(r.get_protection(self._req(), 'QR1')['requirePhoneVerify'])
            r.put_protection(self._req(), 'QR1', r.ProtectionIn(requirePhoneVerify=True))
            self.assertTrue(r.get_protection(self._req(), 'QR1')['requirePhoneVerify'])
        with patch('scan_security.service.owner_for_qr', return_value=('owner1', 'veh1')):
            with self.assertRaises(ApiError):
                r.get_protection(self._req('intruder'), 'QR1')
        with patch('scan_security.service.owner_for_qr', return_value=('', '')):
            with self.assertRaises(ApiError):
                r.put_protection(self._req(), 'QRX', r.ProtectionIn(requirePhoneVerify=True))


class BearerSignedInTests(TestCase):
    def setUp(self):
        QrProtection.objects.create(qr_id='QRTEST1', owner_uid='o1', require_phone_verify=True)

    def _req(self, auth=None):
        extra = {'HTTP_AUTHORIZATION': auth} if auth else {}
        return RequestFactory().post('/x', **extra)

    def test_app_caller_with_phone_token_passes(self):
        with patch('api.firebase.verify_id_token', return_value={'uid': 'u', 'phone_number': '+919876543210'}):
            req = self._req('Bearer tok')
            self.assertIsNone(service.phone_gate(req, 'QRTEST1', 'call', caller_phone='9876543210'))
            service.observe_contact(req, 'QRTEST1', 'call')
        self.assertEqual(ScanContact.objects.get().verified_phone, '9876543210')

    def test_app_caller_without_phone_or_with_bad_token_is_refused(self):
        with patch('api.firebase.verify_id_token', return_value={'uid': 'u'}):
            self.assertEqual(service.phone_gate(self._req('Bearer tok'), 'QRTEST1', 'call').status_code, 403)
        with patch('api.firebase.verify_id_token', side_effect=ValueError('bad')):
            self.assertEqual(service.phone_gate(self._req('Bearer forged'), 'QRTEST1', 'call').status_code, 403)



class ReportedScannerOnlyTests(TestCase):
    """After a report only that scanner is affected; the QR works normally for everyone else."""

    def setUp(self):
        self.reporter_dev = 'cookie-of-the-reported-person'
        self.dev_hash = service._digest('dev:' + self.reporter_dev)
        self.ip = '203.0.113.7'
        self.ip_h = service._digest('ip:' + self.ip)
        ScannerFlag.objects.create(qr_id='QRTEST1', kind='device', value=self.dev_hash, owner_uid='o1',
                                   expires_at=timezone.now() + timedelta(days=30))

    def _req(self, dev=None, ip='198.51.100.9', token=None):
        req = RequestFactory().post('/x', REMOTE_ADDR=ip)
        if dev:
            req.COOKIES[service.DEV_COOKIE] = dev
        if token:
            req.COOKIES[service.COOKIE_NAME] = token
        return req

    def test_everyone_else_is_untouched(self):
        for action in ('call', 'sms', 'push', 'mp_sms', 'mp_push', 'lost_mode_sighting'):
            self.assertIsNone(service.phone_gate(self._req(dev='another-person'), 'QRTEST1', action), action)
        self.assertIsNone(service.phone_gate(self._req(), 'QRTEST1', 'call'))   # no device cookie at all

    def test_other_people_do_not_see_a_verification_prompt(self):
        c = self.client
        c.cookies[service.DEV_COOKIE] = 'another-person'
        d = post(c, qr_id='QRTEST1').json()
        self.assertFalse(d['phone_verify_required'])
        self.assertFalse(d['restricted'])

    def test_the_reported_device_must_verify_for_every_contact_action(self):
        for action in ('call', 'sms', 'push', 'mp_push'):
            r = service.phone_gate(self._req(dev=self.reporter_dev), 'QRTEST1', action)
            self.assertEqual(r.status_code, 403, action)
            self.assertEqual(json.loads(r.content)['error_type'], 'phone_verification_required')
        # genuine help is never blocked
        self.assertIsNone(service.phone_gate(self._req(dev=self.reporter_dev), 'QRTEST1', 'lost_mode_sighting'))

    def test_the_reported_device_is_told_to_verify_on_scan(self):
        self.client.cookies[service.DEV_COOKIE] = self.reporter_dev
        d = post(self.client, qr_id='QRTEST1').json()
        self.assertTrue(d['phone_verify_required'])

    def test_reported_device_can_continue_after_verifying_a_different_number(self):
        self.client.cookies[service.DEV_COOKIE] = self.reporter_dev
        r = post(self.client, qr_id='QRTEST1')
        tok = r.cookies[service.COOKIE_NAME].value
        ScanSession.objects.update(verified_phone='9123456789')
        self.assertIsNone(service.phone_gate(self._req(dev=self.reporter_dev, token=tok), 'QRTEST1', 'sms'))

    def test_a_reported_phone_number_is_blocked_even_from_a_new_device(self):
        ScannerFlag.objects.create(qr_id='QRTEST1', kind='phone', value='9876543210', owner_uid='o1',
                                   expires_at=timezone.now() + timedelta(days=90))
        r = post(self.client, qr_id='QRTEST1')
        tok = r.cookies[service.COOKIE_NAME].value
        ScanSession.objects.update(verified_phone='9876543210')
        res = service.phone_gate(self._req(dev='brand-new-browser', token=tok), 'QRTEST1', 'sms')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(json.loads(res.content)['error_type'], 'contact_restricted')

    def test_verifying_a_reported_number_says_restricted(self):
        ScannerFlag.objects.create(qr_id='QRTEST1', kind='phone', value='9876543210', owner_uid='o1',
                                   expires_at=timezone.now() + timedelta(days=90))
        post(self.client, qr_id='QRTEST1')
        s, v = _otp_patches()
        with s, v:
            d = self.client.post(PHONE_URL + 'verify/', data=json.dumps({'phone': '9876543210', 'otp': '1234'}),
                                 content_type='application/json').json()
        self.assertTrue(d['restricted'])

    def test_network_flag_matches_but_expires(self):
        ScannerFlag.objects.all().delete()
        ScannerFlag.objects.create(qr_id='QRTEST1', kind='ip', value=self.ip_h, owner_uid='o1',
                                   expires_at=timezone.now() + timedelta(days=7))
        self.assertEqual(service.phone_gate(self._req(ip=self.ip), 'QRTEST1', 'sms').status_code, 403)
        ScannerFlag.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(service.phone_gate(self._req(ip=self.ip), 'QRTEST1', 'sms'))

    def test_flags_are_per_qr(self):
        self.assertIsNone(service.phone_gate(self._req(dev=self.reporter_dev), 'OTHERQR', 'sms'))

    def test_signed_in_app_user_with_reported_number_is_blocked(self):
        from types import SimpleNamespace
        from api.errors import ApiError
        ScannerFlag.objects.create(qr_id='QRTEST1', kind='phone', value='9876543210', owner_uid='o1',
                                   expires_at=timezone.now() + timedelta(days=90))
        with self.assertRaises(ApiError):
            service.gate_signed_in(self._req(), 'QRTEST1', 'sms', SimpleNamespace(phone_number='+919876543210'))
        service.gate_signed_in(self._req(), 'QRTEST1', 'sms', SimpleNamespace(phone_number='+919123456789'))

    def test_session_sets_a_long_lived_device_cookie(self):
        r = post(self.client, qr_id='QRTEST1')
        self.assertIn(service.DEV_COOKIE, r.cookies)
        self.assertTrue(r.cookies[service.DEV_COOKIE]['httponly'])
        first = r.cookies[service.DEV_COOKIE].value
        r2 = post(self.client, qr_id='QRTEST1')   # the browser sends it back; the id stays the same
        self.assertEqual(r2.cookies[service.DEV_COOKIE].value, first)

    def test_contact_records_the_device_so_the_owner_can_report_it(self):
        service.observe_contact(self._req(dev=self.reporter_dev), 'QRTEST1', 'call')
        self.assertEqual(ScanContact.objects.get().dev_hash, self.dev_hash)
