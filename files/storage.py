"""Bytes on disk for StoredFile rows: PRIVATE_MEDIA_ROOT/files/<visibility>/<kind>/<id[:2]>/<id><ext>.

Writes go to a .part file, are fsync'd and renamed, so a crash never leaves
a half file under the final name. The folder is not served by nginx.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from api import private_storage

EXTENSIONS = {
    'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/heic': '.heic',
    'image/gif': '.gif', 'image/svg+xml': '.svg', 'image/bmp': '.bmp', 'image/avif': '.avif',
    'application/pdf': '.pdf', 'video/mp4': '.mp4', 'video/quicktime': '.mov', 'video/webm': '.webm',
}


def sniff(head: bytes) -> str:
    found = private_storage.sniff_content_type(head)
    if found:
        return found
    if head[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if head[:2] == b'BM':
        return 'image/bmp'
    if len(head) >= 12 and head[4:8] == b'ftyp':
        brand = head[8:12]
        if brand in (b'avif', b'avis'):
            return 'image/avif'
        return 'video/quicktime' if brand == b'qt  ' else 'video/mp4'
    if head[:4] == b'\x1aE\xdf\xa3':
        return 'video/webm'
    if head.lstrip()[:5] in (b'<svg ', b'<?xml'):
        return 'image/svg+xml'
    return ''


def _segment(value: str) -> str:
    cleaned = ''.join(c for c in str(value) if c.isalnum() or c in '-_')
    return cleaned[:64] or 'other'


def root() -> Path:
    path = private_storage.root() / 'files'
    path.mkdir(parents=True, exist_ok=True)
    return path


def relative_path(*, file_id: str, visibility: str, kind: str, content_type: str, sha256: str) -> str:
    """The checksum is part of the name, so a new version never overwrites an earlier copy."""
    ext = EXTENSIONS.get(content_type, '.bin')
    return os.path.join('files', _segment(visibility), _segment(kind), file_id[:2],
                        f'{file_id}-{sha256[:16]}{ext}')


def absolute(relative: str) -> Path:
    return private_storage.absolute(relative)


class Receiver:
    """Streams bytes to a temporary file, hashing as it goes."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        tmp_dir = root() / '.incoming'
        tmp_dir.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_dir / f'{os.getpid()}-{id(self)}.part'
        self._fh = open(self.tmp, 'wb')
        self.sha256 = hashlib.sha256()
        self.md5 = hashlib.md5()
        self.size = 0
        self.head = b''

    def write(self, chunk: bytes) -> int:
        if not chunk:
            return 0
        self.size += len(chunk)
        if self.size > self.max_bytes:
            raise ValueError(f'larger than {self.max_bytes // (1024 * 1024)} MB')
        if len(self.head) < 32:
            self.head += chunk[:32 - len(self.head)]
        self.sha256.update(chunk)
        self.md5.update(chunk)
        self._fh.write(chunk)
        return len(chunk)

    def finish(self, relative: str) -> None:
        """Moves the received file to its final place (mode 600)."""
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        target = absolute(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.tmp, target)
        os.chmod(target, 0o600)

    def discard(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass
        self.tmp.unlink(missing_ok=True)


def save_bytes(data: bytes, *, file_id: str, visibility: str, kind: str, content_type: str) -> tuple[str, str]:
    """Writes `data`; returns (relative path, sha256)."""
    receiver = Receiver(max_bytes=len(data) + 1)
    try:
        receiver.write(data)
        digest = receiver.sha256.hexdigest()
        relative = relative_path(file_id=file_id, visibility=visibility, kind=kind, content_type=content_type,
                                 sha256=digest)
        receiver.finish(relative)
    except Exception:
        receiver.discard()
        raise
    return relative, digest


def sha256_of(relative: str) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(absolute(relative), 'rb') as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()
    except (OSError, ValueError):
        return None
