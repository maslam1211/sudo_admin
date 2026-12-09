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
