"""Search helpers for the Sales pages: generated QRs and admin users (both live in Firestore).

Every function returns ``(results, error)``. When Firestore cannot be reached the
error is set and the pages fall back to typing the value by hand.
"""
from __future__ import annotations

import logging

from django.core.cache import cache

from .models import SoldTag

logger = logging.getLogger(__name__)
MULTIPURPOSE_PURPOSE = 'multipurpose_call_bridge'
ADMINS_CACHE_KEY = 'sales:admin-users'


def _db():
    from api.firebase import firestore_db
    return firestore_db()


def search_qrs(q: str, style: str = '', limit: int = 15):
    """Generated QRs whose ID starts with ``q`` (newest unassigned ones when ``q`` is empty)."""
    from google.cloud.firestore_v1 import FieldFilter
    q = (q or '').strip()[:64]
    try:
        col = _db().collection('qrcodes')
        if q:
            query = (col.where(filter=FieldFilter('__name__', '>=', col.document(q)))
                        .where(filter=FieldFilter('__name__', '<=', col.document(q + '\uf8ff'))))
        else:
            query = col.where(filter=FieldFilter('isAssigned', '==', False))
        docs = list(query.limit(80).stream())
    except Exception:
        logger.exception('sales qr lookup failed')
        return [], 'Could not load generated QRs. Type the ID instead.'

    rows = []
    for d in docs:
        data = d.to_dict() or {}
        if data.get('purpose') == MULTIPURPOSE_PURPOSE:
            continue
        theme = 'dark' if data.get('stickerTheme') == 'dark' else 'light'
        if style in ('dark', 'light') and theme != style:
            continue
        rows.append({'id': d.id, 'style': theme, 'assigned': bool(data.get('isAssigned'))})
    sold = set(SoldTag.objects.filter(qr_id__in=[r['id'] for r in rows]).values_list('qr_id', flat=True))
    rows = [r for r in rows if r['id'] not in sold]
    rows.sort(key=lambda r: (r['assigned'], r['id']))
    return rows[:limit], ''


def admin_users():
    """All admin accounts (Firestore users with roleId 1), cached for five minutes."""
    cached = cache.get(ADMINS_CACHE_KEY)
    if cached is not None:
        return cached, ''
    from google.cloud.firestore_v1 import FieldFilter
    try:
        docs = _db().collection('users').where(filter=FieldFilter('roleId', '==', 1)).stream()
        people = []
        for d in docs:
            data = d.to_dict() or {}
            email = str(data.get('emailAddress') or '').strip()
            if email:
                people.append({'name': str(data.get('fullName') or '').strip(), 'email': email})
    except Exception:
        logger.exception('sales admin lookup failed')
        return [], 'Could not load admin users. Type a name instead.'
    people.sort(key=lambda p: (p['name'] or p['email']).lower())
    cache.set(ADMINS_CACHE_KEY, people, 300)
    return people, ''


def search_admins(q: str, limit: int = 15):
    people, err = admin_users()
    q = (q or '').strip().lower()
    hits = [p for p in people if not q or q in p['name'].lower() or q in p['email'].lower()]
    return hits[:limit], err
