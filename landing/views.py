from functools import lru_cache

from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie

DEFAULT_LANDING_BANNER_AD = {
    'link': 'https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB',
    'message': 'Activate your SudoTag and get 1 year free fleet access',
}

PLAY_STORE_URL = 'https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB'
APP_STORE_URL = 'https://apps.apple.com/in/app/sudotag/id6761091033'


def _landing_banner_ads(request):
    default = {
        **DEFAULT_LANDING_BANNER_AD,
        'image_url': request.build_absolute_uri(reverse('landing_fleet_promo_png')),
    }
    try:
        from admin_app.views import get_active_banner_ads_for_landing
        return [default, *get_active_banner_ads_for_landing()]
    except Exception:
        return [default]


SPLASH_QR_URL = 'https://sudotag.com/'


@lru_cache(maxsize=4)
def _qr_matrix(payload: str):
    """Real QR module grid (high error correction so the centre logo is safe).

    Returns {'n': size, 'bits': '0101…'} row by row, or None if qrcode fails.
    """
    try:
        import qrcode
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, border=0)
        qr.add_data(payload)
        qr.make(fit=True)
        rows = qr.get_matrix()
        return {'n': len(rows), 'bits': ''.join('1' if c else '0' for row in rows for c in row)}
    except Exception:
        return None


def _qr_data_uri(payload: str) -> str:
    from admin_app.referral_service import qr_png_data_uri
    try:
        return qr_png_data_uri(payload)
    except Exception:
        return ''


@ensure_csrf_cookie
def index(request):
    approved_feedbacks = []
    try:
        from admin_app.feedback_service import list_approved_feedbacks
        approved_feedbacks = list_approved_feedbacks(limit=40)
        for item in approved_feedbacks:
            item.pop('_created_raw', None)
    except Exception:
        approved_feedbacks = []

    tag_price = tag_shipping = tag_mrp = tag_off = None
    lifetime_offer = False
    try:
        from admin_app.checkout_views import _checkout_pricing
        product, tag_shipping, _settings = _checkout_pricing()
        tag_price = product.get('price')
        tag_mrp = product.get('mrp')
        tag_off = product.get('off_percent')
        lifetime_offer = _settings.get('lifetimeOffer', False) and _settings.get('buyingOpen', True)
    except Exception:
        tag_price = tag_shipping = None

    response = render(request, 'index.html', {
        'tag_price': tag_price,
        'tag_shipping': tag_shipping,
        'tag_mrp': tag_mrp,
        'tag_off': tag_off,
        'lifetime_offer': lifetime_offer,
        'banner_ads': _landing_banner_ads(request),
        'public_lookup_url': reverse('public_lookup_vehicle'),
        'approved_feedbacks': approved_feedbacks,
        'submit_feedback_url': reverse('submit_feedback'),
        'approved_feedbacks_api_url': reverse('approved_feedbacks_api'),
        'splash_qr': _qr_matrix(SPLASH_QR_URL),
    })
    # sudotag.com/?ref=SUDO1001 — remember the partner for the website checkout.
    from admin_app.partner_service import remember_ref
    return remember_ref(request, response)


def terms(request):
    return render(request, 'terms.html')

def privacy(request):
    return render(request, 'privacy.html')

def how_it_works(request):
    # Demo QR for the mobile scan mock — opens the public site when scanned.
    demo_url = request.build_absolute_uri('/')
    return render(request, 'how_it_works.html', {
        'scan_demo_qr_uri': _qr_data_uri(demo_url),
        'scan_demo_qr_url': demo_url,
    })


def referral_invite(request, code):
    """
    Public deep-link landing for https://sudotag.com/r/{CODE}.

    Does not apply the referral — that happens in the mobile app via
    applyReferralCode. This page only resolves the code for display and
    points the visitor to the App / Play Store.
    """
    from admin_app.referral_service import lookup_referral_code, normalize_referral_code

    normalized = normalize_referral_code(code)
    code_info = None
    try:
        code_info = lookup_referral_code(normalized) if normalized else None
    except Exception:
        code_info = None

    is_valid = bool(code_info and code_info.get('isActive') is not False)
    return render(request, 'referral_invite.html', {
        'code': normalized,
        'code_info': code_info,
        'is_valid': is_valid,
        'play_store_url': PLAY_STORE_URL,
        'app_store_url': APP_STORE_URL,
        'referrer_name': (code_info or {}).get('userName') or '',
    })


def _tag_pricing():
    """Tag price + shipping for the designer section (None when unavailable)."""
    try:
        from admin_app.checkout_views import _checkout_pricing
        product, tag_shipping, _settings = _checkout_pricing()
        return product.get('price'), tag_shipping
    except Exception:
        return None, None


