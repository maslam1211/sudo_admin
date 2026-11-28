"""Phase 4b: fill PostgreSQL with vehicles and QR codes and prove nothing is missing.

    python manage.py migrate_vehicles            # reconcile only (read-only)
    python manage.py migrate_vehicles --apply    # import (with subcollections), then reconcile

Compares vehicles, qrcodes and multipurpose_qrs, and every document in any
subcollection under them, record by record in both directions. Exits
non-zero on any difference. Never writes to Firestore.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from api import firebase
from api.mirror import encode
from vehicles import sync
from vehicles.models import VehicleSubDocument

from .migrate_accounts import _walk
from .migrate_phase2 import _compare


class Command(BaseCommand):
    help = 'Import vehicles and QR codes from Firestore and reconcile them with PostgreSQL.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, apply=False, **opts):
        db = firebase.firestore_db()
        if apply:
            self.stdout.write(f'import vehicles: {sync.import_everything(db, subcollections=True)}')

        live = {'deleted_at__isnull': True}
        problems: list[str] = []
        report = {}
        subs: dict = {}
        for table in sync.TABLES:
            coll = db.collection(table.collection)
            docs = {s.id: encode(s.to_dict() or {}) for s in coll.stream()}
            for doc_id in set(docs) | {r.id for r in coll.list_documents()}:
                _walk(coll.document(doc_id), f'{table.collection}/{doc_id}', subs)
            report[table.collection] = _compare(table.collection, docs,
                                                {r.pk: r.document for r in table.model.objects.filter(**live)},
                                                problems)
        report['subcollections'] = _compare('subcollections', subs,
                                            {r.path: r.document for r in VehicleSubDocument.objects.filter(**live)},
                                            problems)
        for name, stats in report.items():
            self.stdout.write(f'{name}: ' + ', '.join(f'{k}={v}' for k, v in stats.items()))
        for line in problems:
            self.stdout.write(line)
        bad = sum(s['missing'] + s['extra'] + s['different'] for s in report.values())
        if bad:
            raise CommandError(f'Reconcile found {bad} difference(s). Re-run with --apply, '
                               'or check records changed while it ran.')
        self.stdout.write(self.style.SUCCESS('Reconcile OK: vehicles and QR codes in PostgreSQL match Firestore.'))
