"""Account deletion — port of settings_page.dart `_deleteAllUserData`, done on
the server in one call instead of one write at a time from the phone.

Deletes exactly what the app deleted: the user's vehicles and their
documents, vehicle documents with the user's id, chats the user is in (with
messages), notifications, orders, parking spots, blocks they made, call logs,
daily usage, the users/{uid} subcollections and the profile; QR codes are
unassigned (they are inventory), then the Firebase sign-in is deleted.

Allowed only right after the user proved who they are again (the app asks for
the password / OTP / Google / Apple first): the ID token must be from a
sign-in in the last 5 minutes.
"""

from __future__ import annotations

import logging
import time

from api.errors import ApiError

logger = logging.getLogger(__name__)

RECENT_SIGN_IN_SECONDS = 5 * 60
USER_SUBCOLLECTIONS = ('vehicles', 'profileSettings', 'user-settings')


def _fs():
    from firebase_admin import firestore

    return firestore


def require_recent_sign_in(claims: dict, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    try:
        auth_time = float(claims.get('auth_time') or 0)
    except (TypeError, ValueError):
        auth_time = 0
    if not auth_time or now - auth_time > RECENT_SIGN_IN_SECONDS:
        raise ApiError('permission-denied', 'Please confirm it is you again, then delete the account.',
                       extra={'reason': 'recent-sign-in-required'})


def _delete_docs(db, collection: str, field: str, value) -> int:
    q = db.collection(collection).where(field, '==', value)
    n = 0
    for snap in q.stream():
        db.collection(collection).document(snap.id).delete()
        n += 1
    return n


def _filter(field, op, value):
    from google.cloud.firestore_v1.base_query import FieldFilter

    return FieldFilter(field, op, value)


def delete_account(db, uid: str, *, claims: dict, auth=None) -> dict:
    require_recent_sign_in(claims)
    counts = {}

    vehicles = list(db.collection('vehicles').where('ownerId', '==', uid).stream())
    for v in vehicles:
        _delete_docs(db, 'vehicleDocuments', 'vehicleId', v.id)
        db.collection('vehicles').document(v.id).delete()
    counts['vehicles'] = len(vehicles)
    counts['vehicleDocuments'] = _delete_docs(db, 'vehicleDocuments', 'userId', uid)

    chats = 0
    for chat in db.collection('chats').where(filter=_filter('userIds', 'array_contains', uid)).stream():
        ref = db.collection('chats').document(chat.id)
        for msg in ref.collection('messages').stream():
            ref.collection('messages').document(msg.id).delete()
        ref.delete()
        chats += 1
    counts['chats'] = chats

    for collection, field in (('notifications', 'userId'), ('orders', 'userId'), ('parking_spots', 'userId'),
                              ('blocked_users', 'blockerId')):
        counts[collection] = _delete_docs(db, collection, field, uid)

    unassigned = 0
    qr_docs = {s.id: s for s in db.collection('qrcodes').where('userID', '==', uid).stream()}
    qr_docs.update({s.id: s for s in db.collection('qrcodes').where('createdBy', '==', uid).stream()})
    for qr_id, snap in qr_docs.items():
        data = snap.to_dict() or {}
        if data.get('isAssigned') is True and str(data.get('userID') or data.get('userId') or '') == uid:
            db.collection('qrcodes').document(qr_id).update(
                {'isAssigned': False, 'userID': _fs().DELETE_FIELD, 'vehicleID': _fs().DELETE_FIELD})
            unassigned += 1
    counts['qrcodesUnassigned'] = unassigned

    calls = {s.id for s in db.collection('calls').where('callerId', '==', uid).stream()}
    calls |= {s.id for s in db.collection('calls').where('receiverId', '==', uid).stream()}
    for call_id in calls:
        db.collection('calls').document(call_id).delete()
    counts['calls'] = len(calls)
    db.collection('daily_usage').document(uid).delete()

    user_ref = db.collection('users').document(uid)
    for sub in USER_SUBCOLLECTIONS:
        for snap in user_ref.collection(sub).stream():
            user_ref.collection(sub).document(snap.id).delete()
    user_ref.delete()

    try:
        from accounts import sync

        sync.import_user(db, uid)          # marks the PostgreSQL copy gone
    except Exception:
        logger.exception('account deletion: copy update for %s failed (worker will catch up)', uid)

    if auth is None:
        from api import firebase

        auth = firebase.auth_module()
    try:
        auth.delete_user(uid)
    except Exception as exc:
        if type(exc).__name__ != 'UserNotFoundError':
            logger.exception('account deletion: Firebase sign-in for %s not deleted', uid)
            raise ApiError('internal', 'Your data was deleted, but the sign-in could not be removed. '
                                       'Please contact support.')
    logger.info('account %s deleted: %s', uid, counts)
    return {'deleted': True, 'counts': counts}
