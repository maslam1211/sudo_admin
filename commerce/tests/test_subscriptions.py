"""Paid plans through the API (port of product_subscriptions.js / fleet_subscriptions.js)."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

from django.test import override_settings

from accounts.models import UserSubDocument
from activity.models import Fleet
from commerce.models import PaymentClaim

from .test_phase2 import Base


class PlanBase(Base):
    def setUp(self):
        super().setUp()
        self.db.put('web_checkout_settings/default', {
            'sudoTagPrice': 199, 'shippingCharge': 49, 'scanSmartPrice': 159, 'transferProPrice': 140,
            'fleetBusinessYearly': 25000,
        })
        from commerce import sync

        sync.import_everything(self.db)

    def captured(self, payment_id, order_id, amount):
        self.payments[payment_id] = {'id': payment_id, 'status': 'captured', 'currency': 'INR',
                                     'amount': amount, 'order_id': order_id}


class ProductPlanTests(PlanBase):
    def test_order_uses_configured_price_and_tags_the_razorpay_order(self):
        body = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.assertEqual((body['amount'], body['productId'], body['name']), (15900, 'scan_smart', 'Smart'))
        self.assertEqual(self.rp_orders[0]['notes'],
                         {'type': 'product_subscription', 'userId': 'u1', 'productId': 'scan_smart'})

    def test_fallback_price_and_unknown_product(self):
        self.assertEqual(self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_pro'}).json()['amount'],
                         19900)
        self.assertEqual(self.call('post', '/api/v1/subscriptions/order', {'productId': 'gold'}).status_code, 400)

    def test_sign_in_required(self):
        self.assertEqual(self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_pro'},
                                   uid=None).status_code, 401)

    def test_confirm_activates_plan_and_copies_it(self):
        order = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.captured('pay_1', order['id'], 15900)
        res = self.call('post', '/api/v1/subscriptions/confirm', {
            'productId': 'scan_smart', 'razorpayPaymentId': 'pay_1', 'razorpayOrderId': order['id']})
        self.assertEqual(res.json()['status'], 'active')
        doc = self.db.collection('users').document('u1').collection('product_subscriptions').document('scan').get()
        data = doc.to_dict()
        self.assertEqual((data['productId'], data['amountPaise'], data['razorpayPaymentId']),
                         ('scan_smart', 15900, 'pay_1'))
        self.assertGreater(data['expiresAt'], datetime.now(timezone.utc) + timedelta(days=29))
        self.assertTrue(UserSubDocument.objects.filter(
            path='users/u1/product_subscriptions/scan').exists())
        self.assertEqual(PaymentClaim.objects.get(payment_id='pay_1').purpose,
                         f"product:u1:scan_smart:{order['id']}")
        listed = self.call('get', '/api/v1/subscriptions').json()['subscriptions']
        self.assertEqual(listed['scan']['status'], 'active')

    def test_underpayment_rejected(self):
        order = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.captured('pay_1', order['id'], 100)
        res = self.call('post', '/api/v1/subscriptions/confirm', {
            'productId': 'scan_smart', 'razorpayPaymentId': 'pay_1', 'razorpayOrderId': order['id']})
        self.assertNotEqual(res.status_code, 200)
        self.assertIn('amount', res.json()['error']['message'])
        self.assertFalse(self.db.collection('users').document('u1').collection('product_subscriptions')
                         .document('scan').get().exists)

    def test_order_made_for_someone_else_rejected(self):
        order = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}, uid='u2').json()
        self.captured('pay_1', order['id'], 15900)
        res = self.call('post', '/api/v1/subscriptions/confirm', {
            'productId': 'scan_smart', 'razorpayPaymentId': 'pay_1', 'razorpayOrderId': order['id']})
        self.assertNotEqual(res.status_code, 200)
        self.assertIn('something else', res.json()['error']['message'])

    def test_payment_cannot_pay_twice(self):
        first = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.captured('pay_1', first['id'], 15900)
        ok = self.call('post', '/api/v1/subscriptions/confirm', {
            'productId': 'scan_smart', 'razorpayPaymentId': 'pay_1', 'razorpayOrderId': first['id']})
        self.assertEqual(ok.status_code, 200)
        # Same payment against a fleet plan: refused.
        res = self.call('post', '/api/v1/fleet/subscription/confirm', {
            'planId': 'starter', 'billingCycle': 'monthly', 'fleetName': 'Fleet',
            'razorpayPaymentId': 'pay_1', 'razorpayOrderId': first['id']})
        self.assertNotEqual(res.status_code, 200)

    def test_retry_does_not_extend_the_plan(self):
        order = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.captured('pay_1', order['id'], 15900)
        body = {'productId': 'scan_smart', 'razorpayPaymentId': 'pay_1', 'razorpayOrderId': order['id']}
        self.call('post', '/api/v1/subscriptions/confirm', body)
        ref = self.db.collection('users').document('u1').collection('product_subscriptions').document('scan')
        first_expiry = ref.get().to_dict()['expiresAt']
        self.assertEqual(self.call('post', '/api/v1/subscriptions/confirm', body).status_code, 200)
        self.assertEqual(ref.get().to_dict()['expiresAt'], first_expiry)

    def test_transfer_price_follows_active_scan_plan(self):
        self.db.put('users/u1/product_subscriptions/scan', {
            'productId': 'scan_pro', 'status': 'active',
            'expiresAt': datetime.now(timezone.utc) + timedelta(days=5)})
        self.assertEqual(self.call('post', '/api/v1/subscriptions/order', {'productId': 'transfer'}).json()['amount'],
                         14000)
        self.db.put('users/u1/product_subscriptions/scan', {
            'productId': 'scan_pro', 'status': 'active',
            'expiresAt': datetime.now(timezone.utc) - timedelta(days=1)})
        self.assertEqual(self.call('post', '/api/v1/subscriptions/order', {'productId': 'transfer'}).json()['amount'],
                         4900)


class FleetPlanTests(PlanBase):
    def order(self, **extra):
        body = {'planId': 'business', 'billingCycle': 'yearly', 'fleetName': 'Kochi Cabs', **extra}
        return self.call('post', '/api/v1/fleet/subscription/order', body)

    def test_order_price_and_name_required(self):
        body = self.order().json()
        self.assertEqual((body['amount'], body['vehicleLimit'], body['billingCycle']), (2500000, 50, 'yearly'))
        self.assertEqual(self.order(fleetName='x').status_code, 400)
        self.assertEqual(self.order(planId='mega').status_code, 400)

    def test_confirm_creates_then_renews_one_fleet(self):
        first = self.order().json()
        self.captured('pay_1', first['id'], 2500000)
        res = self.call('post', '/api/v1/fleet/subscription/confirm', {
            'planId': 'business', 'billingCycle': 'yearly', 'fleetName': 'Kochi Cabs', 'gstin': '32abc',
            'razorpayPaymentId': 'pay_1', 'razorpayOrderId': first['id']}).json()
        fleet_id = res['fleetId']
        data = self.db.collection('fleets').document(fleet_id).get().to_dict()
        self.assertEqual((data['ownerId'], data['planId'], data['driverLimit'], data['gstin']),
                         ('u1', 'business', 50, '32ABC'))
        self.assertTrue(Fleet.objects.filter(pk=fleet_id).exists())

        second = self.order(planId='starter', billingCycle='monthly').json()
        self.captured('pay_2', second['id'], 99900)
        again = self.call('post', '/api/v1/fleet/subscription/confirm', {
            'planId': 'starter', 'billingCycle': 'monthly', 'fleetName': 'Kochi Cabs',
            'razorpayPaymentId': 'pay_2', 'razorpayOrderId': second['id']}).json()
        self.assertEqual(again['fleetId'], fleet_id)
        self.assertEqual(self.db.collection('fleets').document(fleet_id).get().to_dict()['planId'], 'starter')

    def test_plan_mismatch_with_razorpay_order_rejected(self):
        starter = self.order(planId='starter', billingCycle='monthly').json()
        self.captured('pay_1', starter['id'], 99900)
        # Claims the order was for business monthly at the starter price: amount check refuses it.
        res = self.call('post', '/api/v1/fleet/subscription/confirm', {
            'planId': 'business', 'billingCycle': 'monthly', 'fleetName': 'Kochi Cabs',
            'razorpayPaymentId': 'pay_1', 'razorpayOrderId': starter['id']})
        self.assertNotEqual(res.status_code, 200)


@override_settings(RAZORPAY_WEBHOOK_SECRET='whsec')
class PlanWebhookTests(PlanBase):
    def post_event(self, payment_id, order_id):
        raw = json.dumps({'event': 'payment.captured',
                          'payload': {'payment': {'entity': {'id': payment_id, 'order_id': order_id}}}}).encode()
        sig = hmac.new(b'whsec', raw, hashlib.sha256).hexdigest()
        return self.client.post('/api/v1/webhooks/razorpay', data=raw, content_type='application/json',
                                HTTP_X_RAZORPAY_SIGNATURE=sig).json()['outcome']

    def test_webhook_activates_plan_when_app_never_confirmed(self):
        order = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.captured('pay_9', order['id'], 15900)
        self.assertEqual(self.post_event('pay_9', order['id']), 'plan-activated')
        ref = self.db.collection('users').document('u1').collection('product_subscriptions').document('scan')
        expiry = ref.get().to_dict()['expiresAt']
        # App confirms afterwards: accepted, not extended.
        res = self.call('post', '/api/v1/subscriptions/confirm', {
            'productId': 'scan_smart', 'razorpayPaymentId': 'pay_9', 'razorpayOrderId': order['id']})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ref.get().to_dict()['expiresAt'], expiry)

    def test_webhook_fleet_plan(self):
        order = self.call('post', '/api/v1/fleet/subscription/order',
                          {'planId': 'starter', 'billingCycle': 'monthly', 'fleetName': 'Cabs'}).json()
        self.captured('pay_8', order['id'], 99900)
        self.assertEqual(self.post_event('pay_8', order['id']), 'plan-activated')
        fleets = list(self.db.collection('fleets').where('ownerId', '==', 'u1').stream())
        self.assertEqual(len(fleets), 1)


class RefreshPingTests(PlanBase):
    def test_webhook_activation_pings_the_device_silently(self):
        from unittest import mock

        from api import refresh_ping

        self.db.put('users/u1', {'fcmToken': 'tok-1'})
        order = self.call('post', '/api/v1/subscriptions/order', {'productId': 'scan_smart'}).json()
        self.captured('pay_7', order['id'], 15900)
        with override_settings(RAZORPAY_WEBHOOK_SECRET='whsec'), \
                mock.patch('firebase_admin.messaging.send') as send:
            outcome = PlanWebhookTests.post_event(self, 'pay_7', order['id'])
        self.assertEqual(outcome, 'plan-activated')
        message = send.call_args.args[0]
        self.assertEqual((message.token, message.data), ('tok-1', {'type': 'refresh', 'topics': 'subscriptions'}))
        self.assertIsNone(message.notification)
        self.assertTrue(message.apns.payload.aps.content_available)

    def test_ping_never_raises(self):
        from unittest import mock

        from api import refresh_ping

        self.db.put('users/u1', {'fcmToken': 'tok-1'})
        with mock.patch('firebase_admin.messaging.send', side_effect=RuntimeError('fcm down')):
            self.assertFalse(refresh_ping.send(self.db, 'u1', 'fleet'))
        self.assertFalse(refresh_ping.send(self.db, 'nobody', 'fleet'))
