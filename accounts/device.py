"""The signed-in phone's own state on users/{uid}: which phone holds the
session, its push token, online / last seen, and daily usage counters.

Port of the app's direct writes in login_cubit.dart (_enforceSingleSession),
fcm_token_service.dart, user_presence_service.dart and
daily_limit_service.dart, plus the Cloud Function onUserSessionChanged
(the "signed out on another device" push).

Same Firestore fields as before, so security rules, Cloud Functions, the
admin panel and older app builds keep reading them.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from api.errors import ApiError

from . import sync

logger = logging.getLogger(__name__)

USERS = 'users'
DAILY_USAGE = 'daily_usage'
IST = timezone(timedelta(hours=5, minutes=30))

SESSION_REPLACED_TITLE = 'Signed Out'
SESSION_REPLACED_BODY = ('Your account is already active on another device. For your security, this device was '
                         'signed out automatically. Please log in again to continue.')

# kind -> (count field, reset field, daily limit). Limits match DailyLimitMessages.
USAGE_KINDS = {
    'chat-image': ('dailyChatImageUploadCount', 'chatImageLastReset', 2),
    'chat-notification': ('dailyNotificationCount', 'notificationLastReset', 10),
    'push-notification': ('dailyPushNotificationCount', 'pushNotificationLastReset', 999999),
    'chat-message': ('dailyChatMessageCount', 'chatMessageLastReset', 2),
}


def _fs():
    from firebase_admin import firestore

    return firestore


def _copy(db, uid: str) -> None:
    try:
        sync.import_user(db, uid)
    except Exception:
        logger.exception('accounts: copy of %s failed (worker will retry)', uid)


def _text(value, n: int) -> str:
    return str(value or '').strip()[:n]


def _user(db, uid: str):
    ref = db.collection(USERS).document(uid)
    snap = ref.get()
    return ref, (snap.to_dict() or {}) if snap.exists else None


# ─── session ─────────────────────────────────────────────────────────────────
def _device_info(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in list(raw.items())[:20]:
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[_text(k, 40)] = v if not isinstance(v, str) else v[:200]
    return out


def claim_session(db, uid: str, body: dict) -> dict:
    """This phone becomes the account's active device (single sign-in).
    The phone that held the session before gets the "signed out" push."""
    device_id = _text(body.get('deviceId'), 128)
    nonce = _text(body.get('sessionNonce'), 128)
    if not device_id or not nonce:
        raise ApiError('invalid-argument', 'Missing device.')
    ref, before = _user(db, uid)
    before = before or {}
    ref.set({'activeDeviceId': device_id, 'activeSessionNonce': nonce,
             'activeSessionUpdatedAt': _fs().SERVER_TIMESTAMP,
             'activeDeviceInfo': _device_info(body.get('deviceInfo'))}, merge=True)
    old_device = str(before.get('activeDeviceId') or '')
    old_token = str(before.get('fcmToken') or '').strip()
    replaced = bool(old_device and old_device != device_id and old_token)
    if replaced:
        try:
            from social import push

            push.send_to_token(db, old_token, SESSION_REPLACED_TITLE, SESSION_REPLACED_BODY,
                               {'type': 'session_replaced'})
        except Exception:
            logger.warning('session-replaced push for %s failed', uid, exc_info=True)
    _copy(db, uid)
    return {'ok': True, 'previousDeviceSignedOut': replaced}


# ─── push token ──────────────────────────────────────────────────────────────
def save_fcm_token(db, uid: str, body: dict) -> dict:
    token = _text(body.get('token'), 4096)
    device_id = _text(body.get('deviceId'), 128)
    if not token:
        raise ApiError('invalid-argument', 'Missing token.')
    ref, data = _user(db, uid)
    data = data or {}
    active = str(data.get('activeDeviceId') or '').strip()
    # The old phone must never write its token over the new phone's.
    if active and device_id and active != device_id:
        return {'saved': False, 'reason': 'another-device'}
    if str(data.get('fcmToken') or '') == token and str(data.get('fcmTokenDeviceId') or '') == device_id:
        return {'saved': False, 'reason': 'unchanged'}
    payload = {'fcmToken': token, 'updatedAt': _fs().SERVER_TIMESTAMP}
    if device_id:
        payload['fcmTokenDeviceId'] = device_id
    ref.set(payload, merge=True)
    _copy(db, uid)
    return {'saved': True}


def clear_fcm_token(db, uid: str, body: dict) -> dict:
    """On sign-out: clears the token only when it belongs to this phone."""
    from api import firebase

    device_id = _text(body.get('deviceId'), 128)
    my_token = _text(body.get('token'), 4096)
    ref = db.collection(USERS).document(uid)

    def run(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            return False
        data = snap.to_dict() or {}
        saved, saved_device = str(data.get('fcmToken') or '').strip(), str(data.get('fcmTokenDeviceId') or '').strip()
        if not saved:
            return False
        owned = saved_device == device_id if saved_device else (bool(my_token) and saved == my_token)
        if not owned:
            return False
        tx.update(ref, {'fcmToken': '', 'fcmTokenDeviceId': '', 'updatedAt': _fs().SERVER_TIMESTAMP})
        return True

    cleared = firebase.run_transaction(db, run)
    if cleared:
        _copy(db, uid)
    return {'cleared': bool(cleared)}


# ─── presence ────────────────────────────────────────────────────────────────
def set_presence(db, uid: str, online) -> dict:
    ref, data = _user(db, uid)
    if data is None:
        return {'ok': False}
    update = {'lastSeen': _fs().SERVER_TIMESTAMP}
    if online is not None:
        update['isOnline'] = bool(online)
    ref.update(update)
    return {'ok': True}


# ─── daily usage ─────────────────────────────────────────────────────────────
def _start_of_day(now: datetime) -> datetime:
    local = now.astimezone(IST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _as_dt(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def usage(db, uid: str, kind: str, now: datetime | None = None) -> dict:
    if kind not in USAGE_KINDS:
        raise ApiError('invalid-argument', 'Unknown usage type.')
    field, reset_field, limit = USAGE_KINDS[kind]
    now = now or datetime.now(timezone.utc)
    snap = db.collection(DAILY_USAGE).document(uid).get()
    data = snap.to_dict() or {} if snap.exists else {}
    last = _as_dt(data.get(reset_field))
    used = int(data.get(field) or 0) if last and last >= _start_of_day(now) else 0
    return {'kind': kind, 'used': used, 'limit': limit, 'remaining': max(0, limit - used), 'allowed': used < limit}


def record_usage(db, uid: str, kind: str, now: datetime | None = None) -> dict:
    """Counts one use; refuses past today's limit (the app checked the same before)."""
    from api import firebase

    if kind not in USAGE_KINDS:
        raise ApiError('invalid-argument', 'Unknown usage type.')
    field, reset_field, limit = USAGE_KINDS[kind]
    now = now or datetime.now(timezone.utc)
    day = _start_of_day(now)
    ref = db.collection(DAILY_USAGE).document(uid)

    def run(tx):
        snap = ref.get(transaction=tx)
        data = snap.to_dict() or {} if snap.exists else {}
        last = _as_dt(data.get(reset_field))
        count = int(data.get(field) or 0) if last and last >= day else 0
        if count >= limit:
            return None
        tx.set(ref, {'userId': uid, field: count + 1, reset_field: day, 'lastUpdated': now}, merge=True)
        return count + 1

    count = firebase.run_transaction(db, run)
    if count is None:
        raise ApiError('resource-exhausted', "You've reached today's limit. Try again tomorrow.")
    return {'kind': kind, 'used': count, 'limit': limit, 'remaining': max(0, limit - count),
            'allowed': count < limit}
