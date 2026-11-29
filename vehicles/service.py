"""Vehicles, QR activation and multipurpose QRs through the API (Phase 4b writes).

Port of the app's writes in vehicle_store.dart, qr_code_store.dart,
add_new_vehicle.dart and the multipurpose screens, with the checks the
Firestore rules make (owner only; a QR is never taken over; activation time
is the server's clock). Firestore stays the shared record — the QR scan
pages, Cloud Functions (first-vehicle referral, partner activation) and
other users' apps read it — so every write goes there, then is copied to
PostgreSQL at once.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from api import firebase
from api.errors import ApiError

from . import sync

logger = logging.getLogger(__name__)

VEHICLES, QRCODES, MULTI = 'vehicles', 'qrcodes', 'multipurpose_qrs'
MAX_PHOTOS = 6
TEXT = {'vehicleType': 40, 'make': 120, 'model': 120, 'yearOfManufacturing': 8}


def _fs():
    from firebase_admin import firestore

    return firestore


def _now():
    return datetime.now(timezone.utc)


def clean_plate(value) -> str:
    """vehicle_utils.dart cleanVehicle."""
    return re.sub(r'[^A-Z0-9]', '', str(value or '').upper())


def normalize_mobile(raw) -> str:
    from accounts.service import normalize_mobile as n

    return n(raw)


def _copy(db, collection: str, doc_id: str) -> None:
    try:
        sync.import_doc(db, collection, doc_id)
    except Exception:
        logger.exception('vehicles: copy of %s/%s failed (worker will retry)', collection, doc_id)


def _json(data: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in data.items()}


def vehicle_json(db, vehicle_id: str) -> dict:
    snap = db.collection(VEHICLES).document(vehicle_id).get()
    return {'id': vehicle_id, **_json(snap.to_dict() or {})} if snap.exists else {'id': vehicle_id}


def _own_vehicle(db, uid: str, vehicle_id: str):
    ref = db.collection(VEHICLES).document(vehicle_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('ownerId') != uid:
        raise ApiError('not-found', 'Vehicle not found.')
    return ref, snap.to_dict() or {}


def plate_taken(db, plate: str, except_id: str = '') -> bool:
    for field in ('registrationNumber', 'vehicle_number'):
        for snap in db.collection(VEHICLES).where(field, '==', plate).limit(2).stream():
            if snap.id != except_id:
                return True
    return False


def _family_assignment(db, uid: str, body: dict, *, default_hours: int | None) -> dict:
    """Fields for assignedFamilyMember*/assignedUntil; {} when not assigning."""
    member_id = str(body.get('assignedFamilyMemberId') or '').strip()
    if not member_id:
        return {}
    snap = db.collection('family_members').document(member_id).get()
    member = (snap.to_dict() or {}) if snap.exists else {}
    if member.get('ownerId') != uid:
        raise ApiError('not-found', 'Family member not found.')
    until = _parse_time(body.get('assignedUntil'))
    if until is None and default_hours:
        until = _now() + timedelta(hours=default_hours)
    contact = normalize_mobile(body.get('assignedFamilyMemberContact') or member.get('contactNumber'))
    return {
        'assignedFamilyMemberId': member_id,
        'assignedFamilyMemberName': str(body.get('assignedFamilyMemberName') or member.get('name') or '')[:80],
        'assignedFamilyMemberContact': contact or None,
        'assignedUntil': until,
    }


def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        raise ApiError('invalid-argument', 'Invalid date.')
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ─── add a vehicle (AddNewVehicle use case) ──────────────────────────────────
def _referral_on_vehicle(db, uid: str) -> None:
    """Was the Cloud Function onVehicleCreatedMarkReferralSuccessful: a referred
    user's first vehicle makes the referral successful. Never fails the add."""
    try:
        from referrals import service as referral_service

        referral_service.mark_successful(db, uid)
    except Exception:
        logger.exception('vehicles: referral update for %s failed (sweep will retry)', uid)