def features(request):
    tag_price, tag_shipping = _tag_pricing()
    return render(request, 'features.html', {'tag_price': tag_price, 'tag_shipping': tag_shipping})


def fleet(request):
    return render(request, 'fleet.html')


def help_page(request):
    return render(request, 'help.html')


# ─── CivicSense (public page) ───────────────────────────────────────────────

CIVIC_PUBLIC_CACHE_KEY = 'landing_civic_public_v1'
CIVIC_PUBLIC_CACHE_SECONDS = 300
CIVIC_LEADERBOARD_SIZE = 10
CIVIC_CAMPAIGN_LIMIT = 6
# Below this, the counters read as "1 report, 0 resolved" and undersell the feature.
CIVIC_STATS_MIN_REPORTS = 25

# Same keys as civic.service.CATEGORIES; icons are bootstrap-icons names.
CIVIC_ISSUE_TYPES = (
    ('wrong_parking', 'Wrong parking', 'Parked where it blocks other people.', 'p-circle'),
    ('road_obstruction', 'Blocking the road', 'Stopped in a way that holds up traffic.', 'sign-stop'),
    ('footpath_blocking', 'Blocking a footpath', 'Parked on the walkway, pushing people into the road.', 'person-walking'),
    ('emergency_access', 'Blocking emergency access', 'In the way of an ambulance, fire exit or hospital gate.', 'hospital'),
    ('driveway_blocking', 'Blocking a driveway or gate', 'Parked across someone’s gate or garage.', 'door-closed'),
    ('abandoned_vehicle', 'Left unattended', 'Looks abandoned and has not moved for a long time.', 'hourglass-split'),
    ('other', 'Something else', 'Any other problem a vehicle is causing in public.', 'three-dots'),
)


def _civic_public_data():
    """Live campaigns, impact counters and this month's leaderboard.

    Everything here is already public by design: campaigns are published by
    admins, counters are the "public impact" stats, and leaderboard rows carry
    a name only when the member chose to be shown. Cached; any read that fails
    leaves its part empty so the page still renders.
    """
    from django.core.cache import cache

    cached = cache.get(CIVIC_PUBLIC_CACHE_KEY)
    if cached is not None:
        return cached

    from datetime import datetime, timezone
    import logging

    from admin_app import civic_admin as ca

    log = logging.getLogger(__name__)
    data = {'campaigns': [], 'stats': None, 'leaderboard': []}
    try:
        from admin_app.views import db
    except Exception:
        log.warning('civic public page: database unavailable')
        return data

    def https_only(url):
        url = str(url or '').strip()
        return url if url.lower().startswith('https://') else ''

    try:
        data['campaigns'] = [
            {
                'title': c['title'],
                'description': c['description'],
                'category_label': c['category_label'],
                'cover_url': https_only(c['cover_url']),
                'link_url': https_only(c['link_url']),
            }
            for c in ca.list_campaigns(db) if c['state'] == 'live' and c['title']
        ][:CIVIC_CAMPAIGN_LIMIT]
    except Exception:
        log.warning('civic public page: campaigns read failed', exc_info=True)
    try:
        stats = ca.get_stats(db)
        if stats.get('totalReports', 0) >= CIVIC_STATS_MIN_REPORTS:
            data['stats'] = {k: stats.get(k, 0) for k in
                             ('totalReports', 'resolvedReports', 'ownerAcknowledgements', 'activeReporters')}
    except Exception:
        log.warning('civic public page: stats read failed', exc_info=True)
    rows = ca.get_leaderboard(db, ca.month_key(datetime.now(timezone.utc)), limit=CIVIC_LEADERBOARD_SIZE)
    # Never pass the random leaderboard id to the page.
    data['leaderboard'] = [
        {'name': r['name'], 'month_points': r['month_points'], 'level_name': r['level_name']} for r in rows
    ]

    cache.set(CIVIC_PUBLIC_CACHE_KEY, data, CIVIC_PUBLIC_CACHE_SECONDS)
    return data


def civic_sense(request):
    from datetime import datetime, timezone

    from admin_app import civic_admin as ca

    data = _civic_public_data()
    return render(request, 'civic_sense.html', {
        **data,
        'issue_types': CIVIC_ISSUE_TYPES,
        'levels': [{'min': m, 'name': name} for m, _key, name in ca.LEVELS],
        'points': ca.POINTS,
        'month_label': datetime.now(timezone.utc).strftime('%B %Y'),
        'play_store_url': PLAY_STORE_URL,
        'app_store_url': APP_STORE_URL,
    })
