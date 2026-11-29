"""Pushes the app asks the server to send — port of the Cloud Functions
sendPushToUser / sendPushToToken (functions/index.js + push_policy.js).

Who may push to whom (push_policy.js): yourself; someone you share a chat
with; the owner of a vehicle or multipurpose tag (scanner alerts) — and only
when that person hasn't blocked you. Pushes to others are capped per sender
(30 per 10 minutes, 200 per day) in Firestore push_rate_limits/{uid}, the
same counters the Cloud Function uses, so old and new app builds share one
limit.

Message format, inbox row, badge, sound/channel, Lost Mode data-only alarm,
urgent-issue channel and the QR voice-call spam filter are the same as the
Cloud Function, because the app's notification handling depends on them.

Change from the Cloud Function: a chat message carried by a push is saved
only when its sender is the caller and both people are in that chat (the
function wrote whatever chat/sender ids the app sent).
"""

from __future__ import annotations

import json
import logging
import random
import string
import time

from api.errors import ApiError

logger = logging.getLogger(__name__)

LIMITS = {'per_ten_minutes': 30, 'per_day': 200, 'title_max': 120, 'body_max': 1000}

CHANNEL = 'sudo_notifications'
CHANNEL_VEHICLE_ISSUE = 'sudo_vehicle_issue_alert'
SOUND_ANDROID = 'sudotag_notify'
SOUND_IOS = 'default'

NOTIFICATIONS = 'notifications'


class PushRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _fs():
    from firebase_admin import firestore

    return firestore


# ─── small helpers (index.js) ────────────────────────────────────────────────
def is_truthy(value) -> bool:
    if value is True:
        return True
    if value is False or value is None:
        return False
    return str(value).strip().lower() in ('true', '1', 'yes')


def normalize_type(value) -> str:
    t = str(value or 'system').strip().lower()
    if (t in ('incoming_call', 'voice_call_attempt', 'voice_call_outgoing', 'voice_call', 'call')
            or ('call' in t and 'voice' in t)):
        return 'voice_call_outgoing' if 'outgoing' in t else 'incoming_call'
    return t or 'system'


def pick(data, keys) -> str:
    if not isinstance(data, dict):
        return ''
    for key in keys:
        v = data.get(key)
        if v is not None and str(v).strip() != '':
            return str(v).strip()
    return ''


def infer_type(data, raw_type) -> str:
    explicit = str(raw_type or '').strip().lower()
    if explicit and explicit != 'system':
        return explicit
    if not isinstance(data, dict):
        return 'system'
    if data.get('chat_id') or data.get('sender_id'):
        return 'chat_message'
    call_type = str(data.get('call_type') or '').strip().lower()
    if call_type or any(data.get(k) for k in ('caller_id', 'callerId', 'call_id', 'channel_id', 'channelId')):
        return 'incoming_call'
    if data.get('qrCodeId') or data.get('qr_code_id') or data.get('qr_id'):
        return 'qr_scan'
    plate = pick(data, ['registration_number', 'registrationNumber', 'vehicle_number'])
    channel = str(data.get('channel') or data.get('via') or '').lower()
    if channel == 'sms' or 'sms' in explicit:
        return 'sms_message'
    if plate or data.get('vehicle_id') or data.get('vehicleId'):
        if 'park' in explicit:
            return 'parking'
        if 'remind' in explicit or data.get('document_type'):
            return 'document_reminder'
        if 'add' in explicit:
            return 'vehicle_added'
        return 'vehicle_alert'
    return 'system'


def _generic_title(title) -> bool:
    if not title or not str(title).strip():
        return True
    return str(title).strip().lower() in (
        'notification', 'new notification', 'alert', 'sudo tag', 'sudotag', 'message', 'new message')


