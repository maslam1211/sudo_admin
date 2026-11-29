"""Photos the app uploads to this server (instead of Cloudinary / Firebase Storage).

Images only (JPEG, PNG, WebP, HEIC), 10 MB at most. JPEG, PNG and WebP are
re-saved without their metadata, so a photo's location and device details
are not published with it (Cloudinary kept them). The returned link works
without a sign-in, like the Cloudinary link it replaces, because other users
and old app builds show it with a plain image request; ids are random.
"""

from __future__ import annotations

import io
import logging
import uuid

from django.conf import settings

from api import private_storage, ratelimit
from api.errors import ApiError

from . import storage
from .models import StoredFile

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000
UPLOADS_PER_UID_HOUR = 60
UPLOADS_PER_UID_DAY = 300

# kind the app sends -> (folder kind, visibility)
KINDS = {
    'profile_picture': ('profile_pictures', StoredFile.PUBLIC),
    'vehicle_photo': ('vehicle_photos', StoredFile.PUBLIC),
    'multipurpose_photo': ('multipurpose_photos', StoredFile.PUBLIC),
    'community_photo': ('community_media', StoredFile.PUBLIC),
    'parking_photo': ('markspot', StoredFile.UNLISTED),
    'chat_image': ('chat_images', StoredFile.UNLISTED),
    # CivicSense report photos: private, readable only by the reporter and admins.
    'civic_evidence': ('civic_evidence', StoredFile.PRIVATE),
}
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/heic'}
CONTEXT_FIELDS = ('vehicleId', 'qrId', 'chatId', 'requestId')


def media_url(row: StoredFile) -> str:
    base = str(getattr(settings, 'API_PUBLIC_BASE_URL', 'https://sudotag.com')).rstrip('/')
    ext = storage.EXTENSIONS.get(row.content_type, '')
    return f'{base}/api/v1/media/{row.id}{ext}'


def _strip_metadata(data: bytes, content_type: str) -> bytes:
    if content_type == 'image/heic':
        return data          # Pillow can't open HEIC here; stored as sent
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        image = ImageOps.exif_transpose(image)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ApiError('invalid-argument', 'This photo is too large.')
    except Exception:
        raise ApiError('invalid-argument', 'This photo could not be read. Please choose another.')
    out = io.BytesIO()
    if content_type == 'image/jpeg':
        if image.mode not in ('RGB', 'L'):
            image = image.convert('RGB')
        image.save(out, 'JPEG', quality=90, optimize=True)
    elif content_type == 'image/png':
        image.save(out, 'PNG', optimize=True)
    else:
        image.save(out, 'WEBP', quality=90)
    return out.getvalue()


def save_upload(uid: str, kind: str, data: bytes, fields: dict) -> dict:
    if kind not in KINDS:
        raise ApiError('invalid-argument', 'Unknown upload type.')
    if not data:
        raise ApiError('invalid-argument', 'The file is empty.')
    if len(data) > MAX_UPLOAD_BYTES:
        raise ApiError('invalid-argument', 'This file is too large. The limit is 10 MB.')
    content_type = private_storage.sniff_content_type(data[:16])
    if content_type not in IMAGE_TYPES:
        raise ApiError('invalid-argument', 'Upload a photo (JPEG, PNG, WebP or HEIC).')
    ratelimit.hit(f'upload-hour:{uid}', limit=UPLOADS_PER_UID_HOUR, window_seconds=3600,
                  message='Too many uploads. Please try again later.')
    ratelimit.hit(f'upload-day:{uid}', limit=UPLOADS_PER_UID_DAY, window_seconds=86400,
                  message='Too many uploads today. Please try again tomorrow.')
    data = _strip_metadata(data, content_type)

    folder, visibility = KINDS[kind]
    file_id = uuid.uuid4().hex
    context = {k: str(fields[k])[:128] for k in CONTEXT_FIELDS if fields.get(k)}
    relative, digest = storage.save_bytes(data, file_id=file_id, visibility=visibility, kind=folder,
                                          content_type=content_type)
    if storage.sha256_of(relative) != digest:
        private_storage.delete(relative)
        raise ApiError('internal', "Couldn't save the photo. Please try again.")
    try:
        row = StoredFile.objects.create(
            id=file_id, source=StoredFile.SOURCE_UPLOAD, source_key=f'upload:{file_id}', kind=folder,
            visibility=visibility, owner_uid=uid, context=context, content_type=content_type,
            size_bytes=len(data), sha256=digest, storage_path=relative, status=StoredFile.COPIED,
            expected_bytes=len(data))
    except Exception:
        private_storage.delete(relative)
        logger.exception('upload: record failed uid=%s kind=%s', uid, kind)
        raise ApiError('internal', "Couldn't save the photo. Please try again.")
    StoredFile.objects.filter(id=row.id).update(copied_at=row.created_at, verified_at=row.created_at)
    url = '' if visibility == StoredFile.PRIVATE else media_url(row)
    return {'id': row.id, 'url': url, 'contentType': content_type, 'size': len(data)}
