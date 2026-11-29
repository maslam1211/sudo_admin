"""One row per file kept on this server.

Sources:
    cloudinary         every asset in the Cloudinary account (listed with the Admin API)
    firebase_storage   every object in the Firebase Storage bucket
    link               any other image link found in the Firestore data (e.g. Google profile photos)
    upload             files the app uploads to this server directly

The bytes live under PRIVATE_MEDIA_ROOT/files/<visibility>/<kind>/ (not served
by nginx). `public` and `unlisted` files are served by GET /api/v1/media/<id>,
because the app shows them with a plain link, exactly as on Cloudinary today;
`private` files (vehicle documents, CivicSense evidence) never are.
Nothing at the source is changed or deleted.
"""

from django.db import models


class StoredFile(models.Model):
    SOURCE_CLOUDINARY = 'cloudinary'
    SOURCE_FIREBASE = 'firebase_storage'
    SOURCE_LINK = 'link'
    SOURCE_UPLOAD = 'upload'

    PUBLIC, UNLISTED, PRIVATE = 'public', 'unlisted', 'private'

    PENDING, COPIED, FAILED = 'pending', 'copied', 'failed'

    id = models.CharField(max_length=32, primary_key=True)                # uuid4 hex
    source = models.CharField(max_length=20, db_index=True)
    source_key = models.CharField(max_length=1024, unique=True)         # cloudinary:image/upload/<public_id>, gs://b/p, url
    source_url = models.TextField(blank=True, default='')
    kind = models.CharField(max_length=64, db_index=True)               # vehicle_photos, chat_images, ...
    visibility = models.CharField(max_length=10, default=PUBLIC)
    owner_uid = models.CharField(max_length=128, blank=True, default='', db_index=True)
    context = models.JSONField(default=dict)                            # vehicleId, chatId, previous copies...
    refs = models.JSONField(default=list)                               # Firestore paths that link to it
    expected_bytes = models.BigIntegerField(null=True)                  # size reported by the source
    source_md5 = models.CharField(max_length=32, blank=True, default='')  # hex, when the source gives one
    content_type = models.CharField(max_length=100, blank=True, default='')
    size_bytes = models.BigIntegerField(null=True)
    sha256 = models.CharField(max_length=64, blank=True, default='')
    storage_path = models.CharField(max_length=600, blank=True, default='')
    status = models.CharField(max_length=10, default=PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    listed_at = models.DateTimeField(null=True)            # last seen at the source
    source_missing_at = models.DateTimeField(null=True)    # gone from the source (our copy is kept)
    copied_at = models.DateTimeField(null=True)
    verified_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'files_stored_file'
        indexes = [models.Index(fields=['source', 'status'], name='stored_file_source_status')]

    def __str__(self):
        return f'{self.source}:{self.kind}:{self.id}'
