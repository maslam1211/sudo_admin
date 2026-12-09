from django.test import TestCase
from django.urls import reverse

from .models import ActiveTagDisplay


class ActiveTagDisplayTests(TestCase):
    url = reverse('set_active_tag_extra')

    def _login(self):
        session = self.client.session
        session['admin'] = True
        session.save()

    def test_default_extra_is_zero(self):
        self.assertEqual(ActiveTagDisplay.current_extra(), 0)

    def test_requires_admin(self):
        self.client.post(self.url, {'extra': '50'})
        self.assertEqual(ActiveTagDisplay.current_extra(), 0)

    def test_admin_saves_and_updates_extra(self):
        self._login()
        self.client.post(self.url, {'extra': '500'})
        self.assertEqual(ActiveTagDisplay.current_extra(), 500)
        self.client.post(self.url, {'extra': '0'})
        self.assertEqual(ActiveTagDisplay.current_extra(), 0)
        self.assertEqual(ActiveTagDisplay.objects.count(), 1)

    def test_rejects_bad_values(self):
        self._login()
        for bad in ('-5', 'abc', '', '1.5', '99999999'):
            self.client.post(self.url, {'extra': bad})
        self.assertEqual(ActiveTagDisplay.current_extra(), 0)

    def test_get_not_allowed(self):
        self._login()
        self.assertEqual(self.client.get(self.url).status_code, 405)
