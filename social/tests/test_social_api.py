"""Step 4: notifications, chat and community writes through the API."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest import mock

from django.test import Client, TestCase

from api.tests.fakes import FakeDB, fake_run_transaction
from social.models import Notification, SocialSubDocument

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


class Base(TestCase):
    def setUp(self):
        self.db = FakeDB()
        for uid, name in (('a', 'Asha'), ('b', 'Bob'), ('c', 'Chitra'), ('d', 'Dev')):
            self.db.put(f'users/{uid}', {'fullName': name})
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db),
                  mock.patch('api.firebase.run_transaction', side_effect=fake_run_transaction)):
            p.start()
            self.addCleanup(p.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='a'):
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            HTTP_AUTHORIZATION=f'Bearer good-{uid}')


class NotificationTests(Base):
    def test_send_to_another_user(self):
        r = self.call('post', '/api/v1/notifications', {'userId': 'b', 'title': 'Vehicle alert', 'body': 'Lights on',
                                                        'type': 'vehicle_alert', 'data': {'vehicleId': 'v1'},
                                                        'seen': True})
        self.assertEqual(r.status_code, 201, r.content)
        doc = self.db.docs[f"notifications/{r.json()['id']}"]
        self.assertEqual((doc['userId'], doc['senderId'], doc['seen'], doc['data']), ('b', 'a', False, {'vehicleId': 'v1'}))
        self.assertEqual(self.call('post', '/api/v1/notifications', {'userId': 'nobody', 'title': 'x'}).status_code, 404)
        self.assertEqual(self.call('post', '/api/v1/notifications', {'userId': 'b'}).status_code, 400)

    def test_own_inbox_upsert_keeps_read_rows_read(self):
        nid = 'n_a_abc123_99'
        self.assertEqual(self.call('put', '/api/v1/me/notifications/n_b_abc_1', {'title': 'x'}).status_code, 400)
        self.call('put', f'/api/v1/me/notifications/{nid}', {'title': 'Scan', 'body': 'Someone scanned', 'type': 'qr'})
        self.call('patch', f'/api/v1/me/notifications/{nid}', {'seen': True})
        self.call('put', f'/api/v1/me/notifications/{nid}', {'title': 'Scan', 'body': 'Someone scanned', 'seen': False})
        self.assertTrue(self.db.docs[f'notifications/{nid}']['seen'])
        self.assertTrue(Notification.objects.get(id=nid).seen)
        self.call('patch', f'/api/v1/me/notifications/{nid}', {'acknowledged': True, 'data': {'duration': 30}})
        doc = self.db.docs[f'notifications/{nid}']
        self.assertEqual((doc['acknowledged'], doc['data']), (True, {'duration': 30}))
        self.assertEqual(self.call('patch', f'/api/v1/me/notifications/{nid}', {'seen': False}, uid='b').status_code, 404)

    def test_mark_seen_and_delete_only_own_rows(self):
        self.db.put('notifications/mine01', {'userId': 'a', 'seen': False})
        self.db.put('notifications/mine02', {'userId': 'a', 'seen': False})
        self.db.put('notifications/theirs', {'userId': 'b', 'seen': False})
        r = self.call('post', '/api/v1/me/notifications/seen', {'ids': ['mine01', 'theirs']})
        self.assertEqual(r.json(), {'seen': 1})
        self.assertFalse(self.db.docs['notifications/theirs']['seen'])
        self.assertEqual(self.call('post', '/api/v1/me/notifications/delete', {'ids': ['mine01', 'theirs']}).json(),
                         {'deleted': 1})
        self.assertEqual(self.call('post', '/api/v1/me/notifications/delete-all').json(), {'deleted': 1})
        self.assertEqual([p for p in self.db.docs if p.startswith('notifications/')], ['notifications/theirs'])

    def test_offline_replay_adds_to_own_inbox(self):
        r = self.call('post', '/api/v1/me/notifications', {'title': 'Missed', 'body': 'x',
                                                           'createdAtMs': int(NOW.timestamp() * 1000)})
        doc = self.db.docs[f"notifications/{r.json()['id']}"]
        self.assertEqual((doc['userId'], doc['createdAt']), ('a', NOW))


class ChatTests(Base):
    def test_open_send_read_delete(self):
        chat_id = self.call('post', '/api/v1/chats', {'userId': 'b'}).json()['chatId']
        self.assertEqual(self.call('post', '/api/v1/chats', {'userId': 'b'}, uid='a').json(),
                         {'chatId': chat_id, 'created': False})
        self.assertEqual(self.call('post', '/api/v1/chats', {'userId': 'a'}, uid='b').json()['chatId'], chat_id)
        chat = self.db.docs[f'chats/{chat_id}']
        self.assertEqual((chat['pairKey'], chat['participants'][1]['name']), ('a_b', 'Bob'))
        r = self.call('post', f'/api/v1/chats/{chat_id}/messages', {'text': 'hi', 'clientMessageId': 'msg_000001',
                                                                     'receiverId': 'c'})
        self.assertEqual(r.json(), {'messageId': 'msg_000001', 'created': True})
        msg = self.db.docs[f'chats/{chat_id}/messages/msg_000001']
        self.assertEqual((msg['sender'], msg['receiver']), ('a', 'b'))          # receiver = the other participant
        self.assertEqual(self.db.docs[f'chats/{chat_id}']['unreadCount']['b'], 1)
        self.call('post', f'/api/v1/chats/{chat_id}/messages', {'text': 'hi', 'clientMessageId': 'msg_000001'})
        self.assertEqual(self.db.docs[f'chats/{chat_id}']['unreadCount']['b'], 1)   # retry is not a new message
        self.assertEqual(self.call('post', f'/api/v1/chats/{chat_id}/messages', {'text': 'x'}, uid='c').status_code, 404)
        self.call('post', f'/api/v1/chats/{chat_id}/read', uid='b')
        self.assertEqual(self.db.docs[f'chats/{chat_id}']['unreadCount']['b'], 0)
        self.assertTrue(SocialSubDocument.objects.filter(path=f'chats/{chat_id}/messages/msg_000001').exists())
        self.call('delete', f'/api/v1/chats/{chat_id}', uid='b')
        self.assertFalse(any(p.startswith(f'chats/{chat_id}') for p in self.db.docs))

    def test_blocked_and_push_replay_rules(self):
        chat_id = self.call('post', '/api/v1/chats', {'userId': 'b'}).json()['chatId']
        self.db.put('blocked_users/x1', {'blockerId': 'b', 'blockedUserId': 'a'})
        self.assertEqual(self.call('post', f'/api/v1/chats/{chat_id}/messages', {'text': 'hi'}).status_code, 403)
        r = self.call('post', f'/api/v1/chats/{chat_id}/messages/from-push',
                      {'messageId': 'push_00001', 'senderId': 'c', 'receiverId': 'b', 'text': 'forged'}, uid='b')
        self.assertEqual(r.status_code, 403)
        r = self.call('post', f'/api/v1/chats/{chat_id}/messages/from-push',
                      {'messageId': 'push_00002', 'senderId': 'a', 'receiverId': 'b', 'text': 'from push',
                       'createdAtMs': int(NOW.timestamp() * 1000)}, uid='b')
        self.assertEqual(r.json(), {'messageId': 'push_00002', 'created': True})
        self.assertEqual(self.db.docs[f'chats/{chat_id}/messages/push_00002']['timestamp'], NOW)


class CommunityTests(Base):
    def join(self, uid):
        self.assertEqual(self.call('post', '/api/v1/community/join', {'displayName': uid.upper(),
                                                                      'agreementVersion': '1'}, uid=uid).status_code, 200)

    def test_members_only_and_counts(self):
        self.assertEqual(self.call('post', '/api/v1/community/posts', {'title': 'x'}).status_code, 403)
        self.join('a')
        self.join('b')
        r = self.call('post', '/api/v1/community/posts', {'title': 'My car', 'description': 'Clean',
                                                          'imageUrl': 'https://img/1.jpg', 'status': 'x'})
        self.assertEqual(r.status_code, 201, r.content)
        pid = r.json()['id']
        post = self.db.docs[f'community_posts/{pid}']
        self.assertEqual((post['authorId'], post['status'], post['moderationStatus'], post['searchText']),
                         ('a', 'active', 'approved', 'my car clean a'))
        self.assertEqual(self.db.docs['community_profiles/a']['totalPosts'], 1)
        self.assertTrue(self.call('post', f'/api/v1/community/posts/{pid}/like', uid='b').json()['liked'])
        self.assertEqual(self.db.docs[f'community_posts/{pid}']['likesCount'], 1)
        self.assertFalse(self.call('post', f'/api/v1/community/posts/{pid}/like', uid='b').json()['liked'])
        self.assertEqual(self.db.docs[f'community_posts/{pid}']['likeCount'], 0)
        self.assertTrue(self.call('post', f'/api/v1/community/posts/{pid}/save', uid='b').json()['saved'])
        cid = self.call('post', f'/api/v1/community/posts/{pid}/comments', {'text': 'Nice'}, uid='b').json()['id']
        self.assertEqual(self.db.docs[f'community_posts/{pid}']['commentsCount'], 1)
        self.assertEqual(self.call('put', f'/api/v1/community/posts/{pid}/comments/{cid}', {'text': 'hack'}).status_code,
                         404)
        self.call('put', f'/api/v1/community/posts/{pid}/comments/{cid}', {'text': 'Very nice'}, uid='b')
        self.assertTrue(self.call('post', f'/api/v1/community/posts/{pid}/comments/{cid}/like').json()['liked'])
        self.call('delete', f'/api/v1/community/posts/{pid}/comments/{cid}', uid='b')
        c = self.db.docs[f'community_posts/{pid}/comments/{cid}']
        self.assertEqual((c['isDeleted'], c['text']), (True, '[deleted]'))
        self.assertEqual(self.db.docs[f'community_posts/{pid}']['commentCount'], 0)

    def test_reports_hide_after_three_different_people(self):
        for uid in 'abcd':
            self.join(uid)
        pid = self.call('post', '/api/v1/community/posts', {'title': 'Spam', 'imageUrl': 'https://i'}).json()['id']
        for _ in range(3):
            self.call('post', '/api/v1/community/reports', {'targetType': 'post', 'targetId': pid, 'reason': 'spam'},
                      uid='b')
        self.assertEqual(self.db.docs[f'community_posts/{pid}']['status'], 'active')
        self.assertEqual(self.db.docs[f'community_posts/{pid}']['reportsCount'], 1)
        self.call('post', '/api/v1/community/reports', {'targetType': 'post', 'targetId': pid, 'reason': 'spam'}, uid='c')
        self.call('post', '/api/v1/community/reports', {'targetType': 'post', 'targetId': pid, 'reason': 'spam'}, uid='d')
        post = self.db.docs[f'community_posts/{pid}']
        self.assertEqual((post['status'], post['moderationStatus'], post['reportsCount']), ('hidden', 'flagged', 3))
