"""Public CivicSense page (/civic-sense/)."""

from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import resolve, reverse

from civic.service import CATEGORIES
from landing import views

CA = 'admin_app.civic_admin'


def _campaign(**over):
    row = {
        'id': 'c1', 'title': 'Park straight', 'description': 'Line up with the bay.',
        'cover_url': 'https://res.cloudinary.com/x/cover.jpg', 'category_label': 'Parking tips',
        'link_url': 'https://sudotag.com/tips', 'state': 'live',
    }
    row.update(over)
    return row


def _stats(total=120):
    return {'totalReports': total, 'resolvedReports': 80, 'ownerAcknowledgements': 64,
            'activeReporters': 41, 'activeCampaigns': 2, 'updated_at': None}


def _leader(name, pts, lid='a1b2c3d4e5f6a7b8c9d0'):
    return {'id': lid, 'name': name, 'month_points': pts, 'total': pts, 'level_name': 'Civic helper'}


@override_settings(ALLOWED_HOSTS=['testserver'])
class CivicSensePageTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def get(self, campaigns=None, stats=None, leaders=None, fail=False):
        side = RuntimeError('firestore down') if fail else None
        with mock.patch('admin_app.views.db', new=object()), \
                mock.patch(f'{CA}.list_campaigns', side_effect=side,
                           return_value=campaigns or []), \
                mock.patch(f'{CA}.get_stats', side_effect=side,
                           return_value=stats or _stats(0)), \
                mock.patch(f'{CA}.get_leaderboard', return_value=leaders or []):
            return self.client.get(reverse('civic_sense'))

    def test_url(self):
        self.assertEqual(reverse('civic_sense'), '/civic-sense/')
        self.assertEqual(resolve('/civic-sense/').func, views.civic_sense)

    def test_renders_core_sections_without_data(self):
        res = self.get()
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('See a problem?', html)
        self.assertIn('id="how"', html)
        self.assertIn('id="points"', html)
        self.assertIn('No points yet this month', html)
        self.assertNotIn('aria-label="CivicSense so far"', html)
        self.assertNotIn('id="awareness"', html)

    def test_issue_types_match_the_app(self):
        self.assertEqual({k for k, *_ in views.CIVIC_ISSUE_TYPES}, CATEGORIES)
        html = self.get().content.decode()
        for _key, label, _desc, _icon in views.CIVIC_ISSUE_TYPES:
            self.assertIn(label, html)

    def test_points_and_levels_come_from_civic_rules(self):
        from admin_app import civic_admin as ca

        html = self.get().content.decode()
        self.assertIn(f"+{ca.POINTS['report_verified']}", html)
        self.assertIn(f"+{ca.POINTS['report_resolved']}", html)
        for _min, _key, name in ca.LEVELS:
            self.assertIn(name, html)

    def test_store_links(self):
        html = self.get().content.decode()
        self.assertIn(views.PLAY_STORE_URL.replace('&', '&amp;'), html)
        self.assertIn(views.APP_STORE_URL, html)

    def test_stats_hidden_below_threshold_shown_above(self):
        low = self.get(stats=_stats(views.CIVIC_STATS_MIN_REPORTS - 1)).content.decode()
        self.assertNotIn('aria-label="CivicSense so far"', low)
        cache.clear()
        high = self.get(stats=_stats(views.CIVIC_STATS_MIN_REPORTS)).content.decode()
        self.assertIn('aria-label="CivicSense so far"', high)
        self.assertIn('Problems resolved', high)

    def test_leaderboard_shows_names_points_not_ids(self):
        html = self.get(leaders=[_leader('Asha K.', 42), _leader('SudoTag member', 30, 'ffffeeeeddddccccbbbb')]).content.decode()
        self.assertIn('Asha K.', html)
        self.assertIn('42 pts', html)
        self.assertIn('SudoTag member', html)
        self.assertNotIn('a1b2c3d4e5f6a7b8c9d0', html)
        self.assertNotIn('ffffeeeeddddccccbbbb', html)
        self.assertNotIn('No points yet this month', html)

    def test_only_live_campaigns_shown(self):
        html = self.get(campaigns=[
            _campaign(),
            _campaign(id='c2', title='Scheduled one', state='scheduled'),
            _campaign(id='c3', title='Hidden one', state='hidden'),
        ]).content.decode()
        self.assertIn('id="awareness"', html)
        self.assertIn('Park straight', html)
        self.assertNotIn('Scheduled one', html)
        self.assertNotIn('Hidden one', html)

    def test_campaign_links_must_be_https(self):
        html = self.get(campaigns=[_campaign(
            link_url='javascript:alert(1)', cover_url='http://insecure.example/x.jpg',
        )]).content.decode()
        self.assertIn('Park straight', html)
        self.assertNotIn('javascript:alert', html)
        self.assertNotIn('http://insecure.example', html)

    def test_campaign_text_is_escaped(self):
        html = self.get(campaigns=[_campaign(title='<script>x()</script>')]).content.decode()
        self.assertNotIn('<script>x()</script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_firestore_failure_still_renders(self):
        res = self.get(fail=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn('See a problem?', res.content.decode())

    def test_public_data_is_cached(self):
        with mock.patch('admin_app.views.db', new=object()), \
                mock.patch(f'{CA}.list_campaigns', return_value=[]) as campaigns, \
                mock.patch(f'{CA}.get_stats', return_value=_stats(0)), \
                mock.patch(f'{CA}.get_leaderboard', return_value=[]):
            self.client.get(reverse('civic_sense'))
            self.client.get(reverse('civic_sense'))
        self.assertEqual(campaigns.call_count, 1)

    def test_linked_from_header_and_footer(self):
        html = self.client.get(reverse('help')).content.decode()
        self.assertGreaterEqual(html.count('href="/civic-sense/"'), 2)
