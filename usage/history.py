"""Usage from the data itself (the PostgreSQL copy of every Firestore document).

Covers everything since day one, with no Firestore reads: scans, calls,
notifications, chats, lost mode, parking, documents, transfers, referrals,
partners, fleets, Civic Sense, community, app versions and stored files.
`load()` reads the needed collections (cached 5 minutes); `compute()` is pure.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import pytz
from django.core.cache import cache

IST = pytz.timezone('Asia/Kolkata')
CACHE_KEY = 'usage_history_v1'
CACHE_SECONDS = 300

COLLECTIONS = (
    'users', 'user-settings', 'vehicles', 'vehicle_scans', 'calls', 'notifications', 'chats', 'messages',
    'lostModeSightings', 'parking_spots', 'vehicleDocuments', 'vehicle_transfers', 'referralCodes', 'partners',
    'partnerCommissions', 'fleets', 'fleet_drivers', 'civic_reports', 'community_posts', 'community_profiles',
    'multipurpose_qrs', 'app_update_events', 'releases', 'admin_login_events', 'feedbacks', 'qrcodes',
)
ISSUE_NAMES = {'': 'Just scanned'}


# ─── loading ─────────────────────────────────────────────────────────────────
def load(fresh: bool = False) -> dict:
    if not fresh:
        hit = cache.get(CACHE_KEY)
        if hit:
            return hit
    from api.models import FirestoreDocument, MirrorRun

    rows = defaultdict(list)
    query = (FirestoreDocument.objects.filter(collection_id__in=COLLECTIONS, deleted_at=None)
             .exclude(data=None).values_list('collection_id', 'path', 'data'))
    for collection, path, data in query.iterator(chunk_size=1000):
        rows[collection].append(dict(data, _path=path))
    last = MirrorRun.objects.filter(status__in=('ok', 'partial')).order_by('-id').values_list(
        'finished_at', flat=True).first()
    result = {'rows': dict(rows), 'data_as_of': last, 'loaded_at': datetime.now(timezone.utc)}
    try:
        from files.models import StoredFile
        from django.db.models import Count, Sum

        result['files'] = list(StoredFile.objects.filter(status='copied').values('kind', 'visibility')
                               .annotate(n=Count('id'), bytes=Sum('size_bytes')).order_by('-bytes'))
    except Exception:
        result['files'] = []
    cache.set(CACHE_KEY, result, CACHE_SECONDS)
    return result


# ─── helpers ─────────────────────────────────────────────────────────────────
def when(value) -> datetime | None:
    """A stored timestamp (tagged, ISO text or epoch ms) as an aware datetime."""
    if isinstance(value, dict) and value.get('__type') == 'timestamp':
        value = value.get('value')
    try:
        if isinstance(value, (int, float)) and value > 0:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
        if isinstance(value, str) and value[:2] in ('19', '20'):
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None
    return value if isinstance(value, datetime) else None


def day_of(value) -> date | None:
    moment = when(value)
    return moment.astimezone(IST).date() if moment else None


def first_day(row: dict, *fields) -> date | None:
    for f in fields:
        d = day_of(row.get(f))
        if d:
            return d
    return None


def pct(part, whole) -> int:
    return round(part * 100 / whole) if whole else 0


def top(counter: Counter, n=8, other='Other') -> list[tuple[str, int]]:
    items = [(str(k) if k not in (None, '') else 'Not set', v) for k, v in counter.most_common()]
    if len(items) <= n:
        return items
    return items[:n - 1] + [(other, sum(v for _, v in items[n - 1:]))]


class Window:
    """The chosen range plus the same length before it, bucketed by day/week/month."""

    def __init__(self, days: int, today: date, earliest: date | None):
        self.today = today
        self.days = days or max(1, (today - (earliest or today)).days + 1)
        self.start = today - timedelta(days=self.days - 1)
        self.prev_start = self.start - timedelta(days=self.days)
        self.unit = 'day' if self.days <= 92 else 'week' if self.days <= 400 else 'month'
        self.buckets = self._buckets()

    def _key(self, d: date) -> date:
        if self.unit == 'day':
            return d
        if self.unit == 'week':
            return d - timedelta(days=d.weekday())
        return d.replace(day=1)

    def _buckets(self) -> list[date]:
        keys, d = [], self.start
        while d <= self.today:
            k = self._key(d)
            if not keys or keys[-1] != k:
                keys.append(k)
            d += timedelta(days=1)
        return keys

    def label(self, k: date) -> str:
        return k.strftime('%d %b') if self.unit != 'month' else k.strftime('%b %Y')

    def series(self, days: list[date]) -> list[int]:
        counts = Counter(self._key(d) for d in days if d and self.start <= d <= self.today)
        return [counts.get(k, 0) for k in self.buckets]

    def now_and_before(self, days: list[date]) -> tuple[int, int]:
        cur = sum(1 for d in days if d and self.start <= d <= self.today)
        prev = sum(1 for d in days if d and self.prev_start <= d < self.start)
        return cur, prev

    def inside(self, d: date | None) -> bool:
        return bool(d) and self.start <= d <= self.today


def delta(cur: int, prev: int) -> int | None:
    if not prev:
        return None
    return round((cur - prev) * 100 / prev)


# ─── compute ─────────────────────────────────────────────────────────────────
def compute(data: dict, days: int = 30, today: date | None = None) -> dict:
    rows = (data or {}).get('rows') or {}
    get = lambda name: rows.get(name) or []           # noqa: E731
    today = today or datetime.now(IST).date()

    users = [u for u in get('users') if not u.get('accountDeleted')]
    signup = {u['_path'].split('/')[-1]: first_day(u, 'createdAt') for u in users}
    earliest = min((d for d in signup.values() if d), default=None)
    w = Window(days, today, earliest)
    total_users = len(users) or 0

    scans = get('vehicle_scans')
    calls = get('calls')
    notes = get('notifications')
    messages = get('messages')
    sightings = get('lostModeSightings')
    parking = get('parking_spots')
    documents = get('vehicleDocuments')
    transfers = get('vehicle_transfers')

    scan_days = [first_day(s, 'scannedAt', 'createdAt') for s in scans]
    call_days = [first_day(c, 'timestamp', 'createdAt') for c in calls]
    note_days = [first_day(n, 'createdAt') for n in notes]
    msg_days = [first_day(m, 'timestamp') for m in messages]
    sight_days = [first_day(s, 'scannedAt', 'createdAt', 'scannedAtIso') for s in sightings]
    signup_days = list(signup.values())
    parking_days = [first_day(p, 'createdAt', 'timestamp', 'savedAt') for p in parking]
    doc_days = [first_day(d, 'uploadedAt') for d in documents]

    def kpi(label, icon, day_list, noun=None):
        cur, prev = w.now_and_before(day_list)
        return {'label': label, 'icon': icon, 'value': cur, 'delta': delta(cur, prev), 'spark': w.series(day_list),
                'noun': noun or label.lower()}

    # Active customers from last-seen (always available) - live tracking adds DAU history.
    seen = [day_of(u.get('lastSeen')) for u in users]
    active = {'day': sum(1 for d in seen if d and (today - d).days < 1),
              'week': sum(1 for d in seen if d and (today - d).days < 7),
              'month': sum(1 for d in seen if d and (today - d).days < 30), 'total': total_users}

    kpis = [
        kpi('QR scans', 'fa-qrcode', scan_days),
        kpi('Calls', 'fa-phone', call_days),
        kpi('Notifications', 'fa-bell', note_days),
        kpi('Chat messages', 'fa-comments', msg_days),
        kpi('Lost-mode sightings', 'fa-binoculars', sight_days),
        kpi('New customers', 'fa-user-plus', signup_days),
    ]
    activity = {
        'labels': [w.label(k) for k in w.buckets],
        'series': [{'label': k['label'], 'noun': k['noun'], 'data': k['spark']} for k in kpis]
        + [{'label': 'Parking saved', 'noun': 'parking spots saved', 'data': w.series(parking_days)},
           {'label': 'Documents', 'noun': 'documents uploaded', 'data': w.series(doc_days)}],
    }

    # Feature adoption: customers who used each feature at least once (all time).
    def users_of(items, *fields):
        found = set()
        for item in items:
            for f in fields:
                v = item.get(f)
                if isinstance(v, list):
                    found.update(str(x) for x in v if x)
                elif v:
                    found.add(str(v))
        return found

    def users_in_range(items, day_fields, *fields):
        return users_of([i for i in items if w.inside(first_day(i, *day_fields))], *fields)

    vehicles = get('vehicles')
    adoption_rows = [
        ('Added a vehicle', users_of(vehicles, 'ownerId'), users_in_range(vehicles, ('createdAt',), 'ownerId')),
        ('Scanned someone\'s QR', users_of(scans, 'scannerId'), users_in_range(scans, ('scannedAt',), 'scannerId')),
        ('Got a scan on their vehicle', users_of(scans, 'ownerId'), users_in_range(scans, ('scannedAt',), 'ownerId')),
        ('Made a call', users_of(calls, 'callerId'), users_in_range(calls, ('timestamp',), 'callerId')),
        ('Received a call', users_of(calls, 'receiverId'), users_in_range(calls, ('timestamp',), 'receiverId')),
        ('Chatted', users_of(messages, 'sender'), users_in_range(messages, ('timestamp',), 'sender')),
        ('Used lost mode', users_of(sightings, 'ownerId') | users_of([v for v in vehicles if v.get('isLostMode')],
                                                                    'ownerId'),
         users_in_range(sightings, ('scannedAt', 'createdAt'), 'ownerId')),
        ('Saved parking', users_of(parking, 'userId', 'ownerId'),
         users_in_range(parking, ('createdAt', 'timestamp'), 'userId', 'ownerId')),
        ('Uploaded a document', users_of(documents, 'userId'), users_in_range(documents, ('uploadedAt',), 'userId')),
        ('Transferred a vehicle', users_of(transfers, 'fromUserId', 'senderId', 'ownerId'),
         users_in_range(transfers, ('createdAt',), 'fromUserId', 'senderId', 'ownerId')),
        ('Runs a fleet', users_of(get('fleets'), 'ownerId'), users_in_range(get('fleets'), ('createdAt',), 'ownerId')),
        ('Joined the community', {r['_path'].split('/')[-1] for r in get('community_profiles')
                                  if r.get('isCommunityMember')}, set()),
        ('Posted in the community', users_of(get('community_posts'), 'authorId', 'userId'),
         users_in_range(get('community_posts'), ('createdAt',), 'authorId', 'userId')),
        ('Reported in Civic Sense', users_of(get('civic_reports'), 'reporterUid'),
         users_in_range(get('civic_reports'), ('createdAt',), 'reporterUid')),
        ('Is a partner', users_of(get('partners'), 'uid', 'userId'), set()),
        ('Has a Smart Tag', users_of([q for q in get('multipurpose_qrs') if q.get('isAssigned')], 'userID', 'ownerId',
                                     'userId'), set()),
    ]
    adoption = sorted(({'label': label, 'users': len(all_time), 'pct': pct(len(all_time), total_users),
                        'in_range': len(recent)} for label, all_time, recent in adoption_rows),
                      key=lambda r: -r['users'])

    # Calls
    answered = sum(1 for c in calls if str(c.get('callStatus') or '').lower() in ('answered', 'completed', 'connected'))
    durations = [float(c.get('duration') or 0) for c in calls if isinstance(c.get('duration'), (int, float))]
    calls_block = {
        'total': len(calls), 'answered_pct': pct(answered, len(calls)),
        'minutes': round(sum(durations) / 60), 'avg_seconds': round(sum(durations) / len(durations)) if durations else 0,
        'types': top(Counter(c.get('callType') or c.get('callLane') for c in calls)),
        'status': top(Counter(c.get('callStatus') for c in calls)),
    }

    # Notifications
    seen_n = sum(1 for n in notes if n.get('seen') is True)
    notes_block = {'total': len(notes), 'seen_pct': pct(seen_n, len(notes)),
                   'types': top(Counter(n.get('type') for n in notes), n=10)}

    # Scans
    acked = sum(1 for s in scans if s.get('ownerAcknowledged') is True)
    scans_block = {'total': len(scans), 'ack_pct': pct(acked, len(scans)),
                   'issues': top(Counter(s.get('reportedIssue') or 'Just scanned' for s in scans)),
                   'resolution': top(Counter(s.get('resolutionStatus') for s in scans)),
                   'vehicles': len({s.get('vehicleId') for s in scans if s.get('vehicleId')})}

    # Contact settings chosen by owners
    settings_rows = get('user-settings')
    setting_names = [('enableCall', 'Calls allowed'), ('enableChat', 'Chat allowed'), ('enableSms', 'SMS allowed'),
                     ('enablePushNotification', 'Push on'), ('showMobileNumber', 'Shows phone number'),
                     ('showProfilePicture', 'Shows photo'), ('showVehicleImage', 'Shows vehicle photo')]
    settings_block = [{'label': name, 'value': sum(1 for s in settings_rows if s.get(field) is True),
                       'pct': pct(sum(1 for s in settings_rows if s.get(field) is True), len(settings_rows))}
                      for field, name in setting_names]

    # App versions and platforms
    releases = sorted(get('releases'), key=lambda r: when(r.get('publishedAt')) or datetime.min.replace(
        tzinfo=timezone.utc))
    latest_build = int((releases[-1].get('latestBuild') or 0)) if releases else 0
    builds = [int(u.get('appBuild') or 0) for u in users if str(u.get('appBuild') or '').isdigit()]
    apps_block = {
        'platforms': top(Counter((u.get('appPlatform') or '').lower() or None for u in users)),
        'versions': top(Counter(u.get('appVersion') for u in users if u.get('appVersion')), n=10),
        'latest_build': latest_build,
        'on_latest': sum(1 for b in builds if latest_build and b >= latest_build),
        'with_build': len(builds),
        'updates': len([e for e in get('app_update_events') if w.inside(first_day(e, 'createdAt'))]),
    }

    # Documents, transfers, parking, referrals, partners, fleets, civic, community
    soon = today + timedelta(days=30)
    expiring = [d for d in documents if (lambda e: e and today <= e <= soon)(day_of(d.get('expiryDate')))]
    expired = [d for d in documents if (lambda e: e and e < today)(day_of(d.get('expiryDate')))]
    referral_users = [u for u in users if isinstance(u.get('referralStats'), dict)]
    successful = sum(int((u.get('referralStats') or {}).get('successfulReferrals') or 0) for u in referral_users)
    other_block = [
        {'title': 'Vehicle documents', 'icon': 'fa-file-alt', 'rows': [
            ('Stored', len(documents)), ('Expiring in 30 days', len(expiring)), ('Expired', len(expired))]
            + [(f'Type: {k}', v) for k, v in top(Counter(d.get('documentType') for d in documents), n=5)]},
        {'title': 'Ownership transfers', 'icon': 'fa-exchange-alt', 'rows': [('Started', len(transfers))]
            + [(f'{k}', v) for k, v in top(Counter(t.get('status') for t in transfers), n=6)]},
        {'title': 'Parking', 'icon': 'fa-parking', 'rows': [
            ('Spots saved', len(parking)), ('In this range', sum(1 for d in parking_days if w.inside(d)))]},
        {'title': 'Referrals', 'icon': 'fa-gift', 'rows': [
            ('Referral codes', len(get('referralCodes'))), ('Successful referrals', successful)]},
        {'title': 'Partner Programme', 'icon': 'fa-handshake', 'rows': [
            ('Partners', len(get('partners'))), ('Commissions', len(get('partnerCommissions')))]},
        {'title': 'Fleet', 'icon': 'fa-truck', 'rows': [
            ('Fleets', len(get('fleets'))), ('Drivers', len(get('fleet_drivers')))]
            + [(f'Plan: {k}', v) for k, v in top(Counter(f.get('subscriptionStatus') for f in get('fleets')), n=4)]},
        {'title': 'Civic Sense', 'icon': 'fa-city', 'rows': [('Reports', len(get('civic_reports')))]
            + [(f'{k}', v) for k, v in top(Counter(r.get('status') for r in get('civic_reports')), n=5)]},
        {'title': 'Community', 'icon': 'fa-users', 'rows': [
            ('Members', sum(1 for p in get('community_profiles') if p.get('isCommunityMember'))),
            ('Posts', len(get('community_posts')))]},
        {'title': 'QR stickers', 'icon': 'fa-qrcode', 'rows': [
            ('Printed', len(get('qrcodes'))), ('In use', sum(1 for q in get('qrcodes') if q.get('isAssigned'))),
            ('Smart Tags in use', sum(1 for q in get('multipurpose_qrs') if q.get('isAssigned')))]},
        {'title': 'Feedback', 'icon': 'fa-star', 'rows': [
            ('Reviews', len(get('feedbacks'))),
            ('Average rating', round(sum(float(f.get('rating') or 0) for f in get('feedbacks'))
                                     / len(get('feedbacks')), 1) if get('feedbacks') else 0)]},
    ]

    logins = [e for e in get('admin_login_events') if w.inside(first_day(e, 'at'))]
    security = {'ok': sum(1 for e in logins if e.get('ok') is True),
                'failed': sum(1 for e in logins if e.get('ok') is False)}

    files = (data or {}).get('files') or []
    storage = {'kinds': [{'label': f['kind'], 'value': f['n'], 'mb': round((f['bytes'] or 0) / 1e6, 1),
                          'visibility': f['visibility']} for f in files],
               'total_mb': round(sum((f['bytes'] or 0) for f in files) / 1e6, 1),
               'total_files': sum(f['n'] for f in files)}

    return {
        'range_days': w.days, 'unit': w.unit, 'kpis': kpis, 'activity': activity, 'active': active,
        'adoption': adoption, 'calls': calls_block, 'notifications': notes_block, 'scans': scans_block,
        'settings': settings_block, 'apps': apps_block, 'other': other_block, 'security': security,
        'storage': storage, 'total_users': total_users,
    }
