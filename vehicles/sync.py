"""Copy vehicles and QR codes Firestore -> PostgreSQL (read-only on Firestore)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from django.db import models as dj_models
from django.utils import timezone as dj_tz

from api.mirror import decode, encode

from .models import MultipurposeQr, QrCode, Vehicle, VehiclesImport, VehicleSubDocument

logger = logging.getLogger(__name__)


def _dt(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _s(value, n) -> str:
    return str(value or '')[:n]


def vehicle_columns(d: dict) -> dict:
    return {
        'owner_id': _s(d.get('ownerId'), 128),
        'registration_number': _s(d.get('registrationNumber') or d.get('vehicle_number'), 32).upper(),
        'vehicle_type': _s(d.get('vehicleType'), 32),
        'make': _s(d.get('make'), 80),
        'model': _s(d.get('model'), 80),
        'qr_code_id': _s(d.get('qrCodeId'), 128),
        'is_qr_generated': d.get('isQrGenerated') is True,
        'is_lost_mode': d.get('isLostMode') is True,
        'assigned_family_member_id': _s(d.get('assignedFamilyMemberId'), 128),
        'pending_transfer_id': _s(d.get('pendingTransferId'), 128),
        'created_at': _dt(d.get('createdAt')),
    }


def qr_columns(d: dict) -> dict:
    return {
        'qr_id': _s(d.get('qrId'), 128),
        'user_id': _s(d.get('userID') or d.get('userId'), 128),
        'vehicle_id': _s(d.get('vehicleID') or d.get('vehicleId'), 128),
        'is_assigned': d.get('isAssigned') is True,
        'qr_type': _s(d.get('qrType'), 32),
        'created_at': _dt(d.get('createdDateTime')),
    }


def multipurpose_columns(d: dict) -> dict:
    return {
        'qr_id': _s(d.get('qrId'), 128),
        'user_id': _s(d.get('userID') or d.get('userId'), 128),
        'is_assigned': d.get('isAssigned') is True,
        'qr_type': _s(d.get('qrType'), 32),
        'category': _s(d.get('category'), 64),
        'created_at': _dt(d.get('createdDateTime')),
    }


@dataclass(frozen=True)
class Table:
    collection: str
    model: type[dj_models.Model]
    columns: Callable[[dict], dict]


TABLES = [
    Table('vehicles', Vehicle, vehicle_columns),
    Table('qrcodes', QrCode, qr_columns),
    Table('multipurpose_qrs', MultipurposeQr, multipurpose_columns),
]
TABLE = {t.collection: t for t in TABLES}


def _now():
    return dj_tz.now()


def _store(table: Table, doc_id: str, data: dict) -> None:
    table.model.objects.update_or_create(id=doc_id, defaults={
        **table.columns(data), 'document': encode(data), 'synced_at': _now(), 'deleted_at': None})


def _walk_subs(ref, base: str, collection: str, parent_id: str, seen: set) -> None:
    for sub in ref.collections():
        streamed = set()
        for snap in sub.stream():
            streamed.add(snap.id)
            path = f'{base}/{sub.id}/{snap.id}'
            VehicleSubDocument.objects.update_or_create(path=path, defaults={
                'collection': collection, 'parent_id': parent_id, 'document': encode(snap.to_dict() or {}),
                'synced_at': _now(), 'deleted_at': None})
            seen.add(path)
            _walk_subs(snap.reference, path, collection, parent_id, seen)
        for child in sub.list_documents():
            if child.id not in streamed:
                _walk_subs(child, f'{base}/{sub.id}/{child.id}', collection, parent_id, seen)


def import_doc(db, collection: str, doc_id: str) -> None:
    """One document and everything under it (used after each API write)."""
    table = TABLE[collection]
    ref = db.collection(collection).document(doc_id)
    snap = ref.get()
    if snap.exists:
        _store(table, doc_id, snap.to_dict() or {})
    else:
        table.model.objects.filter(pk=doc_id, deleted_at__isnull=True).update(deleted_at=_now())
    seen: set = set()
    _walk_subs(ref, f'{collection}/{doc_id}', collection, doc_id, seen)
    VehicleSubDocument.objects.filter(collection=collection, parent_id=doc_id, deleted_at__isnull=True) \
        .exclude(path__in=seen).update(deleted_at=_now())


def import_everything(db, *, subcollections: bool = True) -> dict:
    """subcollections=False skips listing every document's subcollections
    (one extra Firestore read per document); the daily run does the full walk."""
    stats = {}
    for table in TABLES:
        coll = db.collection(table.collection)
        seen_docs, seen_subs = set(), set()
        for snap in coll.stream():
            seen_docs.add(snap.id)
            _store(table, snap.id, snap.to_dict() or {})
        gone = table.model.objects.filter(deleted_at__isnull=True).exclude(pk__in=seen_docs).update(deleted_at=_now())
        if subcollections:
            parents = {r.id for r in coll.list_documents()}
            for doc_id in seen_docs | parents:
                _walk_subs(coll.document(doc_id), f'{table.collection}/{doc_id}', table.collection, doc_id,
                           seen_subs)
            VehicleSubDocument.objects.filter(collection=table.collection, deleted_at__isnull=True) \
                .exclude(path__in=seen_subs).update(deleted_at=_now())
        stats[table.collection] = {'imported': len(seen_docs), 'marked_deleted': gone,
                                   'sub_documents': len(seen_subs) if subcollections else 'not walked'}
    if not subcollections:
        return stats
    VehiclesImport.objects.update_or_create(id='full', defaults={'finished_at': _now()})
    return stats


def postgres_ready() -> bool:
    try:
        return VehiclesImport.objects.filter(id='full').exists()
    except Exception:
        return False


def document(collection: str, doc_id: str) -> dict | None:
    row = TABLE[collection].model.objects.filter(pk=doc_id, deleted_at__isnull=True).first()
    return decode(row.document) if row else None
