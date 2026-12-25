import json
import logging
import re
import secrets
import time
from datetime import timedelta

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import service
from .models import SecuritySettings

logger = logging.getLogger(__name__)

_QR_RE = re.compile(r'^[A-Za-z0-9_\-]{3,64}$')

MESSAGES = {
    service.VERIFIED: 'Location verified. You can now contact the vehicle owner.',
    service.UNVERIFIED: "We couldn't verify that you're near this vehicle. Some contact options may be restricted.",
    service.HIGH_RISK: "For the vehicle owner's privacy, this contact request has been restricted.",
}


def _fix_from(body):
    try:
        lat, lng = float(body.get('lat')), float(body.get('lng'))
        acc = float(body.get('accuracy'))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or acc < 0:
        return None
    ts = body.get('ts')
    try:
        if ts is not None and abs(time.time() * 1000 - float(ts)) > 120_000:
            return None  # stale or clock-skewed fix is not trusted
    except (TypeError, ValueError):
        return None
    return {'lat': lat, 'lng': lng, 'accuracy': acc}


@csrf_exempt
@require_POST
def scan_session(request):
    """Public. Creates a short-lived scan session; it only classifies, never contacts anyone."""
    cfg = SecuritySettings.load()
    if not cfg.enabled:
        return JsonResponse({'status': 'disabled'})
    try:
        body = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    qr_id = str(body.get('qr_id') or '').strip()
    if not _QR_RE.match(qr_id):
        return JsonResponse({'status': 'error'}, status=400)
    fix = _fix_from(body) if cfg.collect_location else None
    dev = request.COOKIES.get(service.DEV_COOKIE) or ''
    if not dev:
        dev = secrets.token_urlsafe(16)
        request.COOKIES = {**request.COOKIES, service.DEV_COOKIE: dev}   # so this session records it
    sess, raw = service.create_session(request, qr_id, fix)
    level = service.scanner_level(request, qr_id, sess)
    resp = JsonResponse({
        'status': 'ok', 'mode': cfg.mode, 'state': sess.state, 'verified': sess.state == service.VERIFIED,
        'message': MESSAGES[sess.state], 'ttl': cfg.session_ttl_sec,
        'ask_location': bool(getattr(sess, 'ask_location', False)),
        'phone_verify_required': level != '' or service.phone_required(qr_id),
        'phone_verified': bool(sess.verified_phone),
        'restricted': level == 'blocked',
    })
    resp.set_cookie(service.DEV_COOKIE, dev, max_age=service.DEV_COOKIE_MAX_AGE, httponly=True,
                    samesite='Lax', secure=request.is_secure(), path=service.COOKIE_PATH)
    if raw:
        resp.set_cookie(service.COOKIE_NAME, raw, max_age=cfg.session_ttl_sec, httponly=True,
                        samesite='Lax', secure=request.is_secure(), path=service.COOKIE_PATH)
    return resp


def _json_body(request):
    try:
        body = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return {}
    return body if isinstance(body, dict) else {}


def _live_session(request):
    """The scanner's current session (any QR), or None."""
    from .models import ScanSession
    raw = request.COOKIES.get(service.COOKIE_NAME) or ''
    if not raw:
        return None
    sess = ScanSession.objects.filter(token_hash=service.token_hash(raw)).first()
    if not sess or sess.expires_at <= timezone.now():
        return None
    return sess


def _limited(key, limit, window):
    """True when this event is over its limit (shared across workers)."""
    from api import ratelimit
    from api.errors import ApiError
    try:
        ratelimit.hit(key, limit=limit, window_seconds=window)
        return False
    except ApiError:
        return True


def _err(msg, status):
    return JsonResponse({'status': 'error', 'message': msg}, status=status)


@csrf_exempt
@require_POST
def phone_send(request):
    """Send a code to the scanner's mobile number. Needs a live scan session."""
    from admin_app import msg91_otp
    sess = _live_session(request)
    if not sess:
        return _err('Please scan the QR again.', 401)
    # Only a scanner who actually has to verify may request a code; otherwise this
    # endpoint would be a free way to text any number.
    if not (service.phone_required(sess.qr_id) or service.scanner_level(request, sess.qr_id, sess)):
        return _err('Verification is not needed for this QR.', 403)
    err, e164 = msg91_otp.phone_to_msg91_e164(_json_body(request).get('phone'))
    if err:
        return _err(err, 400)
    if (_limited(f'ssphone:send:{e164}:15m', 3, 900) or _limited(f'ssphone:send:{e164}:day', 6, 86400)
            or _limited(f'ssphone:send:ip:{sess.ip_hash}', 10, 3600) or _limited(f'ssphone:send:sess:{sess.pk}', 4, 3600)):
        return _err('Too many codes requested. Please wait a few minutes and try again.', 429)
    try:
        msg91_otp.send_otp(e164)
    except Exception:
        logger.warning('scan phone otp send failed', exc_info=True)
        return _err('Could not send the code. Please try again.', 502)
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@require_POST
def phone_verify(request):
    """Check the code; on success this scan session becomes phone-verified."""
    from admin_app import msg91_otp
    sess = _live_session(request)
    if not sess:
        return _err('Please scan the QR again.', 401)
    body = _json_body(request)
    err, e164 = msg91_otp.phone_to_msg91_e164(body.get('phone'))
    otp = str(body.get('otp') or '').strip()
    if err or not otp.isdigit() or not (4 <= len(otp) <= 8):
        return _err('Enter the code we sent you.', 400)
    if _limited(f'ssphone:verify:sess:{sess.pk}', 6, 900) or _limited(f'ssphone:verify:{e164}', 8, 900):
        return _err('Too many attempts. Please wait a few minutes and try again.', 429)
    try:
        msg91_otp.verify_otp(e164, otp)
    except Exception:
        return _err('That code is not right. Please check it and try again.', 400)
    cfg = SecuritySettings.load()
    sess.verified_phone = e164[-10:]
    sess.phone_verified_at = timezone.now()
    sess.expires_at = timezone.now() + timedelta(seconds=cfg.verified_session_ttl_sec)
    sess.save(update_fields=['verified_phone', 'phone_verified_at', 'expires_at'])
    restricted = service.flag_level(sess.qr_id, sess.ip_hash, sess.dev_hash, sess.verified_phone) == 'blocked'
    resp = JsonResponse({'status': 'ok', 'phone_verified': True, 'restricted': restricted})
    raw = request.COOKIES.get(service.COOKIE_NAME)
    resp.set_cookie(service.COOKIE_NAME, raw, max_age=cfg.verified_session_ttl_sec, httponly=True,
                    samesite='Lax', secure=request.is_secure(), path=service.COOKIE_PATH)
    return resp
