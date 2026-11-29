"""The signed-in user's own profile, settings, blocks and family members.

    GET    /api/v1/me                       {exists, profile, settings}
    POST   /api/v1/me/profile               {fullName, emailAddress?, contactNumber?}  first save
    PATCH  /api/v1/me/profile               any of: fullName, emailAddress, contactNumber, city, street,
                                            district, displayAddress, formattedAddress, profilePicture,
                                            bloodGroup, defaultEmergencyContact, liveStatus,
                                            liveStatusCustomText, fullProfile
    PATCH  /api/v1/me/settings              any of the 8 user-settings toggles
    POST   /api/v1/me/password-changed      {adminAddedUser?: false}
    POST   /api/v1/me/civic-terms           {version}
    GET    /api/v1/me/blocks                POST {userId, name?, picture?}   DELETE /me/blocks/{userId}
    GET    /api/v1/me/family                POST {name, relation, contactNumber}
    PUT    /api/v1/me/family/{id}           DELETE /api/v1/me/family/{id}
    (PATCH /me/profile also takes latitude + longitude with the address fields)

    POST   /api/v1/me/session               {deviceId, sessionNonce, deviceInfo?}  this phone holds the sign-in
    PUT    /api/v1/me/fcm-token             {token, deviceId}
    POST   /api/v1/me/fcm-token/clear       {deviceId, token?}   on sign-out
    POST   /api/v1/me/presence              {online?: bool}       online / last seen
    GET    /api/v1/me/daily-usage/{kind}    POST same: count one  (chat-image, chat-notification, push-notification)
    POST   /api/v1/me/delete-account        needs a sign-in in the last 5 minutes
"""

from __future__ import annotations

import json

from ninja import Router

from accounts import deletion, device, service

from .. import firebase, ratelimit
from ..errors import ApiError
from ..security import firebase_auth

router = Router(tags=['me'], auth=firebase_auth)

WRITES_PER_UID_HOUR = 120
DEVICE_WRITES_PER_UID_HOUR = 600   # token, presence, usage: frequent and small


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
    ratelimit.hit(f'me-write:{uid}', limit=WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


@router.get('/me')
def get_me(request):
    return service.me(request.auth.uid)


@router.post('/me/profile')
def complete_profile(request):
    body = _body(request)
    return service.complete_profile(firebase.firestore_db(), _write(request),
                                    full_name=str(body.get('fullName') or ''),
                                    email=str(body.get('emailAddress') or ''),
                                    phone=str(body.get('contactNumber') or ''))


@router.patch('/me/profile')
def update_profile(request):
    return service.update_profile(firebase.firestore_db(), _write(request), _body(request))


@router.patch('/me/settings')
def update_settings(request):
    return service.update_settings(firebase.firestore_db(), _write(request), _body(request))


@router.post('/me/password-changed')
def password_changed(request):
    return service.password_changed(firebase.firestore_db(), _write(request),
                                    clear_admin_added=_body(request).get('adminAddedUser') is False)


@router.post('/me/civic-terms')
def civic_terms(request):
    return service.accept_civic_terms(firebase.firestore_db(), _write(request),
                                      str(_body(request).get('version') or ''))


@router.get('/me/blocks')
def blocks(request):
    return {'blocked': service.blocked_list(request.auth.uid)}


@router.post('/me/blocks')
def block(request):
    body = _body(request)
    return service.block(firebase.firestore_db(), _write(request), str(body.get('userId') or ''),
                         name=str(body.get('name') or ''), picture=str(body.get('picture') or ''))


@router.delete('/me/blocks/{user_id}')
def unblock(request, user_id: str):
    return service.unblock(firebase.firestore_db(), _write(request), user_id)


@router.get('/me/family')
def family(request):
    return {'members': service.family_list(request.auth.uid)}


@router.post('/me/family', response={201: dict})
def add_family(request):
    return 201, service.add_family(firebase.firestore_db(), _write(request), _body(request))


@router.put('/me/family/{member_id}')
def update_family(request, member_id: str):
    return service.update_family(firebase.firestore_db(), _write(request), member_id, _body(request))


@router.delete('/me/family/{member_id}')
def delete_family(request, member_id: str):
    return service.delete_family(firebase.firestore_db(), _write(request), member_id)


def _device_write(request) -> str:
    uid = request.auth.uid
    ratelimit.hit(f'me-device:{uid}', limit=DEVICE_WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


@router.post('/me/session')
def claim_session(request):
    return device.claim_session(firebase.firestore_db(), _device_write(request), _body(request))


@router.put('/me/fcm-token')
def save_fcm_token(request):
    return device.save_fcm_token(firebase.firestore_db(), _device_write(request), _body(request))


@router.post('/me/fcm-token/clear')
def clear_fcm_token(request):
    return device.clear_fcm_token(firebase.firestore_db(), _device_write(request), _body(request))


@router.post('/me/presence')
def presence(request):
    return device.set_presence(firebase.firestore_db(), _device_write(request), _body(request).get('online'))


@router.get('/me/daily-usage/{kind}')
def daily_usage(request, kind: str):
    return device.usage(firebase.firestore_db(), request.auth.uid, kind)


@router.post('/me/daily-usage/{kind}')
def record_daily_usage(request, kind: str):
    return device.record_usage(firebase.firestore_db(), _device_write(request), kind)


@router.post('/me/delete-account')
def delete_account(request):
    uid = request.auth.uid
    ratelimit.hit(f'me-delete:{uid}', limit=5, window_seconds=3600)
    return deletion.delete_account(firebase.firestore_db(), uid, claims=request.auth.claims)
