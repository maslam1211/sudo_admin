"""Step 4: notifications, chat and community copied without missing anything."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase

from api.tests.fakes import FakeDB
from social import sync
from social.models import Chat, CommunityPost, Notification, SocialSubDocument

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def seed(db):
    db.put('notifications/n1', {'userId': 'u1', 'type': 'vehicle_scan', 'seen': False, 'createdAt': NOW,
                                'data': {'vehicleId': 'v1'}})
    db.put('chats/c1', {'pairKey': 'u1_u2', 'userIds': ['u1', 'u2'], 'lastUpdated': NOW, 'unreadCount': {'u2': 1}})
    db.put('chats/c1/messages/m1', {'sender': 'u1', 'receiver': 'u2', 'text': 'hi', 'timestamp': NOW})
    db.put('community_posts/p1', {'authorId': 'u2', 'status': 'published', 'createdAt': NOW, 'likesCount': 1})
    db.put('community_posts/p1/likes/u1', {'createdAt': NOW})
    db.put('community_posts/p1/comments/k1', {'userId': 'u1', 'text': 'nice', 'createdAt': NOW})
    db.put('community_posts/p1/comments/k1/likes/u2', {'createdAt': NOW})
    db.put('community_profiles/u2', {'displayName': 'Bob', 'totalPosts': 1})


class CopyTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        seed(self.db)

    def test_everything_is_copied_with_threads(self):
        stats = sync.import_everything(self.db, subcollections=False)
        self.assertEqual(stats['chats']['sub_documents'], 1)
        self.assertEqual(stats['community_posts']['sub_documents'], 3)
        self.assertEqual(stats['notifications']['sub_documents'], 'not walked')
        self.assertEqual(Notification.objects.get(id='n1').user_id, 'u1')
        self.assertEqual(Chat.objects.get(id='c1').document['unreadCount'], {'u2': 1})
        msg = SocialSubDocument.objects.get(path='chats/c1/messages/m1')
        self.assertEqual((msg.kind, msg.author_id, msg.parent_id, msg.created_at), ('messages', 'u1', 'c1', NOW))
        like = SocialSubDocument.objects.get(path='community_posts/p1/likes/u1')
        self.assertEqual((like.kind, like.author_id), ('likes', 'u1'))
        nested = SocialSubDocument.objects.get(path='community_posts/p1/comments/k1/likes/u2')
        self.assertEqual((nested.kind, nested.author_id, nested.parent_id), ('likes', 'u2', 'p1'))
        self.assertEqual(CommunityPost.objects.get(id='p1').author_id, 'u2')

    def test_deleted_message_kept_marked(self):
        sync.import_everything(self.db)
        del self.db.docs['chats/c1/messages/m1']
        sync.import_everything(self.db, subcollections=False)
        self.assertIsNotNone(SocialSubDocument.objects.get(path='chats/c1/messages/m1').deleted_at)

    def test_reconcile_command(self):
        out = io.StringIO()
        with mock.patch('api.management.commands.migrate_social.firebase.firestore_db', return_value=self.db):
            call_command('migrate_social', '--apply', stdout=out)
            self.assertIn('Reconcile OK', out.getvalue())
            self.db.put('chats/c1/messages/m2', {'sender': 'u2', 'text': 'new'})
            with self.assertRaises(CommandError):
                call_command('migrate_social', stdout=io.StringIO())