def enrich(title, body, data) -> tuple[str, str, dict]:
    d = dict(data) if isinstance(data, dict) else {}
    kind = normalize_type(infer_type(d, d.get('type') or d.get('notificationType')))
    d['type'] = kind
    plate = pick(d, ['registration_number', 'registrationNumber', 'vehicle_number', 'plate'])
    tag = plate or pick(d, ['vehicle_name', 'vehicleName', 'brand', 'make'])
    out_title, out_body = str(title or ''), str(body or '')
    reason = {
        'vehicle_alert': 'Vehicle Owner Contact Request', 'car_alert': 'Vehicle Owner Contact Request',
        'vehicle_added': 'Vehicle Registered', 'document_reminder': 'Document Reminder',
        'parking': 'Parking Alert', 'qr_scan': 'Scan Notification', 'sms_message': 'SMS Delivery Update',
        'chat_message': 'In-App Message', 'incoming_call': 'Call Reminder',
        'voice_call_attempt': 'Call Reminder', 'emergency': 'Emergency Alert',
        'session_expired': 'Session Expired', 'force_logout': 'Session Expired',
        'session_replaced': 'Session Expired', 'order_update': 'Order Update',
        'system': f'SudoTag · {tag}' if tag else 'App Update',
    }
    if _generic_title(out_title):
        out_title = reason.get(kind, reason['system'])
        if tag and kind != 'system' and tag not in out_title:
            out_title = f'{out_title} · {tag}'
    if not out_body.strip():
        if kind == 'vehicle_alert':
            out_body = f'Open the app to see the alert for {tag}.' if tag else 'Open the app to read this vehicle alert.'
        elif kind == 'qr_scan':
            out_body = 'Someone scanned your SudoTag QR code.'
        elif kind == 'sms_message':
            out_body = f'An SMS was sent about {tag}.' if tag else 'An SMS was sent through your SudoTag.'
        elif kind == 'document_reminder':
            out_body = 'Check vehicle document dates.'
        else:
            out_body = 'Tap to view in SudoTag.'
    return out_title, out_body, d


def is_voice_call_spam(title, body) -> bool:
    """Gateway register spam: never stored or pushed (the app sends the owner alert)."""
    b = str(body or '').lower()
    if not b:
        return False
    if 'placing a voice call' in b:
        return True
    if 'scanned your sudotag' in b and ('voice call' in b or 'placing a voice' in b):
        return True
    if 'scanned' in b and 'sudotag' in b and 'registered mobil' in b:
        return True
    t = str(title or '').lower()
    return 'trying to call' in t and 'scanned' in b and 'placing' in b


_LOST_MODE_CONTEXT = ('scan_id', 'scanId', 'mapsUrl', 'maps_url', 'google_maps_url', 'placeLabel', 'place_label',
                      'approxLocation', 'approx_location', 'sighting_time', 'sightingTime', 'scannedAt', 'scanned_at')


def is_lost_mode(d: dict) -> bool:
    kind = str(d.get('type') or d.get('notificationType') or '').strip().lower()
    if kind == 'lost_mode_enabled' or is_truthy(d.get('lostModeEnabled')) or is_truthy(d.get('lost_mode_enabled')):
        return False
    if kind in ('lost_mode_sighting', 'lost_mode'):
        return True
    if is_truthy(d.get('lostModeSighting')) or is_truthy(d.get('lost_mode_sighting')):
        return True
    if not (is_truthy(d.get('lost_mode')) or is_truthy(d.get('lostMode'))):
        return False
    return any(d.get(k) is not None and str(d.get(k)).strip() for k in _LOST_MODE_CONTEXT)


def is_urgent(d: dict) -> bool:
    if is_lost_mode(d):
        return True
    if str(d.get('type') or '').strip().lower() in ('vehicle_alert', 'qr_scan', 'emergency', 'car_alert'):
        return True
    return is_truthy(d.get('urgent'))


def _delivery_id() -> str:
    return f"{int(time.time() * 1000)}_{''.join(random.choices(string.ascii_lowercase + string.digits, k=8))}"


# ─── policy (push_policy.js) ─────────────────────────────────────────────────
def _has_any(query) -> bool:
    return bool(list(query.limit(1).stream()))


