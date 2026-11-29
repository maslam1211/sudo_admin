from django.apps import AppConfig


class FilesConfig(AppConfig):
    """Every uploaded file (Cloudinary, Firebase Storage, linked images) kept on this server (step 5)."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'files'
