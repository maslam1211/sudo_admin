"""CivicSense through the API (port of civic_sense.js callables)."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import Client, SimpleTestCase, TestCase, override_settings

from api.tests.fakes import FakeDB, fake_run_transaction
from civic import evidence, service
from files import uploads
from files.models import StoredFile

REQ = 'req-12345678'


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


def _jpeg() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new('RGB', (8, 8), (200, 10, 10)).save(out, 'JPEG')
    return out.getvalue()


class Base(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        o = override_settings(PRIVATE_MEDIA_ROOT=self.media)
        o.enable()
        self.addCleanup(o.disable)
        self.db = FakeDB()
        self.db.put('users/rep', {'fullName': 'Asha Mary Kurian', 'civicTermsAcceptedVersion': '1.0.0'})
        self.db.put('users/own', {'fullName': 'Bob', 'fcmToken': 'tok-own'})
        self.db.put('vehicles/v1', {'ownerId': 'own', 'registrationNumber': 'KL07AB1234'})
        for p in (mock.patch('api.firebase.verify_id_token', side_effect=_verify),
                  mock.patch('api.firebase.firestore_db', return_value=self.db),
                  mock.patch('admin_app.civic_admin._run_tx', side_effect=fake_run_transaction),
                  mock.patch('firebase_admin.messaging.send', return_value='mid')):
            p.start()
            self.addCleanup(p.stop)
        self.client = Client()

    def call(self, method, path, body=None, uid='rep'):
        return getattr(self.client, method)(path, data=json.dumps(body or {}), content_type='application/json',
                                            HTTP_AUTHORIZATION=f'Bearer good-{uid}')

    def photo(self, uid='rep', request_id=REQ):
        return uploads.save_upload(uid, 'civic_evidence', _jpeg(), {'requestId': request_id})['id']

    def report(self, uid='rep', request_id=REQ, **extra):
        body = {'clientRequestId': request_id, 'category': 'wrong_parking',
                'location': {'lat': 9.93, 'lng': 76.26, 'accuracyM': 8}, 'evidenceIds': [self.photo(uid, request_id)],
                'vehicleNumber': 'kl 07 ab 1234', 'description': 'Call me on 98765 43210 www.x.com',
                'address': 'MG Road, Kochi', 'termsVersion': '1.0.0', **extra}
        return self.call('post', '/api/v1/civic/reports', body, uid=uid)


class ReportTests(Base):
    def test_private_upload_has_no_public_link(self):
        r = uploads.save_upload('rep', 'civic_evidence', _jpeg(), {'requestId': REQ})
        self.assertEqual(r['url'], '')
        self.assertEqual(StoredFile.objects.get(id=r['id']).visibility, StoredFile.PRIVATE)
        self.assertEqual(self.client.get(f"/api/v1/media/{r['id']}.jpg").status_code, 404)

    def test_matched_plate_alerts_owner_privately(self):
        r = self.report()
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        doc_id = body['docId']
        report = self.db.docs[f'civic_reports/{doc_id}']
        self.assertEqual((report['vehicleNumber'], report['vehicleNumberMasked'], report['status']),
                         ('KL07AB1234', 'KL07••••34', 'submitted'))
        self.assertTrue(report['evidencePaths'][0].startswith('stored:'))
        self.assertNotIn('ownerUid', report)
        alert = self.db.docs[f'civic_owner_alerts/{doc_id}']
        self.assertEqual(alert['ownerUid'], 'own')
        self.assertNotIn('reporterUid', alert)
        self.assertEqual(alert['descriptionSafe'], 'Call me on [number removed] [link removed]')
        priv = self.db.docs[f'civic_reports_private/{doc_id}']
        self.assertEqual((priv['matchStatus'], priv['ownerNotificationStatus']), ('matched', 'sent'))
        # Same answer when nothing matched.
        other = self.report(request_id='req-87654321', vehicleNumber='KA01ZZ9999',
                            location={'lat': 12.97, 'lng': 77.59})
        self.assertEqual(set(other.json()), set(body))
        self.assertEqual(other.json()['status'], 'submitted')

    def test_retry_returns_same_report(self):
        first = self.report().json()
        again = self.call('post', '/api/v1/civic/reports', {
            'clientRequestId': REQ, 'category': 'wrong_parking', 'location': {'lat': 9.93, 'lng': 76.26},
            'evidenceIds': [self.photo()], 'termsVersion': '1.0.0'}).json()
        self.assertEqual(again['docId'], first['docId'])

    def test_photo_must_be_mine_and_for_this_request(self):
        stranger = self.photo(uid='own')
        r = self.call('post', '/api/v1/civic/reports', {
            'clientRequestId': REQ, 'category': 'other', 'location': {'lat': 9.9, 'lng': 76.2},
            'evidenceIds': [stranger], 'termsVersion': '1.0.0'})
        self.assertIn('could not be verified', r.json()['error']['message'])
        other_request = self.photo(request_id='req-00000000')
        r = self.call('post', '/api/v1/civic/reports', {
            'clientRequestId': REQ, 'category': 'other', 'location': {'lat': 9.9, 'lng': 76.2},
            'evidenceIds': [other_request], 'termsVersion': '1.0.0'})
        self.assertEqual(r.status_code, 400)

    def test_terms_and_validation(self):
        self.db.put('users/rep', {'fullName': 'Asha'})
        self.assertIn('terms first', self.report().json()['error']['message'])
        self.db.put('users/rep', {'fullName': 'Asha', 'civicTermsAcceptedVersion': '1.0.0'})
        self.assertEqual(self.report(category='speeding').status_code, 400)
        self.assertEqual(self.report(location={'lat': 0, 'lng': 0}).status_code, 400)
        self.assertEqual(self.report(vehicleNumber='AB1').status_code, 400)

    def test_duplicate_nearby_refused(self):
        self.report()
        r = self.report(request_id='req-22222222')
        self.assertEqual(r.status_code, 429)
        self.assertIn('few minutes ago', r.json()['error']['message'])

    def test_reporter_reads_own_photo_only(self):
        doc_id = self.report().json()['docId']
        r = self.client.get(f'/api/v1/civic/reports/{doc_id}/evidence/0', HTTP_AUTHORIZATION='Bearer good-rep')
        self.assertEqual((r.status_code, r['Content-Type']), (200, 'image/jpeg'))
        r = self.client.get(f'/api/v1/civic/reports/{doc_id}/evidence/0', HTTP_AUTHORIZATION='Bearer good-own')
        self.assertEqual(r.status_code, 404)

    def test_withdraw_closes_owner_alert(self):
        doc_id = self.report().json()['docId']
        self.assertEqual(self.call('post', f'/api/v1/civic/reports/{doc_id}/withdraw', uid='own').status_code, 404)
        self.assertEqual(self.call('post', f'/api/v1/civic/reports/{doc_id}/withdraw').json(), {'ok': True})
        self.assertEqual(self.db.docs[f'civic_reports/{doc_id}']['status'], 'withdrawn')
        self.assertEqual(self.db.docs[f'civic_owner_alerts/{doc_id}']['ownerStatus'], 'resolved')
        self.assertEqual(self.call('post', f'/api/v1/civic/reports/{doc_id}/withdraw').status_code, 400)


class OwnerTests(Base):
    def test_resolve_awards_points_and_resolves_report(self):
        doc_id = self.report().json()['docId']
        r = self.call('post', f'/api/v1/civic/alerts/{doc_id}/respond', {'action': 'resolve'}, uid='own')
        self.assertEqual(r.json(), {'ok': True, 'ownerStatus': 'resolved'})
        self.assertEqual(self.db.docs[f'civic_reports/{doc_id}']['status'], 'resolved')
        self.assertEqual(self.db.docs['civic_points/own']['total'], 5)      # fast response
        self.assertEqual(self.db.docs['civic_points/rep']['total'], 10)     # report resolved
        again = self.call('post', f'/api/v1/civic/alerts/{doc_id}/respond', {'action': 'resolve'}, uid='own')
        self.assertEqual(again.status_code, 400)

    def test_only_owner_and_dispute_needs_reason(self):
        doc_id = self.report().json()['docId']
        self.assertEqual(self.call('post', f'/api/v1/civic/alerts/{doc_id}/respond',
                                   {'action': 'acknowledge'}).status_code, 404)
        self.assertEqual(self.call('post', f'/api/v1/civic/alerts/{doc_id}/respond',
                                   {'action': 'dispute'}, uid='own').status_code, 400)
        r = self.call('post', f'/api/v1/civic/alerts/{doc_id}/respond',
                      {'action': 'dispute', 'reason': 'Not my car'}, uid='own')
        self.assertEqual(r.json()['ownerStatus'], 'disputed')
        self.assertTrue(self.db.docs[f'civic_reports_private/{doc_id}']['disputed'])


class LeaderboardTests(Base):
    def test_visibility_uses_short_name(self):
        r = self.call('post', '/api/v1/civic/leaderboard-visibility', {'visible': True})
        self.assertEqual(r.json(), {'ok': True, 'visible': True, 'publicName': 'Asha K.'})
        board_id = self.db.docs['civic_points/rep']['leaderboardId']
        self.assertEqual(self.db.docs[f'civic_leaderboard/{board_id}']['publicName'], 'Asha K.')
        self.call('post', '/api/v1/civic/leaderboard-visibility', {'visible': False})
        self.assertIsNone(self.db.docs[f'civic_leaderboard/{board_id}']['publicName'])

    def test_admin_hidden_name_refused(self):
        self.db.put('civic_points/rep', {'nameHiddenByAdmin': True})
        self.assertEqual(self.call('post', '/api/v1/civic/leaderboard-visibility', {'visible': True}).status_code,
                         403)


class EvidenceCleanupTests(Base):
    def test_delete_removes_server_copy(self):
        file_id = self.photo()
        path = evidence.stored_path(file_id)
        self.assertEqual(evidence.read(path)[1], 'image/jpeg')
        self.assertTrue(evidence.delete(path))
        self.assertFalse(StoredFile.objects.filter(id=file_id).exists())
        with self.assertRaises(evidence.EvidenceMissing):
            evidence.read(path)


class PureTests(SimpleTestCase):
    def test_helpers_match_cloud_function(self):
        self.assertEqual(service.mask_plate('KL07AB1234'), 'KL07••••34')
        self.assertEqual(len(service.geohash(9.9312, 76.2673, 7)), 7)
        self.assertEqual(service.geohash(57.64911, 10.40744, 11), 'u4pruydqqvj')     # reference value
        self.assertEqual(service.public_name_from('Muhammed Aslam T'), 'Muhammed T.')
        self.assertIsNone(service.public_name_from('  '))
        self.assertEqual(service.next_owner_status('new', 'resolve'), 'resolved')
        self.assertIsNone(service.next_owner_status('disputed', 'resolve'))
        allowed, state = service.check_vehicle_push({}, 10 ** 12)
        self.assertTrue(allowed)
        self.assertFalse(service.check_vehicle_push(state, 10 ** 12 + 60_000)[0])
        self.assertTrue(service.report_doc_id('u', 'r') == service.report_doc_id('u', 'r'))
