"""Firestore-compatible document store on PostgreSQL.

After the cutover (settings.DATA_STORE = 'postgres') `api.firebase.firestore_db()`
returns a `PgClient` instead of the Firestore client. Every service, the admin
panel and the worker keep calling the same methods (collection / document /
where / order_by / limit / stream / get / set / update / delete / create /
add / count / batch / transactions), and the data lives in
`mirror_firestore_document`, the table the Phase 1 mirror already filled with
every Firestore document. Firebase keeps only Auth and FCM.

Behaviour follows Firestore where the code depends on it:
  - `where` on a missing field never matches; `order_by` drops documents
    without that field; ties are ordered by document id.
  - == / in / array_contains compare numbers by value (1 == 1.0) and never
    match a bool against a number.
  - `update` on a missing document raises NotFound, `create` on an existing
    one raises AlreadyExists; keys of `update` are field paths ("a.b").
  - SERVER_TIMESTAMP, DELETE_FIELD, Increment, ArrayUnion, ArrayRemove,
    Maximum and Minimum work in set / update / create.
  - Transactions read with row locks (SELECT … FOR UPDATE) and write at commit.
  - A deleted document keeps its last data with `deleted_at` set (history),
    exactly as the mirror keeps documents that disappeared from Firestore.

Values are stored with api.mirror.encode (timestamps etc. tagged) and read
back with decode, so rows written here and rows copied from Firestore look
the same.
"""

from __future__ import annotations

import math
import random
import string
from datetime import datetime, timezone
from typing import Any, Iterable

from django.db import transaction as db_transaction
from django.db.models import Q

from .mirror import content_hash, decode, encode
from .models import FirestoreDocument

AUTO_ID_CHARS = string.ascii_letters + string.digits

try:  # google-cloud-firestore is installed with firebase-admin
    from google.api_core.exceptions import AlreadyExists, NotFound
    from google.cloud.firestore_v1 import transforms as _tf
except Exception:  # pragma: no cover - only without firebase-admin
    class NotFound(Exception):
        pass

    class AlreadyExists(Exception):
        pass

    _tf = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def auto_id() -> str:
    return ''.join(random.SystemRandom().choice(AUTO_ID_CHARS) for _ in range(20))


# ─── field paths ─────────────────────────────────────────────────────────────
_MISSING = object()


def _split(field_path: str) -> list[str]:
    field_path = str(field_path)
    if field_path.startswith('`') and field_path.endswith('`'):
        return [field_path[1:-1]]
    return field_path.split('.')


def _get_path(data: dict, parts: list[str]):
    cur: Any = data
    for part in parts:
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _field(data: dict, doc_id: str, field_path: str):
    if field_path == '__name__':
        return doc_id
    return _get_path(data, _split(field_path))


# ─── transforms ──────────────────────────────────────────────────────────────
def _is(value, name: str) -> bool:
    return _tf is not None and value is getattr(_tf, name, None)


def _kind(value) -> str | None:
    if _tf is None:
        return None
    if _is(value, 'SERVER_TIMESTAMP'):
        return 'server_timestamp'
    if _is(value, 'DELETE_FIELD'):
        return 'delete'
    for name in ('Increment', 'ArrayUnion', 'ArrayRemove', 'Maximum', 'Minimum'):
        cls = getattr(_tf, name, None)
        if cls is not None and isinstance(value, cls):
            return name
    return None


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _resolve(value, current, now: datetime):
    """Value to store for one field: plain value or the result of a transform."""
    kind = _kind(value)
    if kind is None:
        if isinstance(value, dict):
            return {k: _resolve(v, _MISSING, now) for k, v in value.items()
                    if _kind(v) != 'delete'}
        if isinstance(value, (list, tuple)):
            return [_resolve(v, _MISSING, now) for v in value]
        if isinstance(value, PgDocumentReference):
            return {'__type': 'ref', 'path': value.path}
        return value
    if kind == 'server_timestamp':
        return now
    if kind == 'Increment':
        step = value.value
        base = current if _num(current) else 0
        return base + step
    if kind in ('Maximum', 'Minimum'):
        other = value.value
        if not _num(current):
            return other
        return max(current, other) if kind == 'Maximum' else min(current, other)
    if kind == 'ArrayUnion':
        out = list(current) if isinstance(current, list) else []
        for item in value.values:
            if not any(_eq(item, x) for x in out):
                out.append(item)
        return out
    if kind == 'ArrayRemove':
        out = list(current) if isinstance(current, list) else []
        return [x for x in out if not any(_eq(x, item) for item in value.values)]
    raise ValueError(f'Unsupported transform {kind}')


