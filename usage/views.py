"""Admin Usage page: how customers use every feature (history from the data + live API tracking)."""

from __future__ import annotations

import logging

from django.shortcuts import redirect, render

from admin_app import analytics
from admin_app.analytics_views import bars

from . import history, live

logger = logging.getLogger(__name__)


def usage_page(request):
    if not request.session.get('admin'):
        return redirect('admin_login')
    range_key, days = analytics.parse_range(request.GET.get('range'))
    error = None
    try:
        raw = history.load(fresh=request.GET.get('refresh') == '1')
    except Exception:
        logger.exception('usage page: loading history failed')
        raw, error = {}, 'Could not read the data copy. Showing empty numbers; try Refresh.'
    s = history.compute(raw, days)
    signups = {u['_path'].split('/')[-1]: history.first_day(u, 'createdAt')
               for u in (raw.get('rows') or {}).get('users', [])}
    try:
        t = live.compute(days, signups=signups)
    except Exception:
        logger.exception('usage page: live tracking failed')
        t = {'tracking': False}

    # Bar widths for the template.
    for key in ('types', 'status'):
        s['calls'][key] = bars(s['calls'][key])
    s['notifications']['types'] = bars(s['notifications']['types'])
    for key in ('issues', 'resolution'):
        s['scans'][key] = bars(s['scans'][key])
    for key in ('platforms', 'versions'):
        s['apps'][key] = bars(s['apps'][key])

    return render(request, 'usage.html', {
        's': s, 't': t, 'range_key': range_key, 'error': error,
        'ranges': [('7', '7D'), ('30', '30D'), ('90', '90D'), ('365', '1Y'), ('all', 'All')],
        'data_as_of': raw.get('data_as_of'), 'loaded_at': raw.get('loaded_at'),
    })
