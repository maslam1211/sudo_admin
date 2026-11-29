"""Pushes through the API (port of sendPushToUser / sendPushToToken)."""

from __future__ import annotations

from unittest import mock

from django.test import SimpleTestCase

from social import push

from .test_social_api import Base


class FakeUnregistered(Exception):
    pass


FakeUnregistered.__name__ = 'UnregisteredError'


class PushApiTests(Base):
    def setUp(self):
        super().setUp()
        self.db.put('users/b', {'fullName': 'Bob', 'fcmToken': 'tok-b'})
        self.db.put('users/a', {'fullName': 'Asha', 'fcmToken': 'tok-a'})
        self.db.put('vehicles/v1', {'ownerId': 'b', 'registrationNumber': 'KL07AB1234'})
        p = mock.patch('firebase_admin.messaging.send', return_value='mid')
        self.send = p.start()
        self.addCleanup(p.stop)

    def push(self, body, uid='a', path='user'):
        return self.call('post', f'/api/v1/push/{path}', body, uid=uid).json()

    def test_scanner_alerts_vehicle_owner_with_inbox_row_and_badge(self):
        r = self.push({'userId': 'b', 'title': 'Alert', 'body': 'Your lights are on',
                       'data': {'type': 'vehicle_alert', 'vehicle_id': 'v1', 'registration_number': 'KL07AB1234'}})
        self.assertTrue(r['success'], r)
        message = self.send.call_args.args[0]
        self.assertEqual(message.token, 'tok-b')
        self.assertEqual(message.notification.title, 'Vehicle Owner Contact Request · KL07AB1234')
        self.assertEqual(message.android.notification.channel_id, push.CHANNEL_VEHICLE_ISSUE)
        self.assertEqual(message.data['notification_stored'], 'true')
        inbox = [d for k, d in self.db.docs.items() if k.startswith('notifications/')]
        self.assertEqual((len(inbox), inbox[0]['userId'], inbox[0]['seen']), (1, 'b', False))
        self.assertEqual(message.apns.payload.aps.badge, 1)

    def test_stranger_refused_and_self_allowed(self):
        self.assertEqual(self.push({'userId': 'c', 'title': 'Hi', 'body': 'x'})['error'], 'NOT_ALLOWED')
        self.assertTrue(self.push({'userId': 'a', 'title': 'Test', 'body': 'Hello me'})['success'])

    def test_blocked_sender_refused(self):
        self.db.put('blocked_users/x', {'blockerId': 'b', 'blockedUserId': 'a'})
        r = self.push({'userId': 'b', 'title': 'Alert', 'body': 'x'})
        self.assertEqual(r['error'], 'NOT_ALLOWED')
        self.send.assert_not_called()

    def test_rate_limit_shared_counter(self):
        self.db.put('push_rate_limits/a', {'tenCount': 30, 'tenStartMs': 10 ** 13, 'dayCount': 30,
                                           'dayStartMs': 10 ** 13})
        with mock.patch('social.push.time.time', return_value=10 ** 10 + 60):
            r = self.push({'userId': 'b', 'title': 'Alert', 'body': 'x'})
        self.assertEqual(r['error'], 'RATE_LIMITED')

    def test_push_disabled_and_no_token(self):
        self.db.put('users/b/user-settings/b', {'enablePushNotification': False})
        self.assertEqual(self.push({'userId': 'b', 'title': 'Alert', 'body': 'x'})['error'], 'PUSH_DISABLED')
        # The inbox row is still stored.
        self.assertTrue([k for k in self.db.docs if k.startswith('notifications/')])
        self.db.put('users/b/user-settings/b', {'enablePushNotification': True})
        self.db.put('users/b', {'fullName': 'Bob'})
        self.assertEqual(self.push({'userId': 'b', 'title': 'Alert', 'body': 'x'})['error'], 'NO_TOKEN')

    def test_too_long_and_bad_args(self):
        self.assertEqual(self.push({'userId': 'b', 'title': 'x' * 121, 'body': 'y'})['error'], 'NOT_ALLOWED')
        self.assertEqual(self.push({'userId': 'b', 'body': 'y'})['error'], 'INVALID_ARGS')

    def test_voice_call_spam_dropped(self):
        r = self.push({'userId': 'b', 'title': 'Trying to call', 'body': 'Someone is placing a voice call'})
        self.assertTrue(r.get('skipped'))
        self.send.assert_not_called()

    def test_lost_mode_is_data_only(self):
        self.push({'userId': 'b', 'title': 'Vehicle seen', 'body': 'Near MG Road',
                   'data': {'type': 'lost_mode_sighting', 'scan_id': 's1'}})
        message = self.send.call_args.args[0]
        self.assertIsNone(message.notification)
        self.assertEqual(message.data['title'], 'Vehicle seen')

    def test_dead_token_cleared(self):
        self.send.side_effect = FakeUnregistered('gone')
        r = self.push({'userId': 'b', 'title': 'Alert', 'body': 'x'})
        self.assertEqual(r['unregisteredCount'], 1)
        self.assertEqual(self.db.docs['users/b']['fcmToken'], '')

    def test_chat_push_saves_message_only_for_real_participants(self):
        self.db.put('chats/c1', {'userIds': ['a', 'b'], 'pairKey': 'a_b', 'unreadCount': {}})
        self.push({'userId': 'b', 'title': 'Asha', 'body': 'On my way',
                   'data': {'type': 'chat_message', 'chat_id': 'c1', 'sender_id': 'a', 'message_id': 'm1'}})
        self.assertEqual(self.db.docs['chats/c1/messages/m1']['text'], 'On my way')
        # Claiming to be someone else: the push goes, nothing is written to the chat.
        self.push({'userId': 'b', 'title': 'Asha', 'body': 'fake',
                   'data': {'type': 'chat_message', 'chat_id': 'c1', 'sender_id': 'c', 'message_id': 'm2'}})
        self.assertNotIn('chats/c1/messages/m2', self.db.docs)

    def test_push_to_token_resolves_owner(self):
        self.assertTrue(self.push({'token': 'tok-b', 'title': 'Alert', 'body': 'x'}, path='token')['success'])
        self.assertEqual(self.push({'token': 'tok-zzz', 'title': 'Alert', 'body': 'x'}, path='token')['error'],
                         'UNKNOWN_TOKEN')

    def test_sign_in_required(self):
        r = self.client.post('/api/v1/push/user', data='{}', content_type='application/json')
        self.assertEqual(r.status_code, 401)


