"""Scan security: short-lived scan sessions and an event log.

No raw coordinates are stored. Only a coarse distance (rounded to 10 m), the
state and reason codes are kept, and events are purged after a retention period.
"""
from django.db import models


class SecuritySettings(models.Model):
    """Single row (pk=1) holding every tunable value, editable in the admin."""
    MODE_OBSERVE = 'observe'
    MODE_ENFORCE = 'enforce'

    enabled = models.BooleanField(default=True)
    mode = models.CharField(max_length=10, default=MODE_OBSERVE,
                            choices=[(MODE_OBSERVE, 'Observe only (log, never block)'),
                                     (MODE_ENFORCE, 'Enforce (block)')])
    collect_location = models.BooleanField(default=True, help_text='Ask scanners to verify their location.')
    radius_m = models.PositiveIntegerField(default=100)
    max_accuracy_m = models.PositiveIntegerField(default=150, help_text='Ignore fixes less accurate than this.')
    parking_fresh_hours = models.PositiveIntegerField(default=24)
    session_ttl_sec = models.PositiveIntegerField(default=60)
    velocity_limit = models.PositiveIntegerField(default=8, help_text='Scans per 10 min from one network for one QR before HIGH_RISK.')
    retention_days = models.PositiveIntegerField(default=30)
    verified_session_ttl_sec = models.PositiveIntegerField(default=600, help_text='How long a scanner stays phone-verified.')

    class Meta:
        verbose_name_plural = 'Security settings'

    def __str__(self):
        return f'Scan security ({self.mode})'

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class ScanSession(models.Model):
    token_hash = models.CharField(max_length=64, unique=True)
    qr_id = models.CharField(max_length=64, db_index=True)
    state = models.CharField(max_length=20)
    reasons = models.CharField(max_length=200, blank=True, default='')
    distance_m = models.IntegerField(null=True, blank=True)
    accuracy_m = models.IntegerField(null=True, blank=True)
    ip_hash = models.CharField(max_length=32, db_index=True)
    ua_hash = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    verified_phone = models.CharField(max_length=10, blank=True, default='')
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    dev_hash = models.CharField(max_length=32, blank=True, default='')


class ScanEvent(models.Model):
    KIND_SCAN = 'scan'
    KIND_CONTACT = 'contact'

    qr_id = models.CharField(max_length=64, db_index=True)
    kind = models.CharField(max_length=10)
    action = models.CharField(max_length=30, blank=True, default='')
    state = models.CharField(max_length=20, blank=True, default='')
    reasons = models.CharField(max_length=200, blank=True, default='')
    token_status = models.CharField(max_length=20, blank=True, default='')
    would_block = models.BooleanField(default=False)
    ip_hash = models.CharField(max_length=32, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']


class QrProtection(models.Model):
    """Per-QR switch: contact by call/SMS needs a phone-verified scanner.

    Turned on when the owner reports a scan, or by the owner in the app."""
    qr_id = models.CharField(max_length=64, unique=True)
    owner_uid = models.CharField(max_length=128, db_index=True)
    require_phone_verify = models.BooleanField(default=False)
    reported_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class ScanContact(models.Model):
    """One contact attempt, as the owner sees it in Scan Activity."""
    qr_id = models.CharField(max_length=64, db_index=True)
    vehicle_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    owner_uid = models.CharField(max_length=128, blank=True, default='', db_index=True)
    action = models.CharField(max_length=30)
    state = models.CharField(max_length=20, blank=True, default='')
    verified_phone = models.CharField(max_length=10, blank=True, default='')
    blocked = models.BooleanField(default=False)
    reported = models.BooleanField(default=False)
    reported_at = models.DateTimeField(null=True, blank=True)
    ip_hash = models.CharField(max_length=32, blank=True, default='')
    dev_hash = models.CharField(max_length=32, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']


class ScannerFlag(models.Model):
    """A scanner the owner reported on one QR. Only this scanner is restricted;
    everyone else uses the QR normally.

    kind: 'device' (browser cookie), 'ip' (network, short-lived because networks are shared)
    or 'phone' (a mobile number the scanner verified)."""
    KIND_DEVICE, KIND_IP, KIND_PHONE = 'device', 'ip', 'phone'

    qr_id = models.CharField(max_length=64, db_index=True)
    kind = models.CharField(max_length=10)
    value = models.CharField(max_length=64)
    owner_uid = models.CharField(max_length=128, db_index=True)
    contact_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
