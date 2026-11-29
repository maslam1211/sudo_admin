"""Phase 4b: vehicle and QR writes through the API (write-through to Firestore + PostgreSQL)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest import mock

from django.test import Client, TestCase

from api.tests.fakes import FakeDB, fake_run_transaction
from vehicles import service
from vehicles.models import MultipurposeQr, QrCode, Vehicle

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


class VehicleApiTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.db.put('users/u1', {'fullName': 'Asha'})
        self.db.put('qrcodes/Q1', {'qrId': 'Q1', 'isAssigned': False})
        self.db.put('qrcodes/QTAKEN', {'qrId': 'QTAKEN', 'isAssigned': True, 'userID': 'u2', 'vehicleID': 'vx'})
        self.db.put('vehicles/vOld', {'ownerId': 'u2', 'registrationNumber': 'KL01AA1111'})
        self.db.put('family_members/f1', {'ownerId': 'u1', 'name': 'Mom', 'contactNumber': '9800000009'})
        self.db.put('family_members/fX', {'ownerId': 'u2', 'name': 'Not mine'})
        self.db.put('multipurpose_qrs/M1', {'qrId': 'M1', 'purpose': 'multipurpose', 'isAssigned': False})
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db),
                  mock.patch('api.firebase.run_transaction', side_effect=fake_run_transaction)):
            p.start()
            self.addCleanup(p.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='u1'):
        extra = {'HTTP_AUTHORIZATION': f'Bearer good-{uid}'} if uid else {}
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            **extra)

    def add(self, **over):
        body = {'registrationNumber': 'kl-07 ab 1234', 'vehicleType': 'car', 'make': 'Maruti', 'model': 'Swift',
                'yearOfManufacturing': '2020', 'ownerContact': '+91 98000 00001', **over}
        return self.call('post', '/api/v1/vehicles', body)

    def test_first_vehicle_makes_pending_referral_successful(self):
        self.db.put('users/ref1', {'fullName': 'Ravi', 'referralStats': {'pendingReferrals': 1}})
        self.db.put('referrals/r1', {'referrerUserId': 'ref1', 'referredUserId': 'u1', 'status': 'pending'})
        self.assertEqual(self.add().status_code, 201)
        self.assertEqual(self.db.docs['referrals/r1']['status'], 'successful')
        stats = self.db.docs['users/ref1']['referralStats']
        self.assertEqual((stats['pendingReferrals'], stats['successfulReferrals']), (0, 1))

    def test_add_with_qr_links_both_documents(self):
        r = self.add(qrId='Q1')
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertTrue(body['qrLinked'])
        vid = body['vehicle']['id']
        v = self.db.docs[f'vehicles/{vid}']
        self.assertEqual((v['ownerId'], v['registrationNumber'], v['ownerFullName'], v['ownerContact']),
                         ('u1', 'KL07AB1234', 'Asha', '9800000001'))
        self.assertEqual((v['qrCodeId'], v['isQrGenerated'], v['isLostMode'], v['photoUrls']), ('Q1', True, False, []))
        q = self.db.docs['qrcodes/Q1']
        self.assertEqual((q['isAssigned'], q['userID'], q['vehicleID']), (True, 'u1', vid))
        self.assertIsInstance(q['assignedAt'], datetime)      # server clock
        self.assertEqual(Vehicle.objects.get(id=vid).qr_code_id, 'Q1')
        self.assertTrue(QrCode.objects.get(id='Q1').is_assigned)

    def test_add_refuses_duplicates_and_taken_qr(self):
        r = self.add(registrationNumber='KL01AA1111')
        self.assertEqual(r.status_code, 409)
        self.assertIn('already exists', r.json()['error']['message'])
        r = self.add(qrId='QTAKEN')
        self.assertEqual(r.json()['error']['message'], 'This SudoTag is already activated by another account.')
        self.assertTrue(r.json()['error']['qrConflict'])
        self.assertFalse(any(p.startswith('vehicles/') and d.get('ownerId') == 'u1' for p, d in self.db.docs.items()))

    def test_qr_claimed_between_check_and_link_removes_the_new_vehicle(self):
        real = service.link_qr

        def claimed_meanwhile(db, uid, qr_id, vehicle_id):
            db.docs['qrcodes/Q1'].update({'isAssigned': True, 'userID': 'someone'})
            return real(db, uid, qr_id, vehicle_id)

        with mock.patch.object(service, 'link_qr', side_effect=claimed_meanwhile):
            r = self.add(qrId='Q1')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(any(p.startswith('vehicles/') and d.get('ownerId') == 'u1' for p, d in self.db.docs.items()))
        self.assertFalse(Vehicle.objects.filter(owner_id='u1', deleted_at__isnull=True).exists())

    def test_link_rules(self):
        vid = self.add().json()['vehicle']['id']
        self.assertEqual(self.call('post', '/api/v1/qr/Q1/link', {'vehicleId': vid}, uid='u2').json()['error']
                         ['message'], 'You can only link a SudoTag to your own vehicle.')
        self.assertEqual(self.call('post', '/api/v1/qr/Q1/link', {'vehicleId': vid}).status_code, 200)
        self.assertEqual(self.call('post', '/api/v1/qr/Q1/link', {'vehicleId': vid}).status_code, 200)   # retry ok
        vid2 = self.add(registrationNumber='KL07AB9999').json()['vehicle']['id']
        err = self.call('post', '/api/v1/qr/Q1/link', {'vehicleId': vid2}).json()['error']
        self.assertEqual((err['message'], err['ownVehicleId']),
                         ('This SudoTag is already linked to another of your vehicles.', vid))
        self.db.put('qrcodes/Q2', {'qrId': 'Q2', 'isAssigned': False})
        self.assertEqual(self.call('post', '/api/v1/qr/Q2/link', {'vehicleId': vid}).json()['error']['message'],
                         'This vehicle already has a SudoTag linked.')

    def test_edit_only_changes_details_and_only_for_the_owner(self):
        vid = self.add(qrId='Q1').json()['vehicle']['id']
        self.assertEqual(self.call('patch', f'/api/v1/vehicles/{vid}', {'make': 'X'}, uid='u2').status_code, 404)
        r = self.call('patch', f'/api/v1/vehicles/{vid}', {'make': 'Hyundai', 'registrationNumber': 'kl07ab1234',
                                                          'ownerId': 'u2', 'qrCodeId': 'HACK', 'isLostMode': True})
        self.assertEqual(r.status_code, 200, r.content)
        v = self.db.docs[f'vehicles/{vid}']
        self.assertEqual((v['make'], v['ownerId'], v['qrCodeId'], v['isLostMode']), ('Hyundai', 'u1', 'Q1', False))
        self.assertEqual(self.call('patch', f'/api/v1/vehicles/{vid}',
                                   {'registrationNumber': 'KL01AA1111'}).status_code, 409)

    def test_photos_lost_mode_assignment_delete(self):
        vid = self.add().json()['vehicle']['id']
        self.assertEqual(self.call('put', f'/api/v1/vehicles/{vid}/photos',
                                   {'photoUrls': ['http://x']}).status_code, 400)
        self.call('put', f'/api/v1/vehicles/{vid}/photos', {'photoUrls': ['https://a', 'https://b']})
        self.assertEqual(self.db.docs[f'vehicles/{vid}']['photoUrls'], ['https://a', 'https://b'])
        self.call('put', f'/api/v1/vehicles/{vid}/lost-mode', {'isLostMode': True})
        self.assertIsNotNone(self.db.docs[f'vehicles/{vid}']['lostModeEnabledAt'])
        self.call('put', f'/api/v1/vehicles/{vid}/lost-mode', {'isLostMode': False})
        self.assertIsNone(self.db.docs[f'vehicles/{vid}']['lostModeEnabledAt'])
        self.assertEqual(self.call('put', f'/api/v1/vehicles/{vid}/assignment',
                                   {'assignedFamilyMemberId': 'fX'}).status_code, 404)
        self.call('put', f'/api/v1/vehicles/{vid}/assignment',
                  {'assignedFamilyMemberId': 'f1', 'assignedUntil': '2026-12-01T10:00:00Z'})
        v = self.db.docs[f'vehicles/{vid}']
        self.assertEqual((v['assignedFamilyMemberName'], v['assignedFamilyMemberContact']), ('Mom', '9800000009'))
        self.call('put', f'/api/v1/vehicles/{vid}/assignment', {})
        self.assertNotIn('assignedFamilyMemberId', self.db.docs[f'vehicles/{vid}'])
        self.assertEqual(self.call('delete', f'/api/v1/vehicles/{vid}', uid='u2').status_code, 404)
        self.call('delete', f'/api/v1/vehicles/{vid}')
        self.assertNotIn(f'vehicles/{vid}', self.db.docs)
        self.assertIsNotNone(Vehicle.objects.get(id=vid).deleted_at)

    def test_add_with_family_member_defaults_to_24_hours(self):
        vid = self.add(assignedFamilyMemberId='f1').json()['vehicle']['id']
        until = self.db.docs[f'vehicles/{vid}']['assignedUntil']
        self.assertGreater((until - datetime.now(timezone.utc)).total_seconds(), 23 * 3600)

    def test_multipurpose_activate_and_edit(self):
        r = self.call('post', '/api/v1/multipurpose-qrs/M1/activate',
                      {'title': 'Bruno', 'category': 'pet', 'categoryLabel': 'Pet', 'contactNumber': '+919800000001',
                       'details': {'breed': 'Beagle'},
                       'links': [{'title': 'Instagram', 'value': '@bruno'}, {'title': 'x', 'value': 'too short'}]})
        self.assertEqual(r.status_code, 200, r.content)
        m = self.db.docs['multipurpose_qrs/M1']
        self.assertEqual((m['isAssigned'], m['userID'], m['contactNumber'], m['details']),
                         (True, 'u1', '9800000001', {'breed': 'Beagle'}))
        self.assertEqual(m['links'], [{'title': 'Instagram', 'value': '@bruno'}])
        self.assertEqual(self.call('post', '/api/v1/multipurpose-qrs/M1/activate',
                                   {'title': 'Mine', 'category': 'pet', 'contactNumber': '9811111111'},
                                   uid='u2').status_code, 400)
        self.assertEqual(self.call('patch', '/api/v1/multipurpose-qrs/M1', {'title': 'x'}, uid='u2').status_code, 404)
        self.call('patch', '/api/v1/multipurpose-qrs/M1', {'contactPaused': True, 'note': 'Call if found',
                                                           'contactNumber': '0000000000', 'userID': 'u2'})
        m = self.db.docs['multipurpose_qrs/M1']
        self.assertEqual((m['contactPaused'], m['note'], m['contactNumber'], m['userID']),
                         (True, 'Call if found', '9800000001', 'u1'))
        self.assertEqual(MultipurposeQr.objects.get(id='M1').user_id, 'u1')