def _set_path(data: dict, parts: list[str], value, now: datetime) -> None:
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    last = parts[-1]
    if _kind(value) == 'delete':
        cur.pop(last, None)
        return
    cur[last] = _resolve(value, cur.get(last, _MISSING), now)


def _merge(target: dict, patch: dict, now: datetime) -> None:
    """set(..., merge=True): nested maps merge, everything else replaces."""
    for key, value in patch.items():
        if isinstance(value, dict) and _kind(value) is None:
            existing = target.get(key)
            if not isinstance(existing, dict):
                existing = {}
                target[key] = existing
            _merge(existing, value, now)
        else:
            _set_path(target, [key], value, now)


# ─── comparisons (Firestore value ordering) ──────────────────────────────────
def _rank(value) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1
    if _num(value):
        return 2
    if isinstance(value, datetime):
        return 3
    if isinstance(value, str):
        return 4
    if isinstance(value, (bytes, bytearray)):
        return 5
    if isinstance(value, PgDocumentReference) or (isinstance(value, dict) and value.get('__type') == 'ref'):
        return 6
    if isinstance(value, dict) and value.get('__type') == 'geopoint':
        return 7
    if isinstance(value, list):
        return 8
    return 9


def _norm(value):
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    if isinstance(value, PgDocumentReference):
        return {'__type': 'ref', 'path': value.path}
    if hasattr(value, 'latitude') and hasattr(value, 'longitude') and not isinstance(value, dict):
        return {'__type': 'geopoint', 'latitude': value.latitude, 'longitude': value.longitude}
    return value


def _eq(a, b) -> bool:
    a, b = _norm(a), _norm(b)
    if _rank(a) != _rank(b):
        return False
    if _num(a):
        if isinstance(a, float) and math.isnan(a):
            return isinstance(b, float) and math.isnan(b)
        return a == b
    if isinstance(a, list):
        return len(a) == len(b) and all(_eq(x, y) for x, y in zip(a, b))
    return a == b


def _sort_key(value):
    value = _norm(value)
    rank = _rank(value)
    if rank == 0:
        return (0, 0)
    if rank in (1, 2, 4, 5):
        return (rank, value)
    if rank == 3:
        return (rank, value.timestamp())
    if rank == 6:
        return (rank, value.get('path', '') if isinstance(value, dict) else value.path)
    if rank == 7:
        return (rank, (value.get('latitude'), value.get('longitude')))
    if rank == 8:
        return (rank, tuple(_sort_key(v) for v in value))
    return (rank, str(value))


def _compare(op: str, actual, expected) -> bool:
    if actual is _MISSING:
        return False
    if op == '==':
        return _eq(actual, expected)
    if op == '!=':
        return actual is not None and not _eq(actual, expected)
    if op == 'in':
        return any(_eq(actual, v) for v in expected)
    if op == 'not-in':
        return actual is not None and not any(_eq(actual, v) for v in expected)
    if op == 'array_contains':
        return isinstance(actual, list) and any(_eq(x, expected) for x in actual)
    if op == 'array_contains_any':
        return isinstance(actual, list) and any(_eq(x, v) for x in actual for v in expected)
    a, e = _norm(actual), _norm(expected)
    if _rank(a) != _rank(e) or a is None:
        return False
    ka, ke = _sort_key(a), _sort_key(e)
    return {'<': ka < ke, '<=': ka <= ke, '>': ka > ke, '>=': ka >= ke}[op]


LIST_OPS = ('in', 'not-in', 'array_contains_any')

OPS = {'==', '!=', '<', '<=', '>', '>=', 'in', 'not-in', 'not_in', 'array_contains',
       'array-contains', 'array_contains_any', 'array-contains-any'}


