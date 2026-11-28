"""Vehicles, QR activation and multipurpose QRs (signed in; owner only).

    POST   /api/v1/vehicles                       add (optionally with qrId: links the SudoTag)
    PATCH  /api/v1/vehicles/{id}                  registrationNumber, make, model, vehicleType,
                                                  yearOfManufacturing, ownerContact
    DELETE /api/v1/vehicles/{id}
    PUT    /api/v1/vehicles/{id}/photos           {photoUrls}
    PUT    /api/v1/vehicles/{id}/lost-mode        {isLostMode}
    PUT    /api/v1/vehicles/{id}/assignment       {assignedFamilyMemberId?, ...Name, ...Contact, assignedUntil}
    POST   /api/v1/qr/{qrId}/link                 {vehicleId}
    POST   /api/v1/multipurpose-qrs/{id}/activate {title, category, categoryLabel, contactNumber, ...}
    PATCH  /api/v1/multipurpose-qrs/{id}          {title?, note?, links?, photoUrls?, contactPaused?}

A refused QR link answers failed-precondition with "qrConflict": true (and
"ownVehicleId" when the tag is on another of the user's vehicles).
"""

from __future__ import annotations

import json

from ninja import Router

from vehicles import service

from .. import firebase, ratelimit
from ..errors import ApiError
from ..security import firebase_auth

router = Router(tags=['vehicles'], auth=firebase_auth)

WRITES_PER_UID_HOUR = 120
ADDS_PER_UID_DAY = 20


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
    ratelimit.hit(f'vehicle-write:{uid}', limit=WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


@router.post('/vehicles', response={201: dict})
def add_vehicle(request):
    uid = _write(request)
    ratelimit.hit(f'vehicle-add:{uid}', limit=ADDS_PER_UID_DAY, window_seconds=86400,
                  message='Too many vehicles added today. Please try again tomorrow.')
    return 201, service.add_vehicle(firebase.firestore_db(), uid, _body(request))


@router.patch('/vehicles/{vehicle_id}')
def update_vehicle(request, vehicle_id: str):
    return service.update_vehicle(firebase.firestore_db(), _write(request), vehicle_id, _body(request))


@router.delete('/vehicles/{vehicle_id}')
def delete_vehicle(request, vehicle_id: str):
    return service.delete_vehicle(firebase.firestore_db(), _write(request), vehicle_id)


@router.put('/vehicles/{vehicle_id}/photos')
def set_photos(request, vehicle_id: str):
    return service.set_photos(firebase.firestore_db(), _write(request), vehicle_id,
                              _body(request).get('photoUrls'))


@router.put('/vehicles/{vehicle_id}/lost-mode')
def set_lost_mode(request, vehicle_id: str):
    value = _body(request).get('isLostMode')
    if not isinstance(value, bool):
        raise ApiError('invalid-argument', 'isLostMode must be true or false.')
    return service.set_lost_mode(firebase.firestore_db(), _write(request), vehicle_id, value)


@router.put('/vehicles/{vehicle_id}/assignment')
def set_assignment(request, vehicle_id: str):
    return service.set_assignment(firebase.firestore_db(), _write(request), vehicle_id, _body(request))


@router.post('/qr/{qr_id}/link')
def link_qr(request, qr_id: str):
    vehicle_id = str(_body(request).get('vehicleId') or '').strip()
    if not vehicle_id:
        raise ApiError('invalid-argument', 'Choose the vehicle for this SudoTag.')
    return service.link_qr(firebase.firestore_db(), _write(request), qr_id, vehicle_id)


@router.post('/multipurpose-qrs/{qr_id}/activate')
def activate_multipurpose(request, qr_id: str):
    return service.activate_multipurpose(firebase.firestore_db(), _write(request), qr_id, _body(request))


@router.patch('/multipurpose-qrs/{qr_id}')
def update_multipurpose(request, qr_id: str):
    return service.update_multipurpose(firebase.firestore_db(), _write(request), qr_id, _body(request))
