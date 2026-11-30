"""Document reads for the app (replaces the app's direct Firestore reads).

    POST /api/v1/store/get    {path}                                  -> {doc}
    POST /api/v1/store/query  {path, where?, orderBy?, limit?, count?} -> {docs} | {count}

`path` is a document path (get) or a collection path (query).
`where`   [[field, op, value], ...]   ops: == != < <= > >= in not-in array-contains array-contains-any
`orderBy` [[field, "asc"|"desc"], ...]
Values and returned data use the tagged form of api.mirror (timestamps as
{"__type": "timestamp", "value": iso}). Each document is checked with
api.docread (the app's firestore.rules, read side). Works on Firestore before
the cutover and on PostgreSQL after it (api.firebase.firestore_db()).
"""

from __future__ import annotations

import json

from ninja import Router

from .. import docread, firebase, ratelimit
from ..errors import ApiError
from ..mirror import decode, encode
from ..security import firebase_auth

router = Router(tags=['store'], auth=firebase_auth)

READS_PER_UID_HOUR = 6000
MAX_LIMIT = 2000   # unbounded app queries (e.g. the activated-QR counter) need room
OPS = {'==': '==', '!=': '!=', '<': '<', '<=': '<=', '>': '>', '>=': '>=', 'in': 'in',
       'not-in': 'not-in', 'array-contains': 'array_contains', 'array_contains': 'array_contains',
       'array-contains-any': 'array_contains_any', 'array_contains_any': 'array_contains_any'}


def _body(request) -> dict:
    try:
        data = json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        raise ApiError('invalid-argument', 'Invalid request.')
    if not isinstance(data, dict):
        raise ApiError('invalid-argument', 'Invalid request.')
    return data


def _path(value, *, document: bool) -> str:
    path = str(value or '').strip().strip('/')
    parts = path.split('/')
    if not path or not all(parts) or (len(parts) % 2 == 0) != document or len(path) > 600:
        raise ApiError('invalid-argument', 'Invalid path.')
    return path


def _reader(request) -> docread.Reader:
    uid = request.auth.uid
    ratelimit.hit(f'store-read:{uid}', limit=READS_PER_UID_HOUR, window_seconds=3600)
    return docread.Reader(firebase.firestore_db(), uid, request.auth.claims)


def _ref(db, path: str):
    if hasattr(db, 'document'):
        return db.document(path)
    return docread._doc_ref(db, path)


def _collection(db, path: str):
    parts = path.split('/')
    if len(parts) == 1:
        return db.collection(path)
    return _ref(db, '/'.join(parts[:-1])).collection(parts[-1])


def _out(reader, path: str, data: dict | None) -> dict:
    doc_id = path.rsplit('/', 1)[-1]
    if data is None:
        return {'id': doc_id, 'path': path, 'exists': False, 'data': None}
    return {'id': doc_id, 'path': path, 'exists': True,
            'data': encode(docread.visible(reader, path, data))}


@router.post('/store/get')
def get_doc(request):
    reader = _reader(request)
    path = _path(_body(request).get('path'), document=True)
    snap = _ref(reader.db, path).get()
    data = snap.to_dict() if snap.exists else None
    if not docread.allowed(reader, path, data):
        raise ApiError('permission-denied', 'Missing or insufficient permissions.')
    return {'doc': _out(reader, path, data)}


@router.post('/store/query')
def query(request):
    reader = _reader(request)
    body = _body(request)
    path = _path(body.get('path'), document=False)
    if not docread.collection_known(path):
        raise ApiError('permission-denied', 'Missing or insufficient permissions.')
    q = _collection(reader.db, path)
    for clause in body.get('where') or []:
        if not isinstance(clause, list) or len(clause) != 3 or str(clause[1]) not in OPS:
            raise ApiError('invalid-argument', 'Invalid filter.')
        q = q.where(str(clause[0]), OPS[str(clause[1])], decode(clause[2]))
    for clause in body.get('orderBy') or []:
        if not isinstance(clause, list) or len(clause) != 2:
            raise ApiError('invalid-argument', 'Invalid order.')
        q = q.order_by(str(clause[0]),
                       direction='DESCENDING' if str(clause[1]).lower() == 'desc' else 'ASCENDING')
    after = body.get('startAfter')
    if after:
        cursor_path = _path(after, document=True)
        if cursor_path.rsplit('/', 1)[0] != path:
            raise ApiError('invalid-argument', 'Invalid cursor.')
        cursor = _ref(reader.db, cursor_path).get()
        if cursor.exists:
            q = q.start_after(cursor)
    count_only = body.get('count') is True
    limit = body.get('limit')
    if limit is not None:
        if not isinstance(limit, int) or limit < 1:
            raise ApiError('invalid-argument', 'Invalid limit.')
    if not count_only:
        q = q.limit(min(limit or MAX_LIMIT, MAX_LIMIT))
    elif limit:
        q = q.limit(limit)
    docs = []
    for snap in q.stream():
        doc_path = f'{path}/{snap.id}'
        data = snap.to_dict() or {}
        if docread.allowed(reader, doc_path, data, listing=True):
            docs.append((doc_path, data))
    if count_only:
        return {'count': len(docs)}
    return {'docs': [_out(reader, p, d) for p, d in docs]}
