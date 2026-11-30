"""/api/v1/store: the app's reads, checked with the firestore.rules read side."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest import mock

from django.test import Client, TestCase, override_settings

from api.pgstore import PgClient

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def _verify(token):
    uid = token[len('good-'):]
    claims = {'uid': uid}
    if uid == 'admin':
        claims['admin'] = True
    return claims


class StoreApiTests(TestCase):
    def setUp(self):
        self.db = PgClient()
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db)):
            p.start()
            self.addCleanup(p.stop)
        o = override_settings(API_REQUIRE_APP_CHECK=False)
        o.enable()
        self.addCleanup(o.disable)
        self.client = Client()
        put = lambda path, data: self.db.document(path).set(data)  # noqa: E731
        put('users/u1', {'fullName': 'Asha', 'contactNumber': '9800000001', 'fcmToken': 'secret'})
        put('users/u2', {'fullName': 'Binu', 'contactNumber': '9800000002'})
        put('vehicles/v1', {'ownerId': 'u1', 'registrationNumber': 'KL07AB1234', 'createdAt': T0})
        put('vehicles/v2', {'ownerId': 'u2', 'registrationNumber': 'KL07CD5678', 'createdAt': T0})
        put('notifications/n1', {'userId': 'u1', 'seen': False, 'createdAt': T0})
        put('notifications/n2', {'userId': 'u2', 'seen': False, 'createdAt': T0})
        put('chats/c1', {'userIds': ['u1', 'u2']})
        put('chats/c1/messages/m1', {'sender': 'u2', 'text': 'hi', 'createdAt': T0})
        put('multipurpose_qrs/m1', {'userID': 'u1', 'title': 'Bag'})
        put('multipurpose_qrs/m2', {'userID': 'u2', 'title': 'Keys'})
        put('vehicleDocuments/d1', {'vehicleId': 'v1', 'userId': 'u1'})
        put('vehicle_transfers/t1', {'fromOwnerId': 'u2', 'toContact': '9800000001'})
        put('partners/u1', {'status': 'approved'})
        put('payments/p1', {'userId': 'u1'})

    def call(self, endpoint, body, uid='u1'):
        r = self.client.post(f'/api/v1/store/{endpoint}', data=json.dumps(body),
                             content_type='application/json', HTTP_AUTHORIZATION=f'Bearer good-{uid}')
        return r

    def ids(self, body, uid='u1'):
        r = self.call('query', body, uid)
        self.assertEqual(r.status_code, 200, r.content)
        return [d['id'] for d in r.json()['docs']]

    def test_get_public_and_private_user_fields(self):
        own = self.call('get', {'path': 'users/u1'}).json()['doc']['data']
        self.assertEqual(own['fcmToken'], 'secret')
        other = self.call('get', {'path': 'users/u1'}, uid='u2').json()['doc']['data']
        self.assertEqual(other['fullName'], 'Asha')
        self.assertNotIn('fcmToken', other)
        missing = self.call('get', {'path': 'vehicles/nope'}).json()['doc']
        self.assertFalse(missing['exists'])

    def test_denied_reads(self):
        self.assertEqual(self.call('get', {'path': 'notifications/n2'}).status_code, 403)
        self.assertEqual(self.call('get', {'path': 'payments/p1'}).status_code, 403)
        self.assertEqual(self.call('get', {'path': 'partners/u1'}, uid='u2').status_code, 403)
        self.assertEqual(self.call('get', {'path': 'partners/u1'}, uid='admin').status_code, 200)
        self.assertEqual(self.call('query', {'path': 'payments'}).status_code, 403)
        self.assertEqual(self.call('get', {'path': 'chats/c1/messages/m1'}, uid='u3').status_code, 403)
        self.assertEqual(self.client.post('/api/v1/store/get', data='{"path":"users/u1"}',
                                          content_type='application/json').status_code, 401)

    def test_queries_return_only_readable_docs(self):
        self.assertEqual(self.ids({'path': 'notifications'}), ['n1'])
        self.assertEqual(self.ids({'path': 'multipurpose_qrs'}), ['m1'])               # list: own only
        self.assertEqual(self.call('get', {'path': 'multipurpose_qrs/m2'}).status_code, 200)  # get: any
        self.assertEqual(self.ids({'path': 'chats/c1/messages'}), ['m1'])
        self.assertEqual(self.ids({'path': 'vehicleDocuments', 'where': [['vehicleId', '==', 'v1']]}), ['d1'])
        self.assertEqual(self.ids({'path': 'vehicleDocuments'}, uid='u2'), [])
        self.assertEqual(self.ids({'path': 'vehicle_transfers'}), ['t1'])                # by my contact

    def test_filters_order_limit_count_and_types(self):
        body = {'path': 'vehicles', 'where': [['registrationNumber', '==', 'KL07CD5678']]}
        self.assertEqual(self.ids(body), ['v2'])
        r = self.call('query', {'path': 'vehicles', 'where': [
            ['createdAt', '>=', {'__type': 'timestamp', 'value': T0.isoformat()}]],
            'orderBy': [['registrationNumber', 'desc']], 'limit': 1}).json()
        self.assertEqual([d['id'] for d in r['docs']], ['v2'])
        self.assertEqual(r['docs'][0]['data']['createdAt'], {'__type': 'timestamp', 'value': T0.isoformat()})
        self.assertEqual(self.call('query', {'path': 'vehicles', 'count': True}).json(), {'count': 2})
        self.assertEqual(self.call('query', {'path': 'vehicles', 'where': [['a', 'like', 1]]}).status_code, 400)
        self.assertEqual(self.call('get', {'path': 'vehicles'}).status_code, 400)

    def test_start_after_pages(self):
        for i in range(5):
            self.db.document(f'notifications/p{i}').set({'userId': 'u1', 'n': i})
        body = {'path': 'notifications', 'where': [['n', '>=', 0]], 'orderBy': [['n', 'desc']], 'limit': 2}
        self.assertEqual(self.ids(body), ['p4', 'p3'])
        self.assertEqual(self.ids({**body, 'startAfter': 'notifications/p3'}), ['p2', 'p1'])
        self.assertEqual(self.ids({**body, 'startAfter': 'notifications/p1'}), ['p0'])
        self.assertEqual(self.call('query', {**body, 'startAfter': 'vehicles/v1'}).status_code, 400)
