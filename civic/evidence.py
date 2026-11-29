"""CivicSense evidence photos kept on this server (private files).

New reports store `stored:<fileId>`: the app uploads each photo to
POST /api/v1/uploads (kind civic_evidence, private) and passes the ids.
Older reports store Firebase Storage paths (`civic_evidence/<uid>/...`);
those were copied here by the step-5 file copy (files.migrate) and are read
from that copy, falling back to the bucket while it still exists.

Private files are never served by /api/v1/media: only the reporter (API)
and admins (admin panel) can read them.
"""

from __future__ import annotations

import logging

from files import storage
from files.models import StoredFile

logger = logging.getLogger(__name__)

PREFIX = 'stored:'
LEGACY_PREFIX = 'civic_evidence/'
KIND = 'civic_evidence'


class EvidenceMissing(Exception):
    pass


def stored_path(file_id: str) -> str:
    return f'{PREFIX}{file_id}'


def _row(path: str) -> StoredFile | None:
    path = str(path or '')
    if path.startswith(PREFIX):
        return StoredFile.objects.filter(id=path[len(PREFIX):], kind=KIND,
                                         status=StoredFile.COPIED).first()
    if path.startswith(LEGACY_PREFIX):
        return (StoredFile.objects.filter(source=StoredFile.SOURCE_FIREBASE, source_key__endswith='/' + path,
                                          status=StoredFile.COPIED).first())
    return None


def is_valid_path(path: str) -> bool:
    path = str(path or '')
    return path.startswith(PREFIX) or path.startswith(LEGACY_PREFIX)


def read(path: str, bucket=None) -> tuple[bytes, str]:
    row = _row(path)
    if row and row.storage_path:
        try:
            return storage.absolute(row.storage_path).read_bytes(), row.content_type or 'image/jpeg'
        except OSError:
            logger.warning('civic evidence %s: server copy unreadable', row.id)
    if str(path).startswith(LEGACY_PREFIX):
        try:
            if bucket is None:
                from firebase_admin import storage as fb_storage

                bucket = fb_storage.bucket()
            blob = bucket.blob(path)
            return blob.download_as_bytes(), blob.content_type or 'image/jpeg'
        except Exception:
            pass
    raise EvidenceMissing(path)


def delete(path: str, bucket=None) -> bool:
    """Deletes the server copy and, for old paths, the bucket object. True if anything went."""
    gone = False
    row = _row(path)
    if row:
        try:
            if row.storage_path:
                storage.absolute(row.storage_path).unlink(missing_ok=True)
            row.delete()
            gone = True
        except OSError:
            logger.warning('civic evidence %s: delete failed', row.id, exc_info=True)
    if str(path).startswith(LEGACY_PREFIX):
        try:
            if bucket is None:
                from firebase_admin import storage as fb_storage

                bucket = fb_storage.bucket()
            bucket.blob(path).delete()
            gone = True
        except Exception as exc:
            if getattr(exc, 'code', None) != 404:
                logger.warning('civic evidence bucket delete failed for %s: %s', path, exc)
    return gone


def owned_upload(file_id: str, uid: str, request_id: str) -> StoredFile | None:
    """An evidence upload by [uid] for this report request, or None."""
    row = StoredFile.objects.filter(id=str(file_id or ''), kind=KIND, visibility=StoredFile.PRIVATE,
                                    owner_uid=uid, status=StoredFile.COPIED).first()
    if row and (row.context or {}).get('requestId') == request_id:
        return row
    return None
