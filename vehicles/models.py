"""Vehicles and QR codes in PostgreSQL (Phase 4b).

    vehicles/{id}          -> Vehicle
    qrcodes/{id}           -> QrCode           (printed SudoTag stickers; ids never change)
    multipurpose_qrs/{id}  -> MultipurposeQr
    any subcollection under them -> VehicleSubDocument (found by listing)

Every row keeps the complete Firestore document in `document` plus typed
columns for lookups. Rows whose document disappears are kept, marked
deleted. Firestore stays the shared record (QR scan pages, Cloud Functions,
security rules and other users' apps read it); the API writes Firestore and
copies here at once.
"""

from django.db import models


class Copied(models.Model):
    document = models.JSONField(default=dict)
    synced_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        abstract = True


class Vehicle(Copied):
    id = models.CharField(max_length=128, primary_key=True)
    owner_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    registration_number = models.CharField(max_length=32, blank=True, default='', db_index=True)
    vehicle_type = models.CharField(max_length=32, blank=True, default='')
    make = models.CharField(max_length=80, blank=True, default='')
    model = models.CharField(max_length=80, blank=True, default='')
    qr_code_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    is_qr_generated = models.BooleanField(default=False)
    is_lost_mode = models.BooleanField(default=False)
    assigned_family_member_id = models.CharField(max_length=128, blank=True, default='')
    pending_transfer_id = models.CharField(max_length=128, blank=True, default='')
    created_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'vehicles_vehicle'


class QrCode(Copied):
    id = models.CharField(max_length=128, primary_key=True)
    qr_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    user_id = models.CharField(max_length=128, blank=True, default='', db_index=True)   # userID
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)  # vehicleID
    is_assigned = models.BooleanField(default=False, db_index=True)
    qr_type = models.CharField(max_length=32, blank=True, default='')
    created_at = models.DateTimeField(null=True)   # createdDateTime

    class Meta:
        db_table = 'vehicles_qr_code'


class MultipurposeQr(Copied):
    id = models.CharField(max_length=128, primary_key=True)
    qr_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    user_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    is_assigned = models.BooleanField(default=False)
    qr_type = models.CharField(max_length=32, blank=True, default='')
    category = models.CharField(max_length=64, blank=True, default='')
    created_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'vehicles_multipurpose_qr'


class VehicleSubDocument(Copied):
    path = models.CharField(max_length=500, primary_key=True)
    collection = models.CharField(max_length=64, db_index=True)   # vehicles | qrcodes | multipurpose_qrs
    parent_id = models.CharField(max_length=128, db_index=True)

    class Meta:
        db_table = 'vehicles_subdocument'


class VehiclesImport(models.Model):
    id = models.CharField(max_length=16, primary_key=True, default='full')
    finished_at = models.DateTimeField()

    class Meta:
        db_table = 'vehicles_import'
