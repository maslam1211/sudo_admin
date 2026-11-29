"""This phone's state, location and account deletion through /api/v1/me."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import Client, TestCase

from accounts import device
from api.tests.fakes import FakeAuth, FakeDB, FakeUser, fake_run_transaction

AUTH_TIME = {'value': 0}


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': '', 'auth_time': AUTH_TIME['value']}
    raise ValueError('bad')


class Base(TestCase):
    def setUp(self):
        AUTH_TIME['value'] = int(time.time())
        self.db = FakeDB()
        self.db.put('users/u1', {'fullName': 'Asha', 'emailAddress': 'a@x.com', 'contactNumber': '9800000001',
                                 'activeDeviceId': 'old-phone', 'fcmToken': 'tok-old', 'fcmTokenDeviceId': 'old-phone'})
        self.auth = FakeAuth()
        self.auth.users['u1'] = FakeUser('u1')
        self.send = mock.MagicMock(return_value='mid')
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db),
                  mock.patch('api.firebase.auth_module', return_value=self.auth),
                  mock.patch('api.firebase.run_transaction', side_effect=fake_run_transaction),
                  mock.patch('firebase_admin.messaging.send', self.send)):
            p.start()
            self.addCleanup(p.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='u1'):
        auth = {'HTTP_AUTHORIZATION': f'Bearer good-{uid}'}
        if method == 'get':
            return self.client.get(path, **auth)
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            **auth)


class SessionAndTokenTests(Base):
    def test_new_phone_takes_session_and_old_phone_is_told(self):
        r = self.call('post', '/api/v1/me/session', {'deviceId': 'new-phone', 'sessionNonce': 'n1',
                                                     'deviceInfo': {'model': 'Pixel', 'nested': {'x': 1}}})
        self.assertEqual(r.json(), {'ok': True, 'previousDeviceSignedOut': True})
        u = self.db.docs['users/u1']
        self.assertEqual((u['activeDeviceId'], u['activeSessionNonce'], u['activeDeviceInfo']),
                         ('new-phone', 'n1', {'model': 'Pixel'}))
        message = self.send.call_args.args[0]
        self.assertEqual((message.token, message.data['type']), ('tok-old', 'session_replaced'))
        # Same phone again: nobody is signed out.
        self.send.reset_mock()
        self.assertFalse(self.call('post', '/api/v1/me/session', {'deviceId': 'new-phone', 'sessionNonce': 'n2'})
                         .json()['previousDeviceSignedOut'])
        self.send.assert_not_called()

    def test_only_the_active_phone_saves_its_token(self):
        self.assertEqual(self.call('put', '/api/v1/me/fcm-token', {'token': 't2', 'deviceId': 'other'}).json(),
                         {'saved': False, 'reason': 'another-device'})
        self.assertEqual(self.db.docs['users/u1']['fcmToken'], 'tok-old')
        self.assertTrue(self.call('put', '/api/v1/me/fcm-token', {'token': 't2', 'deviceId': 'old-phone'})
                        .json()['saved'])
        self.assertEqual(self.call('put', '/api/v1/me/fcm-token', {'token': 't2', 'deviceId': 'old-phone'})
                         .json()['reason'], 'unchanged')

    def test_clear_token_only_for_its_own_phone(self):
        self.assertFalse(self.call('post', '/api/v1/me/fcm-token/clear', {'deviceId': 'new-phone'}).json()['cleared'])
        self.assertEqual(self.db.docs['users/u1']['fcmToken'], 'tok-old')
        self.assertTrue(self.call('post', '/api/v1/me/fcm-token/clear', {'deviceId': 'old-phone'}).json()['cleared'])
        self.assertEqual(self.db.docs['users/u1']['fcmToken'], '')

    def test_presence(self):
        self.call('post', '/api/v1/me/presence', {'online': True})
        self.assertTrue(self.db.docs['users/u1']['isOnline'])
        self.assertIsInstance(self.db.docs['users/u1']['lastSeen'], datetime)
        self.call('post', '/api/v1/me/presence', {'online': False})
        self.assertFalse(self.db.docs['users/u1']['isOnline'])


class UsageAndLocationTests(Base):
    def test_chat_image_limit_two_a_day(self):
        self.assertTrue(self.call('get', '/api/v1/me/daily-usage/chat-image').json()['allowed'])
        self.call('post', '/api/v1/me/daily-usage/chat-image')
        r = self.call('post', '/api/v1/me/daily-usage/chat-image').json()
        self.assertEqual((r['used'], r['remaining'], r['allowed']), (2, 0, False))
        self.assertEqual(self.call('post', '/api/v1/me/daily-usage/chat-image').status_code, 429)
        self.assertEqual(self.db.docs['daily_usage/u1']['dailyChatImageUploadCount'], 2)
        self.assertEqual(self.call('get', '/api/v1/me/daily-usage/unknown').status_code, 400)

    def test_usage_resets_on_a_new_day(self):
        yesterday = datetime.now(timezone.utc) - timedelta(days=1, hours=1)
        self.db.put('daily_usage/u1', {'dailyChatImageUploadCount': 2, 'chatImageLastReset': yesterday})
        self.assertEqual(device.usage(self.db, 'u1', 'chat-image')['remaining'], 2)

    def test_location_saved_with_address(self):
        r = self.call('patch', '/api/v1/me/profile', {'latitude': 9.93, 'longitude': 76.26, 'city': 'Kochi',
                                                      'formattedAddress': 'MG Road, Kochi'})
        self.assertEqual(r.status_code, 200, r.content)
        u = self.db.docs['users/u1']
        self.assertEqual((u['latitude'], u['longitude'], u['city'], u['formattedAddress']),
                         (9.93, 76.26, 'Kochi', 'MG Road, Kochi'))
        self.assertEqual(self.call('patch', '/api/v1/me/profile', {'latitude': 99, 'longitude': 1}).status_code, 400)


class DeletionTests(Base):
    def seed(self):
        self.db.put('vehicles/v1', {'ownerId': 'u1'})
        self.db.put('vehicleDocuments/d1', {'vehicleId': 'v1'})
        self.db.put('vehicleDocuments/d2', {'userId': 'u1'})
        self.db.put('chats/c1', {'userIds': ['u1', 'u2']})
        self.db.put('chats/c1/messages/m1', {'text': 'hi'})
        self.db.put('chats/c2', {'userIds': ['u2', 'u3']})
        self.db.put('notifications/n1', {'userId': 'u1'})
        self.db.put('orders/o1', {'userId': 'u1'})
        self.db.put('parking_spots/p1', {'userId': 'u1'})
        self.db.put('blocked_users/b1', {'blockerId': 'u1'})
        self.db.put('qrcodes/q1', {'isAssigned': True, 'userID': 'u1', 'vehicleID': 'v1'})
        self.db.put('calls/k1', {'callerId': 'u1'})
        self.db.put('calls/k2', {'receiverId': 'u1'})
        self.db.put('daily_usage/u1', {'x': 1})
        self.db.put('users/u1/user-settings/u1', {'enableSms': True})

    def test_deletes_everything_and_the_sign_in(self):
        self.seed()
        r = self.call('post', '/api/v1/me/delete-account')
        self.assertEqual(r.status_code, 200, r.content)
        gone = ['vehicles/v1', 'vehicleDocuments/d1', 'vehicleDocuments/d2', 'chats/c1', 'chats/c1/messages/m1',
                'notifications/n1', 'orders/o1', 'parking_spots/p1', 'blocked_users/b1', 'calls/k1', 'calls/k2',
                'daily_usage/u1', 'users/u1/user-settings/u1', 'users/u1']
        self.assertEqual([p for p in gone if p in self.db.docs], [])
        self.assertIn('chats/c2', self.db.docs)                         # other people's chats stay
        q = self.db.docs['qrcodes/q1']
        self.assertEqual((q['isAssigned'], 'userID' in q), (False, False))  # inventory kept, unassigned
        self.assertNotIn('u1', self.auth.users)

    def test_needs_a_recent_sign_in(self):
        self.seed()
        AUTH_TIME['value'] = int(time.time()) - 3600
        r = self.call('post', '/api/v1/me/delete-account')
        self.assertEqual((r.status_code, r.json()['error']['reason']), (403, 'recent-sign-in-required'))
        self.assertIn('users/u1', self.db.docs)


class ReferralCodeOnSignUpTests(Base):
    def test_first_profile_save_assigns_a_referral_code(self):
        self.db.put('users/u9', {})
        r = self.call('post', '/api/v1/me/profile', {'fullName': 'New User'}, uid='u9')
        self.assertEqual(r.status_code, 200, r.content)
        code = self.db.docs['users/u9'].get('referralCode')
        self.assertTrue(code)
        self.assertEqual(self.db.docs[f'referralCodes/{code}']['userId'], 'u9')