def assert_may_push(db, sender: str, recipient: str) -> str:
    sender, recipient = str(sender or '').strip(), str(recipient or '').strip()
    if not sender:
        raise PushRefused('unauthenticated', 'Please sign in to continue.')
    if not recipient:
        raise PushRefused('invalid-argument', 'Missing recipient.')
    if sender == recipient:
        return 'self'
    if _has_any(db.collection('blocked_users').where('blockerId', '==', recipient)
                .where('blockedUserId', '==', sender)):
        raise PushRefused('permission-denied', "You can't message this user.")
    pair = '_'.join(sorted([sender, recipient]))
    if _has_any(db.collection('chats').where('pairKey', '==', pair)):
        return 'chat'
    if _has_any(db.collection('vehicles').where('ownerId', '==', recipient)):
        return 'vehicle_owner'
    if _has_any(db.collection('multipurpose_qrs').where('userID', '==', recipient)):
        return 'tag_owner'
    raise PushRefused('permission-denied', "You can't send notifications to this user.")


def next_quota(state: dict, now_ms: int) -> dict:
    """push_rate_limits/{uid} after one more push. Raises PushRefused when over."""
    ten_start = int(state.get('tenStartMs') or 0)
    day_start = int(state.get('dayStartMs') or 0)
    ten = 0 if now_ms - ten_start >= 10 * 60 * 1000 else int(state.get('tenCount') or 0)
    day = 0 if now_ms - day_start >= 24 * 60 * 60 * 1000 else int(state.get('dayCount') or 0)
    if ten >= LIMITS['per_ten_minutes'] or day >= LIMITS['per_day']:
        raise PushRefused('resource-exhausted', 'You have sent a lot of notifications. Please try again later.')
    ten, day = ten + 1, day + 1
    return {'tenCount': ten, 'tenStartMs': now_ms if ten == 1 else ten_start,
            'dayCount': day, 'dayStartMs': now_ms if day == 1 else day_start}


def consume_quota(db, sender: str, now_ms: int | None = None) -> None:
    from api import firebase

    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    ref = db.collection('push_rate_limits').document(str(sender))

    def run(tx):
        snap = ref.get(transaction=tx)
        tx.set(ref, next_quota(snap.to_dict() if snap.exists else {}, now_ms))

    firebase.run_transaction(db, run)


def clamp_text(title, body) -> None:
    if len(str(title or '')) > LIMITS['title_max'] or len(str(body or '')) > LIMITS['body_max']:
        raise PushRefused('invalid-argument', 'This notification is too long.')


def token_owner(db, token) -> str:
    """The single user who owns [token], or '' (unknown, or shared by several users)."""
    t = str(token or '').strip()
    if not t:
        return ''
    docs = list(db.collection('users').where('fcmToken', '==', t).limit(2).stream())
    return docs[0].id if len(docs) == 1 else ''


def _refusal(sender: str, recipient: str, title, body, db) -> dict | None:
    try:
        clamp_text(title, body)
        if assert_may_push(db, sender, recipient) != 'self':
            consume_quota(db, sender)
        return None
    except PushRefused as exc:
        logger.warning('push refused sender=%s recipient=%s reason=%s', sender, recipient, exc.code)
        return {'success': False, 'error': 'RATE_LIMITED' if exc.code == 'resource-exhausted' else 'NOT_ALLOWED',
                'message': exc.message}


# ─── inbox, chat, badge ──────────────────────────────────────────────────────
def _copy(db, collection: str, doc_id: str) -> None:
    try:
        from . import sync

        sync.import_doc(db, collection, doc_id)
    except Exception:
        logger.exception('push: copy of %s/%s failed (worker will retry)', collection, doc_id)


