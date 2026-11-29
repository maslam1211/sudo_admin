"""Phase 4c batch A (signed in).

    POST   /api/v1/scans                        {vehicleId, scannerName?, reportedIssue?, notificationStatus?, ...}
    PATCH  /api/v1/scans/{id}                   scanner: reportedIssue, notification*, approxLocation, reopen
                                                owner:   ownerAcknowledged, resolutionStatus
    POST   /api/v1/parking-spots                {latitude, longitude, vehicleNumber?, notes?, imageUrls?}
    DELETE /api/v1/parking-spots/{id}
    POST   /api/v1/fleet/activate               refused: fleet plans are paid (/fleet/subscription/*)
    PATCH  /api/v1/fleet/{id}                   {name, gstin?, city?}
    POST   /api/v1/fleet/{id}/drivers           {name, contactNumber, note?}
    PUT    /api/v1/fleet/drivers/{id}           DELETE /api/v1/fleet/drivers/{id}
    POST   /api/v1/transfers                    {vehicleId, toContact, toOwnerName?}   seller
    POST   /api/v1/transfers/{id}/seller-verify {otp}  seller's code (sent with /phone/otp/send)
    POST   /api/v1/transfers/{id}/buyer-verify  {otp}  buyer's code, on the seller's phone; completes if
                                                the buyer has an account, else waits for their claim
    GET    /api/v1/transfers/claimable          buyer: a transfer waiting for my number
    POST   /api/v1/transfers/{id}/claim         buyer, after signing up
    POST   /api/v1/transfers/{id}/cancel        seller
    PUT    /api/v1/calls/{callId}               create or update by the app's own call id (caller or receiver)
    POST   /api/v1/calls/delete                 {ids: [...]}  history clean-up
"""

from __future__ import annotations

import json

from ninja import Router

from activity import calls, service, transfers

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


@router.post('/transfers', response={201: dict})
def create_transfer(request):
    return 201, transfers.create(firebase.firestore_db(), _write(request), _body(request))


@router.post('/transfers/{transfer_id}/seller-verify')
def seller_verify(request, transfer_id: str):
    return transfers.verify_seller(firebase.firestore_db(), _write(request), transfer_id,
                                   _body(request).get('otp'))


@router.post('/transfers/{transfer_id}/buyer-verify')
def buyer_verify(request, transfer_id: str):
    return transfers.verify_buyer(firebase.firestore_db(), _write(request), transfer_id,
                                  _body(request).get('otp'))


@router.get('/transfers/claimable')
def claimable(request):
    return transfers.claimable(firebase.firestore_db(), request.auth.uid)


@router.post('/transfers/{transfer_id}/claim')
def claim(request, transfer_id: str):
    return transfers.claim(firebase.firestore_db(), _write(request), transfer_id)


@router.post('/transfers/{transfer_id}/cancel')
def cancel_transfer(request, transfer_id: str):
    return transfers.cancel(firebase.firestore_db(), _write(request), transfer_id)


# Registered before /calls/{call_id}: that pattern would otherwise match "delete".
@router.post('/calls/delete')
def delete_calls(request):
    return calls.delete_many(firebase.firestore_db(), _write(request), _body(request).get('ids'))


@router.put('/calls/{call_id}')
def upsert_call(request, call_id: str):
    return calls.upsert(firebase.firestore_db(), _write(request), call_id, _body(request))
