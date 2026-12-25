"""Risk evaluation, scan sessions and the observe-only contact hook."""
from __future__ import annotations

import hashlib
import hmac
import logging
import math
import secrets
from datetime import datetime, timedelta, timezone as dt_tz

from django.conf import settings as dj_settings
from django.utils import timezone

from .models import QrProtection, ScanContact, ScanEvent, ScannerFlag, ScanSession, SecuritySettings

logger = logging.getLogger(__name__)

COOKIE_NAME = 'sdt_scan'
COOKIE_PATH = '/admin/'
DEV_COOKIE = 'sdt_dev'          # long-lived random id of this browser
DEV_COOKIE_MAX_AGE = 365 * 24 * 3600

VERIFIED = 'VERIFIED_NEARBY'
UNVERIFIED = 'UNVERIFIED'
HIGH_RISK = 'HIGH_RISK'


def _digest(value: str, size: int = 32) -> str:
    key = (dj_settings.SECRET_KEY or '').encode()
    return hmac.new(key, (value or '').encode(), hashlib.sha256).hexdigest()[:size]


def client_ip(request) -> str:
    """Right-most X-Forwarded-For entry is the one our own proxy appended; the
    left-most is client-supplied and can be forged."""
    fwd = [p.strip() for p in (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',') if p.strip()]
    return fwd[-1] if fwd else (request.META.get('REMOTE_ADDR') or 'unknown')


def ip_hash(request) -> str:
    return _digest('ip:' + client_ip(request))


def ua_hash(request) -> str:
    return _digest('ua:' + (request.META.get('HTTP_USER_AGENT') or ''))


def dev_hash(request) -> str:
    raw = request.COOKIES.get(DEV_COOKIE) or ''
    return _digest('dev:' + raw) if raw else ''


def token_hash(raw: str) -> str:
    return hashlib.sha256((raw or '').encode()).hexdigest()


