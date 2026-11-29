"""Partner Programme money engine — port of functions/partner_programme.js.

Same rules, documents and wording as the Cloud Functions (see that file's
header): a commission only for a paid + verified order with an approved
partner's code (never their own order); pending → approved (delivered, hold
starts) → available (hold over) → reversed when the order is voided or an
admin reverses it; withdrawals move available → onHold → paid (with a UTR)
or back to available; every balance change writes partners/{uid}/ledger.

The Cloud Functions ran these as Firestore triggers on every write. The
server has no triggers, so:
  - the server runs the engine right after its own writes (order paid, admin
    order status, admin partner / withdrawal / reversal decisions), and
  - the worker sweeps every few minutes for writes made elsewhere (website,
    old app builds) and releases commissions past their hold.
Every step is guarded by the document's own state and changes that state and
the wallet in one transaction, so running a step twice — or alongside the old
Cloud Function trigger while both exist — books money exactly once.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from api import firebase
from api.errors import ApiError

logger = logging.getLogger(__name__)

DAY_MS = 24 * 60 * 60 * 1000

DEFAULT_CONFIG = {
    'enabled': True, 'commissionPerTag': 111, 'holdDays': 7, 'minWithdrawal': 500,
    'targets': [
        {'key': 'starter', 'name': 'Starter', 'tags': 10, 'bonus': 1250},
        {'key': 'growth', 'name': 'Growth', 'tags': 50, 'bonus': 7500},
        {'key': 'premium', 'name': 'Premium', 'tags': 100, 'bonus': 20000},
    ],
    'targetDays': None, 'idPrefix': 'SUDO', 'firstIdNumber': 1001,
}
DELIVERED, CANCELLED, RETURNED, FAILED = 3, 4, 5, 6
VOID_STATUSES = {CANCELLED, RETURNED, FAILED}
LIMITS = {'name': 80, 'city': 60, 'upi': 60, 'account_name': 80, 'max_quantity_per_order': 20}


class PartnerError(ApiError):
    pass


def _fs():
    from firebase_admin import firestore

    return firestore


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _ts(ms):
    return None if ms is None else datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _ms(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if hasattr(value, 'timestamp'):
        when = value if getattr(value, 'tzinfo', None) else value.replace(tzinfo=timezone.utc)
        return int(when.timestamp() * 1000)
    return None


def _num(value, default=0.0) -> float:
    try:
        n = float(value)
        return n if n == n else default
    except (TypeError, ValueError):
        return default


def _js_round(x: float) -> int:
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


# ─── pure rules ──────────────────────────────────────────────────────────────
def merge_config(raw) -> dict:
    c = {**DEFAULT_CONFIG, **(raw or {})}
    c['commissionPerTag'] = max(0, _js_round(_num(c.get('commissionPerTag'))))
    c['holdDays'] = max(0, _num(c.get('holdDays')))
    c['minWithdrawal'] = max(1, _js_round(_num(c.get('minWithdrawal'), 1) or 1))
    targets = c.get('targets') if isinstance(c.get('targets'), list) and c.get('targets') else DEFAULT_CONFIG['targets']
    c['targets'] = sorted(({'key': str(t.get('key')), 'name': str(t.get('name') or t.get('key')),
                            'tags': max(1, _js_round(_num(t.get('tags'), 1) or 1)),
                            'bonus': max(0, _js_round(_num(t.get('bonus'))))} for t in targets),
                          key=lambda t: t['tags'])
    return c


def normalize_code(raw) -> str:
    if not isinstance(raw, str):
        return ''
    s = re.sub(r'[^A-Z0-9]', '', raw.strip().upper())
    return s if 4 <= len(s) <= 16 else ''


def normalize_phone(raw) -> str:
    digits = re.sub(r'\D', '', str(raw or ''))
    return digits[-10:] if len(digits) >= 10 else ''


def empty_wallet() -> dict:
    return {'pending': 0, 'available': 0, 'onHold': 0, 'paid': 0, 'lifetime': 0}


def wallet(partner) -> dict:
    return {**empty_wallet(), **((partner or {}).get('wallet') or {})}


def is_self_referral(order: dict, partner: dict, partner_uid: str) -> bool:
    if partner_uid and order.get('userId') and order.get('userId') == partner_uid:
        return True
    a = normalize_phone(order.get('mobile') or order.get('phone'))
    b = normalize_phone((partner or {}).get('phone'))
    return bool(a and b and a == b)


def _status_name(status) -> str:
    return {4: 'cancelled', 5: 'returned', 6: 'failed'}.get(status, 'voided')


def reverse_plan(commission: dict, reason: str, now_ms: int) -> dict:
    amount, qty = _num(commission.get('amount')), _num(commission.get('quantity'))
    was_available = commission.get('status') == 'available'
    return {
        'commission': {'status': 'reversed', 'reversedFrom': commission.get('status'),
                       'reversedReason': reason, 'reversedAtMs': now_ms},
        'walletDelta': {'pending': 0, 'available': -amount} if was_available else {'pending': -amount, 'available': 0},
        'ledger': [{'type': 'commission_reversal', 'amount': -amount, 'note': reason}] if was_available else [],
        'statsDelta': {'verifiedTags': -qty, 'lifetime': -amount} if was_available else {'pendingTags': -qty},
    }


def plan_order_commission(*, commission, order, partner, partner_uid, config, now_ms) -> dict | None:
    if not order:
        return None
    paid = order.get('paymentStatus') == 'paid' and order.get('paymentVerified') is True
    try:
        status = int(order.get('orderStatus'))
    except (TypeError, ValueError):
        status = None
    voided, delivered = status in VOID_STATUSES, status == DELIVERED
    if not commission:
        if not paid or voided or not partner or partner.get('status') != 'approved':
            return None
        if is_self_referral(order, partner, partner_uid):
            return None
        qty = min(LIMITS['max_quantity_per_order'], max(1, _js_round(_num(order.get('quantity'), 1) or 1)))
        amount = qty * config['commissionPerTag']
        if amount <= 0:
            return None
        nxt = {'status': 'approved' if delivered else 'pending', 'quantity': qty, 'amount': amount,
               'ratePerTag': config['commissionPerTag'], 'createdAtMs': now_ms}
        if delivered:
            nxt['deliveredAtMs'] = now_ms
            nxt['availableAtMs'] = now_ms + int(config['holdDays'] * DAY_MS)
        return {'commission': nxt, 'walletDelta': {'pending': amount, 'available': 0}, 'ledger': [],
                'statsDelta': {'referredOrders': 1, 'pendingTags': qty}}
    if voided and commission.get('status') != 'reversed':
        return reverse_plan(commission, f'Order {_status_name(status)}', now_ms)
    if delivered and commission.get('status') == 'pending':
        return {'commission': {'status': 'approved', 'deliveredAtMs': now_ms,
                               'availableAtMs': now_ms + int(config['holdDays'] * DAY_MS)},
                'walletDelta': {'pending': 0, 'available': 0}, 'ledger': [], 'statsDelta': {}}
    return None


def plan_release(commission, now_ms: int) -> dict | None:
    if not commission or commission.get('status') != 'approved':
        return None
    at = commission.get('availableAtMs')
    if at is None or at > now_ms:
        return None
    amount, qty = _num(commission.get('amount')), int(_num(commission.get('quantity')))
    return {'commission': {'status': 'available', 'releasedAtMs': now_ms},
            'walletDelta': {'pending': -amount, 'available': amount},
            'ledger': [{'type': 'commission', 'amount': amount, 'note': f"{qty} tag{'' if qty == 1 else 's'}"}],
            'statsDelta': {'verifiedTags': qty, 'pendingTags': -qty, 'lifetime': amount}, 'tags': qty}


def plan_target_progress(target, tags: int, config: dict, now_ms: int) -> dict | None:
    if not target or target.get('status') != 'active' or tags <= 0:
        return None
    d = next((t for t in config['targets'] if t['key'] == target.get('key')), None)
    if not d:
        return None
    if target.get('deadlineMs') and now_ms > target['deadlineMs']:
        return {'target': {**target, 'status': 'expired'}, 'bonus': 0}
    progress = _num(target.get('progress')) + tags
    if progress >= d['tags']:
        return {'target': {**target, 'progress': d['tags'], 'status': 'completed', 'completedAtMs': now_ms},
                'bonus': d['bonus'], 'def': d}
    return {'target': {**target, 'progress': progress}, 'bonus': 0}


def plan_choose_target(partner, key: str, config: dict, now_ms: int) -> dict:
    if not partner or partner.get('status') != 'approved':
        raise PartnerError('failed-precondition', 'Only approved partners can choose a target.')
    current = partner.get('target')
    if current and current.get('status') == 'active':
        raise PartnerError('failed-precondition', 'Finish your current target first.')
    d = next((t for t in config['targets'] if t['key'] == key), None)
    if not d:
        raise PartnerError('invalid-argument', 'Unknown target.')
    if d['key'] in set(partner.get('completedTargets') or []):
        raise PartnerError('failed-precondition', 'You have already completed this target.')
    days = config.get('targetDays')
    return {'key': d['key'], 'name': d['name'], 'tags': d['tags'], 'bonus': d['bonus'], 'progress': 0,
            'status': 'active', 'startedAtMs': now_ms,
            'deadlineMs': now_ms + int(_num(days) * DAY_MS) if days else None}


def plan_withdrawal(partner, amount_raw, config: dict, has_open_request: bool) -> dict:
    if not partner or partner.get('status') != 'approved':
        raise PartnerError('failed-precondition', 'Your partner account is not active.')
    if not partner.get('payoutReady'):
        raise PartnerError('failed-precondition', 'Add your UPI or bank details first.')
    if has_open_request:
        raise PartnerError('failed-precondition', 'You already have a withdrawal being processed.')
    n = _num(amount_raw, float('nan'))
    if n != n or n == float('inf') or int(n // 1) <= 0:
        raise PartnerError('invalid-argument', 'Enter a valid amount.')
    amount = int(n // 1)
    if amount < config['minWithdrawal']:
        raise PartnerError('invalid-argument', f"Minimum withdrawal is ₹{config['minWithdrawal']}.")
    if amount > wallet(partner)['available']:
        raise PartnerError('invalid-argument', 'Amount is more than your available balance.')
    return {'amount': amount, 'walletDelta': {'available': -amount, 'onHold': amount}}


def plan_withdrawal_decision(w) -> dict | None:
    if not w or (w.get('appliedStatus') or 'requested') != 'requested':
        return None
    amount = _num(w.get('amount'))
    if w.get('status') == 'paid':
        utr = str(w.get('utr') or '').strip()
        if not utr:
            return None
        return {'appliedStatus': 'paid', 'walletDelta': {'onHold': -amount, 'paid': amount},
                'ledger': [{'type': 'withdrawal_paid', 'amount': -amount, 'note': f'UTR {utr}'}]}
    if w.get('status') == 'rejected':
        return {'appliedStatus': 'rejected', 'walletDelta': {'onHold': -amount, 'available': amount}, 'ledger': []}
    return None


def _clean(value, n: int) -> str:
    return ' '.join(str('' if value is None else value).split())[:n]


def validate_application(data: dict) -> dict:
    name, city = _clean(data.get('name'), LIMITS['name']), _clean(data.get('city'), LIMITS['city'])
    phone = normalize_phone(data.get('phone'))
    if len(name) < 2:
        raise PartnerError('invalid-argument', 'Enter your full name.')
    if not phone:
        raise PartnerError('invalid-argument', 'Enter a valid 10-digit mobile number.')
    if len(city) < 2:
        raise PartnerError('invalid-argument', 'Enter your city.')
    if data.get('acceptedTerms') is not True:
        raise PartnerError('invalid-argument', 'Please accept the partner terms.')
    return {'name': name, 'city': city, 'phone': phone}


def validate_payout(data: dict) -> dict:
    method = data.get('method')
    if method == 'upi':
        upi = _clean(data.get('upiId'), LIMITS['upi']).lower()
        if not re.fullmatch(r'[a-z0-9._-]{2,}@[a-z][a-z0-9.-]{1,}', upi):
            raise PartnerError('invalid-argument', 'Enter a valid UPI ID (like name@bank).')
        return {'method': method, 'upiId': upi, 'display': upi}
    if method == 'bank':
        account_name = _clean(data.get('accountName'), LIMITS['account_name'])
        number = re.sub(r'\s', '', str(data.get('accountNumber') or ''))
        ifsc = str(data.get('ifsc') or '').strip().upper()
        if len(account_name) < 2:
            raise PartnerError('invalid-argument', 'Enter the account holder name.')
        if not re.fullmatch(r'\d{9,18}', number):
            raise PartnerError('invalid-argument', 'Enter a valid account number.')
        if not re.fullmatch(r'[A-Z]{4}0[A-Z0-9]{6}', ifsc):
            raise PartnerError('invalid-argument', 'Enter a valid IFSC code.')
        return {'method': method, 'accountName': account_name, 'accountNumber': number, 'ifsc': ifsc,
                'display': f'{account_name} · A/c ••••{number[-4:]} · {ifsc}'}
    raise PartnerError('invalid-argument', 'Choose UPI or bank transfer.')


# ─── Firestore glue ──────────────────────────────────────────────────────────
def _load_config(db, tx=None) -> dict:
    ref = db.collection('partnerProgram').document('config')
    snap = ref.get(transaction=tx) if tx is not None else ref.get()
    return merge_config(snap.to_dict() if snap.exists else None)


def _commission_fields(plan: dict) -> dict:
    out = {}
    for k, v in plan.items():
        if k.endswith('AtMs'):
            out[k[:-2]] = _ts(v)
        else:
            out[k] = v
    out['updatedAt'] = _fs().SERVER_TIMESTAMP
    return out


def _wallet_update(delta: dict, stats: dict | None = None) -> dict:
    u = {'updatedAt': _fs().SERVER_TIMESTAMP}
    for k, v in (delta or {}).items():
        if v:
            u[f'wallet.{k}'] = _fs().Increment(v)
    for k, v in (stats or {}).items():
        if v:
            u['wallet.lifetime' if k == 'lifetime' else f'stats.{k}'] = _fs().Increment(v)
    return u


def _add_ledger(db, tx, uid: str, entries, ref=None) -> None:
    for e in entries or []:
        tx.set(db.collection('partners').document(uid).collection('ledger').document(),
               {**e, 'ref': ref, 'createdAt': _fs().SERVER_TIMESTAMP})


def _rupees(n) -> str:
    n = int(_num(n))
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = ','.join(re.findall(r'\d{1,2}', head[::-1]))[::-1] if head else ''
        s = f'{head},{tail}'
    return f"₹{'-' if n < 0 else ''}{s}"


def _push(db, uid: str, title: str, body: str, kind: str) -> None:
    if not uid:
        return
    try:
        from social import push

        push.send_to_user(db, uid, title, body, {'type': 'partner_programme', 'partnerEvent': kind})
    except Exception:
        logger.warning('partner push failed: %s', kind, exc_info=True)


def _refresh(db, uid: str, **kw) -> None:
    try:
        from . import sync

        sync.refresh_partner(db, uid, **kw)
    except Exception:
        logger.exception('partners: copy of %s failed (worker will retry)', uid)


# ─── callables (app) ─────────────────────────────────────────────────────────
def apply(db, uid: str, data: dict) -> dict:
    app = validate_application(data)
    if not _load_config(db)['enabled']:
        raise PartnerError('failed-precondition', 'The partner programme is not open right now.')
    ref = db.collection('partners').document(uid)

    def run(tx):
        snap = ref.get(transaction=tx)
        cur = snap.to_dict() if snap.exists else None
        if cur and cur.get('status') in ('pending', 'approved', 'suspended'):
            raise PartnerError('already-exists', 'You have already applied.')
        tx.set(ref, {
            'uid': uid, **app, 'status': 'pending', 'appliedAt': _fs().SERVER_TIMESTAMP,
            'termsAcceptedAt': _fs().SERVER_TIMESTAMP,
            'wallet': (cur or {}).get('wallet') or empty_wallet(),
            'stats': (cur or {}).get('stats') or {'referredOrders': 0, 'pendingTags': 0, 'verifiedTags': 0},
            'payoutReady': bool((cur or {}).get('payoutReady')), 'updatedAt': _fs().SERVER_TIMESTAMP,
        }, merge=True)

    firebase.run_transaction(db, run)
    _refresh(db, uid)
    return {'status': 'pending'}


def update_payout(db, uid: str, data: dict) -> dict:
    payout = validate_payout(data)
    ref = db.collection('partners').document(uid)
    if not ref.get().exists:
        raise PartnerError('failed-precondition', 'Apply to the partner programme first.')

    def run(tx):
        tx.set(ref.collection('private').document('payout'), {**payout, 'updatedAt': _fs().SERVER_TIMESTAMP})
        tx.update(ref, {'payoutReady': True, 'payoutMethod': payout['method'], 'payoutDisplay': payout['display'],
                        'updatedAt': _fs().SERVER_TIMESTAMP})

    firebase.run_transaction(db, run)
    _refresh(db, uid)
    return {'ok': True, 'display': payout['display']}


def choose_target(db, uid: str, key) -> dict:
    ref = db.collection('partners').document(uid)
    out = {}

    def run(tx):
        config = _load_config(db, tx)
        snap = ref.get(transaction=tx)
        target = plan_choose_target(snap.to_dict() if snap.exists else None, str(key or ''), config, _now_ms())
        tx.update(ref, {'target': {**target, 'startedAt': _ts(target['startedAtMs']),
                                   'deadline': _ts(target['deadlineMs'])},
                        'updatedAt': _fs().SERVER_TIMESTAMP})
        out['target'] = target

    firebase.run_transaction(db, run)
    _refresh(db, uid)
    return out


def request_withdrawal(db, uid: str, amount_raw) -> dict:
    ref = db.collection('partners').document(uid)
    w_ref = db.collection('partnerWithdrawals').document()
    out = {}

    def run(tx):
        config = _load_config(db, tx)
        snap = ref.get(transaction=tx)
        partner = snap.to_dict() if snap.exists else None
        payout_snap = ref.collection('private').document('payout').get(transaction=tx)
        plan = plan_withdrawal(partner, amount_raw, config, bool((partner or {}).get('openWithdrawalId')))
        payout = payout_snap.to_dict() if payout_snap.exists else {}
        tx.set(w_ref, {
            'partnerUid': uid, 'partnerId': partner.get('partnerId'), 'partnerName': partner.get('name'),
            'amount': plan['amount'], 'status': 'requested', 'appliedStatus': 'requested',
            # Snapshot so a later edit of payout details can't redirect it.
            'payout': {k: payout.get(k) or None for k in ('method', 'display', 'upiId', 'accountName',
                                                           'accountNumber', 'ifsc')},
            'requestedAt': _fs().SERVER_TIMESTAMP, 'updatedAt': _fs().SERVER_TIMESTAMP,
        })
        tx.update(ref, {**_wallet_update(plan['walletDelta']), 'openWithdrawalId': w_ref.id})
        _add_ledger(db, tx, uid, [{'type': 'withdrawal_requested', 'amount': -plan['amount'],
                                   'note': 'Moved to on hold'}], w_ref.id)
        out.update({'id': w_ref.id, 'amount': plan['amount']})

    firebase.run_transaction(db, run)
    _refresh(db, uid, withdrawal_id=w_ref.id)
    return out


def check_code(db, raw) -> dict:
    code = normalize_code(raw)
    if not code:
        return {'valid': False}
    snap = db.collection('partnerCodes').document(code).get()
    if not snap.exists or (snap.to_dict() or {}).get('active') is not True:
        return {'valid': False}
    return {'valid': True, 'code': code}


# ─── engine steps (were triggers) ────────────────────────────────────────────
def on_order(db, order_id: str) -> str:
    """onOrderWrittenPartnerCommission for one order."""
    order_ref = db.collection('orders').document(order_id)
    commission_ref = db.collection('partnerCommissions').document(order_id)
    out = {'created': None, 'result': 'none'}

    def run(tx):
        out['created'], out['result'] = None, 'none'
        comm_snap = commission_ref.get(transaction=tx)
        commission = comm_snap.to_dict() if comm_snap.exists else None
        order_snap = order_ref.get(transaction=tx)
        after = order_snap.to_dict() if order_snap.exists else None
        order = after or ({'orderStatus': CANCELLED} if commission else None)
        if not order:
            return
        partner_uid = (commission or {}).get('partnerUid')
        if not partner_uid:
            code = normalize_code(order.get('partnerCode'))
            if not code:
                return
            code_snap = db.collection('partnerCodes').document(code).get(transaction=tx)
            if not code_snap.exists:
                return
            partner_uid = (code_snap.to_dict() or {}).get('uid')
            if not partner_uid:
                return
        partner_ref = db.collection('partners').document(partner_uid)
        p_snap = partner_ref.get(transaction=tx)
        partner = p_snap.to_dict() if p_snap.exists else None
        config = _load_config(db, tx)
        plan = plan_order_commission(commission=commission, order=order, partner=partner,
                                     partner_uid=partner_uid, config=config, now_ms=_now_ms())
        if not plan:
            return
        fields = _commission_fields(plan['commission'])
        if not commission:
            fields.update({'orderId': order_id, 'partnerUid': partner_uid,
                           'partnerId': (partner or {}).get('partnerId'),
                           'partnerCode': normalize_code(order.get('partnerCode')),
                           'source': order.get('source') or order.get('channel') or 'app',
                           'createdAt': _fs().SERVER_TIMESTAMP})
        tx.set(commission_ref, fields, merge=True)
        tx.update(partner_ref, _wallet_update(plan['walletDelta'], plan['statsDelta']))
        _add_ledger(db, tx, partner_uid, plan['ledger'], order_id)
        out['result'] = plan['commission']['status']
        out['uid'] = partner_uid
        if not commission:
            out['created'] = {'uid': partner_uid, 'amount': plan['commission']['amount'],
                              'qty': plan['commission']['quantity']}

    firebase.run_transaction(db, run)
    c = out['created']
    if c:
        _push(db, c['uid'], 'New SudoTag sale! 🎉',
              f"{c['qty']} tag{'' if c['qty'] == 1 else 's'} sold with your code — {_rupees(c['amount'])} "
              'commission pending until delivery.', 'sale')
    if out.get('uid'):
        _refresh(db, out['uid'], commission_id=order_id)
    return out['result']


def on_partner(db, uid: str, *, before_status: str | None = None) -> str:
    """onPartnerWritten: status pushes, Partner ID + code once approved, code active flag."""
    ref = db.collection('partners').document(uid)
    snap = ref.get()
    if not snap.exists:
        return 'none'
    after = snap.to_dict() or {}
    status = after.get('status')
    if before_status is not None and before_status != status:
        if status == 'rejected':
            _push(db, uid, 'Partner application update',
                  'Your SudoTag partner application was not approved this time. Open the app for details.', 'rejected')
        elif status == 'suspended':
            _push(db, uid, 'Partner account paused',
                  'Your SudoTag partner account is paused. Contact support for help.', 'suspended')
        elif status == 'approved' and before_status == 'suspended':
            _push(db, uid, 'Partner account active again', 'Your SudoTag partner account is active again.',
                  'reactivated')
    if status == 'approved' and not after.get('partnerId'):
        issued = {}

        def run(tx):
            issued.clear()
            fresh = ref.get(transaction=tx)
            p = fresh.to_dict() or {}
            if p.get('partnerId') or p.get('status') != 'approved':
                return
            config = _load_config(db, tx)
            counter_ref = db.collection('counters').document('partnerIds')
            counter = counter_ref.get(transaction=tx)
            n = int(_num((counter.to_dict() or {}).get('next'), config['firstIdNumber'])) if counter.exists \
                else int(config['firstIdNumber'])
            partner_id = f"{config['idPrefix']}{n}"
            tx.set(counter_ref, {'next': n + 1}, merge=True)
            tx.set(db.collection('partnerCodes').document(partner_id),
                   {'uid': uid, 'active': True, 'createdAt': _fs().SERVER_TIMESTAMP})
            tx.update(ref, {'partnerId': partner_id, 'referralLink': f'https://sudotag.com/?ref={partner_id}',
                            'approvedAt': _fs().SERVER_TIMESTAMP, 'updatedAt': _fs().SERVER_TIMESTAMP})
            issued['id'] = partner_id

        firebase.run_transaction(db, run)
        if issued.get('id'):
            _push(db, uid, "You're a SudoTag partner! 🤝",
                  f"Your Partner ID is {issued['id']}. Share your link and earn on every tag sold.", 'approved')
            _refresh(db, uid)
            return 'issued'
        return 'none'
    if after.get('partnerId'):
        code_ref = db.collection('partnerCodes').document(after['partnerId'])
        code = code_ref.get()
        active = status == 'approved'
        if code.exists and (code.to_dict() or {}).get('active') is not active:
            code_ref.update({'active': active})
            return 'code-updated'
    return 'none'


def on_withdrawal(db, withdrawal_id: str) -> str:
    """onPartnerWithdrawalWritten: book an admin's paid / rejected decision once."""
    ref = db.collection('partnerWithdrawals').document(withdrawal_id)
    done = {}

    def run(tx):
        done.clear()
        snap = ref.get(transaction=tx)
        w = snap.to_dict() if snap.exists else None
        plan = plan_withdrawal_decision(w)
        if not plan:
            return
        tx.update(ref, {'appliedStatus': plan['appliedStatus'], 'decidedAt': _fs().SERVER_TIMESTAMP,
                        'updatedAt': _fs().SERVER_TIMESTAMP})
        tx.update(db.collection('partners').document(w['partnerUid']),
                  {**_wallet_update(plan['walletDelta']), 'openWithdrawalId': _fs().DELETE_FIELD})
        _add_ledger(db, tx, w['partnerUid'], plan['ledger'], withdrawal_id)
        done.update({'uid': w['partnerUid'], 'status': plan['appliedStatus'], 'amount': w.get('amount'),
                     'utr': w.get('utr')})

    firebase.run_transaction(db, run)
    if done.get('status') == 'paid':
        _push(db, done['uid'], 'Withdrawal paid ✅',
              f"{_rupees(done['amount'])} has been sent. Reference: {done['utr']}.", 'withdrawal_paid')
    elif done.get('status') == 'rejected':
        _push(db, done['uid'], 'Withdrawal not processed',
              f"Your {_rupees(done['amount'])} withdrawal was returned to your wallet. Open the app for details.",
              'withdrawal_rejected')
    if done.get('uid'):
        _refresh(db, done['uid'], withdrawal_id=withdrawal_id)
    return done.get('status') or 'none'


