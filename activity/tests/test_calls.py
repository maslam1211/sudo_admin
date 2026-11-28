"""Call history through the API."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest import mock

from django.test import Client, TestCase

from activity.models import Call
from api.tests.fakes import FakeDB


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


class CallApiTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db)):
            p.start()
            self.addCleanup(p.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='a'):
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            HTTP_AUTHORIZATION=f'Bearer good-{uid}')

    def test_create_replay_update_and_party_rules(self):
        started = int(datetime(2026, 11, 28, 10, tzinfo=timezone.utc).timestamp() * 1000)
        body = {'callerId': 'a', 'receiverId': 'b', 'channelName': 'ch1', 'callLane': 'routed', 'vehicleId': 'v1',
                'timestampMs': started, 'routed': True}
        self.assertEqual(self.call('put', '/api/v1/calls/call_123456', body).status_code, 200)
        self.assertEqual(self.call('put', '/api/v1/calls/call_123456', body).status_code, 200)   # Hive replay
        doc = self.db.docs['calls/call_123456']
        self.assertEqual((doc['callerId'], doc['callStatus'], doc['duration'], doc['routed']), ('a', 'calling', 0, True))
        self.assertEqual(doc['timestamp'], datetime(2026, 11, 28, 10, tzinfo=timezone.utc))
        self.call('put', '/api/v1/calls/call_123456', {'callStatus': 'completed', 'duration': 42}, uid='b')
        self.assertEqual((self.db.docs['calls/call_123456']['callStatus'], self.db.docs['calls/call_123456']['duration']),
                         ('completed', 42))
        self.assertEqual(Call.objects.get(id='call_123456').call_status, 'completed')
        self.assertEqual(self.call('put', '/api/v1/calls/call_123456', {'duration': 1}, uid='c').status_code, 404)
        self.assertEqual(self.call('put', '/api/v1/calls/call_123456', {'receiverId': 'c'}).status_code, 400)
        self.assertEqual(self.call('put', '/api/v1/calls/call_999999', {'callerId': 'x', 'receiverId': 'y'}).status_code,
                         400)
        self.assertEqual(self.call('put', '/api/v1/calls/bad id', {'callerId': 'a', 'receiverId': 'b'}).status_code, 400)

    def test_delete_only_own_calls(self):
        self.db.put('calls/call_mine01', {'callerId': 'a', 'receiverId': 'b'})
        self.db.put('calls/call_other1', {'callerId': 'x', 'receiverId': 'y'})
        r = self.call('post', '/api/v1/calls/delete', {'ids': ['call_mine01', 'call_other1', 'call_nope01']})
        self.assertEqual(r.json(), {'deleted': 1})
        self.assertNotIn('calls/call_mine01', self.db.docs)
        self.assertIn('calls/call_other1', self.db.docs)
