import datetime as dt

from django.test import TestCase
from django.utils import timezone

from sales import service
from sales.models import CallLog, Lead, TagSale


def lead(**kw):
    return service.create_lead({'name': 'Anu', 'phone': '98470 12345', **kw}, 'me@x.com')


class CallRules(TestCase):
    def setUp(self):
        self.lead = lead()
        self.now = timezone.now()

    def call(self, outcome, **kw):
        return service.log_call(self.lead, {'outcome': outcome, **kw}, 'me@x.com', now=self.now)

    def test_not_picked_schedules_retry_and_counts_attempts(self):
        self.call('not_picked')
        self.assertEqual((self.lead.status, self.lead.attempts), (Lead.NOT_REACHABLE, 1))
        self.assertEqual(self.lead.next_follow_up, self.now + dt.timedelta(hours=2))
        self.call('busy')
        self.assertEqual(self.lead.next_follow_up, self.now + dt.timedelta(hours=24))
        self.call('switched_off')
        self.call('not_picked')
        self.assertEqual(self.lead.attempts, 4)
        self.assertEqual(self.lead.next_follow_up, self.now + dt.timedelta(hours=48))

    def test_picking_up_resets_attempts(self):
        self.call('not_picked')
        self.call('interested')
        self.assertEqual((self.lead.status, self.lead.attempts), (Lead.INTERESTED, 0))

    def test_callback_needs_a_future_time(self):
        with self.assertRaises(service.SalesError):
            self.call('callback')
        with self.assertRaises(service.SalesError):
            self.call('callback', next_follow_up=(timezone.localtime(self.now) - dt.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M'))
        self.call('callback', next_follow_up=(timezone.localtime(self.now) + dt.timedelta(days=1)).strftime('%Y-%m-%dT%H:%M'))
        self.assertEqual(self.lead.status, Lead.FOLLOW_UP)

    def test_declined_and_wrong_number_clear_the_follow_up(self):
        self.call('not_picked')
        self.call('declined')
        self.assertEqual((self.lead.status, self.lead.next_follow_up), (Lead.NOT_INTERESTED, None))
        self.call('wrong_number')
        self.assertEqual(self.lead.status, Lead.INVALID)

    def test_due_count_only_counts_open_leads_past_their_time(self):
        self.lead.status, self.lead.next_follow_up = Lead.NOT_REACHABLE, timezone.now() - dt.timedelta(minutes=1)
        self.lead.save()
        other = service.create_lead({'name': 'B', 'phone': '9847012346'}, 'x')
        other.status, other.next_follow_up = Lead.NOT_INTERESTED, timezone.now() - dt.timedelta(days=1)
        other.save()
        self.assertEqual(service.due_count(), 1)


class Leads(TestCase):
    def test_phone_is_normalised_and_unique(self):
        self.assertEqual(lead().phone, '9847012345')
        with self.assertRaises(service.SalesError):
            service.create_lead({'name': 'Dup', 'phone': '+91 9847012345'}, 'x')
        with self.assertRaises(service.SalesError):
            service.create_lead({'name': 'Bad', 'phone': '12345'}, 'x')


class Sales(TestCase):
    def test_sale_computes_total_and_marks_lead_won(self):
        l = lead()
        s = service.record_sale({'quantity': '3', 'unit_price': '299', 'payment_mode': 'upi'}, 'me', lead=l)
        l.refresh_from_db()
        self.assertEqual((s.total, s.buyer_name, s.buyer_phone), (897, 'Anu', '9847012345'))
        self.assertEqual((l.status, l.next_follow_up), (Lead.WON, None))

    def test_walk_in_sale_needs_a_name_and_valid_numbers(self):
        with self.assertRaises(service.SalesError):
            service.record_sale({'quantity': '1', 'unit_price': '100'}, 'me')
        with self.assertRaises(service.SalesError):
            service.record_sale({'buyer_name': 'X', 'quantity': '0', 'unit_price': '100'}, 'me')
        with self.assertRaises(service.SalesError):
            service.record_sale({'buyer_name': 'X', 'quantity': '1', 'unit_price': '100', 'payment_mode': 'gold'}, 'me')
        tomorrow = (timezone.localdate() + dt.timedelta(days=1)).isoformat()
        with self.assertRaises(service.SalesError):
            service.record_sale({'buyer_name': 'X', 'quantity': '1', 'unit_price': '1', 'sold_on': tomorrow}, 'me')
        self.assertEqual(TagSale.objects.count(), 0)


class Pages(TestCase):
    def login(self):
        s = self.client.session
        s['admin'], s['email'] = True, 'me@x.com'
        s.save()

    def test_requires_admin(self):
        self.assertEqual(self.client.get('/admin/sales/').status_code, 302)
        self.assertEqual(self.client.get('/admin/sales/alerts/').status_code, 401)

    def test_pages_and_flow(self):
        self.login()
        for tab in ('queue', 'leads', 'sales'):
            self.assertEqual(self.client.get(f'/admin/sales/?tab={tab}').status_code, 200)
        r = self.client.post('/admin/sales/leads/add/', {'name': 'Anu', 'phone': '9847012345'})
        l = Lead.objects.get()
        self.assertRedirects(r, f'/admin/sales/leads/{l.pk}/')
        self.client.post(f'/admin/sales/leads/{l.pk}/', {'action': 'call', 'outcome': 'not_picked'})
        self.assertEqual(CallLog.objects.count(), 1)
        self.assertEqual(self.client.get(f'/admin/sales/leads/{l.pk}/').status_code, 200)
        self.client.post('/admin/sales/sales/add/', {'lead_id': l.pk, 'quantity': '2', 'unit_price': '300'})
        self.assertEqual(TagSale.objects.get().total, 600)
        self.assertEqual(self.client.get('/admin/sales/export/sales/').status_code, 200)
        self.assertEqual(self.client.get('/admin/sales/export/leads/').status_code, 200)
        self.assertEqual(self.client.get('/admin/sales/?tab=sales').status_code, 200)


class LayoutFallback(TestCase):
    """If the new layout fails (it once did, only on the server), the classic layout is shown with the error."""

    def login(self):
        s = self.client.session
        s['admin'], s['email'] = True, 'me@x.com'
        s.save()

    def broken_new_layout(self):
        from unittest.mock import patch
        from django.shortcuts import render as real_render

        def render(request, template, *a, **kw):
            if not template.startswith('sales_legacy/'):
                raise ValueError('boom-new-layout')
            return real_render(request, template, *a, **kw)
        return patch('sales.views.render', side_effect=render)

    def test_every_page_falls_back_and_shows_the_error_to_the_admin(self):
        self.login()
        l = Lead.objects.create(name='Anu', phone='9847012345')
        service.record_sale({'quantity': '1', 'tag_ids': 'QR0001'}, 'me', lead=l)
        with self.broken_new_layout():
            for url in ('/admin/sales/', '/admin/sales/?tab=leads', '/admin/sales/?tab=sales',
                        '/admin/sales/?tab=pipeline', f'/admin/sales/leads/{l.pk}/'):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200, url)
                body = r.content.decode()
                self.assertIn('boom-new-layout', body, url)
                self.assertIn('ValueError: boom-new-layout', body, url)   # the one-line summary on the banner
                self.assertIn('classic layout', body, url)

    def test_forms_still_work_in_the_classic_layout(self):
        self.login()
        with self.broken_new_layout():
            r = self.client.post('/admin/sales/leads/add/', {'name': 'Anu', 'phone': '9847012345'})
            l = Lead.objects.get()
            self.assertRedirects(r, f'/admin/sales/leads/{l.pk}/', fetch_redirect_response=False)
            self.client.post(f'/admin/sales/leads/{l.pk}/', {'action': 'call', 'outcome': 'quoted'})
            self.assertEqual(Lead.objects.get().status, Lead.QUOTED)
            self.assertEqual(self.client.get(f'/admin/sales/leads/{l.pk}/').status_code, 200)

    def test_new_layout_is_used_when_it_works(self):
        self.login()
        body = self.client.get('/admin/sales/').content.decode()
        self.assertIn('sl-stats', body)
        self.assertNotIn('classic layout', body)
