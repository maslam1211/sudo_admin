"""CivicSense reporting on the website.

Same rules as the app: every write goes through the code the app's API uses
(api.routers.otp helpers, accounts.service.accept_civic_terms,
files.uploads.save_upload, civic.service.create_report / withdraw_report /
reporter_evidence). The only difference is how the caller is known: the app
sends a Firebase ID token, the website keeps the uid in the Django session
after a phone OTP sign-in.

    GET  /civic-sense/report/                         report page (sign-in step when signed out)
    GET  /civic-sense/my-reports/                     the signed-in reporter's reports
    POST /civic-sense/web/otp/send     {phone}
    POST /civic-sense/web/otp/resend   {phone}
    POST /civic-sense/web/otp/verify   {phone, otp}   -> {signedIn, termsAccepted}
    POST /civic-sense/web/sign-out
    POST /civic-sense/web/terms                        accept the current CivicSense terms
    POST /civic-sense/web/photos       multipart: file, requestId -> {id}
    POST /civic-sense/web/reports      same body as POST /api/v1/civic/reports
    POST /civic-sense/web/reports/<doc_id>/withdraw
    GET  /civic-sense/web/reports/<doc_id>/photos/<index>   the reporter's own photo
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from api.errors import ApiError

logger = logging.getLogger(__name__)

SESSION_UID = 'civic_web_uid'
SESSION_PHONE = 'civic_web_phone'  # last 4 digits only, for "Signed in as ••••1234"
MY_REPORTS_LIMIT = 50
PHOTO_MAX_BYTES = 10 * 1024 * 1024  # same as files.uploads.MAX_UPLOAD_BYTES


# ─── helpers ────────────────────────────────────────────────────────────────

def _db():
    from api import firebase

    return firebase.firestore_db()


def _uid(request) -> str:
    return str(request.session.get(SESSION_UID) or '')


def _error(exc: ApiError) -> JsonResponse:
    return JsonResponse({'ok': False, 'code': exc.code, 'message': exc.message}, status=exc.status)


def _json_body(request) -> dict:
    try:
        data = json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        raise ApiError('invalid-argument', 'Invalid request.')
    if not isinstance(data, dict):
        raise ApiError('invalid-argument', 'Invalid request.')
    return data


def _signed_in(view):
    """JSON endpoints: 401 when the session has no reporter."""

    def wrapper(request, *args, **kwargs):
        if not _uid(request):
            return JsonResponse({'ok': False, 'code': 'unauthenticated',
                                 'message': 'Please sign in again.'}, status=401)
        return view(request, *args, **kwargs)

    wrapper.__name__ = view.__name__
    return wrapper


def _api(view):
    """Turn ApiError into a JSON error; log anything else as a 500."""

    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except ApiError as exc:
            return _error(exc)
        except Exception:
            logger.exception('civic web: %s failed', view.__name__)
            return JsonResponse({'ok': False, 'code': 'internal',
                                 'message': 'Something went wrong. Please try again.'}, status=500)

    wrapper.__name__ = view.__name__
    return wrapper


def _terms_accepted(db, uid: str) -> bool:
    from civic.service import TERMS_VERSION

    snap = db.collection('users').document(uid).get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    return str(data.get('civicTermsAcceptedVersion') or '') == TERMS_VERSION


def _as_dt(value):
    from admin_app.civic_admin import _as_datetime

    return _as_datetime(value)


# ─── pages ──────────────────────────────────────────────────────────────────

def _page_context(request) -> dict:
    from civic.service import LIMITS, TERMS_VERSION
    from landing.views import CIVIC_ISSUE_TYPES

    uid = _uid(request)
    terms_ok = False
    if uid:
        try:
            terms_ok = _terms_accepted(_db(), uid)
        except Exception:
            logger.warning('civic web: terms read failed', exc_info=True)
    return {
        'signed_in': bool(uid),
        'phone_last4': request.session.get(SESSION_PHONE) or '',
        'terms_accepted': terms_ok,
        'terms_version': TERMS_VERSION,
        'issue_types': CIVIC_ISSUE_TYPES,
        'max_photos': LIMITS['max_evidence'],
        'max_description': LIMITS['max_description'],
        'max_address': LIMITS['max_address'],
        'max_landmark': LIMITS['max_landmark'],
        'reports_per_day': LIMITS['reports_per_day'],
    }


@ensure_csrf_cookie
@require_GET
def report_page(request):
    response = render(request, 'civic_report.html', _page_context(request))
    response['Cache-Control'] = 'private, no-store'
    return response


@ensure_csrf_cookie
@require_GET
def my_reports_page(request):
    uid = _uid(request)
    if not uid:
        return redirect(f"{reverse('civic_report')}?next=my-reports")
    ctx = _page_context(request)
    ctx['reports'] = []
    ctx['points'] = None
    ctx['load_failed'] = False
    try:
        db = _db()
        ctx['reports'] = _my_reports(db, uid)
        ctx['points'] = _my_points(db, uid)
    except Exception:
        logger.warning('civic web: my reports read failed', exc_info=True)
        ctx['load_failed'] = True
    response = render(request, 'civic_my_reports.html', ctx)
    response['Cache-Control'] = 'private, no-store'
    return response


def _my_reports(db, uid: str) -> list[dict]:
    from admin_app.civic_admin import CATEGORY_LABELS, STATUS_LABELS
    from civic.service import SUBMITTED

    try:
        from google.cloud.firestore_v1 import FieldFilter

        query = db.collection('civic_reports').where(filter=FieldFilter('reporterUid', '==', uid))
    except ImportError:  # pragma: no cover - older client
        query = db.collection('civic_reports').where('reporterUid', '==', uid)
    rows = []
    for snap in query.limit(200).stream():
        d = snap.to_dict() or {}
        created = _as_dt(d.get('createdAt'))
        status = d.get('status') or SUBMITTED
        timeline = []
        for step in d.get('timeline') or []:
            if isinstance(step, dict):
                timeline.append({
                    'label': STATUS_LABELS.get(step.get('status'), step.get('status') or ''),
                    'at': _as_dt(step.get('at')),
                    'note': step.get('note') or '',
                })
        rows.append({
            'doc_id': snap.id,
            'report_id': d.get('reportId') or '',
            'category_label': CATEGORY_LABELS.get(d.get('category'), d.get('category') or ''),
            'status': status,
            'status_label': STATUS_LABELS.get(status, status),
            'plate': d.get('vehicleNumberMasked') or '',
            'address': d.get('address') or '',
            'landmark': d.get('landmark') or '',
            'description': d.get('description') or '',
            'resolution_note': d.get('resolutionNote') or '',
            'created_at': created,
            'timeline': timeline,
            'photo_indexes': list(range(len(d.get('evidencePaths') or []))),
            'can_withdraw': status == SUBMITTED,
        })
    rows.sort(key=lambda r: r['created_at'] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return rows[:MY_REPORTS_LIMIT]


def _my_points(db, uid: str) -> dict | None:
    from admin_app.civic_admin import LEVEL_NAMES, level_for

    snap = db.collection('civic_points').document(uid).get()
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    try:
        total = int(d.get('total') or 0)
    except (TypeError, ValueError):
        total = 0
    level_key = d.get('level') or level_for(total)[0]
    return {'total': total, 'level_name': LEVEL_NAMES.get(level_key, level_key)}


# ─── sign-in (phone OTP) ────────────────────────────────────────────────────

@require_POST
@_api
def otp_send(request):
    from api.routers import otp

    phone = otp._e164(_json_body(request).get('phone'))
    otp._limit_send(request, phone)
    otp._send(phone)
    return JsonResponse({'ok': True, 'sent': True})


@require_POST
@_api
def otp_resend(request):
    from api.routers import otp

    phone = otp._e164(_json_body(request).get('phone'))
    otp._limit_send(request, phone)
    otp._resend(phone)
    return JsonResponse({'ok': True, 'sent': True})


@require_POST
@_api
def otp_verify(request):
    from accounts import service as accounts_service
    from api import ratelimit
    from api.routers import otp

    body = _json_body(request)
    phone = otp._e164(body.get('phone'))
    code = otp._otp_code(body.get('otp'))
    ratelimit.hit(f'otp-verify:phone:{phone}', limit=otp.VERIFY_PER_PHONE_15MIN, window_seconds=15 * 60,
                  message='Too many wrong codes. Request a new code in 15 minutes.')
    otp._verify_with_msg91(phone, code)
    uid = otp.resolve_uid_for_phone(phone)
    db = _db()
    accounts_service.record_verified_phone(db, uid, phone)

    request.session.cycle_key()  # new session id at sign-in (no fixation)
    request.session[SESSION_UID] = uid
    request.session[SESSION_PHONE] = phone[-4:]
    return JsonResponse({'ok': True, 'signedIn': True, 'termsAccepted': _terms_accepted(db, uid),
                         'phoneLast4': phone[-4:]})


@require_POST
def sign_out(request):
    # Only our keys: an admin signed in on the same browser stays signed in.
    request.session.pop(SESSION_UID, None)
    request.session.pop(SESSION_PHONE, None)
    return JsonResponse({'ok': True})


# ─── reporting ──────────────────────────────────────────────────────────────

@require_POST
@_signed_in
@_api
def accept_terms(request):
    from accounts import service as accounts_service
    from civic.service import TERMS_VERSION

    accounts_service.accept_civic_terms(_db(), _uid(request), TERMS_VERSION)
    return JsonResponse({'ok': True, 'termsAccepted': True})


@require_POST
@_signed_in
@_api
def upload_photo(request):
    from files.uploads import save_upload

    upload = request.FILES.get('file')
    if upload is None:
        raise ApiError('invalid-argument', 'Choose a photo.')
    if upload.size > PHOTO_MAX_BYTES:
        raise ApiError('invalid-argument', 'This file is too large. The limit is 10 MB.')
    request_id = str(request.POST.get('requestId') or '').strip()[:64]
    if not request_id:
        raise ApiError('invalid-argument', 'Invalid request. Please try again.')
    saved = save_upload(_uid(request), 'civic_evidence', upload.read(), {'requestId': request_id})
    return JsonResponse({'ok': True, 'id': saved['id']}, status=201)


@require_POST
@_signed_in
@_api
def create_report(request):
    from civic import service

    result = service.create_report(_db(), _uid(request), _json_body(request))
    return JsonResponse({'ok': True, **result}, status=201)


@require_POST
@_signed_in
@_api
def withdraw_report(request, doc_id):
    from civic import service

    service.withdraw_report(_db(), _uid(request), doc_id)
    return JsonResponse({'ok': True})


@require_GET
@_signed_in
@_api
def report_photo(request, doc_id, index):
    from civic import service

    data, content_type = service.reporter_evidence(_db(), _uid(request), doc_id, int(index))
    response = HttpResponse(data, content_type=content_type)
    response['Cache-Control'] = 'private, max-age=300'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