def store_inbox(db, uid: str, title, body, kind, data: dict) -> str:
    delivery_id = str(data.get('delivery_id') or '') or _delivery_id()
    if is_voice_call_spam(title, body):
        return delivery_id
    ref = db.collection(NOTIFICATIONS).document()
    ref.set({
        'userId': uid, 'title': str(title or 'Notification'), 'body': str(body or ''),
        'type': normalize_type(kind), 'data': {**data, 'delivery_id': delivery_id},
        'seen': False, 'createdAt': _fs().SERVER_TIMESTAMP,
    })
    _copy(db, NOTIFICATIONS, ref.id)
    return delivery_id


def count_unseen(db, uid: str) -> int:
    if not uid:
        return 0
    return sum(1 for s in db.collection(NOTIFICATIONS).where('userId', '==', uid).stream()
               if (s.to_dict() or {}).get('seen') is not True)


def _store_chat_message(db, *, caller: str, recipient: str, body, data: dict) -> dict:
    """ensureChatMessageFromPush, limited to the caller's own chats."""
    d = dict(data)
    if normalize_type(infer_type(d, d.get('type') or d.get('notificationType'))) != 'chat_message':
        return d
    if is_truthy(d.get('chat_message_stored')):
        return d
    chat_id = pick(d, ['chat_id', 'chatId'])
    sender = pick(d, ['sender_id', 'senderId'])
    receiver = pick(d, ['receiver_id', 'receiverId', 'user_id', 'userId']) or recipient
    message_id = pick(d, ['message_id', 'messageId', 'client_message_id', 'clientMessageId', 'delivery_id'])
    text = pick(d, ['message_text', 'text', 'body', 'message']) or str(body or '')
    image = pick(d, ['image_url', 'imageUrl']) or None
    if not chat_id or not sender or not message_id:
        return d
    if sender != caller or receiver != recipient:
        logger.warning('push: chat message from %s claims sender %s; not stored', caller, sender)
        return d
    from . import chat

    chat_ref = db.collection('chats').document(chat_id)
    snap = chat_ref.get()
    if not snap.exists or not {caller, recipient} <= set((snap.to_dict() or {}).get('userIds') or []):
        return d
    try:
        chat._store_message(db, chat_ref, sender=sender, receiver=receiver, text=text[:chat.MAX_TEXT],
                            image_url=image, message_id=message_id,
                            delivery_id=pick(d, ['delivery_id']) or message_id)
        _copy(db, 'chats', chat_id)
    except ApiError as exc:
        logger.warning('push: chat message not stored: %s', exc.message)
        return d
    d.update({'chat_message_stored': 'true', 'message_id': message_id, 'chat_id': chat_id,
              'sender_id': sender, 'receiver_id': receiver})
    if text:
        d['message_text'] = text
    return d


# ─── FCM ─────────────────────────────────────────────────────────────────────
def build_message(token: str, title: str, body: str, data: dict, badge: int):
    from firebase_admin import messaging

    payload = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
               for k, v in (data or {}).items() if v is not None}
    payload.setdefault('title', title)
    payload.setdefault('body', body)
    lost, urgent = is_lost_mode(payload), is_urgent(payload)
    apns = messaging.APNSConfig(
        headers={'apns-priority': '10', 'apns-push-type': 'alert'},
        payload=messaging.APNSPayload(aps=messaging.Aps(
            alert=messaging.ApsAlert(title=title, body=body), sound=SOUND_IOS, badge=max(0, int(badge or 1)),
            custom_data={'interruption-level': 'time-sensitive' if urgent else 'active'})),
    )
    if lost:
        # Data-only on Android: the app's service starts the looping Lost Mode alarm.
        return messaging.Message(token=token, data=payload, apns=apns,
                                 android=messaging.AndroidConfig(priority='high'))
    return messaging.Message(
        token=token, data=payload, apns=apns,
        notification=messaging.Notification(title=title, body=body),
        android=messaging.AndroidConfig(priority='high', notification=messaging.AndroidNotification(
            channel_id=CHANNEL_VEHICLE_ISSUE if urgent else CHANNEL, sound=SOUND_ANDROID,
            default_vibrate_timings=True, visibility='public', priority='high')),
    )


