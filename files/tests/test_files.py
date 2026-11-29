"""Step 5: every file copied to the server with checksums; uploads and serving."""

from __future__ import annotations

import base64
import hashlib
import io
import shutil
import tempfile
from datetime import datetime, timezone
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings

from api.models import FirestoreDocument
from files import migrate, storage
from files.models import StoredFile

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
JPEG = b'\xff\xd8\xff\xe0' + b'J' * 200
PDF = b'%PDF-1.4 ' + b'D' * 100
CLOUD = 'https://res.cloudinary.com/demo/image/upload'


class FakeCloudinary:
    def __init__(self, assets):
        self.assets = assets      # {(rtype, dtype): [asset]}
        self.hidden = set()       # public ids a stale listing leaves out

    def resource(self, public_id, resource_type='image', type='upload'):
        for a in self.assets.get((resource_type, type), []):
            if a['public_id'] == public_id:
                return a
        raise Exception('Resource not found - ' + public_id)

    def resources(self, resource_type, type, max_results, next_cursor=None):
        items = [a for a in self.assets.get((resource_type, type), []) if a['public_id'] not in self.hidden]
        start = int(next_cursor or 0)
        page = items[start:start + 1]       # one per page, so paging is exercised
        more = start + 1 < len(items)
        return {'resources': page, **({'next_cursor': str(start + 1)} if more else {})}


class FakeBlob:
    def __init__(self, name, data, content_type='image/jpeg', exists=True):
        self.name, self.data, self.content_type, self._exists = name, data, content_type, exists
        self.size = len(data)
        self.md5_hash = base64.b64encode(hashlib.md5(data).digest()).decode()

    def exists(self):
        return self._exists

    def download_to_file(self, fh):
        fh.write(self.data)


class FakeBucket:
    name = 'sudotag-faa80.firebasestorage.app'

    def __init__(self, blobs):
        self.blobs = {b.name: b for b in blobs}

    def list_blobs(self):
        return list(self.blobs.values())

    def blob(self, name):
        return self.blobs.get(name) or FakeBlob(name, b'', exists=False)


class FakeResponse:
    def __init__(self, status, data=b'', content_type='image/jpeg'):
        self.status_code, self.data = status, data
        self.headers = {'Content-Type': content_type}

    def iter_content(self, size):
        for i in range(0, len(self.data), 50):
            yield self.data[i:i + 50]


def asset(public_id, data, version=1):
    return {'public_id': public_id, 'resource_type': 'image', 'type': 'upload', 'bytes': len(data),
            'version': version, 'format': 'jpg', 'secure_url': f'{CLOUD}/v{version}/{public_id}.jpg'}


