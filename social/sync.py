"""Which Firestore collection goes to which table (through api.copysync).

Chats and community posts are walked with their subcollections (messages,
comments, likes, saves) on every run: there are few of them. Notifications
are many and have no subcollections, so theirs are listed only on the daily
full run.
"""

from __future__ import annotations

from api import copysync
from api.copysync import Table, flag, text, when

from .models import (
    Chat, CommunityPost, CommunityProfile, CommunityReport, Notification, SocialSubDocument,
)

THREADED = [
    Table('chats', Chat,
          lambda d: {'pair_key': text(d.get('pairKey'), 300), 'last_updated': when(d.get('lastUpdated'))}),
    Table('community_posts', CommunityPost,
          lambda d: {'author_id': text(d.get('authorId') or d.get('userId'), 128),
                     'status': text(d.get('status') or d.get('moderationStatus'), 24),
                     'category': text(d.get('category'), 48), 'is_deleted': flag(d.get('isDeleted')),
                     'created_at': when(d.get('createdAt'))}),
]
FLAT = [
    Table('notifications', Notification,
          lambda d: {'user_id': text(d.get('userId'), 128), 'type': text(d.get('type'), 48),
                     'seen': flag(d.get('seen')), 'created_at': when(d.get('createdAt'))}),
    Table('community_profiles', CommunityProfile, lambda d: {}),
    Table('community_reports', CommunityReport,
          lambda d: {'post_id': text(d.get('postId'), 128),
                     'reporter_id': text(d.get('reporterId') or d.get('userId'), 128),
                     'created_at': when(d.get('createdAt'))}),
]
TABLES = THREADED + FLAT


def sub_columns(path: str, data: dict) -> dict:
    """messages: sender + timestamp; comments: userId + createdAt; likes/saves: the doc id is the user."""
    kind = path.split('/')[-2]
    author = data.get('sender') or data.get('userId') or data.get('authorId') or data.get('reporterId')
    if not author and kind in ('likes', 'saves'):
        author = path.split('/')[-1]
    return {'kind': text(kind, 48), 'author_id': text(author, 128),
            'created_at': when(data.get('timestamp') or data.get('createdAt'))}


def import_everything(db, *, subcollections: bool = True) -> dict:
    stats = copysync.import_everything(db, THREADED, SocialSubDocument, subcollections=True, sub_columns=sub_columns)
    stats.update(copysync.import_everything(db, FLAT, SocialSubDocument, subcollections=subcollections,
                                            sub_columns=sub_columns))
    return stats


def import_doc(db, collection: str, doc_id: str) -> None:
    copysync.import_doc(db, TABLES, SocialSubDocument, collection, doc_id, sub_columns=sub_columns)


def reconcile(db):
    return copysync.reconcile(db, TABLES, SocialSubDocument)
