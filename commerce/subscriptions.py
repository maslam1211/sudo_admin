"""Paid plans: scan / transfer products and fleet plans.

Port of functions/product_subscriptions.js and functions/fleet_subscriptions.js
(createProductSubscriptionOrder, confirmProductSubscription,
createFleetSubscriptionOrder, confirmFleetSubscription).

Same rules as the Cloud Functions:
  - prices come from web_checkout_settings/default, falling back to the
    tables below; the app never sends an amount;
  - the payment is checked against Razorpay (captured/authorized, INR, the
    right order, the full amount) and claimed once, under the same purpose
    keys the Cloud Functions use, so one payment can't pay twice across the
    old and new paths.

Added here: the Razorpay order must have been created for this user and this
product/plan (its notes say so), and the Razorpay webhook can finish a plan
whose app never came back after paying.

Writes go to Firestore first (the app, rules and admin panel still read
those documents) and are then copied to PostgreSQL.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from api.errors import ApiError

from . import razorpay_guard, service

logger = logging.getLogger(__name__)

DAY = timedelta(days=1)

PRODUCTS = {
    'scan_lite': {'name': 'Lite', 'amountPaise': 9900, 'kind': 'scan', 'days': 30,
                  'includes': 'Voice call when someone scans your QR'},
    'scan_smart': {'name': 'Smart', 'amountPaise': 14900, 'kind': 'scan', 'days': 30,
                   'includes': 'Lost Mode, family assign, and chats'},
    'scan_pro': {'name': 'Pro', 'amountPaise': 19900, 'kind': 'scan', 'days': 30,
                 'includes': 'Voice call and message when someone scans your QR'},
    'scan_premium': {'name': 'Premium', 'amountPaise': 29900, 'kind': 'scan', 'days': 30,
                     'includes': 'Voice call, message, and push when someone scans your QR'},
    'transfer': {'name': 'Transfer vehicle', 'amountPaise': 4900, 'kind': 'transfer', 'days': 0,
                 'includes': 'Hand a vehicle to a new owner'},
}

PRODUCT_PRICE_FIELDS = {
    'scan_lite': 'scanLitePrice', 'scan_smart': 'scanSmartPrice', 'scan_pro': 'scanProPrice',
    'scan_premium': 'scanPremiumPrice', 'transfer': 'transferPrice',
}

TRANSFER_PRICE_FIELDS = {
    'scan_smart': 'transferSmartPrice', 'smart': 'transferSmartPrice',
    'scan_pro': 'transferProPrice', 'pro': 'transferProPrice',
    'scan_premium': 'transferPremiumPrice', 'premium': 'transferPremiumPrice',
}

TRANSFER_FALLBACK_PAISE = {
    'transferLitePrice': 4900, 'transferSmartPrice': 6900,
    'transferProPrice': 13800, 'transferPremiumPrice': 19700,
}

FLEET_PLANS = {
    'starter': {'name': 'Starter', 'monthly': 99900, 'yearly': 999900, 'vehicleLimit': 10, 'driverLimit': 10},
    'business': {'name': 'Business', 'monthly': 299900, 'yearly': 2999900, 'vehicleLimit': 50, 'driverLimit': 50},
    'enterprise': {'name': 'Enterprise', 'monthly': 799900, 'yearly': 7999900,
                   'vehicleLimit': 200, 'driverLimit': 200},
}

FLEET_PRICE_FIELDS = {
    'starter': {'monthly': 'fleetStarterMonthly', 'yearly': 'fleetStarterYearly'},
    'business': {'monthly': 'fleetBusinessMonthly', 'yearly': 'fleetBusinessYearly'},
    'enterprise': {'monthly': 'fleetEnterpriseMonthly', 'yearly': 'fleetEnterpriseYearly'},
}

NOTE_PRODUCT = 'product_subscription'
NOTE_FLEET = 'fleet_subscription'


def _now():
    return datetime.now(timezone.utc)


def _fs():
    from firebase_admin import firestore

    return firestore


def _text(value, limit: int) -> str:
    return str(value or '').strip()[:limit]


def _settings(db) -> dict:
    try:
        return service.settings_document(db) or {}
    except Exception:
        logger.warning('subscription price settings unread', exc_info=True)
        return {}


def _rupees_to_paise(value):
    try:
        rupees = float(value)
    except (TypeError, ValueError):
        return None
    if rupees != rupees or rupees <= 0:   # NaN or not positive
        return None
    return int(rupees * 100 + 0.5)        # JS Math.round for positive values


def _expiry_passed(value) -> bool:
    if value is None:
        return False
    if hasattr(value, 'timestamp'):
        try:
            when = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return when < _now()
        except Exception:
            return False
    return False


# ─── products ────────────────────────────────────────────────────────────────
def _transfer_field_for_user(db, uid: str) -> str:
    if not uid:
        return 'transferLitePrice'
    try:
        snap = db.collection('users').document(uid).collection('product_subscriptions').document('scan').get()
    except Exception:
        logger.warning('transfer plan unread', exc_info=True)
        return 'transferLitePrice'
    if not snap.exists:
        return 'transferLitePrice'
    data = snap.to_dict() or {}
    if data.get('status') != 'active' or _expiry_passed(data.get('expiresAt')):
        return 'transferLitePrice'
    return TRANSFER_PRICE_FIELDS.get(str(data.get('productId') or ''), 'transferLitePrice')


def resolve_product(db, product_id, uid: str) -> dict:
    product_id = str(product_id or '')
    product = PRODUCTS.get(product_id)
    if product is None:
        raise ApiError('invalid-argument', 'Unknown subscription.')
    amount = product['amountPaise']
    settings = _settings(db)
    field = PRODUCT_PRICE_FIELDS[product_id]
    if product_id == 'transfer':
        field = _transfer_field_for_user(db, uid)
    configured = _rupees_to_paise(settings.get(field))
    if configured:
        amount = configured
    elif product_id == 'transfer':
        amount = TRANSFER_FALLBACK_PAISE.get(field, product['amountPaise'])
    return {'productId': product_id, **product, 'amountPaise': amount}


def create_product_order(db, *, uid: str, product_id) -> dict:
    resolved = resolve_product(db, product_id, uid)
    order = razorpay_guard.create_order(
        amount_paise=resolved['amountPaise'], receipt=f'sub_{int(time.time() * 1000)}',
        notes={'type': NOTE_PRODUCT, 'userId': uid, 'productId': resolved['productId']})
    return {'id': order.get('id'), 'amount': order.get('amount'), 'currency': order.get('currency') or 'INR',
            'productId': resolved['productId'], 'name': resolved['name']}


def _check_and_claim(*, payment_id: str, order_id: str, amount: int, purpose: str, uid: str,
                     expect_notes: dict, db) -> None:
    if not payment_id or not order_id:
        raise ApiError('invalid-argument', 'Payment id and order id are required.')
    try:
        razorpay_guard.check_payment(payment_id=payment_id, order_id=order_id, expected_amount_paise=amount)
        rp_order = razorpay_guard.fetch_order(order_id) or {}
        notes = rp_order.get('notes') or {}
        if isinstance(notes, dict) and notes.get('type'):
            for key, value in expect_notes.items():
                if str(notes.get(key) or '') != str(value):
                    raise razorpay_guard.PaymentRejected('This payment was made for something else.')
        razorpay_guard.claim_payment(db, payment_id=payment_id, purpose=purpose, uid=uid)
    except razorpay_guard.PaymentRejected as exc:
        raise ApiError('failed-precondition', exc.reason)


def _copy_user_sub(uid: str, sub: str, doc_id: str, data: dict) -> None:
    try:
        from accounts import sync as accounts_sync

        accounts_sync.store_sub_document(uid, sub, doc_id, data)
    except Exception:
        logger.exception('subscriptions: copy of users/%s/%s/%s failed (worker will retry)', uid, sub, doc_id)


def confirm_product(db, *, uid: str, product_id, payment_id: str, order_id: str) -> dict:
    payment_id, order_id = _text(payment_id, 64), _text(order_id, 64)
    resolved = resolve_product(db, product_id, uid)
    _check_and_claim(
        payment_id=payment_id, order_id=order_id, amount=resolved['amountPaise'], uid=uid, db=db,
        purpose=f"product:{uid}:{resolved['productId']}:{order_id}",
        expect_notes={'type': NOTE_PRODUCT, 'userId': uid, 'productId': resolved['productId']})
    doc_id = 'transfer' if resolved['kind'] == 'transfer' else 'scan'
    ref = db.collection('users').document(uid).collection('product_subscriptions').document(doc_id)
    current = ref.get()
    if current.exists and (current.to_dict() or {}).get('razorpayPaymentId') == payment_id:
        # Already applied (app retry, or the webhook got here first): don't extend again.
        return {'success': True, 'productId': resolved['productId'], 'name': resolved['name'],
                'status': (current.to_dict() or {}).get('status') or 'active'}
    expires_at = _now() + resolved['days'] * DAY if resolved['days'] > 0 else None
    data = {
        'productId': resolved['productId'], 'name': resolved['name'], 'kind': resolved['kind'],
        'status': 'active', 'amountPaise': resolved['amountPaise'], 'includes': resolved['includes'],
        'expiresAt': expires_at, 'razorpayPaymentId': payment_id, 'razorpayOrderId': order_id,
        'updatedAt': _now(),
    }
    ref.set(data, merge=True)
    snap = ref.get()
    _copy_user_sub(uid, 'product_subscriptions', doc_id, snap.to_dict() if snap.exists else data)
    return {'success': True, 'productId': resolved['productId'], 'name': resolved['name'], 'status': 'active'}


def product_subscriptions(db, uid: str) -> dict:
    """users/{uid}/product_subscriptions, for the app's plan screens."""
    out = {}
    for doc_id in ('scan', 'transfer'):
        snap = db.collection('users').document(uid).collection('product_subscriptions').document(doc_id).get()
        if snap.exists:
            data = snap.to_dict() or {}
            if _expiry_passed(data.get('expiresAt')):
                data['status'] = 'expired'
            out[doc_id] = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in data.items()}
    return out


