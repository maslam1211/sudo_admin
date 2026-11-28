"""Phase 4b: vehicles and QR codes copied to PostgreSQL without missing anything."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase

from api.tests.fakes import FakeDB
from vehicles import sync
from vehicles.models import MultipurposeQr, QrCode, Vehicle, VehiclesImport, VehicleSubDocument

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def seed(db):
    db.put('vehicles/v1', {'ownerId': 'u1', 'registrationNumber': 'kl07ab1234', 'vehicleType': 'car', 'make': 'Maruti',
                           'model': 'Swift', 'qrCodeId': 'Q1', 'isQrGenerated': True, 'isLostMode': False,
                           'photoUrls': ['https://x/1.jpg'], 'createdAt': NOW})
    db.put('vehicles/v2', {'ownerId': 'u2', 'vehicle_number': 'KL01X1'})          # legacy field name
    db.put('qrcodes/Q1', {'qrId': 'Q1', 'userID': 'u1', 'vehicleID': 'v1', 'isAssigned': True,
                          'createdDateTime': '2026-11-01T08:00:00Z'})
    db.put('qrcodes/Q2', {'qrId': 'Q2', 'isAssigned': False, 'createdDateTime': NOW})
    db.put('multipurpose_qrs/M1', {'qrId': 'M1', 'qrType': 'pet', 'category': 'pet', 'isAssigned': True,
                                   'userID': 'u1', 'links': [{'label': 'Vet', 'url': 'https://v'}]})
    db.put('qrcodes/Q2/scans/s1', {'at': NOW})                                        # unknown subcollection


class CopyTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        seed(self.db)

    def test_everything_is_copied_with_typed_columns(self):
        stats = sync.import_everything(self.db)
        self.assertEqual(stats['qrcodes'], {'imported': 2, 'marked_deleted': 0, 'sub_documents': 1})
        v = Vehicle.objects.get(id='v1')
        self.assertEqual((v.owner_id, v.registration_number, v.qr_code_id, v.is_qr_generated),
                         ('u1', 'KL07AB1234', 'Q1', True))
        self.assertEqual(v.document['photoUrls'], ['https://x/1.jpg'])
        self.assertEqual(Vehicle.objects.get(id='v2').registration_number, 'KL01X1')
        q = QrCode.objects.get(id='Q1')
        self.assertEqual((q.user_id, q.vehicle_id, q.is_assigned), ('u1', 'v1', True))
        self.assertEqual(q.created_at, datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc))
        self.assertEqual(QrCode.objects.get(id='Q2').created_at, NOW)
        self.assertEqual(MultipurposeQr.objects.get(id='M1').category, 'pet')
        self.assertTrue(VehicleSubDocument.objects.filter(path='qrcodes/Q2/scans/s1', parent_id='Q2').exists())

    def test_frequent_run_skips_subcollection_listing_but_keeps_them(self):
        sync.import_everything(self.db)
        VehiclesImport.objects.all().delete()
        stats = sync.import_everything(self.db, subcollections=False)
        self.assertEqual(stats['qrcodes']['sub_documents'], 'not walked')
        self.assertIsNone(VehicleSubDocument.objects.get(path='qrcodes/Q2/scans/s1').deleted_at)
        self.assertFalse(VehiclesImport.objects.exists())   # only a full walk counts as a full import

    def test_deleted_documents_are_kept(self):
        sync.import_everything(self.db)
        del self.db.docs['vehicles/v2']
        del self.db.docs['qrcodes/Q2/scans/s1']
        sync.import_everything(self.db)
        self.assertEqual(Vehicle.objects.get(id='v2').registration_number, 'KL01X1')
        self.assertIsNotNone(Vehicle.objects.get(id='v2').deleted_at)
        self.assertIsNotNone(VehicleSubDocument.objects.get(path='qrcodes/Q2/scans/s1').deleted_at)

    def test_reconcile_command(self):
        out = io.StringIO()
        with mock.patch('api.management.commands.migrate_vehicles.firebase.firestore_db', return_value=self.db):
            call_command('migrate_vehicles', '--apply', stdout=out)
            self.assertIn('Reconcile OK', out.getvalue())
            self.db.docs['qrcodes/Q2']['isAssigned'] = True
            with self.assertRaises(CommandError):
                call_command('migrate_vehicles', stdout=io.StringIO())