def send_to_token(db, token: str, title, body, data, badge: int = 1) -> dict:
    if is_voice_call_spam(title, body):
        return {'success': True, 'skipped': True}
    from firebase_admin import messaging

    out_title, out_body, d = enrich(title, body, data)
    message = build_message(token, out_title, out_body, d, badge)
    for attempt in (1, 2):
        try:
            messaging.send(message)
            return {'success': True}
        except Exception as exc:
            name = type(exc).__name__
            if name == 'UnregisteredError':
                for snap in db.collection('users').where('fcmToken', '==', token).stream():
                    db.collection('users').document(snap.id).update({'fcmToken': ''})
                return {'success': False, 'pruned': True, 'error': 'UNREGISTERED'}
            if attempt == 1 and name in ('UnavailableError', 'InternalError'):
                time.sleep(0.45)
                continue
            return {'success': False, 'error': getattr(exc, 'code', None) or 'SEND_FAILED'}
    return {'success': False, 'error': 'SEND_FAILED'}


def send_to_user(db, uid: str, title, body, data=None, *, caller: str = '') -> dict:
    """sendPushToUserImpl: chat save, inbox row, settings, token, badge, send."""
    if is_voice_call_spam(title, body):
        return {'success': True, 'skipped': True}
    out_title, out_body, d = enrich(title, body, data)
    if not pick(d, ['delivery_id']):
        d['delivery_id'] = _delivery_id()
    if d['type'] == 'chat_message' and not pick(d, ['message_id', 'messageId', 'client_message_id',
                                                    'clientMessageId']):
        d['message_id'] = d['delivery_id']
    try:
        d = _store_chat_message(db, caller=caller or uid, recipient=uid, body=out_body, data=d)
    except Exception:
        logger.warning('push: chat save failed for %s', uid, exc_info=True)
    if not is_truthy(d.get('notification_stored')) and d.get('store_inbox') != 'false':
        try:
            d['delivery_id'] = store_inbox(db, uid, out_title, out_body, d.get('type') or 'system', d)
            d['notification_stored'] = 'true'
        except Exception:
            logger.warning('push: inbox store failed for %s', uid, exc_info=True)
    try:
        settings = db.collection('users').document(uid).collection('user-settings').document(uid).get()
        if settings.exists and (settings.to_dict() or {}).get('enablePushNotification') is False:
            return {'success': False, 'error': 'PUSH_DISABLED'}
    except Exception:
        logger.warning('push: settings unread for %s, continuing', uid, exc_info=True)
    user = db.collection('users').document(uid).get()
    token = str((user.to_dict() or {}).get('fcmToken') or '').strip() if user.exists else ''
    if not token:
        return {'success': False, 'error': 'NO_TOKEN'}
    try:
        badge = max(1, count_unseen(db, uid))
    except Exception:
        badge = 1
    result = send_to_token(db, token, out_title, out_body, d, badge)
    return {'success': bool(result.get('success')), 'sentCount': 1 if result.get('success') else 0, 'total': 1,
            'failedCount': 0 if result.get('success') else 1,
            'unregisteredCount': 1 if result.get('error') == 'UNREGISTERED' else 0,
            **({'error': result['error']} if result.get('error') else {})}


# ─── what the app calls ──────────────────────────────────────────────────────
def push_to_user(db, *, sender: str, body: dict) -> dict:
    recipient = str(body.get('userId') or '').strip()
    title, text = body.get('title'), body.get('body')
    if not recipient or not title or text is None:
        return {'success': False, 'error': 'INVALID_ARGS'}
    refused = _refusal(sender, recipient, title, text, db)
    if refused:
        return refused
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    return send_to_user(db, recipient, title, text, data, caller=sender)


def push_to_token(db, *, sender: str, body: dict) -> dict:
    token = str(body.get('token') or '').strip()
    title, text = body.get('title'), body.get('body')
    if not token or not title or text is None:
        return {'success': False, 'error': 'INVALID_ARGS'}
    recipient = token_owner(db, token)
    if not recipient:
        return {'success': False, 'error': 'UNKNOWN_TOKEN'}
    refused = _refusal(sender, recipient, title, text, db)
    if refused:
        return refused
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    return send_to_token(db, token, title, text, data)