def add_vehicle(db, uid: str, body: dict) -> dict:
    plate = clean_plate(body.get('registrationNumber'))
    if not plate:
        raise ApiError('invalid-argument', 'Please enter a valid vehicle registration number.')
    if plate_taken(db, plate):
        raise ApiError('already-exists', f'A vehicle with registration number {plate} already exists. '
                                         'Please use a different registration number.')
    qr_id = str(body.get('qrId') or '').strip()
    if qr_id:
        qr = db.collection(QRCODES).document(qr_id).get()
        if not qr.exists:
            raise ApiError('not-found', "We couldn't find this QR in our records.")
        data = qr.to_dict() or {}
        if data.get('isAssigned') is True:
            mine = (data.get('userID') or data.get('userId')) == uid
            raise ApiError('failed-precondition', 'This SudoTag is already linked to one of your vehicles.'
                           if mine else 'This SudoTag is already activated by another account.',
                           extra={'qrConflict': True})

    user = db.collection('users').document(uid).get()
    owner_name = ((user.to_dict() or {}).get('fullName') if user.exists else '') or \
        str(body.get('ownerFullName') or '') or 'User'
    doc = {
        'vehicleType': str(body.get('vehicleType') or '')[:40],
        'registrationNumber': plate,
        'model': str(body.get('model') or '')[:120],
        'make': str(body.get('make') or '')[:120],
        'yearOfManufacturing': str(body['yearOfManufacturing'])[:8] if body.get('yearOfManufacturing') else None,
        'createdAt': _now(),
        'ownerId': uid,
        'ownerFullName': owner_name[:80],
        'ownerContact': normalize_mobile(body.get('ownerContact')),
        'isQrGenerated': False,
        'qrCodeId': None,
        'assignedFamilyMemberId': None,
        'assignedFamilyMemberName': None,
        'assignedFamilyMemberContact': None,
        'assignedUntil': None,
        'pendingTransferId': None,
        'isLostMode': False,
        'lostModeEnabledAt': None,
        'photoUrls': [],
        **_family_assignment(db, uid, body, default_hours=24),
    }
    ref = db.collection(VEHICLES).document()
    ref.set(doc)
    vehicle_id = ref.id
    _referral_on_vehicle(db, uid)
    if not qr_id:
        _copy(db, VEHICLES, vehicle_id)
        return {'vehicle': vehicle_json(db, vehicle_id), 'qrLinked': False,
                'message': 'Your vehicle added successfully.'}
    try:
        link_qr(db, uid, qr_id, vehicle_id)
    except ApiError as exc:
        if exc.extra.get('qrConflict'):
            # Claimed between the check and the link: remove the vehicle we just made.
            ref.delete()
            _copy(db, VEHICLES, vehicle_id)
            raise
        logger.warning('vehicle %s added but QR %s not linked: %s', vehicle_id, qr_id, exc.message)
        _copy(db, VEHICLES, vehicle_id)
        return {'vehicle': vehicle_json(db, vehicle_id), 'qrLinked': False,
                'message': "Your vehicle added successfully, but we couldn't connect your QR with your vehicle. "
                           'Please try again.'}
    return {'vehicle': vehicle_json(db, vehicle_id), 'qrLinked': True,
            'message': 'Your vehicle added successfully.'}


# ─── QR activation (QrCodeStore.connectQrWithVehicle) ────────────────────────
def link_qr(db, uid: str, qr_id: str, vehicle_id: str) -> dict:
    qr_ref = db.collection(QRCODES).document(qr_id)
    vehicle_ref = db.collection(VEHICLES).document(vehicle_id)

    def conflict(message, own_vehicle=None):
        extra = {'qrConflict': True}
        if own_vehicle:
            extra['ownVehicleId'] = own_vehicle
        return ApiError('failed-precondition', message, extra=extra)

    def run(tx):
        qr_snap = qr_ref.get(transaction=tx)
        vehicle_snap = vehicle_ref.get(transaction=tx)
        if not qr_snap.exists:
            raise ApiError('not-found', "We couldn't find this QR in our records.")
        qr = qr_snap.to_dict() or {}
        assigned_user = str(qr.get('userID') or '')
        assigned_vehicle = str(qr.get('vehicleID') or '')
        if qr.get('isAssigned') is True:
            if assigned_user == uid and assigned_vehicle == vehicle_id:
                return False   # already done (a retry)
            if assigned_user == uid:
                raise conflict('This SudoTag is already linked to another of your vehicles.', assigned_vehicle)
            raise conflict('This SudoTag is already activated by another account.')
        if not vehicle_snap.exists:
            raise ApiError('not-found', "We couldn't find this vehicle. Please try again.")
        vehicle = vehicle_snap.to_dict() or {}
        if str(vehicle.get('ownerId') or '') != uid:
            raise conflict('You can only link a SudoTag to your own vehicle.')
        existing = str(vehicle.get('qrCodeId') or '')
        if existing and existing != qr_id:
            raise conflict('This vehicle already has a SudoTag linked.')
        tx.update(qr_ref, {'isAssigned': True, 'userID': uid, 'vehicleID': vehicle_id,
                           'assignedAt': _fs().SERVER_TIMESTAMP})
        tx.update(vehicle_ref, {'isQrGenerated': True, 'qrCodeId': qr_id})
        return True

    changed = firebase.run_transaction(db, run)
    if changed:
        logger.info('QR %s linked to vehicle %s by %s', qr_id, vehicle_id, uid)
    _copy(db, QRCODES, qr_id)
    _copy(db, VEHICLES, vehicle_id)
    return {'linked': True, 'vehicle': vehicle_json(db, vehicle_id)}


