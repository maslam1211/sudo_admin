"""Phase 4c collections: which Firestore collection goes to which table."""

from __future__ import annotations

from api import copysync
from api.copysync import Table, text, when

from .models import (
    ActivitySubDocument, Call, Fleet, FleetDriver, FleetShiftLog, LostModeNotification, LostModeSighting,
    ParkingSpot, VehicleDocumentRecord, VehicleScan, VehicleTransfer,
)

TABLES = [
    Table('vehicleDocuments', VehicleDocumentRecord,
          lambda d: {'vehicle_id': text(d.get('vehicleId'), 128), 'user_id': text(d.get('userId'), 128),
                     'document_type': text(d.get('documentType'), 40), 'expiry_date': when(d.get('expiryDate')),
                     'uploaded_at': when(d.get('uploadedAt'))}),
    Table('vehicle_scans', VehicleScan,
          lambda d: {'vehicle_id': text(d.get('vehicleId'), 128), 'owner_id': text(d.get('ownerId'), 128),
                     'scanner_id': text(d.get('scannerId'), 128), 'scanned_at': when(d.get('scannedAt'))}),
    Table('vehicle_transfers', VehicleTransfer,
          lambda d: {'vehicle_id': text(d.get('vehicleId'), 128), 'from_owner_id': text(d.get('fromOwnerId'), 128),
                     'to_user_id': text(d.get('toUserId'), 128), 'to_contact': text(d.get('toContact'), 40),
                     'status': text(d.get('status'), 24), 'initiated_at': when(d.get('initiatedAt'))}),
    Table('parking_spots', ParkingSpot,
          lambda d: {'user_id': text(d.get('userId'), 128), 'created_at': when(d.get('createdAt'))}),
    Table('fleets', Fleet,
          lambda d: {'owner_id': text(d.get('ownerId'), 128),
                     'subscription_status': text(d.get('subscriptionStatus'), 24),
                     'subscription_expires_at': when(d.get('subscriptionExpiresAt'))}),
    Table('fleet_drivers', FleetDriver,
          lambda d: {'owner_id': text(d.get('ownerId'), 128), 'fleet_id': text(d.get('fleetId'), 128)}),
    Table('fleet_shift_logs', FleetShiftLog,
          lambda d: {'owner_id': text(d.get('ownerId'), 128), 'fleet_id': text(d.get('fleetId'), 128),
                     'driver_id': text(d.get('driverId'), 128), 'started_at': when(d.get('startedAt'))}),
    Table('calls', Call,
          lambda d: {'caller_id': text(d.get('callerId'), 128), 'receiver_id': text(d.get('receiverId'), 128),
                     'vehicle_id': text(d.get('vehicleId'), 128), 'call_status': text(d.get('callStatus'), 32),
                     'timestamp': when(d.get('timestamp'))}),
    Table('lostModeSightings', LostModeSighting,
          lambda d: {'vehicle_id': text(d.get('vehicleId'), 128), 'owner_id': text(d.get('ownerId'), 128),
                     'qr_id': text(d.get('qrId'), 128), 'scanned_at': when(d.get('scannedAt'))}),
    Table('lostModeNotificationHistory', LostModeNotification,
          lambda d: {'vehicle_id': text(d.get('vehicleId'), 128), 'owner_id': text(d.get('ownerId'), 128),
                     'status': text(d.get('status'), 24), 'created_at': when(d.get('createdAt'))}),
]


def import_everything(db, *, subcollections: bool = True) -> dict:
    return copysync.import_everything(db, TABLES, ActivitySubDocument, subcollections=subcollections)


def import_doc(db, collection: str, doc_id: str) -> None:
    copysync.import_doc(db, TABLES, ActivitySubDocument, collection, doc_id)


def reconcile(db):
    return copysync.reconcile(db, TABLES, ActivitySubDocument)
