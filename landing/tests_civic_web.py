"""CivicSense reporting on the website (landing/civic_web.py)."""

import json
from datetime import datetime, timezone
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from api.errors import ApiError
from civic.service import TERMS_VERSION
from landing import civic_web

UID = 'uid-web-1'


class _Snap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data or {})


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def where(self, *args, **kwargs):
        flt = kwargs.get('filter')
        field, value = (flt.field_path, flt.value) if flt is not None else (args[0], args[2])
        return _Query([r for r in self.rows if r.to_dict().get(field) == value])

    def limit(self, _n):
        return self

    def stream(self):
        return iter(self.rows)


class _Doc:
    def __init__(self, store, coll, doc_id):
        self.store, self.coll, self.doc_id = store, coll, doc_id

    def get(self):
        return _Snap(self.doc_id, self.store.get(self.coll, {}).get(self.doc_id))


class _Coll(_Query):
    def __init__(self, store, name):
        self.store, self.name = store, name
        super().__init__([_Snap(k, v) for k, v in store.get(name, {}).items()])

    def document(self, doc_id):
        return _Doc(self.store, self.name, doc_id)


class FakeDb:
    def __init__(self, store=None):
        self.store = store or {}

    def collection(self, name):
        return _Coll(self.store, name)


def _report(doc_id, status='submitted', **over):
    d = {
        'reportId': f'CS-{doc_id}', 'reporterUid': UID, 'category': 'wrong_parking', 'status': status,
        'vehicleNumberMasked': 'KL07••34', 'address': 'MG Road', 'landmark': 'Bus stop',
        'description': 'Across the gate', 'evidencePaths': ['a', 'b'],
        'createdAt': datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        'timeline': [{'status': 'submitted', 'at': datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc), 'note': None}],
    }
    d.update(over)
    return d


