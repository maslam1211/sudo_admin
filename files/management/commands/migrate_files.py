"""Copy every file (Cloudinary, Firebase Storage, linked images) to this server.

    python manage.py migrate_files                  # dry run: list the sources, say what would be copied
    python manage.py migrate_files --apply          # copy new / changed files, then report
    python manage.py migrate_files --apply --verify # also re-check every saved copy's SHA-256
    python manage.py migrate_files --report         # counts from our database only (no source calls)

Exits non-zero when a file that exists at its source is not copied yet.
Read-only at the sources: nothing in Cloudinary, Firebase or Firestore is
changed or deleted. Safe to re-run.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from files import migrate


class Command(BaseCommand):
    help = 'Copy every uploaded file to this server, with checksums.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Copy files (default is a dry run).')
        parser.add_argument('--verify', action='store_true', help='Re-hash every saved copy.')
        parser.add_argument('--report', action='store_true', help='Only print the report from our database.')
        parser.add_argument('--limit', type=int, default=0, help='Copy at most this many files this run.')
        parser.add_argument('--skip', action='append', default=[], choices=['cloudinary', 'firebase', 'links'])

    def handle(self, *args, apply=False, verify=False, report=False, limit=0, skip=(), **opts):
        if report:
            result = migrate.report()
        else:
            sources = migrate.default_sources()
            if 'cloudinary' in skip:
                sources.cloudinary_api = None
            elif sources.cloudinary_api is None:
                self.stderr.write('Cloudinary API key/secret not set: Cloudinary files are NOT listed.')
            if 'firebase' in skip:
                sources.bucket = None
            if 'links' in skip:
                sources.links = False
            result = migrate.run(sources, apply=apply, verify=verify, limit=limit)

        for kind, counts in (result.get('by_kind') or {}).items():
            mb = round(counts.get('bytes', 0) / 1e6, 1)
            self.stdout.write(f'  {kind:45} files={counts.get("files", 0):5} copied={counts.get("copied", 0):5} '
                              f'pending={counts.get("pending", 0)} failed={counts.get("failed", 0)} '
                              f'gone_at_source={counts.get("gone_at_source", 0)} {mb} MB')
        summary = {k: v for k, v in result.items() if k not in ('by_kind', 'to_copy')}
        self.stdout.write(json.dumps(summary, indent=1, default=str))
        if not apply and not report:
            for line in result.get('to_copy', [])[:50]:
                self.stdout.write(f'  would copy {line}')
            self.stdout.write(self.style.WARNING('DRY RUN: nothing was copied or written.'))
            return
        if not result.get('ok'):
            raise CommandError(f'{len(result["problems"])} file(s) not copied yet; see "problems" above.')
        self.stdout.write(self.style.SUCCESS('OK: every file that exists at its source has a verified copy.'))