# ─── fleet plans ─────────────────────────────────────────────────────────────
def resolve_fleet_plan(db, plan_id, billing_cycle) -> dict:
    plan_id = str(plan_id or '')
    plan = FLEET_PLANS.get(plan_id)
    if plan is None:
        raise ApiError('invalid-argument', 'Unknown fleet plan.')
    cycle = 'yearly' if billing_cycle == 'yearly' else 'monthly'
    amount = plan[cycle]
    configured = _rupees_to_paise(_settings(db).get(FLEET_PRICE_FIELDS[plan_id][cycle]))
    if configured:
        amount = configured
    return {'planId': plan_id, 'billingCycle': cycle, 'amountPaise': amount, 'name': plan['name'],
            'vehicleLimit': plan['vehicleLimit'], 'driverLimit': plan['driverLimit']}


def create_fleet_order(db, *, uid: str, body: dict) -> dict:
    resolved = resolve_fleet_plan(db, body.get('planId'), body.get('billingCycle'))
    fleet_name = _text(body.get('fleetName') or body.get('name'), 80)
    if len(fleet_name) < 2:
        raise ApiError('invalid-argument', 'Enter your fleet name.')
    order = razorpay_guard.create_order(
        amount_paise=resolved['amountPaise'], receipt=f'fleet_{int(time.time() * 1000)}',
        notes={'type': NOTE_FLEET, 'userId': uid, 'planId': resolved['planId'],
               'billingCycle': resolved['billingCycle'], 'fleetName': fleet_name})
    return {'id': order.get('id'), 'amount': order.get('amount'), 'currency': order.get('currency') or 'INR',
            'planId': resolved['planId'], 'billingCycle': resolved['billingCycle'],
            'vehicleLimit': resolved['vehicleLimit'], 'driverLimit': resolved['driverLimit']}


