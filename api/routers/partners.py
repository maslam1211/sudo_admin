"""Partner Programme (app) — replaces the Cloud Functions applyForPartner,
updatePartnerPayout, choosePartnerTarget, requestPartnerWithdrawal and
checkPartnerCode. Money rules: partners.engine.

    POST /api/v1/partners/apply              {name, phone, city, acceptedTerms}
    PUT  /api/v1/partners/me/payout          {method: upi|bank, upiId? | accountName, accountNumber, ifsc}
    POST /api/v1/partners/me/target          {key}
    POST /api/v1/partners/me/withdrawals     {amount}
    POST /api/v1/partners/check-code         {code}   public
    POST /api/v1/partners/me/activation-passcode   {passcode}           (was setPartnerActivationPasscode)
    POST /api/v1/partners/activation-claims        {qrId, partnerId, passcode}  customer  (was claimActivationCommission)
"""

from __future__ import annotations

import json

from ninja import Router

from partners import activation, engine

from .. import firebase, ratelimit
from ..errors import ApiError
from ..security import client_ip, firebase_auth

router = Router(tags=['partners'], auth=firebase_auth)
public_router = Router(tags=['partners'])

WRITES_PER_UID_HOUR = 60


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
    ratelimit.hit(f'partner-write:{uid}', limit=WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


@router.post('/partners/apply')
def apply(request):
    return engine.apply(firebase.firestore_db(), _write(request), _body(request))


@router.put('/partners/me/payout')
def payout(request):
    return engine.update_payout(firebase.firestore_db(), _write(request), _body(request))


@router.post('/partners/me/target')
def target(request):
    return engine.choose_target(firebase.firestore_db(), _write(request), _body(request).get('key'))


@router.post('/partners/me/withdrawals')
def withdraw(request):
    return engine.request_withdrawal(firebase.firestore_db(), _write(request), _body(request).get('amount'))


@public_router.post('/partners/check-code')
def check_code(request):
    ip = client_ip(request)
    if ip:
        ratelimit.hit(f'partner-code:{ip}', limit=120, window_seconds=3600)
    return engine.check_code(firebase.firestore_db(), _body(request).get('code'))


@router.post('/partners/me/activation-passcode')
def activation_passcode(request):
    return activation.set_passcode(firebase.firestore_db(), _write(request), _body(request).get('passcode'))


@router.post('/partners/activation-claims')
def activation_claim(request):
    uid = request.auth.uid
    ratelimit.hit(f'partner-claim:{uid}', limit=20, window_seconds=3600,
                  message='Too many tries. Please try again later.')
    return activation.claim(firebase.firestore_db(), uid, _body(request))