def on_commission(db, commission_id: str) -> str:
    """onPartnerCommissionWritten: an admin's `adminAction: 'reverse'`."""
    ref = db.collection('partnerCommissions').document(commission_id)
    done = {}

    def run(tx):
        done.clear()
        snap = ref.get(transaction=tx)
        c = snap.to_dict() if snap.exists else None
        if not c or c.get('adminAction') != 'reverse' or c.get('status') == 'reversed':
            return
        plan = reverse_plan(c, c.get('adminReason') or 'Reversed by SudoTag', _now_ms())
        tx.update(ref, {**_commission_fields(plan['commission']), 'adminAction': _fs().DELETE_FIELD})
        tx.update(db.collection('partners').document(c['partnerUid']),
                  _wallet_update(plan['walletDelta'], plan['statsDelta']))
        _add_ledger(db, tx, c['partnerUid'], plan['ledger'], commission_id)
        done['uid'] = c['partnerUid']

    firebase.run_transaction(db, run)
    if done.get('uid'):
        _refresh(db, done['uid'], commission_id=commission_id)
        return 'reversed'
    return 'none'


def release_one(db, commission_id: str) -> str:
    ref = db.collection('partnerCommissions').document(commission_id)
    credited = {}

    def run(tx):
        credited.clear()
        snap = ref.get(transaction=tx)
        c = snap.to_dict() if snap.exists else None
        if not c:
            return
        now = _now_ms()
        plan = plan_release({**c, 'availableAtMs': _ms(c.get('availableAt'))}, now)
        if not plan:
            return
        partner_ref = db.collection('partners').document(c['partnerUid'])
        partner = (partner_ref.get(transaction=tx).to_dict() or {})
        config = _load_config(db, tx)
        wallet_delta, stats_delta = dict(plan['walletDelta']), dict(plan['statsDelta'])
        ledger, extra = list(plan['ledger']), {}
        target = {**partner['target'], 'deadlineMs': _ms(partner['target'].get('deadline'))} \
            if partner.get('target') else None
        tp = plan_target_progress(target, plan['tags'], config, now)
        if tp:
            t = dict(tp['target'])
            deadline_ms, completed_ms = t.pop('deadlineMs', None), t.pop('completedAtMs', None)
            started_ms = t.pop('startedAtMs', None)
            extra['target'] = {**t, 'startedAtMs': started_ms or None, 'deadline': _ts(deadline_ms),
                               'completedAt': _ts(completed_ms) if completed_ms else None}
            if tp['bonus'] > 0:
                wallet_delta['available'] += tp['bonus']
                stats_delta['lifetime'] += tp['bonus']
                extra['completedTargets'] = _fs().ArrayUnion([tp['target']['key']])
                ledger.append({'type': 'target_bonus', 'amount': tp['bonus'],
                               'note': f"{tp['def']['name']} target · {tp['def']['tags']} tags"})
        tx.update(ref, _commission_fields(plan['commission']))
        tx.update(partner_ref, {**_wallet_update(wallet_delta, stats_delta), **extra})
        _add_ledger(db, tx, c['partnerUid'], ledger, commission_id)
        credited.update({'uid': c['partnerUid'], 'amount': _num(c.get('amount')),
                         'bonus': {'amount': tp['bonus'], 'name': tp['def']['name']}
                         if tp and tp['bonus'] > 0 else None})

    firebase.run_transaction(db, run)
    if not credited:
        return 'none'
    _push(db, credited['uid'], 'Commission added to your wallet',
          f"{_rupees(credited['amount'])} is now available to withdraw.", 'commission')
    if credited['bonus']:
        _push(db, credited['uid'], f"{credited['bonus']['name']} target completed! 🏆",
              f"{_rupees(credited['bonus']['amount'])} bonus added to your wallet.", 'target_bonus')
    _refresh(db, credited['uid'], commission_id=commission_id)
    return 'released'


