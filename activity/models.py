"""Phase 4c data in PostgreSQL (copied by activity.sync through api.copysync).

    vehicleDocuments            -> VehicleDocumentRecord  (metadata; files are in private storage / Cloudinary)
    vehicle_scans               -> VehicleScan
    vehicle_transfers           -> VehicleTransfer
    parking_spots               -> ParkingSpot
    fleets, fleet_drivers,
    fleet_shift_logs            -> Fleet, FleetDriver, FleetShiftLog
    calls                       -> Call
    lostModeSightings           -> LostModeSighting
    lostModeNotificationHistory -> LostModeNotification
    any subcollection           -> ActivitySubDocument

Each row keeps the full Firestore document in `document`; typed columns are
for lookups. Deleted documents are kept, marked deleted.
"""

from django.db import models


class Copied(models.Model):
    id = models.CharField(max_length=200, primary_key=True)
    document = models.JSONField(default=dict)
    synced_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        abstract = True


class VehicleDocumentRecord(Copied):
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    user_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    document_type = models.CharField(max_length=40, blank=True, default='')
    expiry_date = models.DateTimeField(null=True)
    uploaded_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_vehicle_document'


class VehicleScan(Copied):
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    scanner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    scanned_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'activity_vehicle_scan'


class VehicleTransfer(Copied):
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    from_owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    to_user_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    to_contact = models.CharField(max_length=40, blank=True, default='', db_index=True)
    status = models.CharField(max_length=24, blank=True, default='', db_index=True)
    initiated_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_vehicle_transfer'


class ParkingSpot(Copied):
    user_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    created_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_parking_spot'


class Fleet(Copied):
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    subscription_status = models.CharField(max_length=24, blank=True, default='')
    subscription_expires_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_fleet'


class FleetDriver(Copied):
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    fleet_id = models.CharField(max_length=128, blank=True, default='', db_index=True)

    class Meta:
        db_table = 'activity_fleet_driver'


class FleetShiftLog(Copied):
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    fleet_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    driver_id = models.CharField(max_length=128, blank=True, default='')
    started_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_fleet_shift_log'


class Call(Copied):
    caller_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    receiver_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    vehicle_id = models.CharField(max_length=128, blank=True, default='')
    call_status = models.CharField(max_length=32, blank=True, default='')
    timestamp = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'activity_call'


class LostModeSighting(Copied):
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    qr_id = models.CharField(max_length=128, blank=True, default='')
    scanned_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'activity_lost_mode_sighting'


class LostModeNotification(Copied):
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    status = models.CharField(max_length=24, blank=True, default='')
    created_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_lost_mode_notification'


class ActivitySubDocument(models.Model):
    path = models.CharField(max_length=500, primary_key=True)
    collection = models.CharField(max_length=64, db_index=True)
    parent_id = models.CharField(max_length=200, db_index=True)
    document = models.JSONField(default=dict)
    synced_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'activity_subdocument'
