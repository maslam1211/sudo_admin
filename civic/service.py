"""CivicSense through the API — port of functions/civic_sense.js
(createCivicReport, withdrawCivicReport, respondCivicOwnerAlert,
setCivicLeaderboardVisibility, civicEvidenceCleanup).

Same privacy model, documents and rules as the Cloud Functions:
  civic_reports/{id}          reporter-readable, never owner data
  civic_reports_private/{id}  admin-only: owner match, push state, flags
  civic_owner_alerts/{id}     owner-readable, never reporter data
The reporter gets the same answer whether or not the plate matched a
SudoTag vehicle. Points, stats and admin decisions reuse
admin_app.civic_admin (already a port of the same file).

Change from the Cloud Functions: evidence photos are private files on this
server (`stored:<id>`, see civic.evidence) instead of Firebase Storage.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
from datetime import datetime, timedelta, timezone

from admin_app import civic_admin as ca
from api.errors import ApiError

from . import evidence

logger = logging.getLogger(__name__)

TERMS_VERSION = '1.0.0'

CATEGORIES = {'wrong_parking', 'road_obstruction', 'footpath_blocking', 'emergency_access',
              'driveway_blocking', 'abandoned_vehicle', 'other'}
CATEGORY_PHRASES = {
    'wrong_parking': 'may be parked where it blocks others',
    'road_obstruction': 'may be obstructing traffic',
    'footpath_blocking': 'may be blocking a footpath',
    'emergency_access': 'may be blocking emergency access',
    'driveway_blocking': 'may be blocking a driveway or gate',
    'abandoned_vehicle': 'may have been left unattended',
    'other': 'may need your attention',
}
LIMITS = {
    'max_evidence': 3, 'max_description': 500, 'max_address': 200, 'max_landmark': 100,
    'max_dispute_reason': 300, 'reports_per_day': 5, 'same_plate_per_day': 2, 'abuse_plate_count_7d': 3,
    'duplicate_radius_m': 100, 'duplicate_window_ms': 30 * 60 * 1000,
    'push_gap_per_vehicle_ms': 30 * 60 * 1000, 'pushes_per_vehicle_per_day': 3,
    'evidence_retention_ms': 30 * 24 * 60 * 60 * 1000, 'evidence_after_close_ms': 7 * 24 * 60 * 60 * 1000,
}
DAY_MS = 24 * 60 * 60 * 1000
WEEK_MS = 7 * DAY_MS

SUBMITTED, RESOLVED, WITHDRAWN = 'submitted', 'resolved', 'withdrawn'
TERMINAL = {'resolved', 'rejected', 'duplicate', 'withdrawn'}
OWNER_OPEN, OWNER_ACK, OWNER_RESOLVED, OWNER_DISPUTED = 'new', 'acknowledged', 'resolved', 'disputed'

ID_ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
GEOHASH_BASE32 = '0123456789bcdefghjkmnpqrstuvwxyz'


def _fs():
    from firebase_admin import firestore

    return firestore


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _at(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


# ─── pure helpers (civic_sense.js) ───────────────────────────────────────────
def normalise_plate(raw) -> str | None:
    if raw is None:
        return None
    plate = re.sub(r'[^A-Z0-9]', '', str(raw).upper())
    return plate if 6 <= len(plate) <= 11 else None


def mask_plate(raw) -> str:
    plate = re.sub(r'[^A-Z0-9]', '', str(raw or '').upper())
    if len(plate) < 6:
        return '••••'
    return f"{plate[:4]}{'•' * max(2, len(plate) - 6)}{plate[-2:]}"


def safe_description(raw) -> str | None:
    s = ca.clean_text(raw, 300)
    if not s:
        return None
    s = re.sub(r'https?://\S+|www\.\S+', '[link removed]', s, flags=re.I)
    s = re.sub(r'[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}', '[email removed]', s, flags=re.I)
    s = re.sub(r'(?:\+?\d[\d\s-]{8,}\d)', '[number removed]', s).strip()
    return s or None


def valid_lat_lng(lat, lng) -> bool:
    return (isinstance(lat, (int, float)) and isinstance(lng, (int, float)) and not isinstance(lat, bool)
            and math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180
            and not (lat == 0 and lng == 0))


def distance_m(a: dict, b: dict) -> float:
    r = 6371000
    d_lat, d_lng = math.radians(b['lat'] - a['lat']), math.radians(b['lng'] - a['lng'])
    h = math.sin(d_lat / 2) ** 2 + math.cos(math.radians(a['lat'])) * math.cos(math.radians(b['lat'])) \
        * math.sin(d_lng / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def geohash(lat: float, lng: float, precision: int = 7) -> str:
    idx, bit, even, out = 0, 0, True, ''
    lat_r, lng_r = [-90.0, 90.0], [-180.0, 180.0]
    while len(out) < precision:
        rng, val = (lng_r, lng) if even else (lat_r, lat)
        mid = (rng[0] + rng[1]) / 2
        if val >= mid:
            idx, rng[0] = idx * 2 + 1, mid
        else:
            idx, rng[1] = idx * 2, mid
        even = not even
        bit += 1
        if bit == 5:
            out += GEOHASH_BASE32[idx]
            bit, idx = 0, 0
    return out


def new_report_id() -> str:
    return 'CS-' + ''.join(ID_ALPHABET[b % len(ID_ALPHABET)] for b in secrets.token_bytes(6))


def report_doc_id(uid: str, client_request_id: str) -> str:
    return hashlib.sha256(f'{uid}:{client_request_id}'.encode()).hexdigest()[:24]


def validate_submission(data: dict, uid: str) -> dict:
    d = data if isinstance(data, dict) else {}
    request_id = str(d.get('clientRequestId') or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9-]{8,64}', request_id):
        raise ApiError('invalid-argument', 'Invalid request. Please try again.')
    category = str(d.get('category') or '').strip()
    if category not in CATEGORIES:
        raise ApiError('invalid-argument', 'Choose what kind of issue this is.')
    loc = d.get('location') if isinstance(d.get('location'), dict) else {}
    try:
        lat, lng = float(loc.get('lat')), float(loc.get('lng'))
    except (TypeError, ValueError):
        lat = lng = float('nan')
    if not valid_lat_lng(lat, lng):
        raise ApiError('invalid-argument', 'Add the location of the vehicle.')
    try:
        accuracy = float(loc.get('accuracyM'))
        accuracy = min(accuracy, 100000.0) if math.isfinite(accuracy) and accuracy >= 0 else None
    except (TypeError, ValueError):
        accuracy = None

    ids = d.get('evidenceIds') if isinstance(d.get('evidenceIds'), list) else []
    if not ids:
        raise ApiError('invalid-argument', 'Add at least one photo.')
    if len(ids) > LIMITS['max_evidence']:
        raise ApiError('invalid-argument', f"You can add up to {LIMITS['max_evidence']} photos.")
    paths = []
    for file_id in ids:
        if not evidence.owned_upload(str(file_id), uid, request_id):
            raise ApiError('invalid-argument', 'A photo could not be verified. Please add it again.')
        path = evidence.stored_path(str(file_id))
        if path not in paths:
            paths.append(path)

    plate = None
    if d.get('vehicleNumber') is not None and str(d.get('vehicleNumber')).strip():
        plate = normalise_plate(d.get('vehicleNumber'))
        if not plate:
            raise ApiError('invalid-argument', 'That vehicle number does not look right.')
    if str(d.get('termsVersion') or '') != TERMS_VERSION:
        raise ApiError('invalid-argument', 'Please accept the latest CivicSense terms.')
    return {
        'clientRequestId': request_id, 'category': category,
        'location': {'lat': lat, 'lng': lng, 'accuracyM': accuracy}, 'evidencePaths': paths,
        'description': ca.clean_text(d.get('description'), LIMITS['max_description']),
        'vehicleNumber': plate,
        'address': ca.clean_text(d.get('address'), LIMITS['max_address']),
        'landmark': ca.clean_text(d.get('landmark'), LIMITS['max_landmark']),
    }


def check_reporter_limits(recent, s: dict, now_ms: int) -> dict:
    rows = [r for r in (recent if isinstance(recent, list) else [])
            if isinstance(r, dict) and isinstance(r.get('at'), (int, float)) and now_ms - r['at'] < WEEK_MS]
    last_day = [r for r in rows if now_ms - r['at'] < DAY_MS]
    if len(last_day) >= LIMITS['reports_per_day']:
        return {'error': "You have reached today's report limit. Please try again tomorrow."}
    here = {'lat': s['location']['lat'], 'lng': s['location']['lng']}
    for r in rows:
        same = r.get('plate') == s['vehicleNumber'] if s['vehicleNumber'] else \
            (not r.get('plate') and r.get('category') == s['category'])
        if (now_ms - r['at'] < LIMITS['duplicate_window_ms'] and same and isinstance(r.get('lat'), (int, float))
                and distance_m(here, {'lat': r['lat'], 'lng': r['lng']}) <= LIMITS['duplicate_radius_m']):
            return {'error': 'You already reported this a few minutes ago.'}
    abuse = False
    if s['vehicleNumber']:
        if len([r for r in last_day if r.get('plate') == s['vehicleNumber']]) >= LIMITS['same_plate_per_day']:
            return {'error': 'You have already reported this vehicle today.'}
        abuse = len([r for r in rows if r.get('plate') == s['vehicleNumber']]) + 1 >= LIMITS['abuse_plate_count_7d']
    nxt = (rows + [{'at': now_ms, 'plate': s['vehicleNumber'] or None, 'category': s['category'],
                    'lat': here['lat'], 'lng': here['lng']}])[-50:]
    return {'recent': nxt, 'abuseSuspected': abuse}


def check_vehicle_push(state, now_ms: int) -> tuple[bool, dict]:
    s = state if isinstance(state, dict) else {}
    day = _at(now_ms).strftime('%Y-%m-%d')
    count = int(s.get('dayCount') or 0) if s.get('dayKey') == day else 0
    if now_ms - int(s.get('lastPushAt') or 0) < LIMITS['push_gap_per_vehicle_ms']:
        return False, s
    if count >= LIMITS['pushes_per_vehicle_per_day']:
        return False, s
    return True, {'dayKey': day, 'dayCount': count + 1, 'lastPushAt': now_ms}


def next_owner_status(current: str, action: str) -> str | None:
    if current == OWNER_DISPUTED:
        return None
    if action == 'acknowledge':
        return OWNER_ACK if current == OWNER_OPEN else None
    if action == 'resolve':
        return OWNER_RESOLVED if current in (OWNER_OPEN, OWNER_ACK) else None
    if action == 'dispute':
        return OWNER_DISPUTED
    return None


def public_name_from(full_name) -> str | None:
    parts = re.sub(r"[^\w\s.'-]|\d|_", '', str(full_name or '')).split()
    if not parts:
        return None
    initial = f' {parts[-1][0].upper()}.' if len(parts) > 1 else ''
    return f'{parts[0][:20]}{initial}'


def owner_push_copy(category: str, masked: str, address: str | None) -> tuple[str, str]:
    phrase = CATEGORY_PHRASES.get(category, CATEGORY_PHRASES['other'])
    where = f" near {address.split(',')[0].strip()}" if address else ''
    return ('CivicSense alert',
            f'A community member reported that your vehicle ({masked}) {phrase}{where}. '
            'Please check if it needs to be moved.')


# ─── writes ──────────────────────────────────────────────────────────────────
def _refresh(db, report_doc_id_value: str) -> None:
    try:
        from . import sync

        sync.refresh_report(db, report_doc_id_value)
    except Exception:
        logger.exception('civic: copy of report %s failed (worker will retry)', report_doc_id_value)


def _log_action(db, doc_id: str, uid: str, role: str, action: str, note) -> None:
    try:
        db.collection('civic_report_actions').add({'reportDocId': doc_id, 'actorUid': uid, 'actorRole': role,
                                                   'action': action, 'note': note or None,
                                                   'at': _fs().SERVER_TIMESTAMP})
    except Exception as exc:
        logger.error('civic action log failed: %s', exc)


def _find_vehicle(db, plate: str) -> dict:
    vehicles = db.collection('vehicles')
    docs = list(vehicles.where('registrationNumber', '==', plate).limit(2).stream())
    if not docs:
        docs = list(vehicles.where('vehicle_number', '==', plate).limit(2).stream())
    if len(docs) != 1:
        return {'status': 'none' if not docs else 'ambiguous'}
    owner = str((docs[0].to_dict() or {}).get('ownerId') or '').strip()
    return {'status': 'matched', 'vehicleId': docs[0].id, 'ownerId': owner} if owner else {'status': 'none'}


def _notify_owner(db, *, owner: str, vehicle_id: str, alert_id: str, doc_id: str, category: str, masked: str,
                  address) -> str:
    from social import push

    user = db.collection('users').document(owner).get()
    settings = db.collection('users').document(owner).collection('user-settings').document(owner).get()
    if not push._flag((settings.to_dict() or {}).get('enablePushNotification') if settings.exists else None, True):
        return 'skipped_pref'
    if not str(((user.to_dict() or {}) if user.exists else {}).get('fcmToken') or '').strip():
        return 'skipped_no_token'
    throttle = db.collection('civic_vehicle_push').document(vehicle_id)

    def run(tx):
        snap = throttle.get(transaction=tx)
        allowed, nxt = check_vehicle_push(snap.to_dict() if snap.exists else {}, _now_ms())
        if allowed:
            tx.set(throttle, nxt)
        return allowed

    if not ca._run_tx(db, run):
        return 'skipped_rate'
    title, body = owner_push_copy(category, masked, address)
    try:
        sent = push.send_to_user(db, owner, title, body,
                                 {'type': 'civic_alert', 'alertId': alert_id, 'reportDocId': doc_id})
        return 'failed' if sent.get('success') is False else 'sent'
    except Exception as exc:
        logger.error('civic push failed: %s', exc)
        return 'failed'


def create_report(db, uid: str, body: dict) -> dict:
    s = validate_submission(body, uid)
    user = db.collection('users').document(uid).get()
    if str(((user.to_dict() or {}) if user.exists else {}).get('civicTermsAcceptedVersion') or '') != TERMS_VERSION:
        raise ApiError('failed-precondition', 'Please accept the CivicSense terms first.')
    doc_id = report_doc_id(uid, s['clientRequestId'])
    report_ref = db.collection('civic_reports').document(doc_id)
    existing = report_ref.get()
    if existing.exists:
        return {'reportId': (existing.to_dict() or {}).get('reportId'), 'docId': doc_id, 'status': SUBMITTED}

    now_ms = _now_ms()
    limit_ref = db.collection('civic_rate_limits').document(uid)

    def limits(tx):
        snap = limit_ref.get(transaction=tx)
        data = snap.to_dict() if snap.exists else {}
        res = check_reporter_limits(data.get('recent'), s, now_ms)
        if res.get('error'):
            return res
        tx.set(limit_ref, {'recent': res['recent'], 'firstReportAt': data.get('firstReportAt') or now_ms,
                           'updatedAt': _fs().SERVER_TIMESTAMP}, merge=True)
        return {**res, 'firstReport': not snap.exists}

    limit = ca._run_tx(db, limits)
    if limit.get('error'):
        raise ApiError('resource-exhausted', limit['error'])

    report_id = new_report_id()
    masked = mask_plate(s['vehicleNumber']) if s['vehicleNumber'] else None
    loc = s['location']
    report_ref.set({
        'reportId': report_id, 'clientRequestId': s['clientRequestId'], 'reporterUid': uid,
        'category': s['category'], 'description': s['description'], 'vehicleNumber': s['vehicleNumber'],
        'vehicleNumberMasked': masked,
        'location': {**loc, 'geohash': geohash(loc['lat'], loc['lng'], 7)},
        'address': s['address'], 'landmark': s['landmark'], 'evidencePaths': s['evidencePaths'],
        'status': SUBMITTED, 'timeline': [{'status': SUBMITTED, 'at': _at(now_ms), 'note': None}],
        'resolutionNote': None, 'createdAt': _fs().SERVER_TIMESTAMP, 'updatedAt': _fs().SERVER_TIMESTAMP,
        'evidenceDeleteAfter': _at(now_ms + LIMITS['evidence_retention_ms']),
    })

    priv = {
        'reportId': report_id, 'reporterUid': uid, 'vehicleId': None, 'ownerUid': None, 'alertId': None,
        'matchStatus': 'none' if s['vehicleNumber'] else 'no_plate',
        'ownerNotificationStatus': 'not_applicable', 'ownerStatus': None,
        'abuseSuspected': limit.get('abuseSuspected') is True, 'disputed': False,
        'createdAt': _fs().SERVER_TIMESTAMP, 'updatedAt': _fs().SERVER_TIMESTAMP,
    }
    try:
        if s['vehicleNumber']:
            match = _find_vehicle(db, s['vehicleNumber'])
            priv['matchStatus'] = match['status']
            if match['status'] == 'matched' and match['ownerId'] != uid:
                alert_ref = db.collection('civic_owner_alerts').document(doc_id)
                alert_ref.set({
                    'reportDocId': doc_id, 'reportId': report_id, 'ownerUid': match['ownerId'],
                    'vehicleId': match['vehicleId'], 'vehicleNumberMasked': masked, 'category': s['category'],
                    'descriptionSafe': safe_description(s['description']), 'address': s['address'],
                    'reportedAt': _fs().SERVER_TIMESTAMP, 'ownerStatus': OWNER_OPEN, 'disputeReason': None,
                    'updatedAt': _fs().SERVER_TIMESTAMP,
                })
                priv.update({'vehicleId': match['vehicleId'], 'ownerUid': match['ownerId'],
                             'alertId': alert_ref.id, 'ownerStatus': OWNER_OPEN})
                priv['ownerNotificationStatus'] = 'skipped_abuse' if priv['abuseSuspected'] else _notify_owner(
                    db, owner=match['ownerId'], vehicle_id=match['vehicleId'], alert_id=alert_ref.id, doc_id=doc_id,
                    category=s['category'], masked=masked, address=s['address'])
            elif match['status'] == 'matched':
                priv['matchStatus'] = 'self'
    except Exception:
        logger.exception('civic owner match failed')
        priv['ownerNotificationStatus'] = 'failed'
    db.collection('civic_reports_private').document(doc_id).set(priv)
    ca._bump_stats(db, {'totalReports': 1, **({'activeReporters': 1} if limit.get('firstReport') else {})})
    _log_action(db, doc_id, uid, 'reporter', 'create', None)
    _refresh(db, doc_id)
    # Identical answer whether or not a SudoTag owner was found.
    return {'reportId': report_id, 'docId': doc_id, 'status': SUBMITTED}


def withdraw_report(db, uid: str, doc_id: str) -> dict:
    doc_id = str(doc_id or '').strip()
    if not doc_id:
        raise ApiError('invalid-argument', 'Missing report.')
    ref = db.collection('civic_reports').document(doc_id)
    priv_ref = db.collection('civic_reports_private').document(doc_id)

    def run(tx):
        snap, priv = ref.get(transaction=tx), priv_ref.get(transaction=tx)
        data = snap.to_dict() or {} if snap.exists else {}
        if not snap.exists or data.get('reporterUid') != uid:
            raise ApiError('not-found', 'This report could not be found.')
        if data.get('status') != SUBMITTED:
            raise ApiError('failed-precondition', 'This report can no longer be withdrawn.')
        now_ms = _now_ms()
        tx.update(ref, {
            'status': WITHDRAWN,
            'timeline': _fs().ArrayUnion([{'status': WITHDRAWN, 'at': _at(now_ms), 'note': None}]),
            'updatedAt': _fs().SERVER_TIMESTAMP,
            'evidenceDeleteAfter': _at(now_ms + LIMITS['evidence_after_close_ms']),
        })
        alert_id = (priv.to_dict() or {}).get('alertId') if priv.exists else None
        if alert_id:
            tx.update(db.collection('civic_owner_alerts').document(alert_id), {
                'ownerStatus': OWNER_RESOLVED, 'closedReason': 'withdrawn', 'updatedAt': _fs().SERVER_TIMESTAMP})
            tx.update(priv_ref, {'ownerStatus': OWNER_RESOLVED, 'updatedAt': _fs().SERVER_TIMESTAMP})

    ca._run_tx(db, run)
    _log_action(db, doc_id, uid, 'reporter', 'withdraw', None)
    _refresh(db, doc_id)
    return {'ok': True}


def respond_owner_alert(db, uid: str, body: dict) -> dict:
    alert_id = str(body.get('alertId') or '').strip()
    action = str(body.get('action') or '').strip()
    if not alert_id or action not in ('acknowledge', 'resolve', 'dispute'):
        raise ApiError('invalid-argument', 'Unknown action.')
    reason = ca.clean_text(body.get('reason'), LIMITS['max_dispute_reason']) if action == 'dispute' else None
    if action == 'dispute' and not reason:
        raise ApiError('invalid-argument', 'Tell us why this alert is incorrect.')
    alert_ref = db.collection('civic_owner_alerts').document(alert_id)

    def run(tx):
        snap = alert_ref.get(transaction=tx)
        alert = snap.to_dict() or {} if snap.exists else {}
        if not snap.exists or alert.get('ownerUid') != uid:
            raise ApiError('not-found', 'This alert could not be found.')
        current = alert.get('ownerStatus') or OWNER_OPEN
        nxt = next_owner_status(current, action)
        if not nxt:
            raise ApiError('failed-precondition', 'This alert has already been updated.')
        doc_id = alert.get('reportDocId') or alert_id
        report_ref = db.collection('civic_reports').document(doc_id)
        priv_ref = db.collection('civic_reports_private').document(doc_id)
        report_snap, priv_snap = report_ref.get(transaction=tx), priv_ref.get(transaction=tx)
        report = report_snap.to_dict() or {} if report_snap.exists else {}
        tx.update(alert_ref, {'ownerStatus': nxt, **({'disputeReason': reason} if reason else {}),
                              'updatedAt': _fs().SERVER_TIMESTAMP})
        tx.set(priv_ref, {'ownerStatus': nxt,
                          **({'disputed': True, 'disputeReason': reason} if nxt == OWNER_DISPUTED else {}),
                          'updatedAt': _fs().SERVER_TIMESTAMP}, merge=True)
        report_open = report_snap.exists and report.get('status') not in TERMINAL
        if nxt == OWNER_RESOLVED and report_open:
            now_ms = _now_ms()
            tx.update(report_ref, {
                'status': RESOLVED, 'resolutionNote': 'Marked as resolved.',
                'timeline': _fs().ArrayUnion([{'status': RESOLVED, 'at': _at(now_ms), 'note': None}]),
                'updatedAt': _fs().SERVER_TIMESTAMP,
                'evidenceDeleteAfter': _at(now_ms + LIMITS['evidence_after_close_ms']),
            })
        reported_at = alert.get('reportedAt')
        return {'current': current, 'next': nxt, 'docId': doc_id, 'reportOpen': report_open,
                'reporterUid': report.get('reporterUid'),
                'abuse': priv_snap.exists and (priv_snap.to_dict() or {}).get('abuseSuspected') is True,
                'reportedAtMs': int(reported_at.timestamp() * 1000) if hasattr(reported_at, 'timestamp') else None}

    r = ca._run_tx(db, run)
    responded = r['current'] == OWNER_OPEN and r['next'] in (OWNER_ACK, OWNER_RESOLVED)
    if responded:
        fast = r['reportedAtMs'] is not None and _now_ms() - r['reportedAtMs'] <= ca.POINTS['fast_response_ms']
        ca.award_points(db, uid, r['docId'], 'owner_response',
                        ca.POINTS['owner_fast_response'] if fast else ca.POINTS['owner_response'])
    if r['next'] == OWNER_RESOLVED and r['reportOpen'] and not r['abuse']:
        ca.award_points(db, r['reporterUid'], r['docId'], 'report_resolved', ca.POINTS['report_resolved'])
    stats = {}
    if responded:
        stats['ownerAcknowledgements'] = 1
    if r['next'] == OWNER_RESOLVED and r['reportOpen']:
        stats['resolvedReports'] = 1
    if stats:
        ca._bump_stats(db, stats)
    _log_action(db, r['docId'], uid, 'owner', action, reason)
    _refresh(db, r['docId'])
    return {'ok': True, 'ownerStatus': r['next']}


def set_leaderboard_visibility(db, uid: str, visible: bool) -> dict:
    public_name = None
    if visible:
        user = db.collection('users').document(uid).get()
        public_name = public_name_from(((user.to_dict() or {}) if user.exists else {}).get('fullName'))
        if not public_name:
            raise ApiError('failed-precondition', 'Add your name in your profile first.')
    points_ref = db.collection(ca.POINTS_COLL).document(uid)

    def run(tx):
        snap = points_ref.get(transaction=tx)
        prev = (snap.to_dict() or {}) if snap.exists else {}
        if visible and prev.get('nameHiddenByAdmin') is True:
            raise ApiError('permission-denied',
                           "Your name can't be shown on the leaderboard. Contact SudoTag support.")
        nxt, _ = ca.apply_points(prev, 0, ca._now())
        ca._write_points(db, tx, uid, prev, nxt, show=visible, public_name=public_name)

    ca._run_tx(db, run)
    try:
        from . import sync

        sync.refresh_member(db, uid)
    except Exception:
        logger.exception('civic: copy of member %s failed (worker will retry)', uid)
    return {'ok': True, 'visible': visible, 'publicName': public_name}


def reporter_evidence(db, uid: str, doc_id: str, index: int) -> tuple[bytes, str]:
    snap = db.collection('civic_reports').document(str(doc_id)).get()
    report = snap.to_dict() or {} if snap.exists else {}
    paths = report.get('evidencePaths') or []
    if not snap.exists or report.get('reporterUid') != uid or not 0 <= index < len(paths):
        raise ApiError('not-found', 'Photo not found.')
    try:
        return evidence.read(paths[index])
    except evidence.EvidenceMissing:
        raise ApiError('not-found', 'Photo not found.')


def cleanup_evidence(db, *, limit: int = 200, now: datetime | None = None) -> int:
    """civicEvidenceCleanup: remove photos of reports past evidenceDeleteAfter."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    now = now or datetime.now(timezone.utc)
    query = db.collection('civic_reports').where(filter=FieldFilter('evidenceDeleteAfter', '<=', now)).limit(limit)
    cleared = 0
    for snap in query.stream():
        for path in (snap.to_dict() or {}).get('evidencePaths') or []:
            evidence.delete(str(path))
        db.collection('civic_reports').document(snap.id).update({
            'evidencePaths': [], 'evidenceDeleted': True, 'evidenceDeleteAfter': None,
            'updatedAt': _fs().SERVER_TIMESTAMP})
        _refresh(db, snap.id)
        cleared += 1
    return cleared


CLEANUP_EVERY = timedelta(days=1)
