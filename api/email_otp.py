"""Sign-in with a code sent by email — port of functions/email_otp.js
(sendEmailOtp, verifyEmailOtpAndGetToken).

Same rules and the same Firestore records (email_otps/{sha256(email)},
email_otp_ip_limits/{sha256(ip)}), so a code sent through the old Cloud
Function can be checked here and the send limits are shared:
  - 6 digits, valid 10 minutes, single use, 5 wrong tries per code;
  - one send a minute, 5 sends per email and 20 per IP an hour.

Accounts are matched on Firebase Auth's email only, never on
users/{uid}.emailAddress (users can type anything there). The email goes
out through Django's mail backend (EMAIL_* settings).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import time

from . import firebase
from .errors import ApiError

logger = logging.getLogger(__name__)

CODE_LENGTH = 6
CODE_TTL_MS = 10 * 60 * 1000
RESEND_COOLDOWN_MS = 60 * 1000
MAX_ATTEMPTS_PER_CODE = 5
RATE_WINDOW_MS = 60 * 60 * 1000
MAX_SENDS_PER_EMAIL = 5
MAX_SENDS_PER_IP = 20

OTP_COLLECTION = 'email_otps'
IP_COLLECTION = 'email_otp_ip_limits'

EMAIL_RE = re.compile(r'^[a-z0-9._%+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,}$')


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalize_email(raw) -> str | None:
    email = str(raw or '').strip().lower()
    return email if len(email) <= 254 and EMAIL_RE.match(email) else None


def _require_email(raw) -> str:
    email = normalize_email(raw)
    if not email:
        raise ApiError('invalid-argument', 'Please enter a valid email address.')
    return email


def _hash_code(code: str, salt: str) -> str:
    return _sha256(f'{salt}:{code}')


def _codes_match(code: str, record: dict) -> bool:
    return hmac.compare_digest(str(record.get('codeHash') or ''), _hash_code(code, str(record.get('salt') or '')))


def next_window(record: dict | None, now_ms: int, limit: int) -> dict | None:
    in_window = bool(record) and now_ms - int(record.get('windowStartMs') or 0) < RATE_WINDOW_MS
    count = int(record.get('sendCount') or 0) if in_window else 0
    if count >= limit:
        return None
    return {'windowStartMs': int(record['windowStartMs']) if in_window else now_ms, 'sendCount': count + 1}


def build_email(code: str) -> dict:
    minutes = CODE_TTL_MS // 60000
    return {
        'subject': f'{code} is your SudoTag sign-in code',
        'text': (f'Your SudoTag sign-in code is {code}.\n\n'
                 f'It expires in {minutes} minutes. If you did not ask for it, '
                 'you can ignore this email. Never share this code with anyone.'),
        'html': ('<div style="font-family:Arial,sans-serif;max-width:440px;margin:auto;color:#1c1c1c">'
                 '<p style="font-size:16px">Your SudoTag sign-in code is:</p>'
                 f'<p style="font-size:32px;font-weight:700;letter-spacing:8px;margin:16px 0">{code}</p>'
                 f'<p style="font-size:14px;color:#555">It expires in {minutes} minutes. '
                 'If you did not ask for it, you can ignore this email. '
                 'Never share this code with anyone.</p></div>'),
    }


def _send_mail(to: str, mail: dict) -> None:
    from django.core.mail import send_mail

    send_mail(mail['subject'], mail['text'], None, [to], html_message=mail['html'], fail_silently=False)


def _generate_code() -> str:
    return str(secrets.randbelow(10 ** CODE_LENGTH)).zfill(CODE_LENGTH)


def send_code(db, *, raw_email, ip: str, now_ms: int | None = None, code: str | None = None) -> dict:
    email = _require_email(raw_email)
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    code = code or _generate_code()
    salt = secrets.token_hex(16)
    otp_ref = db.collection(OTP_COLLECTION).document(_sha256(email))
    ip_ref = db.collection(IP_COLLECTION).document(_sha256(ip)) if ip else None

    def run(tx):
        otp_snap = otp_ref.get(transaction=tx)
        ip_snap = ip_ref.get(transaction=tx) if ip_ref else None
        record = otp_snap.to_dict() if otp_snap.exists else None
        if record and now_ms - int(record.get('lastSentMs') or 0) < RESEND_COOLDOWN_MS:
            raise ApiError('resource-exhausted', 'A code was just sent. Please wait a minute before asking again.')
        email_window = next_window(record, now_ms, MAX_SENDS_PER_EMAIL)
        ip_window = (next_window(ip_snap.to_dict() if ip_snap.exists else None, now_ms, MAX_SENDS_PER_IP)
                     if ip_ref else {})
        if not email_window or ip_window is None:
            raise ApiError('resource-exhausted', 'Too many codes requested. Please try again in an hour.')
        tx.set(otp_ref, {**email_window, 'codeHash': _hash_code(code, salt), 'salt': salt, 'attempts': 0,
                         'expiresMs': now_ms + CODE_TTL_MS, 'lastSentMs': now_ms})
        if ip_ref:
            tx.set(ip_ref, ip_window)

    firebase.run_transaction(db, run)
    try:
        _send_mail(email, build_email(code))
    except Exception as exc:
        logger.error('Email OTP delivery failed: %s', exc)
        # Nothing arrived, so the user may retry without waiting out the cooldown.
        otp_ref.update({'lastSentMs': 0, 'expiresMs': 0})
        raise ApiError('unavailable', 'We could not send the email. Please try again.')
    return {'sent': True, 'codeLength': CODE_LENGTH}


def _resolve_uid(email: str) -> str:
    auth = firebase.auth_module()
    try:
        user = auth.get_user_by_email(email)
    except auth.UserNotFoundError:
        try:
            return auth.create_user(email=email, email_verified=True).uid
        except auth.EmailAlreadyExistsError:
            # Two devices verified at once and the other one created the account.
            user = auth.get_user_by_email(email)
    if user.disabled:
        raise ApiError('permission-denied', 'This account has been disabled.')
    if not user.email_verified:
        auth.update_user(user.uid, email_verified=True)
    return user.uid


def verify_code(db, *, raw_email, raw_code, now_ms: int | None = None) -> dict:
    email = _require_email(raw_email)
    code = str(raw_code or '').strip()
    if not re.fullmatch(rf'\d{{{CODE_LENGTH}}}', code):
        raise ApiError('invalid-argument', f'Please enter the {CODE_LENGTH}-digit code.')
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    otp_ref = db.collection(OTP_COLLECTION).document(_sha256(email))

    # Returns the failure instead of raising, so the wrong-attempt count commits.
    def run(tx):
        snap = otp_ref.get(transaction=tx)
        record = snap.to_dict() if snap.exists else None
        if not record or now_ms >= int(record.get('expiresMs') or 0):
            return 'This code has expired. Please request a new one.'
        if int(record.get('attempts') or 0) >= MAX_ATTEMPTS_PER_CODE:
            return 'Too many wrong attempts. Please request a new code.'
        if not _codes_match(code, record):
            tx.update(otp_ref, {'attempts': int(record.get('attempts') or 0) + 1})
            return 'That code is incorrect. Please try again.'
        tx.update(otp_ref, {'expiresMs': 0, 'codeHash': '', 'attempts': 0})
        return None

    failure = firebase.run_transaction(db, run)
    if failure:
        raise ApiError('invalid-argument', failure)
    try:
        uid = _resolve_uid(email)
    except ApiError:
        raise
    except Exception as exc:
        logger.error('Email OTP account lookup failed: %s', exc)
        raise ApiError('internal', 'Authentication error. Please try again.')
    token = firebase.auth_module().create_custom_token(uid)
    return {'customToken': token.decode() if isinstance(token, bytes) else str(token)}
