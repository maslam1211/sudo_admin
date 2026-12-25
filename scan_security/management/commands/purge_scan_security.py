from django.core.management.base import BaseCommand

from scan_security.service import purge_old


class Command(BaseCommand):
    help = 'Delete scan events and sessions older than the retention period.'

    def handle(self, *args, **opts):
        ev, se = purge_old()
        self.stdout.write(f'deleted {ev} events, {se} sessions')
