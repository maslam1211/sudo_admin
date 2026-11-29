"""Notifications, chat and community writes (signed in). The app keeps reading
these collections live from Firestore; the server is the writer.

    POST   /api/v1/notifications                         to another user {userId, title, body, type, data}
    POST   /api/v1/me/notifications                      own inbox, new id (offline replay)
    POST   /api/v1/me/notifications/seen                 {ids}
    POST   /api/v1/me/notifications/delete               {ids}
    POST   /api/v1/me/notifications/delete-all
    PUT    /api/v1/me/notifications/{id}                 own inbox, the app's de-duplicated id
    PATCH  /api/v1/me/notifications/{id}                 {seen?, acknowledged?, data?}
    DELETE /api/v1/me/notifications/{id}

    POST   /api/v1/chats                                 {userId} -> {chatId} (existing chat for the pair, or new)
    POST   /api/v1/chats/{id}/messages                   {text, imageUrl?, clientMessageId?}
    POST   /api/v1/chats/{id}/messages/from-push         {messageId, senderId, receiverId, text, ...}
    POST   /api/v1/chats/{id}/read
    DELETE /api/v1/chats/{id}

    POST   /api/v1/community/join                        {displayName, photoUrl?, agreementVersion}
    PATCH  /api/v1/community/profile                     {displayName, photoUrl?}
    POST   /api/v1/community/posts                       {title, description, imageUrl}
    POST   /api/v1/community/posts/{id}/like             POST .../save
    POST   /api/v1/community/posts/{id}/comments         {text, parentCommentId?}
    PUT    /api/v1/community/posts/{id}/comments/{cid}   DELETE same; POST .../{cid}/like
    POST   /api/v1/community/reports                     {targetType, targetId, reason, details?}

    POST   /api/v1/push/user                             {userId, title, body, data?}  (was sendPushToUser)
    POST   /api/v1/push/token                            {token, title, body, data?}   (was sendPushToToken)
           Same result shape as the Cloud Functions: {success, error?, message?, ...}.
    POST   /api/v1/multipurpose-qrs/{id}/contact         {method: voice|sms|push, message?}  (was contactSmartTag)
"""

from __future__ import annotations

import json

from ninja import Router

from social import chat, community, notifications, push

from .. import firebase, ratelimit
from ..errors import ApiError
from ..security import firebase_auth

router = Router(tags=['social'], auth=firebase_auth)

WRITES_PER_UID_HOUR = 600


def _body(request) -> dict:
    try:
        data = json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        raise ApiError('invalid-argument', 'Invalid request.')
    if not isinstance(data, dict):
        raise ApiError('invalid-argument', 'Invalid request.')
    return data


def _write(request) -> str:
    uid = request.auth.uid
    ratelimit.hit(f'social-write:{uid}', limit=WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


def _db():
    return firebase.firestore_db()


# ─── notifications (fixed paths first: they would match /{id}) ───────────────
@router.post('/notifications', response={201: dict})
def send_notification(request):
    return 201, notifications.send(_db(), _write(request), _body(request))


@router.post('/me/notifications', response={201: dict})
def add_own_notification(request):
    return 201, notifications.add_own(_db(), _write(request), _body(request))


@router.post('/me/notifications/seen')
def mark_seen(request):
    return notifications.mark_seen(_db(), _write(request), _body(request).get('ids'))


@router.post('/me/notifications/delete')
def delete_notifications(request):
    return notifications.delete_many(_db(), _write(request), _body(request).get('ids'))


@router.post('/me/notifications/delete-all')
def delete_all_notifications(request):
    return notifications.delete_all(_db(), _write(request))


@router.put('/me/notifications/{notification_id}')
def save_own_notification(request, notification_id: str):
    return notifications.save_own(_db(), _write(request), notification_id, _body(request))


@router.patch('/me/notifications/{notification_id}')
def update_own_notification(request, notification_id: str):
    return notifications.update_own(_db(), _write(request), notification_id, _body(request))


@router.delete('/me/notifications/{notification_id}')
def delete_own_notification(request, notification_id: str):
    return notifications.delete_own(_db(), _write(request), notification_id)


# ─── chat ────────────────────────────────────────────────────────────────────
@router.post('/chats')
def open_chat(request):
    return chat.open_chat(_db(), _write(request), str(_body(request).get('userId') or ''))


@router.post('/chats/{chat_id}/messages/from-push')
def message_from_push(request, chat_id: str):
    return chat.store_from_push(_db(), _write(request), chat_id, _body(request))


@router.post('/chats/{chat_id}/messages')
def send_message(request, chat_id: str):
    return chat.send(_db(), request.auth.uid, chat_id, _body(request))


@router.post('/chats/{chat_id}/read')
def mark_chat_read(request, chat_id: str):
    return chat.mark_read(_db(), _write(request), chat_id)


@router.delete('/chats/{chat_id}')
def delete_chat(request, chat_id: str):
    return chat.delete(_db(), _write(request), chat_id)


# ─── community ───────────────────────────────────────────────────────────────
@router.post('/community/join')
def join(request):
    return community.join(_db(), _write(request), _body(request))


@router.patch('/community/profile')
def community_profile(request):
    return community.update_profile(_db(), _write(request), _body(request))


@router.post('/community/reports')
def report(request):
    return community.report(_db(), _write(request), _body(request))


@router.post('/community/posts', response={201: dict})
def create_post(request):
    return 201, community.create_post(_db(), _write(request), _body(request))


@router.post('/community/posts/{post_id}/like')
def like_post(request, post_id: str):
    return community.toggle_like(_db(), _write(request), post_id)


@router.post('/community/posts/{post_id}/save')
def save_post(request, post_id: str):
    return community.toggle_save(_db(), _write(request), post_id)


@router.post('/community/posts/{post_id}/comments', response={201: dict})
def add_comment(request, post_id: str):
    return 201, community.add_comment(_db(), _write(request), post_id, _body(request))


@router.post('/community/posts/{post_id}/comments/{comment_id}/like')
def like_comment(request, post_id: str, comment_id: str):
    return community.toggle_comment_like(_db(), _write(request), post_id, comment_id)


@router.put('/community/posts/{post_id}/comments/{comment_id}')
def update_comment(request, post_id: str, comment_id: str):
    return community.update_comment(_db(), _write(request), post_id, comment_id, _body(request))


@router.delete('/community/posts/{post_id}/comments/{comment_id}')
def delete_comment(request, post_id: str, comment_id: str):
    return community.delete_comment(_db(), _write(request), post_id, comment_id)


@router.post('/push/user')
def push_to_user(request):
    return push.push_to_user(firebase.firestore_db(), sender=_write(request), body=_body(request))


@router.post('/push/token')
def push_to_token(request):
    return push.push_to_token(firebase.firestore_db(), sender=_write(request), body=_body(request))


@router.post('/multipurpose-qrs/{qr_id}/contact')
def contact_smart_tag(request, qr_id: str):
    return push.contact_smart_tag(firebase.firestore_db(), caller=_write(request), qr_id=qr_id, body=_body(request))
