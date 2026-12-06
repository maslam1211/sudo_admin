from django.apps import AppConfig


class UsageConfig(AppConfig):
    """Who uses which feature, from API requests and from the copied data (admin Usage page)."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'usage'
