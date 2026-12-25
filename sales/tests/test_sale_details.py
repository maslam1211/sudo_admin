import datetime as dt
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from sales import lookups, service
from sales.models import CallLog, Lead, SoldTag, TagSale


def mk(phone='9847012345', name='Anu', source=''):
    return service.create_lead({'name': name, 'phone': phone, 'source': source}, 'me')


class SaleDetails(TestCase):
    def test_price_defaults_to_349_and_shipping_is_added_to_the_total(self):
        s = service.record_sale({'buyer_name': 'X', 'quantity': '2', 'shipping_charge': '60'}, 'me')
        self.assertEqual((s.unit_price, s.shipping_charge, s.total, s.subtotal), (349, 60, 758, 698))

    def test_individual_dark_or_light(self):
        d = service.record_sale({'buyer_name': 'X', 'quantity': '3', 'tag_style': 'dark'}, 'me')
        l = service.record_sale({'buyer_name': 'Y', 'quantity': '1'}, 'me')
        self.assertEqual((d.dark_qty, d.light_qty, d.is_bulk), (3, 0, False))
        self.assertEqual((l.dark_qty, l.light_qty), (0, 1))
        with self.assertRaises(service.SalesError):
            service.record_sale({'buyer_name': 'Z', 'quantity': '1', 'tag_style': 'neon'}, 'me')

    def test_bulk_order_mixes_styles_and_keeps_organisation(self):
        s = service.record_sale({'order_type': 'bulk', 'buyer_name': 'Ravi', 'organisation': 'City Fleet',
                                 'dark_qty': '40', 'light_qty': '10', 'unit_price': '299', 'shipping_charge': '500'}, 'me')
        self.assertEqual((s.is_bulk, s.organisation, s.quantity, s.total), (True, 'City Fleet', 50, 50 * 299 + 500))
        self.assertEqual(s.style_summary, '40 dark · 10 light')
        with self.assertRaises(service.SalesError):
            service.record_sale({'order_type': 'bulk', 'buyer_name': 'R', 'dark_qty': '0', 'light_qty': '0'}, 'me')

    def test_tag_ids_are_split_checked_and_sold_only_once(self):
        s = service.record_sale({'buyer_name': 'X', 'quantity': '3', 'tag_ids': 'QR0001, QR0002\nQR0002 QR0003'}, 'me')
        self.assertEqual(list(s.tags.values_list('qr_id', flat=True)), ['QR0001', 'QR0002', 'QR0003'])
        with self.assertRaises(service.SalesError) as e:
            service.record_sale({'buyer_name': 'Y', 'quantity': '1', 'tag_ids': 'QR0002'}, 'me')
        self.assertIn('Already sold', str(e.exception))
        with self.assertRaises(service.SalesError):
            service.record_sale({'buyer_name': 'Y', 'quantity': '1', 'tag_ids': 'AAAA1 BBBB2'}, 'me')
        with self.assertRaises(service.SalesError):
            service.record_sale({'buyer_name': 'Y', 'quantity': '1', 'tag_ids': 'ab'}, 'me')
        self.assertEqual(TagSale.objects.count(), 1)
        s.delete()   # removing a sale frees its tags
        self.assertEqual(SoldTag.objects.count(), 0)


