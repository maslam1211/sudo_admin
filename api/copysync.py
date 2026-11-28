"""Shared Firestore -> PostgreSQL copy for domain tables (read-only on Firestore).

A domain declares its tables:

    TABLES = [Table('calls', Call, lambda d: {'caller_id': text(d.get('callerId'), 128), ...})]

and a sub-document model with fields (path, collection, parent_id, document,
synced_at, deleted_at), plus any typed columns filled by an optional
`sub_columns(path, data) -> dict`. Then:

    import_everything(db, TABLES, SubModel, subcollections=...)  # whole collections
    import_doc(db, TABLES, SubModel, collection, doc_id)          # one document (after an API write)
    reconcile(db, TABLES, SubModel)                                # report, record by record

Every row keeps the full Firestore document (types tagged by api.mirror.encode).
Documents that disappear are kept, marked deleted. Subcollections are found by
listing, at any depth, so none can be missed; listing costs one Firestore read
per document, so frequent runs can skip it and a daily run does the walk.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from django.db import models as dj_models
from django.utils import timezone as dj_tz

from .mirror import content_hash, encode


@dataclass(frozen=True)
class Table:
    collection: str
    model: type[dj_models.Model]
    columns: Callable[[dict], dict]


def text(value, n: int) -> str:
    return str(value or '')[:n]


def when(value):
    """Firestore Timestamp, ISO string or epoch millis -> aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 10**11:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def flag(value) -> bool:
    return value is True


def _now():
    return dj_tz.now()


def _store(table: Table, doc_id: str, data: dict) -> None:
    table.model.objects.update_or_create(pk=doc_id, defaults={
        **table.columns(data), 'document': encode(data), 'synced_at': _now(), 'deleted_at': None})


def _walk(ref, base: str, collection: str, parent_id: str, sub_model, seen: set, sub_columns=None) -> None:
    for sub in ref.collections():
        streamed = set()
        for snap in sub.stream():
            streamed.add(snap.id)
            path = f'{base}/{sub.id}/{snap.id}'
            data = snap.to_dict() or {}
            sub_model.objects.update_or_create(path=path, defaults={
                **(sub_columns(path, data) if sub_columns else {}),
                'collection': collection, 'parent_id': parent_id, 'document': encode(data),
                'synced_at': _now(), 'deleted_at': None})
            seen.add(path)
            _walk(snap.reference, path, collection, parent_id, sub_model, seen, sub_columns)
        for child in sub.list_documents():
            if child.id not in streamed:
                _walk(child, f'{base}/{sub.id}/{child.id}', collection, parent_id, sub_model, seen, sub_columns)


def import_doc(db, tables, sub_model, collection: str, doc_id: str, *, sub_columns=None) -> None:
    table = {t.collection: t for t in tables}[collection]
    ref = db.collection(collection).document(doc_id)
    snap = ref.get()
    if snap.exists:
        _store(table, doc_id, snap.to_dict() or {})
    else:
        table.model.objects.filter(pk=doc_id, deleted_at__isnull=True).update(deleted_at=_now())
    seen: set = set()
    _walk(ref, f'{collection}/{doc_id}', collection, doc_id, sub_model, seen, sub_columns)
    sub_model.objects.filter(collection=collection, parent_id=doc_id, deleted_at__isnull=True) \
        .exclude(path__in=seen).update(deleted_at=_now())


def import_everything(db, tables, sub_model, *, subcollections: bool = True, sub_columns=None) -> dict:
    stats = {}
    for table in tables:
        coll = db.collection(table.collection)
        seen_docs, seen_subs = set(), set()
        for snap in coll.stream():
            seen_docs.add(snap.id)
            _store(table, snap.id, snap.to_dict() or {})
        gone = table.model.objects.filter(deleted_at__isnull=True).exclude(pk__in=seen_docs) \
            .update(deleted_at=_now())
        if subcollections:
            for doc_id in seen_docs | {r.id for r in coll.list_documents()}:
                _walk(coll.document(doc_id), f'{table.collection}/{doc_id}', table.collection, doc_id,
                      sub_model, seen_subs, sub_columns)
            sub_model.objects.filter(collection=table.collection, deleted_at__isnull=True) \
                .exclude(path__in=seen_subs).update(deleted_at=_now())
        stats[table.collection] = {'imported': len(seen_docs), 'marked_deleted': gone,
                                   'sub_documents': len(seen_subs) if subcollections else 'not walked'}
    return stats


def compare(label: str, firestore_docs: dict, rows: dict, out: list) -> dict:
    missing = sorted(set(firestore_docs) - set(rows))
    extra = sorted(set(rows) - set(firestore_docs))
    changed = sorted(i for i in set(firestore_docs) & set(rows)
                     if content_hash(firestore_docs[i]) != content_hash(rows[i]))
    for kind, ids in (('missing in PostgreSQL', missing), ('only in PostgreSQL', extra), ('different', changed)):
        for i in ids[:20]:
            out.append(f'  {label}: {kind}: {i}')
    return {'firestore': len(firestore_docs), 'postgres': len(rows),
            'missing': len(missing), 'extra': len(extra), 'different': len(changed)}


def _walk_docs(ref, base: str, out: dict) -> None:
    for sub in ref.collections():
        streamed = set()
        for snap in sub.stream():
            streamed.add(snap.id)
            out[f'{base}/{sub.id}/{snap.id}'] = encode(snap.to_dict() or {})
            _walk_docs(snap.reference, f'{base}/{sub.id}/{snap.id}', out)
        for child in sub.list_documents():
            if child.id not in streamed:
                _walk_docs(child, f'{base}/{sub.id}/{child.id}', out)


def reconcile(db, tables, sub_model) -> tuple[dict, list[str]]:
    """{label: counts} and the list of differences (first 20 per kind)."""
    live = {'deleted_at__isnull': True}
    problems: list[str] = []
    report, subs = {}, {}
    for table in tables:
        coll = db.collection(table.collection)
        docs = {s.id: encode(s.to_dict() or {}) for s in coll.stream()}
        for doc_id in set(docs) | {r.id for r in coll.list_documents()}:
            _walk_docs(coll.document(doc_id), f'{table.collection}/{doc_id}', subs)
        report[table.collection] = compare(table.collection, docs,
                                           {str(r.pk): r.document for r in table.model.objects.filter(**live)},
                                           problems)
    report['subcollections'] = compare('subcollections', subs,
                                       {r.path: r.document for r in sub_model.objects.filter(**live)}, problems)
    return report, problems
