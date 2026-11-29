"""Copy every file to this server: list the sources, copy, check, report.

1. list   every Cloudinary asset (Admin API), every Firebase Storage object,
          and every image link inside the Firestore copy (mirror_firestore_document)
          and Firebase Auth profile photos, so files referenced from the data
          but stored somewhere else are caught too;
2. copy   each new or changed file, checking the size (and MD5 where the
          source gives one) against the source, then re-reading the saved copy;
3. check  every saved copy still matches its SHA-256 (--verify);
4. report counts per source and kind; anything not copied is listed.

Read-only at the sources: nothing in Cloudinary, Firebase Storage or
Firestore is changed or deleted. Safe to re-run; it resumes where it stopped.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

from . import storage
from .models import StoredFile

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_REFS = 50
URL_RE = re.compile(r'https?://[^\s"\'<>\\]+')
CLOUDINARY_TYPES = ('upload', 'private', 'authenticated')
CLOUDINARY_RESOURCES = ('image', 'video', 'raw')

PRIVATE_FOLDERS = {'vehicle_documents', 'vehicleDocuments', 'civic_evidence'}
UNLISTED_FOLDERS = {'chat_images', 'markspot', 'parking_photos'}
PUBLIC_FIREBASE_FOLDERS = {'community_media', 'vehicle_photos', 'profile_images', 'multipurpose_photos'}
OWNER_IN_PATH = {'community_media', 'civic_evidence', 'uploads'}


def _now():
    return datetime.now(timezone.utc)


@dataclass
class Item:
    source: str
    key: str
    url: str
    kind: str
    visibility: str
    owner_uid: str = ''
    context: dict = field(default_factory=dict)
    expected_bytes: int | None = None
    md5: str = ''
    refs: list = field(default_factory=list)


# ─── classifying ─────────────────────────────────────────────────────────────
def _visibility(folder: str, *, firebase: bool) -> str:
    if folder in PRIVATE_FOLDERS:
        return StoredFile.PRIVATE
    if folder in UNLISTED_FOLDERS:
        return StoredFile.UNLISTED
    if firebase and folder not in PUBLIC_FIREBASE_FOLDERS:
        return StoredFile.PRIVATE        # unknown Storage folders: safest default
    return StoredFile.PUBLIC


def cloudinary_item(asset: dict) -> Item:
    public_id = str(asset['public_id'])
    rtype, dtype = asset.get('resource_type', 'image'), asset.get('type', 'upload')
    folder = public_id.split('/', 1)[0] if '/' in public_id else 'profile_pictures'
    if folder == 'samples':
        folder = 'cloudinary_samples'
    context = {'publicId': public_id, 'resourceType': rtype, 'deliveryType': dtype,
               'version': asset.get('version'), 'format': asset.get('format')}
    parts = public_id.split('/')
    if folder in ('vehicle_photos', 'vehicle_documents') and len(parts) > 2:
        context['vehicleId'] = parts[1]
    if folder == 'multipurpose_photos' and len(parts) > 2:
        context['qrId'] = parts[1]
    return Item(source=StoredFile.SOURCE_CLOUDINARY, key=f'cloudinary:{rtype}/{dtype}/{public_id}',
                url=str(asset.get('secure_url') or asset.get('url') or ''), kind=folder,
                visibility=_visibility(folder, firebase=False), context=context,
                expected_bytes=asset.get('bytes'))


def firebase_item(blob, bucket_name: str) -> Item:
    path = blob.name
    parts = path.split('/')
    folder = parts[0] if len(parts) > 1 else 'root'
    md5 = ''
    if getattr(blob, 'md5_hash', None):
        try:
            md5 = base64.b64decode(blob.md5_hash).hex()
        except Exception:
            md5 = ''
    return Item(source=StoredFile.SOURCE_FIREBASE, key=f'gs://{bucket_name}/{path}', url='',
                kind=folder, visibility=_visibility(folder, firebase=True),
                owner_uid=parts[1] if folder in OWNER_IN_PATH and len(parts) > 2 else '',
                context={'bucket': bucket_name, 'path': path, 'contentType': blob.content_type or ''},
                expected_bytes=blob.size, md5=md5)


def link_key(url: str, cloud_name: str = '') -> str:
    """The key a link points at: a Cloudinary asset, a Storage object, or the link itself."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host == 'res.cloudinary.com':
        parts = parsed.path.split('/')
        # /<cloud>/<resource>/<type>/[transformations/][v123/]<public_id>.<ext>
        if len(parts) >= 5 and (not cloud_name or parts[1] == cloud_name):
            rtype, dtype, rest = parts[2], parts[3], parts[4:]
            versions = [i for i, p in enumerate(rest) if re.fullmatch(r'v\d+', p)]
            if versions:
                rest = rest[versions[0] + 1:]
            else:
                while len(rest) > 1 and (',' in rest[0] or re.match(r'^[a-z]{1,3}_', rest[0])):
                    rest = rest[1:]
            public_id = unquote('/'.join(rest))
            if rtype != 'raw' and '.' in public_id.rsplit('/', 1)[-1]:
                public_id = public_id.rsplit('.', 1)[0]
            return f'cloudinary:{rtype}/{dtype}/{public_id}'
    if host == 'firebasestorage.googleapis.com' and '/o/' in parsed.path:
        bucket = parsed.path.split('/b/', 1)[1].split('/', 1)[0] if '/b/' in parsed.path else ''
        return f'gs://{bucket}/{unquote(parsed.path.split("/o/", 1)[1])}'
    if host == 'storage.googleapis.com':
        bucket_path = parsed.path.lstrip('/')
        if '/' in bucket_path:
            return f'gs://{unquote(bucket_path)}'
    return url


