"""Community writes (port of community_store.dart).

Same documents as before (community_posts with likes / saves / comments,
community_profiles, community_reports), so the app's reads keep working.
Checks added on the server:
- only the server changes a post's counts and its status / moderation status
  (the rules let any member set them on anyone's post, e.g. un-hide a
  flagged one);
- a person's report counts once per post: a post is hidden after reports
  from 3 different people, not 3 taps by one person;
- a comment is edited or removed only by its author.
Every write is copied to PostgreSQL at once.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from api import firebase, ratelimit
from api.errors import ApiError

logger = logging.getLogger(__name__)

POSTS, PROFILES, REPORTS = 'community_posts', 'community_profiles', 'community_reports'
HIDE_AFTER_REPORTERS = 3
POSTS_PER_UID_HOUR = 20


def _fs():
    from firebase_admin import firestore

    return firestore


def _now():
    return datetime.now(timezone.utc)


def _copy(db, collection: str, doc_id: str) -> None:
    try:
        from . import sync

        sync.import_doc(db, collection, doc_id)
    except Exception:
        logger.exception('community: copy of %s/%s failed (worker will retry)', collection, doc_id)


def _short(value, n) -> str:
    return str(value or '').strip()[:n]


def _profile(db, uid: str) -> dict:
    snap = db.collection(PROFILES).document(uid).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def _member(db, uid: str) -> dict:
    profile = _profile(db, uid)
    if not (profile.get('isCommunityMember') is True and profile.get('agreementAccepted') is True):
        raise ApiError('permission-denied', 'Join the community first.')
    return profile


# ─── membership ──────────────────────────────────────────────────────────────
def join(db, uid: str, body: dict) -> dict:
    name = _short(body.get('displayName'), 60)
    version = _short(body.get('agreementVersion'), 20)
    if not name or not version:
        raise ApiError('invalid-argument', 'A display name and the agreement are required.')
    photo = _short(body.get('photoUrl'), 1000) or None
    if photo and not photo.startswith('https://'):
        raise ApiError('invalid-argument', 'Photo links must start with https://')
    ref = db.collection(PROFILES).document(uid)
    existing = ref.get()
    membership = {'displayName': name, 'photoUrl': photo, 'isCommunityMember': True, 'agreementAccepted': True,
                  'agreementAcceptedAt': _fs().SERVER_TIMESTAMP, 'agreementVersion': version}
    if existing.exists:
        if (existing.to_dict() or {}).get('joinedAt') is None:
            membership['joinedAt'] = _fs().SERVER_TIMESTAMP
        ref.set(membership, merge=True)
    else:
        ref.set({**membership, 'joinedAt': _fs().SERVER_TIMESTAMP, 'totalPosts': 0, 'totalComments': 0,
                 'helpfulCount': 0, 'badges': []})
    _copy(db, PROFILES, uid)
    return {'joined': True}


def update_profile(db, uid: str, body: dict) -> dict:
    _member(db, uid)
    name = _short(body.get('displayName'), 60)
    if not name:
        raise ApiError('invalid-argument', 'Enter a display name.')
    photo = _short(body.get('photoUrl'), 1000) or None
    if photo and not photo.startswith('https://'):
        raise ApiError('invalid-argument', 'Photo links must start with https://')
    db.collection(PROFILES).document(uid).set({'displayName': name, 'photoUrl': photo, 'isCommunityMember': True},
                                              merge=True)
    _copy(db, PROFILES, uid)
    return {'updated': True}


# ─── posts ───────────────────────────────────────────────────────────────────
def create_post(db, uid: str, body: dict) -> dict:
    profile = _member(db, uid)
    title = _short(body.get('title'), 120)
    description = _short(body.get('description'), 4000)
    image = _short(body.get('imageUrl'), 1000)
    if not title:
        raise ApiError('invalid-argument', 'Give the post a title.')
    if image and not image.startswith('https://'):
        raise ApiError('invalid-argument', 'Photo links must start with https://')
    ratelimit.hit(f'community-post:{uid}', limit=POSTS_PER_UID_HOUR, window_seconds=3600,
                  message='Too many posts. Please try again later.')
    name = _short(body.get('authorName') or profile.get('displayName'), 60)
    photo = profile.get('photoUrl')
    now = _now()
    doc = {
        'userId': uid, 'authorId': uid, 'authorName': name, 'authorPhotoUrl': photo, 'title': title,
        'description': description, 'text': description, 'imageUrl': image or None,
        'imageUrls': [image] if image else [],
        'category': 'Discussion', 'tags': [], 'likesCount': 0, 'likeCount': 0, 'commentsCount': 0,
        'commentCount': 0, 'reportsCount': 0, 'status': 'active', 'moderationStatus': 'approved',
        'createdAt': now, 'updatedAt': now, 'isDeleted': False,
        'searchText': f'{title.lower()} {description.lower()} {name.lower()}',
    }
    _, ref = db.collection(POSTS).add(doc)
    db.collection(PROFILES).document(uid).set({'totalPosts': _fs().Increment(1)}, merge=True)
    _copy(db, POSTS, ref.id)
    _copy(db, PROFILES, uid)
    return {'id': ref.id}


def _post_ref(db, post_id: str):
    ref = db.collection(POSTS).document(post_id)
    if not ref.get().exists:
        raise ApiError('not-found', 'Post not found.')
    return ref


def _toggle(db, target_ref, like_ref, count_fields) -> bool:
    def run(tx):
        like = like_ref.get(transaction=tx)
        target = target_ref.get(transaction=tx)
        if not target.exists:
            raise ApiError('not-found', 'Not found.')
        data = target.to_dict() or {}
        count = int(next((data[f] for f in count_fields if isinstance(data.get(f), (int, float))), 0))
        if like.exists:
            tx.delete(like_ref)
            nxt, on = max(0, count - 1), False
        else:
            tx.set(like_ref, {'createdAt': _fs().SERVER_TIMESTAMP})
            nxt, on = count + 1, True
        tx.update(target_ref, {f: nxt for f in count_fields})
        return on

    return firebase.run_transaction(db, run)


def toggle_like(db, uid: str, post_id: str) -> dict:
    _member(db, uid)
    ref = _post_ref(db, post_id)
    on = _toggle(db, ref, ref.collection('likes').document(uid), ('likeCount', 'likesCount'))
    _copy(db, POSTS, post_id)
    return {'liked': on}


def toggle_save(db, uid: str, post_id: str) -> dict:
    _member(db, uid)
    ref = _post_ref(db, post_id).collection('saves').document(uid)
    if ref.get().exists:
        ref.delete()
        saved = False
    else:
        ref.set({'createdAt': _fs().SERVER_TIMESTAMP})
        saved = True
    _copy(db, POSTS, post_id)
    return {'saved': saved}


# ─── comments ────────────────────────────────────────────────────────────────
def add_comment(db, uid: str, post_id: str, body: dict) -> dict:
    profile = _member(db, uid)
    post = _post_ref(db, post_id)
    text = _short(body.get('text'), 2000)
    if not text:
        raise ApiError('invalid-argument', 'Write a comment.')
    parent = _short(body.get('parentCommentId'), 128) or None
    ref = post.collection('comments').document()
    ref.set({'authorId': uid, 'authorName': _short(body.get('authorName') or profile.get('displayName'), 60),
             'authorPhotoUrl': profile.get('photoUrl'), 'text': text, 'parentCommentId': parent, 'likeCount': 0,
             'createdAt': _now(), 'updatedAt': _fs().SERVER_TIMESTAMP, 'isDeleted': False})
    post.update({'commentCount': _fs().Increment(1), 'commentsCount': _fs().Increment(1)})
    db.collection(PROFILES).document(uid).set({'totalComments': _fs().Increment(1)}, merge=True)
    _copy(db, POSTS, post_id)
    _copy(db, PROFILES, uid)
    return {'id': ref.id}


def _own_comment(db, uid: str, post_id: str, comment_id: str):
    ref = db.collection(POSTS).document(post_id).collection('comments').document(comment_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('authorId') != uid:
        raise ApiError('not-found', 'Comment not found.')
    return ref, snap.to_dict() or {}


def update_comment(db, uid: str, post_id: str, comment_id: str, body: dict) -> dict:
    ref, data = _own_comment(db, uid, post_id, comment_id)
    text = _short(body.get('text'), 2000)
    if not text or data.get('isDeleted') is True:
        raise ApiError('invalid-argument', 'Write a comment.')
    ref.update({'text': text, 'updatedAt': _fs().SERVER_TIMESTAMP})
    _copy(db, POSTS, post_id)
    return {'updated': True}


def delete_comment(db, uid: str, post_id: str, comment_id: str) -> dict:
    ref, data = _own_comment(db, uid, post_id, comment_id)
    if data.get('isDeleted') is True:
        return {'deleted': True}
    ref.update({'isDeleted': True, 'text': '[deleted]', 'updatedAt': _fs().SERVER_TIMESTAMP})
    db.collection(POSTS).document(post_id).update({'commentCount': _fs().Increment(-1),
                                                   'commentsCount': _fs().Increment(-1)})
    _copy(db, POSTS, post_id)
    return {'deleted': True}


def toggle_comment_like(db, uid: str, post_id: str, comment_id: str) -> dict:
    _member(db, uid)
    comment = db.collection(POSTS).document(post_id).collection('comments').document(comment_id)
    on = _toggle(db, comment, comment.collection('likes').document(uid), ('likeCount',))
    _copy(db, POSTS, post_id)
    return {'liked': on}


# ─── reports ─────────────────────────────────────────────────────────────────
def report(db, uid: str, body: dict) -> dict:
    _member(db, uid)
    target_type = _short(body.get('targetType'), 16)
    target_id = _short(body.get('targetId'), 200)
    reason = _short(body.get('reason'), 60)
    if target_type not in ('post', 'comment', 'user') or not target_id or not reason:
        raise ApiError('invalid-argument', 'Choose what to report and why.')
    report_id = f'{target_type}_{target_id}_{uid}'.replace('/', '_')[:300]
    ref = db.collection(REPORTS).document(report_id)
    first_time = not ref.get().exists
    ref.set({'targetType': target_type, 'targetId': target_id, 'reporterId': uid, 'reason': reason,
             'details': _short(body.get('details'), 1000) or None, 'status': 'pending',
             'createdAt': _fs().SERVER_TIMESTAMP}, merge=True)
    _copy(db, REPORTS, report_id)
    if target_type == 'post' and first_time:
        post = db.collection(POSTS).document(target_id)
        reporters = {(s.to_dict() or {}).get('reporterId') for s in db.collection(REPORTS)
                     .where('targetType', '==', 'post').where('targetId', '==', target_id).stream()}

        def run(tx):
            snap = post.get(transaction=tx)
            if not snap.exists:
                return
            data = snap.to_dict() or {}
            updates = {'reportsCount': int(data.get('reportsCount') or 0) + 1, 'updatedAt': _fs().SERVER_TIMESTAMP}
            if len(reporters) >= HIDE_AFTER_REPORTERS:
                updates.update({'status': 'hidden', 'moderationStatus': 'flagged'})
            tx.update(post, updates)

        firebase.run_transaction(db, run)
        _copy(db, POSTS, target_id)
    return {'reported': True}