class PolicyUnitTests(SimpleTestCase):
    def test_quota_windows(self):
        state = push.next_quota({}, 1000)
        self.assertEqual(state, {'tenCount': 1, 'tenStartMs': 1000, 'dayCount': 1, 'dayStartMs': 1000})
        full = {'tenCount': 30, 'tenStartMs': 1000, 'dayCount': 30, 'dayStartMs': 1000}
        with self.assertRaises(push.PushRefused):
            push.next_quota(full, 1000 + 60_000)
        after = push.next_quota(full, 1000 + 10 * 60 * 1000)
        self.assertEqual((after['tenCount'], after['dayCount']), (1, 31))

    def test_types_match_cloud_function(self):
        self.assertEqual(push.normalize_type('voice_call_attempt'), 'incoming_call')
        self.assertEqual(push.normalize_type('voice_call_outgoing'), 'voice_call_outgoing')
        self.assertEqual(push.infer_type({'chat_id': 'c'}, ''), 'chat_message')
        self.assertEqual(push.infer_type({'vehicle_id': 'v', 'document_type': 'rc'}, ''), 'document_reminder')
        self.assertFalse(push.is_lost_mode({'type': 'lost_mode_enabled'}))
        self.assertTrue(push.is_lost_mode({'lost_mode': 'true', 'scan_id': 's'}))
        self.assertFalse(push.is_lost_mode({'lost_mode': 'true'}))


class SmartTagContactTests(Base):
    def setUp(self):
        super().setUp()
        self.db.put('multipurpose_qrs/q1', {'purpose': 'multipurpose', 'isAssigned': True, 'userID': 'b'})
        self.db.put('users/b', {'fullName': 'Bob', 'fcmToken': 'tok-b', 'liveStatus': 'available'})
        p = mock.patch('firebase_admin.messaging.send', return_value='mid')
        self.send = p.start()
        self.addCleanup(p.stop)

    def contact(self, method, message='Your bag is here', qr='q1'):
        return self.call('post', f'/api/v1/multipurpose-qrs/{qr}/contact', {'method': method, 'message': message})

    def test_push_sent_to_owner(self):
        r = self.contact('push')
        self.assertEqual(r.json(), {'ok': True, 'message': 'Sent.'})
        message = self.send.call_args.args[0]
        self.assertEqual((message.token, message.data['type'], message.data['qrId']),
                         ('tok-b', 'multipurpose_alert', 'q1'))

    def test_voice_and_sms_follow_owner_settings_and_status(self):
        self.assertEqual(self.contact('voice').json(), {'ok': True})
        self.db.put('users/b/user-settings/b', {'enableNormalCall': False, 'enableSms': 'false'})
        r = self.contact('voice')
        self.assertEqual((r.status_code, r.json()['error']['message']),
                         (400, 'Voice calls are turned off on this account.'))
        self.assertIn('Messages are turned off', self.contact('sms').json()['error']['message'])
        self.db.put('users/b/user-settings/b', {})
        self.db.put('users/b', {'fcmToken': 'tok-b', 'liveStatus': 'dnd'})
        self.assertIn('unavailable', self.contact('sms').json()['error']['message'])
        self.assertIn('Not available', self.contact('voice').json()['error']['message'])

    def test_paused_inactive_unknown_and_empty(self):
        self.assertEqual(self.contact('push', qr='nope').status_code, 404)
        self.db.put('multipurpose_qrs/q1', {'purpose': 'multipurpose', 'isAssigned': True, 'userID': 'b',
                                            'contactPaused': True})
        self.assertIn('paused', self.contact('push').json()['error']['message'])
        self.assertEqual(self.contact('push', message='').status_code, 400)
        self.assertEqual(self.contact('fax').status_code, 400)
        self.send.assert_not_called()

    def test_push_needs_token(self):
        self.db.put('users/b', {'fullName': 'Bob'})
        self.assertIn('no app notification token', self.contact('push').json()['error']['message'])
