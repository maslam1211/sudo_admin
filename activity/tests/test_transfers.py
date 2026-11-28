"""Vehicle ownership transfer through the API (replaces finalizeVehicleOwnershipTransfer)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import Client, TestCase

from activity.models import VehicleTransfer
from api.errors import ApiError
from api.tests.fakes import FakeDB, fake_run_transaction
from vehicles.models import QrCode, Vehicle


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


def _msg91(phone, code):
    if code != '1234':
        raise ApiError('invalid-argument', 'Incorrect code. Please try again.')


class TransferTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.db.put('users/seller', {'fullName': 'Asha', 'contactNumber': '9800000001'})
        self.db.put('users/buyer', {'fullName': 'Bob', 'contactNumber': '9800000002'})
        self.db.put('vehicles/v1', {'ownerId': 'seller', 'ownerFullName': 'Asha', 'ownerContact': '9800000001',
                                    'registrationNumber': 'KL07AB1234', 'qrCodeId': 'Q1',
                                    'assignedFamilyMemberId': 'f1', 'pendingTransferId': None})
        self.db.put('qrcodes/Q1', {'qrId': 'Q1', 'userID': 'seller', 'vehicleID': 'v1', 'isAssigned': True})
        self.msg91 = mock.patch('api.routers.otp._verify_with_msg91', side_effect=_msg91)
        self.pushes = mock.patch('admin_app.fcm_push.send_push_to_user')
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db),
                  mock.patch('api.firebase.run_transaction', side_effect=fake_run_transaction)):
            p.start()
            self.addCleanup(p.stop)
        self.checked = self.msg91.start()
        self.addCleanup(self.msg91.stop)
        self.push = self.pushes.start()
        self.addCleanup(self.pushes.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='seller'):
        extra = {'HTTP_AUTHORIZATION': f'Bearer good-{uid}'} if uid else {}
        if method == 'get':
            return self.client.get(path, **extra)
        return self.client.post(path, data=json.dumps(body or {}), content_type='application/json', **extra)

    def start(self, contact='9800000002', **over):
        r = self.call('post', '/api/v1/transfers', {'vehicleId': 'v1', 'toContact': contact, **over})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_buyer_with_account_completes_after_both_codes(self):
        body = self.start('+91 98000 00002', toUserId='attacker')
        tid = body['transfer']['id']
        self.assertTrue(body['buyerHasAccount'])
        self.assertEqual(self.db.docs[f'vehicle_transfers/{tid}']['toUserId'], 'buyer')   # found by the server
        self.assertEqual(self.db.docs['vehicles/v1']['pendingTransferId'], tid)
        self.assertEqual(self.call('post', f'/api/v1/transfers/{tid}/buyer-verify', {'otp': '1234'}).json()
                         ['error']['message'], 'Seller has not completed verification yet.')
        self.assertEqual(self.call('post', f'/api/v1/transfers/{tid}/seller-verify', {'otp': '9999'}).status_code, 400)
        self.assertEqual(self.db.docs[f'vehicle_transfers/{tid}']['status'], 'created')
        self.call('post', f'/api/v1/transfers/{tid}/seller-verify', {'otp': '1234'})
        self.assertEqual(self.checked.call_args_list[-1].args[0], '+919800000001')       # seller's number
        r = self.call('post', f'/api/v1/transfers/{tid}/buyer-verify', {'otp': '1234'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()['completed'])
        self.assertEqual(self.checked.call_args_list[-1].args[0], '+919800000002')       # buyer's number
        v = self.db.docs['vehicles/v1']
        self.assertEqual((v['ownerId'], v['ownerFullName'], v['ownerContact'], v['assignedFamilyMemberId'],
                          v['pendingTransferId']), ('buyer', 'Bob', '9800000002', None, None))
        self.assertEqual(self.db.docs['qrcodes/Q1']['userID'], 'buyer')
        self.assertEqual(self.db.docs[f'vehicle_transfers/{tid}']['status'], 'completed')
        self.assertEqual(Vehicle.objects.get(id='v1').owner_id, 'buyer')
        self.assertEqual(QrCode.objects.get(id='Q1').user_id, 'buyer')
        self.assertEqual(VehicleTransfer.objects.get(id=tid).status, 'completed')
        self.assertEqual(self.push.call_count, 2)

    def test_buyer_without_account_claims_after_signing_up(self):
        tid = self.start('9800000003', toOwnerName='Chitra')['transfer']['id']
        self.call('post', f'/api/v1/transfers/{tid}/seller-verify', {'otp': '1234'})
        r = self.call('post', f'/api/v1/transfers/{tid}/buyer-verify', {'otp': '1234'}).json()
        self.assertFalse(r['completed'])
        self.assertEqual(self.db.docs[f'vehicle_transfers/{tid}']['status'], 'awaiting_claim')
        self.db.put('users/chitra', {'fullName': 'Chitra K', 'contactNumber': '9800000003'})
        self.db.put('users/other', {'fullName': 'Other', 'contactNumber': '9800000009'})
        self.assertIsNone(self.call('get', '/api/v1/transfers/claimable', uid='other').json()['transfer'])
        self.assertEqual(self.call('post', f'/api/v1/transfers/{tid}/claim', uid='other').status_code, 403)
        self.assertEqual(self.call('get', '/api/v1/transfers/claimable', uid='chitra').json()['transfer']['id'], tid)
        r = self.call('post', f'/api/v1/transfers/{tid}/claim', uid='chitra')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((self.db.docs['vehicles/v1']['ownerId'], self.db.docs['vehicles/v1']['ownerFullName']),
                         ('chitra', 'Chitra K'))
        again = self.call('post', f'/api/v1/transfers/{tid}/claim', uid='chitra').json()   # retry
        self.assertTrue(again['alreadyCompleted'])

    def test_only_one_transfer_at_a_time_and_owner_only(self):
        self.assertEqual(self.call('post', '/api/v1/transfers', {'vehicleId': 'v1', 'toContact': '9800000002'},
                                   uid='buyer').status_code, 404)
        self.assertEqual(self.call('post', '/api/v1/transfers', {'vehicleId': 'v1',
                                                                 'toContact': '9800000001'}).status_code, 400)
        first = self.start()['transfer']['id']
        r = self.call('post', '/api/v1/transfers', {'vehicleId': 'v1', 'toContact': '9800000002'})
        self.assertEqual((r.status_code, r.json()['error']['transferId']), (409, first))
        self.assertEqual(self.call('post', f'/api/v1/transfers/{first}/seller-verify', {'otp': '1234'},
                                   uid='buyer').status_code, 404)
        self.call('post', f'/api/v1/transfers/{first}/cancel')
        self.assertEqual(self.db.docs[f'vehicle_transfers/{first}']['status'], 'cancelled')
        self.assertIsNone(self.db.docs['vehicles/v1']['pendingTransferId'])
        self.start()                                                   # free again

    def test_expired_and_changed_hands(self):
        tid = self.start()['transfer']['id']
        self.db.docs[f'vehicle_transfers/{tid}']['expiresAt'] = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.assertIn('expired', self.call('post', f'/api/v1/transfers/{tid}/seller-verify',
                                           {'otp': '1234'}).json()['error']['message'])
        self.db.docs[f'vehicle_transfers/{tid}']['expiresAt'] = datetime.now(timezone.utc) + timedelta(days=1)
        self.call('post', f'/api/v1/transfers/{tid}/seller-verify', {'otp': '1234'})
        self.db.docs['vehicles/v1']['ownerId'] = 'someone-else'          # changed meanwhile
        r = self.call('post', f'/api/v1/transfers/{tid}/buyer-verify', {'otp': '1234'})
        self.assertEqual(r.json()['error']['message'], 'This vehicle no longer belongs to the seller.')
        self.assertEqual(self.db.docs['qrcodes/Q1']['userID'], 'seller')
        self.assertEqual(self.push.call_count, 0)
