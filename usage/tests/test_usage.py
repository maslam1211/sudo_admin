"""Usage page: request tracking, history from the data copy, and the page itself."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest import mock

from django.core.cache import cache
from django.test import Client, TestCase

from api.models import FirestoreDocument
from usage import features, history, live, record
from usage.models import ActiveUserDay, ApiRouteHour, FeatureUserDay

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 6, 30, tzinfo=timezone.utc)      # 12:00 IST


def ts(d: datetime) -> dict:
    return {'__type': 'timestamp', 'value': d.isoformat()}


def put(path, data):
    parts = path.split('/')
    FirestoreDocument.objects.create(path=path, collection_path='/'.join(parts[:-1]), collection_id=parts[-2],
                                     doc_id=parts[-1], data=data, synced_at=NOW)


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


class FeatureMapTests(TestCase):
    def test_routes_map_to_features(self):
        cases = {
            'me/notifications/<notification_id>': 'Notifications', 'me/family': 'Family sharing',
            'me/profile': 'Profile & settings', 'me/presence': 'App session',
            'vehicles/<vehicle_id>/documents': 'Vehicle documents', 'documents/<document_id>/file': 'Vehicle documents',
            'scans/': 'QR scans', 'vehicles/<vehicle_id>': 'Vehicles', 'chats/<chat_id>/messages': 'Chat',
            'community/posts': 'Community', 'checkout/quote': 'Checkout', 'parking-spots/': 'Parking',
            'transfers/claimable': 'Ownership transfer', 'auth/otp/send': 'Sign-in', 'uploads/': 'Photos',
            'something/new': 'Other',
        }
        for route, name in cases.items():
            self.assertEqual(features.feature_for(route), name, route)
        self.assertEqual(features.route_of('/api/v1/x', 'api/v1/vehicles/<vehicle_id>'), 'vehicles/<vehicle_id>')


class RecordTests(TestCase):
    def test_counts_requests_users_and_features(self):
        for status, ms in ((200, 10), (200, 30), (500, 50), (403, 5)):
            record.record(method='POST', route='chats/<chat_id>/messages', status=status, ms=ms, uid='u1', now=NOW)
        record.record(method='GET', route='me/', status=200, ms=7, uid='u2', now=NOW)
        row = ApiRouteHour.objects.get(route='chats/<chat_id>/messages')
        self.assertEqual((row.requests, row.client_errors, row.server_errors, row.total_ms, row.max_ms, row.feature),
                         (4, 1, 1, 95, 50, 'Chat'))
        self.assertEqual(ActiveUserDay.objects.get(uid='u1').requests, 4)
        self.assertEqual(ActiveUserDay.objects.get(uid='u1').day, TODAY)
        self.assertEqual(FeatureUserDay.objects.count(), 2)

    def test_middleware_records_api_calls_with_the_signed_in_user(self):
        with mock.patch('api.firebase.verify_id_token', side_effect=_verify), \
                mock.patch('api.firebase.firestore_db', side_effect=RuntimeError('no db')):
            Client().get('/api/v1/me', HTTP_AUTHORIZATION='Bearer good-u9')
            Client().get('/api/v1/health')                               # skipped
        self.assertEqual(list(ApiRouteHour.objects.values_list('route', flat=True)), ['me'])
        self.assertEqual(ApiRouteHour.objects.get().requests, 1)
        self.assertTrue(ActiveUserDay.objects.filter(uid='u9').exists())

    def test_a_tracking_failure_never_breaks_the_request(self):
        with mock.patch('usage.record.record', side_effect=RuntimeError('db down')):
            self.assertEqual(Client().get('/api/v1/health').status_code, 200)
            response = Client().get('/api/v1/me')
        self.assertEqual(response.status_code, 401)

    def test_prune_keeps_recent_rows(self):
        record.record(method='GET', route='me', status=200, ms=1, uid='u1', now=NOW - timedelta(days=500))
        record.record(method='GET', route='me', status=200, ms=1, uid='u1', now=NOW)
        record.prune(now=NOW)
        self.assertEqual(ApiRouteHour.objects.count(), 1)
        self.assertEqual(ActiveUserDay.objects.count(), 1)


class HistoryTests(TestCase):
    def setUp(self):
        cache.clear()
        day = lambda n: ts(NOW - timedelta(days=n))                      # noqa: E731
        put('users/u1', {'createdAt': day(40), 'lastSeen': day(0), 'appPlatform': 'android', 'appVersion': '1.1.63',
                         'appBuild': 114})
        put('users/u2', {'createdAt': day(3), 'lastSeen': day(5), 'appPlatform': 'ios', 'appVersion': '1.1.61',
                         'appBuild': 112})
        put('users/u3', {'createdAt': day(2), 'accountDeleted': True})
        put('vehicles/v1', {'ownerId': 'u1', 'createdAt': day(30), 'isLostMode': True})
        put('vehicle_scans/s1', {'scannerId': 'u2', 'ownerId': 'u1', 'vehicleId': 'v1', 'scannedAt': day(1),
                                 'reportedIssue': 'Blocking my car', 'ownerAcknowledged': True})
        put('vehicle_scans/s2', {'scannerId': 'u2', 'ownerId': 'u1', 'vehicleId': 'v1', 'scannedAt': day(45)})
        put('calls/c1', {'callerId': 'u2', 'receiverId': 'u1', 'timestamp': day(1), 'callStatus': 'answered',
                         'duration': 90, 'callType': 'voice'})
        put('notifications/n1', {'userId': 'u1', 'type': 'qr_scan', 'seen': True, 'createdAt': day(1)})
        put('notifications/n2', {'userId': 'u1', 'type': 'promotion', 'seen': False, 'createdAt': day(1)})
        put('chats/c1/messages/m1', {'sender': 'u1', 'receiver': 'u2', 'timestamp': day(1)})
        put('user-settings/u1', {'enableCall': True, 'enableChat': False})
        put('releases/r1', {'latestBuild': 114, 'publishedAt': day(1)})
        put('vehicleDocuments/d1', {'userId': 'u1', 'uploadedAt': day(2), 'documentType': 'insurance',
                                    'expiryDate': ts(NOW + timedelta(days=10))})

    def test_numbers_from_the_data(self):
        s = history.compute(history.load(fresh=True), 30, today=TODAY)
        kpi = {k['label']: k for k in s['kpis']}
        self.assertEqual(kpi['QR scans']['value'], 1)                 # the 45-day-old scan is outside 30 days
        self.assertEqual(kpi['Calls']['value'], 1)
        self.assertEqual(kpi['Chat messages']['value'], 1)
        self.assertEqual(kpi['New customers']['value'], 1)            # deleted account not counted
        self.assertEqual(s['total_users'], 2)
        self.assertEqual(s['active'], {'day': 1, 'week': 2, 'month': 2, 'total': 2})
        adoption = {a['label']: a for a in s['adoption']}
        self.assertEqual(adoption['Scanned someone\'s QR']['users'], 1)
        self.assertEqual(adoption['Scanned someone\'s QR']['pct'], 50)
        self.assertEqual(adoption['Used lost mode']['users'], 1)
        self.assertEqual(s['calls']['answered_pct'], 100)
        self.assertEqual(s['calls']['avg_seconds'], 90)
        self.assertEqual(s['notifications']['seen_pct'], 50)
        self.assertEqual(s['scans']['ack_pct'], 50)
        self.assertEqual(s['apps']['on_latest'], 1)
        docs = dict(next(b for b in s['other'] if b['title'] == 'Vehicle documents')['rows'])
        self.assertEqual(docs['Expiring in 30 days'], 1)
        self.assertEqual(len(s['activity']['labels']), 30)

    def test_empty_data_does_not_fail(self):
        s = history.compute({}, 30, today=TODAY)
        self.assertEqual(s['total_users'], 0)
        self.assertEqual(s['adoption'][0]['pct'], 0)


class LiveTests(TestCase):
    def test_active_users_features_and_retention(self):
        for n, uid in ((0, 'u1'), (0, 'u2'), (1, 'u1'), (8, 'u1')):
            record.record(method='GET', route='scans/', status=200, ms=20, uid=uid, now=NOW - timedelta(days=n))
        t = live.compute(30, today=TODAY, signups={'u1': TODAY - timedelta(days=8), 'u2': TODAY})
        self.assertTrue(t['tracking'])
        self.assertEqual((t['today'], t['wau'], t['mau']), (2, 2, 2))
        self.assertEqual(t['features'][0]['label'], 'QR scans')
        self.assertEqual(t['features'][0]['users'], 2)
        self.assertEqual(t['retention'][0]['cells'][0]['pct'], 100)

    def test_no_tracking_yet(self):
        self.assertEqual(live.compute(30, today=TODAY), {'tracking': False})


class PageTests(HistoryTests):
    def test_page_needs_an_admin_and_renders(self):
        self.assertEqual(Client().get('/admin/usage/').status_code, 302)
        client = Client()
        session = client.session
        session['admin'] = True
        session.save()
        with mock.patch('admin_app.middleware.AdminSessionGuardMiddleware.__call__',
                        lambda self, request: self.get_response(request)):
            response = client.get('/admin/usage/?range=30')
        self.assertEqual(response.status_code, 200, response.content[:500])
        self.assertContains(response, 'How customers use SudoTag')
        self.assertContains(response, 'Feature adoption')
