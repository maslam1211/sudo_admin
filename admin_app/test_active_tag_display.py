from unittest import mock

from django.test import TestCase
from django.urls import reverse

from .models import ActiveTagDisplay

DEFAULT = ActiveTagDisplay.DEFAULT_EXTRA


class ActiveTagDisplayTests(TestCase):
    url = reverse('set_active_tag_extra')

    def setUp(self):
        patcher = mock.patch('admin_app.views.db')
        self.db = patcher.start()
        self.addCleanup(patcher.stop)
        self.doc = self.db.collection.return_value.document.return_value

    def _login(self):
        session = self.client.session
        session['admin'] = True
        session.save()

    def test_default_matches_app_fallback(self):
        self.assertEqual(ActiveTagDisplay.current_extra(), 100)

    def test_requires_admin(self):
        self.client.post(self.url, {'extra': '50'})
        self.assertEqual(ActiveTagDisplay.current_extra(), DEFAULT)
        self.doc.set.assert_not_called()

    def test_admin_saves_extra_and_writes_app_config(self):
        self._login()
        self.client.post(self.url, {'extra': '500'})
        self.assertEqual(ActiveTagDisplay.current_extra(), 500)
        self.db.collection.assert_called_with('appConfig')
        self.db.collection.return_value.document.assert_called_with('activeTagDisplay')
        self.assertEqual(self.doc.set.call_args.args[0]['extra'], 500)
        self.client.post(self.url, {'extra': '0'})
        self.assertEqual(ActiveTagDisplay.current_extra(), 0)
        self.assertEqual(ActiveTagDisplay.objects.count(), 1)

    def test_firestore_failure_saves_nothing(self):
        self._login()
        self.doc.set.side_effect = RuntimeError('down')
        self.client.post(self.url, {'extra': '500'})
        self.assertEqual(ActiveTagDisplay.current_extra(), DEFAULT)

    def test_rejects_bad_values(self):
        self._login()
        for bad in ('-5', 'abc', '', '1.5', '99999999'):
            self.client.post(self.url, {'extra': bad})
        self.assertEqual(ActiveTagDisplay.current_extra(), DEFAULT)
        self.doc.set.assert_not_called()

    def test_get_not_allowed(self):
        self._login()
        self.assertEqual(self.client.get(self.url).status_code, 405)


class ActiveQrCountPageTests(TestCase):
    page = reverse('active_qr_count')
    url = reverse('set_active_tag_extra')

    def setUp(self):
        for target, value in (('admin_app.views.db', None), ('admin_app.views._real_qr_counts', (500, 40))):
            patcher = mock.patch(target, return_value=value) if value else mock.patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        session = self.client.session
        session['admin'] = True
        session.save()

    def test_page_shows_real_extra_and_total(self):
        ActiveTagDisplay.objects.create(pk=1, extra=60)
        r = self.client.get(self.page)
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.context['real'], r.context['extra'], r.context['shown']), (40, 60, 100))

    def test_page_requires_admin(self):
        self.client.session.flush()
        self.client.logout()
        self.assertEqual(self.client.get(self.page).status_code, 302)

    def test_save_redirects_to_page(self):
        r = self.client.post(self.url, {'extra': '5'})
        self.assertRedirects(r, self.page, fetch_redirect_response=False)

    def test_total_sets_extra_to_difference(self):
        self.client.post(self.url, {'total': '250'})
        self.assertEqual(ActiveTagDisplay.current_extra(), 210)

    def test_total_below_real_rejected(self):
        self.client.post(self.url, {'total': '10'})
        self.assertEqual(ActiveTagDisplay.current_extra(), DEFAULT)