def after_order_change(db, order_id: str) -> None:
    """Run the commission engine after the server changed an order. Never raises:
    the worker sweep retries anything that fails here."""
    try:
        on_order(db, str(order_id))
    except Exception:
        logger.exception('partners: commission step for order %s failed (sweep will retry)', order_id)


# ─── worker ──────────────────────────────────────────────────────────────────
def release_due(db, limit: int = 400) -> int:
    """releasePartnerCommissions: approved commissions past their hold."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    now = _ts(_now_ms())
    query = (db.collection('partnerCommissions').where(filter=FieldFilter('status', '==', 'approved'))
             .where(filter=FieldFilter('availableAt', '<=', now)).limit(limit))
    return sum(1 for snap in query.stream() if release_one(db, snap.id) == 'released')


def sweep(db) -> dict:
    """Catch writes the server didn't make (website, old builds, Firestore console)."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    from . import activation

    stats = {'orders': 0, 'partners': 0, 'withdrawals': 0, 'reversals': 0}
    stats['activationClaims'] = activation.sweep_claims(db)
    for snap in db.collection('orders').where(filter=FieldFilter('partnerCode', '>', '')).stream():
        if on_order(db, snap.id) != 'none':
            stats['orders'] += 1
    for snap in db.collection('partnerCommissions').where(filter=FieldFilter('adminAction', '==', 'reverse')).stream():
        if on_commission(db, snap.id) == 'reversed':
            stats['reversals'] += 1
    for snap in db.collection('partnerWithdrawals').where(
            filter=FieldFilter('appliedStatus', '==', 'requested')).stream():
        if (snap.to_dict() or {}).get('status') in ('paid', 'rejected') and on_withdrawal(db, snap.id) != 'none':
            stats['withdrawals'] += 1
    for snap in db.collection('partners').where(filter=FieldFilter('status', 'in',
                                                                    ['approved', 'suspended', 'rejected'])).stream():
        data = snap.to_dict() or {}
        if (data.get('status') == 'approved' and not data.get('partnerId')) or data.get('partnerId'):
            if on_partner(db, snap.id) != 'none':
                stats['partners'] += 1
    return stats