# ─── edit a vehicle ──────────────────────────────────────────────────────────
def update_vehicle(db, uid: str, vehicle_id: str, body: dict) -> dict:
    """Details only. Owner, QR, transfer and lost-mode fields cannot be set here
    (the app used to rewrite the whole document)."""
    ref, current = _own_vehicle(db, uid, vehicle_id)
    patch = {k: str(body[k]).strip()[:n] for k, n in TEXT.items() if body.get(k) is not None}
    if body.get('registrationNumber') is not None:
        plate = clean_plate(body['registrationNumber'])
        if not plate:
            raise ApiError('invalid-argument', 'Please enter a valid vehicle registration number.')
        if plate != clean_plate(current.get('registrationNumber')) and plate_taken(db, plate, vehicle_id):
            raise ApiError('already-exists', f'A vehicle with registration number {plate} already exists.')
        patch['registrationNumber'] = plate
    if body.get('ownerContact') is not None:
        patch['ownerContact'] = normalize_mobile(body['ownerContact'])
    if patch:
        ref.update(patch)
        _copy(db, VEHICLES, vehicle_id)
    return {'vehicle': vehicle_json(db, vehicle_id)}


def set_photos(db, uid: str, vehicle_id: str, urls) -> dict:
    ref, _ = _own_vehicle(db, uid, vehicle_id)
    ref.update({'photoUrls': _https_urls(urls)})
    _copy(db, VEHICLES, vehicle_id)
    return {'vehicle': vehicle_json(db, vehicle_id)}


def _https_urls(urls) -> list[str]:
    if not isinstance(urls, list):
        raise ApiError('invalid-argument', 'Photos must be a list of links.')
    clean = [str(u).strip() for u in urls if str(u or '').strip()]
    if any(not u.startswith('https://') for u in clean):
        raise ApiError('invalid-argument', 'Photo links must start with https://')
    return [u[:1000] for u in clean[:MAX_PHOTOS]]


def set_lost_mode(db, uid: str, vehicle_id: str, on: bool) -> dict:
    ref, _ = _own_vehicle(db, uid, vehicle_id)
    ref.update({'isLostMode': bool(on), 'lostModeEnabledAt': _now() if on else None})
    _copy(db, VEHICLES, vehicle_id)
    return {'vehicle': vehicle_json(db, vehicle_id)}


def set_assignment(db, uid: str, vehicle_id: str, body: dict) -> dict:
    """Hand the vehicle to a family member, or back to the owner (no member)."""
    ref, _ = _own_vehicle(db, uid, vehicle_id)
    fields = _family_assignment(db, uid, body, default_hours=None)
    delete = _fs().DELETE_FIELD
    if not fields:
        ref.update({'assignedFamilyMemberId': delete, 'assignedFamilyMemberName': delete,
                    'assignedFamilyMemberContact': delete, 'assignedUntil': delete})
    else:
        ref.update({**fields,
                    'assignedFamilyMemberContact': fields['assignedFamilyMemberContact'] or delete,
                    'assignedUntil': fields['assignedUntil'] or delete})
    _copy(db, VEHICLES, vehicle_id)
    return {'vehicle': vehicle_json(db, vehicle_id)}


