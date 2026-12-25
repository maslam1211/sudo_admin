import datetime as dt
import random

from django.test import TestCase
from django.utils import timezone

from sales import service
from sales.models import CallLog, Lead, SoldTag, TagSale

NAMES = ['അനു', '😀 Emoji', '<script>alert(1)</script>', "O'Brien \"Q\"", 'x' * 200, 'A', '{{ 7*7 }}', '{% load x %}', 'ñandú', ' ', 'ا']


class FuzzPages(TestCase):
    def test_every_page_renders_with_awkward_data(self):
        rnd = random.Random(7)
        now = timezone.now()
        for i, name in enumerate(NAMES * 3):
            l = Lead.objects.create(
                name=name.strip() or 'blank', phone=f'98470{i:05d}', city=rnd.choice(['', 'Kochi', 'y' * 100]),
                source=rnd.choice(['', 'IG', 'Ref', 'z' * 60]), notes=rnd.choice(['', 'line1\nline2', '<b>x</b>']),
                assigned_to=rnd.choice(['', 'a@b.c', 'Ravi']), status=rnd.choice([s for s, _ in Lead.STATUSES]),
                attempts=rnd.randint(0, 9),
                next_follow_up=rnd.choice([None, now - dt.timedelta(seconds=rnd.randint(1, 10 ** 7)), now + dt.timedelta(seconds=rnd.randint(1, 10 ** 7))]),
                last_called_at=rnd.choice([None, now - dt.timedelta(days=3)]))
            for _ in range(rnd.randint(0, 3)):
                CallLog.objects.create(lead=l, outcome=rnd.choice([o for o, _ in CallLog.OUTCOMES]), notes=rnd.choice(['', 'hi\n<i>']), called_by='x')
            if rnd.random() < .5:
                n = rnd.randint(1, 60)
                ids = [f'QR{i:03d}{j:04d}' for j in range(rnd.randint(0, n))]
                dark = rnd.randint(0, n)
                service.record_sale({'order_type': rnd.choice(['individual', 'bulk']), 'dark_qty': dark, 'light_qty': n - dark,
                                     'tag_style': rnd.choice(['dark', 'light']), 'quantity': n, 'buyer_name': 'B' * rnd.randint(1, 200),
                                     'organisation': rnd.choice(['', 'Fleet <x>']), 'tag_ids': ' '.join(ids), 'shipping_charge': rnd.choice([0, 80]),
                                     'payment_mode': rnd.choice(['cash', 'upi'])}, 'me', lead=rnd.choice([l, None]))
        s = self.client.session
        s['admin'], s['email'] = True, 'me@x.com'
        s.save()
        urls = ['/admin/sales/', '/admin/sales/?tab=leads', '/admin/sales/?tab=sales', '/admin/sales/?tab=pipeline',
                '/admin/sales/?tab=pipeline&range=7', '/admin/sales/?tab=leads&q=a', '/admin/sales/?tab=leads&status=won',
                '/admin/sales/?tab=sales&q=QR', '/admin/sales/export/sales/', '/admin/sales/export/leads/']
        urls += [f'/admin/sales/leads/{l.pk}/' for l in Lead.objects.all()]
        for u in urls:
            r = self.client.get(u)
            self.assertEqual(r.status_code, 200, u)
        self.assertGreater(TagSale.objects.count(), 3)