def haversine_m(lat1, lng1, lat2, lng2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def load_parking(qr_id: str):
    """Saved parking spot of the vehicle behind this QR, or None. Never raises."""
    try:
        from admin_app.views import db
        qr = db.collection('qrcodes').document(qr_id).get()
        if not qr.exists:
            return None
        vehicle_id = (qr.to_dict() or {}).get('vehicleID')
        if not vehicle_id:
            return None
        veh = db.collection('vehicles').document(vehicle_id).get()
        loc = (veh.to_dict() or {}).get('parkingLocation') if veh.exists else None
        if not isinstance(loc, dict):
            return None
        lat, lng = float(loc['lat']), float(loc['lng'])
        saved = loc.get('savedAt')
        if hasattr(saved, 'timestamp'):
            saved_at = datetime.fromtimestamp(saved.timestamp(), tz=dt_tz.utc)
        elif isinstance(saved, (int, float)):
            saved_at = datetime.fromtimestamp(saved / 1000.0, tz=dt_tz.utc)
        else:
            saved_at = None
        return {'lat': lat, 'lng': lng, 'saved_at': saved_at}
    except Exception:
        return None


def parking_is_fresh(cfg: SecuritySettings, parking: dict | None) -> bool:
    saved_at = (parking or {}).get('saved_at')
    return bool(saved_at) and timezone.now() - saved_at <= timedelta(hours=cfg.parking_fresh_hours)


def evaluate(cfg: SecuritySettings, qr_id: str, ip_h: str, fix: dict | None, parking: dict | None,
             exclude_id: int | None = None):
    """Return (state, reasons, distance_m, accuracy_m). Location is a risk signal only."""
    reasons: list[str] = []
    since = timezone.now() - timedelta(minutes=10)
    recent_qs = ScanSession.objects.filter(qr_id=qr_id, ip_hash=ip_h, created_at__gte=since)
    if exclude_id:
        recent_qs = recent_qs.exclude(pk=exclude_id)
    recent = recent_qs.count()
    if recent >= cfg.velocity_limit:
        return HIGH_RISK, ['velocity'], None, None

    if not fix:
        return UNVERIFIED, ['no_location'], None, None
    accuracy = fix.get('accuracy')
    if accuracy is None or accuracy > cfg.max_accuracy_m:
        return UNVERIFIED, ['low_accuracy'], None, int(accuracy) if accuracy is not None else None
    if not parking:
        return UNVERIFIED, ['no_parking_location'], None, int(accuracy)
    saved_at = parking.get('saved_at')
    if not saved_at or timezone.now() - saved_at > timedelta(hours=cfg.parking_fresh_hours):
        return UNVERIFIED, ['parking_location_stale'], None, int(accuracy)

    dist = haversine_m(fix['lat'], fix['lng'], parking['lat'], parking['lng'])
    dist_r = int(round(dist / 10.0) * 10)
    if dist <= cfg.radius_m:
        return VERIFIED, ['nearby'], dist_r, int(accuracy)
    return UNVERIFIED, ['far_from_vehicle'], dist_r, int(accuracy)


def create_session(request, qr_id: str, fix: dict | None):
    """Create a scan session; returns (session, raw_token).

    When this visit already has a live session (the page first opens a
    location-less one, then upgrades it after the scanner taps "Verify"), the
    same session is upgraded in place and raw_token is None, so one visit is one
    session and the velocity counter is not inflated."""
    cfg = SecuritySettings.load()
    ip_h = ip_hash(request)
    parking = load_parking(qr_id)
    status, existing = check_token(request, qr_id)
    if fix and status == 'valid' and existing.ip_hash == ip_h and existing.used_at is None:
        state, reasons, dist, acc = evaluate(cfg, qr_id, ip_h, fix, parking, exclude_id=existing.pk)
        existing.state, existing.reasons = state, ','.join(reasons)
        existing.distance_m, existing.accuracy_m = dist, acc
        existing.expires_at = timezone.now() + timedelta(seconds=cfg.session_ttl_sec)
        existing.save(update_fields=['state', 'reasons', 'distance_m', 'accuracy_m', 'expires_at'])
        existing.ask_location = False
        ScanEvent.objects.create(qr_id=qr_id, kind=ScanEvent.KIND_SCAN, action='location',
                                 state=state, reasons=','.join(reasons), ip_hash=ip_h)
        return existing, None
    state, reasons, dist, acc = evaluate(cfg, qr_id, ip_h, fix, parking)
    raw = secrets.token_urlsafe(32)
    sess = ScanSession.objects.create(
        token_hash=token_hash(raw), qr_id=qr_id, state=state, reasons=','.join(reasons),
        distance_m=dist, accuracy_m=acc, ip_hash=ip_h, ua_hash=ua_hash(request), dev_hash=dev_hash(request),
        expires_at=timezone.now() + timedelta(seconds=cfg.session_ttl_sec),
    )
    ScanEvent.objects.create(qr_id=qr_id, kind=ScanEvent.KIND_SCAN, state=state,
                             reasons=','.join(reasons), ip_hash=ip_h)
    # Only ask the scanner for their location when there is a fresh parking spot to compare with.
    sess.ask_location = cfg.collect_location and parking_is_fresh(cfg, parking)
    return sess, raw


def check_token(request, qr_id: str):
    """Return (status, session). status: none | valid | expired | invalid | qr_mismatch."""
    raw = request.COOKIES.get(COOKIE_NAME) or ''
    if not raw:
        return 'none', None
    sess = ScanSession.objects.filter(token_hash=token_hash(raw)).first()
    if not sess:
        return 'invalid', None
    if sess.qr_id != qr_id:
        return 'qr_mismatch', sess
    if sess.expires_at <= timezone.now():
        return 'expired', sess
    return 'valid', sess


# Actions that need a phone-verified scanner when the owner switched verification on for the QR.
# Predefined alerts (push) and Lost Mode sightings stay open so genuine help is never blocked.
PHONE_ACTIONS = {'call', 'sms', 'mp_sms'}
# A scanner the owner reported must verify for every contact action except Lost Mode / emergency help.
FLAGGED_ACTIONS = PHONE_ACTIONS | {'push', 'mp_push'}

FLAG_TTL = {ScannerFlag.KIND_DEVICE: timedelta(days=30), ScannerFlag.KIND_IP: timedelta(days=7),
            ScannerFlag.KIND_PHONE: timedelta(days=90)}


def digits10(raw) -> str:
    d = ''.join(c for c in str(raw or '') if c.isdigit())
    if len(d) >= 12 and d.startswith('91'):
        d = d[2:]
    if len(d) == 11 and d.startswith('0'):
        d = d[1:]
    return d if len(d) == 10 else ''


def owner_for_qr(qr_id: str):
    """(owner_uid, vehicle_id) for a QR from Firestore, or ('', ''). Never raises."""
    try:
        from admin_app.views import db
        snap = db.collection('qrcodes').document(qr_id).get()
        if snap.exists:
            d = snap.to_dict() or {}
            return str(d.get('userID') or ''), str(d.get('vehicleID') or '')
        snap = db.collection('multipurpose_qrs').document(qr_id).get()
        if snap.exists:
            d = snap.to_dict() or {}
            return str(d.get('userID') or ''), ''
    except Exception:
        logger.exception('scan_security owner lookup failed')
    return '', ''


def qr_for_vehicle(vehicle_id: str) -> str:
    """The QR id attached to a vehicle, or ''. Never raises."""
    try:
        from admin_app.views import db
        for d in db.collection('qrcodes').where('vehicleID', '==', vehicle_id).limit(1).stream():
            return d.id
    except Exception:
        logger.exception('scan_security qr lookup failed')
    return ''


def attach_signed_in(request) -> None:
    """Recognise a signed-in app caller from `Authorization: Bearer <Firebase ID token>`.

    Sets request.sdt_signed_in / sdt_signed_in_phone (the token's verified phone, or '').
    A missing or invalid token just means "not signed in"."""
    if getattr(request, 'sdt_signed_in', False):
        return
    header = (request.META.get('HTTP_AUTHORIZATION') or '').strip()
    if not header.lower().startswith('bearer '):
        return
    try:
        from api import firebase
        claims = firebase.verify_id_token(header[7:].strip())
    except Exception:
        return
    request.sdt_signed_in = True
    request.sdt_signed_in_phone = digits10(claims.get('phone_number'))


def flag_scanner(owner_uid: str, contact: ScanContact) -> int:
    """Flag the scanner behind this contact on its QR. Returns how many flags were set."""
    n = 0
    for kind, value in ((ScannerFlag.KIND_DEVICE, contact.dev_hash), (ScannerFlag.KIND_IP, contact.ip_hash),
                        (ScannerFlag.KIND_PHONE, contact.verified_phone)):
        if not value:
            continue
        ScannerFlag.objects.update_or_create(
            qr_id=contact.qr_id, kind=kind, value=value,
            defaults={'owner_uid': owner_uid, 'contact_id': contact.pk,
                      'expires_at': timezone.now() + FLAG_TTL[kind]},
        )
        n += 1
    return n


def unflag_contact(owner_uid: str, contact: ScanContact) -> None:
    ScannerFlag.objects.filter(owner_uid=owner_uid, qr_id=contact.qr_id, contact_id=contact.pk).delete()


def flag_level(qr_id: str, ip_h: str, dev_h: str, phone: str = '') -> str:
    """'' (normal), 'flagged' (device/network was reported) or 'blocked' (a verified number was reported)."""
    now = timezone.now()
    q = ScannerFlag.objects.filter(qr_id=qr_id, expires_at__gt=now)
    if phone and q.filter(kind=ScannerFlag.KIND_PHONE, value=phone).exists():
        return 'blocked'
    keys = []
    if dev_h:
        keys.append((ScannerFlag.KIND_DEVICE, dev_h))
    if ip_h:
        keys.append((ScannerFlag.KIND_IP, ip_h))
    for kind, value in keys:
        if q.filter(kind=kind, value=value).exists():
            return 'flagged'
    return ''


def scanner_level(request, qr_id: str, sess=None) -> str:
    phone = (sess.verified_phone if sess is not None else '') or getattr(request, 'sdt_signed_in_phone', '')
    return flag_level(qr_id, ip_hash(request), dev_hash(request), phone)


def phone_required(qr_id: str) -> bool:
    return QrProtection.objects.filter(qr_id=qr_id, require_phone_verify=True).exists()


def record_contact(request, qr_id: str, action: str, *, verified_phone: str = '', state: str = '') -> ScanContact:
    owner_uid, vehicle_id = owner_for_qr(qr_id)
    return ScanContact.objects.create(
        qr_id=qr_id, vehicle_id=vehicle_id, owner_uid=owner_uid, action=str(action or '')[:30],
        state=state, verified_phone=verified_phone, ip_hash=ip_hash(request), dev_hash=dev_hash(request),
    )


def observe_contact(request, qr_id: str, action: str) -> None:
    """Log one contact attempt for the owner's Scan Activity and for the security log.

    Never changes the response and never raises."""
    try:
        cfg = SecuritySettings.load()
        if not cfg.enabled:
            return
        attach_signed_in(request)
        qr_id = str(qr_id or '').strip()[:64]
        status, sess = check_token(request, qr_id)
        state = sess.state if sess else ''
        would_block = status != 'valid' or state == HIGH_RISK
        ScanEvent.objects.create(
            qr_id=qr_id, kind=ScanEvent.KIND_CONTACT, action=str(action or '')[:30],
            state=state, token_status=status, would_block=would_block, ip_hash=ip_hash(request),
        )
        phone = sess.verified_phone if (sess and status == 'valid') else ''
        phone = getattr(request, 'sdt_signed_in_phone', '') or phone   # signed-in app caller
        record_contact(request, qr_id, action, verified_phone=phone, state=state)
    except Exception:
        logger.exception('scan_security observe_contact failed')


RESTRICTED_MSG = "For the vehicle owner's privacy, this contact request has been restricted."
VERIFY_MSG = ('The vehicle owner has asked you to verify your mobile number first. '
              'Verify your number and try again.')


def _restricted(request, qr_id: str, action: str, msg: str, error_type: str):
    from django.http import JsonResponse
    latest = ScanContact.objects.filter(qr_id=qr_id, ip_hash=ip_hash(request), action=action).first()
    if latest:
        latest.blocked = True
        latest.save(update_fields=['blocked'])
    return JsonResponse({'status': 'error', 'error': msg, 'message': msg, 'error_type': error_type}, status=403)


def phone_gate(request, qr_id: str, action: str, caller_phone: str | None = None):
    """Applies only to a scanner the owner reported, or to a QR whose owner switched
    verification on. Every other scanner uses the QR exactly as before.

    Returns a 403 JsonResponse when the scanner must verify their mobile number
    first (or is blocked), else None. Fails open on internal errors so a fault
    here can never take contact down for every QR."""
    try:
        qr_id = str(qr_id or '').strip()[:64]
        if action not in FLAGGED_ACTIONS or not SecuritySettings.load().enabled:
            return None
        attach_signed_in(request)
        status, sess = check_token(request, qr_id)
        level = scanner_level(request, qr_id, sess if status == 'valid' else None)
        if level == 'blocked':
            return _restricted(request, qr_id, action, RESTRICTED_MSG, 'contact_restricted')
        needs = (action in PHONE_ACTIONS and phone_required(qr_id)) or (level == 'flagged')
        if not needs:
            return None
        msg = None
        if getattr(request, 'sdt_signed_in', False):
            # Signed-in app scanner: their Firebase phone sign-in is the verification.
            sp = getattr(request, 'sdt_signed_in_phone', '')
            if not sp:
                msg = VERIFY_MSG.replace('Verify your number', 'Sign in with your mobile number')
            elif caller_phone is not None and digits10(caller_phone) != sp:
                msg = 'Calls must use the mobile number you signed in with.'
        elif status != 'valid' or not sess.verified_phone:
            msg = VERIFY_MSG
        elif caller_phone is not None and digits10(caller_phone) != sess.verified_phone:
            msg = 'Use the mobile number you verified for this contact.'
        if msg is None:
            return None
        return _restricted(request, qr_id, action, msg, 'phone_verification_required')
    except Exception:
        logger.exception('scan_security phone_gate failed (allowing)')
        return None


def gate_signed_in(request, qr_id: str, action: str, caller) -> None:
    """Signed-in app scanners already have a verified phone (Firebase phone sign-in)."""
    from api.errors import ApiError
    try:
        if action not in FLAGGED_ACTIONS or not qr_id:
            return
        phone = digits10(getattr(caller, 'phone_number', ''))
        level = flag_level(qr_id, ip_hash(request), dev_hash(request), phone)
        if level == 'blocked':
            raise ApiError('permission-denied', RESTRICTED_MSG)
        needs = (action in PHONE_ACTIONS and phone_required(qr_id)) or level == 'flagged'
    except ApiError:
        raise
    except Exception:
        logger.exception('scan_security gate_signed_in failed (allowing)')
        return
    if needs and not phone:
        raise ApiError('failed-precondition', VERIFY_MSG.replace('Verify your number', 'Sign in with your mobile number'))


def purge_old(retention_days: int | None = None) -> tuple[int, int]:
    cfg = SecuritySettings.load()
    days = retention_days if retention_days is not None else cfg.retention_days
    cut = timezone.now() - timedelta(days=days)
    ScanContact.objects.filter(created_at__lt=cut).delete()
    ScannerFlag.objects.filter(expires_at__lt=timezone.now()).delete()
    ev = ScanEvent.objects.filter(created_at__lt=cut).delete()[0]
    se = ScanSession.objects.filter(created_at__lt=cut).delete()[0]
    return ev, se
