"""Notification inbox writes (port of notification_store.dart, the Hive replay,
the Lost Mode acknowledgement and the call-duration patch).

Two kinds of write, as in the app:
- to someone else's inbox (a scanner alerting an owner): checked and
  rate-limited here; the rules let any signed-in user create any
  notification for anyone;
- to your own inbox: the app still picks the de-duplicated document id
  (`n_<uid>_<hash>_<bucket>`) and decides which copy of a call notification to
  keep, so that logic is unchanged; the server only accepts ids of your own
  inbox and keeps a row read once it was read.
Firestore stays the record the app listens to (badge, banners); every write
is copied to PostgreSQL at once.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from api import ratelimit
from api.errors import ApiError

logger = logging.getLogger(__name__)

NOTIFICATIONS = 'notifications'
ID_RE = re.compile(r'^[A-Za-z0-9_-]{6,200}$')
MAX_TITLE, MAX_BODY, MAX_TYPE = 200, 2000, 48
MAX_DATA_KEYS, MAX_DATA_VALUE = 60, 2000
SEND_PER_SENDER_HOUR = 120
SEND_PER_PAIR_HOUR = 30
MAX_IDS = 500


def _fs():
    from firebase_admin import firestore

    return firestore


def _copy(db, doc_id: str) -> None:
    try:
        from . import sync

        sync.import_doc(db, NOTIFICATIONS, doc_id)
    except Exception:
        logger.exception('notifications: copy of %s failed (worker will retry)', doc_id)


def _clean_data(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_DATA_KEYS:
        raise ApiError('invalid-argument', 'Invalid notification data.')
    out = {}
    for key, val in value.items():
        if isinstance(val, (dict, list)):
            val = str(val)
        if isinstance(val, str):
            val = val[:MAX_DATA_VALUE]
        out[str(key)[:64]] = val
    return out


def _created(body: dict):
    ms = body.get('createdAtMs')
    if isinstance(ms, int) and not isinstance(ms, bool) and ms > 0:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return datetime.now(timezone.utc)


def _row(user_id: str, body: dict) -> dict:
    title = str(body.get('title') or '').strip()[:MAX_TITLE]
    text = str(body.get('body') or '').strip()[:MAX_BODY]
    kind = str(body.get('type') or 'general').strip()[:MAX_TYPE]
    if not title and not text:
        raise ApiError('invalid-argument', 'A notification needs a title or a message.')
    return {'userId': user_id, 'title': title, 'body': text, 'type': kind,
            'data': _clean_data(body.get('data')), 'seen': body.get('seen') is True, 'createdAt': _created(body)}


# ─── to someone else ─────────────────────────────────────────────────────────
def send(db, sender: str, body: dict) -> dict:
    recipient = str(body.get('userId') or '').strip()
    if not recipient or len(recipient) > 128:
        raise ApiError('invalid-argument', 'Missing recipient.')
    if not db.collection('users').document(recipient).get().exists:
        raise ApiError('not-found', 'Recipient not found.')
    ratelimit.hit(f'notify-send:{sender}', limit=SEND_PER_SENDER_HOUR, window_seconds=3600)
    ratelimit.hit(f'notify-pair:{sender}:{recipient}', limit=SEND_PER_PAIR_HOUR, window_seconds=3600)
    row = _row(recipient, {**body, 'seen': False})
    row['senderId'] = sender
    _, ref = db.collection(NOTIFICATIONS).add(row)
    _copy(db, ref.id)
    return {'id': ref.id}


# ─── own inbox ───────────────────────────────────────────────────────────────
def _own_ref(db, uid: str, notification_id: str, *, must_exist: bool = True):
    if not ID_RE.match(notification_id or ''):
        raise ApiError('invalid-argument', 'Invalid notification id.')
    ref = db.collection(NOTIFICATIONS).document(notification_id)
    snap = ref.get()
    if snap.exists and (snap.to_dict() or {}).get('userId') != uid:
        raise ApiError('not-found', 'Notification not found.')
    if must_exist and not snap.exists:
        raise ApiError('not-found', 'Notification not found.')
    return ref, ((snap.to_dict() or {}) if snap.exists else None)


def save_own(db, uid: str, notification_id: str, body: dict) -> dict:
    """A push received by this user, stored under the app's de-duplicated id.
    A row once read stays read when the same push arrives again."""
    if not notification_id.startswith(f'n_{uid}_'):
        raise ApiError('invalid-argument', 'Not an id of your inbox.')
    ref, existing = _own_ref(db, uid, notification_id, must_exist=False)
    row = _row(uid, body)
    if existing and existing.get('seen') is True:
        row['seen'] = True
    ref.set(row, merge=True)
    _copy(db, notification_id)
    return {'id': notification_id}


def add_own(db, uid: str, body: dict) -> dict:
    """The Hive replay of a push saved while offline (new id)."""
    _, ref = db.collection(NOTIFICATIONS).add(_row(uid, body))
    _copy(db, ref.id)
    return {'id': ref.id}


def update_own(db, uid: str, notification_id: str, body: dict) -> dict:
    ref, _ = _own_ref(db, uid, notification_id)
    patch: dict = {}
    if isinstance(body.get('seen'), bool):
        patch['seen'] = body['seen']
    if body.get('acknowledged') is True:
        patch.update({'acknowledged': True, 'acknowledgedAt': _fs().SERVER_TIMESTAMP, 'seen': True})
    if 'data' in body:
        patch['data'] = _clean_data(body.get('data'))
    if not patch:
        raise ApiError('invalid-argument', 'Nothing to change.')
    ref.set(patch, merge=True)
    _copy(db, notification_id)
    return {'id': notification_id}


def _own_ids(ids) -> list[str]:
    if not isinstance(ids, list) or len(ids) > MAX_IDS:
        raise ApiError('invalid-argument', f'Send up to {MAX_IDS} ids.')
    return list(dict.fromkeys(str(i) for i in ids if ID_RE.match(str(i or ''))))


def mark_seen(db, uid: str, ids) -> dict:
    """The app chooses the rows (it keeps unacknowledged Lost Mode alerts
    unread); only this user's rows are changed."""
    changed = 0
    for notification_id in _own_ids(ids):
        ref = db.collection(NOTIFICATIONS).document(notification_id)
        snap = ref.get()
        data = (snap.to_dict() or {}) if snap.exists else {}
        if data.get('userId') == uid and data.get('seen') is not True:
            ref.update({'seen': True})
            _copy(db, notification_id)
            changed += 1
    return {'seen': changed}


def delete_own(db, uid: str, notification_id: str) -> dict:
    ref, _ = _own_ref(db, uid, notification_id)
    ref.delete()
    _copy(db, notification_id)
    return {'deleted': 1}


def delete_many(db, uid: str, ids) -> dict:
    deleted = 0
    for notification_id in _own_ids(ids):
        ref = db.collection(NOTIFICATIONS).document(notification_id)
        snap = ref.get()
        if snap.exists and (snap.to_dict() or {}).get('userId') == uid:
            ref.delete()
            _copy(db, notification_id)
            deleted += 1
    return {'deleted': deleted}


def delete_all(db, uid: str) -> dict:
    """Every row of this user's inbox, including duplicates hidden from the list."""
    deleted = 0
    for snap in db.collection(NOTIFICATIONS).where('userId', '==', uid).stream():
        snap.reference.delete()
        _copy(db, snap.id)
        deleted += 1
    return {'deleted': deleted}