def is_media_link(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return (host in ('res.cloudinary.com', 'firebasestorage.googleapis.com', 'storage.googleapis.com')
            or host.endswith('.googleusercontent.com'))


def _clean_link(url: str) -> str:
    return url.rstrip('.,);]}')


def scan_links(cloud_name: str = '') -> dict[str, dict]:
    """key -> {url, refs} for every media link in the Firestore copy and Auth photos."""
    from api.models import FirebaseAuthUser, FirestoreDocument

    found: dict[str, dict] = {}

    def add(url: str, ref: str):
        url = _clean_link(url)
        if not is_media_link(url):
            return
        key = link_key(url, cloud_name)
        entry = found.setdefault(key, {'url': url, 'refs': []})
        if ref not in entry['refs'] and len(entry['refs']) < MAX_REFS:
            entry['refs'].append(ref)

    for path, data in FirestoreDocument.objects.values_list('path', 'data').iterator(chunk_size=500):
        if not data:
            continue
        for url in URL_RE.findall(json.dumps(data, ensure_ascii=False)):
            add(url, path)
    for uid, photo in FirebaseAuthUser.objects.exclude(photo_url='').values_list('uid', 'photo_url').iterator():
        add(photo, f'auth/{uid}')
    return found


def link_item(key: str, entry: dict) -> Item:
    url = entry['url']
    host = urlparse(url).netloc.lower()
    if host.endswith('.googleusercontent.com'):
        kind, visibility = 'google_profile_photos', StoredFile.PUBLIC
    else:
        kind, visibility = 'linked_files', StoredFile.UNLISTED
        refs = entry.get('refs') or []
        if any(r.startswith(('vehicleDocuments/', 'civic_')) for r in refs):
            visibility = StoredFile.PRIVATE
    return Item(source=StoredFile.SOURCE_LINK, key=key, url=url, kind=kind, visibility=visibility,
                refs=list(entry.get('refs') or []))


# ─── listing ─────────────────────────────────────────────────────────────────
def list_cloudinary(api=None) -> list[Item]:
    if api is None:
        import cloudinary.api as api
    items = []
    for rtype in CLOUDINARY_RESOURCES:
        for dtype in CLOUDINARY_TYPES:
            cursor = None
            while True:
                kwargs = {'resource_type': rtype, 'type': dtype, 'max_results': 500}
                if cursor:
                    kwargs['next_cursor'] = cursor
                page = api.resources(**kwargs)
                items.extend(cloudinary_item(a) for a in page.get('resources', []))
                cursor = page.get('next_cursor')
                if not cursor:
                    break
    return items


def list_firebase(bucket) -> list[Item]:
    return [firebase_item(b, bucket.name) for b in bucket.list_blobs() if not b.name.endswith('/')]


@dataclass
class Sources:
    cloudinary_api: object = None       # cloudinary.api (or a fake); None = skip Cloudinary
    bucket: object = None               # firebase bucket (or a fake); None = skip Storage
    links: bool = True
    cloud_name: str = ''
    http_get: object = None             # requests.get compatible


def default_sources() -> Sources:
    import cloudinary
    import cloudinary.api
    import requests
    from firebase_admin import storage as fb_storage

    from admin_app.firebase_init import ensure_firebase_app

    config = cloudinary.config()
    return Sources(cloudinary_api=cloudinary.api if config.api_secret else None,
                   bucket=fb_storage.bucket(app=ensure_firebase_app()),
                   cloud_name=config.cloud_name or '', http_get=requests.get)


def inventory(sources: Sources) -> tuple[list[Item], list[str]]:
    """Every file at every source. Returns (items, sources fully listed)."""
    items: list[Item] = []
    complete = []
    if sources.cloudinary_api is not None:
        items.extend(list_cloudinary(sources.cloudinary_api))
        complete.append(StoredFile.SOURCE_CLOUDINARY)
    if sources.bucket is not None:
        items.extend(list_firebase(sources.bucket))
        complete.append(StoredFile.SOURCE_FIREBASE)
    if sources.links:
        by_key = {i.key: i for i in items}
        for key, entry in scan_links(sources.cloud_name).items():
            if key in by_key:
                by_key[key].refs = entry['refs']
            else:
                items.append(link_item(key, entry))
    return items, complete


# ─── recording ───────────────────────────────────────────────────────────────
def _changed(row: StoredFile, item: Item) -> bool:
    if row.status != StoredFile.COPIED:
        return False
    if item.expected_bytes is not None and row.size_bytes is not None and item.expected_bytes != row.size_bytes:
        return True
    if item.md5 and row.source_md5 and item.md5 != row.source_md5:
        return True
    if item.source == StoredFile.SOURCE_CLOUDINARY and row.source_url and item.url != row.source_url:
        return True          # a new version was uploaded under the same name
    return False


def record(items: list[Item], complete_sources: list[str], *, now=None, exists_at_source=None) -> dict:
    """Upsert rows for the listed files (our database only)."""
    now = now or _now()
    stats = Counter()
    existing = {r.source_key: r for r in StoredFile.objects.filter(source_key__in=[i.key for i in items])}
    for item in items:
        row = existing.get(item.key)
        if row is not None and row.source != item.source:
            # Linked from the data but no longer listed where it was stored: keep the
            # listing's view (so it shows as gone at the source), just note the links.
            if item.refs and item.refs != row.refs:
                StoredFile.objects.filter(id=row.id).update(refs=item.refs)
            stats['linked_only'] += 1
            continue
        if row is None:
            StoredFile.objects.create(
                id=uuid.uuid4().hex, source=item.source, source_key=item.key, source_url=item.url,
                kind=item.kind, visibility=item.visibility, owner_uid=item.owner_uid, context=item.context,
                refs=item.refs, expected_bytes=item.expected_bytes, source_md5=item.md5, listed_at=now)
            stats['new'] += 1
            continue
        if _changed(row, item):
            row.context = {**row.context, 'previous': [*row.context.get('previous', []),
                                                       {'path': row.storage_path, 'sha256': row.sha256}]}
            row.status = StoredFile.PENDING
            stats['changed'] += 1
        row.source_url = item.url or row.source_url
        row.refs = item.refs or row.refs
        row.expected_bytes = item.expected_bytes
        row.source_md5 = item.md5 or row.source_md5
        row.context = {**row.context, **item.context}
        row.owner_uid = row.owner_uid or item.owner_uid
        row.listed_at = now
        row.source_missing_at = None
        row.save()
        stats['known'] += 1
    # Not in a full listing: mark gone only once a direct check confirms it (a
    # listing can be briefly stale). Our copy is always kept.
    stats['missing_at_source'] = 0
    candidates = StoredFile.objects.filter(source__in=complete_sources, source_missing_at=None, listed_at__lt=now)
    for row in candidates:
        if exists_at_source is None or exists_at_source(row) is False:
            StoredFile.objects.filter(id=row.id).update(source_missing_at=now)
            stats['missing_at_source'] += 1
        else:
            stats['missing_from_listing_but_exists'] += 1
    return dict(stats)


def source_checker(sources: Sources):
    """row -> True / False (gone) / None (could not tell) for Cloudinary and Storage rows."""
    def check(row: StoredFile):
        try:
            if row.source == StoredFile.SOURCE_CLOUDINARY and sources.cloudinary_api is not None:
                ctx = row.context
                sources.cloudinary_api.resource(ctx['publicId'], resource_type=ctx.get('resourceType', 'image'),
                                                type=ctx.get('deliveryType', 'upload'))
                return True
            if row.source == StoredFile.SOURCE_FIREBASE and sources.bucket is not None:
                return bool(sources.bucket.blob(row.context['path']).exists())
        except Exception as exc:
            if 'not found' in str(exc).lower() or type(exc).__name__ in ('NotFound',):
                return False
            return None
        return None
    return check


# ─── copying ─────────────────────────────────────────────────────────────────
def _download(row: StoredFile, sources: Sources, receiver: storage.Receiver) -> str:
    """Streams the file into `receiver`; returns the content type the source declared."""
    if row.source == StoredFile.SOURCE_FIREBASE:
        if sources.bucket is None:
            raise RuntimeError('Firebase Storage not available')
        blob = sources.bucket.blob(row.context.get('path') or row.source_key.split('/', 3)[3])
        blob.download_to_file(receiver)
        return row.context.get('contentType') or ''
    if not row.source_url:
        raise RuntimeError('no link to download from')
    response = sources.http_get(row.source_url, stream=True, timeout=(15, 300))
    if response.status_code >= 400:
        raise RuntimeError(f'HTTP {response.status_code} from the source')
    for chunk in response.iter_content(1024 * 1024):
        receiver.write(chunk)
    return (response.headers.get('Content-Type') or '').split(';')[0].strip()


def copy_one(row: StoredFile, sources: Sources, *, now=None) -> bool:
    receiver = storage.Receiver(MAX_FILE_BYTES)
    row.attempts += 1
    try:
        declared = _download(row, sources, receiver)
        if receiver.size == 0:
            raise ValueError('the source returned an empty file')
        if row.expected_bytes is not None and receiver.size != row.expected_bytes:
            raise ValueError(f'size {receiver.size} differs from the source ({row.expected_bytes})')
        if row.source_md5 and receiver.md5.hexdigest() != row.source_md5:
            raise ValueError('MD5 differs from the source')
        content_type = storage.sniff(receiver.head) or declared or 'application/octet-stream'
        digest = receiver.sha256.hexdigest()
        relative = storage.relative_path(file_id=row.id, visibility=row.visibility, kind=row.kind,
                                         content_type=content_type, sha256=digest)
        receiver.finish(relative)
        if storage.sha256_of(relative) != digest:
            raise ValueError('saved copy does not match what was received')
    except Exception as exc:
        receiver.discard()
        row.status = StoredFile.FAILED
        row.last_error = str(exc)[:500]
        row.save(update_fields=['attempts', 'status', 'last_error'])
        logger.warning('files: copy of %s failed: %s', row.source_key, exc)
        return False
    when = now or _now()
    row.storage_path, row.sha256, row.size_bytes = relative, digest, receiver.size
    row.content_type, row.status, row.last_error = content_type, StoredFile.COPIED, ''
    row.copied_at = row.verified_at = when
    row.save()
    return True


def copy_pending(sources: Sources, *, limit: int = 0, now=None) -> dict:
    stats = Counter()
    rows = StoredFile.objects.filter(status__in=[StoredFile.PENDING, StoredFile.FAILED]).exclude(
        source=StoredFile.SOURCE_UPLOAD).order_by('created_at')
    if sources.cloudinary_api is None:
        rows = rows.exclude(source=StoredFile.SOURCE_CLOUDINARY)
    if sources.bucket is None:
        rows = rows.exclude(source=StoredFile.SOURCE_FIREBASE)
    if not sources.links:
        rows = rows.exclude(source=StoredFile.SOURCE_LINK)
    for row in rows.iterator():
        if limit and stats['tried'] >= limit:
            break
        stats['tried'] += 1
        stats['copied' if copy_one(row, sources, now=now) else 'failed'] += 1
    return dict(stats)


def verify_all(*, now=None) -> dict:
    """Re-hashes every saved copy; a missing or changed one goes back to pending."""
    stats = Counter()
    when = now or _now()
    for row in StoredFile.objects.filter(status=StoredFile.COPIED).iterator():
        if storage.sha256_of(row.storage_path) == row.sha256:
            StoredFile.objects.filter(id=row.id).update(verified_at=when)
            stats['ok'] += 1
        else:
            StoredFile.objects.filter(id=row.id).update(
                status=StoredFile.FAILED if row.source == StoredFile.SOURCE_UPLOAD else StoredFile.PENDING,
                last_error='saved copy missing or changed on disk')
            stats['bad'] += 1
    return dict(stats)


# ─── report ──────────────────────────────────────────────────────────────────
def _dead(row) -> bool:
    return row['source'] == StoredFile.SOURCE_LINK and str(row['last_error']).startswith('HTTP 4')


def report() -> dict:
    """Counts per source and kind; `problems` = files that exist at the source but are not copied."""
    table = defaultdict(Counter)
    problems, dead_links, gone = [], [], []
    for row in StoredFile.objects.values('source', 'kind', 'status', 'source_key', 'last_error',
                                         'source_missing_at', 'size_bytes', 'refs'):
        bucket = table[f"{row['source']}:{row['kind']}"]
        bucket['files'] += 1
        bucket[row['status']] += 1
        bucket['bytes'] += row['size_bytes'] or 0
        if row['source_missing_at']:
            bucket['gone_at_source'] += 1
        if row['status'] == StoredFile.COPIED:
            continue
        entry = {'key': row['source_key'], 'error': row['last_error'], 'refs': (row['refs'] or [])[:3]}
        if _dead(row):
            dead_links.append(entry)          # already gone where it was stored; nothing to copy
        elif row['source_missing_at']:
            gone.append(entry)                # deleted at the source before it could be copied
        else:
            problems.append(entry)
    return {'by_kind': {k: dict(v) for k, v in sorted(table.items())}, 'problems': problems,
            'dead_links': dead_links, 'gone_before_copy': gone, 'ok': not problems}


class AlreadyRunning(RuntimeError):
    pass


def _lock():
    """An exclusive lock so two copy runs (worker + command) never overlap."""
    import fcntl

    fh = open(storage.root() / '.migrate.lock', 'w')
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise AlreadyRunning('another file copy run is in progress; try again when it finishes')
    return fh


def run(sources: Sources | None = None, *, apply: bool = True, verify: bool = False, limit: int = 0) -> dict:
    if not apply:
        return _run(sources, apply=False, verify=verify, limit=limit)
    lock = _lock()
    try:
        return _run(sources, apply=True, verify=verify, limit=limit)
    finally:
        lock.close()


def _run(sources, *, apply, verify, limit) -> dict:
    sources = sources or default_sources()
    items, complete = inventory(sources)
    result = {'listed': dict(Counter(i.source for i in items)), 'sources_listed': complete}
    if not apply:
        known = dict(StoredFile.objects.filter(source_key__in=[i.key for i in items])
                     .values_list('source_key', 'status'))
        result['plan'] = dict(Counter(
            'already copied' if known.get(i.key) == StoredFile.COPIED else 'to copy' for i in items))
        result['to_copy'] = [f'{i.key} ({i.expected_bytes or "?"} bytes)' for i in items
                             if known.get(i.key) != StoredFile.COPIED][:500]
        return result
    result['recorded'] = record(items, complete, exists_at_source=source_checker(sources))
    if verify:
        result['verified'] = verify_all()
    result['copied'] = copy_pending(sources, limit=limit)
    result.update(report())
    return result
