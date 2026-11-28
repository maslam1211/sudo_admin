"""Phase 4c: copy and reconcile (also exercises the shared api.copysync)."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase

from activity import sync
from activity.models import ActivitySubDocument, Call, Fleet, LostModeSighting, VehicleDocumentRecord, VehicleScan
from api.copysync import when
from api.tests.fakes import FakeDB

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


def seed(db):
    db.put('vehicleDocuments/d1', {'vehicleId': 'v1', 'userId': 'u1', 'documentType': 'rc', 'expiryDate': NOW,
                                   'documentUrl': 'https://sudotag.com/api/v1/documents/d1/file'})
    db.put('vehicle_scans/s1', {'vehicleId': 'v1', 'ownerId': 'u1', 'scannerId': 'u2', 'scannedAt': NOW,
                                'reportedIssue': 'Lights on'})
    db.put('fleets/f1', {'ownerId': 'u1', 'subscriptionStatus': 'active', 'subscriptionExpiresAt': NOW})
    db.put('calls/c1', {'callerId': 'u2', 'receiverId': 'u1', 'timestamp': NOW, 'callStatus': 'completed'})
    db.put('lostModeSightings/l1', {'vehicleId': 'v1', 'ownerId': 'u1', 'scannedAt': '2026-11-28T10:00:00Z',
                                    'latitude': 10.0, 'longitude': 76.2})
    db.put('calls/c1/events/e1', {'at': NOW})


class CopyTests(TestCase):
    def setUp(self):
        self.db = FakeDB()
        seed(self.db)

    def test_when_reads_every_date_shape(self):
        self.assertEqual(when(NOW), NOW)
        self.assertEqual(when('2026-11-28T10:00:00Z'), NOW)
        self.assertEqual(when(int(NOW.timestamp() * 1000)), NOW)
        self.assertIsNone(when('soon'))
        self.assertIsNone(when(True))

    def test_everything_is_copied(self):
        stats = sync.import_everything(self.db)
        self.assertEqual(stats['calls'], {'imported': 1, 'marked_deleted': 0, 'sub_documents': 1})
        self.assertEqual(stats['vehicle_transfers']['imported'], 0)
        self.assertEqual(VehicleDocumentRecord.objects.get(id='d1').document_type, 'rc')
        self.assertEqual(VehicleScan.objects.get(id='s1').document['reportedIssue'], 'Lights on')
        self.assertEqual(Fleet.objects.get(id='f1').subscription_expires_at, NOW)
        self.assertEqual(LostModeSighting.objects.get(id='l1').scanned_at, NOW)
        self.assertEqual(Call.objects.get(id='c1').receiver_id, 'u1')
        self.assertTrue(ActivitySubDocument.objects.filter(path='calls/c1/events/e1').exists())

    def test_deletions_kept_and_single_document_refresh(self):
        sync.import_everything(self.db)
        del self.db.docs['vehicle_scans/s1']
        sync.import_doc(self.db, 'vehicle_scans', 's1')
        self.assertIsNotNone(VehicleScan.objects.get(id='s1').deleted_at)
        self.db.put('calls/c2', {'callerId': 'u1'})
        sync.import_doc(self.db, 'calls', 'c2')
        self.assertEqual(Call.objects.get(id='c2').caller_id, 'u1')

    def test_reconcile_command(self):
        out = io.StringIO()
        with mock.patch('api.management.commands.migrate_activity.firebase.firestore_db', return_value=self.db):
            call_command('migrate_activity', '--apply', stdout=out)
            self.assertIn('Reconcile OK', out.getvalue())
            self.db.put('parking_spots/p1', {'userId': 'u1'})
            with self.assertRaises(CommandError):
                call_command('migrate_activity', stdout=io.StringIO())
