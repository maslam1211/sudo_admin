"""Phase 4c batch A writes: vehicle scans, parking spots, document expiry,
fleets and fleet drivers.

Ports of vehicle_scan_store.dart, parking_spot_store.dart,
vehicle_document_store.dart (expiry) and fleet_store.dart, with the checks
the Firestore rules make plus a few they could not: a scan's owner is taken
from the vehicle, not from the scanner's app, and a fleet's plan limits and
expiry come from the plan table, not from the app. Every write goes to
Firestore (still read by the app's live lists, Cloud Functions and the
admin panel) and is copied to PostgreSQL at once.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from api.errors import ApiError

from . import sync

logger = logging.getLogger(__name__)

NOTIFICATION_STATUSES = {'pending', 'sent', 'failed', 'skipped'}
RESOLUTION_STATUSES = {'open', 'resolved', 'dismissed'}
SCANNER_FIELDS = {'reportedIssue', 'notificationStatus', 'notificationType', 'notificationDeliveryId',
                  'approxLocation'}
MAX_PARKING_IMAGES = 5

# functions/fleet_subscriptions.js FLEET_PLANS (limits; prices live in the Cloud Function / settings)
FLEET_PLANS = {
    'starter': {'vehicleLimit': 10, 'driverLimit': 10},
    'business': {'vehicleLimit': 50, 'driverLimit': 50},
    'enterprise': {'vehicleLimit': 200, 'driverLimit': 200},
}
MAX_DRIVERS_HARD = 500


def _fs():
    from firebase_admin import firestore

    return firestore


def _now():
    return datetime.now(timezone.utc)


def _copy(db, collection: str, doc_id: str) -> None:
    try:
        sync.import_doc(db, collection, doc_id)
    except Exception:
        logger.exception('activity: copy of %s/%s failed (worker will retry)', collection, doc_id)


def _json(doc_id: str, data: dict) -> dict:
    return {'id': doc_id, **{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in data.items()}}


def _read(db, collection: str, doc_id: str) -> dict:
    snap = db.collection(collection).document(doc_id).get()
    return _json(doc_id, snap.to_dict() or {}) if snap.exists else {'id': doc_id}


def _mobile(raw) -> str:
    from accounts.service import normalize_mobile

    return normalize_mobile(raw)


def _short(value, n) -> str:
    return str(value or '').strip()[:n]


# ─── vehicle scans ───────────────────────────────────────────────────────────
def create_scan(db, uid: str, body: dict) -> dict:
    """The scanner records a scan of someone's vehicle. The owner comes from
    the vehicle document, never from the request."""
    vehicle_id = _short(body.get('vehicleId'), 128)
    if not vehicle_id:
        raise ApiError('invalid-argument', 'Missing vehicle.')
    vehicle = db.collection('vehicles').document(vehicle_id).get()
    if not vehicle.exists:
        raise ApiError('not-found', 'Vehicle not found.')
    v = vehicle.to_dict() or {}
    doc = {
        'vehicleId': vehicle_id,
        'ownerId': str(v.get('ownerId') or ''),
        'scannerId': uid,
        'scannedAt': _now(),
        'notificationStatus': _status(body.get('notificationStatus') or 'pending', NOTIFICATION_STATUSES),
        'resolutionStatus': 'open',
        'ownerAcknowledged': False,
    }
    for key, n in (('scannerName', 80), ('reportedIssue', 500), ('notificationDeliveryId', 128),
                   ('notificationType', 40)):
        value = _short(body.get(key), n)
        if value:
            doc[key] = value
    plate = _short(body.get('registrationNumber') or v.get('registrationNumber'), 32)
    if plate:
        doc['registrationNumber'] = plate
    _, ref = db.collection('vehicle_scans').add(doc)
    _copy(db, 'vehicle_scans', ref.id)
    return _read(db, 'vehicle_scans', ref.id)


def _status(value, allowed) -> str:
    value = str(value or '').strip().lower()
    if value not in allowed:
        raise ApiError('invalid-argument', 'Unknown status.')
    return value


def update_scan(db, uid: str, scan_id: str, body: dict) -> dict:
    """Scanner: issue, notification fields, location, reopen.
    Owner: acknowledge, resolve / dismiss / reopen."""
    ref = db.collection('vehicle_scans').document(scan_id)
    snap = ref.get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    is_owner, is_scanner = data.get('ownerId') == uid, data.get('scannerId') == uid
    if not snap.exists or not (is_owner or is_scanner):
        raise ApiError('not-found', 'Scan not found.')
    patch: dict = {}
    delete = _fs().DELETE_FIELD

    asked = set(body) & (SCANNER_FIELDS | {'resolutionStatus', 'ownerAcknowledged'})
    if (asked & SCANNER_FIELDS) and not is_scanner:
        raise ApiError('permission-denied', 'Only the person who scanned can change this.')
    if 'ownerAcknowledged' in body and not is_owner:
        raise ApiError('permission-denied', 'Only the vehicle owner can acknowledge this.')

    if body.get('reportedIssue') is not None:
        patch['reportedIssue'] = _short(body['reportedIssue'], 500)
    if body.get('notificationStatus') is not None:
        patch['notificationStatus'] = _status(body['notificationStatus'], NOTIFICATION_STATUSES)
    for key, n in (('notificationType', 40), ('notificationDeliveryId', 128), ('approxLocation', 200)):
        if body.get(key) is not None:
            patch[key] = _short(body[key], n)

    if body.get('resolutionStatus') is not None:
        status = _status(body['resolutionStatus'], RESOLUTION_STATUSES)
        if status != 'open' and not is_owner:
            raise ApiError('permission-denied', 'Only the vehicle owner can close this.')
        patch['resolutionStatus'] = status
        if status == 'open':
            patch.update({'resolvedAt': delete, 'resolvedBy': delete})
        else:
            patch.update({'resolvedAt': _now(), 'resolvedBy': uid})

    if 'ownerAcknowledged' in body:
        ack = body['ownerAcknowledged'] is True
        patch['ownerAcknowledged'] = ack
        patch['ownerAcknowledgedAt'] = _now() if ack else delete

    if patch:
        ref.set(patch, merge=True)
        _copy(db, 'vehicle_scans', scan_id)
    return _read(db, 'vehicle_scans', scan_id)


# ─── parking spots ───────────────────────────────────────────────────────────
def _coordinate(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ApiError('invalid-argument', f'Invalid {name}.')
    return float(value)


def create_parking_spot(db, uid: str, body: dict) -> dict:
    images = body.get('imageUrls') or []
    if not isinstance(images, list) or any(not str(u).startswith('https://') for u in images):
        raise ApiError('invalid-argument', 'Photo links must start with https://')
    doc = {
        'userId': uid,
        'vehicleNumber': _short(body.get('vehicleNumber'), 32),
        'notes': _short(body.get('notes'), 1000),
        'imageUrls': [str(u)[:1000] for u in images[:MAX_PARKING_IMAGES]],
        'latitude': _coordinate(body.get('latitude'), -90, 90, 'location'),
        'longitude': _coordinate(body.get('longitude'), -180, 180, 'location'),
        'createdAt': _now(),
    }
    _, ref = db.collection('parking_spots').add(doc)
    _copy(db, 'parking_spots', ref.id)
    return _read(db, 'parking_spots', ref.id)


def delete_parking_spot(db, uid: str, spot_id: str) -> dict:
    ref = db.collection('parking_spots').document(spot_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('userId') != uid:
        raise ApiError('not-found', 'Parking spot not found.')
    ref.delete()
    _copy(db, 'parking_spots', spot_id)
    return {'deleted': True}


# ─── vehicle documents (expiry; upload/delete are in api/routers/documents.py) ─
def set_document_expiry(db, uid: str, document_id: str, expiry) -> dict:
    ref = db.collection('vehicleDocuments').document(document_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('userId') != uid:
        raise ApiError('not-found', 'Document not found.')
    try:
        when = datetime.fromisoformat(str(expiry).replace('Z', '+00:00'))
    except ValueError:
        raise ApiError('invalid-argument', 'Invalid expiry date.')
    ref.update({'expiryDate': when if when.tzinfo else when.replace(tzinfo=timezone.utc)})
    _copy(db, 'vehicleDocuments', document_id)
    return _read(db, 'vehicleDocuments', document_id)


# ─── fleets ──────────────────────────────────────────────────────────────────
def _own_fleet(db, uid: str, fleet_id: str):
    ref = db.collection('fleets').document(fleet_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('ownerId') != uid:
        raise ApiError('not-found', 'Fleet not found.')
    return ref, snap.to_dict() or {}


def activate_fleet(db, uid: str, body: dict) -> dict:
    """FleetStore.activateFree. The app activates fleets without payment today;
    the server keeps that, but the plan's limits and the expiry come from
    the plan table, not from the request."""
    plan_id = str(body.get('planId') or '')
    if plan_id not in FLEET_PLANS:
        raise ApiError('invalid-argument', 'Unknown fleet plan.')
    cycle = 'yearly' if body.get('billingCycle') == 'yearly' else 'monthly'
    name = _short(body.get('name'), 80)
    if len(name) < 2:
        raise ApiError('invalid-argument', 'Enter your company or fleet name.')
    gstin = _short(body.get('gstin'), 20).upper()
    data = {
        'ownerId': uid, 'name': name, 'planId': plan_id, 'billingCycle': cycle,
        'subscriptionStatus': 'active',
        'subscriptionExpiresAt': _now() + timedelta(days=365 if cycle == 'yearly' else 30),
        **FLEET_PLANS[plan_id],
        'updatedAt': _fs().SERVER_TIMESTAMP,
    }
    if gstin:
        data['gstin'] = gstin
    fleet_id = str(body.get('fleetId') or '').strip()
    if not fleet_id:
        # One fleet per owner (the app shows the first): reuse it if it exists.
        existing = list(db.collection('fleets').where('ownerId', '==', uid).limit(1).stream())
        fleet_id = existing[0].id if existing else ''
    if fleet_id:
        ref, _ = _own_fleet(db, uid, fleet_id)
        ref.set({**data, 'gstin': gstin or _fs().DELETE_FIELD}, merge=True)
    else:
        ref = db.collection('fleets').document()
        ref.set({**data, 'createdAt': _fs().SERVER_TIMESTAMP})
    _copy(db, 'fleets', ref.id)
    return _read(db, 'fleets', ref.id)


def update_fleet(db, uid: str, fleet_id: str, body: dict) -> dict:
    ref, _ = _own_fleet(db, uid, fleet_id)
    name = _short(body.get('name'), 80)
    if len(name) < 2:
        raise ApiError('invalid-argument', 'Enter your company or fleet name.')
    ref.update({'name': name, 'gstin': _short(body.get('gstin'), 20).upper() or None,
                'city': _short(body.get('city'), 100) or None})
    _copy(db, 'fleets', fleet_id)
    return _read(db, 'fleets', fleet_id)


def _driver_doc(uid: str, fleet_id: str, body: dict, created_at=None) -> dict:
    name = _short(body.get('name'), 80)
    if not name:
        raise ApiError('invalid-argument', 'Enter the driver name.')
    phone = _mobile(body.get('contactNumber'))
    if len(phone) != 10 or not phone.isdigit():
        raise ApiError('invalid-argument', 'Please enter a valid 10-digit mobile number.')
    doc = {'fleetId': fleet_id, 'ownerId': uid, 'name': name, 'contactNumber': phone,
           'createdAt': created_at or _now()}
    note = _short(body.get('note'), 500)
    if note:
        doc['note'] = note
    return doc


def add_driver(db, uid: str, fleet_id: str, body: dict) -> dict:
    _, fleet = _own_fleet(db, uid, fleet_id)
    limit = min(int(fleet.get('driverLimit') or 0) or MAX_DRIVERS_HARD, MAX_DRIVERS_HARD)
    count = len(list(db.collection('fleet_drivers').where('ownerId', '==', uid).where('fleetId', '==', fleet_id)
                     .stream()))
    if count >= limit:
        raise ApiError('resource-exhausted', f'Your plan allows up to {limit} drivers.')
    _, ref = db.collection('fleet_drivers').add(_driver_doc(uid, fleet_id, body))
    _copy(db, 'fleet_drivers', ref.id)
    return _read(db, 'fleet_drivers', ref.id)


def _own_driver(db, uid: str, driver_id: str):
    ref = db.collection('fleet_drivers').document(driver_id)
    snap = ref.get()
    if not snap.exists or (snap.to_dict() or {}).get('ownerId') != uid:
        raise ApiError('not-found', 'Driver not found.')
    return ref, snap.to_dict() or {}


def update_driver(db, uid: str, driver_id: str, body: dict) -> dict:
    ref, current = _own_driver(db, uid, driver_id)
    doc = _driver_doc(uid, current.get('fleetId') or '', body, created_at=current.get('createdAt'))
    if 'note' not in doc:
        doc['note'] = _fs().DELETE_FIELD
    ref.update(doc)
    _copy(db, 'fleet_drivers', driver_id)
    return _read(db, 'fleet_drivers', driver_id)


def delete_driver(db, uid: str, driver_id: str) -> dict:
    ref, _ = _own_driver(db, uid, driver_id)
    ref.delete()
    _copy(db, 'fleet_drivers', driver_id)
    return {'deleted': True}