class Pipeline(TestCase):
    def test_price_quoted_then_order_then_activated(self):
        l = mk()
        service.log_call(l, {'outcome': 'quoted', 'next_follow_up': (timezone.localtime() + dt.timedelta(days=1)).strftime('%Y-%m-%dT%H:%M')}, 'me')
        self.assertEqual(l.status, Lead.QUOTED)
        with self.assertRaises(service.SalesError):
            service.mark_activated(l)
        service.record_sale({'quantity': '1'}, 'me', lead=l)
        self.assertEqual((l.status, l.next_follow_up), (Lead.WON, None))
        service.mark_activated(l)
        self.assertEqual(l.status, Lead.ACTIVATED)
        service.record_sale({'quantity': '1'}, 'me', lead=l)   # a repeat order does not undo activation
        self.assertEqual(l.status, Lead.ACTIVATED)

    def test_report_counts_every_stage_a_lead_reached_by_source(self):
        a, b, c = mk('9847000001', 'A', 'Instagram'), mk('9847000002', 'B', 'Instagram'), mk('9847000003', 'C', 'Referral')
        service.log_call(a, {'outcome': 'quoted'}, 'me')
        service.log_call(a, {'outcome': 'declined'}, 'me')           # quoted, then said no: still counted as quoted
        service.log_call(b, {'outcome': 'interested'}, 'me')
        service.record_sale({'quantity': '2', 'shipping_charge': '50'}, 'me', lead=b)
        service.mark_activated(b)
        service.log_call(c, {'outcome': 'not_picked'}, 'me')
        r = service.pipeline_report()
        self.assertEqual([(f['label'], f['count']) for f in r['funnel']],
                         [('Lead', 3), ('Spoke', 2), ('Price quoted', 2), ('Order', 1), ('Activated', 1)])
        ig = next(x for x in r['sources'] if x['source'] == 'Instagram')
        self.assertEqual((ig['leads'], ig['ordered'], ig['conversion'], ig['tags'], ig['revenue']), (2, 1, 50, 2, 748))
        self.assertEqual(r['sources'][0]['source'], 'Instagram')   # best source first
        self.assertEqual(service.pipeline_report(days=7)['total']['leads'], 3)
        Lead.objects.update(created_at=timezone.now() - dt.timedelta(days=40))
        self.assertEqual(service.pipeline_report(days=30)['total']['leads'], 0)


class Lookups(TestCase):
    def setUp(self):
        cache.clear()

    def doc(self, id_, **data):
        return SimpleNamespace(id=id_, to_dict=lambda: data)

    def test_qr_search_filters_by_style_hides_sold_and_sorts_free_first(self):
        docs = [self.doc('QR0001', stickerTheme='dark', isAssigned=False), self.doc('QR0002', isAssigned=True),
                self.doc('QR0003', stickerTheme='dark', isAssigned=True), self.doc('QR0004', stickerTheme='dark', isAssigned=False),
                self.doc('QRMP01', purpose='multipurpose_call_bridge')]
        SoldTag.objects.create(sale=TagSale.objects.create(buyer_name='x', sold_on=timezone.localdate()), qr_id='QR0004')
        fake = MagicMock()
        fake.collection.return_value.where.return_value.where.return_value.limit.return_value.stream.return_value = docs
        with patch('sales.lookups._db', return_value=fake):
            rows, err = lookups.search_qrs('QR', 'dark')
        self.assertEqual((err, [r['id'] for r in rows]), ('', ['QR0001', 'QR0003']))
        self.assertEqual(rows[0], {'id': 'QR0001', 'style': 'dark', 'assigned': False})

    def test_qr_search_reports_an_error_instead_of_failing(self):
        with patch('sales.lookups._db', side_effect=RuntimeError('403')):
            rows, err = lookups.search_qrs('QR')
        self.assertEqual(rows, [])
        self.assertIn('Type the ID', err)

    def test_admin_search_matches_name_or_email_and_caches(self):
        users = [self.doc('1', emailAddress='ravi@x.com', fullName='Ravi K'), self.doc('2', emailAddress='sana@x.com', fullName='Sana'),
                 self.doc('3', fullName='No Email')]
        fake = MagicMock()
        fake.collection.return_value.where.return_value.stream.return_value = users
        with patch('sales.lookups._db', return_value=fake) as db:
            self.assertEqual([p['email'] for p in lookups.search_admins('rav')[0]], ['ravi@x.com'])
            self.assertEqual(len(lookups.search_admins('')[0]), 2)
            self.assertEqual(db.call_count, 1)

    def test_lookup_endpoint_needs_admin(self):
        self.assertEqual(self.client.get('/admin/sales/lookup/qr/').status_code, 401)
        s = self.client.session
        s['admin'] = True
        s.save()
        with patch('sales.lookups.search_qrs', return_value=([{'id': 'QR0009', 'style': 'light', 'assigned': False}], '')):
            self.assertEqual(self.client.get('/admin/sales/lookup/qr/?q=QR').json()['results'][0]['id'], 'QR0009')
        self.assertEqual(self.client.get('/admin/sales/lookup/nope/').status_code, 404)
        self.assertEqual(self.client.get('/admin/sales/?tab=pipeline').status_code, 200)