class Base(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        override = override_settings(PRIVATE_MEDIA_ROOT=self.tmp, API_PUBLIC_BASE_URL='https://sudotag.com')
        override.enable()
        self.addCleanup(override.disable)
        self.web = {}       # url -> bytes (or int status)
        self.photo = JPEG
        self.doc = PDF
        contents = {'vehicle_photos/v1/p1': self.photo, 'vehicle_documents/v1/d1': self.doc,
                    'chat_images/c1': JPEG + b'c', 'avatar1': JPEG + b'a'}
        self.cloud = FakeCloudinary({('image', 'upload'): [asset(k, v) for k, v in contents.items()]})
        for a in self.cloud.assets[('image', 'upload')]:
            self.web[a['secure_url']] = contents[a['public_id']]
        self.bucket = FakeBucket([FakeBlob('community_media/u1/x.jpg', JPEG + b'm'),
                                  FakeBlob('civic_evidence/u2/r1/0.jpg', JPEG + b'e')])
        # Firestore data linking to a Cloudinary photo (with a transformation), a Google photo and a dead link.
        self.web['https://lh3.googleusercontent.com/a/photo1'] = JPEG + b'g'
        self.web['https://res.cloudinary.com/demo/image/upload/v9/gone/old.jpg'] = 404
        FirestoreDocument.objects.create(
            path='vehicles/v1', collection_path='vehicles', collection_id='vehicles', doc_id='v1', synced_at=NOW,
            data={'photoUrls': [f'{CLOUD}/c_fill,w_200/v1/vehicle_photos/v1/p1.jpg'],
                  'old': 'https://res.cloudinary.com/demo/image/upload/v9/gone/old.jpg'})
        FirestoreDocument.objects.create(
            path='users/u1', collection_path='users', collection_id='users', doc_id='u1', synced_at=NOW,
            data={'profilePicture': 'https://lh3.googleusercontent.com/a/photo1', 'site': 'https://sudotag.com/x'})

    def http_get(self, url, stream=True, timeout=None):
        value = self.web.get(url, 404)
        return FakeResponse(value) if isinstance(value, int) else FakeResponse(200, value)

    def sources(self, **kw):
        return migrate.Sources(cloudinary_api=self.cloud, bucket=self.bucket, cloud_name='demo',
                               http_get=self.http_get, **kw)


class CopyTests(Base):
    def test_everything_listed_is_copied_and_matches(self):
        result = migrate.run(self.sources())
        self.assertEqual(result['listed'], {'cloudinary': 4, 'firebase_storage': 2, 'link': 2})
        self.assertTrue(result['ok'], result['problems'])
        self.assertEqual(StoredFile.objects.filter(status='copied').count(), 7)
        for row in StoredFile.objects.filter(status='copied'):
            self.assertEqual(storage.sha256_of(row.storage_path), row.sha256)
            self.assertEqual(row.size_bytes, row.expected_bytes or row.size_bytes)
        photo = StoredFile.objects.get(source_key='cloudinary:image/upload/vehicle_photos/v1/p1')
        self.assertEqual(photo.sha256, hashlib.sha256(self.photo).hexdigest())
        self.assertEqual(photo.refs, ['vehicles/v1'])            # transformed link matched to the asset
        self.assertEqual(photo.context['vehicleId'], 'v1')
        self.assertEqual(StoredFile.objects.get(kind='vehicle_documents').visibility, 'private')
        self.assertEqual(StoredFile.objects.get(kind='vehicle_documents').content_type, 'application/pdf')
        self.assertEqual(StoredFile.objects.get(kind='civic_evidence').visibility, 'private')
        self.assertEqual(StoredFile.objects.get(kind='civic_evidence').owner_uid, 'u2')
        self.assertEqual(StoredFile.objects.get(kind='chat_images').visibility, 'unlisted')
        self.assertEqual(StoredFile.objects.get(kind='profile_pictures').visibility, 'public')
        self.assertEqual(StoredFile.objects.get(kind='google_profile_photos').refs, ['users/u1'])
        # The dead link is reported, not hidden, and does not count as a missed file.
        self.assertEqual([d['key'] for d in result['dead_links']], ['cloudinary:image/upload/gone/old'])

    def test_dry_run_writes_nothing(self):
        result = migrate.run(self.sources(), apply=False)
        self.assertEqual(result['plan'], {'to copy': 8})
        self.assertEqual(StoredFile.objects.count(), 0)

    def test_rerun_resumes_and_does_not_recopy(self):
        migrate.run(self.sources(), limit=3)
        self.assertEqual(StoredFile.objects.filter(status='copied').count(), 3)
        with mock.patch.object(migrate, 'copy_one', wraps=migrate.copy_one) as spy:
            result = migrate.run(self.sources())
        self.assertTrue(result['ok'])
        self.assertEqual(spy.call_count, 5)          # 4 left + the dead link retried
        self.assertEqual(StoredFile.objects.count(), 8)

    def test_size_mismatch_is_a_failure_not_a_copy(self):
        self.web[f'{CLOUD}/v1/vehicle_photos/v1/p1.jpg'] = self.photo[:-5]
        result = migrate.run(self.sources())
        self.assertFalse(result['ok'])
        bad = StoredFile.objects.get(kind='vehicle_photos')
        self.assertEqual(bad.status, 'failed')
        self.assertIn('differs from the source', bad.last_error)
        self.assertEqual(bad.storage_path, '')
        with self.assertRaises(CommandError):
            with mock.patch.object(migrate, 'default_sources', return_value=self.sources()):
                call_command('migrate_files', '--apply', stdout=io.StringIO(), stderr=io.StringIO())

    def test_storage_md5_mismatch_is_a_failure(self):
        self.bucket.blobs['community_media/u1/x.jpg'].md5_hash = base64.b64encode(b'0' * 16).decode()
        migrate.run(self.sources())
        self.assertEqual(StoredFile.objects.get(kind='community_media').last_error, 'MD5 differs from the source')

    def test_new_version_is_copied_and_old_copy_kept(self):
        migrate.run(self.sources())
        old = StoredFile.objects.get(kind='vehicle_photos')
        new_bytes = JPEG + b'NEW'
        self.cloud.assets[('image', 'upload')][0] = asset('vehicle_photos/v1/p1', new_bytes, version=2)
        self.web[f'{CLOUD}/v2/vehicle_photos/v1/p1.jpg'] = new_bytes
        migrate.run(self.sources())
        row = StoredFile.objects.get(kind='vehicle_photos')
        self.assertEqual(row.sha256, hashlib.sha256(new_bytes).hexdigest())
        self.assertEqual(row.context['previous'], [{'path': old.storage_path, 'sha256': old.sha256}])
        self.assertEqual(storage.sha256_of(old.storage_path), old.sha256)   # first copy still on disk

    def test_deleted_at_source_keeps_our_copy(self):
        migrate.run(self.sources())
        self.cloud.assets[('image', 'upload')].pop(0)
        result = migrate.run(self.sources())
        row = StoredFile.objects.get(kind='vehicle_photos')
        self.assertIsNotNone(row.source_missing_at)
        self.assertEqual(row.status, 'copied')
        self.assertTrue(storage.absolute(row.storage_path).exists())
        self.assertTrue(result['ok'])

    def test_stale_listing_does_not_mark_a_file_gone(self):
        migrate.run(self.sources())
        self.cloud.hidden.add('vehicle_photos/v1/p1')
        result = migrate.run(self.sources())
        self.assertIsNone(StoredFile.objects.get(kind='vehicle_photos').source_missing_at)
        self.assertEqual(result['recorded']['missing_from_listing_but_exists'], 1)

    def test_deleted_storage_object_is_marked_gone(self):
        migrate.run(self.sources())
        del self.bucket.blobs['community_media/u1/x.jpg']
        migrate.run(self.sources())
        self.assertIsNotNone(StoredFile.objects.get(kind='community_media').source_missing_at)

    def test_two_runs_never_overlap(self):
        lock = migrate._lock()
        try:
            with self.assertRaises(migrate.AlreadyRunning):
                migrate.run(self.sources())
            self.assertIn('plan', migrate.run(self.sources(), apply=False))    # dry run needs no lock
        finally:
            lock.close()
        self.assertTrue(migrate.run(self.sources())['ok'])

    def test_verify_finds_a_damaged_copy_and_recopies_it(self):
        migrate.run(self.sources())
        row = StoredFile.objects.get(kind='vehicle_photos')
        storage.absolute(row.storage_path).write_bytes(b'broken')
        result = migrate.run(self.sources(), verify=True)
        self.assertEqual(result['verified']['bad'], 1)
        row.refresh_from_db()
        self.assertEqual(row.status, 'copied')
        self.assertEqual(storage.sha256_of(row.storage_path), hashlib.sha256(self.photo).hexdigest())

    def test_nothing_is_written_to_the_sources(self):
        with mock.patch.object(FakeBucket, 'blob', wraps=self.bucket.blob):
            migrate.run(self.sources())
        # Only reads were used; the fakes have no write methods to call.
        self.assertEqual(len(self.bucket.blobs), 2)
        self.assertEqual(len(self.cloud.assets[('image', 'upload')]), 4)


class LinkKeyTests(TestCase):
    def test_link_forms(self):
        self.assertEqual(migrate.link_key(f'{CLOUD}/v123/a/b.jpg', 'demo'), 'cloudinary:image/upload/a/b')
        self.assertEqual(migrate.link_key(f'{CLOUD}/w_100,h_100/a/b.png', 'demo'), 'cloudinary:image/upload/a/b')
        self.assertEqual(migrate.link_key(f'{CLOUD}/b.jpg', 'demo'), 'cloudinary:image/upload/b')
        self.assertEqual(
            migrate.link_key('https://firebasestorage.googleapis.com/v0/b/bk/o/community_media%2Fu1%2Fx.jpg?alt=media'),
            'gs://bk/community_media/u1/x.jpg')
        self.assertEqual(migrate.link_key('https://storage.googleapis.com/bk/p/q.jpg'), 'gs://bk/p/q.jpg')
        other = 'https://res.cloudinary.com/other/image/upload/v1/x.jpg'
        self.assertEqual(migrate.link_key(other, 'demo'), other)


def _verify(token):
    if token.startswith('good-'):
        return {'uid': token[5:], 'phone_number': ''}
    raise ValueError('bad')


def _jpeg_with_gps() -> bytes:
    from PIL import Image

    image = Image.new('RGB', (40, 30), (200, 10, 10))
    exif = Image.Exif()
    exif[0x0110] = 'SecretPhone'          # camera model
    out = io.BytesIO()
    image.save(out, 'JPEG', exif=exif.tobytes())
    return out.getvalue()


class UploadApiTests(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch('api.firebase.verify_id_token', side_effect=_verify)
        p.start()
        self.addCleanup(p.stop)
        self.client = Client()

    def upload(self, data, kind='vehicle_photo', uid='a', **fields):
        from django.core.files.uploadedfile import SimpleUploadedFile

        body = {'file': SimpleUploadedFile('x.jpg', data, 'image/jpeg'), 'kind': kind, **fields}
        headers = {'HTTP_AUTHORIZATION': f'Bearer good-{uid}'} if uid else {}
        return self.client.post('/api/v1/uploads', body, **headers)

    def test_upload_strips_metadata_and_serves_it(self):
        original = _jpeg_with_gps()
        self.assertIn(b'SecretPhone', original)
        response = self.upload(original, vehicleId='v1')
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body['url'].startswith('https://sudotag.com/api/v1/media/'))
        self.assertTrue(body['url'].endswith('.jpg'))
        row = StoredFile.objects.get(id=body['id'])
        self.assertEqual((row.source, row.owner_uid, row.kind, row.context), ('upload', 'a', 'vehicle_photos',
                                                                               {'vehicleId': 'v1'}))
        served = self.client.get(body['url'].replace('https://sudotag.com', ''))
        self.assertEqual(served.status_code, 200)
        data = b''.join(served.streaming_content)
        self.assertNotIn(b'SecretPhone', data)
        self.assertEqual(hashlib.sha256(data).hexdigest(), row.sha256)
        self.assertIn('immutable', served['Cache-Control'])

    def test_upload_needs_sign_in_and_an_image(self):
        self.assertEqual(self.upload(_jpeg_with_gps(), uid=None).status_code, 401)
        self.assertEqual(self.upload(PDF).status_code, 400)
        self.assertEqual(self.upload(_jpeg_with_gps(), kind='vehicle_document').status_code, 400)
        self.assertEqual(self.upload(b'').status_code, 400)
        self.assertEqual(StoredFile.objects.count(), 0)

    def test_private_files_are_never_served(self):
        migrate.run(self.sources())
        doc = StoredFile.objects.get(kind='vehicle_documents')
        self.assertEqual(self.client.get(f'/api/v1/media/{doc.id}.pdf').status_code, 404)
        chat = StoredFile.objects.get(kind='chat_images')
        self.assertEqual(self.client.get(f'/api/v1/media/{chat.id}.jpg').status_code, 200)
        self.assertEqual(self.client.get('/api/v1/media/..%2F..%2Fetc.jpg').status_code, 404)