def delete_vehicle(db, uid: str, vehicle_id: str) -> dict:
    ref, _ = _own_vehicle(db, uid, vehicle_id)
    ref.delete()
    _copy(db, VEHICLES, vehicle_id)   # kept in PostgreSQL, marked deleted
    return {'deleted': True}


# ─── multipurpose QRs ────────────────────────────────────────────────────────
def _own_multi(db, uid: str, qr_id: str):
    ref = db.collection(MULTI).document(qr_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('userID') != uid:
        raise ApiError('not-found', 'Tag not found.')
    return ref, snap.to_dict() or {}


def _links(value) -> list:
    """Public links as the app stores them (multipurpose_links.dart):
    [{title, value}], at most 8, value may be a handle, not only a URL."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ApiError('invalid-argument', 'Links must be a list.')
    out = []
    for item in value:
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()[:40]
        val = str(item.get('value') or '').strip()[:200]
        if len(title) < 2 or not val:
            continue
        if any(link['title'].lower() == title.lower() for link in out):
            continue
        out.append({'title': title, 'value': val})
        if len(out) >= 8:
            break
    return out


def activate_multipurpose(db, uid: str, qr_id: str, body: dict) -> dict:
    """multipurposeSelfActivate in the rules + MultipurposeConnectScreen fields."""
    ref = db.collection(MULTI).document(qr_id)
    title = str(body.get('title') or '').strip()
    contact = re.sub(r'\D', '', str(body.get('contactNumber') or ''))[-10:]
    if not 2 <= len(title) <= 80:
        raise ApiError('invalid-argument', 'Give the tag a name (2–80 characters).')
    if len(contact) != 10:
        raise ApiError('invalid-argument', 'Please enter a valid 10-digit mobile number.')
    if not isinstance(body.get('category'), str) or not body['category'].strip():
        raise ApiError('invalid-argument', 'Choose a category.')
    details = body.get('details') if isinstance(body.get('details'), dict) else {}

    def run(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise ApiError('not-found', "We couldn't find this QR in our records.")
        data = snap.to_dict() or {}
        if data.get('purpose') != 'multipurpose':
            raise ApiError('failed-precondition', 'This is not a multipurpose tag.')
        if data.get('isAssigned') is True:
            if data.get('userID') == uid:
                return
            raise ApiError('failed-precondition', 'This tag is already in use by another account.')
        tx.update(ref, {
            'qrType': 'Multipurpose QR', 'purpose': 'multipurpose',
            'category': body['category'].strip()[:64],
            'categoryLabel': str(body.get('categoryLabel') or '')[:80],
            'title': title, 'isAssigned': True, 'userID': uid, 'contactNumber': contact,
            'ownerFullName': str(body.get('ownerFullName') or title).strip()[:80],
            'details': {str(k)[:60]: str(v).strip()[:500] for k, v in list(details.items())[:30]
                        if str(v or '').strip()},
            'assignedAt': _fs().SERVER_TIMESTAMP,
            'note': str(body.get('note') or '')[:500],
            'photoUrls': _https_urls(body.get('photoUrls') or []),
            'links': _links(body.get('links')),
        })

    firebase.run_transaction(db, run)
    _copy(db, MULTI, qr_id)
    return {'tag': _json({'id': qr_id, **((ref.get().to_dict()) or {})})}


def update_multipurpose(db, uid: str, qr_id: str, body: dict) -> dict:
    """Owner edits: title, note, links, photos. Owner, contact number and
    activation stay locked (multipurposeOwnerEdit)."""
    ref, _ = _own_multi(db, uid, qr_id)
    patch: dict = {}
    if body.get('title') is not None:
        title = str(body['title']).strip()[:80]
        if len(title) < 2:
            raise ApiError('invalid-argument', 'Give the tag a name (2–80 characters).')
        patch['title'] = title
    if body.get('note') is not None:
        patch['note'] = str(body['note'])[:500]
    if 'links' in body:
        patch['links'] = _links(body.get('links'))
    if 'photoUrls' in body:
        patch['photoUrls'] = _https_urls(body.get('photoUrls') or [])
    if 'contactPaused' in body:
        patch['contactPaused'] = body['contactPaused'] is True
    if patch:
        patch['updatedAt'] = _fs().SERVER_TIMESTAMP
        ref.update(patch)
        _copy(db, MULTI, qr_id)
    return {'tag': _json({'id': qr_id, **((ref.get().to_dict()) or {})})}
