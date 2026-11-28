from django.apps import AppConfig


class ActivityConfig(AppConfig):
    """Vehicle documents, scans, transfers, parking, fleet, calls, Lost Mode (Phase 4c)."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'activity'
