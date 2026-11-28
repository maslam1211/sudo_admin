"""Vehicle ownership transfer (port of vehicle_transfer_store.dart and the
`finalizeVehicleOwnershipTransfer` Cloud Function).

    created --seller OTP--> seller_verified --buyer OTP--> completed           (buyer has an account)
                                                       \\-> awaiting_claim --buyer signs up, claims--> completed
    any step before completed --seller--> cancelled

Differences from the app + Cloud Function, all safety:
- The OTP codes are checked here with MSG91. The app used to check them
  itself and then write the next status, so nothing proved they were entered.
- The buyer's account is looked up here from the number, not taken from the app.
- Finishing re-reads the transfer inside the transaction (two calls at once
  can't both move the vehicle) and refuses if the vehicle no longer belongs
  to the seller or carries another transfer.
- The 7-day expiry applies to the seller's OTP steps. A buyer may still claim
  later, as before.

Firestore stays the shared record (the app's screens and the scan pages read
it); each change is copied to PostgreSQL at once.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from api import firebase, ratelimit
from api.errors import ApiError

logger = logging.getLogger(__name__)

TRANSFERS = 'vehicle_transfers'
CREATED, SELLER_VERIFIED, AWAITING_CLAIM = 'created', 'seller_verified', 'awaiting_claim'
COMPLETED, CANCELLED, EXPIRED = 'completed', 'cancelled', 'expired'
ACTIVE = {CREATED, SELLER_VERIFIED, AWAITING_CLAIM}
EXPIRY = timedelta(days=7)
OTP_TRIES_PER_TRANSFER_15MIN = 6


def _now():
    return datetime.now(timezone.utc)


def _mobile(raw) -> str:
    from accounts.service import normalize_mobile

    return normalize_mobile(raw)


def _aware(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _copy(db, *, transfer_id: str = '', vehicle_id: str = '', qr_id: str = '') -> None:
    try:
        from vehicles import sync as vehicle_sync

        from . import sync

        if transfer_id:
            sync.import_doc(db, TRANSFERS, transfer_id)
        if vehicle_id:
            vehicle_sync.import_doc(db, 'vehicles', vehicle_id)
        if qr_id:
            vehicle_sync.import_doc(db, 'qrcodes', qr_id)
    except Exception:
        logger.exception('transfers: copy to PostgreSQL failed (worker will retry)')


def _json(transfer_id: str, data: dict) -> dict:
    return {'id': transfer_id, **{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in data.items()}}


def _verify_code(phone_national: str, code, transfer_id: str) -> None:
    """MSG91 check of the code the app sent (it was sent with POST /phone/otp/send)."""
    from api.routers.otp import _otp_code, _verify_with_msg91

    if len(phone_national) != 10:
        raise ApiError('failed-precondition', 'This number cannot receive a code.')
    ratelimit.hit(f'transfer-otp:{transfer_id}', limit=OTP_TRIES_PER_TRANSFER_15MIN, window_seconds=15 * 60,
                  message='Too many wrong codes. Request a new code in 15 minutes.')
    _verify_with_msg91(f'+91{phone_national}', _otp_code(code))


# ─── start ───────────────────────────────────────────────────────────────────
def create(db, uid: str, body: dict) -> dict:
    vehicle_id = str(body.get('vehicleId') or '').strip()
    vehicle_ref = db.collection('vehicles').document(vehicle_id) if vehicle_id else None
    vehicle_snap = vehicle_ref.get() if vehicle_ref else None
    vehicle = (vehicle_snap.to_dict() or {}) if vehicle_snap and vehicle_snap.exists else {}
    if vehicle.get('ownerId') != uid:
        raise ApiError('not-found', 'Vehicle not found.')
    to_contact = _mobile(body.get('toContact'))
    if len(to_contact) != 10 or not to_contact.isdigit():
        raise ApiError('invalid-argument', 'Enter a valid 10-digit mobile number.')
    seller = db.collection('users').document(uid).get()
    seller_contact = _mobile((seller.to_dict() or {}).get('contactNumber')) if seller.exists else ''
    if to_contact in {seller_contact, _mobile(vehicle.get('ownerContact'))}:
        raise ApiError('invalid-argument', 'You cannot transfer a vehicle to your own number.')

    buyers = list(db.collection('users').where('contactNumber', '==', to_contact).limit(1).stream())
    buyer = buyers[0] if buyers else None
    if buyer is not None and buyer.id == uid:
        raise ApiError('invalid-argument', 'You cannot transfer a vehicle to your own number.')
    to_name = str(body.get('toOwnerName') or '').strip()[:80] or \
        (str((buyer.to_dict() or {}).get('fullName') or '') if buyer else '')
    if not to_name:
        raise ApiError('invalid-argument', "Enter the buyer's name.")

    ref = db.collection(TRANSFERS).document()
    now = _now()
    doc = {
        'vehicleId': vehicle_id,
        'registrationNumber': str(vehicle.get('registrationNumber') or ''),
        'fromOwnerId': uid,
        'fromOwnerName': str(vehicle.get('ownerFullName') or (seller.to_dict() or {}).get('fullName') or ''),
        'toContact': to_contact,
        'toUserId': buyer.id if buyer else None,
        'toOwnerName': to_name,
        'status': CREATED,
        'sellerOtpVerifiedAt': None,
        'initiatedAt': now,
        'expiresAt': now + EXPIRY,
        'completedAt': None,
    }

    def run(tx):
        current = vehicle_ref.get(transaction=tx).to_dict() or {}
        if current.get('ownerId') != uid:
            raise ApiError('not-found', 'Vehicle not found.')
        pending = str(current.get('pendingTransferId') or '')
        if pending:
            other = db.collection(TRANSFERS).document(pending).get(transaction=tx)
            other_data = (other.to_dict() or {}) if other.exists else {}
            if other.exists and other_data.get('status') in ACTIVE and not _expired(other_data):
                raise ApiError('already-exists', 'A transfer is already in progress for this vehicle.',
                               extra={'transferId': pending})
        tx.set(ref, doc)
        tx.update(vehicle_ref, {'pendingTransferId': ref.id})

    firebase.run_transaction(db, run)
    _copy(db, transfer_id=ref.id, vehicle_id=vehicle_id)
    return {'transfer': _json(ref.id, doc), 'buyerHasAccount': buyer is not None}


def _expired(data: dict) -> bool:
    expires = _aware(data.get('expiresAt'))
    return expires is not None and expires < _now()


def _seller_transfer(db, uid: str, transfer_id: str):
    ref = db.collection(TRANSFERS).document(transfer_id)
    snap = ref.get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    if data.get('fromOwnerId') != uid:
        raise ApiError('not-found', 'Transfer not found.')
    return ref, data


def _seller_phone(db, data: dict) -> str:
    """The number the seller's code goes to: the vehicle's owner contact, as the app used."""
    vehicle = db.collection('vehicles').document(str(data.get('vehicleId') or '')).get()
    contact = _mobile((vehicle.to_dict() or {}).get('ownerContact')) if vehicle.exists else ''
    if not contact:
        user = db.collection('users').document(str(data.get('fromOwnerId') or '')).get()
        contact = _mobile((user.to_dict() or {}).get('contactNumber')) if user.exists else ''
    return contact


# ─── seller's code ───────────────────────────────────────────────────────────
def verify_seller(db, uid: str, transfer_id: str, code) -> dict:
    ref, data = _seller_transfer(db, uid, transfer_id)
    if data.get('status') == SELLER_VERIFIED:
        return {'transfer': _json(transfer_id, data)}
    if data.get('status') != CREATED:
        raise ApiError('failed-precondition', 'This transfer is no longer active.')
    if _expired(data):
        raise ApiError('failed-precondition', 'This transfer has expired. Start a new one.')
    _verify_code(_seller_phone(db, data), code, transfer_id)
    ref.update({'status': SELLER_VERIFIED, 'sellerOtpVerifiedAt': _now()})
    _copy(db, transfer_id=transfer_id)
    return {'transfer': _json(transfer_id, ref.get().to_dict() or {})}


# ─── buyer's code (on the seller's phone) ────────────────────────────────────
def verify_buyer(db, uid: str, transfer_id: str, code) -> dict:
    ref, data = _seller_transfer(db, uid, transfer_id)
    if data.get('status') != SELLER_VERIFIED:
        raise ApiError('failed-precondition', 'Seller has not completed verification yet.')
    if _expired(data):
        raise ApiError('failed-precondition', 'This transfer has expired. Start a new one.')
    _verify_code(_mobile(data.get('toContact')), code, transfer_id)
    if data.get('toUserId'):
        return finalize(db, transfer_id, to_uid=str(data['toUserId']), as_seller=uid)
    ref.update({'status': AWAITING_CLAIM})
    _copy(db, transfer_id=transfer_id)
    return {'transfer': _json(transfer_id, ref.get().to_dict() or {}), 'completed': False}


# ─── buyer claims after signing up ───────────────────────────────────────────
def claimable(db, uid: str) -> dict:
    user = db.collection('users').document(uid).get()
    contact = _mobile((user.to_dict() or {}).get('contactNumber')) if user.exists else ''
    if len(contact) != 10:
        return {'transfer': None}
    docs = list(db.collection(TRANSFERS).where('toContact', '==', contact)
                .where('status', '==', AWAITING_CLAIM).limit(1).stream())
    return {'transfer': _json(docs[0].id, docs[0].to_dict() or {}) if docs else None}


def claim(db, uid: str, transfer_id: str) -> dict:
    snap = db.collection(TRANSFERS).document(transfer_id).get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    if not snap.exists:
        raise ApiError('not-found', 'Transfer not found.')
    if data.get('status') == COMPLETED and data.get('toUserId') == uid:
        return {'transfer': _json(transfer_id, data), 'completed': True, 'alreadyCompleted': True}
    if data.get('status') != AWAITING_CLAIM:
        raise ApiError('failed-precondition', 'This transfer is not ready to be claimed.')
    user = db.collection('users').document(uid).get()
    contact = _mobile((user.to_dict() or {}).get('contactNumber')) if user.exists else ''
    if not contact or contact != _mobile(data.get('toContact')):
        raise ApiError('permission-denied', 'This transfer is not addressed to your registered mobile number.')
    return finalize(db, transfer_id, to_uid=uid, as_seller=None,
                    to_name=str((user.to_dict() or {}).get('fullName') or ''))


# ─── finish (one transaction) ────────────────────────────────────────────────
def finalize(db, transfer_id: str, *, to_uid: str, as_seller: str | None, to_name: str = '') -> dict:
    transfer_ref = db.collection(TRANSFERS).document(transfer_id)
    moved = {}

    def run(tx):
        snap = transfer_ref.get(transaction=tx)
        data = (snap.to_dict() or {}) if snap.exists else {}
        if not snap.exists:
            raise ApiError('not-found', 'Transfer not found.')
        if data.get('status') == COMPLETED:
            moved['already'] = True
            return
        expected = SELLER_VERIFIED if as_seller else AWAITING_CLAIM
        if data.get('status') != expected:
            raise ApiError('failed-precondition', 'This transfer is no longer active.')
        vehicle_ref = db.collection('vehicles').document(str(data.get('vehicleId') or ''))
        vehicle_snap = vehicle_ref.get(transaction=tx)
        if not vehicle_snap.exists:
            raise ApiError('not-found', 'This vehicle no longer exists.')
        vehicle = vehicle_snap.to_dict() or {}
        if vehicle.get('ownerId') != data.get('fromOwnerId'):
            raise ApiError('failed-precondition', 'This vehicle no longer belongs to the seller.')
        pending = str(vehicle.get('pendingTransferId') or '')
        if pending and pending != transfer_id:
            raise ApiError('failed-precondition', 'Another transfer is in progress for this vehicle.')
        name = to_name or str(data.get('toOwnerName') or '')
        tx.update(vehicle_ref, {
            'ownerId': to_uid, 'ownerFullName': name, 'ownerContact': _mobile(data.get('toContact')),
            'assignedFamilyMemberId': None, 'assignedFamilyMemberName': None,
            'assignedFamilyMemberContact': None, 'assignedUntil': None, 'pendingTransferId': None,
        })
        qr_id = str(vehicle.get('qrCodeId') or '').strip()
        if qr_id:
            tx.update(db.collection('qrcodes').document(qr_id), {'userID': to_uid})
        tx.update(transfer_ref, {'toUserId': to_uid, 'toOwnerName': name, 'status': COMPLETED,
                                 'completedAt': _now()})
        moved.update({'vehicle_id': vehicle_ref.id, 'qr_id': qr_id, 'data': data, 'name': name})

    firebase.run_transaction(db, run)
    if moved.get('already'):
        data = transfer_ref.get().to_dict() or {}
        return {'transfer': _json(transfer_id, data), 'completed': True, 'alreadyCompleted': True}
    _copy(db, transfer_id=transfer_id, vehicle_id=moved['vehicle_id'], qr_id=moved['qr_id'])
    _notify(db, moved['data'], to_uid, moved['name'])
    logger.info('transfer %s completed: vehicle %s to %s', transfer_id, moved['vehicle_id'], to_uid)
    return {'transfer': _json(transfer_id, transfer_ref.get().to_dict() or {}), 'completed': True}


def _notify(db, data: dict, to_uid: str, to_name: str) -> None:
    """Same two pushes as the Cloud Function. A failed push never undoes the transfer."""
    try:
        from admin_app.fcm_push import send_push_to_user

        plate = data.get('registrationNumber') or 'your vehicle'
        extra = {'type': 'vehicle_ownership_transfer', 'vehicleId': str(data.get('vehicleId') or '')}
        send_push_to_user(db, user_id=to_uid, title='Vehicle transferred to you',
                          body=f"{data.get('fromOwnerName') or 'The owner'} transferred {plate} to you on SudoTag.",
                          data=extra)
        send_push_to_user(db, user_id=str(data.get('fromOwnerId') or ''), title='Transfer completed',
                          body=f'{plate} has been transferred to {to_name}.', data=extra)
    except Exception:
        logger.exception('transfers: completion push failed')


# ─── cancel ──────────────────────────────────────────────────────────────────
def cancel(db, uid: str, transfer_id: str) -> dict:
    ref, data = _seller_transfer(db, uid, transfer_id)
    if data.get('status') == COMPLETED:
        raise ApiError('failed-precondition', 'This transfer is already complete.')
    if data.get('status') == CANCELLED:
        return {'transfer': _json(transfer_id, data)}
    vehicle_ref = db.collection('vehicles').document(str(data.get('vehicleId') or ''))

    def run(tx):
        vehicle = vehicle_ref.get(transaction=tx)
        tx.update(ref, {'status': CANCELLED})
        if vehicle.exists and (vehicle.to_dict() or {}).get('pendingTransferId') == transfer_id:
            tx.update(vehicle_ref, {'pendingTransferId': None})

    firebase.run_transaction(db, run)
    _copy(db, transfer_id=transfer_id, vehicle_id=vehicle_ref.id)
    return {'transfer': _json(transfer_id, ref.get().to_dict() or {})}