def _op(op: str) -> str:
    op = str(op)
    if op not in OPS:
        raise ValueError(f'Unsupported where operator {op!r}')
    return {'not_in': 'not-in', 'array-contains': 'array_contains',
            'array-contains-any': 'array_contains_any'}.get(op, op)


# ─── paths ───────────────────────────────────────────────────────────────────
def _parent_of(path: str) -> str:
    return path.rsplit('/', 1)[0] if '/' in path else ''


def _row_fields(path: str) -> dict:
    collection_path = _parent_of(path)
    return {
        'collection_path': collection_path,
        'collection_id': collection_path.rsplit('/', 1)[-1],
        'doc_id': path.rsplit('/', 1)[-1],
        'parent_path': _parent_of(collection_path),
    }


def _live(qs):
    return qs.filter(deleted_at__isnull=True)


# ─── snapshots ───────────────────────────────────────────────────────────────
class PgAggregationResult:
    def __init__(self, value, alias='field_1'):
        self.value = value
        self.alias = alias
        self.read_time = _now()


class PgAggregationQuery:
    def __init__(self, query: 'PgQuery', alias=None):
        self._query = query
        self._alias = alias or 'field_1'

    def count(self, alias=None):
        return PgAggregationQuery(self._query, alias or self._alias)

    def get(self, transaction=None, **_):
        n = sum(1 for _ in self._query._matching(transaction))
        return [[PgAggregationResult(n, self._alias)]]

    stream = get


class PgDocumentSnapshot:
    def __init__(self, reference: 'PgDocumentReference', data: dict | None,
                 create_time=None, update_time=None, fields: list[str] | None = None):
        self.reference = reference
        self._data = data
        self._fields = fields
        self.create_time = create_time
        self.update_time = update_time
        self.read_time = _now()

    @property
    def id(self) -> str:
        return self.reference.id

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict | None:
        if self._data is None:
            return None
        data = _out(self._data, self.reference._client)
        if self._fields is not None:
            picked: dict = {}
            for f in self._fields:
                v = _get_path(data, _split(f))
                if v is not _MISSING:
                    _put(picked, _split(f), v)
            return picked
        return data

    def get(self, field_path: str):
        if self._data is None:
            return None
        value = _get_path(self._data, _split(field_path))
        if value is _MISSING:
            raise KeyError(field_path)
        return _out(value, self.reference._client)


def _put(data: dict, parts: list[str], value) -> None:
    cur = data
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _out(value, client):
    """Copy for callers; ref tags become document references, as from Firestore."""
    if isinstance(value, dict):
        if value.get('__type') == 'ref' and 'path' in value:
            return client.document(value['path'])
        if value.get('__type') == 'geopoint':
            try:
                from google.cloud.firestore_v1 import GeoPoint

                return GeoPoint(value['latitude'], value['longitude'])
            except Exception:  # pragma: no cover
                return dict(value)
        return {k: _out(v, client) for k, v in value.items()}
    if isinstance(value, list):
        return [_out(v, client) for v in value]
    return value


def _snapshot(client, row: FirestoreDocument | None, path: str, fields=None) -> PgDocumentSnapshot:
    ref = client.document(path)
    if row is None or row.deleted_at is not None or row.data is None:
        return PgDocumentSnapshot(ref, None)
    return PgDocumentSnapshot(ref, decode(row.data), row.create_time, row.update_time, fields)


