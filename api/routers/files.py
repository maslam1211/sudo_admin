"""Photos stored on this server.

    POST /api/v1/uploads          multipart: file, kind, vehicleId? qrId? chatId? requestId?  -> {id, url}
                                  (kind civic_evidence is private: {id} only, url empty)
    GET  /api/v1/media/{id}.{ext} the file (no sign-in; public and unlisted files only)

Private files (vehicle documents, CivicSense evidence) are never served here.
"""

from __future__ import annotations

import re

from django.http import FileResponse, Http404
from ninja import File, Form, Router
from ninja.files import UploadedFile

from files import storage, uploads
from files.models import StoredFile

from ..security import firebase_auth

router = Router(tags=['files'])

ID_RE = re.compile(r'^[0-9a-f]{32}$')


@router.post('/uploads', auth=firebase_auth, response={201: dict})
def upload(
    request,
    file: UploadedFile = File(...),
    kind: str = Form(...),
    vehicleId: str | None = Form(None),
    qrId: str | None = Form(None),
    chatId: str | None = Form(None),
    requestId: str | None = Form(None),
):
    data = file.read(uploads.MAX_UPLOAD_BYTES + 1)
    fields = {'vehicleId': vehicleId, 'qrId': qrId, 'chatId': chatId, 'requestId': requestId}
    return 201, uploads.save_upload(request.auth.uid, kind, data, fields)


@router.get('/media/{name}', auth=None)
def media(request, name: str):
    file_id = name.split('.', 1)[0]
    if not ID_RE.match(file_id):
        raise Http404()
    row = StoredFile.objects.filter(id=file_id, status=StoredFile.COPIED).exclude(
        visibility=StoredFile.PRIVATE).first()
    if row is None or not row.storage_path:
        raise Http404()
    try:
        handle = open(storage.absolute(row.storage_path), 'rb')
    except (OSError, ValueError):
        raise Http404()
    response = FileResponse(handle, content_type=row.content_type or 'application/octet-stream')
    response['Cache-Control'] = 'public, max-age=31536000, immutable'
    response['ETag'] = f'"{row.sha256}"'
    response['X-Content-Type-Options'] = 'nosniff'
    if row.content_type == 'image/svg+xml':
        response['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'"
    return response