def _copy_fleet(db, fleet_id: str) -> None:
    try:
        from activity import sync as activity_sync

        activity_sync.import_doc(db, 'fleets', fleet_id)
    except Exception:
        logger.exception('subscriptions: copy of fleets/%s failed (worker will retry)', fleet_id)


def confirm_fleet(db, *, uid: str, body: dict) -> dict:
    payment_id = _text(body.get('razorpayPaymentId'), 64)
    order_id = _text(body.get('razorpayOrderId'), 64)
    if not payment_id or not order_id:
        raise ApiError('invalid-argument', 'Payment id and order id are required.')
    resolved = resolve_fleet_plan(db, body.get('planId'), body.get('billingCycle'))
    _check_and_claim(
        payment_id=payment_id, order_id=order_id, amount=resolved['amountPaise'], uid=uid, db=db,
        purpose=f'fleet:{uid}:{order_id}',
        expect_notes={'type': NOTE_FLEET, 'userId': uid, 'planId': resolved['planId'],
                      'billingCycle': resolved['billingCycle']})
    days = 365 if resolved['billingCycle'] == 'yearly' else 30
    payload = {
        'ownerId': uid,
        'name': _text(body.get('fleetName') or body.get('name'), 80) or 'My fleet',
        'gstin': _text(body.get('gstin'), 20).upper() or None,
        'city': _text(body.get('city'), 100) or None,
        'planId': resolved['planId'], 'billingCycle': resolved['billingCycle'],
        'subscriptionStatus': 'active', 'subscriptionExpiresAt': _now() + days * DAY,
        'razorpayPaymentId': payment_id, 'razorpayOrderId': order_id,
        'vehicleLimit': resolved['vehicleLimit'], 'driverLimit': resolved['driverLimit'],
        'updatedAt': _now(),
    }
    existing = list(db.collection('fleets').where('ownerId', '==', uid).limit(1).stream())
    if existing and (existing[0].to_dict() or {}).get('razorpayPaymentId') == payment_id:
        # Already applied (app retry, or the webhook got here first): don't extend again.
        return {'success': True, 'fleetId': existing[0].id, 'planId': resolved['planId'],
                'billingCycle': resolved['billingCycle'], 'subscriptionStatus': 'active'}
    if existing:
        fleet_id = existing[0].id
        db.collection('fleets').document(fleet_id).update(payload)
    else:
        ref = db.collection('fleets').document()
        ref.set({**payload, 'createdAt': _now()})
        fleet_id = ref.id
    _copy_fleet(db, fleet_id)
    return {'success': True, 'fleetId': fleet_id, 'planId': resolved['planId'],
            'billingCycle': resolved['billingCycle'], 'subscriptionStatus': 'active'}