# ─── queries ─────────────────────────────────────────────────────────────────
class PgQuery:
    def __init__(self, client: 'PgClient', collection_path: str, filters=(), orders=(),
                 limit: int | None = None, fields: list[str] | None = None, after=None):
        self._client = client
        self._collection_path = collection_path
        self._filters = tuple(filters)
        self._orders = tuple(orders)
        self._limit = limit
        self._fields = fields
        self._after = after   # (doc_id, data) of the start_after cursor

    def _copy(self, **changes) -> 'PgQuery':
        kw = dict(filters=self._filters, orders=self._orders, limit=self._limit, fields=self._fields,
                  after=self._after)
        kw.update(changes)
        return PgQuery(self._client, self._collection_path, **kw)

    def where(self, field_path=None, op_string=None, value=None, *, filter=None):
        if filter is not None:
            field_path = getattr(filter, 'field_path', None)
            op_string = getattr(filter, 'op_string', None)
            value = getattr(filter, 'value', None)
            if field_path is None or op_string is None:
                raise ValueError('Only single-field filters are supported')
        return self._copy(filters=self._filters + ((str(field_path), _op(op_string), value),))

    def order_by(self, field_path, direction='ASCENDING'):
        desc = str(direction).upper() in ('DESCENDING', 'DESC')
        return self._copy(orders=self._orders + ((str(field_path), desc),))

    def limit(self, count: int):
        return self._copy(limit=int(count))

    def select(self, field_paths: Iterable[str]):
        return self._copy(fields=list(field_paths))

    def count(self, alias=None):
        return PgAggregationQuery(self, alias)

    def start_after(self, document_fields_or_snapshot):
        snap = document_fields_or_snapshot
        if not isinstance(snap, PgDocumentSnapshot) or snap._data is None:
            raise ValueError('start_after needs an existing document snapshot')
        return self._copy(after=(snap.id, snap._data))

    def _after_cursor(self, row, data) -> bool:
        """True when (row, data) sorts strictly after the cursor."""
        cursor_id, cursor = self._after
        for fp, desc in self._orders:
            a = _sort_key(_field(data, row.doc_id, fp))
            b = _sort_key(_field(cursor, cursor_id, fp))
            if a != b:
                return (a < b) if desc else (a > b)
        last_desc = self._orders[-1][1] if self._orders else False
        if row.doc_id == cursor_id:
            return False
        return (row.doc_id < cursor_id) if last_desc else (row.doc_id > cursor_id)

    # ── execution ──
    def _rows(self, lock: bool):
        qs = _live(FirestoreDocument.objects.filter(collection_path=self._collection_path,
                                                    data__isnull=False))
        # Push plain string equality into SQL (works on SQLite and PostgreSQL);
        # every filter is checked again below with Firestore semantics.
        for field_path, op, value in self._filters:
            if field_path == '__name__' or '`' in field_path or '__' in field_path:
                continue
            key = '__'.join(_split(field_path))
            if op == '==' and isinstance(value, str):
                qs = qs.filter(**{f'data__{key}': value})
            elif op == 'in' and value and all(isinstance(v, str) for v in value):
                qs = qs.filter(**{f'data__{key}__in': list(value)})
        if lock:
            qs = qs.select_for_update()
        return qs

    def _matching(self, transaction=None):
        lock = getattr(transaction, '_locks', False)
        filters = [(fp, op, [_norm(x) for x in v] if op in LIST_OPS else _norm(v))
                   for fp, op, v in self._filters]
        items = []
        for row in self._rows(lock):
            data = decode(row.data)
            if all(_compare(op, _field(data, row.doc_id, fp), v) for fp, op, v in filters):
                items.append((row, data))
        if self._orders:
            for fp, _ in self._orders:
                items = [(r, d) for r, d in items if _field(d, r.doc_id, fp) is not _MISSING]
            last_desc = self._orders[-1][1]
            items.sort(key=lambda it: it[0].doc_id, reverse=last_desc)
            for fp, desc in reversed(self._orders):
                items.sort(key=lambda it, fp=fp: _sort_key(_field(it[1], it[0].doc_id, fp)), reverse=desc)
        else:
            items.sort(key=lambda it: it[0].doc_id)
        if self._after is not None:
            items = [(r, d) for r, d in items if self._after_cursor(r, d)]
        if self._limit is not None:
            items = items[:self._limit]
        return items

    def stream(self, transaction=None, **_):
        for row, data in self._matching(transaction):
            ref = self._client.document(row.path)
            yield PgDocumentSnapshot(ref, data, row.create_time, row.update_time, self._fields)

    def get(self, transaction=None, **_):
        return list(self.stream(transaction=transaction))


