"""Counts each /api/v1 request into the usage tables. Never fails a request."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import pytz
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Greatest

from . import features
from .models import ActiveUserDay, ApiRouteHour, FeatureUserDay

logger = logging.getLogger(__name__)
IST = pytz.timezone('Asia/Kolkata')


def _upsert(model, keys: dict, create: dict, update: dict) -> None:
    if model.objects.filter(**keys).update(**update):
        return
    try:
        with transaction.atomic():
            model.objects.create(**keys, **create)
    except IntegrityError:                       # created by a parallel request
        model.objects.filter(**keys).update(**update)


def record(*, method: str, route: str, status: int, ms: int, uid: str = '', now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    feature = features.feature_for(route)
    hour = now.replace(minute=0, second=0, microsecond=0)
    client_error, server_error = int(400 <= status < 500), int(status >= 500)
    _upsert(ApiRouteHour, {'hour': hour, 'method': method, 'route': route},
            {'feature': feature, 'requests': 1, 'client_errors': client_error, 'server_errors': server_error,
             'total_ms': ms, 'max_ms': ms},
            {'requests': F('requests') + 1, 'client_errors': F('client_errors') + client_error,
             'server_errors': F('server_errors') + server_error, 'total_ms': F('total_ms') + ms,
             'max_ms': Greatest(F('max_ms'), ms)})
    if not uid:
        return
    day = now.astimezone(IST).date()
    _upsert(ActiveUserDay, {'day': day, 'uid': uid}, {'requests': 1, 'first_at': now, 'last_at': now},
            {'requests': F('requests') + 1, 'last_at': now})
    _upsert(FeatureUserDay, {'day': day, 'feature': feature, 'uid': uid}, {'requests': 1},
            {'requests': F('requests') + 1})


class UsageMiddleware:
    """After RequestIdMiddleware. Records path template, status and time only."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        started = time.monotonic()
        response = self.get_response(request)
        path = request.path
        if path.startswith('/api/v1/'):
            try:
                match = getattr(request, 'resolver_match', None)
                route = features.route_of(path, getattr(match, 'route', None))
                if not features.SKIPPED.match(route):
                    auth = getattr(request, 'auth', None)
                    uid = str(getattr(auth, 'uid', '') or '') if auth is not None else ''
                    record(method=request.method, route=route, status=response.status_code,
                           ms=int((time.monotonic() - started) * 1000), uid=uid)
            except Exception:
                logger.exception('usage: could not record %s', path)
        return response


def prune(days: int = 400, now: datetime | None = None) -> dict:
    from datetime import timedelta

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    return {
        'routes': ApiRouteHour.objects.filter(hour__lt=cutoff).delete()[0],
        'active': ActiveUserDay.objects.filter(day__lt=cutoff.date()).delete()[0],
        'features': FeatureUserDay.objects.filter(day__lt=cutoff.date()).delete()[0],
    }
