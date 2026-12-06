"""Usage from API requests (counted since tracking started): active users,
features, errors, speed and weekly retention."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta

import pytz
from django.db.models import Count, Max, Min, Sum

from .models import ActiveUserDay, ApiRouteHour, FeatureUserDay

IST = pytz.timezone('Asia/Kolkata')


def compute(days: int, today: date | None = None, signups: dict | None = None) -> dict:
    today = today or datetime.now(IST).date()
    first = ActiveUserDay.objects.aggregate(first=Min('day'))['first']
    first_route = ApiRouteHour.objects.aggregate(first=Min('hour'))['first']
    tracking_since = min([d for d in (first, first_route.astimezone(IST).date() if first_route else None) if d],
                         default=None)
    if tracking_since is None:
        return {'tracking': False}
    days = days or max(1, (today - tracking_since).days + 1)
    start = today - timedelta(days=days - 1)
    start_dt = IST.localize(datetime.combine(start, time.min))

    # Daily / weekly / monthly active users
    per_day = dict(ActiveUserDay.objects.filter(day__gte=start).values_list('day').annotate(n=Count('uid')))
    labels, dau = [], []
    d = start
    while d <= today:
        labels.append(d.strftime('%d %b'))
        dau.append(per_day.get(d, 0))
        d += timedelta(days=1)

    def distinct(since: date) -> int:
        return ActiveUserDay.objects.filter(day__gte=since, day__lte=today).values('uid').distinct().count()

    wau, mau = distinct(today - timedelta(days=6)), distinct(today - timedelta(days=29))
    in_range = distinct(start)

    # Features
    feature_users = dict(FeatureUserDay.objects.filter(day__gte=start).values_list('feature')
                         .annotate(n=Count('uid', distinct=True)))
    features = []
    for row in (ApiRouteHour.objects.filter(hour__gte=start_dt).values('feature')
                .annotate(req=Sum('requests'), c4=Sum('client_errors'), c5=Sum('server_errors'),
                          ms=Sum('total_ms'), worst=Max('max_ms')).order_by('-req')):
        req = row['req'] or 0
        features.append({'label': row['feature'], 'requests': req, 'users': feature_users.get(row['feature'], 0),
                         'errors_pct': round((row['c5'] or 0) * 100 / req, 1) if req else 0,
                         'refused_pct': round((row['c4'] or 0) * 100 / req, 1) if req else 0,
                         'avg_ms': round((row['ms'] or 0) / req) if req else 0, 'max_ms': row['worst'] or 0})

    routes = list(ApiRouteHour.objects.filter(hour__gte=start_dt).values('method', 'route')
                  .annotate(req=Sum('requests'), c5=Sum('server_errors'), ms=Sum('total_ms'), worst=Max('max_ms')))
    for r in routes:
        r['avg_ms'] = round((r['ms'] or 0) / r['req']) if r['req'] else 0
    slowest = sorted((r for r in routes if r['req'] >= 3), key=lambda r: -r['avg_ms'])[:8]
    failing = sorted((r for r in routes if r['c5']), key=lambda r: -r['c5'])[:8]

    # Requests per hour of day (IST), for timing pushes and maintenance
    by_hour = [0] * 24
    for hour, n in ApiRouteHour.objects.filter(hour__gte=start_dt).values_list('hour').annotate(n=Sum('requests')):
        by_hour[hour.astimezone(IST).hour] += n

    total = sum(f['requests'] for f in features)
    return {
        'tracking': True, 'since': tracking_since, 'labels': labels, 'dau': dau,
        'today': per_day.get(today, 0), 'wau': wau, 'mau': mau, 'in_range': in_range,
        'stickiness': round(per_day.get(today, 0) * 100 / mau) if mau else 0,
        'requests': total, 'features': features, 'slowest': slowest, 'failing': failing,
        'by_hour': by_hour,
        # Only customers who joined after tracking began: earlier weeks have no activity data.
        'retention': retention({u: d for u, d in (signups or {}).items() if d and d >= tracking_since}, today),
    }


def retention(signups: dict, today: date, weeks: int = 8) -> list[dict]:
    """Weekly sign-up cohorts (from tracking start) and the share active in each later week."""
    if not signups:
        return []
    active = defaultdict(set)              # week start -> uids
    for day, uid in ActiveUserDay.objects.filter(day__gte=today - timedelta(weeks=weeks + 1)).values_list('day', 'uid'):
        active[day - timedelta(days=day.weekday())].add(uid)
    this_week = today - timedelta(days=today.weekday())
    cohorts = defaultdict(set)
    for uid, d in signups.items():
        if d and (this_week - d).days < weeks * 7:
            cohorts[d - timedelta(days=d.weekday())].add(uid)
    rows = []
    for week in sorted(cohorts):
        members = cohorts[week]
        cells, w = [], week
        while w <= this_week:
            share = round(len(members & active.get(w, set())) * 100 / len(members))
            cells.append({'pct': share, 'alpha': round(share / 100 * 0.6, 2)})
            w += timedelta(weeks=1)
        rows.append({'week': week.strftime('%d %b'), 'size': len(members), 'cells': cells})
    return rows
