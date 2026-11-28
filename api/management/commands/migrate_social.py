"""Step 4: fill PostgreSQL with notifications, chats and messages, community
posts, comments, likes, saves, profiles and reports, and prove nothing is missing.

    python manage.py migrate_social            # reconcile only (read-only)
    python manage.py migrate_social --apply    # import (with subcollections), then reconcile

Exits non-zero on any difference. Never writes to Firestore. A chat or a
notification that arrives while it runs shows as a difference: run it again.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from api import firebase
from social import sync


class Command(BaseCommand):
    help = 'Import notifications, chat and community from Firestore and reconcile them with PostgreSQL.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, apply=False, **opts):
        db = firebase.firestore_db()
        if apply:
            self.stdout.write(f'import social: {sync.import_everything(db, subcollections=True)}')
        report, problems = sync.reconcile(db)
        for name, stats in report.items():
            self.stdout.write(f'{name}: ' + ', '.join(f'{k}={v}' for k, v in stats.items()))
        for line in problems:
            self.stdout.write(line)
        bad = sum(s['missing'] + s['extra'] + s['different'] for s in report.values())
        if bad:
            raise CommandError(f'Reconcile found {bad} difference(s). Re-run with --apply, '
                               'or check records changed while it ran.')
        self.stdout.write(self.style.SUCCESS('Reconcile OK: notifications, chat and community match Firestore.'))
