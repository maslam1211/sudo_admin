"""Partner money engine (port of functions/partner_programme.js)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import Client, SimpleTestCase, TestCase

from api.tests.fakes import FakeDB, fake_run_transaction
from partners import engine

DAY_MS = engine.DAY_MS


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


class Base(TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.now = 1_800_000_000_000
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db),
                  mock.patch('api.firebase.run_transaction', side_effect=fake_run_transaction),
                  mock.patch('partners.engine._now_ms', side_effect=lambda: self.now),
                  mock.patch('partners.engine._push')):
            started = p.start()
            self.addCleanup(p.stop)
            if getattr(p, 'attribute', '') == '_push':
                self.push = started
        self.client = Client()

    def call(self, method, path, body=None, uid='p1'):
        extra = {'HTTP_AUTHORIZATION': f'Bearer good-{uid}'} if uid else {}
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            **extra)

    def approved_partner(self, uid='p1', **extra):
        self.db.put(f'partners/{uid}', {'uid': uid, 'status': 'approved', 'name': 'Asha', 'phone': '9876543210',
                                        'partnerId': 'SUDO1001', 'wallet': engine.empty_wallet(),
                                        'stats': {'referredOrders': 0, 'pendingTags': 0, 'verifiedTags': 0},
                                        **extra})
        self.db.put('partnerCodes/SUDO1001', {'uid': uid, 'active': True})

    def order(self, oid='o1', **fields):
        self.db.put(f'orders/{oid}', {'partnerCode': 'sudo1001', 'paymentStatus': 'paid', 'paymentVerified': True,
                                      'orderStatus': 1, 'quantity': 2, 'userId': 'cust', 'mobile': '9000000001',
                                      **fields})

    def wallet(self, uid='p1'):
        return self.db.docs[f'partners/{uid}']['wallet']

    def ledger(self, uid='p1'):
        prefix = f'partners/{uid}/ledger/'
        return [v for k, v in self.db.docs.items() if k.startswith(prefix)]


class CommissionFlowTests(Base):
    def test_paid_delivered_released_once(self):
        self.approved_partner()
        self.order()
        self.assertEqual(engine.on_order(self.db, 'o1'), 'pending')
        self.assertEqual(engine.on_order(self.db, 'o1'), 'none')            # idempotent
        self.assertEqual(self.wallet()['pending'], 222)
        self.db.docs['orders/o1']['orderStatus'] = engine.DELIVERED
        self.assertEqual(engine.on_order(self.db, 'o1'), 'approved')
        self.assertEqual(engine.release_one(self.db, 'o1'), 'none')         # hold not over
        self.now += 7 * DAY_MS
        self.assertEqual(engine.release_one(self.db, 'o1'), 'released')
        self.assertEqual(engine.release_one(self.db, 'o1'), 'none')         # once
        w = self.wallet()
        self.assertEqual((w['pending'], w['available'], w['lifetime']), (0, 222, 222))
        self.assertEqual([e['type'] for e in self.ledger()], ['commission'])

    def test_no_commission_cases(self):
        self.approved_partner()
        self.order('unpaid', paymentVerified=False)
        self.order('own', userId='p1')
        self.order('same-phone', mobile='+91 98765 43210')
        self.order('cancelled', orderStatus=engine.CANCELLED)
        for oid in ('unpaid', 'own', 'same-phone', 'cancelled'):
            self.assertEqual(engine.on_order(self.db, oid), 'none', oid)
        self.db.docs['partners/p1']['status'] = 'suspended'
        self.order('o9')
        self.assertEqual(engine.on_order(self.db, 'o9'), 'none')

    def test_void_reverses_available_money_with_ledger(self):
        self.approved_partner()
        self.order(orderStatus=engine.DELIVERED)
        engine.on_order(self.db, 'o1')
        self.now += 8 * DAY_MS
        engine.release_one(self.db, 'o1')
        self.db.docs['orders/o1']['orderStatus'] = engine.RETURNED
        self.assertEqual(engine.on_order(self.db, 'o1'), 'reversed')
        self.assertEqual(engine.on_order(self.db, 'o1'), 'none')
        w = self.wallet()
        self.assertEqual((w['available'], w['lifetime']), (0, 0))
        self.assertEqual(self.ledger()[-1]['amount'], -222)

    def test_admin_reversal_once(self):
        self.approved_partner()
        self.order()
        engine.on_order(self.db, 'o1')
        self.db.docs['partnerCommissions/o1']['adminAction'] = 'reverse'
        self.assertEqual(engine.on_commission(self.db, 'o1'), 'reversed')
        self.assertEqual(engine.on_commission(self.db, 'o1'), 'none')
        self.assertEqual(self.wallet()['pending'], 0)
        self.assertNotIn('adminAction', self.db.docs['partnerCommissions/o1'])

    def test_target_bonus_paid_on_release(self):
        self.approved_partner(target={'key': 'starter', 'status': 'active', 'progress': 9})
        self.order(quantity=1, orderStatus=engine.DELIVERED)
        engine.on_order(self.db, 'o1')
        self.now += 7 * DAY_MS
        engine.release_one(self.db, 'o1')
        p = self.db.docs['partners/p1']
        self.assertEqual((p['target']['status'], p['wallet']['available']), ('completed', 111 + 1250))
        self.assertEqual(p['completedTargets'], ['starter'])


class WithdrawalTests(Base):
    def test_request_then_paid_once(self):
        self.approved_partner(payoutReady=True, wallet={**engine.empty_wallet(), 'available': 900})
        self.db.put('partners/p1/private/payout', {'method': 'upi', 'upiId': 'asha@okbank', 'display': 'asha@okbank'})
        r = self.call('post', '/api/v1/partners/me/withdrawals', {'amount': 600.9})
        self.assertEqual(r.status_code, 200, r.content)
        wid = r.json()['id']
        self.assertEqual(r.json()['amount'], 600)
        self.assertEqual((self.wallet()['available'], self.wallet()['onHold']), (300, 600))
        again = self.call('post', '/api/v1/partners/me/withdrawals', {'amount': 500})
        self.assertIn('already have', again.json()['error']['message'])
        w = self.db.docs[f'partnerWithdrawals/{wid}']
        self.assertEqual(w['payout']['upiId'], 'asha@okbank')
        w.update({'status': 'paid', 'utr': 'UTR123456'})
        self.assertEqual(engine.on_withdrawal(self.db, wid), 'paid')
        self.assertEqual(engine.on_withdrawal(self.db, wid), 'none')
        self.assertEqual((self.wallet()['onHold'], self.wallet()['paid']), (0, 600))
        self.assertNotIn('openWithdrawalId', self.db.docs['partners/p1'])

    def test_rejected_returns_money_and_limits(self):
        self.approved_partner(payoutReady=True, wallet={**engine.empty_wallet(), 'available': 900})
        self.assertIn('Minimum', self.call('post', '/api/v1/partners/me/withdrawals',
                                           {'amount': 100}).json()['error']['message'])
        self.assertIn('more than', self.call('post', '/api/v1/partners/me/withdrawals',
                                             {'amount': 5000}).json()['error']['message'])
        wid = self.call('post', '/api/v1/partners/me/withdrawals', {'amount': 500}).json()['id']
        self.db.docs[f'partnerWithdrawals/{wid}']['status'] = 'rejected'
        engine.on_withdrawal(self.db, wid)
        self.assertEqual((self.wallet()['available'], self.wallet()['onHold']), (900, 0))

    def test_paid_without_utr_not_booked(self):
        self.approved_partner()
        self.db.put('partnerWithdrawals/w1', {'partnerUid': 'p1', 'amount': 500, 'status': 'paid',
                                              'appliedStatus': 'requested'})
        self.assertEqual(engine.on_withdrawal(self.db, 'w1'), 'none')


class ApplyAndIdTests(Base):
    def test_apply_approve_issues_id_once(self):
        r = self.call('post', '/api/v1/partners/apply', {'name': 'Asha', 'phone': '+91 98765 43210',
                                                         'city': 'Kochi', 'acceptedTerms': True})
        self.assertEqual(r.json(), {'status': 'pending'})
        self.assertEqual(self.call('post', '/api/v1/partners/apply', {
            'name': 'Asha', 'phone': '9876543210', 'city': 'Kochi', 'acceptedTerms': True}).status_code, 409)
        self.db.docs['partners/p1']['status'] = 'approved'
        self.assertEqual(engine.on_partner(self.db, 'p1', before_status='pending'), 'issued')
        self.assertEqual(engine.on_partner(self.db, 'p1'), 'none')
        p = self.db.docs['partners/p1']
        self.assertEqual((p['partnerId'], p['referralLink']), ('SUDO1001', 'https://sudotag.com/?ref=SUDO1001'))
        self.assertEqual(self.db.docs['counters/partnerIds']['next'], 1002)
        self.db.docs['partners/p1']['status'] = 'suspended'
        self.assertEqual(engine.on_partner(self.db, 'p1', before_status='approved'), 'code-updated')
        self.assertFalse(self.db.docs['partnerCodes/SUDO1001']['active'])

    def test_payout_target_and_code_check(self):
        self.approved_partner()
        r = self.call('put', '/api/v1/partners/me/payout', {'method': 'bank', 'accountName': 'Asha M',
                                                            'accountNumber': '1234 5678 9012', 'ifsc': 'sbin0001234'})
        self.assertEqual(r.json()['display'], 'Asha M · A/c ••••9012 · SBIN0001234')
        self.assertTrue(self.db.docs['partners/p1']['payoutReady'])
        self.assertEqual(self.call('put', '/api/v1/partners/me/payout', {'method': 'upi', 'upiId': 'x'}).status_code,
                         400)
        t = self.call('post', '/api/v1/partners/me/target', {'key': 'growth'}).json()['target']
        self.assertEqual((t['tags'], t['bonus']), (50, 7500))
        self.assertIn('Finish', self.call('post', '/api/v1/partners/me/target',
                                          {'key': 'starter'}).json()['error']['message'])
        self.assertEqual(self.call('post', '/api/v1/partners/check-code', {'code': 'sudo-1001'}, uid=None).json(),
                         {'valid': True, 'code': 'SUDO1001'})
        self.assertEqual(self.call('post', '/api/v1/partners/check-code', {'code': 'NOPE1'}, uid=None).json(),
                         {'valid': False})


class PureTests(SimpleTestCase):
    def test_config_and_rupees(self):
        c = engine.merge_config({'commissionPerTag': '120.6', 'targets': [{'key': 'b', 'tags': 50},
                                                                          {'key': 'a', 'tags': 5}]})
        self.assertEqual((c['commissionPerTag'], [t['key'] for t in c['targets']]), (121, ['a', 'b']))
        self.assertEqual(engine._rupees(125000), '₹1,25,000')
        self.assertEqual(engine._rupees(999), '₹999')
        self.assertEqual(engine.normalize_code(' sudo-1001 '), 'SUDO1001')
        self.assertEqual(engine.normalize_phone('+91 98765-43210'), '9876543210')


class ActivationTests(Base):
    def setUp(self):
        super().setUp()
        from datetime import datetime, timezone

        self.approved_partner()
        self.db.put('users/cust', {'contactNumber': '9000000001'})
        self.db.put('qrcodes/q1', {'isAssigned': True, 'userID': 'cust',
                                   'assignedAt': datetime.fromtimestamp(self.now / 1000 - 3600, tz=timezone.utc)})

    def claim(self, passcode='4826', uid='cust', qr='q1', partner='SUDO1001'):
        return self.call('post', '/api/v1/partners/activation-claims',
                         {'qrId': qr, 'partnerId': partner, 'passcode': passcode}, uid=uid)

    def test_passcode_rules_and_claim_books_once(self):
        self.assertIn('harder to guess', self.call('post', '/api/v1/partners/me/activation-passcode',
                                                   {'passcode': '1234'}).json()['error']['message'])
        self.assertEqual(self.call('post', '/api/v1/partners/me/activation-passcode',
                                   {'passcode': '4826'}).json(), {'ok': True})
        secret = self.db.docs['partnerSecrets/p1']
        self.assertNotIn('4826', str(secret))
        r = self.claim()
        self.assertEqual(r.json(), {'ok': True, 'amount': 111, 'partnerId': 'SUDO1001'})
        c = self.db.docs['partnerCommissions/act_qrcodes_q1']
        self.assertEqual((c['status'], c['source'], c['customerUid']), ('approved', 'activation', 'cust'))
        self.assertEqual(self.wallet()['pending'], 111)
        self.assertEqual(self.claim().status_code, 409)                     # one per tag
        self.now += 7 * DAY_MS
        self.assertEqual(engine.release_one(self.db, 'act_qrcodes_q1'), 'released')

    def test_wrong_passcode_locks_after_five(self):
        self.call('post', '/api/v1/partners/me/activation-passcode', {'passcode': '4826'})
        for _ in range(5):
            self.assertEqual(self.claim('9999').json()['error']['message'], 'Partner ID or passcode is wrong.')
        self.assertIn('Try again in 30 minutes', self.claim('4826').json()['error']['message'])
        self.now += 31 * 60 * 1000
        self.assertEqual(self.claim('4826').status_code, 200)

    def test_rules(self):
        self.call('post', '/api/v1/partners/me/activation-passcode', {'passcode': '4826'})
        self.assertIn('Activate the tag first', self.claim(uid='someone').json()['error']['message'])
        self.db.put('users/cust', {'contactNumber': '+91 98765 43210'})       # partner's phone
        self.assertIn('own tags', self.claim().json()['error']['message'])
        self.db.put('users/cust', {'contactNumber': '9000000001'})
        self.now += 2 * DAY_MS
        self.assertIn('24 hours', self.claim().json()['error']['message'])

    def test_old_cloud_function_secret_still_matches(self):
        # A secret written by functions/partner_activation.js: same PBKDF2 format.
        from partners import activation

        salt = '00' * 16
        js_hash = activation.hash_passcode('4826', salt)
        self.assertTrue(activation.passcode_matches({'salt': salt, 'hash': js_hash, 'iterations': 120000}, '4826'))