# ─── webhook ─────────────────────────────────────────────────────────────────
def handle_webhook_payment(db, *, payment_id: str, rp_order_id: str) -> str:
    """Finish a plan paid for on Razorpay whose app never confirmed it.

    Returns 'not-a-plan' when the Razorpay order isn't a plan order."""
    try:
        rp_order = razorpay_guard.fetch_order(rp_order_id) or {}
    except Exception:
        logger.warning('webhook: Razorpay order %s unread', rp_order_id, exc_info=True)
        return 'not-a-plan'
    notes = rp_order.get('notes') or {}
    kind = notes.get('type') if isinstance(notes, dict) else None
    uid = str((notes or {}).get('userId') or '') if isinstance(notes, dict) else ''
    if kind not in (NOTE_PRODUCT, NOTE_FLEET) or not uid:
        return 'not-a-plan'
    try:
        if kind == NOTE_PRODUCT:
            confirm_product(db, uid=uid, product_id=notes.get('productId'),
                            payment_id=payment_id, order_id=rp_order_id)
        else:
            confirm_fleet(db, uid=uid, body={
                'razorpayPaymentId': payment_id, 'razorpayOrderId': rp_order_id,
                'planId': notes.get('planId'), 'billingCycle': notes.get('billingCycle'),
                'fleetName': notes.get('fleetName')})
    except ApiError as exc:
        logger.warning('webhook: plan %s for %s not activated: %s', rp_order_id, uid, exc.message)
        return 'rejected'
    from api import refresh_ping

    refresh_ping.send(db, uid, 'subscriptions' if kind == NOTE_PRODUCT else 'fleet')
    return 'plan-activated'
