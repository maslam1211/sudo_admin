"""Chat writes (port of chat_store.dart and the `upsertChatMessageFromPush` Cloud Function).

Same documents as before (chats/{id} with userIds, pairKey, unreadCount, and
chats/{id}/messages/{id} with sender, receiver, text, timestamp), so the
app's live listeners keep working. Checks added on the server:
- a message's sender and receiver must be the chat's two participants (the
  Cloud Function let a participant store a message under any sender);
- a user who has been blocked by the other person cannot message them;
- a chat for a pair that already has one returns the existing chat.
Every write is copied to PostgreSQL at once.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from api import ratelimit
from api.errors import ApiError

logger = logging.getLogger(__name__)

CHATS = 'chats'
ID_RE = re.compile(r'^[A-Za-z0-9_-]{6,128}$')
MAX_TEXT = 4000
MESSAGES_PER_UID_MINUTE = 60


def _fs():
    from firebase_admin import firestore

    return firestore


def _now():
    return datetime.now(timezone.utc)


def _copy(db, chat_id: str) -> None:
    try:
        from . import sync

        sync.import_doc(db, CHATS, chat_id)
    except Exception:
        logger.exception('chat: copy of %s failed (worker will retry)', chat_id)


def pair_key(a: str, b: str) -> str:
    return '_'.join(sorted([a, b]))


def _meta(db, uid: str) -> dict:
    snap = db.collection('users').document(uid).get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    return {'id': uid, 'name': str(data.get('fullName') or ''), 'avatarUrl': data.get('profilePicture') or None}


def _blocked(db, blocker: str, blocked: str) -> bool:
    return bool(list(db.collection('blocked_users').where('blockerId', '==', blocker)
                     .where('blockedUserId', '==', blocked).limit(1).stream()))


def _chat(db, uid: str, chat_id: str):
    ref = db.collection(CHATS).document(chat_id)
    snap = ref.get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    if uid not in (data.get('userIds') or []):
        raise ApiError('not-found', 'Chat not found.')
    return ref, data


def _other(data: dict, uid: str) -> str:
    others = [u for u in (data.get('userIds') or []) if u != uid]
    return others[0] if others else ''


def open_chat(db, uid: str, other: str) -> dict:
    other = (other or '').strip()
    if not other or other == uid:
        raise ApiError('invalid-argument', 'Choose who to chat with.')
    if not db.collection('users').document(other).get().exists:
        raise ApiError('not-found', 'User not found.')
    key = pair_key(uid, other)
    for snap in db.collection(CHATS).where('pairKey', '==', key).limit(5).stream():
        if uid in ((snap.to_dict() or {}).get('userIds') or []):
            return {'chatId': snap.id, 'created': False}
    ref = db.collection(CHATS).document()
    ref.set({'userIds': [uid, other], 'participants': [_meta(db, uid), _meta(db, other)], 'lastMessage': '',
             'lastMessageSender': uid, 'lastUpdated': _now(), 'unreadCount': {uid: 0, other: 0}, 'pairKey': key})
    _copy(db, ref.id)
    return {'chatId': ref.id, 'created': True}


def _store_message(db, chat_ref, *, sender: str, receiver: str, text: str, image_url, message_id: str,
                   delivery_id: str = '', created=None) -> tuple[bool, str]:
    """Writes the message (id = the app's own id when given) and updates the
    chat's last message and the receiver's unread count. (False, id) if it existed."""
    messages = chat_ref.collection('messages')
    ref = messages.document(message_id) if message_id else messages.document()
    if message_id and ref.get().exists:
        return False, ref.id
    doc = {'sender': sender, 'receiver': receiver, 'text': text, 'timestamp': created or _now()}
    if image_url:
        if not str(image_url).startswith('https://'):
            raise ApiError('invalid-argument', 'Image links must start with https://')
        doc['imageUrl'] = str(image_url)[:1000]
    if message_id:
        doc['clientMessageId'] = message_id
    if delivery_id:
        doc['delivery_id'] = delivery_id[:128]
    ref.set(doc)
    chat_ref.update({
        'lastMessage': (text if text else 'Photo') if image_url else text,
        'lastMessageSender': sender,
        'lastUpdated': _fs().SERVER_TIMESTAMP,
        f'unreadCount.{receiver}': _fs().Increment(1),
    })
    return True, ref.id


def send(db, uid: str, chat_id: str, body: dict) -> dict:
    ref, data = _chat(db, uid, chat_id)
    receiver = _other(data, uid)
    text = str(body.get('text') or '')[:MAX_TEXT]
    if not text.strip() and not body.get('imageUrl'):
        raise ApiError('invalid-argument', 'Type a message.')
    message_id = str(body.get('clientMessageId') or '').strip()
    if message_id and not ID_RE.match(message_id):
        raise ApiError('invalid-argument', 'Invalid message id.')
    if receiver and _blocked(db, receiver, uid):
        raise ApiError('permission-denied', "You can't message this user.")
    ratelimit.hit(f'chat-send:{uid}', limit=MESSAGES_PER_UID_MINUTE, window_seconds=60,
                  message='You are sending messages too fast. Please wait a moment.')
    created, stored_id = _store_message(db, ref, sender=uid, receiver=receiver, text=text,
                                        image_url=body.get('imageUrl'), message_id=message_id)
    _copy(db, chat_id)
    return {'messageId': stored_id, 'created': created}


def store_from_push(db, uid: str, chat_id: str, body: dict) -> dict:
    """The receiver saves a message that arrived by push but is missing (Hive replay)."""
    ref, data = _chat(db, uid, chat_id)
    message_id = str(body.get('messageId') or '').strip()
    sender = str(body.get('senderId') or '').strip()
    receiver = str(body.get('receiverId') or uid).strip()
    participants = set(data.get('userIds') or [])
    if not ID_RE.match(message_id):
        raise ApiError('invalid-argument', 'Invalid message id.')
    if sender not in participants or receiver not in participants or sender == receiver:
        raise ApiError('permission-denied', 'Not a chat participant.')
    ms = body.get('createdAtMs')
    created = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc) if isinstance(ms, int) and ms > 0 else None
    stored, _ = _store_message(db, ref, sender=sender, receiver=receiver,
                            text=str(body.get('text') or '')[:MAX_TEXT], image_url=body.get('imageUrl'),
                            message_id=message_id, delivery_id=str(body.get('deliveryId') or message_id),
                            created=created)
    _copy(db, chat_id)
    return {'messageId': message_id, 'created': stored}


def mark_read(db, uid: str, chat_id: str) -> dict:
    ref, _ = _chat(db, uid, chat_id)
    ref.update({f'unreadCount.{uid}': 0})
    _copy(db, chat_id)
    return {'read': True}


def delete(db, uid: str, chat_id: str) -> dict:
    ref, _ = _chat(db, uid, chat_id)
    for snap in ref.collection('messages').stream():
        snap.reference.delete()
    ref.delete()
    _copy(db, chat_id)
    return {'deleted': True}
