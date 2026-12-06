"""Usage counted from API requests (no bodies, tokens or phone numbers are kept).

    ApiRouteHour     requests, errors and time per endpoint per hour
    ActiveUserDay    one row per signed-in user per day they used the API
    FeatureUserDay   one row per user per feature per day (feature adoption)

Kept 400 days (pruned by the worker).
"""

from django.db import models


class ApiRouteHour(models.Model):
    hour = models.DateTimeField()
    method = models.CharField(max_length=8)
    route = models.CharField(max_length=200)                # template, e.g. vehicles/<vehicle_id>/scans
    feature = models.CharField(max_length=40, db_index=True)
    requests = models.PositiveIntegerField(default=0)
    client_errors = models.PositiveIntegerField(default=0)  # 4xx
    server_errors = models.PositiveIntegerField(default=0)  # 5xx
    total_ms = models.BigIntegerField(default=0)
    max_ms = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'usage_api_route_hour'
        constraints = [models.UniqueConstraint(fields=['hour', 'method', 'route'], name='usage_route_hour_uniq')]
        indexes = [models.Index(fields=['hour'], name='usage_route_hour_idx')]


class ActiveUserDay(models.Model):
    day = models.DateField()
    uid = models.CharField(max_length=128)
    requests = models.PositiveIntegerField(default=0)
    first_at = models.DateTimeField()
    last_at = models.DateTimeField()

    class Meta:
        db_table = 'usage_active_user_day'
        constraints = [models.UniqueConstraint(fields=['day', 'uid'], name='usage_active_day_uniq')]
        indexes = [models.Index(fields=['day'], name='usage_active_day_idx')]


class FeatureUserDay(models.Model):
    day = models.DateField()
    feature = models.CharField(max_length=40)
    uid = models.CharField(max_length=128)
    requests = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'usage_feature_user_day'
        constraints = [models.UniqueConstraint(fields=['day', 'feature', 'uid'], name='usage_feature_day_uniq')]
        indexes = [models.Index(fields=['day', 'feature'], name='usage_feature_day_idx')]
