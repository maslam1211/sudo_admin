"""Notifications, chat and community in PostgreSQL (copied by social.sync).

    notifications/{id}                       -> Notification
    chats/{id}                               -> Chat
    community_posts/{id}                     -> CommunityPost
    community_profiles/{uid}                 -> CommunityProfile
    community_reports/{id}                   -> CommunityReport
    chats/{id}/messages/{id}, community_posts/{id}/comments|likes|saves|reports/...,
    any other subcollection                  -> SocialSubDocument

Every row keeps the full Firestore document; typed columns are for lookups.
Deleted documents are kept, marked deleted. The app keeps its live Firestore
listeners (chat, inbox badge, feed); the server becomes the writer.
"""

from django.db import models


class Copied(models.Model):
    id = models.CharField(max_length=200, primary_key=True)
    document = models.JSONField(default=dict)
    synced_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        abstract = True


class Notification(Copied):
    user_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    type = models.CharField(max_length=48, blank=True, default='')
    seen = models.BooleanField(default=False)
    created_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'social_notification'
        indexes = [models.Index(fields=['user_id', '-created_at'], name='notification_inbox_idx')]


class Chat(Copied):
    pair_key = models.CharField(max_length=300, blank=True, default='', db_index=True)
    last_updated = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'social_chat'


class CommunityPost(Copied):
    author_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    status = models.CharField(max_length=24, blank=True, default='', db_index=True)
    category = models.CharField(max_length=48, blank=True, default='')
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = 'social_community_post'


class CommunityProfile(Copied):
    class Meta:
        db_table = 'social_community_profile'


class CommunityReport(Copied):
    post_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    reporter_id = models.CharField(max_length=128, blank=True, default='')
    created_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'social_community_report'


class SocialSubDocument(models.Model):
    path = models.CharField(max_length=500, primary_key=True)
    collection = models.CharField(max_length=64, db_index=True)    # chats | community_posts | ...
    parent_id = models.CharField(max_length=200, db_index=True)    # chat id / post id
    kind = models.CharField(max_length=48, blank=True, default='', db_index=True)   # messages | comments | likes ...
    author_id = models.CharField(max_length=128, blank=True, default='', db_index=True)
    created_at = models.DateTimeField(null=True, db_index=True)
    document = models.JSONField(default=dict)
    synced_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'social_subdocument'
        indexes = [models.Index(fields=['parent_id', 'kind', 'created_at'], name='social_sub_thread_idx')]
