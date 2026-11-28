"""Phase 4c batch A (signed in).

    POST   /api/v1/scans                        {vehicleId, scannerName?, reportedIssue?, notificationStatus?, ...}
    PATCH  /api/v1/scans/{id}                   scanner: reportedIssue, notification*, approxLocation, reopen
                                                owner:   ownerAcknowledged, resolutionStatus
    POST   /api/v1/parking-spots                {latitude, longitude, vehicleNumber?, notes?, imageUrls?}
    DELETE /api/v1/parking-spots/{id}
    POST   /api/v1/fleet/activate               {fleetId?, name, gstin?, planId, billingCycle}
    PATCH  /api/v1/fleet/{id}                   {name, gstin?, city?}
    POST   /api/v1/fleet/{id}/drivers           {name, contactNumber, note?}
    PUT    /api/v1/fleet/drivers/{id}           DELETE /api/v1/fleet/drivers/{id}
"""

from __future__ import annotations

import json

from ninja import Router

from activity import service

from .. import firebase, ratelimit
from ..errors import ApiError
from ..security import firebase_auth

router = Router(tags=['activity'], auth=firebase_auth)

WRITES_PER_UID_HOUR = 300   # scans are written several times per scan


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
    ratelimit.hit(f'activity-write:{uid}', limit=WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


@router.post('/scans', response={201: dict})
def create_scan(request):
    return 201, service.create_scan(firebase.firestore_db(), _write(request), _body(request))


@router.patch('/scans/{scan_id}')
def update_scan(request, scan_id: str):
    return service.update_scan(firebase.firestore_db(), _write(request), scan_id, _body(request))


@router.post('/parking-spots', response={201: dict})
def create_parking_spot(request):
    return 201, service.create_parking_spot(firebase.firestore_db(), _write(request), _body(request))


@router.delete('/parking-spots/{spot_id}')
def delete_parking_spot(request, spot_id: str):
    return service.delete_parking_spot(firebase.firestore_db(), _write(request), spot_id)


@router.post('/fleet/activate')
def activate_fleet(request):
    return service.activate_fleet(firebase.firestore_db(), _write(request), _body(request))


@router.patch('/fleet/{fleet_id}')
def update_fleet(request, fleet_id: str):
    return service.update_fleet(firebase.firestore_db(), _write(request), fleet_id, _body(request))


@router.post('/fleet/{fleet_id}/drivers', response={201: dict})
def add_driver(request, fleet_id: str):
    return 201, service.add_driver(firebase.firestore_db(), _write(request), fleet_id, _body(request))


@router.put('/fleet/drivers/{driver_id}')
def update_driver(request, driver_id: str):
    return service.update_driver(firebase.firestore_db(), _write(request), driver_id, _body(request))


@router.delete('/fleet/drivers/{driver_id}')
def delete_driver(request, driver_id: str):
    return service.delete_driver(firebase.firestore_db(), _write(request), driver_id)