@override_settings(ALLOWED_HOSTS=['testserver'])
class CivicWebTests(TestCase):
    def setUp(self):
        self.db = FakeDb({'users': {UID: {'civicTermsAcceptedVersion': TERMS_VERSION}}})
        patcher = mock.patch.object(civic_web, '_db', return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sign_in(self, client=None):
        client = client or self.client
        session = client.session
        session[civic_web.SESSION_UID] = UID
        session[civic_web.SESSION_PHONE] = '4321'
        session.save()
        return client

    def post_json(self, name, body=None, *args, client=None):
        return (client or self.client).post(reverse(name, args=args), data=json.dumps(body or {}),
                                            content_type='application/json')

    # ── pages ────────────────────────────────────────────────────────────────

    def test_report_page_signed_out_starts_at_sign_in(self):
        res = self.client.get(reverse('civic_report'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('data-signed-in="0"', html)
        self.assertIn('id="crSignIn"', html)
        self.assertIn('civic-report.js', html)
        self.assertEqual(res['Cache-Control'], 'private, no-store')
        self.assertIn('csrftoken', res.cookies)

    def test_report_page_signed_in_knows_terms(self):
        self.sign_in()
        html = self.client.get(reverse('civic_report')).content.decode()
        self.assertIn('data-signed-in="1"', html)
        self.assertIn('data-terms="1"', html)
        self.assertIn('••4321', html)

    def test_report_page_lists_all_issue_types(self):
        from landing.views import CIVIC_ISSUE_TYPES

        html = self.client.get(reverse('civic_report')).content.decode()
        for key, *_ in CIVIC_ISSUE_TYPES:
            self.assertIn(f'value="{key}"', html)

    def test_report_page_offers_camera_and_gallery(self):
        html = self.client.get(reverse('civic_report')).content.decode()
        self.assertIn('id="crCameraInput" accept="image/*" capture="environment"', html)
        self.assertIn('id="crGalleryInput" accept="image/*" multiple', html)
        self.assertIn('Each photo gets a date and time stamp.', html)

    def test_my_reports_signed_out_redirects_to_sign_in(self):
        res = self.client.get(reverse('civic_my_reports'))
        self.assertRedirects(res, reverse('civic_report') + '?next=my-reports', fetch_redirect_response=False)

    def test_my_reports_lists_only_own_reports_newest_first(self):
        self.db.store['civic_reports'] = {
            'old': _report('old', createdAt=datetime(2026, 11, 1, tzinfo=timezone.utc)),
            'new': _report('new', status='resolved', resolutionNote='Owner moved the car.'),
            'theirs': _report('theirs', reporterUid='someone-else'),
        }
        self.db.store['civic_points'] = {UID: {'total': 30, 'level': 'helper'}}
        self.sign_in()
        html = self.client.get(reverse('civic_my_reports')).content.decode()
        self.assertIn('CS-new', html)
        self.assertIn('CS-old', html)
        self.assertNotIn('CS-theirs', html)
        self.assertLess(html.index('CS-new'), html.index('CS-old'))
        self.assertIn('Owner moved the car.', html)
        self.assertIn('Civic helper', html)
        self.assertIn('1 Dec 2026, 2:30 PM', html)  # 09:00 UTC shown in India time
        self.assertIn(reverse('civic_web_report_photo', args=['new', 1]), html)
        # Withdraw only while submitted.
        self.assertIn(reverse('civic_web_withdraw', args=['old']), html)
        self.assertNotIn(reverse('civic_web_withdraw', args=['new']), html)

    def test_my_reports_empty(self):
        self.sign_in()
        self.assertIn('No reports yet', self.client.get(reverse('civic_my_reports')).content.decode())

    # ── sign in ──────────────────────────────────────────────────────────────

    def test_send_code_uses_app_limits_and_sender(self):
        with mock.patch('api.routers.otp._limit_send') as limit, mock.patch('api.routers.otp._send') as send:
            res = self.post_json('civic_web_otp_send', {'phone': '9876543210'})
        self.assertEqual(res.status_code, 200)
        limit.assert_called_once()
        send.assert_called_once_with('+919876543210')

    def test_send_code_bad_number(self):
        res = self.post_json('civic_web_otp_send', {'phone': '12'})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(res.json()['ok'])

    def test_verify_signs_in_with_new_session(self):
        before = self.client.session.session_key
        with mock.patch('api.routers.otp._verify_with_msg91'), \
                mock.patch('api.routers.otp.resolve_uid_for_phone', return_value=UID), \
                mock.patch('accounts.service.record_verified_phone') as record:
            res = self.post_json('civic_web_otp_verify', {'phone': '9876543210', 'otp': '1234'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {'ok': True, 'signedIn': True, 'termsAccepted': True, 'phoneLast4': '3210'})
        self.assertEqual(self.client.session[civic_web.SESSION_UID], UID)
        self.assertNotEqual(self.client.session.session_key, before)
        record.assert_called_once()

    def test_wrong_code_does_not_sign_in(self):
        with mock.patch('api.routers.otp._verify_with_msg91',
                        side_effect=ApiError('invalid-argument', 'Incorrect code. Please try again.')):
            res = self.post_json('civic_web_otp_verify', {'phone': '9876543210', 'otp': '0000'})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['message'], 'Incorrect code. Please try again.')
        self.assertNotIn(civic_web.SESSION_UID, self.client.session)

    def test_sign_out_keeps_admin_session(self):
        session = self.sign_in().session
        session['admin'] = True
        session.save()
        self.post_json('civic_web_sign_out')
        self.assertNotIn(civic_web.SESSION_UID, self.client.session)
        self.assertTrue(self.client.session.get('admin'))

    # ── sign-in required ─────────────────────────────────────────────────────

    def test_writes_need_sign_in(self):
        for name, args in (('civic_web_terms', []), ('civic_web_photo', []), ('civic_web_reports', []),
                           ('civic_web_withdraw', ['x'])):
            with self.subTest(name=name):
                res = self.post_json(name, {}, *args)
                self.assertEqual(res.status_code, 401)
        res = self.client.get(reverse('civic_web_report_photo', args=['x', 0]))
        self.assertEqual(res.status_code, 401)

    def test_csrf_enforced(self):
        client = self.sign_in(Client(enforce_csrf_checks=True))
        res = self.post_json('civic_web_reports', {}, client=client)
        self.assertEqual(res.status_code, 403)

    # ── reporting ────────────────────────────────────────────────────────────

    def test_accept_terms_current_version(self):
        self.sign_in()
        with mock.patch('accounts.service.accept_civic_terms') as accept:
            res = self.post_json('civic_web_terms')
        self.assertEqual(res.status_code, 200)
        accept.assert_called_once_with(self.db, UID, TERMS_VERSION)

    def test_photo_upload_is_private_civic_evidence_for_session_user(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.sign_in()
        with mock.patch('files.uploads.save_upload', return_value={'id': 'f1', 'url': ''}) as save:
            res = self.client.post(reverse('civic_web_photo'), {
                'file': SimpleUploadedFile('p.jpg', b'\xff\xd8\xffdata', content_type='image/jpeg'),
                'requestId': 'req-12345678',
            })
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json(), {'ok': True, 'id': 'f1'})
        uid, kind, data, fields = save.call_args.args
        self.assertEqual((uid, kind, fields), (UID, 'civic_evidence', {'requestId': 'req-12345678'}))

    def test_photo_upload_needs_file(self):
        self.sign_in()
        res = self.client.post(reverse('civic_web_photo'), {'requestId': 'req-12345678'})
        self.assertEqual(res.status_code, 400)

    def test_create_report_uses_session_uid_not_body(self):
        self.sign_in()
        body = {'clientRequestId': 'req-12345678', 'category': 'wrong_parking', 'reporterUid': 'attacker'}
        with mock.patch('civic.service.create_report',
                        return_value={'reportId': 'CS-1', 'docId': 'd1', 'status': 'submitted'}) as create:
            res = self.post_json('civic_web_reports', body)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()['reportId'], 'CS-1')
        db, uid, sent = create.call_args.args
        self.assertEqual(uid, UID)
        self.assertEqual(sent, body)

    def test_create_report_passes_on_rule_errors(self):
        self.sign_in()
        with mock.patch('civic.service.create_report',
                        side_effect=ApiError('resource-exhausted', 'You can send 5 reports a day.')):
            res = self.post_json('civic_web_reports', {})
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.json()['message'], 'You can send 5 reports a day.')

    def test_unexpected_error_is_500_without_details(self):
        self.sign_in()
        with mock.patch('civic.service.create_report', side_effect=RuntimeError('secret detail')):
            res = self.post_json('civic_web_reports', {})
        self.assertEqual(res.status_code, 500)
        self.assertNotIn('secret', res.content.decode())

    def test_withdraw_uses_session_uid(self):
        self.sign_in()
        with mock.patch('civic.service.withdraw_report', return_value={'ok': True}) as withdraw:
            res = self.post_json('civic_web_withdraw', {}, 'doc-1')
        self.assertEqual(res.status_code, 200)
        withdraw.assert_called_once_with(self.db, UID, 'doc-1')

    def test_own_photo_served_privately(self):
        self.sign_in()
        with mock.patch('civic.service.reporter_evidence', return_value=(b'JPEGDATA', 'image/jpeg')) as ev:
            res = self.client.get(reverse('civic_web_report_photo', args=['doc-1', 1]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, b'JPEGDATA')
        self.assertEqual(res['Content-Type'], 'image/jpeg')
        self.assertTrue(res['Cache-Control'].startswith('private'))
        ev.assert_called_once_with(self.db, UID, 'doc-1', 1)

    def test_someone_elses_photo_is_404(self):
        self.sign_in()
        with mock.patch('civic.service.reporter_evidence', side_effect=ApiError('not-found', 'Photo not found.')):
            res = self.client.get(reverse('civic_web_report_photo', args=['doc-1', 0]))
        self.assertEqual(res.status_code, 404)

    # ── public page links into the flow ──────────────────────────────────────

    def test_public_page_links_to_report_and_my_reports(self):
        with mock.patch('landing.views._civic_public_data',
                        return_value={'campaigns': [], 'stats': None, 'leaderboard': []}):
            html = self.client.get(reverse('civic_sense')).content.decode()
        self.assertIn(f'href="{reverse("civic_report")}"', html)
        self.assertIn(f'href="{reverse("civic_my_reports")}"', html)
        self.assertIn('Free for everyone', html)