class PgCollectionReference(PgQuery):
    def __init__(self, client: 'PgClient', path: str):
        super().__init__(client, path)
        self._path = path

    @property
    def id(self) -> str:
        return self._path.rsplit('/', 1)[-1]

    @property
    def path(self) -> str:
        return self._path

    @property
    def parent(self):
        parent = _parent_of(self._path)
        return self._client.document(parent) if parent else None

    def document(self, document_id: str | None = None) -> 'PgDocumentReference':
        return self._client.document(f'{self._path}/{document_id or auto_id()}')

    def add(self, document_data: dict, document_id: str | None = None):
        ref = self.document(document_id)
        ref.create(document_data)
        return _now(), ref

    def list_documents(self, page_size=None, **_):
        prefix = self._path + '/'
        rows = FirestoreDocument.objects.filter(collection_path=self._path)
        ids = set(_live(rows).values_list('doc_id', flat=True))
        # Deleted documents that still hold subcollections are listed, as in Firestore.
        for path in _live(FirestoreDocument.objects.filter(parent_path__startswith=prefix)) \
                .values_list('parent_path', flat=True).distinct():
            ids.add(path[len(prefix):].split('/', 1)[0])
        return [self.document(i) for i in sorted(ids)]


class PgDocumentReference:
    def __init__(self, client: 'PgClient', path: str):
        self._client = client
        self._path = path.strip('/')

    def __eq__(self, other):
        return isinstance(other, PgDocumentReference) and other._path == self._path

    def __hash__(self):
        return hash(self._path)

    def __repr__(self):
        return f'<PgDocumentReference {self._path}>'

    @property
    def id(self) -> str:
        return self._path.rsplit('/', 1)[-1]

    @property
    def path(self) -> str:
        return self._path

    @property
    def parent(self) -> PgCollectionReference:
        return self._client.collection(_parent_of(self._path))

    def collection(self, collection_id: str) -> PgCollectionReference:
        return self._client.collection(f'{self._path}/{collection_id}')

    def collections(self, page_size=None, **_):
        ids = _live(FirestoreDocument.objects.filter(parent_path=self._path)) \
            .values_list('collection_id', flat=True).distinct()
        return [self.collection(i) for i in sorted(set(ids))]

    def get(self, field_paths=None, transaction=None, **_):
        qs = FirestoreDocument.objects.filter(path=self._path)
        if getattr(transaction, '_locks', False):
            qs = qs.select_for_update()
        return _snapshot(self._client, qs.first(), self._path, list(field_paths) if field_paths else None)

    def set(self, document_data: dict, merge=False):
        _write(self._client, 'set', self._path, document_data, merge=merge)
        return _WriteResult()

    def update(self, field_updates: dict, option=None):
        _write(self._client, 'update', self._path, field_updates)
        return _WriteResult()

    def create(self, document_data: dict):
        _write(self._client, 'create', self._path, document_data)
        return _WriteResult()

    def delete(self, option=None):
        _write(self._client, 'delete', self._path, None)
        return _now()


class _WriteResult:
    def __init__(self):
        self.update_time = _now()


# ─── writes ──────────────────────────────────────────────────────────────────
def _apply(op: str, path: str, data, merge=False, now: datetime | None = None) -> None:
    """One write, inside the caller's atomic block."""
    now = now or _now()
    row = FirestoreDocument.objects.select_for_update().filter(path=path).first()
    exists = row is not None and row.deleted_at is None and row.data is not None
    current = decode(row.data) if exists else {}

    if op == 'delete':
        if row is not None and row.deleted_at is None:
            row.deleted_at = now
            row.synced_at = now
            row.save(update_fields=['deleted_at', 'synced_at'])
        return
    if op == 'create' and exists:
        raise AlreadyExists(f'Document already exists: {path}')
    if op == 'update' and not exists:
        raise NotFound(f'No document to update: {path}')

    if op == 'update':
        new = current
        for key, value in (data or {}).items():
            _set_path(new, _split(key), value, now)
    elif op == 'set' and merge:
        new = current
        if isinstance(merge, (list, tuple)):
            for key in merge:
                value = _get_path(data, _split(key))
                if value is not _MISSING:
                    _set_path(new, _split(key), value, now)
        else:
            _merge(new, data or {}, now)
    else:  # set (replace) / create
        new = {}
        _merge(new, data or {}, now)

    stored = encode(new)
    fields = _row_fields(path)
    if row is None:
        FirestoreDocument.objects.create(path=path, data=stored, content_hash=content_hash(stored),
                                         create_time=now, update_time=now, synced_at=now, **fields)
        _ensure_parents(path, now)
    else:
        row.data = stored
        row.content_hash = content_hash(stored)
        if not exists:
            row.create_time = now
        row.update_time = now
        row.synced_at = now
        row.deleted_at = None
        row.save(update_fields=['data', 'content_hash', 'create_time', 'update_time',
                                'synced_at', 'deleted_at'])


