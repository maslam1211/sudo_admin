"""Call history writes (port of call_repository.dart and voice_call_history_service.dart).

The app keeps calls in a local Hive store and replays them later, keyed by a
call id it makes itself, so the write is an idempotent create-or-update by id.
Same rules as Firestore: only the caller or the receiver may write or delete
a call, and an update never changes who the caller and receiver are. The
notification-inbox patches stay in the app until the notifications phase.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from api.errors import ApiError

logger = logging.getLogger(__name__)

CALLS = 'calls'
ID_RE = re.compile(r'^[A-Za-z0-9_-]{6,128}$')
TEXT = {'channelName': 128, 'callType': 16, 'callStatus': 24, 'callLane': 32, 'vehicleId': 128,
        'registrationNumber': 32, 'destinationTenDigits': 10, 'headline': 200, 'detail': 500}
MAX_DELETE = 500


def _fs():
    from firebase_admin import firestore

    return firestore


def _copy(db, call_id: str) -> None:
    try:
        from . import sync

        sync.import_doc(db, CALLS, call_id)
    except Exception:
        logger.exception('calls: copy of %s to PostgreSQL failed (worker will retry)', call_id)


def upsert(db, uid: str, call_id: str, body: dict) -> dict:
    if not ID_RE.match(call_id or ''):
        raise ApiError('invalid-argument', 'Invalid call id.')
    ref = db.collection(CALLS).document(call_id)
    snap = ref.get()
    current = (snap.to_dict() or {}) if snap.exists else {}
    patch: dict = {}
    for key, n in TEXT.items():
        if body.get(key) is not None:
            patch[key] = str(body[key]).strip()[:n]
    if body.get('duration') is not None:
        try:
            patch['duration'] = max(0, int(body['duration']))
        except (TypeError, ValueError):
            raise ApiError('invalid-argument', 'Invalid duration.')
    for key in ('isSeen', 'routed'):
        if isinstance(body.get(key), bool):
            patch[key] = body[key]
    patch['updatedAt'] = _fs().SERVER_TIMESTAMP

    if snap.exists:
        if uid not in (current.get('callerId'), current.get('receiverId')):
            raise ApiError('not-found', 'Call not found.')
        for key in ('callerId', 'receiverId'):
            if body.get(key) is not None and str(body[key]) != str(current.get(key) or ''):
                raise ApiError('invalid-argument', 'The caller and receiver of a call cannot change.')
    else:
        caller, receiver = str(body.get('callerId') or '').strip(), str(body.get('receiverId') or '').strip()
        if not caller or not receiver or uid not in (caller, receiver):
            raise ApiError('invalid-argument', 'A call needs a caller and a receiver, one of them you.')
        patch.update({'callerId': caller[:128], 'receiverId': receiver[:128]})
        patch.setdefault('callType', 'audio')
        patch.setdefault('callStatus', 'calling')
        patch.setdefault('duration', 0)
        patch.setdefault('isSeen', False)
        started = body.get('timestampMs')
        patch['timestamp'] = (datetime.fromtimestamp(int(started) / 1000, tz=timezone.utc)
                              if isinstance(started, int) and started > 0 else _fs().SERVER_TIMESTAMP)
    ref.set(patch, merge=True)
    _copy(db, call_id)
    return {'id': call_id}


def delete_many(db, uid: str, ids) -> dict:
    """History clean-up: deletes the calls this user took part in; others are skipped."""
    if not isinstance(ids, list) or len(ids) > MAX_DELETE:
        raise ApiError('invalid-argument', f'Send up to {MAX_DELETE} call ids.')
    deleted = 0
    for call_id in {str(i) for i in ids if ID_RE.match(str(i or ''))}:
        ref = db.collection(CALLS).document(call_id)
        snap = ref.get()
        if snap.exists and uid in ((snap.to_dict() or {}).get('callerId'), (snap.to_dict() or {}).get('receiverId')):
            ref.delete()
            _copy(db, call_id)
            deleted += 1
    return {'deleted': deleted}
