"""Scan Activity and phone-verification protection, for the QR's owner (signed in).

    GET  /api/v1/scan-security/activity?vehicleId=&limit=   recent contact attempts on my QRs
    POST /api/v1/scan-security/activity/{id}/report         report that scanner: only they must verify (or are blocked)
    DELETE /api/v1/scan-security/activity/{id}/report       undo the report
    GET  /api/v1/scan-security/protection/{qr_id}           {requirePhoneVerify}
    PUT  /api/v1/scan-security/protection/{qr_id}           {requirePhoneVerify}
"""

from __future__ import annotations

from django.utils import timezone
from ninja import Router, Schema

from scan_security import service
from scan_security.models import QrProtection, ScanContact

from ..errors import ApiError
from ..security import firebase_auth

router = Router(tags=['scan-security'], auth=firebase_auth)


class ProtectionIn(Schema):
    requirePhoneVerify: bool


def _own_qr(uid: str, qr_id: str) -> None:
    owner_uid, _ = service.owner_for_qr(qr_id)
    if not owner_uid or owner_uid != uid:
        raise ApiError('permission-denied', 'This QR is not yours.')


def _set_protection(uid: str, qr_id: str, on: bool) -> None:
    obj, _ = QrProtection.objects.get_or_create(qr_id=qr_id, defaults={'owner_uid': uid})
    obj.owner_uid = uid
    obj.require_phone_verify = on
    obj.save()


@router.get('/scan-security/activity')
def activity(request, vehicleId: str = '', limit: int = 50):
    qs = ScanContact.objects.filter(owner_uid=request.auth.uid)
    if vehicleId:
        qs = qs.filter(vehicle_id=vehicleId)
    items = []
    for c in qs[: max(1, min(int(limit), 100))]:
        items.append({
            'id': c.pk, 'vehicleId': c.vehicle_id, 'qrId': c.qr_id, 'action': c.action,
            'at': c.created_at.isoformat(), 'blocked': c.blocked, 'reported': c.reported,
            'verifiedPhone': c.verified_phone,
        })
    return {'items': items}


@router.post('/scan-security/activity/{item_id}/report')
def report(request, item_id: int):
    """Restricts only the scanner behind this contact; everyone else is unaffected."""
    c = ScanContact.objects.filter(pk=item_id, owner_uid=request.auth.uid).first()
    if not c:
        raise ApiError('not-found', 'That scan was not found.')
    if not c.reported:
        c.reported, c.reported_at = True, timezone.now()
        c.save(update_fields=['reported', 'reported_at'])
    flags = service.flag_scanner(request.auth.uid, c)
    return {'reported': True, 'scannerFlagged': flags > 0}


@router.delete('/scan-security/activity/{item_id}/report')
def undo_report(request, item_id: int):
    c = ScanContact.objects.filter(pk=item_id, owner_uid=request.auth.uid).first()
    if not c:
        raise ApiError('not-found', 'That scan was not found.')
    service.unflag_contact(request.auth.uid, c)
    c.reported, c.reported_at = False, None
    c.save(update_fields=['reported', 'reported_at'])
    return {'reported': False}


@router.get('/scan-security/protection/{qr_id}')
def get_protection(request, qr_id: str):
    _own_qr(request.auth.uid, qr_id)
    return {'requirePhoneVerify': service.phone_required(qr_id)}


@router.put('/scan-security/protection/{qr_id}')
def put_protection(request, qr_id: str, body: ProtectionIn):
    _own_qr(request.auth.uid, qr_id)
    _set_protection(request.auth.uid, qr_id, bool(body.requirePhoneVerify))
    return {'requirePhoneVerify': bool(body.requirePhoneVerify)}
