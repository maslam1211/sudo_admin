"""Partner activation commission — port of functions/partner_activation.js
(setPartnerActivationPasscode, claimActivationCommission,
onPartnerActivationClaimCreated).

An approved partner who activates a tag for a customer earns the normal
per-tag commission when the customer's app sends the Partner ID + the
partner's private passcode. Same rules as the Cloud Function:
  - passcode 4–6 digits, stored only as salted PBKDF2-SHA256 in
    partnerSecrets/{uid} (same format, so existing passcodes keep working);
    5 wrong tries lock it for 30 minutes;
  - one activation commission per tag ever (partnerCommissions/act_<col>_<qrId]);
  - the tag must be the customer's, activated within 24 hours;
  - never on the partner's own tag, never when the same partner already
    earned on this tag's sale;
  - starts `approved` with the hold running; partners.engine releases it.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import re
import secrets

from api import firebase

from . import engine
from .engine import (DAY_MS, PartnerError, _fs, _load_config, _ms, _rupees, _ts, normalize_code,
                     normalize_phone)

logger = logging.getLogger(__name__)

PBKDF2_ITERATIONS = 120000
MAX_FAILED_ATTEMPTS = 5
LOCK_MS = 30 * 60 * 1000
CLAIM_WINDOW_MS = DAY_MS
QR_COLLECTIONS = ('qrcodes', 'multipurpose_qrs')
WRONG_CODE = 'Partner ID or passcode is wrong.'


def validate_passcode(raw) -> str:
    if isinstance(raw, bool):
        raw = ''
    s = raw.strip() if isinstance(raw, str) else (str(raw) if isinstance(raw, (int, float)) else '')
    if not re.fullmatch(r'\d{4,6}', s):
        raise PartnerError('invalid-argument', 'The passcode must be 4 to 6 digits.')
    if re.fullmatch(r'(\d)\1+', s) or s in '0123456789' or s in '9876543210':
        raise PartnerError('invalid-argument',
                           'Choose a passcode that is harder to guess than repeated or running digits.')
    return s


def hash_passcode(passcode: str, salt_hex: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    return hashlib.pbkdf2_hmac('sha256', passcode.encode(), bytes.fromhex(salt_hex), iterations, 32).hex()


def new_secret(passcode: str, salt_hex: str | None = None) -> dict:
    salt_hex = salt_hex or secrets.token_hex(16)
    return {'algo': 'pbkdf2-sha256', 'iterations': PBKDF2_ITERATIONS, 'salt': salt_hex,
            'hash': hash_passcode(passcode, salt_hex), 'failedAttempts': 0, 'lockedUntilMs': 0}


def passcode_matches(secret, passcode) -> bool:
    if not secret or not secret.get('hash') or not secret.get('salt') or not isinstance(passcode, str):
        return False
    got = hash_passcode(passcode, secret['salt'], int(secret.get('iterations') or PBKDF2_ITERATIONS))
    return hmac.compare_digest(got, str(secret['hash']))


def plan_passcode_attempt(secret, passcode: str, now_ms: int) -> dict:
    if not secret or not secret.get('hash'):
        raise PartnerError('failed-precondition', 'This partner has not set an activation passcode yet.')
    locked_until = int(secret.get('lockedUntilMs') or 0)
    if locked_until > now_ms:
        mins = math.ceil((locked_until - now_ms) / 60000)
        raise PartnerError('resource-exhausted', f"Too many wrong tries. Try again in {mins} minute{'' if mins == 1 else 's'}.")
    if passcode_matches(secret, passcode):
        return {'ok': True, 'update': {'failedAttempts': 0, 'lockedUntilMs': 0}}
    failed = int(secret.get('failedAttempts') or 0) + 1
    if failed >= MAX_FAILED_ATTEMPTS:
        return {'ok': False, 'update': {'failedAttempts': 0, 'lockedUntilMs': now_ms + LOCK_MS}}
    return {'ok': False, 'update': {'failedAttempts': failed}}


def plan_activation_commission(*, existing, qr, partner, partner_uid, customer_uid, customer_phone, config,
                               now_ms, sale_already_paid) -> dict:
    if not config['enabled']:
        raise PartnerError('failed-precondition', 'The partner programme is paused right now.')
    if existing:
        raise PartnerError('already-exists', 'This tag has already earned a partner commission.')
    if not qr or qr.get('isAssigned') is not True or not customer_uid or qr.get('userID') != customer_uid:
        raise PartnerError('failed-precondition', 'Activate the tag first, then add the partner code.')
    assigned = qr.get('assignedAtMs')
    if assigned is None or now_ms - assigned > CLAIM_WINDOW_MS:
        raise PartnerError('failed-precondition', 'A partner code can only be added within 24 hours of activating the tag.')
    if not partner or partner.get('status') != 'approved' or not partner.get('partnerId'):
        raise PartnerError('failed-precondition', 'This partner account is not active.')
    a, b = normalize_phone(customer_phone), normalize_phone(partner.get('phone'))
    if partner_uid == customer_uid or (a and b and a == b):
        raise PartnerError('permission-denied', 'Partners cannot earn commission on their own tags.')
    if sale_already_paid:
        raise PartnerError('already-exists', 'You already earned commission when this tag was sold.')
    amount = int(config['commissionPerTag'] or 0)
    if amount <= 0:
        raise PartnerError('failed-precondition', 'Commission is not set up right now.')
    return {'commission': {'status': 'approved', 'quantity': 1, 'amount': amount, 'ratePerTag': amount,
                           'createdAtMs': now_ms, 'deliveredAtMs': now_ms,
                           'availableAtMs': now_ms + int(config['holdDays'] * DAY_MS)},
            'walletDelta': {'pending': amount, 'available': 0},
            'statsDelta': {'pendingTags': 1, 'activatedTags': 1}}


def commission_id_for(collection: str, qr_id: str) -> str:
    return f'act_{collection}_{qr_id}'


def clean_qr_id(raw) -> str:
    s = raw.strip() if isinstance(raw, str) else ''
    return s if s and len(s) <= 128 and '/' not in s else ''


def _find_qr(db, qr_id: str):
    for col in QR_COLLECTIONS:
        snap = db.collection(col).document(qr_id).get()
        if snap.exists:
            return col
    return None


def _sale_already_paid(db, qr_id: str, partner_uid: str) -> bool:
    for order in db.collection('orders').where('qrId', '==', qr_id).limit(10).stream():
        c = db.collection('partnerCommissions').document(order.id).get()
        data = c.to_dict() or {} if c.exists else {}
        if c.exists and data.get('partnerUid') == partner_uid and data.get('status') != 'reversed':
            return True
    return False


def _resolve_partner(db, raw) -> dict:
    code = normalize_code(raw)
    if not code:
        raise PartnerError('invalid-argument', WRONG_CODE)
    snap = db.collection('partnerCodes').document(code).get()
    if not snap.exists or (snap.to_dict() or {}).get('active') is not True:
        raise PartnerError('not-found', WRONG_CODE)
    return {'code': code, 'uid': (snap.to_dict() or {}).get('uid')}


def _check_passcode(db, partner_uid: str, passcode: str) -> None:
    ref = db.collection('partnerSecrets').document(partner_uid)

    # Returns the result instead of raising, so a wrong try is stored.
    def run(tx):
        snap = ref.get(transaction=tx)
        result = plan_passcode_attempt(snap.to_dict() if snap.exists else None, passcode, engine._now_ms())
        tx.set(ref, {**result['update'], 'updatedAt': _fs().SERVER_TIMESTAMP}, merge=True)
        return result

    if not firebase.run_transaction(db, run)['ok']:
        raise PartnerError('permission-denied', WRONG_CODE)


def book(db, *, col: str, qr_id: str, partner_uid: str, partner_code, customer_uid: str, source: str,
         actor) -> dict:
    commission_ref = db.collection('partnerCommissions').document(commission_id_for(col, qr_id))
    qr_ref = db.collection(col).document(qr_id)
    partner_ref = db.collection('partners').document(partner_uid)
    user_ref = db.collection('users').document(customer_uid)
    sale_paid = _sale_already_paid(db, qr_id, partner_uid)
    booked = {}

    def run(tx):
        booked.clear()
        comm, qr_snap = commission_ref.get(transaction=tx), qr_ref.get(transaction=tx)
        p_snap, u_snap = partner_ref.get(transaction=tx), user_ref.get(transaction=tx)
        qr = qr_snap.to_dict() if qr_snap.exists else None
        partner = p_snap.to_dict() if p_snap.exists else None
        user = u_snap.to_dict() or {} if u_snap.exists else {}
        config = _load_config(db, tx)
        plan = plan_activation_commission(
            existing=comm.to_dict() if comm.exists else None,
            qr={**qr, 'assignedAtMs': _ms(qr.get('assignedAt'))} if qr else None,
            partner=partner, partner_uid=partner_uid, customer_uid=customer_uid,
            customer_phone=user.get('contactNumber') or user.get('mobileNumber') or '',
            config=config, now_ms=engine._now_ms(), sale_already_paid=sale_paid)
        c = plan['commission']
        tx.set(commission_ref, {
            'status': c['status'], 'quantity': c['quantity'], 'amount': c['amount'], 'ratePerTag': c['ratePerTag'],
            'deliveredAt': _ts(c['deliveredAtMs']), 'availableAt': _ts(c['availableAtMs']),
            'source': 'activation', 'activationVia': source, 'activatedBy': actor or None, 'qrId': qr_id,
            'qrCollection': col, 'customerUid': customer_uid, 'orderId': None, 'partnerUid': partner_uid,
            'partnerId': partner['partnerId'], 'partnerCode': partner_code,
            'createdAt': _fs().SERVER_TIMESTAMP, 'updatedAt': _fs().SERVER_TIMESTAMP,
        })
        update = {'updatedAt': _fs().SERVER_TIMESTAMP}
        for k, v in plan['walletDelta'].items():
            if v:
                update[f'wallet.{k}'] = _fs().Increment(v)
        for k, v in plan['statsDelta'].items():
            if v:
                update[f'stats.{k}'] = _fs().Increment(v)
        tx.update(partner_ref, update)
        tx.set(qr_ref, {'partnerId': partner['partnerId'], 'partnerActivatedAt': _fs().SERVER_TIMESTAMP}, merge=True)
        booked.update({'amount': c['amount'], 'holdDays': config['holdDays']})

    firebase.run_transaction(db, run)
    hold = booked['holdDays']
    hold_text = int(hold) if float(hold).is_integer() else hold
    engine._push(db, partner_uid, 'Tag activated with your code 🎉',
          f"{_rupees(booked['amount'])} commission added — it becomes withdrawable after {hold_text} days.", 'activation')
    engine._refresh(db, partner_uid, commission_id=commission_id_for(col, qr_id))
    return booked


def set_passcode(db, uid: str, raw) -> dict:
    passcode = validate_passcode(raw)
    ref = db.collection('partners').document(uid)
    snap = ref.get()
    partner = snap.to_dict() if snap.exists else None
    if not partner or partner.get('status') != 'approved' or not partner.get('partnerId'):
        raise PartnerError('failed-precondition', 'Only approved partners can set an activation passcode.')

    def run(tx):
        tx.set(db.collection('partnerSecrets').document(uid), {**new_secret(passcode),
                                                              'updatedAt': _fs().SERVER_TIMESTAMP})
        tx.update(ref, {'hasActivationPasscode': True, 'activationPasscodeSetAt': _fs().SERVER_TIMESTAMP,
                        'updatedAt': _fs().SERVER_TIMESTAMP})

    firebase.run_transaction(db, run)
    engine._refresh(db, uid)
    return {'ok': True}


def claim(db, customer_uid: str, data: dict) -> dict:
    qr_id = clean_qr_id(data.get('qrId'))
    if not qr_id:
        raise PartnerError('invalid-argument', 'Missing tag.')
    raw = data.get('passcode')
    passcode = raw.strip() if isinstance(raw, str) else str(raw or '')
    if not re.fullmatch(r'\d{4,6}', passcode):
        raise PartnerError('invalid-argument', WRONG_CODE)
    partner = _resolve_partner(db, data.get('partnerId'))
    col = _find_qr(db, qr_id)
    if not col:
        raise PartnerError('not-found', 'Tag not found.')
    _check_passcode(db, partner['uid'], passcode)
    booked = book(db, col=col, qr_id=qr_id, partner_uid=partner['uid'], partner_code=partner['code'],
                  customer_uid=customer_uid, source='app', actor=customer_uid)
    return {'ok': True, 'amount': booked['amount'], 'partnerId': partner['code']}


def process_claim(db, claim_id: str) -> str:
    """onPartnerActivationClaimCreated for one claim (status 'new')."""
    ref = db.collection('partnerActivationClaims').document(claim_id)
    snap = ref.get()
    c = snap.to_dict() or {} if snap.exists else {}
    if not snap.exists or (c.get('status') and c.get('status') != 'new'):
        return 'none'
    col = c.get('qrCollection') if c.get('qrCollection') in QR_COLLECTIONS else None
    qr_id = clean_qr_id(c.get('qrId'))
    try:
        if not col or not qr_id or not c.get('partnerUid') or not c.get('customerUid'):
            raise PartnerError('invalid-argument', 'Incomplete claim.')
        booked = book(db, col=col, qr_id=qr_id, partner_uid=c['partnerUid'], partner_code=c.get('partnerId'),
                      customer_uid=c['customerUid'], source='admin', actor=c.get('adminEmail') or 'admin')
        ref.update({'status': 'booked', 'amount': booked['amount'], 'processedAt': _fs().SERVER_TIMESTAMP})
        return 'booked'
    except PartnerError as exc:
        ref.update({'status': 'rejected', 'reason': exc.message, 'processedAt': _fs().SERVER_TIMESTAMP})
        return 'rejected'
    except Exception:
        logger.exception('activation claim %s failed', claim_id)
        ref.update({'status': 'rejected', 'reason': 'Could not book the commission.',
                    'processedAt': _fs().SERVER_TIMESTAMP})
        return 'rejected'


def sweep_claims(db) -> int:
    from google.cloud.firestore_v1.base_query import FieldFilter

    done = 0
    for snap in db.collection('partnerActivationClaims').where(filter=FieldFilter('status', '==', 'new')).stream():
        if process_claim(db, snap.id) != 'none':
            done += 1
    return done
