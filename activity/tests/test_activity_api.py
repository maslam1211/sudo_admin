"""Phase 4c batch A: scans, parking, document expiry, fleets and drivers through the API."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest import mock

from django.test import Client, TestCase

from activity.models import Fleet, FleetDriver, ParkingSpot, VehicleDocumentRecord, VehicleScan
from api.tests.fakes import FakeDB

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


class ActivityApiTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.db.put('vehicles/v1', {'ownerId': 'owner', 'registrationNumber': 'KL07AB1234'})
        self.db.put('vehicleDocuments/d1', {'userId': 'owner', 'vehicleId': 'v1', 'expiryDate': NOW})
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db)):
            p.start()
            self.addCleanup(p.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='owner'):
        extra = {'HTTP_AUTHORIZATION': f'Bearer good-{uid}'} if uid else {}
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            **extra)

    def scan(self, **over):
        r = self.call('post', '/api/v1/scans', {'vehicleId': 'v1', 'scannerName': 'Ravi', 'ownerId': 'someone-else',
                                                **over}, uid='scanner')
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()['id']

    def test_scan_owner_comes_from_the_vehicle(self):
        sid = self.scan()
        doc = self.db.docs[f'vehicle_scans/{sid}']
        self.assertEqual((doc['ownerId'], doc['scannerId'], doc['registrationNumber'], doc['resolutionStatus']),
                         ('owner', 'scanner', 'KL07AB1234', 'open'))
        self.assertEqual(VehicleScan.objects.get(id=sid).owner_id, 'owner')
        self.assertEqual(self.call('post', '/api/v1/scans', {'vehicleId': 'nope'}, uid='scanner').status_code, 404)

    def test_scan_updates_follow_who_is_who(self):
        sid = self.scan()
        url = f'/api/v1/scans/{sid}'
        self.assertEqual(self.call('patch', url, {'notificationStatus': 'sent'}, uid='stranger').status_code, 404)
        self.assertEqual(self.call('patch', url, {'notificationStatus': 'sent', 'notificationType': 'qr_scan'},
                                   uid='scanner').status_code, 200)
        self.assertEqual(self.call('patch', url, {'notificationStatus': 'wat'}, uid='scanner').status_code, 400)
        self.assertEqual(self.call('patch', url, {'reportedIssue': 'x'}, uid='owner').status_code, 403)
        self.assertEqual(self.call('patch', url, {'ownerAcknowledged': True}, uid='scanner').status_code, 403)
        self.assertEqual(self.call('patch', url, {'resolutionStatus': 'resolved'}, uid='scanner').status_code, 403)
        self.call('patch', url, {'ownerAcknowledged': True, 'resolutionStatus': 'resolved'}, uid='owner')
        doc = self.db.docs[f'vehicle_scans/{sid}']
        self.assertEqual((doc['ownerAcknowledged'], doc['resolutionStatus'], doc['resolvedBy']),
                         (True, 'resolved', 'owner'))
        self.call('patch', url, {'reportedIssue': 'Lights on', 'resolutionStatus': 'open'}, uid='scanner')
        doc = self.db.docs[f'vehicle_scans/{sid}']
        self.assertEqual((doc['reportedIssue'], doc['resolutionStatus']), ('Lights on', 'open'))
        self.assertNotIn('resolvedBy', doc)
        self.assertEqual(VehicleScan.objects.get(id=sid).document['reportedIssue'], 'Lights on')

    def test_parking_spots(self):
        r = self.call('post', '/api/v1/parking-spots', {'latitude': 10.0, 'longitude': 76.3, 'notes': 'Level 2',
                                                        'imageUrls': ['https://img/1']})
        self.assertEqual(r.status_code, 201, r.content)
        spot = r.json()['id']
        self.assertEqual(self.db.docs[f'parking_spots/{spot}']['userId'], 'owner')
        self.assertEqual(self.call('post', '/api/v1/parking-spots', {'latitude': 100, 'longitude': 0}).status_code,
                         400)
        self.assertEqual(self.call('post', '/api/v1/parking-spots',
                                   {'latitude': 1, 'longitude': 1, 'imageUrls': ['http://x']}).status_code, 400)
        self.assertEqual(self.call('delete', f'/api/v1/parking-spots/{spot}', uid='other').status_code, 404)
        self.call('delete', f'/api/v1/parking-spots/{spot}')
        self.assertNotIn(f'parking_spots/{spot}', self.db.docs)
        self.assertIsNotNone(ParkingSpot.objects.get(id=spot).deleted_at)

    def test_document_expiry_owner_only(self):
        self.assertEqual(self.call('patch', '/api/v1/documents/d1', {'expiryDate': '2027-01-31'},
                                   uid='other').status_code, 404)
        r = self.call('patch', '/api/v1/documents/d1', {'expiryDate': '2027-01-31'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.db.docs['vehicleDocuments/d1']['expiryDate'], datetime(2027, 1, 31, tzinfo=timezone.utc))
        self.assertEqual(VehicleDocumentRecord.objects.get(id='d1').expiry_date,
                         datetime(2027, 1, 31, tzinfo=timezone.utc))
        self.assertEqual(self.call('patch', '/api/v1/documents/d1', {'expiryDate': 'soon'}).status_code, 400)

    def test_fleet_limits_and_expiry_come_from_the_plan(self):
        r = self.call('post', '/api/v1/fleet/activate', {'name': 'Asha Travels', 'planId': 'starter',
                                                         'billingCycle': 'yearly', 'vehicleLimit': 9999,
                                                         'driverLimit': 9999, 'subscriptionExpiresAt': '2099-01-01'})
        self.assertEqual(r.status_code, 200, r.content)
        fid = r.json()['id']
        f = self.db.docs[f'fleets/{fid}']
        self.assertEqual((f['ownerId'], f['vehicleLimit'], f['driverLimit'], f['subscriptionStatus']),
                         ('owner', 10, 10, 'active'))
        days = (f['subscriptionExpiresAt'] - datetime.now(timezone.utc)).days
        self.assertIn(days, (364, 365))
        self.assertNotIn('gstin', f)
        again = self.call('post', '/api/v1/fleet/activate', {'name': 'Asha Travels', 'planId': 'business',
                                                             'gstin': '32abcde1234f1z5'}).json()
        self.assertEqual(again['id'], fid)                      # one fleet per owner
        self.assertEqual((self.db.docs[f'fleets/{fid}']['driverLimit'], self.db.docs[f'fleets/{fid}']['gstin']),
                         (50, '32ABCDE1234F1Z5'))
        self.assertEqual(self.call('post', '/api/v1/fleet/activate', {'name': 'X Y', 'planId': 'platinum'}).status_code,
                         400)
        self.assertEqual(self.call('patch', f'/api/v1/fleet/{fid}', {'name': 'Hack'}, uid='other').status_code, 404)
        self.assertEqual(Fleet.objects.get(id=fid).owner_id, 'owner')

    def test_drivers_respect_the_plan_and_owner(self):
        fid = self.call('post', '/api/v1/fleet/activate', {'name': 'Asha Travels', 'planId': 'starter'}).json()['id']
        self.db.docs[f'fleets/{fid}']['driverLimit'] = 1
        r = self.call('post', f'/api/v1/fleet/{fid}/drivers', {'name': 'Manu', 'contactNumber': '+91 98000 00004'})
        self.assertEqual(r.status_code, 201, r.content)
        did = r.json()['id']
        self.assertEqual(self.db.docs[f'fleet_drivers/{did}']['contactNumber'], '9800000004')
        self.assertEqual(self.call('post', f'/api/v1/fleet/{fid}/drivers',
                                   {'name': 'Two', 'contactNumber': '9800000005'}).status_code, 429)
        self.assertEqual(self.call('post', f'/api/v1/fleet/{fid}/drivers',
                                   {'name': 'X', 'contactNumber': '9800000005'}, uid='other').status_code, 404)
        self.call('put', f'/api/v1/fleet/drivers/{did}', {'name': 'Manu K', 'contactNumber': '9800000004',
                                                           'note': 'Night shift'})
        self.assertEqual(self.db.docs[f'fleet_drivers/{did}']['note'], 'Night shift')
        self.assertEqual(self.call('delete', f'/api/v1/fleet/drivers/{did}', uid='other').status_code, 404)
        self.call('delete', f'/api/v1/fleet/drivers/{did}')
        self.assertIsNotNone(FleetDriver.objects.get(id=did).deleted_at)