def _ensure_parents(path: str, now: datetime) -> None:
    """A subcollection document makes its ancestors show in list_documents
    (Firestore 'missing' documents); they hold no data of their own."""
    parent_doc = _parent_of(_parent_of(path))
    while parent_doc:
        if FirestoreDocument.objects.filter(path=parent_doc).exists():
            return
        FirestoreDocument.objects.create(path=parent_doc, data=None, content_hash='',
                                         synced_at=now, **_row_fields(parent_doc))
        parent_doc = _parent_of(_parent_of(parent_doc))


def _write(client, op: str, path: str, data, merge=False) -> None:
    if getattr(client, 'fail_writes', False):   # tests
        raise RuntimeError('write failed')
    with db_transaction.atomic():
        _apply(op, path, data, merge=merge)


class PgWriteBatch:
    def __init__(self, client: 'PgClient'):
        self._client = client
        self._ops: list[tuple] = []

    def set(self, reference, document_data, merge=False):
        self._ops.append(('set', reference.path, document_data, merge))
        return self

    def update(self, reference, field_updates, option=None):
        self._ops.append(('update', reference.path, field_updates, False))
        return self

    def create(self, reference, document_data):
        self._ops.append(('create', reference.path, document_data, False))
        return self

    def delete(self, reference, option=None):
        self._ops.append(('delete', reference.path, None, False))
        return self

    def commit(self, **_):
        if getattr(self._client, 'fail_writes', False):   # tests
            raise RuntimeError('write failed')
        now = _now()
        with db_transaction.atomic():
            for op, path, data, merge in self._ops:
                _apply(op, path, data, merge=merge, now=now)
        self._ops = []
        return [_WriteResult()]

    def __len__(self):
        return len(self._ops)


class PgTransaction(PgWriteBatch):
    """Reads lock their rows; writes are kept and applied at commit."""

    _locks = True

    def get(self, ref_or_query, **_):
        if isinstance(ref_or_query, PgDocumentReference):
            return iter([ref_or_query.get(transaction=self)])
        return ref_or_query.stream(transaction=self)


PgWriteBatch._locks = False


def run_in_transaction(tx: PgTransaction, fn, *args, **kwargs):
    with db_transaction.atomic():
        result = fn(tx, *args, **kwargs)
        tx.commit()
        return result


class PgClient:
    """Drop-in for google.cloud.firestore.Client (the parts this project uses)."""

    project = 'postgres'

    def collection(self, *path_parts: str) -> PgCollectionReference:
        path = '/'.join(p.strip('/') for p in path_parts)
        if path.count('/') % 2:
            raise ValueError(f'Not a collection path: {path}')
        return PgCollectionReference(self, path)

    def document(self, *path_parts: str) -> PgDocumentReference:
        path = '/'.join(p.strip('/') for p in path_parts)
        if path.count('/') % 2 == 0:
            raise ValueError(f'Not a document path: {path}')
        return PgDocumentReference(self, path)

    def collections(self, **_):
        ids = _live(FirestoreDocument.objects.filter(parent_path='')) \
            .values_list('collection_id', flat=True).distinct()
        return [self.collection(i) for i in sorted(set(ids))]

    def batch(self) -> PgWriteBatch:
        return PgWriteBatch(self)

    def transaction(self, **_) -> PgTransaction:
        return PgTransaction(self)

    def get_all(self, references, field_paths=None, transaction=None, **_):
        for ref in references:
            yield ref.get(field_paths=field_paths, transaction=transaction)