# ─── Smart Tag contact (was contactSmartTag) ─────────────────────────────────
def _flag(value, fallback: bool) -> bool:
    if value is None:
        return fallback
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    s = str(value).strip().lower()
    if s in ('true', '1'):
        return True
    if s in ('false', '0'):
        return False
    return fallback


def contact_smart_tag(db, *, caller: str, qr_id: str, body: dict) -> dict:
    """Checks the tag owner's settings for a voice call or SMS (the app then
    places it) and sends the push itself. Reads the owner's account only."""
    from api import ratelimit

    method = str(body.get('method') or '').strip()
    message = str(body.get('message') or '').strip()
    qr_id = str(qr_id or '').strip()
    if not qr_id or method not in ('voice', 'sms', 'push'):
        raise ApiError('invalid-argument', 'Unknown contact method.')
    if method in ('sms', 'push') and not message:
        raise ApiError('invalid-argument', 'Write a message first.')
    if len(message) > LIMITS['body_max']:
        raise ApiError('invalid-argument', 'This message is too long.')
    snap = db.collection('multipurpose_qrs').document(qr_id).get()
    tag = snap.to_dict() or {} if snap.exists else {}
    if not snap.exists or tag.get('purpose') != 'multipurpose':
        raise ApiError('not-found', 'This code isn’t a multipurpose QR.')
    if tag.get('isAssigned') is not True or not tag.get('userID'):
        raise ApiError('failed-precondition', 'This tag is not active.')
    if tag.get('contactPaused') is True:
        raise ApiError('failed-precondition', 'This tag is paused. Voice call, message, and push are off.')
    owner = str(tag['userID'])
    user_snap = db.collection('users').document(owner).get()
    user = user_snap.to_dict() or {} if user_snap.exists else {}
    settings_snap = db.collection('users').document(owner).collection('user-settings').document(owner).get()
    settings = settings_snap.to_dict() or {} if settings_snap.exists else {}
    status = str(user.get('liveStatus') or 'available').strip().lower()

    if method == 'voice':
        if not _flag(settings.get('enableNormalCall'), True):
            raise ApiError('failed-precondition', 'Voice calls are turned off on this account.')
        if status != 'available':
            raise ApiError('failed-precondition', 'Not available for calls right now.')
        return {'ok': True}
    if method == 'sms':
        if not _flag(settings.get('enableSms'), True):
            raise ApiError('failed-precondition', 'Messages are turned off on this account.')
        if status in ('do_not_disturb', 'dnd', 'do not disturb'):
            raise ApiError('failed-precondition', 'Messaging is unavailable right now.')
        return {'ok': True}

    no_token = "Push isn't available on this account yet. There is no app notification token saved."
    if not _flag(settings.get('enablePushNotification'), True):
        raise ApiError('failed-precondition', 'Push notifications are turned off on this account.')
    if not str(user.get('fcmToken') or '').strip():
        raise ApiError('failed-precondition', no_token)
    # New: the Cloud Function had no limit here.
    ratelimit.hit(f'smart-tag-push:{caller}', limit=LIMITS['per_ten_minutes'], window_seconds=600,
                  message='You have sent a lot of notifications. Please try again later.')
    sent = send_to_user(db, owner, 'Multipurpose QR', message,
                        {'type': 'multipurpose_alert', 'qrId': qr_id, 'method': 'push'}, caller=caller)
    if not sent.get('success'):
        if sent.get('error') == 'NO_TOKEN':
            raise ApiError('failed-precondition', no_token)
        if sent.get('error') == 'PUSH_DISABLED':
            raise ApiError('failed-precondition', 'Push notifications are turned off on this account.')
        raise ApiError('internal', 'Could not send the notification.')
    return {'ok': True, 'message': 'Sent.'}
