"""Sales and lead management: leads, the calls made to them, and tags sold.

Native PostgreSQL tables (nothing here is mirrored from Firestore).
"""
from django.db import models


class Lead(models.Model):
    # Pipeline: New -> Spoke (Interested) -> Price quoted -> Ordered -> Activated
    NEW, INTERESTED, QUOTED, FOLLOW_UP, NOT_REACHABLE = 'new', 'interested', 'quoted', 'follow_up', 'not_reachable'
    NOT_INTERESTED, INVALID, WON, ACTIVATED = 'not_interested', 'invalid', 'won', 'activated'
    STATUSES = [
        (NEW, 'New'), (INTERESTED, 'Spoke / interested'), (QUOTED, 'Price quoted'), (FOLLOW_UP, 'Call back'),
        (NOT_REACHABLE, 'Not picked'), (NOT_INTERESTED, 'Not interested'),
        (INVALID, 'Wrong number'), (WON, 'Ordered'), (ACTIVATED, 'Activated'),
    ]
    OPEN = (NEW, INTERESTED, QUOTED, FOLLOW_UP, NOT_REACHABLE)

    name = models.CharField(max_length=200)
    phone = models.CharField(max_length=10, unique=True)
    city = models.CharField(max_length=100, blank=True, default='')
    source = models.CharField(max_length=60, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUSES, default=NEW, db_index=True)
    assigned_to = models.CharField(max_length=200, blank=True, default='', db_index=True)
    next_follow_up = models.DateTimeField(null=True, blank=True, db_index=True)
    attempts = models.PositiveIntegerField(default=0, help_text='Calls in a row that were not picked.')
    last_called_at = models.DateTimeField(null=True, blank=True)
    created_by = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sales_lead'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.name} ({self.phone})'


class CallLog(models.Model):
    PICKED_INTERESTED, PICKED_CALLBACK, PICKED_DECLINED = 'interested', 'callback', 'declined'
    PICKED_QUOTED = 'quoted'
    NOT_PICKED, BUSY, SWITCHED_OFF, WRONG_NUMBER = 'not_picked', 'busy', 'switched_off', 'wrong_number'
    OUTCOMES = [
        (PICKED_INTERESTED, 'Spoke: interested'), (PICKED_QUOTED, 'Spoke: price quoted'), (PICKED_CALLBACK, 'Spoke: call back later'),
        (PICKED_DECLINED, 'Spoke: not interested'), (NOT_PICKED, 'Did not pick up'),
        (BUSY, 'Busy / rejected'), (SWITCHED_OFF, 'Switched off / unreachable'),
        (WRONG_NUMBER, 'Wrong number'),
    ]
    UNANSWERED = (NOT_PICKED, BUSY, SWITCHED_OFF)

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name='calls')
    outcome = models.CharField(max_length=20, choices=OUTCOMES)
    notes = models.TextField(blank=True, default='')
    called_by = models.CharField(max_length=200, blank=True, default='')
    called_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'sales_call_log'
        ordering = ['-called_at', '-id']


class TagSale(models.Model):
    CASH, UPI, BANK, ONLINE, OTHER = 'cash', 'upi', 'bank', 'online', 'other'
    PAYMENTS = [(CASH, 'Cash'), (UPI, 'UPI'), (BANK, 'Bank transfer'), (ONLINE, 'Online / Razorpay'), (OTHER, 'Other')]
    DARK, LIGHT = 'dark', 'light'
    STYLES = [(DARK, 'Dark'), (LIGHT, 'Light')]
    DEFAULT_PRICE = 349   # sales price per tag, not including shipping

    lead = models.ForeignKey(Lead, null=True, blank=True, on_delete=models.SET_NULL, related_name='sales')
    buyer_name = models.CharField(max_length=200)
    buyer_phone = models.CharField(max_length=10, blank=True, default='')
    is_bulk = models.BooleanField(default=False)
    organisation = models.CharField(max_length=200, blank=True, default='', help_text='Company or group, for bulk orders.')
    dark_qty = models.PositiveIntegerField(default=0)
    light_qty = models.PositiveIntegerField(default=0)
    quantity = models.PositiveIntegerField(default=1, help_text='dark_qty + light_qty')
    unit_price = models.PositiveIntegerField(default=DEFAULT_PRICE, help_text='Sales price per tag in rupees, without shipping.')
    shipping_charge = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0, help_text='quantity x unit_price + shipping_charge')
    payment_mode = models.CharField(max_length=10, choices=PAYMENTS, default=CASH)
    sold_on = models.DateField(db_index=True)
    notes = models.TextField(blank=True, default='')
    recorded_by = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sales_tag_sale'
        ordering = ['-sold_on', '-id']

    @property
    def style_summary(self):
        parts = []
        if self.dark_qty:
            parts.append(f'{self.dark_qty} dark')
        if self.light_qty:
            parts.append(f'{self.light_qty} light')
        return ' · '.join(parts)

    @property
    def subtotal(self):
        return self.quantity * self.unit_price


class SoldTag(models.Model):
    """One generated QR handed over in a sale. A QR can be sold only once."""
    sale = models.ForeignKey(TagSale, on_delete=models.CASCADE, related_name='tags')
    qr_id = models.CharField(max_length=64, unique=True)

    class Meta:
        db_table = 'sales_sold_tag'
        ordering = ['id']
