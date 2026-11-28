"""Phase 4c: fill PostgreSQL with vehicle documents, scans, transfers, parking,
fleet, calls and Lost Mode data, and prove nothing is missing.

    python manage.py migrate_activity            # reconcile only (read-only)
    python manage.py migrate_activity --apply    # import (with subcollections), then reconcile

Exits non-zero on any difference. Never writes to Firestore.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from activity import sync
from api import firebase


class Command(BaseCommand):
    help = 'Import Phase 4c collections from Firestore and reconcile them with PostgreSQL.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, apply=False, **opts):
        db = firebase.firestore_db()
        if apply:
            self.stdout.write(f'import activity: {sync.import_everything(db, subcollections=True)}')
        report, problems = sync.reconcile(db)
        for name, stats in report.items():
            self.stdout.write(f'{name}: ' + ', '.join(f'{k}={v}' for k, v in stats.items()))
        for line in problems:
            self.stdout.write(line)
        bad = sum(s['missing'] + s['extra'] + s['different'] for s in report.values())
        if bad:
            raise CommandError(f'Reconcile found {bad} difference(s). Re-run with --apply, '
                               'or check records changed while it ran.')
        self.stdout.write(self.style.SUCCESS('Reconcile OK: Phase 4c data in PostgreSQL matches Firestore.'))
