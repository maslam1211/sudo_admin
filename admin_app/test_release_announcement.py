"""Release announcement push (was the Cloud Function onAppVersionPublished)."""

from unittest import mock

from django.test import SimpleTestCase, override_settings

from admin_app import app_version_service as svc


class ReleaseAnnouncementTests(SimpleTestCase):
    def test_only_a_higher_build_announces(self):
        self.assertIsNone(svc.build_announcement('android', {'latestBuild': 110}, 110))
        self.assertIsNone(svc.build_announcement('android', {'latestBuild': 111, 'notifyUsers': False}, 110))
        m = svc.build_announcement('android', {'latestBuild': 111, 'latestVersion': '1.1.60'}, 110)
        self.assertEqual((m.topic, m.notification.title), ('app_update_android', 'Update available'))
        self.assertEqual(m.notification.body, 'A new version of SudoTag (1.1.60) is ready. Tap to update.')
        self.assertEqual(m.data['notification_id'], 'app_update_android_111')
        ios = svc.build_announcement('ios', {'latestBuild': 111, 'minSupportedBuild': 111}, 0)
        self.assertEqual((ios.notification.title, ios.data['mandatory']), ('Update required', 'true'))
        self.assertIn('apps.apple.com', ios.data['store_url'])

    def test_waits_for_cloud_functions_to_retire(self):
        with mock.patch('firebase_admin.messaging.send') as send:
            self.assertFalse(svc.announce_release('android', {'latestBuild': 111}, 110))
            send.assert_not_called()
            with override_settings(CLOUD_FUNCTIONS_RETIRED=True):
                self.assertTrue(svc.announce_release('android', {'latestBuild': 111}, 110))
            send.assert_called_once()
