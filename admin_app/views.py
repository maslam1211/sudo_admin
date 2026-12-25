import base64
import datetime
import uuid, os
import json
import math
import re
import requests
import smtplib
import hmac
import logging

from django.shortcuts import render, redirect
from django.http import HttpResponse
from django.contrib import messages
import firebase_admin
from firebase_admin import credentials, firestore, messaging, auth
from google.cloud.firestore_v1 import FieldFilter
import qrcode
from io import BytesIO
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_protect, csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django.contrib.sessions.backends.base import SessionBase
from django.urls import reverse
from django.conf import settings
from django.core.cache import cache
from django.template.loader import render_to_string
from django.core.mail import send_mail
from dotenv import load_dotenv
# from google.cloud import firestore

from call_routing.constants import CALL_ROUTING_EXPECTED_DID

from .scanner_notify_session_controls import (
    NOTIFY_IDLE_TIMEOUT_SEC,
    NOTIFY_SESSION_TTL_SEC,
    clear_notify_session_for_rescan,
    get_notify_session_until,
    is_notify_session_active,
    is_notify_sheet_done,
    record_notify_messaging_success,
    should_show_notify_terminal_on_load,
)
from .owner_live_status import (
    live_status_json_payload,
    live_status_service_lines,
    parse_owner_live_status,
)
from .vehicle_lost_mode import (
    attempt_lost_mode_auto_push,
    build_sighting_push_body,
    format_scanned_at_ist,
    parse_vehicle_lost_mode,
)
from .msg91_vehicle_sms import send_vehicle_issue_sms
from .ad_image_rules import rules_for_browser, validate_ad_image
from . import qr_designs
from . import dark_sticker
from .family_assignment import (
    effective_contact_display_name,
    effective_contact_number,
    has_active_family_assignment,
    vehicle_owner_contact_number,
)
from .scanner_contact_prefs import (
    merge_user_scanner_subdocuments,
    merge_vehicle_scanner_subdocuments,
    scanner_effective_channels_now,
    scanner_flags_from_user_doc,
    scanner_pref_merged_dict,
    scanner_user_app_prefs_from_merged,
)
from .firestore_admin_added_user import (
    admin_added_user_update_payload,
    truthy_admin_added_user_from_json,
)
from .fcm_push import send_push_to_tokens
from .firebase_user_auth import create_or_update_firebase_user, generate_random_password
from . import activation_email_otp as email_otp
from .firebase_init import ensure_firebase_app
from .msg91_otp import (
    Msg91OtpError,
    clear_activate_phone_verified,
    clear_admin_login_otp_verified,
    clear_generate_qr_otp_verified,
    admin_login_otp_phone_e164,
    generate_qr_otp_phone_e164,
    is_activate_phone_verified,
    is_admin_login_otp_verified,
    is_generate_qr_otp_verified,
    mark_activate_phone_verified,
    mark_admin_login_otp_verified,
    mark_generate_qr_otp_verified,
    mask_phone_for_display,
    phone_to_msg91_e164,
    resend_otp,
    send_otp,
    verify_otp,
)

# Set up logger
logger = logging.getLogger(__name__)


def _secret_matches(provided, setting_name):
    """Constant-time compare against a settings secret; fails closed when it is unset."""
    expected = (getattr(settings, setting_name, '') or '').strip()
    provided = (provided or '').strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.encode('utf-8'), expected.encode('utf-8'))



# Load environment variables from .env file
load_dotenv()

# Ensure Firebase is initialized only once (project sudotag-faa80)
ensure_firebase_app()
    
# Document store: Firestore until the cutover, PostgreSQL after it
# (settings.DATA_STORE). Resolved on every use, never cached at import.
class _StoreHandle:
    def __getattr__(self, name):
        from api.firebase import firestore_db

        return getattr(firestore_db(), name)


db = _StoreHandle()


def _store_db():
    from api.firebase import firestore_db

    return firestore_db()


def _transactional(fn):
    from api.firebase import transactional

    return transactional(fn)

# Windshield sticker: 10 cm × 5 cm @ 300 DPI in car.png.
_STICKER_WIDTH_MM = 100
_STICKER_HEIGHT_MM = 50
_STICKER_PRINT_DPI = 300
# Gap between QR modules and orange L-brackets (0.1 cm each side).
_QR_ORANGE_PADDING_MM = 1.0


def _sticker_pixel_size():
    """Exact pixel size for 10 cm × 5 cm @ print DPI."""
    w = int(round(_STICKER_WIDTH_MM / 25.4 * _STICKER_PRINT_DPI))
    h = int(round(_STICKER_HEIGHT_MM / 25.4 * _STICKER_PRINT_DPI))
    return w, h


def _load_sticker_template(template_path):
    """Load car.png scaled to exactly 10 cm × 5 cm."""
    target_w, target_h = _sticker_pixel_size()
    img = PILImage.open(template_path).convert('RGB')
    if img.size != (target_w, target_h):
        img = img.resize((target_w, target_h), PILImage.Resampling.LANCZOS)
    return img


def _get_fasttag_qr_layout(template_img):
    """
    Detect the orange FastTag bracket area and return QR placement.
    Returns (qr_size, qr_x, qr_y) where qr_size=(w, h).

    Position and size come from the orange L-brackets on car.png. QR is as large as possible
    inside the white cavity with a fixed padding gap so it never touches the orange corners.
    """
    template_rgb = template_img.convert('RGB')
    template_width, template_height = template_rgb.size

    # New light poster (car.png, 1600 x 800 artwork): orange brackets span
    # x 968-1528, y 120-680, so the QR sits in a fixed square inside them.
    side = int(round(506 / 1600 * template_width))
    qr_x = int(round(995 / 1600 * template_width))
    qr_y = int(round(147 / 800 * template_height))
    return (side, side), qr_x, qr_y

    pixels = template_rgb.load()

    def is_orange_xy(x, y):
        if x < 0 or x >= template_width or y < 0 or y >= template_height:
            return False
        r, g, b = pixels[x, y]
        return (
            r > 160 and
            60 < g < 190 and
            b < 120 and
            r > g > b
        )

    x_counts = {}
    y_counts = {}

    # Detect orange corner lines (sample every pixel for accurate anchors).
    for y in range(template_height):
        for x in range(template_width):
            if is_orange_xy(x, y):
                x_counts[x] = x_counts.get(x, 0) + 1
                y_counts[y] = y_counts.get(y, 0) + 1

    # Require enough orange pixels along axes to be considered bracket anchors.
    x_threshold = max(4, int(template_height * 0.06))
    y_threshold = max(4, int(template_width * 0.03))
    x_candidates = [x for x, count in x_counts.items() if count >= x_threshold]
    y_candidates = [y for y, count in y_counts.items() if count >= y_threshold]

    if x_candidates and y_candidates:
        bracket_left = min(x_candidates)
        bracket_right = max(x_candidates)
        bracket_top = min(y_candidates)
        bracket_bottom = max(y_candidates)
    else:
        # Safe fallback if orange detection fails.
        bracket_left = int(template_width * 0.61)
        bracket_right = int(template_width * 0.98)
        bracket_top = int(template_height * 0.13)
        bracket_bottom = int(template_height * 0.87)

    cx = (bracket_left + bracket_right) // 2
    cy = (bracket_top + bracket_bottom) // 2

    # --- Inner white cavity (between L-bracket arms), not outer orange bbox ---
    inner_left = inner_right = inner_top = inner_bottom = None
    best_width = 0
    for y in range(
        bracket_top + 3,
        min(bracket_top + max(30, (bracket_bottom - bracket_top) // 5), bracket_bottom - 6),
        2,
    ):
        x = cx
        while x >= bracket_left and not is_orange_xy(x, y):
            x -= 1
        if x < bracket_left:
            continue
        inner_l = x + 1
        x = cx
        while x <= bracket_right and not is_orange_xy(x, y):
            x += 1
        if x > bracket_right:
            continue
        inner_r = x - 1
        if inner_r > inner_l:
            w = inner_r - inner_l + 1
            if w > best_width:
                best_width = w
                inner_left, inner_right = inner_l, inner_r

    if inner_left is None:
        inner_left = bracket_left + max(1, (bracket_right - bracket_left) // 12)
        inner_right = bracket_right - max(1, (bracket_right - bracket_left) // 12)

    inner_top = inner_bottom = None
    x_probe = min(inner_right - 10, inner_left + 20)
    y = cy
    while y >= bracket_top and not is_orange_xy(x_probe, y):
        y -= 1
    if y >= bracket_top:
        inner_top = y + 1
    y = cy
    while y <= bracket_bottom and not is_orange_xy(x_probe, y):
        y += 1
    if y <= bracket_bottom:
        inner_bottom = y - 1
    if inner_top is None or inner_bottom is None or inner_bottom <= inner_top:
        inner_top = bracket_top + max(1, (bracket_bottom - bracket_top) // 10)
        inner_bottom = bracket_bottom - max(1, (bracket_bottom - bracket_top) // 10)

    dpi = float(template_img.info.get('dpi', (_STICKER_PRINT_DPI, _STICKER_PRINT_DPI))[0])
    if dpi <= 0:
        dpi = float(_STICKER_PRINT_DPI)
    padding_px = max(1, int(round(_QR_ORANGE_PADDING_MM / 25.4 * dpi)))

    # Largest square that fits in the cavity with equal padding on all four sides.
    pad_left = inner_left + padding_px
    pad_right = inner_right - padding_px
    pad_top = inner_top + padding_px
    pad_bottom = inner_bottom - padding_px
    avail_w = max(1, pad_right - pad_left + 1)
    avail_h = max(1, pad_bottom - pad_top + 1)
    qr_edge_px = max(1, min(avail_w, avail_h))
    qr_size = (qr_edge_px, qr_edge_px)

    qr_x = pad_left + (avail_w - qr_edge_px) // 2
    qr_y = pad_top + (avail_h - qr_edge_px) // 2

    # Keep QR fully inside image bounds.
    qr_x = max(0, min(qr_x, template_width - qr_size[0]))
    qr_y = max(0, min(qr_y, template_height - qr_size[1]))

    return qr_size, qr_x, qr_y


def _trim_and_resize_qr_for_sticker(qr_img, qr_size):
    """
    Remove the qrcode library's outer quiet zone, then scale to qr_size.

    Resizing the full raster leaves a thick white band inside the orange bracket; the
    sticker artwork already provides margin, so the modules can use almost the full slot.
    """
    from PIL import Image as _PILImage

    im = qr_img.convert("RGB")
    px = im.load()
    w, h = im.size
    white = 253
    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for yy in range(h):
        for xx in range(w):
            r, g, b = px[xx, yy]
            if r < white or g < white or b < white:
                if xx < min_x:
                    min_x = xx
                if xx > max_x:
                    max_x = xx
                if yy < min_y:
                    min_y = yy
                if yy > max_y:
                    max_y = yy
    if max_x < min_x:
        cropped = im
    else:
        pad = 0
        min_x = max(0, min_x - pad)
        min_y = max(0, min_y - pad)
        max_x = min(w - 1, max_x + pad)
        max_y = min(h - 1, max_y + pad)
        cropped = im.crop((min_x, min_y, max_x + 1, max_y + 1))
    tw, th = qr_size
    out = cropped.resize((tw, th), _PILImage.Resampling.LANCZOS).convert("RGB")
    # Remove soft anti-aliased fringes that read as extra white margin around modules.
    g = out.convert("L")
    bw = g.point(lambda p: 255 if p > 200 else 0)
    return bw.convert("RGB")


def _multipurpose_template_path():
    return os.path.join(settings.BASE_DIR, 'admin_app', 'static', 'images', 'multipurpose_qr.png')


def _white_slot_on_template(template_img):
    """Bounding box of the white scan area, found by flood-fill from the center."""
    im = template_img.convert('RGB')
    width, height = im.size
    pixels = im.load()
    start = (width // 2, height // 2)

    def is_white(x, y):
        r, g, b = pixels[x, y]
        return r > 245 and g > 245 and b > 245

    if not is_white(*start):
        side = int(min(width, height) * 0.46)
        return (
            (width - side) // 2,
            (height - side) // 2,
            (width + side) // 2,
            (height + side) // 2,
        )

    seen = set()
    stack = [start]
    min_x = max_x = start[0]
    min_y = max_y = start[1]
    while stack:
        x, y = stack.pop()
        if (x, y) in seen or x < 0 or y < 0 or x >= width or y >= height or not is_white(x, y):
            continue
        seen.add((x, y))
        if x < min_x:
            min_x = x
        if x > max_x:
            max_x = x
        if y < min_y:
            min_y = y
        if y > max_y:
            max_y = y
        stack.extend(((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)))
    return min_x, min_y, max_x, max_y


def _compose_multipurpose_qr(qr_img):
    """Paste the QR into the white frame on the multipurpose sticker."""
    template = PILImage.open(_multipurpose_template_path()).convert('RGB')
    left, top, right, bottom = _white_slot_on_template(template)
    slot_w = right - left + 1
    slot_h = bottom - top + 1
    pad = max(8, int(min(slot_w, slot_h) * 0.06))
    edge = max(1, min(slot_w, slot_h) - pad * 2)
    qr_x = left + (slot_w - edge) // 2
    qr_y = top + (slot_h - edge) // 2
    placed = _trim_and_resize_qr_for_sticker(qr_img, (edge, edge))
    final_img = template.copy()
    final_img.paste(placed, (qr_x, qr_y))
    return final_img


def _standard_vehicle_png(qr_id, base_domain, template_img, qr_size, qr_x, qr_y):
    """Vehicle QR pasted inside the orange brackets of car.png (exact 10 cm × 5 cm)."""
    from .styled_qr import render_qr
    # Short /Q<id> link (same as the dark sticker) keeps the dots big and scannable.
    qr_img = render_qr(dark_sticker.scan_url(qr_id), *qr_size)
    final_img = template_img.copy()
    final_img.paste(qr_img, (qr_x, qr_y))
    buffer = BytesIO()
    final_img.save(buffer, format="PNG", dpi=(_STICKER_PRINT_DPI, _STICKER_PRINT_DPI))
    return base64.b64encode(buffer.getvalue()).decode('utf-8')


def short_scan_redirect(request, qr_id):
    """/Q<id> (printed on dark stickers) opens the normal vehicle scan page."""
    return redirect('check_id_enabled', qr_id=qr_id)


def custom_404(request, exception):
    """
    Custom 404 handler that returns appropriate error responses.
    - API requests get JSON error response
    - Regular requests get HTML 404 page
    No redirections - just show the error.
    """
    # Return JSON for API requests
    if request.path.startswith('/admin/api/') or request.path.startswith('/api/'):
        return JsonResponse({
            'status': '0',
            'error': 'API endpoint not found.',
            'path': request.path,
            'message': 'The requested API endpoint does not exist.'
        }, status=404)
    
    # For regular requests, show 404 error page (no redirect)
    return render(request, '404.html', status=404)

@ensure_csrf_cookie
def verify_auth_pin(request):
    """PIN verification page for login/register access"""
    if request.method == 'POST':
        from . import admin_security as sec
        pin = request.POST.get('pin', '').strip()
        ip = sec.client_ip(request)
        try:
            sec.check_not_locked('pin', ip)
        except sec.SecurityError as exc:
            messages.error(request, str(exc))
            return render(request, 'verify_auth_pin.html', {'action': request.GET.get('action', 'login')})
        if not _secret_matches(pin, 'ADMIN_GATE_PIN'):
            left = sec.record_failure('pin', ip)
            if not left:
                messages.error(request, 'Too many wrong tries. The PIN is locked for 15 minutes.')
                return render(request, 'verify_auth_pin.html', {'action': request.GET.get('action', 'login')})
        else:
            sec.clear_failures('pin', ip)
        if _secret_matches(pin, 'ADMIN_GATE_PIN'):
            request.session['auth_pin_verified'] = True
            request.session.modified = True
            nxt = (request.POST.get('next') or '').strip()
            action = request.POST.get('action', 'login').strip()
            if nxt == 'register' or action == 'register':
                return redirect('register_admin')
            if nxt == 'login' or action == 'login':
                return redirect('admin_login')
            return redirect('admin_access_menu')
        else:
            messages.error(request, 'Invalid PIN. Please try again.')

    return render(request, 'verify_auth_pin.html', {
        'action': request.GET.get('action', 'login'),
    })


def admin_access_menu(request):
    """After PIN (no specific next): choose register first or sign in."""
    if not request.session.get('auth_pin_verified'):
        return redirect('verify_auth_pin')
    return render(request, 'admin_access_menu.html')


def _is_admin_role_id(role_id):
    """True if Firestore roleId represents admin (1); tolerates str/float from JSON."""
    if role_id is None:
        return False
    try:
        return int(float(role_id)) == 1
    except (TypeError, ValueError):
        return str(role_id).strip() == '1'


def _collect_user_docs(seen_doc_ids, docs, stream):
    for doc in stream:
        if doc.id not in seen_doc_ids:
            seen_doc_ids.add(doc.id)
            docs.append(doc)


def _pick_login_user(docs, email_lower, email_raw):
    """Prefer an admin when more than one profile shares the email."""
    matches = []
    for user in docs:
        user_data = user.to_dict() or {}
        stored_email = (user_data.get('emailAddress') or '').strip()
        if stored_email.casefold() == email_lower:
            matches.append((user, user_data, stored_email or email_raw))
    for match in matches:
        if _is_admin_role_id(match[1].get('roleId')):
            return match
    return matches[0] if matches else None


def _find_login_user(db, email_raw):
    """Find the profile for this email.

    Firestore equality is case-sensitive, so Boss@SudoTag.com does not match
    a query for boss@sudotag.com. Exact queries run first. If they miss, admin
    profiles (a small set) are compared ignoring case.
    """
    email_raw = (email_raw or '').strip()
    email_lower = email_raw.casefold()
    seen_doc_ids = set()
    docs = []
    variants = []
    for value in (email_raw, email_lower):
        if value and value not in variants:
            variants.append(value)
    for value in variants:
        _collect_user_docs(
            seen_doc_ids,
            docs,
            db.collection('users').where(filter=FieldFilter('emailAddress', '==', value)).stream(),
        )
    match = _pick_login_user(docs, email_lower, email_raw)
    if match:
        return match
    for role in (1, '1', 1.0):
        try:
            _collect_user_docs(
                seen_doc_ids,
                docs,
                db.collection('users').where(filter=FieldFilter('roleId', '==', role)).stream(),
            )
        except Exception:
            logger.exception('admin login role lookup failed for role %r', role)
    return _pick_login_user(docs, email_lower, email_raw)


@ensure_csrf_cookie
def admin_login(request):
    from . import admin_security as sec
    # Check PIN verification
    if not request.session.get('auth_pin_verified'):
        return redirect(f"{reverse('verify_auth_pin')}?action=login")

    # No SMS step: the authenticator code on the admin's iPhone (next step)
    # is the second factor. The page's old OTP gate stays hidden.
    login_ctx = {'otp_verified': True, 'email': ''}

    if request.method == 'POST':
        email_raw = (request.POST.get('email') or '').strip()
        email_lower = email_raw.casefold()
        password = request.POST.get('password') or ''
        login_ctx['email'] = email_raw
        lock_id = f'{email_lower}|{sec.client_ip(request)}'
        try:
            sec.check_not_locked('password', lock_id)
        except sec.SecurityError as exc:
            messages.error(request, str(exc))
            return render(request, 'login.html', login_ctx)

        def wrong(reason, uid=''):
            left = sec.record_failure('password', lock_id)
            sec.log_event(db, request, email=email_lower, uid=uid, ok=False, step='password', reason=reason)
            if left:
                messages.error(request, f'Invalid email or password. {left} tr{"y" if left == 1 else "ies"} left.')
            else:
                messages.error(request, 'Too many wrong tries. Sign-in is locked for 15 minutes.')
            return render(request, 'login.html', login_ctx)

        # Fetch user data from Firebase (Firestore string match is case-sensitive)
        try:
            match = _find_login_user(db, email_raw)
            # Same message whether the email exists or not, so nobody can
            # probe which emails are admins.
            if not match:
                return wrong('unknown email')
            user, user_data, stored_email = match
            if not _is_admin_role_id(user_data.get('roleId')):
                return wrong('not an admin', user.id)

            account = sec.get_account(db, user.id)
            if sec.is_set_up(account):
                if not sec.password_ok(password, account.get('passwordHash', '')):
                    return wrong('wrong password', user.id)
                setup = False
            else:
                # First sign-in after the upgrade: the old shared password,
                # once, then straight to creating a personal one.
                if not _secret_matches(password, 'ADMIN_PANEL_PASSWORD'):
                    return wrong('wrong shared password', user.id)
                setup = True

            sec.clear_failures('password', lock_id)
            sec.set_pending(request, uid=user.id, email=stored_email, setup=setup)
            sec.log_event(db, request, email=email_lower, uid=user.id, ok=True, step='password',
                          reason='first-time setup' if setup else '')
            if not setup and not sec.require_2fa():
                sec.start_admin_session(request, uid=user.id, email=stored_email)
                sec.log_event(db, request, email=email_lower, uid=user.id, ok=True, step='signed in')
                return redirect('dashboard')
            return redirect('admin_security_setup' if setup else 'admin_login_2fa')
        except Exception:
            logger.exception("Admin login Firestore lookup failed")
            messages.error(
                request,
                'Login service is temporarily unavailable. '
                'Please check internet/DNS and try again.'
            )

    return render(request, 'login.html', login_ctx)


def _admin_login_otp_gate_ok(request):
    """Login OTP is allowed after the entry PIN gate, before admin session exists."""
    return bool(request.session.get('auth_pin_verified'))


@ensure_csrf_cookie
@require_POST
def admin_login_otp_send(request):
    if not _admin_login_otp_gate_ok(request):
        return JsonResponse({'status': 'error', 'message': 'Complete PIN verification first.'}, status=401)

    phone_e164 = admin_login_otp_phone_e164()
    if not phone_e164:
        return JsonResponse({
            'status': 'error',
            'message': 'Admin login OTP phone is not configured.',
        }, status=500)

    try:
        send_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('admin_login OTP send failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('admin_login OTP send request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)

    clear_admin_login_otp_verified(request)
    return JsonResponse({
        'status': 'success',
        'message': f'OTP sent to {mask_phone_for_display(settings.ADMIN_LOGIN_OTP_PHONE)}.',
    })


@ensure_csrf_cookie
@require_POST
def admin_login_otp_resend(request):
    if not _admin_login_otp_gate_ok(request):
        return JsonResponse({'status': 'error', 'message': 'Complete PIN verification first.'}, status=401)

    phone_e164 = admin_login_otp_phone_e164()
    if not phone_e164:
        return JsonResponse({
            'status': 'error',
            'message': 'Admin login OTP phone is not configured.',
        }, status=500)

    try:
        resend_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('admin_login OTP resend failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('admin_login OTP resend request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)

    clear_admin_login_otp_verified(request)
    return JsonResponse({
        'status': 'success',
        'message': f'OTP resent to {mask_phone_for_display(settings.ADMIN_LOGIN_OTP_PHONE)}.',
    })


@ensure_csrf_cookie
@require_POST
def admin_login_otp_verify(request):
    if not _admin_login_otp_gate_ok(request):
        return JsonResponse({'status': 'error', 'message': 'Complete PIN verification first.'}, status=401)

    phone_e164 = admin_login_otp_phone_e164()
    if not phone_e164:
        return JsonResponse({
            'status': 'error',
            'message': 'Admin login OTP phone is not configured.',
        }, status=500)

    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({
            'status': 'error',
            'message': 'Invalid request body',
        }, status=400)

    otp = str(data.get('otp') or '').strip()
    if not otp:
        return JsonResponse({
            'status': 'error',
            'message': 'Enter the verification code.',
            'errors': {'otp': 'This field is required'},
        }, status=400)

    try:
        verify_otp(phone_e164, otp)
    except Msg91OtpError as exc:
        logger.warning('admin_login OTP verify failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('admin_login OTP verify request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)

    mark_admin_login_otp_verified(request)
    return JsonResponse({
        'status': 'success',
        'message': 'OTP verified. You can sign in now.',
    })


def admin_logout(request):
    request.session.flush()
    return redirect('admin_login')


from datetime import datetime, timedelta
import pytz
from django.core.cache import cache
from django.utils.timezone import now

def _firestore_count(query):
    """Server-side COUNT aggregation for a Firestore query or collection."""
    result = query.count().get()
    return int(result[0][0].value) if result and result[0] else 0


def _real_qr_counts():
    """(total, active) QR counts from Firestore, excluding call-bridge documents."""
    qr_ref = db.collection('qrcodes')
    assigned_q = qr_ref.where(filter=FieldFilter('isAssigned', '==', True))
    bridge_filter = FieldFilter('purpose', '==', MULTIPURPOSE_CALL_BRIDGE_PURPOSE)
    total_qr = _firestore_count(qr_ref) - _firestore_count(qr_ref.where(filter=bridge_filter))
    active_qr = _firestore_count(assigned_q) - _firestore_count(assigned_q.where(filter=bridge_filter))
    return total_qr, active_qr


def dashboard(request):
    if not request.session.get('admin'):
        return redirect('admin_login')

    ADMIN_EMAIL = "sudotagonline@gmail.com"
    ist = pytz.timezone('Asia/Kolkata')
    
    # Use Django's timezone-aware now()
    today = now().astimezone(ist).date()
    week_ago = today - timedelta(days=7)
    
    # Try to get cached data first (cache for 2 minutes)
    cache_key = 'dashboard_stats'
    cached_data = cache.get(cache_key)
    
    # Fetch all orders once - use this for all calculations
    orders_ref = db.collection('orders')
    try:
        # Get more orders for accurate stats (1000 for better coverage)
        # Try ordered query first, fallback to unordered
        try:
            all_orders_docs = list(orders_ref.order_by('timestamp', direction=firestore.Query.DESCENDING).limit(1000).stream())
        except:
            all_orders_docs = list(orders_ref.limit(1000).stream())
    except:
        all_orders_docs = []
    
    # Process all orders into a list with IDs
    all_orders = []
    for doc in all_orders_docs:
        order_data = doc.to_dict()
        order_data['id'] = doc.id
        all_orders.append(order_data)
    
    # Sort by timestamp (newest first) for recent orders display
    all_orders.sort(key=lambda x: str(x.get('timestamp', '')), reverse=True)
    recent_orders = all_orders[:10]  # Get top 10 for display
    
    # Users: exact server-side counts (no document download, no 1000-doc cap).
    users_ref = db.collection('users')
    try:
        users_count = (
            _firestore_count(users_ref)
            - _firestore_count(users_ref.where(filter=FieldFilter('emailAddress', '==', ADMIN_EMAIL)))
            - _firestore_count(users_ref.where(
                filter=FieldFilter('purpose', '==', MULTIPURPOSE_CALL_BRIDGE_PURPOSE)
            ))
        )
    except Exception:
        logger.exception('dashboard user count failed')
        users_count = 0
    
    # Helper function to parse timestamp and get date
    def get_order_date(order):
        """Extract date from order timestamp"""
        ts_value = order.get('timestamp')
        if ts_value is None:
            return None
        
        # Handle datetime objects - use the imported datetime class
        # datetime is imported as: from datetime import datetime, timedelta
        if hasattr(ts_value, 'date') and hasattr(ts_value, 'astimezone'):
            # It's a datetime object
            dt = ts_value.astimezone(ist) if ts_value.tzinfo else ist.localize(ts_value)
            return dt.date()
        
        # Handle Firestore timestamp
        if hasattr(ts_value, 'to_datetime'):
            try:
                dt = ts_value.to_datetime()
                dt = dt.astimezone(ist) if dt.tzinfo else ist.localize(dt)
                return dt.date()
            except:
                pass
        
        # Handle string timestamps - format: "November 20, 2025 at 9:46:24 PM UTC+5:30"
        if isinstance(ts_value, str):
            import re
            # Method 1: Extract date using regex (most reliable for this format)
            try:
                # Pattern: "November 20, 2025 at 9:46:24 PM UTC+5:30"
                date_match = re.search(r'([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})', ts_value)
                if date_match:
                    month_str, day, year = date_match.groups()
                    month_map = {
                        'January': 1, 'February': 2, 'March': 3, 'April': 4,
                        'May': 5, 'June': 6, 'July': 7, 'August': 8,
                        'September': 9, 'October': 10, 'November': 11, 'December': 12
                    }
                    month = month_map.get(month_str.title(), 1)
                    return datetime(int(year), month, int(day)).date()
            except Exception as e:
                pass
            
            # Method 2: Try parsing with datetime.strptime
            try:
                # Handle UTC+5:30 format - replace with proper timezone format
                ts_clean = ts_value.replace('UTC+5:30', '+05:30').replace('UTC+0530', '+05:30')
                ts_clean = ts_clean.replace('UTC-5:30', '-05:30').replace('UTC-0530', '-05:30')
                
                formats = [
                    "%B %d, %Y at %I:%M:%S %p %z",  # With timezone like +05:30
                    "%B %d, %Y at %I:%M:%S %p",     # Without timezone
                    "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%dT%H:%M:%S%z",
                ]
                for fmt in formats:
                    try:
                        dt = datetime.strptime(ts_clean, fmt)
                        if dt.tzinfo:
                            dt = dt.astimezone(ist)
                        else:
                            dt = ist.localize(dt)
                        return dt.date()
                    except:
                        continue
            except:
                pass
        
        return None
    
    # Calculate today's and week's stats from the orders we already fetched
    today_orders_list = []
    week_orders_list = []
    
    for order in all_orders:
        order_date = get_order_date(order)
        if order_date:
            if order_date == today:
                today_orders_list.append(order)
            if order_date >= week_ago:
                week_orders_list.append(order)
    
    today_orders_count = len(today_orders_list)
    today_earnings = sum(
        float(order.get('amount', 0) or 0) 
        for order in today_orders_list 
        if order.get('paymentStatus') == 'paid'
    )
    week_orders_count = len(week_orders_list)
    
    # Total orders and earnings - use the orders we already loaded
    try:
        total_orders_count = len(all_orders)
        
        # Calculate stats from all orders
        status_counts = {status: 0 for status in STATUS_MAPPING.keys()}
        total_earnings = 0
        
        for order in all_orders:
            status = order.get('orderStatus', 0)
            if status in status_counts:
                status_counts[status] = status_counts.get(status, 0) + 1
            if order.get('paymentStatus') == 'paid':
                total_earnings += float(order.get('amount', 0) or 0)
    except:
        total_orders_count = 0
        status_counts = {status: 0 for status in STATUS_MAPPING.keys()}
        total_earnings = 0
    
    # QR Codes: exact counts, excluding internal call-bridge documents.
    try:
        total_qr, active_qr = _real_qr_counts()
        inactive_qr = total_qr - active_qr
    except Exception:
        logger.exception('dashboard QR count failed')
        total_qr = 0
        active_qr = 0
        inactive_qr = 0
    
    try:
        from .fleet_service import count_active_fleets
        active_fleets = count_active_fleets(db)
    except Exception:
        active_fleets = 0

    try:
        mp_docs = list(db.collection('multipurpose_qrs').limit(1000).stream())
        mp_total = 0
        mp_active = 0
        for doc in mp_docs:
            data = doc.to_dict() or {}
            if data.get('purpose') not in (None, 'multipurpose'):
                continue
            mp_total += 1
            if data.get('isAssigned') is True:
                mp_active += 1
        mp_inactive = mp_total - mp_active
    except Exception:
        mp_total = 0
        mp_active = 0
        mp_inactive = 0

    context = {
        'total_users': users_count,
        'total_orders': total_orders_count,
        'active_fleets': active_fleets,
        'today_orders': today_orders_count,
        'week_orders': week_orders_count,
        'status_counts': status_counts,
        'total_earnings': total_earnings,
        'today_earnings': today_earnings,
        'total_qr': total_qr,
        'active_qr': active_qr,
        'inactive_qr': inactive_qr,
        'mp_total': mp_total,
        'mp_active': mp_active,
        'mp_inactive': mp_inactive,
        'qr_dashboard': {
            'vehicle': {
                'total': total_qr,
                'active': active_qr,
                'inactive': inactive_qr,
                'href': reverse('manage_qrs'),
            },
            'multipurpose': {
                'total': mp_total,
                'active': mp_active,
                'inactive': mp_inactive,
                'href': reverse('manage_multipurpose_qrs'),
            },
        },
        'STATUS_MAPPING': STATUS_MAPPING,
        'all_orders': recent_orders,
    }

    hour = now().astimezone(ist).hour
    context['greeting'] = 'Good morning' if hour < 12 else 'Good afternoon' if hour < 17 else 'Good evening'
    context['to_process'] = sum(status_counts.get(code, 0) for code in (0, 1, 7))
    context['qr_stock_low'] = inactive_qr < 50
    try:
        from .models import ActiveTagDisplay
        context['active_qr_extra'] = ActiveTagDisplay.current_extra()
    except Exception:
        logger.exception('active tag display setting failed')
        context['active_qr_extra'] = 0
    context['active_qr_shown'] = active_qr + context['active_qr_extra']

    try:
        from . import analytics
        raw = analytics.load(db)
        context['trend'] = analytics.compute(raw, 30)
        context['feed'] = analytics.activity(raw, 7)
        for e in context['feed']:
            e['url'] = reverse(e['url'])
        context['pace'] = analytics.month_pace(raw)
        notes = analytics.insights(context['trend'])
        if context['to_process']:
            n = context['to_process']
            notes['top'].insert(0, {
                'tone': 'warn', 'icon': 'fa-box-open', 'weight': 99,
                'headline': f"{n} order{'s' if n != 1 else ''} waiting to be processed.",
                'detail': 'Confirm, pack and ship them so customers get their stickers quickly.',
                'action': 'Open orders', 'url': 'view_orders',
            })
        notes['top'] = notes['top'][:3]
        context['notes'] = analytics.resolve(notes)
        funnel = context['trend']['funnel']
        context['no_vehicle'] = max(funnel[0]['value'] - funnel[1]['value'], 0)
    except Exception:
        logger.exception('dashboard trend failed')
        context['trend'] = None
    
    # Cache only non-time-sensitive stats (exclude today's and week's data)
    cache_stats = {
        'total_users': users_count,
        'total_orders': total_orders_count,
        'status_counts': status_counts,
        'total_earnings': total_earnings,
        'total_qr': total_qr,
        'active_qr': active_qr,
        'inactive_qr': inactive_qr,
        'mp_total': mp_total,
        'mp_active': mp_active,
        'mp_inactive': mp_inactive,
        'STATUS_MAPPING': STATUS_MAPPING,
    }
    cache.set(cache_key, cache_stats, 120)
    
    return render(request, 'dashboard.html', context)

    
from django.shortcuts import render, redirect
from io import BytesIO
import qrcode
import base64
import uuid
import datetime
from django.http import HttpResponse
from PIL import Image as PILImage, ImageDraw, ImageFont
import os
from django.conf import settings

def get_font(font_size=20):
    """Helper function to get a font with fallback options"""
    try:
        # Try built-in default font first
        try:
            return ImageFont.truetype("arial.ttf", font_size)
        except:
            # Try common system font paths
            font_paths = [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",  # Linux
                "/Library/Fonts/Arial.ttf",  # macOS
                "C:/Windows/Fonts/arial.ttf",  # Windows
                os.path.join(settings.BASE_DIR, 'static', 'fonts', 'arial.ttf'),
                os.path.join(settings.BASE_DIR, 'sudo_admin', 'static', 'fonts', 'arial.ttf')
            ]
            
            for path in font_paths:
                if os.path.exists(path):
                    return ImageFont.truetype(path, font_size)
            
            # Final fallback to default font
            return ImageFont.load_default()
    except Exception as e:
        print(f"Font loading error: {str(e)}")
        return ImageFont.load_default()

from django.utils.timezone import now  # Add this import at the top of your file


def _generate_qr_page_context(request, **extra):
    otp_phone = getattr(settings, 'GENERATE_QR_OTP_PHONE', '')
    verified = is_generate_qr_otp_verified(request)
    return {
        'otp_verified': verified,
        'otp_phone_masked': mask_phone_for_display(otp_phone),
        'qr_designs': qr_designs.list_designs(db) if verified else [],
        'qr_design_min_mm': qr_designs.MIN_QR_MM,
        **extra,
    }


@ensure_csrf_cookie
@require_POST
def generate_qr_otp_send(request):
    if not request.session.get('admin'):
        return JsonResponse({'status': 'error', 'message': 'Admin access required'}, status=401)

    phone_e164 = generate_qr_otp_phone_e164()
    if not phone_e164:
        return JsonResponse({
            'status': 'error',
            'message': 'QR generation OTP phone is not configured.',
        }, status=500)

    try:
        send_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('generate_qr OTP send failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('generate_qr OTP send request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)

    clear_generate_qr_otp_verified(request)
    return JsonResponse({
        'status': 'success',
        'message': f'OTP sent to {mask_phone_for_display(settings.GENERATE_QR_OTP_PHONE)}.',
    })


@ensure_csrf_cookie
@require_POST
def generate_qr_otp_resend(request):
    if not request.session.get('admin'):
        return JsonResponse({'status': 'error', 'message': 'Admin access required'}, status=401)

    phone_e164 = generate_qr_otp_phone_e164()
    if not phone_e164:
        return JsonResponse({
            'status': 'error',
            'message': 'QR generation OTP phone is not configured.',
        }, status=500)

    try:
        resend_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('generate_qr OTP resend failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('generate_qr OTP resend request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)

    clear_generate_qr_otp_verified(request)
    return JsonResponse({
        'status': 'success',
        'message': f'OTP resent to {mask_phone_for_display(settings.GENERATE_QR_OTP_PHONE)}.',
    })


@ensure_csrf_cookie
@require_POST
def generate_qr_otp_verify(request):
    if not request.session.get('admin'):
        return JsonResponse({'status': 'error', 'message': 'Admin access required'}, status=401)

    phone_e164 = generate_qr_otp_phone_e164()
    if not phone_e164:
        return JsonResponse({
            'status': 'error',
            'message': 'QR generation OTP phone is not configured.',
        }, status=500)

    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({
            'status': 'error',
            'message': 'Invalid request body',
        }, status=400)

    otp = str(data.get('otp') or '').strip()
    if not otp:
        return JsonResponse({
            'status': 'error',
            'message': 'Enter the verification code.',
            'errors': {'otp': 'This field is required'},
        }, status=400)

    try:
        verify_otp(phone_e164, otp)
    except Msg91OtpError as exc:
        logger.warning('generate_qr OTP verify failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('generate_qr OTP verify request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)

    mark_generate_qr_otp_verified(request)
    return JsonResponse({
        'status': 'success',
        'message': 'OTP verified. You can generate QR codes now.',
    })


def generate_qr(request):
    # Handle potential session interruptions
    try:
        if not request.session.get('admin'):
            return redirect('admin_login')
    except Exception:
        # Session was interrupted, redirect to login
        return redirect('admin_login')
    
    if request.method == 'POST':
        if not is_generate_qr_otp_verified(request):
            ctx = _generate_qr_page_context(
                request,
                error='Verify OTP on 8075576069 before generating QR codes.',
            )
            return render(request, 'generate_qr.html', ctx)

        qr_type = request.POST.get('qr_type', 'user')
        qr_data = []
        base_domain = settings.BASE_DOMAIN

        # Custom design: paste each QR into the box the admin marked on an uploaded design.
        design = design_img = None
        if qr_type in ('user', 'multipurpose') and request.POST.get('design_mode') == 'custom':
            try:
                design = qr_designs.get_design(db, request.POST.get('design_id') or '')
                design_img = qr_designs.load_design_image(design)
            except qr_designs.DesignError as exc:
                return render(request, 'generate_qr.html', _generate_qr_page_context(request, error=str(exc)))
            design_print_mm = list(qr_designs.print_size_mm(design, design_img))
            design_dpi = qr_designs.dpi_for(design, design_img)

        def _custom_png(scan_url):
            final = qr_designs.compose(design_img, design, scan_url)
            buf = BytesIO()
            final.save(buf, format='PNG', dpi=(design_dpi, design_dpi))
            return base64.b64encode(buf.getvalue()).decode('utf-8')
        
        if qr_type == 'user':
            count = max(1, min(int(request.POST.get('count', 1) or 1), 100))
            # Standard design comes in light (car.png) or dark (car_dark.png).
            theme = dark_sticker.normalize_theme(request.POST.get('theme')) if design is None else None
            batch = db.batch()  # Firestore batch
            template_path = os.path.join(settings.BASE_DIR, 'admin_app', 'static', 'images', 'car.png')
            
            if design is None and not os.path.exists(template_path):
                return render(request, 'generate_qr.html', _generate_qr_page_context(
                    request,
                    error=f'Template image not found at: {template_path}',
                ))
            
            if design is None and theme == 'light':
                template_img = _load_sticker_template(template_path)
                qr_size, qr_x, qr_y = _get_fasttag_qr_layout(template_img)
            
            for _ in range(count):
                try:
                    # Generate unique QR ID
                    qr_id = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode('utf-8')[:16]
                    
                    if design is not None:
                        qr_code_base64 = _custom_png(f"{base_domain}/admin/send-notification/{qr_id}/")
                    elif theme == 'dark':
                        qr_code_base64 = base64.b64encode(dark_sticker.png_bytes(qr_id)).decode('utf-8')
                    else:
                        qr_code_base64 = _standard_vehicle_png(qr_id, base_domain, template_img, qr_size, qr_x, qr_y)
                    
                    # Prepare Firestore data
                    qr_doc_ref = db.collection('qrcodes').document(qr_id)
                    qr_data_firestore = {
                        'createdBy': 'admin',
                        'createdDateTime': now(),
                        'isAssigned': False,
                        'qrId': qr_id,
                        'vehicleID': '',
                        'userID': ''
                    }
                    if design is not None:
                        qr_data_firestore['designId'] = design['id']
                    else:
                        qr_data_firestore['stickerTheme'] = theme
                    batch.set(qr_doc_ref, qr_data_firestore)
                    
                    # Add to response
                    entry = {
                        'type': 'user',
                        'qrId': qr_id,
                        'vehicleID': '',
                        'qr_code_base64': qr_code_base64
                    }
                    if design is not None:
                        entry.update({'print_mm': design_print_mm, 'title': design['name']})
                    elif theme == 'dark':
                        entry.update({'print_mm': dark_sticker.print_size_mm(), 'title': 'Dark theme'})
                    qr_data.append(entry)
                except Exception as e:
                    # Log error but continue
                    qr_data.append({'error': f'Failed to generate QR: {str(e)}'})
            
            # Commit batch to Firestore
            try:
                batch.commit()
            except Exception as e:
                return render(request, 'generate_qr.html', _generate_qr_page_context(
                    request,
                    error=f'Failed to save QR codes to Firestore: {str(e)}',
                ))

        elif qr_type == 'multipurpose':
            try:
                count = int(request.POST.get('mp_count', 1))
            except (TypeError, ValueError):
                count = 1
            count = max(1, min(count, 100))
            template_path = _multipurpose_template_path()
            if design is None and not os.path.exists(template_path):
                return render(request, 'generate_qr.html', _generate_qr_page_context(
                    request,
                    error='Smart Tag template image is missing.',
                ))
            batch = db.batch()
            for _ in range(count):
                try:
                    qr_id = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode('utf-8')[:16]
                    scan_url = f"{base_domain}/admin/mp/{qr_id}/"
                    if design is not None:
                        qr_code_base64 = _custom_png(scan_url)
                    else:
                        qr = qrcode.QRCode(
                            version=3,
                            error_correction=qrcode.constants.ERROR_CORRECT_H,
                            box_size=12,
                            border=2,
                        )
                        qr.add_data(scan_url)
                        qr.make(fit=True)
                        qr_img = qr.make_image(fill_color="black", back_color="white")
                        final_img = _compose_multipurpose_qr(qr_img)
                        buffer = BytesIO()
                        final_img.save(buffer, format="PNG")
                        qr_code_base64 = base64.b64encode(buffer.getvalue()).decode('utf-8')
                    qr_doc_ref = db.collection('multipurpose_qrs').document(qr_id)
                    batch.set(qr_doc_ref, {
                        **({'designId': design['id']} if design is not None else {}),
                        'qrType': MULTIPURPOSE_QR_TYPE,
                        'purpose': 'multipurpose',
                        'isAssigned': False,
                        'createdBy': 'admin',
                        'createdDateTime': now(),
                        'qrId': qr_id,
                        'scanUrl': scan_url,
                    })
                    entry = {
                        'type': 'multipurpose',
                        'qrId': qr_id,
                        'qr_code_base64': qr_code_base64,
                    }
                    if design is not None:
                        entry.update({'print_mm': design_print_mm, 'title': design['name']})
                    qr_data.append(entry)
                except Exception as e:
                    qr_data.append({'error': f'Failed to generate QR: {str(e)}'})
            try:
                batch.commit()
            except Exception as e:
                return render(request, 'generate_qr.html', _generate_qr_page_context(
                    request,
                    error=f'Failed to save Smart Tag codes: {str(e)}',
                ))
        
        else:
            # External QR generation
            count = int(request.POST.get('external_count', 1))
            registration_url = f"{base_domain}/register-external-user/"
            
            for _ in range(count):
                try:
                    qr = qrcode.QRCode(
                        version=1,
                        error_correction=qrcode.constants.ERROR_CORRECT_H,
                        box_size=10,
                        border=4,
                    )
                    qr.add_data(registration_url)
                    qr.make(fit=True)
                    qr_img = qr.make_image(fill_color="black", back_color="white")
                    
                    buffer = BytesIO()
                    qr_img.save(buffer, format="PNG")
                    qr_code_base64 = base64.b64encode(buffer.getvalue()).decode('utf-8')
                    
                    qr_data.append({
                        'type': 'external',
                        'qr_code_base64': qr_code_base64
                    })
                except Exception as e:
                    qr_data.append({'error': f'Failed to generate external QR: {str(e)}'})

        # Stamp each QR with its creation time (India time) for the on-screen card and per-QR PDF.
        try:
            import pytz
            _stamp = now().astimezone(pytz.timezone('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p')
        except Exception:
            _stamp = ''
        for _qr in qr_data:
            if 'error' not in _qr:
                _qr['created_at'] = _stamp
                if _qr.get('title') == 'Dark theme':
                    _qr['model'] = 'QR Black'
                elif _qr.get('type') == 'user' and not _qr.get('print_mm'):
                    _qr['model'] = 'QR Light'

        # Store QR data in session for PDF download
        # Use try-except to handle session interruptions gracefully
        # Store minimal data to avoid session size issues
        try:
            # Only store essential data, not full base64 images to prevent session interruption
            qr_data_minimal = []
            for qr in qr_data:
                if 'error' not in qr:
                    qr_data_minimal.append({
                        'type': qr.get('type', 'user'),
                        'qrId': qr.get('qrId', ''),
                        'vehicleID': qr.get('vehicleID', ''),
                        'print_mm': qr.get('print_mm'),
                        'created_at': qr.get('created_at', ''),
                        # Store base64 but session will handle size limits
                        'qr_code_base64': qr.get('qr_code_base64', '')
                    })
            
            # Check if session is still valid before storing
            if hasattr(request, 'session') and request.session.session_key:
                request.session['qr_data'] = qr_data_minimal
                request.session.modified = True
                # Use set_expiry to ensure session persists
                if not request.session.get_expiry_age():
                    request.session.set_expiry(3600)  # 1 hour
                # Force save to avoid interruption
                try:
                    request.session.save()
                except Exception:
                    # If save fails, session might be interrupted, but continue
                    pass
        except (AttributeError, KeyError, Exception) as e:
            # If session storage fails (session interrupted), continue without storing
            # QR codes are still displayed on page, PDF download will need regeneration
            # This is acceptable - user can regenerate QR codes if needed for PDF
            pass
        
        return render(request, 'generate_qr.html', _generate_qr_page_context(request, qr_data=qr_data))

    return render(request, 'generate_qr.html', _generate_qr_page_context(request))

def download_qr_pdf(request):
    """All QRs in one PDF, or one QR on its own with ?id=<qrId> (adds a time label strip)."""
    if not request.session.get('admin') or 'qr_data' not in request.session:
        return redirect('admin_login')
    if not is_generate_qr_otp_verified(request):
        messages.error(request, 'Verify OTP before downloading QR PDF.')
        return redirect('generate_qr')

    qr_data = request.session.get('qr_data', [])
    only_id = (request.GET.get('id') or '').strip()
    if only_id:
        qr_data = [q for q in qr_data if q.get('qrId') == only_id]
        if not qr_data:
            messages.error(request, 'That QR is no longer in this session. Generate it again.')
            return redirect('generate_qr')
    response = HttpResponse(content_type='application/pdf')
    fname = f'sudotag-{only_id}.pdf' if only_id else 'qr_codes.pdf'
    response['Content-Disposition'] = f'attachment; filename="{fname}"'

    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    import io

    def mm_to_pt(mm):
        return mm * 72.0 / 25.4

    footer_pt = mm_to_pt(7) if only_id else 0.0  # label strip under the sticker, cut off after printing

    def page_size(qr):
        if qr.get('print_mm'):
            w, h = mm_to_pt(qr['print_mm'][0]), mm_to_pt(qr['print_mm'][1])
        elif qr.get('type') == 'multipurpose':
            w = h = mm_to_pt(80)
        else:
            w, h = mm_to_pt(_STICKER_WIDTH_MM), mm_to_pt(_STICKER_HEIGHT_MM)
        return w, h

    buffer = io.BytesIO()
    c = None
    for i, qr in enumerate(qr_data):
        w_pt, h_pt = page_size(qr)
        if c is None:
            c = canvas.Canvas(buffer, pagesize=(w_pt, h_pt + footer_pt))
        else:
            c.showPage()
        c.setPageSize((w_pt, h_pt + footer_pt))
        img = ImageReader(BytesIO(base64.b64decode(qr['qr_code_base64'])))
        keep_ratio = qr.get('type') == 'multipurpose' and not qr.get('print_mm')
        # Sticker fills the whole page (no margins or white borders); only the optional footer is extra.
        c.drawImage(img, 0, footer_pt, width=w_pt, height=h_pt,
                    preserveAspectRatio=keep_ratio, anchor='c', mask='auto')
        if footer_pt:
            label = f"{qr.get('qrId', '')}   |   Generated {qr.get('created_at', '')}".strip()
            c.setFont('Helvetica', 7)
            c.setFillGray(0.35)
            c.drawCentredString(w_pt / 2, footer_pt / 2 - 2, label)
    c.save()

    response.write(buffer.getvalue())
    buffer.close()
    return response

def register_user(request):
    if not request.session.get('admin'):
        return redirect('admin_login')
    users = db.collection('users').stream()
    user_list = [{'userId': user.id, **user.to_dict()} for user in users]
    if request.method == 'POST':
        user_id = request.POST.get('user_id')
        mob_err, mob_canon = registration_contact_error_and_canonical(
            request.POST.get('mobile')
        )
        if mob_err:
            messages.error(request, mob_err)
        else:
            updated_data = {
                'firstname': request.POST.get('firstname'),
                'lastName': request.POST.get('lastname'),
                'emailAddress': request.POST.get('email'),
                'mobileNumber': mob_canon,
                'location': request.POST.get('location'),
            }
            db.collection('users').document(user_id).update(updated_data)
            messages.success(request, 'User updated successfully')
    return render(request, 'register_user.html', {'users': user_list})


from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from math import ceil

@ensure_csrf_cookie
def register_admin(request):
    """Register a new admin user"""
    # Check PIN verification
    if not request.session.get('auth_pin_verified'):
        return redirect(f"{reverse('verify_auth_pin')}?action=register")

    _register_panel_pin_session_key = 'register_admin_panel_pin_ok'
    pin_gate_done = bool(request.session.get(_register_panel_pin_session_key))

    if request.method == 'POST':
        if not pin_gate_done:
            if not _secret_matches(request.POST.get('panel_pin', ''), 'ADMIN_GATE_PIN'):
                messages.error(request, 'Invalid admin PIN. Enter the panel PIN to register.')
                return render(
                    request,
                    'register_admin.html',
                    {'pin_gate_done': False},
                )
            request.session[_register_panel_pin_session_key] = True
            request.session['auth_pin_verified'] = True
            request.session.modified = True
            pin_gate_done = True

        full_name = (request.POST.get('fullName') or '').strip()
        email = (request.POST.get('email') or '').strip().lower()
        contact_number = request.POST.get('contactNumber')
        city = (request.POST.get('city') or '').strip()

        if not email:
            messages.error(request, 'Please enter a valid email address.')
            return render(request, 'register_admin.html', {'pin_gate_done': pin_gate_done})

        if not full_name or not city:
            messages.error(request, 'Please fill in full name and city.')
            return render(request, 'register_admin.html', {'pin_gate_done': pin_gate_done})

        phone_err, contact_canonical = registration_contact_error_and_canonical(
            contact_number
        )
        if phone_err:
            messages.error(request, phone_err)
            return render(
                request,
                'register_admin.html',
                {'pin_gate_done': pin_gate_done},
            )

        try:
            # Check if user already exists (email stored normalized to lowercase)
            existing_user = False
            for _ in (
                db.collection('users')
                .where(filter=FieldFilter('emailAddress', '==', email))
                .limit(1)
                .stream()
            ):
                existing_user = True
                break
            if existing_user:
                messages.error(request, 'User with this email already exists.')
                return render(request, 'register_admin.html', {'pin_gate_done': pin_gate_done})

            # Generate user ID
            user_id = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode('utf-8')[:28]

            # Create user data (timestamps: Firestore-native, avoids client datetime issues)
            user_data = {
                'fullName': full_name,
                'emailAddress': email,
                'contactNumber': contact_canonical,
                'city': city,
                'roleId': 1,  # Admin role
                'createdAt': firestore.SERVER_TIMESTAMP,
                'enabled': True,
                'accountDeleted': False,
                'mustChangePassword': False,
                'enableIdCheck': False,
                'isOnline': False,
                'lastSeen': firestore.SERVER_TIMESTAMP,
                'id': user_id,
                'displayAddress': city,
                'formattedAddress': city,
                'street': '',
                'district': '',
                'latitude': 0,
                'longitude': 0,
                'profilePicture': '',
                'fcmToken': ''
            }

            # Save to Firestore
            db.collection('users').document(user_id).set(user_data)

            messages.success(
                request,
                f'Admin user {full_name} registered successfully! You can now login.',
            )
            # Keep auth_pin_verified so the next page (login) loads without a second PIN; cleared on login.
            logger.info('Admin registered: email=%s doc_id=%s', email, user_id)
            request.session.pop(_register_panel_pin_session_key, None)
            return redirect('admin_login')

        except Exception as e:
            logger.exception('register_admin failed')
            messages.error(request, f'Error registering admin: {str(e)}')

    return render(
        request,
        'register_admin.html',
        {'pin_gate_done': pin_gate_done},
    )

def manage_users(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    db = _store_db()
    ADMIN_EMAIL = "sudotagonline@gmail.com"
    
    try:
        users_ref = db.collection('users')
        docs = users_ref.stream()
        
        users = []
        for doc in docs:
            user_data = doc.to_dict() or {}
            if user_data.get('emailAddress') == ADMIN_EMAIL:
                continue
            if user_data.get('purpose') == MULTIPURPOSE_CALL_BRIDGE_PURPOSE:
                continue
                
            user_data['doc_id'] = doc.id
            users.append(user_data)
            
        if not users:
            messages.info(request, 'No users found in database')

    except Exception as e:
        messages.error(request, f'Error accessing database: {str(e)}')
        users = []

    from . import list_tools
    total_users = len(users)
    q = (request.GET.get('q') or '').strip()
    users = [u for u in users if list_tools.matches(
        u, q, ('fullName', 'emailAddress', 'contactNumber', 'mobileNumber', 'city', 'district', 'doc_id'))]
    sort = request.GET.get('sort') or 'newest'
    if sort == 'name':
        users.sort(key=lambda u: str(u.get('fullName') or '').lower())
    elif sort == 'oldest':
        users.sort(key=list_tools.sort_key_time('createdAt'))
    else:
        users.sort(key=list_tools.sort_key_time('createdAt'), reverse=True)

    if request.GET.get('export') == 'csv':
        return list_tools.csv_response('sudotag-customers', [
            ('User ID', 'doc_id'), ('Name', 'fullName'), ('Email', 'emailAddress'),
            ('Phone', lambda u: u.get('contactNumber') or u.get('mobileNumber')), ('City', 'city'),
            ('Vehicles', 'vehicleCount'), ('Platform', 'appPlatform'), ('App version', 'appVersion'),
            ('Joined', 'createdAt'), ('Last seen', 'lastSeen'),
        ], users)

    # Pagination
    page = request.GET.get('page', 1)
    items_per_page = int(request.GET.get('per') or 20) if str(request.GET.get('per') or '20') in ('20', '50', '100') else 20

    paginator = Paginator(users, items_per_page)
    
    try:
        users_page = paginator.page(page)
    except PageNotAnInteger:
        users_page = paginator.page(1)
    except EmptyPage:
        users_page = paginator.page(paginator.num_pages)

    if request.method == "POST":
        users_ref = db.collection('users')
        if 'delete_selected' in request.POST:
            return handle_bulk_delete(request, users_ref)
        elif 'delete_single' in request.POST:
            return handle_single_delete(request, users_ref)
        # Removed toggle_status feature - users can only view details now
        elif 'update_user' in request.POST:
            user_id = (request.POST.get('user_id') or '').strip()
            full_name = (request.POST.get('fullName') or '').strip()
            city = (request.POST.get('city') or '').strip()
            if not user_id or not users_ref.document(user_id).get().exists:
                messages.error(request, 'User not found')
            elif not full_name:
                messages.error(request, 'Full name is required')
            else:
                users_ref.document(user_id).update({
                    'fullName': full_name,
                    'city': city,
                })
                messages.success(request, 'User updated successfully')
            return redirect('manage_users')

    return render(request, 'manage_users.html', {
        'users': users_page,
        'paginator': paginator,
        'messages': get_message_list(request),
        'q': q, 'sort': sort, 'per': items_per_page, 'total_users': total_users,
        'qs': list_tools.query_string(request),
    })


def manage_vehicles(request):
    """List vehicles with photo thumbnails; open detail for gallery management."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    from .vehicle_photos import enrich_vehicle_for_admin

    try:
        docs = db.collection('vehicles').stream()
        vehicles = []
        for doc in docs:
            data = doc.to_dict() or {}
            if data.get('purpose') == MULTIPURPOSE_CALL_BRIDGE_PURPOSE:
                continue
            data['id'] = doc.id
            vehicles.append(enrich_vehicle_for_admin(data))
        vehicles.sort(
            key=lambda v: str(v.get('registrationNumber') or '').upper()
        )
    except Exception as e:
        messages.error(request, f'Error loading vehicles: {e}')
        vehicles = []

    from . import list_tools
    total_vehicles = len(vehicles)
    types = sorted({str(v.get('vehicleType') or '').strip().title() for v in vehicles} - {''})
    q = (request.GET.get('q') or '').strip()
    vtype = (request.GET.get('type') or '').strip()
    vehicles = [v for v in vehicles
                if list_tools.matches(v, q, ('registrationNumber', 'make', 'model', 'ownerFullName', 'ownerContact', 'id'))
                and (not vtype or str(v.get('vehicleType') or '').strip().lower() == vtype.lower())]
    if request.GET.get('lost') == '1':
        vehicles = [v for v in vehicles if v.get('isLostMode')]
    if request.GET.get('export') == 'csv':
        return list_tools.csv_response('sudotag-vehicles', [
            ('Vehicle ID', 'id'), ('Registration', 'registrationNumber'), ('Make', 'make'), ('Model', 'model'),
            ('Type', 'vehicleType'), ('Year', 'yearOfManufacturing'), ('Owner', 'ownerFullName'),
            ('Owner phone', 'ownerContact'), ('QR', 'qrCodeId'), ('Lost mode', 'isLostMode'), ('Added', 'createdAt'),
        ], vehicles)

    page = request.GET.get('page', 1)
    paginator = Paginator(vehicles, 20)
    try:
        vehicles_page = paginator.page(page)
    except PageNotAnInteger:
        vehicles_page = paginator.page(1)
    except EmptyPage:
        vehicles_page = paginator.page(paginator.num_pages)

    return render(request, 'manage_vehicles.html', {
        'vehicles': vehicles_page,
        'paginator': paginator,
        'messages': get_message_list(request),
        'q': q, 'vtype': vtype, 'types': types, 'lost': request.GET.get('lost') == '1',
        'total_vehicles': total_vehicles, 'qs': list_tools.query_string(request),
    })


def manage_vehicle_detail(request, vehicle_id):
    """Vehicle detail with photo gallery upload / replace / delete."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    from .vehicle_photos import (
        MAX_VEHICLE_PHOTOS,
        delete_storage_url,
        enrich_vehicle_for_admin,
        parse_photo_urls,
        set_vehicle_photo_urls,
        upload_vehicle_photo_bytes,
    )

    vehicle_ref = db.collection('vehicles').document(vehicle_id)
    vehicle_doc = vehicle_ref.get()
    if not vehicle_doc.exists:
        messages.error(request, 'Vehicle not found')
        return redirect('manage_vehicles')

    vehicle = enrich_vehicle_for_admin({**(vehicle_doc.to_dict() or {}), 'id': vehicle_id})

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()
        urls = parse_photo_urls(vehicle)

        try:
            if action == 'upload':
                files = request.FILES.getlist('photos')
                if not files:
                    messages.error(request, 'Please choose at least one image.')
                else:
                    remaining = MAX_VEHICLE_PHOTOS - len(urls)
                    if remaining <= 0:
                        messages.error(request, f'Maximum of {MAX_VEHICLE_PHOTOS} photos allowed.')
                    else:
                        owner_id = str(vehicle.get('ownerId') or '')
                        for f in files[:remaining]:
                            content = f.read()
                            if not content:
                                continue
                            ct = getattr(f, 'content_type', None) or 'image/jpeg'
                            if not str(ct).startswith('image/'):
                                messages.error(request, 'Only image files are allowed.')
                                continue
                            url = upload_vehicle_photo_bytes(
                                owner_id=owner_id,
                                vehicle_id=vehicle_id,
                                content=content,
                                content_type=ct,
                            )
                            urls.append(url)
                        set_vehicle_photo_urls(db, vehicle_id, urls)
                        messages.success(request, 'Photos uploaded successfully.')

            elif action == 'delete':
                target = (request.POST.get('photo_url') or '').strip()
                if target in urls:
                    urls = [u for u in urls if u != target]
                    set_vehicle_photo_urls(db, vehicle_id, urls)
                    delete_storage_url(target)
                    messages.success(request, 'Photo deleted.')
                else:
                    messages.error(request, 'Photo not found on this vehicle.')

            elif action == 'replace':
                target = (request.POST.get('photo_url') or '').strip()
                f = request.FILES.get('photo')
                if not target or target not in urls or not f:
                    messages.error(request, 'Choose a photo to replace and a new image.')
                else:
                    content = f.read()
                    ct = getattr(f, 'content_type', None) or 'image/jpeg'
                    if not content or not str(ct).startswith('image/'):
                        messages.error(request, 'Invalid image file.')
                    else:
                        owner_id = str(vehicle.get('ownerId') or '')
                        new_url = upload_vehicle_photo_bytes(
                            owner_id=owner_id,
                            vehicle_id=vehicle_id,
                            content=content,
                            content_type=ct,
                        )
                        urls = [new_url if u == target else u for u in urls]
                        set_vehicle_photo_urls(db, vehicle_id, urls)
                        delete_storage_url(target)
                        messages.success(request, 'Photo replaced.')

            elif action == 'reorder_primary':
                target = (request.POST.get('photo_url') or '').strip()
                if target in urls:
                    urls = [target] + [u for u in urls if u != target]
                    set_vehicle_photo_urls(db, vehicle_id, urls)
                    messages.success(request, 'Primary photo updated.')
        except Exception as e:
            logger.error('Vehicle photo admin error: %s', e)
            messages.error(request, f'Could not update photos: {e}')

        return redirect('manage_vehicle_detail', vehicle_id=vehicle_id)

    vehicle_doc = vehicle_ref.get()
    vehicle = enrich_vehicle_for_admin({**(vehicle_doc.to_dict() or {}), 'id': vehicle_id})
    from .customer_admin import VEHICLE_TYPES
    return render(request, 'manage_vehicle_detail.html', {
        'vehicle': vehicle,
        'vehicle_id': vehicle_id,
        'vehicle_types': VEHICLE_TYPES,
        'max_photos': MAX_VEHICLE_PHOTOS,
        'messages': get_message_list(request),
    })


def _admin_when(value):
    """ISO timestamp -> '20 Nov, 10:55 PM' in India time for admin tables."""
    from . import analytics
    dt = analytics.to_ist(value)
    if not dt:
        return value or '—'
    return f"{dt.day} {dt.strftime('%b')}, {dt.strftime('%I:%M %p').lstrip('0')}"


def manage_live_status(request):
    """Admin monitor: online counts + liveStatus distribution (sampled)."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    ADMIN_EMAIL = 'sudotagonline@gmail.com'
    sample_limit = 500
    distribution = {
        'available': 0,
        'busy': 0,
        'sleeping': 0,
        'driving': 0,
        'out_of_station': 0,
        'do_not_disturb': 0,
        'custom': 0,
    }
    online = 0
    offline = 0
    rows = []

    try:
        users_ref = db.collection('users')
        try:
            docs = list(
                users_ref.order_by(
                    'lastSeen', direction=firestore.Query.DESCENDING
                ).limit(sample_limit).stream()
            )
        except Exception:
            docs = list(users_ref.limit(sample_limit).stream())

        for doc in docs:
            user_data = doc.to_dict() or {}
            if user_data.get('emailAddress') == ADMIN_EMAIL:
                continue
            live = parse_owner_live_status(user_data)
            st = live['status']
            if st in distribution:
                distribution[st] += 1
            else:
                distribution['available'] += 1
            if live['is_online']:
                online += 1
            else:
                offline += 1
            rows.append(
                {
                    'user_id': doc.id,
                    'name': user_data.get('fullName')
                    or user_data.get('name')
                    or '—',
                    'email': user_data.get('emailAddress') or '—',
                    'label': live['label'],
                    'emoji': live['emoji'],
                    'color': live['color'],
                    'status': st,
                    'is_online': live['is_online'],
                    'updated_at': _admin_when(live.get('updated_at')),
                    'last_seen': _admin_when(live.get('last_seen')),
                }
            )
    except Exception as e:
        logger.error(f'manage_live_status: {e}')
        messages.error(request, f'Error loading live status data: {e}')

    return render(
        request,
        'manage_live_status.html',
        {
            'rows': rows,
            'distribution': distribution,
            'totals': {
                'sampled': len(rows),
                'online': online,
                'offline': offline,
            },
            'sample_limit': sample_limit,
            'messages': get_message_list(request),
        },
    )


_PROTECTED_ADMIN_EMAIL = "sudotagonline@gmail.com"


def _is_protected_admin_user(user_dict):
    """Admin accounts (roleId 1 or the owner email) cannot be deleted from Manage Users."""
    user_dict = user_dict or {}
    email = str(user_dict.get('emailAddress') or '').strip().lower()
    return email == _PROTECTED_ADMIN_EMAIL or _is_admin_role_id(user_dict.get('roleId'))


def handle_bulk_delete(request, users_ref):
    selected_user_ids = request.POST.getlist('selected_users')

    if not selected_user_ids:
        messages.warning(request, 'No users selected for deletion')
        return redirect('manage_users')

    success_count = 0
    skipped_admin = 0
    for user_id in selected_user_ids:
        try:
            snap = users_ref.document(user_id).get()
            if snap.exists and _is_protected_admin_user(snap.to_dict()):
                skipped_admin += 1
                continue
            # Full delete: archive, free QR stickers / Smart Tags, remove
            # vehicles and the sign-in account, then the profile.
            from . import customer_admin
            customer_admin.delete_customer(db, user_id, auth_module=auth,
                                           is_protected=_is_protected_admin_user)
            success_count += 1
        except Exception as e:
            messages.error(request, f'Error deleting user {user_id}: {str(e)}')

    if skipped_admin:
        messages.warning(request, f'Skipped {skipped_admin} admin account(s); admins cannot be deleted here.')

    if success_count > 0:
        msg = f'Successfully deleted {success_count} user(s)'
        failed = len(selected_user_ids) - success_count - skipped_admin
        if failed:
            msg += f' (failed to delete {failed})'
        messages.success(request, msg)
    elif not skipped_admin:
        messages.error(request, 'Failed to delete all selected users')

    return redirect('manage_users')


def handle_single_delete(request, users_ref):
    user_id = request.POST.get('user_id')

    if not user_id:
        messages.warning(request, 'No user selected for deletion')
        return redirect('manage_users')

    try:
        snap = users_ref.document(user_id).get()
        if snap.exists and _is_protected_admin_user(snap.to_dict()):
            messages.error(request, 'Cannot delete admin account')
            return redirect('manage_users')
        from . import customer_admin
        res = customer_admin.delete_customer(db, user_id, auth_module=auth,
                                             is_protected=_is_protected_admin_user)
        messages.success(request, (
            f"Customer deleted and archived: {res['vehicles']} vehicle(s), "
            f"{res['qrs_freed']} QR sticker(s) and {res['smart_tags_freed']} Smart Tag(s) freed."))
    except Exception as e:
        messages.error(request, f'Error deleting user: {str(e)}')
    
    return redirect('manage_users')


def get_message_list(request):
    return [{
        'text': str(message.message) if hasattr(message, 'message') else str(message),
        'class': message.tags or 'info'
    } for message in messages.get_messages(request)]


def check_id_enabled(request, qr_id):
    try:
        # Check if QR code exists and is assigned
        qr_ref = db.collection('qrcodes').document(qr_id)
        qr_doc = qr_ref.get()
        
        if not qr_doc.exists:
            return render(request, 'invalid_qr.html', {'error': 'Invalid QR Code'})
        
        qr_data = qr_doc.to_dict() or {}
        
        # Assigned stickers always open the notify UI. Do not gate on enableIdCheck
        # here — send_notification handles missing owner data, and requiring
        # enableIdCheck caused activate_id ↔ send_notification redirect loops.
        if qr_data.get('isAssigned', False):
            return redirect('send_notification', qr_id=qr_id)

        return redirect('activate_id', qr_id=qr_id)
            
    except Exception as e:
        return render(request, 'error.html', {'error': str(e)})


MULTIPURPOSE_QR_TYPE = 'Smart Tag'

MULTIPURPOSE_CATEGORIES = (
    {
        'id': 'personal',
        'label': 'Personal',
        'title_field': 'fullName',
        'fields': (
            {'key': 'fullName', 'label': 'Full name', 'required': True},
            {'key': 'contactNumber', 'label': 'Mobile number', 'required': True, 'kind': 'phone'},
            {'key': 'city', 'label': 'City', 'required': True},
            {'key': 'emailAddress', 'label': 'Email', 'required': True, 'kind': 'email'},
            {'key': 'note', 'label': 'Message shown after scan', 'required': True, 'kind': 'text'},
        ),
    },
    {
        'id': 'business',
        'label': 'Business',
        'title_field': 'businessName',
        'fields': (
            {'key': 'businessName', 'label': 'Business name', 'required': True},
            {'key': 'fullName', 'label': 'Contact person', 'required': True},
            {'key': 'contactNumber', 'label': 'Mobile number', 'required': True, 'kind': 'phone'},
            {'key': 'city', 'label': 'City', 'required': True},
            {'key': 'emailAddress', 'label': 'Email', 'required': True, 'kind': 'email'},
            {'key': 'address', 'label': 'Address', 'required': True},
            {'key': 'note', 'label': 'Message shown after scan', 'required': True, 'kind': 'text'},
        ),
    },
    {
        'id': 'home',
        'label': 'Home',
        'title_field': 'placeName',
        'fields': (
            {'key': 'placeName', 'label': 'Place name', 'required': True},
            {'key': 'fullName', 'label': 'Contact person', 'required': True},
            {'key': 'contactNumber', 'label': 'Mobile number', 'required': True, 'kind': 'phone'},
            {'key': 'city', 'label': 'City', 'required': True},
            {'key': 'emailAddress', 'label': 'Email', 'required': True, 'kind': 'email'},
            {'key': 'note', 'label': 'Message shown after scan', 'required': True, 'kind': 'text'},
        ),
    },
    {
        'id': 'pet',
        'label': 'Pet',
        'title_field': 'petName',
        'fields': (
            {'key': 'petName', 'label': 'Pet name', 'required': True},
            {'key': 'fullName', 'label': 'Owner name', 'required': True},
            {'key': 'contactNumber', 'label': 'Mobile number', 'required': True, 'kind': 'phone'},
            {'key': 'city', 'label': 'City', 'required': True},
            {'key': 'emailAddress', 'label': 'Email', 'required': True, 'kind': 'email'},
            {'key': 'note', 'label': 'Message shown after scan', 'required': True, 'kind': 'text'},
        ),
    },
    {
        'id': 'item',
        'label': 'Item',
        'title_field': 'itemName',
        'fields': (
            {'key': 'itemName', 'label': 'Item name', 'required': True},
            {'key': 'fullName', 'label': 'Owner name', 'required': True},
            {'key': 'contactNumber', 'label': 'Mobile number', 'required': True, 'kind': 'phone'},
            {'key': 'city', 'label': 'City', 'required': True},
            {'key': 'emailAddress', 'label': 'Email', 'required': True, 'kind': 'email'},
            {'key': 'note', 'label': 'Message shown after scan', 'required': True, 'kind': 'text'},
        ),
    },
)


def parse_multipurpose_links(data):
    """Optional public links. Presets plus owner-created titles. Max 8."""
    links = []
    seen = set()

    def add(title, value):
        title = str(title or '').strip()[:40]
        value = str(value or '').strip()[:200]
        if len(title) < 2 or not value:
            return
        key = title.lower()
        if key in seen or len(links) >= 8:
            return
        seen.add(key)
        links.append({'title': title, 'value': value})

    for key, label in (
        ('instagram', 'Instagram'),
        ('facebook', 'Facebook'),
        ('website', 'Website'),
    ):
        add(label, data.get(key) if data is not None else '')

    titles = data.getlist('linkTitle') if hasattr(data, 'getlist') else []
    values = data.getlist('linkValue') if hasattr(data, 'getlist') else []
    for title, value in zip(titles, values):
        add(title, value)

    raw = data.get('links') if data is not None else None
    if isinstance(raw, str) and raw.strip().startswith('['):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                add(item.get('title'), item.get('value'))
    return links


def multipurpose_link_href(title, value):
    raw = str(value or '').strip()
    lower = raw.lower()
    if not raw or lower.startswith('javascript:') or lower.startswith('data:'):
        return ''
    if lower.startswith('http://') or lower.startswith('https://'):
        return raw
    handle = raw[1:].strip() if raw.startswith('@') else raw
    if not handle or ' ' in handle:
        if str(title or '').strip().lower() == 'website' and '.' in raw:
            return 'https://' + raw
        return ''
    kind = str(title or '').strip().lower()
    if kind == 'instagram':
        return 'https://instagram.com/' + handle
    if kind == 'facebook':
        return 'https://facebook.com/' + handle
    if kind == 'website' or '.' in handle:
        return 'https://' + handle
    return ''


def public_multipurpose_links(data):
    raw = data.get('links') if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    links = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or '').strip()
        value = str(item.get('value') or '').strip()
        if len(title) < 2 or not value:
            continue
        links.append({
            'title': title,
            'value': value,
            'href': multipurpose_link_href(title, value),
        })
        if len(links) >= 8:
            break
    return links


def split_multipurpose_links(links):
    presets = {'instagram': '', 'facebook': '', 'website': ''}
    extras = []
    for item in links or []:
        title = str(item.get('title') or '').strip()
        value = str(item.get('value') or '').strip()
        key = title.lower()
        if key in presets and not presets[key]:
            presets[key] = value
        elif title and value:
            extras.append({'title': title, 'value': value})
    return presets, extras


def _multipurpose_category(category_id):
    wanted = str(category_id or '').strip().lower()
    for category in MULTIPURPOSE_CATEGORIES:
        if category['id'] == wanted:
            return category
    return None


def _multipurpose_document(qr_id):
    try:
        snap = db.collection('multipurpose_qrs').document(qr_id).get()
    except Exception:
        return None
    if snap is None or not snap.exists:
        return None
    data = snap.to_dict() or {}
    if data.get('purpose') != 'multipurpose':
        return None
    return snap


def _multipurpose_unassigned_guard(qr_id):
    snap = _multipurpose_document(qr_id)
    if snap is None:
        return None, JsonResponse({'status': 'error', 'message': 'Invalid QR Code'}, status=404)
    if (snap.to_dict() or {}).get('isAssigned'):
        return None, JsonResponse({
            'status': 'error',
            'message': 'This QR code is already activated.',
        }, status=400)
    return snap, None


@ensure_csrf_cookie
@require_POST
def multipurpose_otp_send(request, qr_id):
    _, err_resp = _multipurpose_unassigned_guard(qr_id)
    if err_resp:
        return err_resp
    phone_e164, err_resp = _activate_id_otp_phone_from_request(request)
    if err_resp:
        return err_resp
    try:
        send_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('multipurpose OTP send failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('multipurpose OTP send request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)
    clear_activate_phone_verified(request, qr_id)
    return JsonResponse({'status': 'success', 'message': 'OTP sent to your mobile number.'})


@ensure_csrf_cookie
@require_POST
def multipurpose_otp_resend(request, qr_id):
    _, err_resp = _multipurpose_unassigned_guard(qr_id)
    if err_resp:
        return err_resp
    phone_e164, err_resp = _activate_id_otp_phone_from_request(request)
    if err_resp:
        return err_resp
    try:
        resend_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('multipurpose OTP resend failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('multipurpose OTP resend request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)
    clear_activate_phone_verified(request, qr_id)
    return JsonResponse({'status': 'success', 'message': 'OTP resent to your mobile number.'})


@ensure_csrf_cookie
@require_POST
def multipurpose_otp_verify(request, qr_id):
    _, err_resp = _multipurpose_unassigned_guard(qr_id)
    if err_resp:
        return err_resp
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid request body'}, status=400)
    phone_raw = data.get('phone') or data.get('contactNumber') or ''
    otp = str(data.get('otp') or '').strip()
    if not otp:
        return JsonResponse({
            'status': 'error',
            'message': 'Enter the verification code.',
            'errors': {'otp': 'This field is required'},
        }, status=400)
    err, phone_e164 = phone_to_msg91_e164(phone_raw)
    if err:
        return JsonResponse({
            'status': 'error',
            'message': err,
            'errors': {'contactNumber': err},
        }, status=400)
    try:
        verify_otp(phone_e164, otp)
    except Msg91OtpError as exc:
        logger.warning('multipurpose OTP verify failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException:
        logger.exception('multipurpose OTP verify request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)
    mark_activate_phone_verified(request, qr_id, phone_e164)
    return JsonResponse({'status': 'success', 'message': 'Mobile number verified.'})


def _activate_multipurpose_payload(request):
    """JSON body, or multipart form when the page uploads photos."""
    content_type = (request.content_type or '').lower()
    if content_type.startswith('multipart/'):
        data = {key: request.POST.get(key) for key in request.POST}
        files = request.FILES.getlist('photos')
        return data, files
    try:
        data = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return None, []
    if not isinstance(data, dict):
        data = {}
    return data, []


def _activate_multipurpose_photos(qr_id, data, files):
    """Up to 5 images, same limit as a vehicle gallery. Returns (urls, error)."""
    from .vehicle_photos import MAX_VEHICLE_PHOTOS, upload_multipurpose_photo_bytes

    urls = []
    raw = data.get('photoUrls') if isinstance(data, dict) else None
    if isinstance(raw, list):
        for item in raw:
            url = str(item or '').strip()
            if url.startswith('https://'):
                urls.append(url)
            if len(urls) >= MAX_VEHICLE_PHOTOS:
                break
    uploads = list(files or [])
    if len(urls) + len(uploads) > MAX_VEHICLE_PHOTOS:
        return [], f'Maximum of {MAX_VEHICLE_PHOTOS} photos allowed.'
    for upload in uploads:
        content_type = (getattr(upload, 'content_type', '') or '').lower()
        if not content_type.startswith('image/'):
            return [], 'Only image files can be uploaded.'
        if getattr(upload, 'size', 0) > 8 * 1024 * 1024:
            return [], 'Each photo must be 8 MB or smaller.'
        try:
            urls.append(upload_multipurpose_photo_bytes(
                qr_id=qr_id,
                content=upload.read(),
                content_type=content_type or 'image/jpeg',
            ))
        except Exception:
            logger.exception('multipurpose photo upload failed')
            return [], 'Could not upload the photo. Please try again.'
    return urls[:MAX_VEHICLE_PHOTOS], None


def _activate_multipurpose_owner(request, qr_id, snap):
    data, photo_files = _activate_multipurpose_payload(request)
    if data is None:
        return JsonResponse({'status': 'error', 'message': 'Invalid request body'}, status=400)

    errors = {}
    category = _multipurpose_category(data.get('category'))
    if category is None:
        errors['category'] = 'Choose what this QR is for'
    else:
        for field in category['fields']:
            value = str(data.get(field['key']) or '').strip()
            if field['key'] == 'note':
                if len(value) < 2:
                    errors['note'] = 'Enter the message people will see after scanning'
                else:
                    data['note'] = value[:500]
                continue
            if field.get('required') and not value:
                errors[field['key']] = 'This field is required'
            elif value:
                data[field['key']] = value
    if data.get('emailAddress'):
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email
        try:
            validate_email(data['emailAddress'])
        except ValidationError:
            errors['emailAddress'] = 'Enter a valid email address'
    cn_err, cn_canon = activate_id_normalize_contact(data.get('contactNumber', ''))
    if cn_err:
        errors['contactNumber'] = cn_err
    else:
        data['contactNumber'] = cn_canon
        if not is_activate_phone_verified(request, qr_id, cn_canon):
            errors['contactNumber'] = (
                'Please verify your mobile number with the OTP sent to your phone.'
            )
    if category is not None:
        title_value = str(data.get(category['title_field']) or '').strip()
        if len(title_value) < 2:
            errors[category['title_field']] = 'Enter at least 2 characters'
    if errors:
        return JsonResponse({
            'status': 'error',
            'message': 'Please correct the errors',
            'errors': errors,
        }, status=400)

    auth_user = None
    is_new_user = False
    try:
        digits = normalize_phone_number(data.get('contactNumber'))
        title_key = category['title_field']
        title = str(data.get(title_key) or '').strip()[:80]
        note = str(data.get('note') or '').strip()[:500]
        photo_urls, photo_err = _activate_multipurpose_photos(qr_id, data, photo_files)
        if photo_err:
            return JsonResponse({'status': 'error', 'message': photo_err}, status=400)
        from .multipurpose_admin import find_user_by_registered_email
        email = str(data.get('emailAddress') or '').strip()
        user_id, user_data = find_user_by_registered_email(email)
        if user_id:
            stored_digits = normalize_phone_number((user_data or {}).get('contactNumber', ''))
            submitted_digits = normalize_phone_number(data.get('contactNumber', ''))
            if stored_digits and submitted_digits and stored_digits != submitted_digits:
                return JsonResponse({
                    'status': 'error',
                    'message': 'This email is already registered',
                    'errors': {
                        'emailAddress': (
                            'This email is already registered. Enter the mobile number linked to this account.'
                        ),
                    },
                }, status=400)
            registered_email = str(
                (user_data or {}).get('emailAddress') or email
            ).strip()
        else:
            try:
                auth.get_user_by_email(email)
                auth_exists = True
            except auth.UserNotFoundError:
                auth_exists = False
            except Exception:
                auth_exists = False
            if auth_exists:
                return JsonResponse({
                    'status': 'error',
                    'message': 'Account exists but data is incomplete. Please contact support.',
                    'errors': {'emailAddress': 'Account issue detected'},
                }, status=400)
            password = generate_random_password(12)
            try:
                auth_user, password, is_new_user = create_or_update_firebase_user(
                    email=email,
                    full_name=data.get('fullName') or '',
                    password=password,
                )
            except Exception as exc:
                logger.exception('Smart Tag Firebase Auth user creation failed')
                return JsonResponse({
                    'status': 'error',
                    'message': f'Failed to create account: {exc}',
                }, status=500)
            user_id = auth_user.uid
            registered_email = email
            db.collection('users').document(user_id).set({
                'id': user_id,
                'fullName': data.get('fullName'),
                'contactNumber': data.get('contactNumber'),
                'city': data.get('city'),
                'emailAddress': email,
                'enableIdCheck': True,
                'createdAt': firestore.SERVER_TIMESTAMP,
                'profilePicture': 'default_profile.png',
                'roleId': 0,
                'mustChangePassword': False,
                'fcmToken': '',
                'adminAddedUser': False,
            })
            try:
                send_welcome_email_for_id(
                    email=email,
                    name=data.get('fullName') or '',
                    password=password,
                )
            except Exception as mail_exc:
                logger.warning('Welcome email failed for %s: %s', email, mail_exc)
        data['emailAddress'] = registered_email

        details = {}
        for field in category['fields']:
            key = field['key']
            if key in ('contactNumber', 'note'):
                continue
            value = str(data.get(key) or '').strip()
            if value:
                details[key] = value[:200]
        link_source = request.POST if (request.content_type or '').lower().startswith('multipart/') else data
        update = {
            'qrType': MULTIPURPOSE_QR_TYPE,
            'purpose': 'multipurpose',
            'category': category['id'],
            'categoryLabel': category['label'],
            'title': title,
            'isAssigned': True,
            'userID': user_id,
            'ownerEmail': registered_email,
            'contactNumber': digits,
            'ownerFullName': str(data.get('fullName') or '').strip()[:80],
            'details': details,
            'assignedAt': firestore.SERVER_TIMESTAMP,
            'note': note,
            'photoUrls': photo_urls,
            'links': parse_multipurpose_links(link_source),
        }
        snap.reference.update(update)
        clear_activate_phone_verified(request, qr_id)
        return JsonResponse({
            'status': 'success',
            'message': (
                'Smart Tag activated. We emailed your login password.'
                if is_new_user
                else 'Smart Tag activated.'
            ),
            'redirect_url': reverse('multipurpose_qr_scan', args=[qr_id]),
            'is_new_user': is_new_user,
        })
    except Exception as exc:
        logger.exception('multipurpose activation failed')
        if auth_user is not None and is_new_user:
            try:
                auth.delete_user(auth_user.uid)
            except Exception:
                logger.warning('Failed to cleanup Smart Tag auth user', exc_info=True)
        return JsonResponse({
            'status': 'error',
            'message': f'Activation failed: {exc}',
        }, status=500)


MULTIPURPOSE_CALL_BRIDGE_PURPOSE = 'multipurpose_call_bridge'


_MULTIPURPOSE_PROMPTS = {
    'personal': ('Say hello', 'I need a hand', 'This is urgent'),
    'business': ('I have a question', 'I want to visit', 'About an order'),
    'home': ('I am here', 'Delivery at the door', 'Someone needs help'),
    'pet': ('I found them', 'They are safe with me', 'Please call back'),
    'item': ('I found this', 'It is safe with me', 'Where should I leave it?'),
}

_MULTIPURPOSE_INTRO = {
    'personal': 'A personal tag. The mobile number stays private.',
    'business': 'A business tag. Reach them without seeing the number.',
    'home': 'A home tag for this place.',
    'pet': 'Found this pet? Tell the owner. Their number stays hidden.',
    'item': 'This item has an owner. The number stays hidden.',
}


def _multipurpose_public_card(data):
    """What a scanner may see. Never includes the mobile number or email."""
    category = str(data.get('category') or 'personal')
    details = data.get('details') if isinstance(data.get('details'), dict) else {}
    facts = []
    if category == 'business':
        person = str(details.get('fullName') or data.get('ownerFullName') or '').strip()
        if person:
            facts.append({'label': 'Contact', 'value': person})
        address = str(details.get('address') or '').strip()
        if address:
            facts.append({'label': 'Address', 'value': address})
    city = str(details.get('city') or '').strip()
    if city:
        facts.append({'label': 'City', 'value': city})
    return {
        'intro': _MULTIPURPOSE_INTRO.get(category, _MULTIPURPOSE_INTRO['personal']),
        'prompts': list(_MULTIPURPOSE_PROMPTS.get(category, _MULTIPURPOSE_PROMPTS['personal'])),
        'facts': facts,
        'links': public_multipurpose_links(data),
    }


def _record_multipurpose_scan(request, snap):
    """Count one scan per browser session. Stored only on the multipurpose document."""
    key = f'mp_seen_{snap.id}'
    if request.session.get(key):
        return
    request.session[key] = True
    try:
        snap.reference.update({
            'scanCount': firestore.Increment(1),
            'lastScannedAt': firestore.SERVER_TIMESTAMP,
        })
    except Exception:
        logger.exception('multipurpose scan count failed')


def _smart_tag_owner_controls(owner_id):
    """App toggles for a Smart Tag owner. Vehicle settings are not included."""
    from .scanner_contact_prefs import (
        merge_user_scanner_subdocuments,
        scanner_effective_channels_now,
        scanner_pref_merged_dict,
        scanner_user_app_prefs_from_merged,
    )
    from .owner_live_status import parse_owner_live_status

    off = {
        'voice': False,
        'sms': False,
        'push': False,
        'push_pref': False,
        'call_note': 'The owner turned off voice calls in the app.',
        'sms_note': 'The owner turned off messages in the app.',
        'push_note': 'The owner turned off push notifications in the app.',
        'token': '',
    }
    owner_id = str(owner_id or '').strip()
    if not owner_id:
        return off
    user_ref = db.collection('users').document(owner_id)
    try:
        snap = user_ref.get()
    except Exception:
        logger.exception('Smart Tag owner settings lookup failed')
        return off
    if not snap.exists:
        return off
    user_data = merge_user_scanner_subdocuments(db, user_ref, snap.to_dict() or {})
    merged = scanner_pref_merged_dict(user_data, None)
    app_prefs = scanner_user_app_prefs_from_merged(merged)
    channels = scanner_effective_channels_now(user_data, None)
    live = parse_owner_live_status(user_data)
    token = str(user_data.get('fcmToken') or '').strip()
    voice_pref = bool(channels['voice'] and app_prefs['owner_call_allowed'])
    voice = bool(voice_pref and live.get('allows_owner_call', True))
    sms = bool(channels['sms'] and app_prefs['owner_sms_allowed'])
    push_pref = bool(channels['push'] and app_prefs['push_allowed'])
    if not voice_pref:
        call_note = 'The owner turned off voice calls in the app.'
    elif not live.get('allows_owner_call', True):
        call_note = 'The owner isn’t available for calls right now.'
    else:
        call_note = 'Call through SudoTag'
    if sms:
        sms_note = 'Send the text above by SMS'
    else:
        sms_note = 'The owner turned off messages in the app.'
    if not push_pref:
        push_note = 'The owner turned off push notifications in the app.'
    elif not token:
        push_note = 'Push isn’t available on this account yet.'
    else:
        push_note = 'Alert the SudoTag app'
    return {
        'voice': voice,
        'sms': sms,
        'push': bool(push_pref and token),
        'push_pref': push_pref,
        'call_note': call_note,
        'sms_note': sms_note,
        'push_note': push_note,
        'token': token,
    }


@ensure_csrf_cookie
def multipurpose_qr_scan(request, qr_id):
    """Scan page for multipurpose QRs. Unassigned codes activate here first."""
    snap = _multipurpose_document(qr_id)
    if snap is None:
        return render(request, 'multipurpose_scan.html', {'missing': True})
    data = snap.to_dict() or {}
    if not data.get('isAssigned'):
        if request.method == 'POST' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            fresh, err_resp = _multipurpose_unassigned_guard(qr_id)
            if err_resp:
                return err_resp
            return _activate_multipurpose_owner(request, qr_id, fresh)
        return render(request, 'multipurpose_activate.html', {
            'qr_id': qr_id,
            'title': 'Smart Tag',
            'categories': MULTIPURPOSE_CATEGORIES,
        })
    from .vehicle_photos import parse_photo_urls
    paused = bool(data.get('contactPaused'))
    controls = _smart_tag_owner_controls(data.get('userID'))
    has_phone = bool(normalize_phone_number(data.get('contactNumber'))) and not paused
    _record_multipurpose_scan(request, snap)
    return render(request, 'multipurpose_scan.html', {
        'missing': False,
        'title': data.get('title') or 'SudoTag',
        'note': data.get('note') or '',
        'category': str(data.get('category') or ''),
        'category_label': str(data.get('categoryLabel') or 'Smart Tag'),
        'public_card': _multipurpose_public_card(data),
        'photo_urls': parse_photo_urls(data),
        'paused': paused,
        'qr_id': qr_id,
        'can_call': has_phone and controls['voice'],
        'can_sms': has_phone and controls['sms'],
        'can_push': (not paused) and controls['push'],
        'call_note': controls['call_note'],
        'sms_note': controls['sms_note'],
        'push_note': controls['push_note'],
        'call_did': CALL_ROUTING_EXPECTED_DID,
        'call_destination': normalize_phone_number(data.get('contactNumber')) or '',
        'register_url': reverse('register_call_destination'),
        'contact_url': f'/admin/mp/{qr_id}/contact/',
    })


@csrf_exempt
@require_POST
def multipurpose_qr_contact(request, qr_id):
    """SMS or push for a multipurpose QR. Does not use the vehicle notify flow."""
    try:
        snap = db.collection('multipurpose_qrs').document(qr_id).get()
    except Exception:
        snap = None
    data = snap.to_dict() if snap is not None and snap.exists else None
    if not data or data.get('purpose') != 'multipurpose' or not data.get('isAssigned'):
        return JsonResponse({'status': 'error', 'message': 'This QR is not a Smart Tag.'}, status=404)
    if data.get('contactPaused'):
        return JsonResponse({'status': 'error', 'message': 'This tag is paused.'}, status=403)
    controls = _smart_tag_owner_controls(data.get('userID'))
    digits = normalize_phone_number(data.get('contactNumber'))
    try:
        body = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    method = str(body.get('method') or '').strip().lower()
    from scan_security.service import observe_contact, phone_gate  # logging never raises
    observe_contact(request, qr_id, 'mp_' + (method or 'unknown'))
    if method == 'sms':
        _pv = phone_gate(request, qr_id, 'mp_sms')
        if _pv is not None:
            return _pv
    message = str(body.get('message') or data.get('note') or '').strip()
    if not message:
        message = f"Someone scanned your SudoTag: {data.get('title') or 'Smart Tag'}"
    message = message[:200]
    if method == 'sms':
        if not controls['sms']:
            return JsonResponse(
                {'status': 'error', 'message': controls['sms_note']},
                status=403,
            )
        if not digits:
            return JsonResponse(
                {'status': 'error', 'message': 'No contact number is saved on this QR.'},
                status=400,
            )
        from .msg91_vehicle_sms import send_vehicle_issue_sms
        result = send_vehicle_issue_sms(digits_10=digits, message=message)
        if not result.get('ok'):
            return JsonResponse(
                {'status': 'error', 'message': 'Message could not be sent. Try again.'},
                status=502,
            )
        return JsonResponse({'status': 'ok', 'message': 'Message sent.'})
    if method == 'push':
        if not controls['push_pref']:
            return JsonResponse(
                {'status': 'error', 'message': controls['push_note']},
                status=403,
            )
        user_doc = None
        owner_id = str(data.get('userID') or '').strip()
        if owner_id:
            try:
                owner_snap = db.collection('users').document(owner_id).get()
            except Exception:
                owner_snap = None
            if owner_snap is not None and owner_snap.exists:
                user_doc = owner_snap
        if user_doc is None:
            try:
                matches = list(
                    db.collection('users')
                    .where(filter=FieldFilter('contactNumber', 'in', [digits, '+91' + digits]))
                    .limit(1)
                    .stream()
                )
                user_doc = matches[0] if matches else None
            except Exception:
                user_doc = None
        if user_doc is None:
            return JsonResponse(
                {
                    'status': 'error',
                    'message': 'No SudoTag app account uses this mobile, so push cannot be delivered.',
                },
                status=400,
            )
        user_data = user_doc.to_dict() or {}
        tokens = []
        seen = set()
        user_token = str(user_data.get('fcmToken') or '').strip()
        if user_token:
            tokens.append(user_token)
            seen.add(user_token)
        try:
            vehicle_snaps = (
                db.collection('vehicles')
                .where(filter=FieldFilter('ownerId', '==', user_doc.id))
                .limit(8)
                .stream()
            )
            for vehicle_snap in vehicle_snaps:
                vehicle_token = str((vehicle_snap.to_dict() or {}).get('fcmToken') or '').strip()
                if vehicle_token and vehicle_token not in seen:
                    seen.add(vehicle_token)
                    tokens.append(vehicle_token)
        except Exception:
            logger.warning('multipurpose push vehicle token lookup failed', exc_info=True)
        if not tokens:
            return JsonResponse(
                {'status': 'error', 'message': 'This account has no app notification token yet.'},
                status=400,
            )
        from .fcm_push import send_push_to_tokens
        title = str(data.get('title') or 'SudoTag')[:80]
        push_result = send_push_to_tokens(
            db,
            user_id=user_doc.id,
            tokens=tokens,
            title=title,
            body=message,
            data={
                'qrId': str(qr_id),
                'notificationType': 'multipurpose_alert',
                'type': 'multipurpose_alert',
            },
            store_inbox=True,
        )
        if not push_result.get('success_count'):
            return JsonResponse(
                {'status': 'error', 'message': 'Push notification could not be delivered.'},
                status=502,
            )
        return JsonResponse({'status': 'ok', 'message': 'Push notification sent.'})
    return JsonResponse({'status': 'error', 'message': 'Choose message or push.'}, status=400)


@ensure_csrf_cookie
@require_POST
def public_lookup_vehicle(request):
    """
    Public landing helper: plate number or scanned QR text → notify URL.
    Does not expose owner phone / contact details.
    """
    from .public_vehicle_lookup import (
        activate_url_for_qr,
        extract_qr_id_from_scan,
        extract_smart_tag_id_from_scan,
        lookup_vehicle_by_plate,
        notify_final_url_for_qr,
        normalize_registration,
        resolve_qr_for_notify,
        smart_tag_url,
    )

    try:
        if request.content_type and 'application/json' in request.content_type:
            payload = json.loads(request.body or b'{}')
        else:
            payload = request.POST
    except (json.JSONDecodeError, TypeError):
        payload = {}

    if not isinstance(payload, dict):
        payload = {}

    mode = str(payload.get('mode') or 'plate').strip().lower()
    try:
        if mode in ('qr', 'scan', 'qr_scan'):
            raw = str(payload.get('qr') or payload.get('scan') or payload.get('value') or '')

            def _smart_tag_response(tag_id):
                url = smart_tag_url(tag_id, request)
                return JsonResponse({
                    'status': 'success',
                    'qr_id': tag_id,
                    'kind': 'smart_tag',
                    'isAssigned': True,
                    'activated': True,
                    'next': 'smart_tag',
                    'redirect_url': url,
                    'notify_url': url,
                    'activate_url': '',
                })

            smart_id = extract_smart_tag_id_from_scan(raw)
            if smart_id:
                if not db.collection('multipurpose_qrs').document(smart_id).get().exists:
                    return JsonResponse({
                        'status': 'error',
                        'error_type': 'invalid_qr',
                        'message': 'This QR code is not valid.',
                    }, status=404)
                # The Smart Tag page itself handles both activation and contact.
                return _smart_tag_response(smart_id)

            qr_id = extract_qr_id_from_scan(raw)
            if not qr_id:
                return JsonResponse(
                    {
                        'status': 'error',
                        'error_type': 'invalid_qr',
                        'message': 'Could not read a SudoTag QR from that scan. Try again.',
                    },
                    status=400,
                )
            info = resolve_qr_for_notify(db, qr_id)
            if (
                (not info or not info.get('exists'))
                and db.collection('multipurpose_qrs').document(qr_id).get().exists
            ):
                return _smart_tag_response(qr_id)
            if not info or not info.get('exists'):
                return JsonResponse(
                    {
                        'status': 'error',
                        'error_type': 'invalid_qr',
                        'message': 'This QR code is not valid.',
                    },
                    status=404,
                )

            is_assigned = bool(info.get('isAssigned'))
            if not is_assigned:
                activate_url = activate_url_for_qr(qr_id, request)
                return JsonResponse(
                    {
                        'status': 'success',
                        'qr_id': qr_id,
                        'isAssigned': False,
                        'activated': False,
                        'next': 'activate',
                        'activate_url': activate_url,
                        'redirect_url': activate_url,
                        # Keep notify_url empty so clients do not open notify for inactive QRs
                        'notify_url': '',
                        'message': 'This QR is not activated yet. Opening activation…',
                    }
                )

            linked_vehicle = str(info.get('vehicleID') or '').strip()
            if not linked_vehicle or not db.collection('vehicles').document(linked_vehicle).get().exists:
                return JsonResponse(
                    {
                        'status': 'error',
                        'error_type': 'not_linked',
                        'message': (
                            'This sticker is not linked to a vehicle right now. '
                            'If it is yours, contact SudoTag support.'
                        ),
                    },
                    status=404,
                )

            notify_url = notify_final_url_for_qr(qr_id, request)
            return JsonResponse(
                {
                    'status': 'success',
                    'qr_id': qr_id,
                    'isAssigned': True,
                    'activated': True,
                    'next': 'notify',
                    'notify_url': notify_url,
                    'redirect_url': notify_url,
                    'activate_url': '',
                }
            )

        plate = normalize_registration(
            payload.get('plate') or payload.get('registrationNumber') or payload.get('value') or ''
        )
        if len(plate) < 6:
            return JsonResponse(
                {
                    'status': 'error',
                    'error_type': 'plate_too_short',
                    'message': 'Enter the full vehicle registration number (at least 6 characters).',
                },
                status=400,
            )
        hit = lookup_vehicle_by_plate(db, plate)
        if not hit:
            return JsonResponse(
                {
                    'status': 'error',
                    'error_type': 'not_found',
                    'message': (
                        'No activated SudoTag vehicle found for that registration. '
                        'Check the plate and try again.'
                    ),
                },
                status=404,
            )
        notify_url = notify_final_url_for_qr(hit['qr_id'], request)
        return JsonResponse(
            {
                'status': 'success',
                'qr_id': hit['qr_id'],
                'isAssigned': True,
                'activated': True,
                'next': 'notify',
                'notify_url': notify_url,
                'redirect_url': notify_url,
                'registrationNumber': hit.get('registrationNumber') or plate,
                'make': hit.get('make') or '',
                'model': hit.get('model') or '',
                'primaryPhotoUrl': hit.get('primaryPhotoUrl') or '',
            }
        )
    except Exception as exc:
        logger.exception('public_lookup_vehicle failed: %s', exc)
        return JsonResponse(
            {
                'status': 'error',
                'error_type': 'server_error',
                'message': 'Lookup failed. Please try again.',
            },
            status=500,
        )


def send_welcome_email_for_id(email, name, password):
    subject = 'Welcome to SudoTag - your account is ready'
    
    html_message = render_to_string('welcome_email_register.html', {
        'name': name,
        'email': email,
        'password': password,
        'login_url': 'https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB',
        'support_email': settings.SUPPORT_EMAIL
    })
    
    plain_message = f"""
    Welcome to Sudo, {name}!
    
    Your account has been successfully created. Here are your login details:
    
    Email: {email}
    Password: {password}
    
    Please login at: https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB
    
    We recommend changing your password after first login.
    
    If you have any questions, please contact our support team at {settings.SUPPORT_EMAIL}.
    
    Thank you,
    The Sudo Team
    """
    
    send_mail(
        subject=subject,
        message=plain_message,
        html_message=html_message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        fail_silently=False
    )

def send_vehicle_registration_email(email, name, vehicle_data):
    subject = 'Your vehicle is registered with SudoTag'
    
    html_message = render_to_string('vehicle_registration.html', {
        'name': name,
        'email': email,
        'make': vehicle_data['make'],
        'model': vehicle_data['model'],
        'registrationNumber': vehicle_data['registrationNumber'],
        'vehicleType': vehicle_data['vehicleType'],
        'yearOfManufacturing': vehicle_data.get('yearOfManufacturing', ''),
        'support_email': settings.SUPPORT_EMAIL
    })
    
    year_line = ''
    yom = vehicle_data.get('yearOfManufacturing')
    if yom:
        year_line = f"\n    Year of Manufacturing: {yom}"
    
    plain_message = f"""
    Hello {name},
    
    Your vehicle has been successfully registered with Sudo:
    
    Make: {vehicle_data['make']}
    Model: {vehicle_data['model']}
    Registration: {vehicle_data['registrationNumber']}
    Type: {vehicle_data['vehicleType']}{year_line}
    
    Your QR code is now active and can be scanned by others to contact you about your vehicle.
    
    If you have any questions, please contact our support team at {settings.SUPPORT_EMAIL}.
    
    Thank you,
    The Sudo Team
    """
    
    send_mail(
        subject=subject,
        message=plain_message,
        html_message=html_message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        fail_silently=False
    )

def _activate_id_qr_guard(qr_id):
    """Return (qr_doc, None) or (None, JsonResponse error)."""
    qr_ref = db.collection('qrcodes').document(qr_id)
    qr_doc = qr_ref.get()
    if not qr_doc.exists:
        return None, JsonResponse({'status': 'error', 'message': 'Invalid QR Code'}, status=404)
    if (qr_doc.to_dict() or {}).get('isAssigned', False):
        return None, JsonResponse({
            'status': 'error',
            'error_type': 'already_activated',
            'message': 'This QR code is already activated.',
            'redirect_url': reverse('send_notification', args=[qr_id]),
        }, status=400)
    return qr_doc, None


class QrAlreadyAssigned(Exception):
    """The QR was claimed by someone else between the page load and the claim."""


def _activate_id_claim_qr(qr_ref, vehicle_ref, vehicle_data, user_id, user_updates=None):
    """
    Atomically: confirm the QR is still free, create the vehicle, mark the QR assigned,
    and (when given) apply `user_updates` to users/{user_id} — e.g. the vehicle count.
    Raises QrAlreadyAssigned if another activation got there first.
    """
    user_ref = db.collection('users').document(user_id) if user_updates else None

    @_transactional
    def _claim(transaction):
        snap = qr_ref.get(transaction=transaction)
        if not snap.exists or (snap.to_dict() or {}).get('isAssigned'):
            raise QrAlreadyAssigned()
        transaction.set(vehicle_ref, vehicle_data)
        transaction.update(qr_ref, {
            'isAssigned': True,
            'vehicleID': vehicle_ref.id,
            'userID': user_id,
            'assignedAt': firestore.SERVER_TIMESTAMP,
        })
        if user_ref is not None:
            transaction.update(user_ref, user_updates)

    _claim(db.transaction())


# Account kinds for an OTP-verified activation email.
ACCOUNT_EXISTING = 'existing'      # Firebase login + users/ profile
ACCOUNT_RESTORABLE = 'restorable'  # users/ profile whose login was deleted
ACCOUNT_INCOMPLETE = 'incomplete'  # Firebase login without a users/ profile
ACCOUNT_NEW = 'new'


def _activation_account_lookup(email, email_as_typed=''):
    """
    Resolve the SudoTag account behind an email the customer has already verified.

    Returns {kind, user_id, profile, auth_user, vehicles}. The Firebase uid (the
    users/ document id) — not the email — is what vehicles are linked to.
    Errors other than "no such login" propagate so a transient Firebase failure
    can never be mistaken for "new customer" and create a duplicate account.
    """
    profile_snap = None
    # Older user docs may store the email with its original casing.
    for variant in dict.fromkeys([email, email_as_typed]):
        if not variant:
            continue
        rows = db.collection('users').where(
            filter=FieldFilter('emailAddress', '==', variant)
        ).limit(1).get()
        if rows:
            profile_snap = rows[0]
            break

    try:
        auth_user = auth.get_user_by_email(email)
    except auth.UserNotFoundError:
        auth_user = None

    if auth_user is not None and profile_snap is None:
        snap = db.collection('users').document(auth_user.uid).get()
        if snap.exists:
            profile_snap = snap

    if profile_snap is not None:
        kind = ACCOUNT_EXISTING if auth_user is not None else ACCOUNT_RESTORABLE
        user_id = profile_snap.id
    elif auth_user is not None:
        kind, user_id = ACCOUNT_INCOMPLETE, auth_user.uid
    else:
        kind, user_id = ACCOUNT_NEW, None

    vehicles = []
    if user_id:
        vehicles = list(
            db.collection('vehicles')
            .where(filter=FieldFilter('ownerId', '==', user_id))
            .stream()
        )
    return {
        'kind': kind,
        'user_id': user_id,
        'profile': (profile_snap.to_dict() or {}) if profile_snap is not None else {},
        'auth_user': auth_user,
        'vehicles': vehicles,
    }


def _account_summary(account, email, qr_id):
    """What the activation page may show once the email is verified."""
    kind = account['kind']
    return {
        'exists': kind != ACCOUNT_NEW,
        'needsDetails': kind in (ACCOUNT_NEW, ACCOUNT_INCOMPLETE),
        'email': email,
        'vehicleCount': len(account['vehicles']),
        'qrId': qr_id,
    }


def _mark_auth_email_verified(uid):
    """The customer just proved this inbox with an OTP; reflect that on the login."""
    try:
        auth.update_user(uid, email_verified=True)
    except Exception as exc:
        logger.warning('Could not mark email verified for %s: %s', uid, exc)


def _activate_id_json_body(request):
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _activate_id_valid_email(raw):
    """(error, email_lower, email_as_typed)."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    typed = str(raw or '').strip()
    email = email_otp.normalize_email(typed)
    if not email:
        return 'Enter your email address.', None, None
    try:
        validate_email(email)
    except ValidationError:
        return 'Enter a valid email address.', None, None
    return None, email, typed


@ensure_csrf_cookie
@require_POST
def activate_id_email_send(request, qr_id):
    """
    Email a 6-digit code. The response is identical whether or not an account
    exists for the address, so this endpoint cannot be used to probe accounts.
    """
    _, err_resp = _activate_id_qr_guard(qr_id)
    if err_resp:
        return err_resp
    data = _activate_id_json_body(request)
    if data is None:
        return JsonResponse({'status': 'error', 'message': 'Invalid request body'}, status=400)
    err, email, _typed = _activate_id_valid_email(data.get('email'))
    if err:
        return JsonResponse(
            {'status': 'error', 'message': err, 'errors': {'email': err}}, status=400,
        )
    dummy = email_otp.dummy_code()
    if dummy:
        # Local test mode: fixed code, no email sent.
        email_otp.issue_code(email, qr_id, email_otp.client_ip(request), fixed_code=dummy)
        email_otp.clear_verified(request, qr_id)
        logger.warning('Dummy email OTP mode: code for %s on %s is %s', email, qr_id, dummy)
        return JsonResponse({
            'status': 'success',
            'message': 'Test mode: no email sent.',
            'masked_email': email_otp.mask_email(email),
            'resend_in': email_otp.RESEND_COOLDOWN_SECONDS,
            'code_length': email_otp.OTP_LENGTH,
            'test_code': dummy,
        })
    try:
        code = email_otp.issue_code(email, qr_id, email_otp.client_ip(request))
    except email_otp.EmailOtpError as exc:
        return JsonResponse({
            'status': 'error',
            'error_type': 'rate_limited',
            'message': str(exc),
            'retry_after': exc.retry_after,
        }, status=429)
    try:
        email_otp.send_code_email(email, code)
    except smtplib.SMTPRecipientsRefused:
        # The mail server refused this address: the customer can fix it.
        email_otp.discard_latest_code(email, qr_id)
        return JsonResponse({
            'status': 'error',
            'message': 'This email address could not receive mail. Check it and try again.',
            'errors': {'email': 'Check this email address.'},
        }, status=400)
    except Exception as exc:
        # Our side (SMTP login, network, Gmail limits) — not the customer's address.
        if isinstance(exc, smtplib.SMTPAuthenticationError) or 'BadCredentials' in str(exc):
            logger.error(
                'activate_id email OTP: SMTP login rejected — update EMAIL_HOST_PASSWORD '
                '(Gmail App Password) in .env'
            )
        else:
            logger.exception('activate_id email OTP delivery failed')
        # Never report "sent" when it wasn't: the live site also runs with DEBUG on.
        # For local testing without email use ACTIVATION_DUMMY_EMAIL_OTP instead.
        email_otp.discard_latest_code(email, qr_id)
        return JsonResponse({
            'status': 'error',
            'message': "We couldn't send your verification code right now. Please try again in a few minutes.",
        }, status=503)
    email_otp.clear_verified(request, qr_id)
    return JsonResponse({
        'status': 'success',
        'message': 'Verification code sent.',
        'masked_email': email_otp.mask_email(email),
        'resend_in': email_otp.RESEND_COOLDOWN_SECONDS,
        'code_length': email_otp.OTP_LENGTH,
    })


@ensure_csrf_cookie
@require_POST
def activate_id_email_verify(request, qr_id):
    """
    Check the emailed code; on success bind the email to this session + QR and
    only then report whether it belongs to an existing SudoTag account.
    Posting just {email} again after a success re-reads the account (retry path).
    """
    _, err_resp = _activate_id_qr_guard(qr_id)
    if err_resp:
        return err_resp
    data = _activate_id_json_body(request)
    if data is None:
        return JsonResponse({'status': 'error', 'message': 'Invalid request body'}, status=400)
    err, email, typed = _activate_id_valid_email(data.get('email'))
    if err:
        return JsonResponse(
            {'status': 'error', 'message': err, 'errors': {'email': err}}, status=400,
        )
    otp = str(data.get('otp') or '').strip()
    already_verified = email_otp.verified_email(request, qr_id)[0] == email
    if otp or not already_verified:
        try:
            email_otp.check_code(email, qr_id, otp)
        except email_otp.EmailOtpError as exc:
            return JsonResponse({
                'status': 'error',
                'message': str(exc),
                'errors': {'otp': str(exc)},
            }, status=400)
        email_otp.mark_verified(request, qr_id, email, typed)

    try:
        account = _activation_account_lookup(email, typed)
    except Exception:
        logger.exception('activate_id account lookup failed')
        return JsonResponse({
            'status': 'error',
            'error_type': 'lookup_failed',
            'message': 'Your email is verified, but we could not load your account. Please try again.',
        }, status=503)
    return JsonResponse({
        'status': 'success',
        'message': 'Email verified.',
        'account': _account_summary(account, email, qr_id),
    })


def _recreate_login_for_profile(user_id, email, full_name):
    """
    Create a Firebase Auth login whose uid is the existing profile's document id,
    so vehicles/QRs that reference that id keep working. Returns (user, password).
    """
    password = generate_random_password(12)
    auth_user = auth.create_user(
        uid=user_id,
        email=email,
        password=password,
        display_name=(full_name or '').strip() or None,
        email_verified=False,
        disabled=False,
    )
    logger.info('Recreated missing Firebase Auth login for profile %s', user_id)
    return auth_user, password


def _send_activation_emails(email, name, vehicle_data, temp_password):
    if temp_password:
        try:
            send_welcome_email_for_id(email=email, name=name, password=temp_password)
        except Exception as exc:
            logger.warning('Welcome email failed for %s: %s', email, exc)
    try:
        send_vehicle_registration_email(email=email, name=name, vehicle_data=vehicle_data)
    except Exception as exc:
        logger.warning('Vehicle registration email failed for %s: %s', email, exc)


def _activate_id_send_emails_async(email, name, vehicle_data, temp_password):
    """Send activation emails after the response; never raises."""
    import threading

    vehicle_snapshot = {
        k: v for k, v in vehicle_data.items() if v is not firestore.SERVER_TIMESTAMP
    }
    if getattr(settings, 'ACTIVATION_EMAILS_SYNC', False):
        _send_activation_emails(email, name, vehicle_snapshot, temp_password)
        return
    threading.Thread(
        target=_send_activation_emails,
        args=(email, name, vehicle_snapshot, temp_password),
        daemon=True,
    ).start()


def _activate_id_rollback_new_user(auth_user, user_id, is_new_user, delete_profile=True):
    """
    Undo what this activation request created: the login (only when is_new_user)
    and the profile doc (only when delete_profile — i.e. this request wrote it).
    An existing customer's login and profile are never touched.
    """
    if is_new_user and auth_user is not None:
        try:
            auth.delete_user(auth_user.uid)
        except Exception as exc:
            logger.warning('Failed to cleanup auth user %s: %s', auth_user.uid, exc)
    if user_id and delete_profile:
        try:
            db.collection('users').document(user_id).delete()
        except Exception as exc:
            logger.warning('Failed to cleanup user doc %s: %s', user_id, exc)


def _activate_id_otp_phone_from_request(request):
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return None, JsonResponse({
            'status': 'error',
            'message': 'Invalid request body',
        }, status=400)
    phone_raw = data.get('phone') or data.get('contactNumber') or ''
    err, phone_e164 = phone_to_msg91_e164(phone_raw)
    if err:
        return None, JsonResponse({
            'status': 'error',
            'message': err,
            'errors': {'contactNumber': err},
        }, status=400)
    return phone_e164, None


@ensure_csrf_cookie
@require_POST
def activate_id_otp_send(request, qr_id):
    _, err_resp = _activate_id_qr_guard(qr_id)
    if err_resp:
        return err_resp
    phone_e164, err_resp = _activate_id_otp_phone_from_request(request)
    if err_resp:
        return err_resp
    try:
        send_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('activate_id OTP send failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException as exc:
        logger.exception('activate_id OTP send request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)
    clear_activate_phone_verified(request, qr_id)
    return JsonResponse({'status': 'success', 'message': 'OTP sent to your mobile number.'})


@ensure_csrf_cookie
@require_POST
def activate_id_otp_resend(request, qr_id):
    _, err_resp = _activate_id_qr_guard(qr_id)
    if err_resp:
        return err_resp
    phone_e164, err_resp = _activate_id_otp_phone_from_request(request)
    if err_resp:
        return err_resp
    try:
        resend_otp(phone_e164)
    except Msg91OtpError as exc:
        logger.warning('activate_id OTP resend failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException as exc:
        logger.exception('activate_id OTP resend request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)
    clear_activate_phone_verified(request, qr_id)
    return JsonResponse({'status': 'success', 'message': 'OTP resent to your mobile number.'})


@ensure_csrf_cookie
@require_POST
def activate_id_otp_verify(request, qr_id):
    _, err_resp = _activate_id_qr_guard(qr_id)
    if err_resp:
        return err_resp
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({
            'status': 'error',
            'message': 'Invalid request body',
        }, status=400)
    phone_raw = data.get('phone') or data.get('contactNumber') or ''
    otp = str(data.get('otp') or '').strip()
    if not otp:
        return JsonResponse({
            'status': 'error',
            'message': 'Enter the verification code.',
            'errors': {'otp': 'This field is required'},
        }, status=400)
    err, phone_e164 = phone_to_msg91_e164(phone_raw)
    if err:
        return JsonResponse({
            'status': 'error',
            'message': err,
            'errors': {'contactNumber': err},
        }, status=400)
    try:
        verify_otp(phone_e164, otp)
    except Msg91OtpError as exc:
        logger.warning('activate_id OTP verify failed: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    except requests.RequestException as exc:
        logger.exception('activate_id OTP verify request failed')
        return JsonResponse({
            'status': 'error',
            'message': 'Could not reach OTP service. Please try again.',
        }, status=502)
    mark_activate_phone_verified(request, qr_id, phone_e164)
    return JsonResponse({'status': 'success', 'message': 'Mobile number verified.'})


ACTIVATE_ID_PHOTO_MAX_BYTES = 8 * 1024 * 1024


def _activate_id_payload(request):
    """JSON body, or multipart form when the activation page attaches vehicle photos.

    Returns (data, photo_files); data is None when the body can't be parsed.
    """
    content_type = (request.content_type or '').lower()
    if content_type.startswith('multipart/'):
        data = {key: request.POST.get(key) for key in request.POST}
        return data, request.FILES.getlist('photos')
    try:
        data = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, []
    return data, []


def _activate_id_validate_photos(photo_files):
    """Error message for the vehicle photos field, or None when they are fine."""
    from .vehicle_photos import MAX_VEHICLE_PHOTOS

    if len(photo_files) > MAX_VEHICLE_PHOTOS:
        return f'Maximum of {MAX_VEHICLE_PHOTOS} photos allowed.'
    for upload in photo_files:
        if not (getattr(upload, 'content_type', '') or '').lower().startswith('image/'):
            return 'Only image files can be uploaded.'
        if getattr(upload, 'size', 0) > ACTIVATE_ID_PHOTO_MAX_BYTES:
            return 'Each photo must be 8 MB or smaller.'
    return None


def _activate_id_upload_photos(owner_id, vehicle_id, photo_files):
    """Upload validated photos to Cloudinary; on failure, delete the ones already sent."""
    from .vehicle_photos import upload_vehicle_photo_bytes

    urls = []
    try:
        for upload in photo_files:
            urls.append(upload_vehicle_photo_bytes(
                owner_id=owner_id,
                vehicle_id=vehicle_id,
                content=upload.read(),
                content_type=(upload.content_type or 'image/jpeg').lower(),
            ))
    except Exception:
        _activate_id_discard_photos(urls)
        raise
    return urls


def _activate_id_discard_photos(urls):
    from .vehicle_photos import delete_storage_url

    for url in urls or []:
        delete_storage_url(url)


@ensure_csrf_cookie
def activate_id(request, qr_id):
    try:
        # Verify QR code exists first
        qr_ref = db.collection('qrcodes').document(qr_id)
        qr_doc = qr_ref.get()
        
        if not qr_doc.exists:
            return render(request, 'invalid_qr.html', {'error': 'Invalid QR Code'})
        
        qr_data = qr_doc.to_dict()
        
        if qr_data.get('isAssigned', False):
            return redirect('send_notification', qr_id=qr_id)
        
        if request.method == 'POST':
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                data, photo_files = _activate_id_payload(request)
                if not isinstance(data, dict):
                    return JsonResponse({
                        'status': 'error',
                        'message': 'Invalid request body',
                    }, status=400)
                admin_added_user = truthy_admin_added_user_from_json(data, default=False)

                # The account is chosen by the email this session proved with an OTP,
                # never by an email typed into the form.
                verified_email_addr, email_as_typed = email_otp.verified_email(request, qr_id)
                if not verified_email_addr:
                    return JsonResponse({
                        'status': 'error',
                        'error_type': 'email_not_verified',
                        'message': 'Please verify your email address to continue.',
                        'errors': {'emailAddress': 'Verify your email address first.'},
                    }, status=400)

                try:
                    account = _activation_account_lookup(verified_email_addr, email_as_typed)
                except Exception:
                    logger.exception('activate_id account lookup failed')
                    return JsonResponse({
                        'status': 'error',
                        'message': 'Could not load your account. Please try again.',
                    }, status=503)
                account_kind = account['kind']
                # Existing customers keep their profile; owner details (and the phone
                # OTP) are only collected when there is no profile to take them from.
                needs_owner_details = account_kind in (ACCOUNT_NEW, ACCOUNT_INCOMPLETE)

                # Validate required fields
                required_fields = {
                    'user': ['fullName', 'contactNumber', 'city'] if needs_owner_details else [],
                    'vehicle': ['make', 'model', 'registrationNumber', 'vehicleType', 'yearOfManufacturing']
                }

                # Trim string inputs so whitespace-only values count as missing.
                for key, value in list(data.items()):
                    if isinstance(value, str):
                        data[key] = value.strip()
                data['emailAddress'] = verified_email_addr

                errors = {}
                for field in required_fields['user']:
                    if not data.get(field):
                        errors[field] = 'This field is required'

                for field in required_fields['vehicle']:
                    if not data.get(field):
                        errors[field] = 'This field is required'

                if data.get('registrationNumber'):
                    reg_canon = normalize_vehicle_registration(data['registrationNumber'])
                    if len(reg_canon) < 4:
                        errors['registrationNumber'] = 'Enter a valid license plate number'
                    else:
                        # Same canonical form the public plate lookup searches for.
                        data['registrationNumber'] = reg_canon
                
                max_year = datetime.date.today().year
                if data.get('yearOfManufacturing'):
                    try:
                        y_val = int(str(data['yearOfManufacturing']).strip())
                        if y_val < 1970 or y_val > max_year:
                            errors['yearOfManufacturing'] = f'Year must be between 1970 and {max_year}'
                    except (TypeError, ValueError):
                        errors['yearOfManufacturing'] = 'Select a valid year'
                
                if needs_owner_details:
                    cn_err, cn_canon = activate_id_normalize_contact(
                        data.get('contactNumber', '')
                    )
                    if cn_err:
                        errors['contactNumber'] = cn_err
                    else:
                        data['contactNumber'] = cn_canon
                        if not is_activate_phone_verified(request, qr_id, cn_canon):
                            errors['contactNumber'] = (
                                'Please verify your mobile number with the OTP sent to your phone.'
                            )

                photo_err = _activate_id_validate_photos(photo_files)
                if photo_err:
                    errors['vehiclePhotos'] = photo_err

                if errors:
                    return JsonResponse({
                        'status': 'error',
                        'message': 'Please correct the errors',
                        'errors': errors
                    }, status=400)
                
                try:
                    new_user_temp_password = None
                    is_new_user = False
                    created_user_doc = False
                    auth_user = account['auth_user']
                    user_id = account['user_id']
                    profile = account['profile']

                    # Refuse a plate this account already has before creating or
                    # touching anything (stored plates may be canonical or as typed).
                    reg_canon = data['registrationNumber']
                    owned_vehicles = account['vehicles']
                    if any(
                        normalize_vehicle_registration(
                            (v.to_dict() or {}).get('registrationNumber')
                        ) == reg_canon
                        for v in owned_vehicles
                    ):
                        return JsonResponse({
                            'status': 'error',
                            'message': 'This vehicle is already registered to your account',
                            'errors': {'registrationNumber': 'This vehicle is already registered'}
                        }, status=400)

                    if account_kind == ACCOUNT_EXISTING:
                        # Same uid, same profile: the vehicle is simply added to it.
                        db.collection('users').document(user_id).update(
                            admin_added_user_update_payload(admin_added_user)
                        )

                    elif account_kind == ACCOUNT_RESTORABLE:
                        # Profile exists but its login is gone (e.g. an earlier failed
                        # activation deleted it). The email was just OTP-verified, so
                        # recreate the login under the same uid so existing vehicles/QRs
                        # stay linked.
                        try:
                            auth_user, new_user_temp_password = _recreate_login_for_profile(
                                user_id,
                                data['emailAddress'],
                                profile.get('fullName') or '',
                            )
                        except Exception:
                            logger.exception('Recreating login for profile %s failed', user_id)
                            return JsonResponse({
                                'status': 'error',
                                'message': 'Could not restore your account login. Please contact support.',
                            }, status=500)
                        # New login, existing profile: roll back the login only.
                        is_new_user = True
                        db.collection('users').document(user_id).update(
                            admin_added_user_update_payload(admin_added_user)
                        )

                    else:
                        if account_kind == ACCOUNT_NEW:
                            password = generate_random_password(12)
                            try:
                                auth_user, password, is_new_user = create_or_update_firebase_user(
                                    email=data['emailAddress'],
                                    full_name=data['fullName'],
                                    password=password,
                                )
                            except Exception as exc:
                                logger.exception('Firebase Auth user creation failed')
                                return JsonResponse({
                                    'status': 'error',
                                    'message': f'Failed to create account: {exc}',
                                }, status=500)
                            # The password is emailed only after activation is committed
                            # (see below), never for a login that might still be rolled back.
                            new_user_temp_password = password
                        # ACCOUNT_INCOMPLETE: the login exists (e.g. app sign-up whose
                        # profile write failed); keep it and its password, add the profile.
                        created_user_doc = True
                        user_id = auth_user.uid

                        user_data = {
                            'id': auth_user.uid,
                            'fullName': data.get('fullName'),
                            'contactNumber': data.get('contactNumber'),
                            'city': data.get('city'),
                            'emailAddress': data.get('emailAddress'),
                            'emailVerified': True,
                            'vehicleCount': 0,
                            'enableIdCheck': True,
                            'createdAt': firestore.SERVER_TIMESTAMP,
                            'updatedAt': firestore.SERVER_TIMESTAMP,
                            'profilePicture': 'default_profile.png',
                            'roleId': 0,
                            'mustChangePassword': False,
                            'fcmToken': '',
                            'adminAddedUser': admin_added_user,
                        }

                        user_ref = db.collection('users').document(user_id)
                        user_ref.set(user_data)
                        user_ref.update(admin_added_user_update_payload(admin_added_user))
                        profile = user_data

                    # Create vehicle document (for both new and existing users).
                    vehicle_id = str(uuid.uuid4())
                    reg_no = data.get('registrationNumber')

                    # Photos go up before the QR is claimed so the vehicle is
                    # created with its gallery in one write.
                    photo_urls = []
                    if photo_files:
                        try:
                            photo_urls = _activate_id_upload_photos(
                                user_id, vehicle_id, photo_files,
                            )
                        except Exception:
                            logger.exception('activate_id vehicle photo upload failed')
                            _activate_id_rollback_new_user(
                                auth_user, user_id, is_new_user, delete_profile=created_user_doc,
                            )
                            return JsonResponse({
                                'status': 'error',
                                'message': 'Could not upload the vehicle photos. Please try again.',
                                'errors': {
                                    'vehiclePhotos': 'Could not upload the photos. Try again or remove them.',
                                },
                            }, status=502)
                    vehicle_data = {
                        'ownerId': user_id,
                        # Existing customers: owner details come from their profile.
                        'ownerFullName': profile.get('fullName') or data.get('fullName') or '',
                        'ownerContact': profile.get('contactNumber') or data.get('contactNumber') or '',
                        'make': data.get('make'),
                        'model': data.get('model'),
                        'registrationNumber': reg_no,
                        'vehicleType': data.get('vehicleType'),
                        'yearOfManufacturing': str(int(str(data['yearOfManufacturing']).strip())),
                        'createdAt': firestore.SERVER_TIMESTAMP,
                        'isQrGenerated': True,
                        'qrCodeId': qr_id,
                        'adminAddedUser': admin_added_user,
                        # Same field the Flutter app and admin gallery use.
                        'photoUrls': photo_urls,
                    }
                    
                    vehicle_ref = db.collection('vehicles').document(vehicle_id)

                    # Create the vehicle and mark the QR assigned in one transaction,
                    # so two people activating the same sticker at once cannot both win.
                    try:
                        _activate_id_claim_qr(
                            qr_ref, vehicle_ref, vehicle_data, user_id,
                            user_updates={
                                # Recounted from vehicles/ so legacy profiles without
                                # the field (or with a drifted one) self-correct.
                                'vehicleCount': len(owned_vehicles) + 1,
                                'emailVerified': True,
                                'updatedAt': firestore.SERVER_TIMESTAMP,
                            },
                        )
                    except QrAlreadyAssigned:
                        _activate_id_rollback_new_user(
                            auth_user, user_id, is_new_user, delete_profile=created_user_doc,
                        )
                        _activate_id_discard_photos(photo_urls)
                        return JsonResponse({
                            'status': 'error',
                            'error_type': 'already_activated',
                            'message': 'This QR code has already been activated.',
                            'redirect_url': reverse('send_notification', args=[qr_id]),
                        }, status=409)

                    clear_activate_phone_verified(request, qr_id)
                    email_otp.clear_verified(request, qr_id)
                    _mark_auth_email_verified(user_id)

                    # Activation is committed. Emails go out in the background so a slow
                    # SMTP server can't time the request out and show a false error;
                    # the success screen also shows the password, so a lost email
                    # doesn't lock the customer out.
                    _activate_id_send_emails_async(
                        email=data['emailAddress'],
                        name=profile.get('fullName') or data.get('fullName') or '',
                        vehicle_data=vehicle_data,
                        temp_password=new_user_temp_password,
                    )

                    ui_notice = {
                        'support_email': settings.SUPPORT_EMAIL,
                        'login_url': 'https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB',
                        'vehicle': {
                            'make': vehicle_data['make'],
                            'model': vehicle_data['model'],
                            'registration_number': vehicle_data['registrationNumber'],
                            'vehicle_type': vehicle_data['vehicleType'],
                            'year_of_manufacturing': vehicle_data['yearOfManufacturing'],
                        },
                        'account_welcome': None,
                        'account_email': data['emailAddress'],
                        'qr_id': qr_id,
                        'vehicle_count': len(owned_vehicles) + 1,
                        'is_existing_account': account_kind != ACCOUNT_NEW,
                    }
                    if new_user_temp_password:
                        ui_notice['account_welcome'] = {
                            'email': data['emailAddress'],
                            'temporary_password': new_user_temp_password,
                        }
                    
                    return JsonResponse({
                        'status': 'success', 
                        'message': 'Vehicle registration completed successfully!',
                        'redirect_url': reverse('send_notification', args=[qr_id]),
                        'is_new_user': is_new_user,
                        'ui_notice': ui_notice,
                    })
                    
                except Exception:
                    logger.exception('activate_id registration failed')
                    _activate_id_discard_photos(locals().get('photo_urls'))
                    _activate_id_rollback_new_user(
                        auth_user,
                        locals().get('user_id'),
                        is_new_user,
                        delete_profile=created_user_doc,
                    )
                    return JsonResponse({
                        'status': 'error',
                        'message': 'Registration failed. Please try again.',
                    }, status=500)
        
        # Render the registration form
        context = {
            'is_new_registration': True,
            'qr_id': qr_id,
        }
        
        return render(request, 'activate_id.html', context)
    
    except Exception as e:
        return render(request, 'error.html', {'error': str(e)})

from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.views.decorators.csrf import ensure_csrf_cookie
from firebase_admin import firestore, messaging
from twilio.rest import Client
from twilio.base.exceptions import TwilioRestException
from django.conf import settings
import logging

logger = logging.getLogger(__name__)


# Rate limiting constants
DAILY_CALL_LIMIT = 2
DAILY_SMS_LIMIT = 2


def get_today_date_string():
    """Return today's date string in Asia/Kolkata timezone (YYYY-MM-DD)."""
    ist = pytz.timezone('Asia/Kolkata')
    return now().astimezone(ist).strftime('%Y-%m-%d')


def check_daily_limit(qr_id, action_type):
    """Check whether the daily limit has been reached for the given action."""
    try:
        # Push notifications remain unlimited
        if action_type == 'push':
            return True, 0, None

        today = get_today_date_string()
        usage_ref = db.collection('daily_usage').document(f"{qr_id}_{today}")
        usage_doc = usage_ref.get()

        if action_type == 'call':
            limit = DAILY_CALL_LIMIT
            count_field = 'calls_count'
        elif action_type == 'sms':
            limit = DAILY_SMS_LIMIT
            count_field = 'sms_count'
        else:
            return True, 0, None

        if not usage_doc.exists:
            return True, 0, limit

        usage_data = usage_doc.to_dict() or {}
        current_count = usage_data.get(count_field, 0) or 0

        try:
            current_count = int(current_count)
        except (TypeError, ValueError):
            logger.warning(
                "daily_usage document %s has non-integer %s=%r; resetting to 0",
                usage_ref.id,
                count_field,
                current_count,
            )
            current_count = 0
            usage_ref.update({count_field: 0})

        return current_count < limit, current_count, limit

    except Exception as exc:
        logger.error(f"Error checking daily limit: {exc}")
        # Fail open so users are not blocked due to Firestore issues
        if action_type == 'call':
            limit = DAILY_CALL_LIMIT
        elif action_type == 'sms':
            limit = DAILY_SMS_LIMIT
        else:
            limit = None
        return True, 0, limit


def increment_daily_count(qr_id, action_type):
    """Increment the stored daily count for the provided action."""
    try:
        if action_type == 'push':
            return

        today = get_today_date_string()
        usage_ref = db.collection('daily_usage').document(f"{qr_id}_{today}")

        if action_type == 'call':
            count_field = 'calls_count'
        elif action_type == 'sms':
            count_field = 'sms_count'
        else:
            return

        # Ensure the document exists and has the basic metadata.
        usage_ref.set({
            'qr_id': qr_id,
            'date': today,
        }, merge=True)

        usage_ref.update({
            count_field: firestore.Increment(1),
            'last_updated': firestore.SERVER_TIMESTAMP,
        })

    except Exception as exc:
        logger.error(f"Error incrementing daily count: {exc}")

def get_twilio_error_message(twilio_exception):
    """
    Convert Twilio error codes to user-friendly messages
    """
    error_messages = {
        20003: "Authentication failed. Please check Twilio credentials.",
        21211: "Invalid phone number format. Please use format: +1234567890",
        21408: "Permission denied. This feature is not enabled.",
        21610: "Phone number is not verified. Please verify your number.",
        30007: "Delivery failed. The destination number cannot receive messages.",
        14101: "Invalid To phone number. Please check the number format.",
        13225: "Max price parameter is invalid.",
        13224: "Message delivery failed.",
        21612: "Cannot send SMS to this country.",
        21614: "This phone number is not currently reachable.",
        21217: "Phone number is too short.",
        21216: "Phone number is too long.",
        21215: "Invalid phone number.",
        14103: "Call cannot be completed.",
        13227: "Phone number is blacklisted.",
    }
    
    return error_messages.get(twilio_exception.code, f"Twilio error: {twilio_exception.msg}")

def _unlinked_sticker_context():
    return {
        'eyebrow': 'Sticker not linked',
        'title': 'This sticker isn’t linked to a vehicle right now',
        'error': 'The owner’s vehicle details are no longer available, so we can’t contact them through this sticker.',
        'hint': 'If this is your sticker, contact SudoTag support to re-link it.',
    }


def _push_failed_sms_fallback(request, qr_id, vehicle_data, user_data, reason, last_error):
    """Push to the owner failed: send the same message by SMS when the owner allows SMS.

    Most owners' FCM tokens can be stale (old Firebase project, app removed), so a
    failed push must not leave the scanner's message undelivered. Returns a
    JsonResponse on success, or None when SMS is not allowed or also failed.
    """
    digits = effective_contact_number(vehicle_data, user_data)
    effective = scanner_effective_channels_now(user_data, vehicle_data)
    prefs = scanner_user_app_prefs_from_merged(
        scanner_pref_merged_dict(user_data, vehicle_data)
    )
    allowed = bool(
        digits
        and effective['sms']
        and prefs['owner_sms_allowed']
        and parse_owner_live_status(user_data)['allows_messaging']
    )
    if not allowed:
        return None
    sms_result = send_vehicle_issue_sms(digits_10=digits, message=reason)
    if not sms_result.get('ok'):
        logger.error('Push failed and SMS fallback failed for %s: %s', qr_id, sms_result.get('error'))
        return None
    logger.info('Push failed for %s (%s); sent SMS instead', qr_id, last_error)
    msg_meta = record_notify_messaging_success(request, qr_id)
    return JsonResponse({
        'status': 'success',
        'message': 'We have sent your message to the vehicle owner by SMS.',
        'notification_type': 'sms',
        'push_delivered': False,
        'messaging_attempt': msg_meta['attempt'],
        'redirect_home': False,
        'session_ttl_sec': msg_meta['session_ttl_sec'],
        'session_expires_at': msg_meta['session_expires_at'],
    })


@ensure_csrf_cookie
def send_notification(request, qr_id):
    try:
        # Get QR code data
        qr_ref = db.collection('qrcodes').document(qr_id)
        qr_doc = qr_ref.get()

        if not qr_doc.exists:
            # A Smart Tag id typed/scanned into the vehicle URL → its own page.
            if db.collection('multipurpose_qrs').document(qr_id).get().exists:
                return redirect('multipurpose_qr_scan', qr_id=qr_id)
            return render(request, 'invalid_qr.html', {'error': 'Invalid QR Code'})

        if not qr_doc.to_dict().get('isAssigned', False):
            # Same rule as landing Find vehicle: inactive QR → activate screen
            return redirect('activate_id', qr_id=qr_id)

        qr_data = qr_doc.to_dict()
        
        # Get vehicle data
        vehicle_id = str(qr_data.get('vehicleID') or qr_data.get('vehicleId') or '').strip()
        vehicle_ref = db.collection('vehicles').document(vehicle_id) if vehicle_id else None
        vehicle_doc = vehicle_ref.get() if vehicle_ref else None
        
        if vehicle_doc is None or not vehicle_doc.exists:
            logger.warning('Assigned QR %s has no vehicle (%r)', qr_id, vehicle_id)
            return render(request, 'invalid_qr.html', _unlinked_sticker_context(), status=404)

        vehicle_data = vehicle_doc.to_dict()
        vehicle_data = merge_vehicle_scanner_subdocuments(db, vehicle_ref, vehicle_data)

        # Lightweight emergency plate check: only qr + vehicle reads (skip user/doc).
        if request.method == 'POST' and request.headers.get(
            'X-Requested-With',
        ) == 'XMLHttpRequest':
            try:
                _xhr_quick = json.loads(request.body or b'{}')
            except (json.JSONDecodeError, TypeError):
                _xhr_quick = {}
            if (
                isinstance(_xhr_quick, dict)
                and _xhr_quick.get('notification_method') == 'verify_plate'
            ):
                entered = normalize_vehicle_registration(
                    _xhr_quick.get('plate_confirmation', ''),
                )
                expected = normalize_vehicle_registration(
                    vehicle_data.get('registrationNumber', ''),
                )
                if not expected:
                    return JsonResponse({
                        'status': 'error',
                        'error_type': 'plate_mismatch',
                        'message': (
                            'Vehicle registration is not available for this QR code.'
                        ),
                    })
                if not entered or entered != expected:
                    return JsonResponse({
                        'status': 'error',
                        'error_type': 'plate_mismatch',
                        'message': (
                            'Registration number does not match this vehicle.'
                        ),
                    })
                return JsonResponse({'status': 'success'})
        
        # Owner's Firestore uid (same as users/{uid} document id). Scanner prefs use this id.
        owner_id = vehicle_data.get('ownerId')
        if not owner_id:
            return render(request, 'invalid_qr.html', _unlinked_sticker_context(), status=404)

        user_ref = db.collection('users').document(owner_id)
        user_doc = user_ref.get()
        
        if not user_doc.exists:
            logger.warning('QR %s vehicle %s has no owner profile %s', qr_id, vehicle_id, owner_id)
            return render(request, 'invalid_qr.html', _unlinked_sticker_context(), status=404)
        
        user_data = merge_user_scanner_subdocuments(
            db, user_ref, user_doc.to_dict() or {}
        )
        
        if request.method == 'POST':
            # Handle AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                try:
                    data = json.loads(request.body or b'{}')
                except (json.JSONDecodeError, TypeError):
                    return JsonResponse(
                        {
                            'status': 'error',
                            'message': 'Invalid JSON body.',
                            'error_type': 'bad_request',
                        },
                        status=400,
                    )
                if not isinstance(data, dict):
                    data = {}

                _nm_quick = str(data.get('notification_method') or '').strip().lower()
                if (
                    _nm_quick
                    not in ('verify_plate', 'lost_mode_sighting', 'lost_mode_sms')
                    and is_notify_sheet_done(request, qr_id)
                ):
                    return JsonResponse(
                        {
                            'status': 'error',
                            'error_type': 'notify_session_expired',
                            'message': (
                                'Session expired. Please rescan the QR code to continue.'
                            ),
                        },
                        status=410,
                    )

                reason = (data.get('reason') if data.get('reason') is not None else '') or ''
                plate_digits = data.get('plate_digits')
                user_phone = data.get('user_phone', '')
                # Client may send "" or whitespace; treat as push. Reject unknown non-empty methods.
                _raw_method = data.get('notification_method')
                _method_s = (
                    str(_raw_method).strip().lower()
                    if _raw_method not in (None, '')
                    else ''
                )
                from scan_security.service import observe_contact, phone_gate  # logging never raises
                observe_contact(request, qr_id, _method_s or 'push')
                if _method_s == 'sms':
                    _pv = phone_gate(request, qr_id, 'sms')
                    if _pv is not None:
                        return _pv
                if _method_s in ('push', 'sms', 'lost_mode_sighting', 'lost_mode_sms'):
                    notification_method = _method_s
                elif _method_s == '':
                    notification_method = 'push'
                else:
                    return JsonResponse(
                        {
                            'status': 'error',
                            'message': 'Unsupported notification method.',
                            'error_type': 'bad_request',
                        },
                        status=400,
                    )
                contact_target = (data.get('contact_target') or 'owner').strip().lower()
                if contact_target not in ('owner', 'emergency'):
                    contact_target = 'owner'

                _merged = scanner_pref_merged_dict(user_data, vehicle_data)
                _app_prefs = scanner_user_app_prefs_from_merged(_merged)
                _scanner_f = scanner_flags_from_user_doc(user_data, vehicle_data)
                _scanner_eff = scanner_effective_channels_now(user_data, vehicle_data)
                _owner_live = parse_owner_live_status(user_data)

                # Lost Mode auto SMS — always to vehicle owner; bypass Live Status / SMS prefs.
                if notification_method == 'lost_mode_sms':
                    vehicle_lost = parse_vehicle_lost_mode(vehicle_data)
                    if not vehicle_lost.get('is_lost_mode'):
                        return JsonResponse(
                            {
                                'status': 'error',
                                'error_type': 'not_lost_mode',
                                'message': 'This vehicle is not in Lost Mode.',
                            },
                            status=400,
                        )
                    owner_digits = (
                        vehicle_owner_contact_number(vehicle_data, user_data)
                        or effective_contact_number(vehicle_data, user_data)
                        or normalize_phone_number(
                            user_data.get('contactNumber')
                            or vehicle_data.get('ownerContact')
                            or ''
                        )
                        or ''
                    )
                    if not owner_digits or len(str(owner_digits)) != 10:
                        logger.warning(
                            'Lost Mode SMS POST no_phone qr_id=%s ownerContact=%r contactNumber=%r',
                            qr_id,
                            vehicle_data.get('ownerContact'),
                            user_data.get('contactNumber'),
                        )
                        return JsonResponse(
                            {
                                'status': 'error',
                                'error_type': 'no_phone_number',
                                'message': (
                                    'Owner does not have a valid 10-digit phone '
                                    'number registered.'
                                ),
                                'sms_sent': False,
                            },
                            status=400,
                        )
                    from .vehicle_lost_mode import (
                        build_lost_mode_sms_message,
                        format_scanned_at_ist as _fmt_ist,
                    )
                    from datetime import datetime as _dt_sms
                    from datetime import timezone as _tz_sms

                    _when = _dt_sms.now(_tz_sms.utc)
                    _display = _fmt_ist(_when)
                    _maps = str(
                        data.get('googleMapsUrl')
                        or data.get('google_maps_url')
                        or ''
                    ).strip()
                    # Old MSG91 campaign var — include same maps URL as push when present.
                    sms_text = build_lost_mode_sms_message(
                        reason=(data.get('reason') or '').strip()
                        or 'I spotted this vehicle',
                        latitude=data.get('latitude'),
                        longitude=data.get('longitude'),
                        maps_url=_maps,
                        shared_at_display=_display,
                    )
                    sms_result = send_vehicle_issue_sms(
                        digits_10=str(owner_digits),
                        message=str(sms_text),
                    )
                    if sms_result.get('ok'):
                        logger.info(
                            'Lost Mode SMS POST sent qr_id=%s to owner ***%s',
                            qr_id,
                            str(owner_digits)[-4:],
                        )
                        return JsonResponse(
                            {
                                'status': 'success',
                                'message': (
                                    'Owner notified by SMS. '
                                    f'Scanned at {_display}.'
                                ),
                                'notification_type': 'lost_mode_sms',
                                'sms_sent': True,
                                'scanned_at_display': _display,
                                'redirect_home': False,
                            }
                        )
                    logger.warning(
                        'Lost Mode SMS POST failed qr_id=%s err=%s api=%s',
                        qr_id,
                        sms_result.get('error'),
                        sms_result.get('api'),
                    )
                    return JsonResponse(
                        {
                            'status': 'error',
                            'error_type': 'sms_failed',
                            'message': (
                                'Could not send SMS to the owner. '
                                f'{sms_result.get("error") or ""}'
                            ).strip(),
                            'sms_sent': False,
                        },
                        status=400,
                    )

                # Lost Mode sighting: approx location + optional photos → owner push.
                if notification_method == 'lost_mode_sighting':
                    vehicle_lost = parse_vehicle_lost_mode(vehicle_data)
                    if not vehicle_lost.get('is_lost_mode'):
                        return JsonResponse(
                            {
                                'status': 'error',
                                'error_type': 'not_lost_mode',
                                'message': 'This vehicle is not in Lost Mode.',
                            },
                            status=400,
                        )
                    _vehicle_token = vehicle_data.get('fcmToken') or ''
                    _single_token = user_data.get('fcmToken') or ''
                    _has_token = bool(_vehicle_token) or bool(_single_token)
                    # Lost Mode recovery: send if any FCM token (bypass quiet-hour gates).
                    _push_capable = bool(_has_token)
                    _live_raw = data.get('live_update')
                    if _live_raw is None:
                        _live_raw = data.get('liveUpdate')
                    live_update = str(_live_raw).strip().lower() in (
                        '1',
                        'true',
                        'yes',
                        'on',
                    )
                    sighting = attempt_lost_mode_auto_push(
                        request=request,
                        db=db,
                        qr_id=qr_id,
                        vehicle_id=str(qr_data.get('vehicleID') or ''),
                        vehicle_data=vehicle_data,
                        user_data=user_data,
                        user_ref=user_ref,
                        vehicle_ref=vehicle_ref,
                        push_capable=_push_capable,
                        send_push_fn=send_push_to_tokens,
                        location_payload={
                            'latitude': data.get('latitude'),
                            'longitude': data.get('longitude'),
                            'accuracy': data.get('accuracy'),
                            'place_label': data.get('place_label')
                            or data.get('placeLabel'),
                            'scanned_at': data.get('scanned_at')
                            or data.get('scannedAt'),
                            'google_maps_url': data.get('googleMapsUrl')
                            or data.get('google_maps_url')
                            or data.get('mapsUrl')
                            or data.get('maps_url'),
                        },
                        photos_raw=[] if live_update else (data.get('photos') or []),
                        upload_photos=not live_update,
                        live_update=live_update,
                    )

                    from .vehicle_lost_mode import build_lost_mode_sms_message

                    maps_url = (
                        sighting.get('google_maps_url')
                        or sighting.get('maps_url')
                        or ''
                    )
                    lat = (
                        sighting.get('latitude')
                        if sighting.get('latitude') is not None
                        else data.get('latitude')
                    )
                    lng = (
                        sighting.get('longitude')
                        if sighting.get('longitude') is not None
                        else data.get('longitude')
                    )
                    has_coords = lat is not None and lng is not None
                    if has_coords and not maps_url:
                        from .vehicle_lost_mode import google_maps_url as _maps_url_fn

                        try:
                            maps_url = _maps_url_fn(float(lat), float(lng))
                        except (TypeError, ValueError):
                            maps_url = ''

                    # After location is saved + maps URL ready, SMS via old MSG91
                    # campaign. Failures are logged only — never fail the push/sighting.
                    sms_sent_now = False
                    if not live_update and has_coords and maps_url:
                        owner_digits = (
                            vehicle_owner_contact_number(vehicle_data, user_data)
                            or effective_contact_number(vehicle_data, user_data)
                            or normalize_phone_number(
                                user_data.get('contactNumber')
                                or vehicle_data.get('ownerContact')
                                or ''
                            )
                            or ''
                        )
                        if owner_digits and len(str(owner_digits)) == 10:
                            sms_text = build_lost_mode_sms_message(
                                reason=(data.get('reason') or '').strip()
                                or 'I spotted this vehicle',
                                latitude=lat,
                                longitude=lng,
                                maps_url=maps_url,
                                shared_at_display=sighting.get('scanned_at_display')
                                or '',
                            )
                            try:
                                sms_result = send_vehicle_issue_sms(
                                    digits_10=str(owner_digits),
                                    message=sms_text,
                                )
                            except Exception as sms_exc:
                                logger.warning(
                                    'Lost Mode location SMS exception qr_id=%s err=%s',
                                    qr_id,
                                    sms_exc,
                                )
                                sms_result = {
                                    'ok': False,
                                    'error': f'exception:{sms_exc}',
                                }
                            sms_sent_now = bool(sms_result.get('ok'))
                            if sms_sent_now:
                                logger.info(
                                    'Lost Mode location SMS+maps sent qr_id=%s to ***%s maps=%s',
                                    qr_id,
                                    str(owner_digits)[-4:],
                                    maps_url,
                                )
                            else:
                                logger.warning(
                                    'Lost Mode location SMS failed qr_id=%s err=%s api=%s',
                                    qr_id,
                                    sms_result.get('error'),
                                    sms_result.get('api'),
                                )
                        else:
                            logger.warning(
                                'Lost Mode location SMS skipped — no owner phone qr_id=%s',
                                qr_id,
                            )

                    if sighting.get('sent'):
                        msg = sighting.get('notice') or 'Owner notified.'
                        if sms_sent_now and maps_url:
                            msg = (
                                'Owner notified by push and SMS with your '
                                'Google Maps location link.'
                            )
                        elif maps_url:
                            msg = (
                                'Owner notified by push with your Google Maps '
                                'location link.'
                            )
                        return JsonResponse(
                            {
                                'status': 'success',
                                'message': msg,
                                'notification_type': 'lost_mode_sighting',
                                'push_delivered': True,
                                'sms_sent': sms_sent_now,
                                'already_sent': False,
                                'sighting_id': sighting.get('sighting_id'),
                                'place_label': sighting.get('place_label') or '',
                                'maps_url': maps_url,
                                'googleMapsUrl': maps_url,
                                'google_maps_url': maps_url,
                                'latitude': sighting.get('latitude'),
                                'longitude': sighting.get('longitude'),
                                'photo_count': sighting.get('photo_count') or 0,
                                'scanned_at': sighting.get('scanned_at') or '',
                                'scanned_at_display': sighting.get('scanned_at_display')
                                or '',
                                'redirect_home': False,
                            }
                        )

                    # Sighting may still be stored when push is unavailable (no FCM).
                    skip = sighting.get('skipped_reason') or 'send_failed'
                    if sighting.get('attempted') and skip in (
                        'no_token',
                        'push_unavailable',
                    ):
                        place = sighting.get('place_label') or ''
                        if sms_sent_now and place:
                            msg = (
                                f'Owner notified by SMS with map link near {place}.'
                            )
                        elif sms_sent_now:
                            msg = 'Owner notified by SMS with a Google Maps location link.'
                        elif place:
                            msg = (
                                f'Location tip recorded near {place}. '
                                'App notification unavailable — SMS could not be sent.'
                            )
                        else:
                            msg = (
                                'Sighting recorded. App notification unavailable — '
                                'the owner may still get SMS.'
                            )
                        return JsonResponse(
                            {
                                'status': 'success',
                                'message': msg,
                                'notification_type': 'lost_mode_sighting',
                                'push_delivered': False,
                                'sms_sent': sms_sent_now,
                                'already_sent': False,
                                'sighting_id': sighting.get('sighting_id'),
                                'place_label': place,
                                'maps_url': maps_url,
                                'googleMapsUrl': maps_url,
                                'google_maps_url': maps_url,
                                'latitude': sighting.get('latitude'),
                                'longitude': sighting.get('longitude'),
                                'photo_count': sighting.get('photo_count') or 0,
                                'scanned_at': sighting.get('scanned_at') or '',
                                'scanned_at_display': sighting.get('scanned_at_display')
                                or '',
                                'skipped_reason': skip,
                                'redirect_home': False,
                            }
                        )
                    return JsonResponse(
                        {
                            'status': 'error',
                            'error_type': skip,
                            'message': (
                                'Could not notify the owner automatically. '
                                'You can still tip them manually below.'
                            ),
                            'sms_sent': sms_sent_now,
                            'maps_url': maps_url,
                            'googleMapsUrl': maps_url,
                        },
                        status=400,
                    )

                if contact_target == 'emergency':
                    if not _scanner_f['emergency']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'The vehicle owner has disabled emergency contact '
                                    'for QR scans.'
                                ),
                                'error_type': 'emergency_disabled',
                            },
                            status=400,
                        )
                    if not _scanner_eff['emergency']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Emergency contact is not available right now '
                                    '(quiet hours or outside the owner\'s allowed window).'
                                ),
                                'error_type': 'emergency_outside_hours',
                            },
                            status=400,
                        )
                    if not _owner_live['allows_emergency']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Emergency contact is not available for the owner\'s '
                                    'current live status.'
                                ),
                                'error_type': 'live_status_blocked',
                            },
                            status=400,
                        )

                if notification_method == 'sms':
                    if contact_target == 'emergency':
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'SMS is not available for emergency contact. '
                                    'Please use voice call.'
                                ),
                                'error_type': 'emergency_sms_not_supported',
                            },
                            status=400,
                        )
                    if not _owner_live['allows_messaging']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Messaging is paused while the owner\'s status is '
                                    f'{_owner_live["label"]}.'
                                ),
                                'error_type': 'live_status_blocked',
                            },
                            status=400,
                        )
                    if not _scanner_f['sms']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'The vehicle owner has disabled SMS contact for QR scans.'
                                ),
                                'error_type': 'sms_disabled',
                            },
                            status=400,
                        )
                    if not _scanner_eff['sms']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'SMS contact is not available right now '
                                    '(quiet hours or outside the owner\'s allowed window).'
                                ),
                                'error_type': 'sms_outside_hours',
                            },
                            status=400,
                        )
                    if not _app_prefs['owner_sms_allowed']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'The vehicle owner has turned off SMS in the mobile app.'
                                ),
                                'error_type': 'sms_app_disabled',
                            },
                            status=400,
                        )

                if notification_method == 'push':
                    if not _owner_live['allows_messaging']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Messaging is paused while the owner\'s status is '
                                    f'{_owner_live["label"]}.'
                                ),
                                'error_type': 'live_status_blocked',
                            },
                            status=400,
                        )
                    if not _scanner_f['push']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'The vehicle owner has disabled push notifications '
                                    'for QR scans.'
                                ),
                                'error_type': 'push_disabled',
                            },
                            status=400,
                        )
                    if not _scanner_eff['push']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Push notifications are not available right now '
                                    '(quiet hours or outside the owner\'s allowed window).'
                                ),
                                'error_type': 'push_outside_hours',
                            },
                            status=400,
                        )
                    if not _app_prefs['push_allowed']:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'The vehicle owner has turned off push notifications '
                                    'in the mobile app.'
                                ),
                                'error_type': 'push_app_disabled',
                            },
                            status=400,
                        )

                emergency_digits_server = normalize_phone_number(
                    user_data.get('defaultEmergencyContact', '')
                )

                if contact_target == 'emergency':
                    if not emergency_digits_server or len(emergency_digits_server) != 10:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': 'No valid emergency contact on file.',
                                'error_type': 'no_emergency_number',
                            },
                            status=400,
                        )
                    expected_plate_tail = registration_plate_tail_digits(
                        vehicle_data.get('registrationNumber', '')
                    )
                    if not expected_plate_tail:
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Vehicle registration on file does not include enough '
                                    'digits to verify emergency access.'
                                ),
                                'error_type': 'emergency_vehicle_unavailable',
                            },
                            status=400,
                        )
                    raw_prov = data.get('vehicle_registration_last4')
                    if raw_prov in (None, ''):
                        raw_prov = data.get('emergency_last_four')
                    if not plate_tail_matches(raw_prov, expected_plate_tail):
                        return JsonResponse(
                            {
                                'status': 'error',
                                'message': (
                                    'Verification failed. Enter the digits at the end of '
                                    'this vehicle\'s number plate.'
                                ),
                                'error_type': 'emergency_verify_failed',
                            },
                            status=400,
                        )

                # verify_plate is handled earlier (before user-doc fetch).

                # Handle different notification methods
                if notification_method == 'push':
                    # Collect every FCM token we know for this vehicle / owner.
                    #
                    # The mobile app stores the FCM token on the VEHICLE
                    # document (`vehicles/{id}.fcmToken`) — that's the primary
                    # source. We also fall back to `users/{uid}.fcmToken`
                    # (string) to cover older data and admin-created accounts.
                    vehicle_token = vehicle_data.get('fcmToken') or ''
                    single_token = user_data.get('fcmToken') or ''

                    tokens = []
                    seen = set()
                    for t in [vehicle_token, single_token]:
                        if isinstance(t, str) and t and t not in seen:
                            seen.add(t)
                            tokens.append(t)

                    if not tokens:
                        return JsonResponse({
                            'status': 'error',
                            'message': 'User is not registered on app.'
                        })

                    owner_id = str(vehicle_data.get('ownerId') or '')
                    fcm_data = {
                        'vehicleId': str(qr_data.get('vehicleID', '') or ''),
                        'qrId': str(qr_id or ''),
                        'notificationType': 'vehicle_alert',
                        'type': 'vehicle_alert',
                    }

                    push_result = send_push_to_tokens(
                        db,
                        user_id=owner_id,
                        tokens=tokens,
                        title='Vehicle Alert',
                        body=reason,
                        data=fcm_data,
                        store_inbox=True,
                    )
                    success_count = push_result.get('success_count', 0)
                    failed_tokens = push_result.get('failed_tokens') or []
                    last_error = push_result.get('last_error')

                    # Clean up stale tokens so future sends don't keep failing
                    if failed_tokens:
                        # Clean user-doc fields
                        try:
                            user_updates = {}
                            if single_token and single_token in failed_tokens:
                                user_updates['fcmToken'] = ''
                            if user_updates:
                                user_ref.update(user_updates)
                        except Exception as cleanup_err:
                            logger.warning(f"FCM user-doc cleanup failed: {cleanup_err}")

                        # Clean vehicle-doc field
                        try:
                            if vehicle_token and vehicle_token in failed_tokens:
                                vehicle_ref.update({'fcmToken': ''})
                        except Exception as cleanup_err:
                            logger.warning(f"FCM vehicle-doc cleanup failed: {cleanup_err}")

                    if success_count > 0:
                        msg_meta = record_notify_messaging_success(request, qr_id)
                        return JsonResponse({
                            'status': 'success',
                            'message': 'We have sent your message to the vehicle owner.',
                            'notification_type': 'push',
                            'push_delivered': True,
                            'fcm_message_id': push_result.get('message_id'),
                            'messaging_attempt': msg_meta['attempt'],
                            'redirect_home': False,
                            'session_ttl_sec': msg_meta['session_ttl_sec'],
                            'session_expires_at': msg_meta['session_expires_at'],
                        })

                    fallback = _push_failed_sms_fallback(
                        request, qr_id, vehicle_data, user_data, reason, last_error,
                    )
                    if fallback is not None:
                        return fallback

                    logger.error('Push failed for %s: %s', qr_id, last_error)
                    return JsonResponse({
                        'status': 'error',
                        'message': "We couldn't reach the owner's phone right now. Please try SMS or a call.",
                    })

                elif notification_method == 'sms':
                    try:
                        if contact_target == 'emergency':
                            if not emergency_digits_server:
                                return JsonResponse({
                                    'status': 'error',
                                    'message': 'No valid 10-digit Emergency Contact for this vehicle owner.',
                                    'error_type': 'no_emergency_number',
                                })
                            target_digits = emergency_digits_server
                        else:
                            target_digits = effective_contact_number(
                                vehicle_data, user_data
                            )
                            if not target_digits:
                                return JsonResponse({
                                    'status': 'error',
                                    'message': 'Owner does not have a valid 10-digit phone number registered.',
                                    'error_type': 'no_phone_number',
                                })

                        sms_result = send_vehicle_issue_sms(
                            digits_10=target_digits,
                            message=reason,
                        )
                        if sms_result.get('ok'):
                            if contact_target == 'emergency':
                                sms_msg = (
                                    'SMS sent successfully to the Emergency Contact.'
                                )
                            elif has_active_family_assignment(vehicle_data):
                                _sms_name = effective_contact_display_name(
                                    vehicle_data, user_data
                                )
                                sms_msg = (
                                    f'SMS sent successfully to {_sms_name}.'
                                )
                            else:
                                sms_msg = (
                                    'SMS sent successfully to the vehicle owner.'
                                )
                            msg_meta = record_notify_messaging_success(request, qr_id)
                            return JsonResponse({
                                'status': 'success',
                                'message': sms_msg,
                                'notification_type': 'sms',
                                'messaging_attempt': msg_meta['attempt'],
                                'redirect_home': False,
                                'session_ttl_sec': msg_meta['session_ttl_sec'],
                                'session_expires_at': msg_meta['session_expires_at'],
                            })
                        api_data = sms_result.get('api') or {}
                        err = sms_result.get('error') or 'Unknown error'
                        logger.error('MSG91 SMS failed: %s api=%s', err, api_data)
                        return JsonResponse({
                            'status': 'error',
                            'message': (
                                f"Failed to send SMS: "
                                f"{api_data.get('message') or err}"
                            ),
                        })
                            
                    except Exception as e:
                        logger.error(f"Unexpected error in SMS sending: {str(e)}")
                        return JsonResponse({
                            'status': 'error',
                            'message': f'Failed to send SMS. Please try again later.'
                        })
        # Render the initial page with vehicle data
        owner_phone = user_data.get('contactNumber', '')
        # Show the push button if the owner has registered ANY device token.
        # The mobile app actually stores the FCM token on the VEHICLE document
        # (`vehicles/{id}.fcmToken`), not on the user document. We also look
        # at `users/{uid}.fcmToken` as a fallback for older data models.
        _vehicle_token = vehicle_data.get('fcmToken') or ''
        _single_token = user_data.get('fcmToken') or ''
        has_fcm_token = bool(_vehicle_token) or bool(_single_token)

        family_assignment_active = has_active_family_assignment(vehicle_data)
        effective_digits_for_call = (
            effective_contact_number(vehicle_data, user_data) or ''
        )
        owner_contact_display_name = effective_contact_display_name(
            vehicle_data, user_data
        )
        emergency_raw = user_data.get('defaultEmergencyContact', '')
        emergency_digits_for_call = normalize_phone_number(emergency_raw) or ''
        _merged = scanner_pref_merged_dict(user_data, vehicle_data)
        _app_prefs = scanner_user_app_prefs_from_merged(_merged)
        _scanner_eff = scanner_effective_channels_now(user_data, vehicle_data)
        voice_on = _scanner_eff['voice']
        sms_on = _scanner_eff['sms']
        emerg_path_on = _scanner_eff['emergency']
        push_on = _scanner_eff['push']
        emergency_voice_on = _scanner_eff['emergency_voice']
        vehicle_registration_last4 = registration_plate_tail_digits(
            vehicle_data.get('registrationNumber', '')
        )
        has_emergency_digits = bool(emergency_digits_for_call)
        has_emergency_contact = has_emergency_digits and emerg_path_on
        owner_live = parse_owner_live_status(user_data)
        vehicle_lost_mode = parse_vehicle_lost_mode(vehicle_data)
        # Capability ignores Live Status (prefs + hardware). Ready = capable AND live allows.
        # Lost Mode only changes recovery copy / CTA emphasis — not channel gates.
        call_register_capable = (
            bool(effective_digits_for_call)
            and voice_on
            and _app_prefs['owner_call_allowed']
        )
        call_register_ready = (
            call_register_capable and owner_live['allows_owner_call']
        )
        emergency_call_capable = (
            bool(emergency_digits_for_call)
            and voice_on
            and emerg_path_on
            and emergency_voice_on
            and _app_prefs['emergency_call_allowed']
        )
        emergency_call_ready = (
            emergency_call_capable and owner_live['allows_emergency']
        )
        owner_sms_capable = (
            bool(effective_digits_for_call)
            and sms_on
            and _app_prefs['owner_sms_allowed']
        )
        owner_sms_ready = owner_sms_capable and owner_live['allows_messaging']
        # Emergency QR path is voice-call only (no SMS to emergency contact).
        emergency_sms_ready = False
        push_capable = (
            bool(has_fcm_token) and push_on and _app_prefs['push_allowed']
        )
        push_ready = push_capable and owner_live['allows_messaging']
        scanner_has_any_channel = bool(
            push_capable
            or call_register_capable
            or owner_sms_capable
            or emergency_call_capable
        )
        service_status_lines = []
        service_status_lines.extend(live_status_service_lines(owner_live))
        if bool(effective_digits_for_call) and not call_register_ready:
            if owner_live['allows_owner_call']:
                service_status_lines.append(
                    'Voice Call service is currently disabled.'
                )
        if bool(has_fcm_token) and not push_ready:
            if owner_live['allows_messaging']:
                service_status_lines.append(
                    'Push Notification service is currently turned off.'
                )
        if bool(effective_digits_for_call) and not owner_sms_ready:
            if owner_live['allows_messaging']:
                service_status_lines.append(
                    'SMS to the vehicle owner is unavailable.'
                )
        if (
            bool(emergency_digits_for_call)
            and emerg_path_on
            and not emergency_call_ready
        ):
            service_status_lines.append(
                'Emergency Call service is disabled.'
            )
        scanner_notify_show_terminal_sheet = False
        notify_session_expires_at = None
        lost_mode_auto_push = {
            'attempted': False,
            'sent': False,
            'skipped_reason': None,
            'notice': '',
            'pending_client_sighting': False,
        }
        if request.method == 'GET':
            if request.GET.get('_sudo_rescan') == '1':
                clear_notify_session_for_rescan(request, qr_id)
            else:
                scanner_notify_show_terminal_sheet = should_show_notify_terminal_on_load(
                    request, qr_id
                )
            if is_notify_session_active(request, qr_id):
                notify_session_expires_at = get_notify_session_until(request, qr_id)

            # Lost Mode: push on every QR page load (no cooldown).
            # SMS is sent via client POST lost_mode_sms (same XHR path as manual SMS).
            if vehicle_lost_mode.get('is_lost_mode'):
                from datetime import datetime as _lm_dt
                from datetime import timezone as _lm_tz

                scanned_at_now = _lm_dt.now(_lm_tz.utc)
                scanned_at_display = format_scanned_at_ist(scanned_at_now)
                tip_body = build_sighting_push_body(
                    place_label='',
                    photo_count=0,
                    scanned_at_display=scanned_at_display,
                )

                lost_mode_auto_push = {
                    'attempted': False,
                    'sent': False,
                    'skipped_reason': None,
                    'notice': '',
                    'pending_client_sighting': False,
                    'sms_sent': False,
                    'sms_skipped_reason': None,
                    'scanned_at_display': scanned_at_display,
                    'tip_body': tip_body,
                    'fcm_message_id': None,
                    'pending_client_sms': True,
                }

                # Always defer SMS until the spotter shares (or skips) location so
                # both push + SMS can include the Google Maps live-location link.
                sms_digits = (
                    vehicle_owner_contact_number(vehicle_data, user_data)
                    or effective_digits_for_call
                    or effective_contact_number(vehicle_data, user_data)
                    or normalize_phone_number(owner_phone)
                    or ''
                )
                if not sms_digits or len(str(sms_digits)) != 10:
                    lost_mode_auto_push['sms_skipped_reason'] = 'no_phone'
                    lost_mode_auto_push['pending_client_sms'] = False
                    logger.warning(
                        'Lost Mode auto SMS unavailable qr_id=%s reason=no_phone '
                        'ownerContact=%r contactNumber=%r',
                        qr_id,
                        (vehicle_data or {}).get('ownerContact'),
                        (user_data or {}).get('contactNumber'),
                    )
                else:
                    # Tip SMS without maps first; maps link only if user taps Share My Location.
                    lost_mode_auto_push['pending_client_sms'] = True
                    lost_mode_auto_push['notice'] = (
                        'Owner will be tipped automatically. Location share is optional.'
                    )
                    logger.info(
                        'Lost Mode GET SMS deferred qr_id=%s — '
                        'client tip without auto location permission',
                        qr_id,
                    )

                # Always let the client run location + sighting tip (even without FCM).
                lost_mode_auto_push['pending_client_sighting'] = True
                if not has_fcm_token:
                    lost_mode_auto_push['skipped_reason'] = 'no_token'

                sms_ok = bool(lost_mode_auto_push.get('sms_sent'))
                if sms_ok:
                    lost_mode_auto_push['sent'] = True
                    if not lost_mode_auto_push.get('notice'):
                        lost_mode_auto_push['notice'] = (
                            'Owner notified by SMS.'
                            f' Scanned at {scanned_at_display}.'
                        )

                logger.info(
                    'Lost Mode GET notify qr_id=%s sms=%s pending_sighting=%s '
                    'pending_sms=%s',
                    qr_id,
                    sms_ok,
                    bool(lost_mode_auto_push.get('pending_client_sighting')),
                    bool(lost_mode_auto_push.get('pending_client_sms')),
                )


        context = {
            'vehicle_data': _notify_vehicle_context(vehicle_data),
            'owner_phone': owner_phone,
            'has_fcm_token': has_fcm_token,
            'push_ready': push_ready,
            'call_route_did': CALL_ROUTING_EXPECTED_DID,
            'owner_phone_digits': effective_digits_for_call,
            'call_register_ready': call_register_ready,
            'has_emergency_contact': has_emergency_contact,
            'emergency_phone_digits': emergency_digits_for_call,
            'vehicle_registration_last4': vehicle_registration_last4,
            'owner_sms_ready': owner_sms_ready,
            'emergency_sms_ready': emergency_sms_ready,
            'emergency_call_ready': emergency_call_ready,
            'owner_sms_capable': owner_sms_capable,
            'push_capable': push_capable,
            'call_register_capable': call_register_capable,
            'emergency_call_capable': emergency_call_capable,
            'qr_id': qr_id,
            'scanner_has_any_channel': scanner_has_any_channel,
            'service_status_lines': service_status_lines,
            'scanner_notify_show_terminal_sheet': scanner_notify_show_terminal_sheet,
            'notify_session_expires_at': notify_session_expires_at,
            'notify_session_ttl_sec': NOTIFY_SESSION_TTL_SEC,
            'notify_idle_timeout_sec': NOTIFY_IDLE_TIMEOUT_SEC,
            'has_active_family_assignment': family_assignment_active,
            'owner_contact_display_name': owner_contact_display_name,
            'owner_live_status': owner_live,
            'owner_live_status_json': live_status_json_payload(owner_live),
            'vehicle_lost_mode': vehicle_lost_mode,
            'lost_mode_auto_push': lost_mode_auto_push,
        }
        
        return render(request, 'send_notification.html', context)
    
    except Exception as e:
        logger.error(f"General error in send_notification: {str(e)}")
        return render(request, 'error.html', {'error': str(e)})


@ensure_csrf_cookie
def send_notification_live_status(request, qr_id):
    """Lightweight Live Status poll for the Contact Owner page (Admin SDK)."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed'}, status=405)
    try:
        qr_ref = db.collection('qrcodes').document(qr_id)
        qr_doc = qr_ref.get()
        if not qr_doc.exists or not (qr_doc.to_dict() or {}).get('isAssigned', False):
            return JsonResponse({'status': 'error', 'message': 'QR not assigned'}, status=404)
        qr_data = qr_doc.to_dict() or {}
        vehicle_id = qr_data.get('vehicleID')
        if not vehicle_id:
            return JsonResponse({'status': 'error', 'message': 'Vehicle not linked'}, status=404)
        vehicle_ref = db.collection('vehicles').document(vehicle_id)
        vehicle_doc = vehicle_ref.get()
        if not vehicle_doc.exists:
            return JsonResponse({'status': 'error', 'message': 'Vehicle not found'}, status=404)
        vehicle_data = merge_vehicle_scanner_subdocuments(
            db, vehicle_ref, vehicle_doc.to_dict() or {}
        )
        owner_id = vehicle_data.get('ownerId')
        if not owner_id:
            return JsonResponse({'status': 'error', 'message': 'Owner not found'}, status=404)
        user_ref = db.collection('users').document(owner_id)
        user_doc = user_ref.get()
        if not user_doc.exists:
            return JsonResponse({'status': 'error', 'message': 'Owner not found'}, status=404)
        user_data = merge_user_scanner_subdocuments(
            db, user_ref, user_doc.to_dict() or {}
        )
        live = parse_owner_live_status(user_data)
        payload = live_status_json_payload(live)
        payload['status'] = 'ok'
        return JsonResponse(payload)
    except Exception as e:
        logger.error(f'send_notification_live_status: {e}')
        return JsonResponse({'status': 'error', 'message': 'Lookup failed'}, status=500)


from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

# Define status mapping
STATUS_MAPPING = {
    0: "Pending",
    1: "Processing",
    2: "Shipped",
    3: "Delivered",
    4: "Cancelled",
    5: "Returned",
    6: "Failed",
    7: "On Hold",
}

def view_orders(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    try:
        # OPTIMIZED: Use query with limit and ordering for faster loading
        orders_ref = db.collection('orders')
        
        # Get pagination info
        page = request.GET.get('page', 1)
        items_per_page = 20  # Increased from 15
        
        # OPTIMIZED: Limit query results and use ordering
        # For better performance, limit to 1000 orders max
        try:
            # Try to use ordered query
            orders_query = orders_ref.order_by('timestamp', direction=firestore.Query.DESCENDING).limit(1000)
            orders = orders_query.stream()
        except:
            # Fallback if ordering fails
            orders = orders_ref.limit(1000).stream()

        orders_data = []
        for order in orders:
            order_dict = order.to_dict()
            order_dict['id'] = order.id  # Add the document ID to the order data
            
            # Map order status to its corresponding text
            order_status = order_dict.get('orderStatus', 0)
            order_dict['status_text'] = STATUS_MAPPING.get(order_status, "Unknown")

            orders_data.append({
                'order': order_dict,
            })

        from . import list_tools
        orders_data.sort(key=lambda x: list_tools.sort_key_time('timestamp')(x['order']), reverse=True)
        total_orders = len(orders_data)
        q = (request.GET.get('q') or '').strip()
        status = request.GET.get('status', '')
        pay = request.GET.get('pay', '')
        source = request.GET.get('source', '')

        def is_web(o):
            return o.get('source') == 'website' or o.get('placedVia') == 'Website' or o.get('channel') == 'web'

        def keep(o):
            if not list_tools.matches(o, q, ('id', 'fullName', 'mobile', 'vehicleNumber', 'paymentId',
                                             'paymentOrderId', 'qrId', 'address.city', 'address.pincode')):
                return False
            if status != '' and str(o.get('orderStatus', 0)) != status:
                return False
            if pay == 'paid' and o.get('paymentStatus') != 'paid':
                return False
            if pay == 'unpaid' and o.get('paymentStatus') == 'paid':
                return False
            if source == 'web' and not is_web(o):
                return False
            if source == 'app' and is_web(o):
                return False
            return True

        orders_data = [x for x in orders_data if keep(x['order'])]
        if request.GET.get('export') == 'csv':
            return list_tools.csv_response('sudotag-orders', [
                ('Order ID', 'id'), ('Date', 'timestamp'), ('Customer', 'fullName'), ('Phone', 'mobile'),
                ('Item', 'selectedItem'), ('Sticker', lambda o: {'dark': 'Black', 'light': 'White'}.get(o.get('stickerTheme'), '')),
                ('Qty', 'quantity'), ('Amount', 'amount'), ('Payment', 'paymentStatus'),
                ('Payment ID', 'paymentId'), ('Status', 'status_text'), ('Vehicle', 'vehicleNumber'),
                ('Address', 'address'), ('Source', lambda o: 'Website' if is_web(o) else 'App'),
            ], [x['order'] for x in orders_data])

        # Pagination
        
        paginator = Paginator(orders_data, items_per_page)
        
        try:
            orders_page = paginator.page(page)
        except PageNotAnInteger:
            orders_page = paginator.page(1)
        except EmptyPage:
            orders_page = paginator.page(paginator.num_pages)

        context = {
            'orders': orders_page,
            'paginator': paginator,
            'STATUS_MAPPING': STATUS_MAPPING,
            'q': q, 'status': status, 'pay': pay, 'source': source, 'total_orders': total_orders,
            'qs': list_tools.query_string(request),
        }
        return render(request, 'view_orders.html', context)

    except Exception as e:
        return render(request, 'view_orders.html', {'error': str(e)})

def view_payments(request):
    """View all payments from the payments collection"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    try:
        payments_ref = db.collection('payments')
        
        # Get pagination info
        page = request.GET.get('page', 1)
        items_per_page = 20
        
        # Get all payments
        payments_docs = list(payments_ref.limit(1000).stream())
        
        payments_data = []
        for doc in payments_docs:
            payment_dict = doc.to_dict()
            payment_dict['id'] = doc.id
            payments_data.append({
                'payment': payment_dict,
            })
        
        from . import list_tools
        payments_data.sort(key=lambda x: list_tools.sort_key_time('timestamp')(x['payment']), reverse=True)
        total_payments = len(payments_data)
        q = (request.GET.get('q') or '').strip()
        payments_data = [x for x in payments_data if list_tools.matches(
            x['payment'], q, ('id', 'paymentId', 'orderId', 'firestoreOrderId', 'userId', 'source'))]
        if request.GET.get('export') == 'csv':
            return list_tools.csv_response('sudotag-payments', [
                ('Payment ID', 'paymentId'), ('Order ID', 'orderId'), ('Firestore order', 'firestoreOrderId'),
                ('User ID', 'userId'), ('Source', 'source'), ('Verified', 'verified'),
                ('Method', 'verificationMethod'), ('Time', 'timestamp'),
            ], [x['payment'] for x in payments_data])
        
        # Pagination
        paginator = Paginator(payments_data, items_per_page)
        
        try:
            payments_page = paginator.page(page)
        except PageNotAnInteger:
            payments_page = paginator.page(1)
        except EmptyPage:
            payments_page = paginator.page(paginator.num_pages)
        
        return render(request, 'view_payments.html', {
            'payments': payments_page,
            'paginator': paginator,
            'q': q, 'total_payments': total_payments, 'qs': list_tools.query_string(request),
        })
    except Exception as e:
        messages.error(request, f'Error loading payments: {str(e)}')
        return render(request, 'view_payments.html', {
            'payments': [],
            'paginator': None,
        })

@csrf_exempt
def update_order_status(request):
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'}, status=401)
    if request.method == 'POST':
        try:
            # Get the raw POST data
            if request.body:
                try:
                    data = json.loads(request.body)
                    order_id = data.get('orderId')
                    new_status = int(data.get('newStatus'))
                except json.JSONDecodeError:
                    # Fallback to form data
                    order_id = request.POST.get('orderId')
                    new_status = int(request.POST.get('newStatus', 0))
            else:
                order_id = request.POST.get('orderId')
                new_status = int(request.POST.get('newStatus', 0))

            if not order_id:
                return JsonResponse({'success': False, 'error': 'Order ID is required'})
            if new_status not in STATUS_MAPPING:
                return JsonResponse({'success': False, 'error': 'Unknown order status'}, status=400)

            # Update ONLY the order status in the database
            order_ref = db.collection('orders').document(order_id)
            if not order_ref.get().exists:
                return JsonResponse({'success': False, 'error': 'Order not found'}, status=404)
            order_ref.update({
                'orderStatus': new_status,
            })
            # Orders placed through the API live in PostgreSQL: update it too
            # (it re-copies the order to Firestore, so both agree).
            try:
                from commerce import service as commerce_service

                commerce_service.admin_status_changed(db, order_id, new_status)
            except Exception:
                logger.exception('update_order_status: PostgreSQL update failed for %s', order_id)

            return JsonResponse({
                'success': True,
                'status_text': STATUS_MAPPING.get(new_status, "Unknown")
            })
            
        except (TypeError, ValueError):
            return JsonResponse({'success': False, 'error': 'Invalid order status'}, status=400)
        except Exception:
            logger.exception('update_order_status failed')
            return JsonResponse({'success': False, 'error': 'Could not update order status'})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

# =========================
# Archiving (Deleted Users)
# =========================
from .models import ArchivedUser, ArchivedVehicle
from django.db import transaction
from django.db.models import Q
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
import datetime as _dt
from django.http import HttpResponse
import csv


def _to_datetime_or_none(value):
    try:
        if hasattr(value, "to_datetime"):
            return value.to_datetime()
        if isinstance(value, (_dt.datetime, )):
            return value
        if hasattr(value, "strftime"):
            return value  # assume datetime-like
    except Exception:
        pass
    return None


def _safe_str(value, default=''):
    """Safely convert value to string, handling None."""
    if value is None:
        return default
    return str(value) if value else default


def _vehicle_make_model_display(make, model):
    """
    One line for scanner UI: Firestore often stores model as 'Make Model …' while
    make is also set, producing 'BENTLEY BENTLEY CONTINENTAL…'. Collapse duplicates.
    """
    m = _safe_str(make, '').strip()
    mo = _safe_str(model, '').strip()
    if not m:
        return mo
    if not mo:
        return m
    words = mo.split()
    m_cf = m.casefold()
    while (
        len(words) >= 2
        and words[0].casefold() == m_cf
        and words[1].casefold() == m_cf
    ):
        words = words[1:]
    mo_rest = ' '.join(words)
    if words and words[0].casefold() == m_cf:
        return mo_rest
    return f'{m} {mo_rest}'.strip()


def _vehicle_resolve_make_model(vehicle_dict):
    """Read make/model from alternate Firestore/client field names."""
    if not isinstance(vehicle_dict, dict):
        return '', ''
    d = vehicle_dict
    make = _safe_str(
        d.get('make')
        or d.get('vehicleMake')
        or d.get('brand')
        or d.get('manufacturer'),
        '',
    ).strip()
    model = _safe_str(
        d.get('model') or d.get('vehicleModel'), ''
    ).strip()
    return make, model


def _vehicle_resolve_registration(vehicle_dict):
    if not isinstance(vehicle_dict, dict):
        return ''
    d = vehicle_dict
    return _safe_str(
        d.get('registrationNumber')
        or d.get('vehicle_number')
        or d.get('registration')
        or d.get('registrationNo')
        or d.get('regNumber'),
        '',
    ).strip()


def _notify_vehicle_context(vehicle_dict):
    """
    Template-safe vehicle block for send_notification (stable keys, never empty title
    when any identifier exists).
    """
    make, model = _vehicle_resolve_make_model(vehicle_dict)
    reg = _vehicle_resolve_registration(vehicle_dict)
    line = _vehicle_make_model_display(make, model).strip()
    if not line:
        line = ' '.join(p for p in (make, model) if p).strip()
    if not line:
        line = reg
    if not line:
        line = 'Vehicle'
    yom = None
    if isinstance(vehicle_dict, dict):
        yom = vehicle_dict.get('yearOfManufacturing')
    lost = parse_vehicle_lost_mode(
        vehicle_dict if isinstance(vehicle_dict, dict) else {}
    )
    from .vehicle_photos import parse_photo_urls

    photo_urls = parse_photo_urls(
        vehicle_dict if isinstance(vehicle_dict, dict) else {}
    )
    return {
        'make': make,
        'model': model,
        'registrationNumber': reg,
        'yearOfManufacturing': yom,
        'display_name': line,
        'isLostMode': lost['is_lost_mode'],
        'lostModeEnabledAt': lost['lost_mode_enabled_at'],
        'photoUrls': photo_urls,
        'primaryPhotoUrl': photo_urls[0] if photo_urls else None,
        'hasPhotos': bool(photo_urls),
    }


def _serialize_firestore_data(data):
    """
    Convert Firestore data to JSON-serializable format.
    Handles DatetimeWithNanoseconds and other Firestore types.
    """
    if data is None:
        return None
    
    # Handle Firestore datetime objects
    if hasattr(data, 'to_datetime'):
        try:
            dt = data.to_datetime()
            return dt.isoformat() if dt else None
        except:
            return str(data)
    
    # Handle Python datetime objects
    if isinstance(data, _dt.datetime):
        return data.isoformat()
    
    # Handle dictionaries (recursive)
    if isinstance(data, dict):
        return {k: _serialize_firestore_data(v) for k, v in data.items()}
    
    # Handle lists (recursive)
    if isinstance(data, list):
        return [_serialize_firestore_data(item) for item in data]
    
    # Handle other types that might not be JSON serializable
    try:
        import json
        json.dumps(data)  # Test if serializable
        return data
    except (TypeError, ValueError):
        return str(data)  # Fallback to string representation


@csrf_exempt
def archive_deleted_user_webhook(request):
    """
    Receive a webhook when a user deletes the account from the mobile app.
    
    User ID can be provided in two ways:
    1. URL parameter: ?user_id=<USER_ID> (easiest for testing)
    2. JSON body: { "user_id": "<USER_ID>" }
    
    Auth: header X-Webhook-Token must equal settings.DELETION_WEBHOOK_SECRET (if set).
    Or use query parameter: ?token=<SECRET>
    
    Example URLs:
    - /admin/api/archive-deleted-user/?user_id=ABC123&token=1234567890
    - /admin/api/archive-deleted-user/ (with JSON body and header)
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid request method'}, status=405)

    # Shared-secret validation (requests are rejected when the secret is unset)
    expected = getattr(settings, 'DELETION_WEBHOOK_SECRET', '') or ''
    
    # Try multiple ways to get the token (Django converts headers to HTTP_X_WEBHOOK_TOKEN)
    provided = (
        request.headers.get('X-Webhook-Token') or 
        request.headers.get('x-webhook-token') or
        request.META.get('HTTP_X_WEBHOOK_TOKEN') or
        request.GET.get('token') or 
        ''
    )
    
    if not expected:
        logger.error('DELETION_WEBHOOK_SECRET is not configured; rejecting deletion webhook')
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=401)
    if not provided:
        return JsonResponse({
            'status': 'error',
            'message': 'Unauthorized: Missing X-Webhook-Token header or token parameter'
        }, status=401)
    if not _secret_matches(provided, 'DELETION_WEBHOOK_SECRET'):
        return JsonResponse({
            'status': 'error',
            'message': 'Unauthorized: Invalid token'
        }, status=401)

    # Get user_id from URL parameter (for easy testing) or JSON body
    user_id = request.GET.get('user_id') or request.GET.get('uid') or request.GET.get('userId')
    
    # If not in URL, try JSON body
    if not user_id:
        try:
            data = json.loads(request.body or '{}')
            user_id = data.get('user_id') or data.get('uid') or data.get('userId')
        except json.JSONDecodeError:
            # If JSON is invalid but we have URL param, that's okay
            pass
    
    if not user_id:
        return JsonResponse({
            'status': 'error', 
            'message': 'Missing user_id. Provide it as URL parameter (?user_id=...) or in JSON body.'
        }, status=400)

    try:
        # Fetch user and vehicles from Firestore
        user_doc = db.collection('users').document(user_id).get()
        user_dict = user_doc.to_dict() if user_doc.exists else {}

        vehicles_stream = db.collection('vehicles').where(filter=FieldFilter('ownerId', '==', user_id)).stream()
        vehicles = []
        for vdoc in vehicles_stream:
            v = vdoc.to_dict() or {}
            v['_doc_id'] = vdoc.id
            vehicles.append(v)

        # Archive into SQLite
        with transaction.atomic():
            # Always archive user (even if user_dict is empty, we still want to record the deletion)
            user_dict = user_dict or {}  # Ensure it's never None
            serialized_user = _serialize_firestore_data(user_dict)
            
            ArchivedUser.objects.update_or_create(
                user_id=user_id,
                defaults={
                    'email': _safe_str(user_dict.get('emailAddress'), ''),
                    'full_name': _safe_str(user_dict.get('fullName'), ''),
                    'phone': _safe_str(user_dict.get('contactNumber'), ''),
                    'original_created_at': _to_datetime_or_none(user_dict.get('createdAt')),
                    'raw': serialized_user or {},
                }
            )

            saved_vehicle_count = 0
            for v in vehicles:
                # Serialize Firestore data to JSON-serializable format
                serialized_vehicle = _serialize_firestore_data(v)
                
                # Get vehicle_id safely
                vehicle_id = _safe_str(v.get('_doc_id') or v.get('vehicleId'), '')
                if not vehicle_id:
                    vehicle_id = f"unknown_{saved_vehicle_count}"  # Fallback ID
                
                ArchivedVehicle.objects.update_or_create(
                    vehicle_id=vehicle_id,
                    defaults={
                        'owner_id': user_id,
                        'registration_number': _safe_str(v.get('registrationNumber'), ''),
                        'make': _safe_str(v.get('make'), ''),
                        'model': _safe_str(v.get('model'), ''),
                        'vehicle_type': _safe_str(v.get('vehicleType'), ''),
                        'owner_contact': _safe_str(v.get('ownerContact'), ''),
                        'qr_code_id': _safe_str(v.get('qrCodeId') or v.get('qrId'), ''),
                        'original_created_at': _to_datetime_or_none(v.get('createdAt')),
                        'raw': serialized_vehicle or {},
                    }
                )
                saved_vehicle_count += 1

        return JsonResponse({
            'status': 'success',
            'archived_user': True,  # Always true since we always archive
            'archived_vehicle_count': saved_vehicle_count,
        })

    except Exception as e:
        logger.error(f"Archive webhook error: {str(e)}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


@csrf_exempt
def lost_mode_enabled_webhook(request):
    """
    Mobile app calls this after turning Lost Mode ON for a vehicle.

    Body JSON: { "vehicle_id": "<id>", "is_lost_mode": true }

    Sends the existing MSG91 vehicle-issue campaign SMS to the owner
    (same campaign / authkey / DLT path as scanner Send SMS). Logs delivery
    to ``lostModeNotificationHistory`` and writes an inbox notification.
    """
    if request.method != 'POST':
        return JsonResponse(
            {'status': 'error', 'message': 'Invalid request method'},
            status=405,
        )

    try:
        data = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    vehicle_id = (
        data.get('vehicle_id')
        or data.get('vehicleId')
        or request.GET.get('vehicle_id')
        or request.GET.get('vehicleId')
        or ''
    )
    vehicle_id = str(vehicle_id).strip()
    if not vehicle_id:
        return JsonResponse(
            {
                'status': 'error',
                'message': 'Missing vehicle_id.',
                'error_type': 'missing_vehicle_id',
            },
            status=400,
        )

    # Only act on Lost Mode ON (ignore OFF / missing flag).
    raw_on = data.get('is_lost_mode', data.get('isLostMode', True))
    is_on = raw_on in (True, 1, '1', 'true', 'True', 'yes', 'on')
    if not is_on:
        return JsonResponse(
            {
                'status': 'ok',
                'sms_sent': False,
                'skipped_reason': 'not_enabled',
                'message': 'Lost Mode is not ON — no SMS sent.',
            }
        )

    try:
        from .lost_mode_enabled_notify import notify_owner_lost_mode_enabled
        from .vehicle_lost_mode import parse_vehicle_lost_mode

        vdoc = db.collection('vehicles').document(vehicle_id).get()
        if not vdoc.exists:
            return JsonResponse(
                {
                    'status': 'error',
                    'error_type': 'vehicle_not_found',
                    'message': 'Vehicle not found.',
                    'sms_sent': False,
                },
                status=404,
            )
        vehicle_data = vdoc.to_dict() or {}
        lost = parse_vehicle_lost_mode(vehicle_data)
        client_sms_sent = data.get('client_sms_sent') in (
            True,
            1,
            '1',
            'true',
            'True',
            'yes',
        )
        # This endpoint has no sign-in (older app builds call it), so the
        # request body is not trusted: the vehicle must really be in Lost Mode
        # in Firestore. The old `force` / `source=mobile` bypass let anyone
        # trigger an SMS to any vehicle owner. Firestore reads are strongly
        # consistent, so the app's own write is already visible here.
        # Current app builds don't call this endpoint at all.
        if not lost.get('is_lost_mode'):
            return JsonResponse(
                {
                    'status': 'ok',
                    'sms_sent': False,
                    'skipped_reason': 'not_lost_mode_in_firestore',
                    'message': (
                        'Vehicle isLostMode is not true in Firestore yet.'
                    ),
                }
            )

        # The SMS text is built server-side; a caller-supplied body would let
        # anyone send arbitrary text from SudoTag's SMS sender id.
        sms_body_override = ''

        # One SMS (or one "client sent it" log + inbox row) per vehicle per
        # 10 minutes, whoever calls.
        from api.ratelimit import seen_once

        if not seen_once(f'legacy-lost-mode-sms:{vehicle_id}', window_seconds=600):
            return JsonResponse(
                {
                    'status': 'ok',
                    'sms_sent': False,
                    'skipped_reason': 'recently_sent',
                    'message': 'Lost Mode SMS was already sent recently.',
                }
            )

        notify = notify_owner_lost_mode_enabled(
            db,
            vehicle_id=vehicle_id,
            vehicle_data=vehicle_data,
            client_sms_sent=client_sms_sent,
            sms_body_override=sms_body_override,
        )
        if notify.get('sms_sent'):
            return JsonResponse(
                {
                    'status': 'success',
                    'sms_sent': True,
                    'history_id': notify.get('history_id'),
                    'inbox_notification_id': notify.get(
                        'inbox_notification_id'
                    ),
                    'message': 'Lost Mode enabled SMS sent to owner.',
                }
            )
        return JsonResponse(
            {
                'status': 'error',
                'sms_sent': False,
                'error_type': notify.get('skipped_reason')
                or notify.get('error')
                or 'sms_failed',
                'history_id': notify.get('history_id'),
                'message': (
                    'Could not send Lost Mode enabled SMS: '
                    f'{notify.get("error") or notify.get("skipped_reason")}'
                ),
            },
            status=400,
        )
    except Exception as exc:
        logger.error('lost_mode_enabled_webhook error: %s', exc)
        return JsonResponse(
            {'status': 'error', 'message': str(exc), 'sms_sent': False},
            status=500,
        )


def _paginate_queryset(request, qs, per_page=20):
    paginator = Paginator(qs, per_page)
    page = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)
    return page_obj, paginator


def view_archived_data(request):
    """
    Unified view showing archived users with their vehicles together.
    Each user row shows their details, and below it lists all their vehicles.
    """
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    q = request.GET.get('q', '').strip()
    users = ArchivedUser.objects.all().order_by('-archived_at')
    
    if q:
        # First, get all users matching regular fields
        regular_matches = users.filter(
            Q(user_id__icontains=q) |
            Q(full_name__icontains=q) |
            Q(email__icontains=q) |
            Q(phone__icontains=q)
        )
        
        # Also search in raw JSON field for city/location
        # Since raw is a JSONField, we need to filter in Python for city search
        q_lower = q.lower()
        city_match_ids = []
        all_users_list = list(ArchivedUser.objects.all())
        
        for user in all_users_list:
            raw_data = user.raw or {}
            city = raw_data.get('city', '')
            district = raw_data.get('district', '')
            display_address = raw_data.get('displayAddress', '')
            
            # Check if search term matches city, district, or address
            if (q_lower in city.lower() or 
                q_lower in district.lower() or 
                q_lower in display_address.lower()):
                city_match_ids.append(user.id)
        
        # Combine both sets of matches
        if city_match_ids:
            city_qs = ArchivedUser.objects.filter(id__in=city_match_ids)
            users = (regular_matches | city_qs).distinct().order_by('-archived_at')
        else:
            users = regular_matches
    
    # For each user, fetch their vehicles
    user_data = []
    for user in users:
        vehicles = ArchivedVehicle.objects.filter(owner_id=user.user_id).order_by('-archived_at')
        user_data.append({
            'user': user,
            'vehicles': list(vehicles),
            'vehicle_count': vehicles.count(),
        })
    
    # Pagination for list (not queryset)
    paginator = Paginator(user_data, per_page=10)
    page = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)
    
    return render(request, 'archived_data.html', {
        'user_data': page_obj,
        'paginator': paginator,
        'query': q,
        'total_users': ArchivedUser.objects.count(),
        'total_vehicles': ArchivedVehicle.objects.count(),
    })


def export_archived_data_csv(request):
    """
    Export all archived users and their vehicles in a single CSV file.
    Each row represents a user-vehicle combination (one row per vehicle per user).
    """
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    q = request.GET.get('q', '').strip()
    users = ArchivedUser.objects.all().order_by('-archived_at')
    
    if q:
        # First, get all users matching regular fields
        regular_matches = users.filter(
            Q(user_id__icontains=q) |
            Q(full_name__icontains=q) |
            Q(email__icontains=q) |
            Q(phone__icontains=q)
        )
        
        # Also search in raw JSON field for city/location
        q_lower = q.lower()
        city_match_ids = []
        all_users_list = list(ArchivedUser.objects.all())
        
        for user in all_users_list:
            raw_data = user.raw or {}
            city = raw_data.get('city', '')
            district = raw_data.get('district', '')
            display_address = raw_data.get('displayAddress', '')
            
            # Check if search term matches city, district, or address
            if (q_lower in city.lower() or 
                q_lower in district.lower() or 
                q_lower in display_address.lower()):
                city_match_ids.append(user.id)
        
        # Combine both sets of matches
        if city_match_ids:
            city_qs = ArchivedUser.objects.filter(id__in=city_match_ids)
            users = (regular_matches | city_qs).distinct().order_by('-archived_at')
        else:
            users = regular_matches
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="archived_users_and_vehicles.csv"'
    writer = csv.writer(response)
    
    # Header row with both user and vehicle columns
    writer.writerow([
        'User ID', 'User Full Name', 'User Email', 'User Phone', 'User Created At', 'User Archived At',
        'Vehicle ID', 'Vehicle Registration', 'Vehicle Make', 'Vehicle Model', 'Vehicle Type',
        'Owner Contact', 'QR Code ID', 'Vehicle Created At', 'Vehicle Archived At'
    ])
    
    # Write data: one row per vehicle (if user has no vehicles, write one row with user data only)
    for user in users:
        vehicles = ArchivedVehicle.objects.filter(owner_id=user.user_id).order_by('-archived_at')
        
        if vehicles.exists():
            # User has vehicles: write one row per vehicle
            for vehicle in vehicles:
                writer.writerow([
                    user.user_id,
                    user.full_name,
                    user.email,
                    user.phone,
                    user.original_created_at.isoformat() if user.original_created_at else '',
                    user.archived_at.isoformat() if user.archived_at else '',
                    vehicle.vehicle_id,
                    vehicle.registration_number,
                    vehicle.make,
                    vehicle.model,
                    vehicle.vehicle_type,
                    vehicle.owner_contact,
                    vehicle.qr_code_id,
                    vehicle.original_created_at.isoformat() if vehicle.original_created_at else '',
                    vehicle.archived_at.isoformat() if vehicle.archived_at else '',
                ])
        else:
            # User has no vehicles: write one row with user data only
            writer.writerow([
                user.user_id,
                user.full_name,
                user.email,
                user.phone,
                user.original_created_at.isoformat() if user.original_created_at else '',
                user.archived_at.isoformat() if user.archived_at else '',
                '',  # Vehicle ID
                '',  # Registration
                '',  # Make
                '',  # Model
                '',  # Type
                '',  # Owner Contact
                '',  # QR Code ID
                '',  # Vehicle Created At
                '',  # Vehicle Archived At
            ])
    
    return response


@csrf_exempt
def delete_archived_user(request, user_id):
    """Delete an archived user and all their vehicles"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)
    
    try:
        user = ArchivedUser.objects.get(user_id=user_id)
        user_name = user.full_name or user.email or user_id
        
        # Delete all vehicles associated with this user
        vehicle_count = ArchivedVehicle.objects.filter(owner_id=user_id).delete()[0]
        
        # Delete the user
        user.delete()
        
        messages.success(request, f'Successfully deleted archived user "{user_name}" and {vehicle_count} vehicle(s).')
        return JsonResponse({
            'success': True,
            'message': f'Deleted user and {vehicle_count} vehicle(s)'
        })
    except ArchivedUser.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'User not found'}, status=404)
    except Exception as e:
        logger.error(f"Error deleting archived user: {str(e)}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@csrf_exempt
def delete_archived_vehicle(request, vehicle_id):
    """Delete an individual archived vehicle"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)
    
    try:
        vehicle = ArchivedVehicle.objects.get(vehicle_id=vehicle_id)
        reg_number = vehicle.registration_number or vehicle_id
        vehicle.delete()
        
        messages.success(request, f'Successfully deleted archived vehicle "{reg_number}".')
        return JsonResponse({
            'success': True,
            'message': 'Vehicle deleted successfully'
        })
    except ArchivedVehicle.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Vehicle not found'}, status=404)
    except Exception as e:
        logger.error(f"Error deleting archived vehicle: {str(e)}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@csrf_exempt
def bulk_delete_archived(request):
    """Bulk delete archived users and/or vehicles"""
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'}, status=403)
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)
    
    try:
        data = json.loads(request.body or '{}')
        user_ids = data.get('user_ids', [])
        vehicle_ids = data.get('vehicle_ids', [])
        
        deleted_users = 0
        deleted_vehicles = 0
        
        # Delete users (and their vehicles)
        if user_ids:
            for user_id in user_ids:
                try:
                    user = ArchivedUser.objects.get(user_id=user_id)
                    # Delete associated vehicles
                    ArchivedVehicle.objects.filter(owner_id=user_id).delete()
                    user.delete()
                    deleted_users += 1
                except ArchivedUser.DoesNotExist:
                    continue
        
        # Delete individual vehicles
        if vehicle_ids:
            deleted_vehicles = ArchivedVehicle.objects.filter(vehicle_id__in=vehicle_ids).delete()[0]
        
        message = f'Successfully deleted {deleted_users} user(s) and {deleted_vehicles} vehicle(s).'
        messages.success(request, message)
        
        return JsonResponse({
            'success': True,
            'deleted_users': deleted_users,
            'deleted_vehicles': deleted_vehicles,
            'message': message
        })
    except Exception as e:
        logger.error(f"Error in bulk delete: {str(e)}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


# Keep old views for backward compatibility (redirect to unified view)
def view_archived_users(request):
    return redirect('view_archived_data')

def view_archived_vehicles(request):
    return redirect('view_archived_data')

def export_archived_users_csv(request):
    return redirect('export_archived_data_csv')

def export_archived_vehicles_csv(request):
    return redirect('export_archived_data_csv')
def external_user_registration(request):
    if request.method == 'POST':
        # Get form data
        full_name = request.POST.get('fullName')
        email = request.POST.get('email')
        phone = request.POST.get('phone')
        city = request.POST.get('city')

        phone_err, phone_canonical = registration_contact_error_and_canonical(
            phone
        )
        if phone_err:
            return render(request, 'external_register.html', {
                'error': phone_err,
                'form_data': request.POST,
            })
        
        # Generate user ID and random password
        user_id = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode('utf-8')[:8]
        temp_password = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode('utf-8')[:12]
        
        try:
            # Create Firebase Authentication user
            user = auth.create_user(
                email=email,
                email_verified=False,
                password=temp_password,
                display_name=full_name,
                disabled=False
            )
            
            # Create user data for Firestore
            user_data = {
                'userId': user_id,
                'fullName': full_name,
                'emailAddress': email,
                'contactNumber': phone_canonical,
                'city': city,
                'createdAt': datetime.datetime.now(),
                'role': 0,  # Regular user role
                'roleId': 0,
                'profilePicture': 'default_profile.png',
                'fcmToken': '',  # Will be set when user installs the app
                'enableIdCheck': False,
                'adminAddedUser': False
            }
            
            # Save to Firestore
            user_ref = db.collection('users').document(user_id)
            user_ref.set(user_data)
            user_ref.update(admin_added_user_update_payload(False))

            # Send welcome email with credentials
            send_welcome_email(email, full_name, temp_password)
            
            # Success - redirect to thank you page
            return render(request, 'registration_success.html')
            
        except Exception as e:
            # Error handling
            return render(request, 'external_register.html', {
                'error': f'Registration failed: {str(e)}',
                'form_data': request.POST
            })
    
    # GET request - show empty form
    return render(request, 'external_register.html')

def send_welcome_email(email, name, password):
    subject = 'Welcome to Sudo - Your Account Details'
    
    # Render HTML email template
    html_message = render_to_string('welcome_email.html', {
        'name': name,
        'email': email,
        'password': password,
        'login_url': 'https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB',
        'support_email': settings.SUPPORT_EMAIL
    })
    
    # Plain text version
    plain_message = f"""
    Welcome to Sudo, {name}!
    
    Your account has been successfully created. Here are your login details:
    
    Email: {email}
    Temporary Password: {password}
    
    Please login at: https://play.google.com/store/apps/details?id=com.sudotag.sudo&hl=en_GB
    
    We recommend changing your password after first login.
    
    If you have any questions, please contact our support team at {settings.SUPPORT_EMAIL}.
    
    Thank you,
    The Sudo Team
    """
    
    send_mail(
        subject=subject,
        message=plain_message,
        html_message=html_message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        fail_silently=False
    )


@csrf_exempt
def send_feedback(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            
            # Prepare email content
            context = {
                'name': data.get('name', 'User'),
                'email': data.get('email', ''),
                'vehicle': data.get('vehicle', ''),
                'rating': data.get('rating', 0),
                'feedback': data.get('feedback', 'No feedback provided'),
            }
            
            # Render email templates
            subject = f"New Feedback Received - Rating: {context['rating']}/5"
            text_content = render_to_string('feedback_email.txt', context)
            html_content = render_to_string('feedback_email.html', context)
            
            # Send email to admin
            send_mail(
                subject,
                text_content,
                settings.DEFAULT_FROM_EMAIL,
                [settings.FEEDBACK_EMAIL],
                html_message=html_content,
                fail_silently=False,
            )
            
            # Send confirmation to user
            if context['email']:
                user_subject = "Thank You for Your Feedback"
                user_text = render_to_string('feedback_user_email.txt', context)
                user_html = render_to_string('feedback_user_email.html', context)
                
                send_mail(
                    user_subject,
                    user_text,
                    settings.DEFAULT_FROM_EMAIL,
                    [context['email']],
                    html_message=user_html,
                    fail_silently=False,
                )
            
            return JsonResponse({'status': 'success'})
            
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    
    return JsonResponse({'status': 'error', 'message': 'Invalid request method'}, status=405)


@csrf_exempt
def send_feedback_notify(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            
            # Prepare email content
            context = {
                'contact_reason': data.get('contact_reason', 'Not specified'),
                'feedback': data.get('feedback', 'No feedback provided'),
                'rating': data.get('rating', 0),
                'vehicle_model': data.get('vehicle_model', 'Unknown vehicle'),
                'notification_method': data.get('notification_method', 'push')
            }
            
            # Render email templates
            subject = f"New Feedback Received - Rating: {context['rating']}/5"
            text_content = render_to_string('feedback_email_notify.txt', context)
            html_content = render_to_string('feedback_email_notify.html', context)
            
            # Send email to admin
            send_mail(
                subject,
                text_content,
                settings.DEFAULT_FROM_EMAIL,
                [settings.FEEDBACK_EMAIL],
                html_message=html_content,
                fail_silently=False,
            )
            
            return JsonResponse({'status': 'success'})
            
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)
    
    return JsonResponse({'status': 'error', 'message': 'Invalid request method'}, status=405)
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.conf import settings
import qrcode
import base64
from io import BytesIO

ACTIVE_TAG_EXTRA_MAX = 10_000_000


def active_qr_count(request):
    """Page to view and manually change the shown Active QRs count."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    from .models import ActiveTagDisplay
    try:
        _, real = _real_qr_counts()
        count_error = ''
    except Exception:
        logger.exception('active QR count page: real count failed')
        real, count_error = None, 'Could not read the real count from Firestore right now.'
    row = ActiveTagDisplay.objects.filter(pk=1).first()
    extra = row.extra if row else ActiveTagDisplay.DEFAULT_EXTRA
    return render(request, 'active_qr_count.html', {
        'real': real,
        'extra': extra,
        'shown': (real or 0) + extra,
        'row': row,
        'count_error': count_error,
        'extra_max': ACTIVE_TAG_EXTRA_MAX,
    })


@require_POST
def set_active_tag_extra(request):
    """Save the extra number added to the shown active-tag count.

    Accepts either `extra` (number to add) or `total` (the number to show;
    extra becomes total - real count).
    """
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    from .models import ActiveTagDisplay
    back = 'active_qr_count'
    raw_total = (request.POST.get('total') or '').strip()
    if raw_total:
        if not raw_total.isdigit():
            messages.error(request, 'Enter the total as a whole number.')
            return redirect(back)
        try:
            _, real = _real_qr_counts()
        except Exception:
            logger.exception('active tag total: real count failed')
            messages.error(request, 'Could not read the real count. Nothing was changed; try again.')
            return redirect(back)
        total = int(raw_total)
        if total < real:
            messages.error(request, f'The total cannot be below the real count ({real:,}).')
            return redirect(back)
        raw = str(total - real)
    else:
        raw = (request.POST.get('extra') or '').strip()
    if not raw.isdigit() or int(raw) > ACTIVE_TAG_EXTRA_MAX:
        messages.error(request, f'The extra must be a whole number from 0 to {ACTIVE_TAG_EXTRA_MAX:,}.')
        return redirect(back)
    extra = int(raw)
    who = str(request.session.get('admin_email') or request.session.get('admin') or '')
    # The app reads this doc live (appConfig is publicly readable, server-written only).
    try:
        db.collection('appConfig').document('activeTagDisplay').set(
            {'extra': extra, 'updatedAt': firestore.SERVER_TIMESTAMP}, merge=True)
    except Exception:
        logger.exception('active tag display Firestore write failed')
        messages.error(request, 'Could not update the app. Nothing was changed; try again.')
        return redirect(back)
    ActiveTagDisplay.objects.update_or_create(pk=1, defaults={'extra': extra, 'updated_by': who})
    logger.info('active tag display extra set to %s by %s', extra, who)
    messages.success(request, f'Active QRs now shows the real count + {extra:,} in the admin panel and the app.')
    return redirect(back)


def _manage_qrs_decorate(db, qr_data, user_cache, vehicle_cache):
    """Add the table thumbnail and, for assigned codes, the user and vehicle."""
    # OPTIMIZED: Only generate QR code image if we'll display it (lazy loading)
    # For table display, show plain QR code only (no template)
    try:
        # Create plain QR code for table display
        qr = qrcode.QRCode(
            version=3,
            error_correction=qrcode.constants.ERROR_CORRECT_H,
            box_size=4,
            border=2,
        )
        qr.add_data(f"{settings.BASE_DOMAIN}/admin/send-notification/{qr_data['doc_id']}/")
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color="black", back_color="white")

        # Convert to base64 for table display
        buffer = BytesIO()
        qr_img.save(buffer, format="PNG")
        qr_data['qr_code_base64'] = base64.b64encode(buffer.getvalue()).decode('utf-8')
    except Exception as e:
        qr_data['qr_code_base64'] = ''  # Skip if generation fails

    # Add user info if assigned
    if qr_data.get('isAssigned') and qr_data.get('userID'):
        if qr_data['userID'] not in user_cache:
            try:
                user_doc = db.collection('users').document(qr_data['userID']).get()
                user_cache[qr_data['userID']] = user_doc.to_dict() if user_doc.exists else None
            except:
                user_cache[qr_data['userID']] = None

        qr_data['user'] = user_cache[qr_data['userID']]

    # Add vehicle info if assigned
    if qr_data.get('isAssigned') and qr_data.get('vehicleID'):
        if qr_data['vehicleID'] not in vehicle_cache:
            try:
                vehicle_doc = db.collection('vehicles').document(qr_data['vehicleID']).get()
                vehicle_cache[qr_data['vehicleID']] = vehicle_doc.to_dict() if vehicle_doc.exists else None
            except:
                vehicle_cache[qr_data['vehicleID']] = None

        qr_data['vehicle'] = vehicle_cache[qr_data['vehicleID']]
        if qr_data['vehicle']:
            from .vehicle_photos import enrich_vehicle_for_admin
            qr_data['vehicle'] = enrich_vehicle_for_admin(qr_data['vehicle'])


def manage_qrs(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    db = _store_db()
    user_cache = {}
    vehicle_cache = {}
    export_all = request.GET.get('export') == 'pdf'
    search_query = request.GET.get('search')

    try:
        qrs_ref = db.collection('qrcodes')
        query = qrs_ref
        
        # Handle filters
        status_filter = request.GET.get('status')
        search_query = request.GET.get('search')
        # Old (light) and Dark stickers are listed separately: ?theme=light|dark, empty = both.
        theme_filter = request.GET.get('theme') if request.GET.get('theme') in ('light', 'dark') else ''
        theme_counts = {'light': 0, 'dark': 0}
        
        if status_filter == 'active':
            query = query.where(filter=FieldFilter('isAssigned', '==', True))
        elif status_filter == 'inactive':
            query = query.where(filter=FieldFilter('isAssigned', '==', False))
        
        # OPTIMIZED: Limit query results to reduce loading time
        # Get pagination info first
        page = request.GET.get('page', 1)
        items_per_page = 20  # Increased from 10 for better UX

        # Accurate total from Firestore (respects the status filter).
        # This does NOT download documents, just an aggregation count.
        total_qr_count = None
        try:
            count_result = query.count().get()
            if count_result and count_result[0]:
                total_qr_count = int(count_result[0][0].value)
        except Exception:
            total_qr_count = None

        # For now, we'll still need to load all for search, but limit processing
        # In production, consider implementing Firestore cursor-based pagination
        load_limit = 500
        qr_docs = list(query.limit(load_limit).stream())  # Limit to 500 max for performance
        loaded_count = len(qr_docs)
        
        # Prepare QR data with additional user/vehicle info
        qrs = []
        
        for doc in qr_docs:
            qr_data = doc.to_dict() or {}
            if qr_data.get('purpose') == MULTIPURPOSE_CALL_BRIDGE_PURPOSE:
                continue
            qr_data['doc_id'] = doc.id
            
            # Thumbnails and user/vehicle lookups are slow (one Firestore read + one QR render each),
            # so they run only for the rows on screen. Search and PDF export need them for every row.
            if search_query or export_all:
                _manage_qrs_decorate(db, qr_data, user_cache, vehicle_cache)

            # Apply search filter if provided
            if search_query:
                search_lower = search_query.lower()
                matches = False
                
                # Check QR ID
                if search_lower in doc.id.lower():
                    matches = True
                
                # Check user info
                if not matches and qr_data.get('user'):
                    user = qr_data['user']
                    if (search_lower in user.get('fullName', '').lower() or 
                        search_lower in user.get('emailAddress', '').lower() or 
                        search_lower in user.get('contactNumber', '').lower()):
                        matches = True
                
                # Check vehicle info
                if not matches and qr_data.get('vehicle'):
                    vehicle = qr_data['vehicle']
                    if (search_lower in vehicle.get('ownerFullName', '').lower() or 
                        search_lower in vehicle.get('registrationNumber', '').lower() or 
                        search_lower in vehicle.get('make', '').lower() or 
                        search_lower in vehicle.get('model', '').lower()):
                        matches = True
                
                if not matches:
                    continue
            
            theme_key = 'dark' if qr_data.get('stickerTheme') == 'dark' else 'light'
            qr_data['theme_key'] = theme_key
            theme_counts[theme_key] += 1
            if theme_filter and theme_key != theme_filter:
                continue
            qrs.append(qr_data)
            
        # Sort by last created first
        def _created_sort_key(item):
            # Some docs have no createdDateTime (or a string); comparing those with datetimes raised
            # TypeError and broke the whole page, including right after a delete.
            value = item.get('createdDateTime')
            try:
                return (1, value.timestamp()) if value is not None else (0, 0.0)
            except Exception:
                return (0, 0.0)

        qrs.sort(key=_created_sort_key, reverse=True)
            
        if not qrs:
            messages.info(request, 'No QR codes found matching your criteria')

    except Exception as e:
        messages.error(request, f'Error accessing database: {str(e)}')
        qrs = []
        theme_filter = ''
        theme_counts = {'light': 0, 'dark': 0}
        total_qr_count = 0
        loaded_count = 0
        load_limit = 500

    # Pagination (already defined above)
    
    paginator = Paginator(qrs, items_per_page)
    
    try:
        qrs_page = paginator.page(page)
    except PageNotAnInteger:
        qrs_page = paginator.page(1)
    except EmptyPage:
        qrs_page = paginator.page(paginator.num_pages)

    # Decorate only the visible rows (everything was already decorated for search / export).
    if not (search_query or export_all):
        for _row in qrs_page.object_list:
            _manage_qrs_decorate(db, _row, user_cache, vehicle_cache)

    # Handle export request
    if request.GET.get('export') == 'pdf':
        return export_qrs_pdf(request, qrs)
    
    # If aggregation count failed, fall back to best available number
    if total_qr_count is None:
        total_qr_count = paginator.count

    return render(request, 'manage_qrs.html', {
        'qrs': qrs_page,
        'paginator': paginator,
        'status_filter': status_filter,
        'search_query': search_query,
        'theme_filter': theme_filter,
        'theme_counts': theme_counts,
        'total_qr_count': total_qr_count,
        'filtered_count': paginator.count,
        'loaded_count': loaded_count,
        'load_limit': load_limit,
        'messages': get_message_list(request)
    })


def _build_manage_qrs_redirect(request):
    """Build a redirect back to manage_qrs preserving filter/pagination."""
    from urllib.parse import urlencode

    q = {}
    page = request.POST.get('page') or request.GET.get('page')
    status = request.POST.get('status') or request.GET.get('status')
    search = request.POST.get('search') or request.GET.get('search')
    theme = request.POST.get('theme') or request.GET.get('theme')
    if theme in ('light', 'dark'):
        q['theme'] = theme
    if page:
        q['page'] = page
    if status:
        q['status'] = status
    if search:
        q['search'] = search
    url = reverse('manage_qrs')
    if q:
        url += '?' + urlencode(q)
    return redirect(url)


_QR_DELETE_TIMEOUT = 20  # seconds; without it a dropped connection hangs for 5 minutes


def _qr_delete_error_text(exc):
    """Short, readable reason instead of a raw gRPC/Firestore dump."""
    text = str(exc)
    low = text.lower()
    if any(k in low for k in ('unreachable', 'unavailable', 'deadline', 'timeout', 'timed out', 'connect')):
        return 'Could not reach Firestore (check your internet connection). Nothing was deleted; try again.'
    if 'permission' in low or 'unauthenticated' in low:
        return 'Firestore refused the delete (permission problem). Nothing was deleted.'
    return f'Could not delete QR code: {text[:200]}'


@require_POST
def delete_qr_code(request, qr_id):
    """Remove an unassigned QR document from Firestore (reduces unused pool / DB size)."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    db = _store_db()
    try:
        doc_ref = db.collection('qrcodes').document(qr_id)
        snap = doc_ref.get(timeout=_QR_DELETE_TIMEOUT)
        if not snap.exists:
            messages.error(request, 'QR code not found. It may have already been deleted.')
            return _build_manage_qrs_redirect(request)

        data = snap.to_dict() or {}
        if data.get('isAssigned'):
            messages.error(
                request,
                'Cannot delete an assigned QR code. It is linked to a user or vehicle; use Unassign first.'
            )
            return _build_manage_qrs_redirect(request)

        doc_ref.delete(timeout=_QR_DELETE_TIMEOUT)
        messages.success(request, f'Inactive QR code was deleted ({qr_id}).')
    except Exception as e:
        logger.exception('delete_qr_code failed for %s', qr_id)
        messages.error(request, _qr_delete_error_text(e))

    return _build_manage_qrs_redirect(request)


@require_POST
def bulk_delete_qr_codes(request):
    """Delete multiple inactive QR codes in a single batch."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    qr_ids = request.POST.getlist('qr_ids')
    qr_ids = [qid.strip() for qid in qr_ids if qid and qid.strip()]

    if not qr_ids:
        messages.warning(request, 'No QR codes were selected for deletion.')
        return _build_manage_qrs_redirect(request)

    # Hard cap per request to stay well under Firestore batch limits (500) and keep UI snappy.
    MAX_BULK = 200
    if len(qr_ids) > MAX_BULK:
        messages.warning(
            request,
            f'You selected {len(qr_ids)} QR codes; only the first {MAX_BULK} will be deleted in this request.'
        )
        qr_ids = qr_ids[:MAX_BULK]

    db = _store_db()
    deleted = 0
    skipped_assigned = 0
    not_found = 0
    errors = 0

    try:
        batch = db.batch()
        to_delete_refs = []
        for qid in qr_ids:
            try:
                ref = db.collection('qrcodes').document(qid)
                snap = ref.get(timeout=_QR_DELETE_TIMEOUT)
                if not snap.exists:
                    not_found += 1
                    continue
                if (snap.to_dict() or {}).get('isAssigned'):
                    skipped_assigned += 1
                    continue
                batch.delete(ref)
                to_delete_refs.append(ref)
            except Exception:
                errors += 1

        if to_delete_refs:
            batch.commit(timeout=_QR_DELETE_TIMEOUT)
            deleted = len(to_delete_refs)
    except Exception as e:
        logger.exception('bulk_delete_qr_codes failed')
        messages.error(request, _qr_delete_error_text(e))
        return _build_manage_qrs_redirect(request)

    if deleted:
        messages.success(request, f'Successfully deleted {deleted} inactive QR code{"s" if deleted != 1 else ""}.')

    notes = []
    if skipped_assigned:
        notes.append(f'{skipped_assigned} skipped (assigned/active)')
    if not_found:
        notes.append(f'{not_found} not found')
    if errors:
        notes.append(f'{errors} errored')
    if notes:
        messages.warning(request, 'Some items were not deleted: ' + ', '.join(notes) + '.')

    if not deleted and not notes:
        messages.info(request, 'No QR codes were deleted.')

    return _build_manage_qrs_redirect(request)


@require_POST
def unassign_qr_code(request, qr_id):
    """
    Deactivate an assigned vehicle QR: the QR returns to the inactive pool and the
    linked vehicle (if it still exists and points at this QR) loses its QR link.
    The user and vehicle documents themselves are kept.
    """
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    qr_ref = db.collection('qrcodes').document(qr_id)

    @_transactional
    def _unassign(transaction):
        snap = qr_ref.get(transaction=transaction)
        if not snap.exists:
            return 'missing'
        data = snap.to_dict() or {}
        if not data.get('isAssigned'):
            return 'already'
        vehicle_id = str(data.get('vehicleID') or '').strip()
        vehicle_ref = db.collection('vehicles').document(vehicle_id) if vehicle_id else None
        vehicle_snap = vehicle_ref.get(transaction=transaction) if vehicle_ref else None
        transaction.update(qr_ref, {
            'isAssigned': False,
            'userID': firestore.DELETE_FIELD,
            'vehicleID': firestore.DELETE_FIELD,
            'assignedAt': firestore.DELETE_FIELD,
            'lastUpdated': firestore.SERVER_TIMESTAMP,
        })
        if (
            vehicle_snap is not None
            and vehicle_snap.exists
            and str((vehicle_snap.to_dict() or {}).get('qrCodeId') or '') == qr_id
        ):
            transaction.update(vehicle_ref, {
                'qrCodeId': firestore.DELETE_FIELD,
                'isQrGenerated': False,
            })
        return 'ok'

    try:
        result = _unassign(db.transaction())
    except Exception:
        logger.exception('unassign_qr_code failed for %s', qr_id)
        messages.error(request, 'Could not unassign QR code. Please try again.')
        return _build_manage_qrs_redirect(request)

    if result == 'missing':
        messages.error(request, 'QR code not found.')
    elif result == 'already':
        messages.info(request, f'QR code {qr_id} is already inactive.')
    else:
        logger.info('Admin %s unassigned QR %s', request.session.get('email'), qr_id)
        messages.success(
            request,
            f'QR code {qr_id} is now inactive. Scanning it will open activation again.',
        )
    return _build_manage_qrs_redirect(request)


def export_qrs_pdf(request, qrs):
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="qr_codes_export.pdf"'

    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Image, Paragraph, Spacer, Table, TableStyle, PageBreak
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    import pytz

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter,
                          leftMargin=0.5*inch,
                          rightMargin=0.5*inch,
                          topMargin=0.5*inch,
                          bottomMargin=0.5*inch)
    elements = []

    # Styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        name="Title",
        fontSize=14,
        alignment=1,  # CENTER
        fontName="Helvetica-Bold",
        spaceAfter=12,
        textColor=colors.black
    )
    
    date_style = ParagraphStyle(
        name="Date",
        fontSize=10,
        alignment=1,  # CENTER
        fontName="Helvetica",
        spaceAfter=6,
        textColor=colors.darkgrey
    )
    
    # Title and date
    elements.append(Paragraph("QR Codes Export", title_style))
    ist = pytz.timezone('Asia/Kolkata')
    current_datetime = datetime.datetime.now(ist)
    date_str = current_datetime.strftime("%A, %B %d, %Y - %I:%M %p")
    elements.append(Paragraph(f"Generated on: {date_str}", date_style))
    
    if request.GET.get('status'):
        elements.append(Paragraph(f"Status: {request.GET.get('status').capitalize()}", date_style))
    if request.GET.get('search'):
        elements.append(Paragraph(f"Search: {request.GET.get('search')}", date_style))
    
    elements.append(Spacer(1, 24))

    # QR code display settings
    qr_size = 1.5 * inch
    items_per_row = 3
    items_per_page = items_per_row * 3  # 3 rows per page
    
    for i, qr in enumerate(qrs):
        if i > 0 and i % items_per_page == 0:
            elements.append(PageBreak())
        
        if i % items_per_row == 0:
            # Start new row
            row_data = []
        
        # Create QR image
        qr_img = Image(BytesIO(base64.b64decode(qr['qr_code_base64'])),
                      width=qr_size, height=qr_size)
        
        # Create info text
        info = [
            Paragraph(f"<b>QR ID:</b> {qr['doc_id'][:12]}...", styles['Normal']),
            Paragraph(f"<b>Status:</b> {'Active' if qr.get('isAssigned') else 'Inactive'}", styles['Normal'])
        ]
        
        if qr.get('user'):
            info.append(Paragraph(f"<b>User:</b> {qr['user'].get('fullName', '')}", styles['Normal']))
        
        if qr.get('vehicle'):
            info.append(Paragraph(f"<b>Vehicle:</b> {qr['vehicle'].get('registrationNumber', '')}", styles['Normal']))
        
        # Combine QR and info
        item_table = Table([
            [qr_img],
            info
        ], colWidths=qr_size)
        
        row_data.append(item_table)
        
        if (i + 1) % items_per_row == 0 or i == len(qrs) - 1:
            # Complete the row
            row_table = Table([row_data], colWidths=[qr_size]*len(row_data))
            row_table.setStyle(TableStyle([
                ('ALIGN', (0,0), (-1,-1), 'CENTER'),
                ('VALIGN', (0,0), (-1,-1), 'TOP'),
                ('LEFTPADDING', (0,0), (-1,-1), 10),
                ('RIGHTPADDING', (0,0), (-1,-1), 10),
            ]))
            elements.append(row_table)
            elements.append(Spacer(1, 12))

    doc.build(elements)
    pdf = buffer.getvalue()
    buffer.close()
    response.write(pdf)
    return response

def regenerate_qr(request, qr_id):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    db = _store_db()
    
    try:
        # Get existing QR code data
        qr_ref = db.collection('qrcodes').document(qr_id)
        qr_doc = qr_ref.get()
        
        if not qr_doc.exists:
            messages.error(request, 'QR code not found')
            return redirect('manage_qrs')
        
        # Light or dark: ?theme= wins, else the theme saved when it was generated.
        theme = dark_sticker.normalize_theme(
            request.GET.get('theme') or (qr_doc.to_dict() or {}).get('stickerTheme')
        )
        if theme == 'dark':
            response = HttpResponse(
                dark_sticker.png_bytes(qr_id),
                content_type='image/png',
            )
            response['Content-Disposition'] = f'attachment; filename="qr_{qr_id}_dark.png"'
            return response

        # Generate the same QR code again
        qr = qrcode.QRCode(
            version=3,
            error_correction=qrcode.constants.ERROR_CORRECT_H,
            box_size=12,
            border=0,
        )
        qr.add_data(f"{settings.BASE_DOMAIN}/admin/send-notification/{qr_id}/")
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color="black", back_color="white")

        # Open template image
        template_path = os.path.join(settings.BASE_DIR, 'admin_app', 'static', 'images', 'car.png')
        if not os.path.exists(template_path):
            messages.error(request, 'Template image not found')
            return redirect('manage_qrs')

        template_img = _load_sticker_template(template_path)
        qr_size, qr_x, qr_y = _get_fasttag_qr_layout(template_img)

        qr_img = _trim_and_resize_qr_for_sticker(qr_img, qr_size)
        
        # Paste QR code inside orange bracket area on right side
        final_img = template_img.copy()
        final_img.paste(qr_img, (qr_x, qr_y))

        # Save to buffer
        buffer = BytesIO()
        final_img.save(
            buffer,
            format="PNG",
            dpi=(_STICKER_PRINT_DPI, _STICKER_PRINT_DPI),
        )
        
        # Prepare response
        response = HttpResponse(content_type='image/png')
        response['Content-Disposition'] = f'attachment; filename="qr_{qr_id}.png"'
        response.write(buffer.getvalue())
        buffer.close()
        
        return response

    except Exception as e:
        messages.error(request, f'Error regenerating QR code: {str(e)}')
        return redirect('manage_qrs')
    
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image, Table, TableStyle, PageBreak
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.units import inch
from io import BytesIO
import qrcode
import base64
import pytz
from datetime import datetime

def export_orders_with_qr(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    if request.method != 'POST':
        return HttpResponse("Method not allowed", status=405)
    
    order_ids = request.POST.getlist('order_ids')
    if not order_ids:
        return HttpResponse("No orders selected", status=400)
    
    try:
        # Fetch selected orders
        orders = []
        for order_id in order_ids:
            order_ref = db.collection('orders').document(order_id)
            order_doc = order_ref.get()
            if order_doc.exists:
                order = order_doc.to_dict()
                order['id'] = order_id
                orders.append(order)
        
        if not orders:
            return HttpResponse("No orders found", status=404)
        
        # Create PDF with professional invoice design
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = 'attachment; filename="invoices.pdf"'
        
        buffer = BytesIO()
        # Set smaller margins to utilize more space
        doc = SimpleDocTemplate(buffer, pagesize=letter,
                              leftMargin=0.4*inch,
                              rightMargin=0.4*inch,
                              topMargin=0.4*inch,
                              bottomMargin=0.4*inch)
        
        elements = []
        
        # Styles
        styles = getSampleStyleSheet()
        
        # Custom styles with SudoTag branding
        title_style = ParagraphStyle(
            'Title',
            parent=styles['Heading1'],
            fontSize=24,
            alignment=1,
            textColor=colors.HexColor("#0d6efd"),
            spaceAfter=5,
            fontName='Helvetica-Bold'
        )
        
        brand_style = ParagraphStyle(
            'Brand',
            parent=styles['Normal'],
            fontSize=20,
            alignment=1,
            textColor=colors.HexColor("#0d6efd"),
            spaceAfter=8,
            fontName='Helvetica-Bold'
        )
        
        company_style = ParagraphStyle(
            'Company',
            parent=styles['Normal'],
            fontSize=10,
            alignment=1,
            textColor=colors.HexColor("#6c757d"),
            spaceAfter=3,
            fontName='Helvetica'
        )
        
        info_style = ParagraphStyle(
            'Info',
            parent=styles['Normal'],
            fontSize=9,
            alignment=1,
            spaceAfter=2,
            textColor=colors.HexColor("#495057")
        )
        
        normal_style = ParagraphStyle(
            'Normal',
            parent=styles['Normal'],
            fontSize=9,
            spaceAfter=2,
            textColor=colors.HexColor("#212529")
        )
        
        bold_style = ParagraphStyle(
            'Bold',
            parent=styles['Normal'],
            fontSize=10,
            fontName='Helvetica-Bold',
            spaceAfter=3,
            textColor=colors.HexColor("#212529")
        )
        
        section_header_style = ParagraphStyle(
            'SectionHeader',
            parent=styles['Normal'],
            fontSize=11,
            fontName='Helvetica-Bold',
            textColor=colors.HexColor("#0d6efd"),
            spaceAfter=5
        )
        
        footer_style = ParagraphStyle(
            'Footer',
            parent=styles['Normal'],
            fontSize=8,
            alignment=1,
            textColor=colors.HexColor("#6c757d"),
            spaceAfter=0
        )
        
        # Add each invoice
        for order in orders:
            # Invoice Header with SudoTag Branding
            elements.append(Paragraph("INVOICE", title_style))
            elements.append(Spacer(1, 5))
            
            # SudoTag Brand Name
            elements.append(Paragraph("SudoTag", brand_style))
            
            # Company Info - Centered with better spacing
            elements.append(Paragraph("Your Trusted Vehicle Management Partner", company_style))
            elements.append(Paragraph("Email: support@sudotag.com", info_style))
            elements.append(Paragraph("Website: www.sudotag.com", info_style))
            elements.append(Spacer(1, 15))
            
            # Invoice Details - Properly aligned in a table
            ist = pytz.timezone('Asia/Kolkata')
            
            # Use order timestamp if available, otherwise use current date
            order_timestamp = order.get('timestamp')
            if order_timestamp:
                # Handle Firestore timestamp
                if hasattr(order_timestamp, 'to_datetime'):
                    order_date = order_timestamp.to_datetime()
                elif hasattr(order_timestamp, 'date') and hasattr(order_timestamp, 'astimezone'):
                    # It's a datetime object
                    order_date = order_timestamp
                else:
                    order_date = now()
                
                # Ensure timezone-aware and convert to IST
                if order_date.tzinfo is None:
                    order_date = pytz.utc.localize(order_date)
                order_date = order_date.astimezone(ist)
            else:
                order_date = now().astimezone(ist)
            
            invoice_data = Table([
                [
                    Paragraph(f"<b>INVOICE #:</b> {order['id']}", normal_style),
                    Paragraph(f"<b>DATE:</b> {order_date.strftime('%A, %B %d, %Y - %I:%M %p')}", normal_style),
                ]
            ], colWidths=[3.2*inch, 2.3*inch])
            
            invoice_data.setStyle(TableStyle([
                ('VALIGN', (0,0), (-1,0), 'TOP'),
                ('ALIGN', (0,0), (0,0), 'LEFT'),
                ('ALIGN', (1,0), (1,0), 'RIGHT'),
                ('LEFTPADDING', (0,0), (0,0), 0),
                ('RIGHTPADDING', (1,0), (1,0), 0),
                ('BOTTOMPADDING', (0,0), (-1,0), 10),
                ('TOPPADDING', (0,0), (-1,0), 5),
            ]))
            
            elements.append(invoice_data)
            elements.append(Spacer(1, 12))
            
            # Bill To and Ship To in two columns - Proper alignment
            address = order.get('address', {})
            
            # Create address tables with proper structure
            bill_to_table = Table([
                [Paragraph("BILL TO:", section_header_style)],
                [Paragraph(order.get('fullName', ''), normal_style)],
                [Paragraph(order.get('mobile', ''), normal_style)],
                [Paragraph(f"{address.get('houseNumber', '')} {address.get('street', '')}", normal_style)],
                [Paragraph(f"{address.get('city', '')}, {address.get('state', '')}", normal_style)],
                [Paragraph(f"PIN: {address.get('pincode', '')}", normal_style)],
            ], colWidths=[2.8*inch])
            
            bill_to_table.setStyle(TableStyle([
                ('LEFTPADDING', (0,0), (-1,-1), 0),
                ('RIGHTPADDING', (0,0), (-1,-1), 0),
                ('BOTTOMPADDING', (0,0), (-1,-1), 3),
            ]))
            
            ship_to_table = Table([
                [Paragraph("SHIP TO:", section_header_style)],
                [Paragraph(order.get('fullName', ''), normal_style)],
                [Paragraph(f"{address.get('houseNumber', '')} {address.get('street', '')}", normal_style)],
                [Paragraph(f"{address.get('city', '')}, {address.get('state', '')}", normal_style)],
                [Paragraph(f"PIN: {address.get('pincode', '')}", normal_style)],
            ], colWidths=[2.8*inch])
            
            ship_to_table.setStyle(TableStyle([
                ('LEFTPADDING', (0,0), (-1,-1), 0),
                ('RIGHTPADDING', (0,0), (-1,-1), 0),
                ('BOTTOMPADDING', (0,0), (-1,-1), 3),
            ]))
            
            # Combine both address tables side by side
            address_table = Table([
                [bill_to_table, ship_to_table]
            ], colWidths=[2.75*inch, 2.75*inch])
            
            address_table.setStyle(TableStyle([
                ('VALIGN', (0,0), (-1,0), 'TOP'),
                ('ALIGN', (0,0), (0,0), 'LEFT'),
                ('ALIGN', (1,0), (1,0), 'LEFT'),
                ('LEFTPADDING', (0,0), (-1,0), 0),
                ('RIGHTPADDING', (0,0), (-1,0), 0),
            ]))
            
            elements.append(address_table)
            elements.append(Spacer(1, 15))
            
            # Items Table - Proper column widths and alignment
            # Total width should be approximately 5.5 inches (page width minus margins)
            items_header = Table([
                ['ITEM #', 'DESCRIPTION', 'QTY', 'PRICE', 'TOTAL']
            ], colWidths=[0.6*inch, 3.0*inch, 0.6*inch, 0.8*inch, 0.8*inch])
            
            items_header.setStyle(TableStyle([
                ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#0d6efd")),
                ('TEXTCOLOR', (0,0), (-1,0), colors.white),
                ('ALIGN', (0,0), (0,0), 'CENTER'),
                ('ALIGN', (1,0), (1,0), 'LEFT'),
                ('ALIGN', (2,0), (2,0), 'CENTER'),
                ('ALIGN', (3,0), (3,0), 'RIGHT'),
                ('ALIGN', (4,0), (4,0), 'RIGHT'),
                ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
                ('FONTSIZE', (0,0), (-1,0), 10),
                ('BOTTOMPADDING', (0,0), (-1,0), 8),
                ('TOPPADDING', (0,0), (-1,0), 6),
                ('RIGHTPADDING', (3,0), (4,0), 8),
            ]))
            elements.append(items_header)
            
            # Order Item - Make sure quantity is included
            amount = float(order.get('amount', 0))
            quantity = order.get('quantity', 1)
            unit_price = amount / quantity if quantity > 0 else amount
            
            # Use "Rs." instead of ₹ symbol for better PDF compatibility
            item_data = Table([
                ['1', order.get('selectedItem', '').upper(), str(quantity), f"Rs. {unit_price:.2f}", f"Rs. {amount:.2f}"]
            ], colWidths=[0.6*inch, 3.0*inch, 0.6*inch, 0.8*inch, 0.8*inch])
            
            item_data.setStyle(TableStyle([
                ('ALIGN', (0,0), (0,0), 'CENTER'),
                ('ALIGN', (1,0), (1,0), 'LEFT'),
                ('ALIGN', (2,0), (2,0), 'CENTER'),
                ('ALIGN', (3,0), (3,0), 'RIGHT'),
                ('ALIGN', (4,0), (4,0), 'RIGHT'),
                ('FONTNAME', (0,0), (-1,0), 'Helvetica'),
                ('FONTSIZE', (0,0), (-1,0), 9),
                ('BOTTOMPADDING', (0,0), (-1,0), 8),
                ('TOPPADDING', (0,0), (-1,0), 6),
                ('GRID', (0,0), (-1,0), 0.5, colors.HexColor("#e5e7eb")),
                ('VALIGN', (0,0), (-1,0), 'MIDDLE'),
                ('RIGHTPADDING', (3,0), (4,0), 8),
            ]))
            elements.append(item_data)
            elements.append(Spacer(1, 12))
            
            # Grand Total - Proper alignment and label
            grand_total_data = Table([
                ['', '', '', Paragraph("<b>GRAND TOTAL:</b>", bold_style), Paragraph(f"<b>Rs. {amount:.2f}</b>", bold_style)]
            ], colWidths=[0.6*inch, 3.0*inch, 0.6*inch, 1.0*inch, 0.8*inch])
            
            grand_total_data.setStyle(TableStyle([
                ('ALIGN', (3,0), (3,0), 'RIGHT'),
                ('ALIGN', (4,0), (4,0), 'RIGHT'),
                ('VALIGN', (3,0), (4,0), 'MIDDLE'),
                ('FONTSIZE', (3,0), (4,0), 11),
                ('BOTTOMPADDING', (0,0), (-1,0), 10),
                ('TOPPADDING', (0,0), (-1,0), 8),
                ('TEXTCOLOR', (3,0), (4,0), colors.HexColor("#0d6efd")),
                ('FONTNAME', (3,0), (4,0), 'Helvetica-Bold'),
                ('RIGHTPADDING', (4,0), (4,0), 8),
            ]))
            elements.append(grand_total_data)
            elements.append(Spacer(1, 15))
            
            # Footer with SudoTag branding
            elements.append(Spacer(1, 20))
            footer_text = "www.sudotag.com | support@sudotag.com"
            footer = Paragraph(footer_text, footer_style)
            elements.append(footer)
            
            # SudoTag brand name at bottom
            elements.append(Spacer(1, 5))
            elements.append(Paragraph("SudoTag", ParagraphStyle(
                'FooterCompany',
                parent=styles['Normal'],
                fontSize=12,
                alignment=1,
                textColor=colors.HexColor("#0d6efd"),
                fontName='Helvetica-Bold'
            )))
            elements.append(Paragraph("Thank you for your business!", ParagraphStyle(
                'ThankYou',
                parent=styles['Normal'],
                fontSize=9,
                alignment=1,
                textColor=colors.HexColor("#6c757d"),
                spaceAfter=0
            )))
            
            # Add page break if not last order
            if order != orders[-1]:
                elements.append(PageBreak())
        
        doc.build(elements)
        pdf = buffer.getvalue()
        buffer.close()
        response.write(pdf)
        return response
    
    except Exception as e:
        import traceback
        print(f"Error: {str(e)}")
        print(traceback.format_exc())
        return HttpResponse(f"Error generating PDF: {str(e)}", status=500)


def assign_qr(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    db = _store_db()
    
    if request.method == 'POST' and request.POST.get('qr_kind') == 'multipurpose':
        from .multipurpose_admin import assign_multipurpose_from_assign_page
        return assign_multipurpose_from_assign_page(request)

    if request.method == 'POST':
        try:
            qr_id = request.POST.get('qr_id')
            user_id = request.POST.get('user_id')
            vehicle_id = request.POST.get('vehicle_id')
            
            if not all([qr_id, user_id, vehicle_id]):
                messages.error(request, 'All fields are required')
                return redirect('assign_qr')
            
            # Verify QR exists and is not assigned
            qr_ref = db.collection('qrcodes').document(qr_id)
            qr_doc = qr_ref.get()
            
            if not qr_doc.exists:
                messages.error(request, 'QR code not found')
                return redirect('assign_qr')
            
            qr_data = qr_doc.to_dict()
            if qr_data.get('isAssigned', False):
                messages.error(request, 'QR code is already assigned')
                return redirect('assign_qr')
            
            # Verify user exists
            user_ref = db.collection('users').document(user_id)
            if not user_ref.get().exists:
                messages.error(request, 'User not found')
                return redirect('assign_qr')
            
            # Verify vehicle exists and belongs to user
            vehicle_ref = db.collection('vehicles').document(vehicle_id)
            vehicle_doc = vehicle_ref.get()
            
            if not vehicle_doc.exists:
                messages.error(request, 'Vehicle not found')
                return redirect('assign_qr')
            
            vehicle_data = vehicle_doc.to_dict()
            if vehicle_data.get('ownerId') != user_id:
                messages.error(request, 'Vehicle does not belong to the selected user')
                return redirect('assign_qr')

            existing_qr = str(vehicle_data.get('qrCodeId') or '').strip()
            if existing_qr and existing_qr != qr_id:
                messages.error(
                    request,
                    f'This vehicle already has QR {existing_qr}. Unassign that QR first.',
                )
                return redirect('assign_qr')

            # Mark QR assigned and link the vehicle in one transaction so a
            # concurrent web activation cannot claim the same QR.
            ist = pytz.timezone('Asia/Kolkata')
            stamp = now().astimezone(ist)

            @_transactional
            def _assign(transaction):
                snap = qr_ref.get(transaction=transaction)
                if not snap.exists or (snap.to_dict() or {}).get('isAssigned'):
                    raise QrAlreadyAssigned()
                transaction.update(qr_ref, {
                    'isAssigned': True,
                    'userID': user_id,
                    'vehicleID': vehicle_id,
                    'assignedAt': stamp,
                    'lastUpdated': stamp,
                })
                transaction.update(vehicle_ref, {
                    'qrCodeId': qr_id,
                    'isQrGenerated': True,
                })

            try:
                _assign(db.transaction())
            except QrAlreadyAssigned:
                messages.error(request, 'QR code is already assigned')
                return redirect('assign_qr')
            
            # Update user to enable ID check
            user_ref.update({
                'enableIdCheck': True
            })
            
            # Success message - stay on same page
            messages.success(request, f'QR code {qr_id} successfully assigned to user!')
            
            # Return the same form but with success message
            return redirect('assign_qr')
            
        except Exception as e:
            messages.error(request, f'Error assigning QR code: {str(e)}')
            return redirect('assign_qr')
    
    # GET request - show assignment form
    try:
        # Get search parameters
        search_qr = request.GET.get('search_qr', '')
        search_user = request.GET.get('search_user', '')
        
        # Get unassigned QR codes with search filter
        qr_query = db.collection('qrcodes').where(filter=FieldFilter('isAssigned', '==', False))
        
        qr_list = []
        for qr in qr_query.stream():
            qr_data = qr.to_dict()
            qr_data['id'] = qr.id
            
            # Apply QR search filter if provided
            if search_qr and search_qr.lower() not in qr.id.lower():
                continue
                
            qr_list.append(qr_data)
        
        # Get users with vehicles but no QR assigned
        users_with_vehicles = []
        mp_users = []
        users_query = db.collection('users')
        
        # If user search is provided, filter users
        if search_user:
            users_ref = users_query.stream()
        else:
            users_ref = users_query.stream()
        
        for user in users_ref:
            user_data = user.to_dict()
            user_data['id'] = user.id
            
            # Apply user search filter
            if search_user:
                search_lower = search_user.lower()
                matches_search = (
                    search_lower in user_data.get('fullName', '').lower() or
                    search_lower in user_data.get('emailAddress', '').lower() or
                    search_lower in user.id.lower()
                )
                if not matches_search:
                    continue
            
            # Get user's vehicles without QR codes
            vehicles_ref = db.collection('vehicles')\
                .where(filter=FieldFilter('ownerId', '==', user.id))\
                .where(filter=FieldFilter('isQrGenerated', '==', False))\
                .stream()
            
            user_vehicles = []
            for vehicle in vehicles_ref:
                vehicle_data = vehicle.to_dict()
                vehicle_data['id'] = vehicle.id
                user_vehicles.append(vehicle_data)
            
            if user_vehicles:
                user_data['vehicles'] = user_vehicles
                users_with_vehicles.append(user_data)
            if len(mp_users) < 200:
                mp_users.append({
                    'id': user.id,
                    'name': str(user_data.get('fullName') or ''),
                    'email': str(user_data.get('emailAddress') or ''),
                    'phone': normalize_phone_number(user_data.get('contactNumber')) or '',
                    'city': str(user_data.get('city') or ''),
                })

        try:
            from .multipurpose_admin import inactive_multipurpose_rows
            mp_qrs = inactive_multipurpose_rows()
        except Exception:
            mp_qrs = []
        
        context = {
            'unassigned_qrs': qr_list,
            'users_with_vehicles': users_with_vehicles,
            'mp_qrs': mp_qrs,
            'mp_users': mp_users,
            'mp_categories': MULTIPURPOSE_CATEGORIES,
            'extra_links': [],
            'qr_kind': request.GET.get('qr_kind') or 'vehicle',
            'search_qr': search_qr,
            'search_user': search_user,
            'messages': get_message_list(request)
        }
        
        return render(request, 'assign_qr.html', context)
        
    except Exception as e:
        messages.error(request, f'Error loading data: {str(e)}')
        return render(request, 'assign_qr.html', {
            'unassigned_qrs': [],
            'users_with_vehicles': [],
            'mp_qrs': [],
            'mp_users': [],
            'mp_categories': MULTIPURPOSE_CATEGORIES,
            'extra_links': [],
            'qr_kind': request.GET.get('qr_kind') or 'vehicle',
            'search_qr': '',
            'search_user': '',
            'messages': get_message_list(request)
        })

def search_qr_codes(request):
    """AJAX endpoint to search QR codes"""
    if not request.session.get('admin'):
        return JsonResponse({'error': 'Unauthorized'}, status=401)
    
    try:
        search_term = request.GET.get('q', '')
        db = _store_db()
        
        qr_query = db.collection('qrcodes')\
            .where(filter=FieldFilter('isAssigned', '==', False))\
            .stream()
        
        qr_codes = []
        for qr in qr_query:
            qr_data = qr.to_dict()
            qr_data['id'] = qr.id
            
            # Apply search filter
            if search_term and search_term.lower() not in qr.id.lower():
                continue
                
            qr_codes.append({
                'id': qr.id,
                'createdDateTime': qr_data.get('createdDateTime', ''),
                'full_id': qr.id  # Send full ID for display
            })
        
        return JsonResponse({'qr_codes': qr_codes})
    
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

def search_users(request):
    """AJAX endpoint to search users with unassigned vehicles"""
    if not request.session.get('admin'):
        return JsonResponse({'error': 'Unauthorized'}, status=401)
    
    try:
        search_term = request.GET.get('q', '')
        db = _store_db()
        
        users_ref = db.collection('users').stream()
        
        users = []
        for user in users_ref:
            user_data = user.to_dict() or {}
            if user_data.get('purpose') == MULTIPURPOSE_CALL_BRIDGE_PURPOSE:
                continue
            user_data['id'] = user.id
            
            # Apply search filter
            if search_term:
                search_lower = search_term.lower()
                matches_search = (
                    search_lower in user_data.get('fullName', '').lower() or
                    search_lower in user_data.get('emailAddress', '').lower() or
                    search_lower in user.id.lower()
                )
                if not matches_search:
                    continue
            
            # Check if user has unassigned vehicles
            vehicles_ref = db.collection('vehicles')\
                .where(filter=FieldFilter('ownerId', '==', user.id))\
                .where(filter=FieldFilter('isQrGenerated', '==', False))\
                .limit(1)\
                .stream()
            
            has_unassigned_vehicles = any(True for _ in vehicles_ref)
            
            if has_unassigned_vehicles:
                users.append({
                    'id': user.id,
                    'fullName': user_data.get('fullName', ''),
                    'emailAddress': user_data.get('emailAddress', ''),
                    'full_id': user.id  # Send full ID for display
                })
        
        return JsonResponse({'users': users})
    
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

def get_user_vehicles(request, user_id):
    """AJAX endpoint to get vehicles for a specific user"""
    if not request.session.get('admin'):
        return JsonResponse({'error': 'Unauthorized'}, status=401)
    
    try:
        db = _store_db()
        vehicles_ref = db.collection('vehicles')\
            .where(filter=FieldFilter('ownerId', '==', user_id))\
            .where(filter=FieldFilter('isQrGenerated', '==', False))\
            .stream()
        
        vehicles = []
        for vehicle in vehicles_ref:
            vehicle_data = vehicle.to_dict()
            vehicle_data['id'] = vehicle.id
            vehicles.append(vehicle_data)
        
        return JsonResponse({'vehicles': vehicles})
    
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

# Define your collections
COLLECTIONS = [
    'ads', 'chats', 'daily_usage', 'notifications', 'orders', 'payments', 'qrcodes', 'users', 'vehicles', 'vehicleDocuments'
]

def verify_delete_pin(request):
    """PIN verification page for delete data access"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if request.method == 'POST':
        pin = request.POST.get('pin', '').strip()
        if _secret_matches(pin, 'ADMIN_GATE_PIN'):
            request.session['delete_data_verified'] = True
            next_url = request.POST.get('next', '/admin/delete-data/')
            return redirect(next_url)
        else:
            messages.error(request, 'Invalid PIN. Please try again.')
    
    return render(request, 'verify_pin.html')

def delete_data(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    # Check PIN verification
    if not request.session.get('delete_data_verified'):
        return redirect(f'/admin/verify-delete-pin/?next={request.path}')
    
    # Get collection counts
    collection_counts = {}
    for collection in COLLECTIONS:
        try:
            docs = db.collection(collection).stream()
            collection_counts[collection] = len(list(docs))
        except Exception as e:
            collection_counts[collection] = f"Error: {str(e)}"
    
    # Get Firebase Auth users count
    auth_users_count = 0
    try:
        # List all Firebase Auth users (limited to first 1000 for count)
        page = auth.list_users(max_results=1000)
        count = 0
        while page:
            count += len(list(page.users))
            if hasattr(page, 'has_next_page') and page.has_next_page:
                page = page.get_next_page()
            else:
                break
        auth_users_count = count
    except Exception as e:
        auth_users_count = f"Error: {str(e)}"
    
    context = {
        'collections': COLLECTIONS,
        'collection_counts': collection_counts,
        'auth_users_count': auth_users_count,
    }
    return render(request, 'delete_data.html', context)

def delete_collection(request, collection_name):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if not request.session.get('delete_data_verified'):
        return redirect(f'/admin/verify-delete-pin/?next={request.path}')
    
    if collection_name not in COLLECTIONS:
        messages.error(request, 'Invalid collection name')
        return redirect('delete_data')
    
    try:
        # Get all documents in the collection
        docs = db.collection(collection_name).stream()
        deleted_count = 0
        
        # Delete each document
        for doc in docs:
            doc.reference.delete()
            deleted_count += 1
        
        messages.success(request, f'Successfully deleted {deleted_count} documents from {collection_name}')
    
    except Exception as e:
        messages.error(request, f'Error deleting collection {collection_name}: {str(e)}')
    
    return redirect('delete_data')

def delete_document(request, collection_name, document_id):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if not request.session.get('delete_data_verified'):
        return redirect(f'/admin/verify-delete-pin/?next={request.path}')
    
    if collection_name not in COLLECTIONS:
        messages.error(request, 'Invalid collection name')
        return redirect('delete_data')
    
    # Handle both GET (from view_collection) and POST (from delete_data form)
    if request.method == 'POST':
        # Get collection and document_id from POST data
        collection_name = request.POST.get('collection_name', collection_name)
        document_id = request.POST.get('document_id', document_id)
    
    try:
        # Delete the specific document
        doc_ref = db.collection(collection_name).document(document_id)
        doc = doc_ref.get()
        
        if doc.exists:
            doc_ref.delete()
            messages.success(request, f'Successfully deleted document {document_id} from {collection_name}')
        else:
            messages.error(request, f'Document {document_id} not found in {collection_name}')
    
    except Exception as e:
        messages.error(request, f'Error deleting document: {str(e)}')
    
    # Redirect back to view_collection if coming from there, otherwise to delete_data
    if 'view-collection' in request.META.get('HTTP_REFERER', ''):
        return redirect('view_collection', collection_name=collection_name)
    return redirect('delete_data')

@csrf_exempt
def bulk_delete(request):
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'})
    
    if not request.session.get('delete_data_verified'):
        return JsonResponse({'success': False, 'error': 'PIN verification required'})
    
    if request.method == 'POST':
        try:
            data = request.POST
            collections_to_delete = data.getlist('collections[]')
            confirm_text = data.get('confirm_text', '')
            
            # Safety check - require confirmation text
            if confirm_text != 'DELETE ALL':
                return JsonResponse({
                    'success': False, 
                    'error': 'Confirmation text incorrect. Please type "DELETE ALL" to confirm.'
                })
            
            total_deleted = 0
            results = {}
            
            for collection_name in collections_to_delete:
                if collection_name in COLLECTIONS:
                    try:
                        docs = db.collection(collection_name).stream()
                        deleted_count = 0
                        
                        for doc in docs:
                            doc.reference.delete()
                            deleted_count += 1
                        
                        results[collection_name] = deleted_count
                        total_deleted += deleted_count
                    
                    except Exception as e:
                        results[collection_name] = f"Error: {str(e)}"
            
            return JsonResponse({
                'success': True,
                'message': f'Successfully deleted {total_deleted} documents across {len(collections_to_delete)} collections',
                'results': results
            })
        
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

# Advanced: Delete with conditions
def delete_with_conditions(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if request.method == 'POST':
        collection_name = request.POST.get('collection_name')
        field = request.POST.get('field')
        operator = request.POST.get('operator')
        value = request.POST.get('value')
        
        if collection_name not in COLLECTIONS:
            messages.error(request, 'Invalid collection name')
            return redirect('delete_data')
        
        try:
            collection_ref = db.collection(collection_name)
            
            # Build query based on operator
            if operator == '==':
                query = collection_ref.where(filter=FieldFilter(field, '==', value))
            elif operator == '!=':
                query = collection_ref.where(filter=FieldFilter(field, '!=', value))
            elif operator == '>':
                query = collection_ref.where(filter=FieldFilter(field, '>', value))
            elif operator == '<':
                query = collection_ref.where(filter=FieldFilter(field, '<', value))
            elif operator == '>=':
                query = collection_ref.where(filter=FieldFilter(field, '>=', value))
            elif operator == '<=':
                query = collection_ref.where(filter=FieldFilter(field, '<=', value))
            elif operator == 'array_contains':
                query = collection_ref.where(filter=FieldFilter(field, 'array_contains', value))
            else:
                messages.error(request, 'Invalid operator')
                return redirect('delete_data')
            
            docs = query.stream()
            deleted_count = 0
            
            for doc in docs:
                doc.reference.delete()
                deleted_count += 1
            
            messages.success(request, f'Deleted {deleted_count} documents from {collection_name} where {field} {operator} {value}')
        
        except Exception as e:
            messages.error(request, f'Error deleting documents: {str(e)}')
    
    return redirect('delete_data')


def view_auth_users(request):
    """View Firebase Authentication users"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if not request.session.get('delete_data_verified'):
        return redirect(f'/admin/verify-delete-pin/?next={request.path}')
    
    try:
        # List all Firebase Auth users
        auth_users_list = []
        page = auth.list_users(max_results=1000)
        
        while page:
            for user in page.users:
                auth_users_list.append({
                    'uid': user.uid,
                    'email': user.email or 'No email',
                    'display_name': user.display_name or 'No name',
                    'phone_number': user.phone_number or 'No phone',
                    'disabled': user.disabled,
                    'email_verified': user.email_verified if hasattr(user, 'email_verified') else False,
                    'creation_timestamp': user.user_metadata.creation_timestamp if hasattr(user, 'user_metadata') and hasattr(user.user_metadata, 'creation_timestamp') else None,
                })
            
            # Get next page
            if hasattr(page, 'has_next_page') and page.has_next_page:
                page = page.get_next_page()
            else:
                break
        
        context = {
            'auth_users': auth_users_list,
            'total_count': len(auth_users_list),
        }
        return render(request, 'view_auth_users.html', context)
    
    except Exception as e:
        messages.error(request, f'Error accessing Firebase Auth users: {str(e)}')
        import traceback
        print(f"Error in view_auth_users: {str(e)}")
        print(traceback.format_exc())
        return redirect('delete_data')

def delete_auth_user(request, uid):
    """Delete a single Firebase Authentication user"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if not request.session.get('delete_data_verified'):
        return redirect(f'/admin/verify-delete-pin/?next={request.path}')
    
    try:
        auth.delete_user(uid)
        messages.success(request, f'Successfully deleted Firebase Auth user: {uid}')
    except Exception as e:
        messages.error(request, f'Error deleting Firebase Auth user: {str(e)}')
    
    return redirect('view_auth_users')

@csrf_exempt
def bulk_delete_auth_users(request):
    """Bulk delete Firebase Authentication users"""
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'})
    
    if not request.session.get('delete_data_verified'):
        return JsonResponse({'success': False, 'error': 'PIN verification required'})
    
    if request.method == 'POST':
        try:
            data = request.POST
            uids = data.getlist('uids[]')
            confirm_text = data.get('confirm_text', '')
            
            # Safety check
            if confirm_text != 'DELETE ALL':
                return JsonResponse({
                    'success': False, 
                    'error': 'Confirmation text incorrect. Please type "DELETE ALL" to confirm.'
                })
            
            if not uids:
                return JsonResponse({
                    'success': False,
                    'error': 'No users selected'
                })
            
            deleted_count = 0
            errors = []
            
            for uid in uids:
                try:
                    auth.delete_user(uid)
                    deleted_count += 1
                except Exception as e:
                    errors.append(f"Error deleting {uid}: {str(e)}")
            
            return JsonResponse({
                'success': True,
                'message': f'Successfully deleted {deleted_count} Firebase Auth user(s)',
                'deleted_count': deleted_count,
                'errors': errors if errors else None
            })
        
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

@ensure_csrf_cookie
def manage_daily_usage(request):
    """Manage daily usage records - view and update"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    db = _store_db()
    ist = pytz.timezone('Asia/Kolkata')
    
    # Handle update
    if request.method == 'POST' and 'update_usage' in request.POST:
        doc_id = request.POST.get('doc_id')
        
        try:
            usage_ref = db.collection('daily_usage').document(doc_id)
            update_data = {
                'last_updated': now().astimezone(ist),
            }
            
            # Update all count fields dynamically
            count_fields = ['calls_count', 'sms_count', 'dailyChatMessageCount']
            for field in count_fields:
                value = request.POST.get(field, '').strip()
                if value != '':
                    try:
                        update_data[field] = int(value)
                    except (ValueError, TypeError):
                        update_data[field] = 0
            
            usage_ref.update(update_data)
            messages.success(request, f'Daily usage updated successfully for {doc_id}')
            # Redirect to prevent duplicate submissions and ensure messages show on correct page
            # Preserve search parameters if they exist
            redirect_url = 'manage_daily_usage'
            if request.GET.get('search') or request.GET.get('date') or request.GET.get('page'):
                from urllib.parse import urlencode
                params = {}
                if request.GET.get('search'):
                    params['search'] = request.GET.get('search')
                if request.GET.get('date'):
                    params['date'] = request.GET.get('date')
                if params:
                    redirect_url = f"{redirect_url}?{urlencode(params)}"
            return redirect(redirect_url)
        except Exception as e:
            messages.error(request, f'Error updating daily usage: {str(e)}')
            # Redirect even on error to show message on correct page
            redirect_url = 'manage_daily_usage'
            if request.GET.get('search') or request.GET.get('date'):
                from urllib.parse import urlencode
                params = {}
                if request.GET.get('search'):
                    params['search'] = request.GET.get('search')
                if request.GET.get('date'):
                    params['date'] = request.GET.get('date')
                if params:
                    redirect_url = f"{redirect_url}?{urlencode(params)}"
            return redirect(redirect_url)
    
    # Get search/filter parameters
    search_term = request.GET.get('search', '').strip()
    search_date = request.GET.get('date', '').strip()
    
    try:
        # Fetch daily usage records
        usage_ref = db.collection('daily_usage')
        docs = list(usage_ref.stream())  # Convert to list to iterate multiple times
        
        daily_usage_list = []
        user_cache = {}
        
        # First pass: collect all user IDs and fetch user data
        user_ids_to_fetch = set()
        for doc in docs:
            usage_data = doc.to_dict() or {}
            user_id = usage_data.get('userId', '')
            if user_id:
                user_ids_to_fetch.add(user_id)
        
        # Fetch all user data at once
        for user_id in user_ids_to_fetch:
            try:
                user_doc = db.collection('users').document(user_id).get()
                user_cache[user_id] = user_doc.to_dict() if user_doc.exists else None
            except:
                user_cache[user_id] = None
        
        # Second pass: process documents with user data
        for doc in docs:
            usage_data = doc.to_dict() or {}
            usage_data['doc_id'] = doc.id
            
            # Get identifier (userId or qr_id)
            user_id = usage_data.get('userId', '')
            qr_id = usage_data.get('qr_id', '')
            identifier = user_id or qr_id or doc.id
            
            # Apply filters
            if search_term:
                search_lower = search_term.lower()
                matches = False
                
                # Check identifier fields
                if (search_lower in identifier.lower() or 
                    search_lower in user_id.lower() or 
                    search_lower in qr_id.lower()):
                    matches = True
                
                # Check user details if userId exists
                if not matches and user_id and user_id in user_cache:
                    user_data = user_cache[user_id]
                    if user_data:
                        user_name = (user_data.get('fullName', '') or '').lower()
                        user_email = (user_data.get('emailAddress', '') or '').lower()
                        if search_lower in user_name or search_lower in user_email:
                            matches = True
                
                if not matches:
                    continue
            
            # Check date filter
            date_value = usage_data.get('date', '')
            if search_date and search_date not in date_value:
                # Also check lastUpdated timestamp
                last_updated = usage_data.get('lastUpdated') or usage_data.get('last_updated')
                if last_updated:
                    try:
                        if hasattr(last_updated, 'date'):
                            usage_date = last_updated.date().strftime('%Y-%m-%d')
                        elif isinstance(last_updated, str):
                            # Try to parse string date
                            usage_date = last_updated[:10] if len(last_updated) >= 10 else ''
                        else:
                            usage_date = ''
                        if search_date not in usage_date:
                            continue
                    except:
                        continue
                else:
                    continue
            
            # Attach user details if userId exists
            if user_id:
                usage_data['user'] = user_cache.get(user_id)
            
            # Ensure all count fields are integers
            usage_data['calls_count'] = int(usage_data.get('calls_count', 0) or 0)
            usage_data['sms_count'] = int(usage_data.get('sms_count', 0) or 0)
            usage_data['dailyChatMessageCount'] = int(usage_data.get('dailyChatMessageCount', 0) or 0)
            
            # Store identifier for display
            usage_data['identifier'] = identifier
            usage_data['identifier_type'] = 'User ID' if user_id else ('QR ID' if qr_id else 'Document ID')
            
            daily_usage_list.append(usage_data)
        
        # Sort by last_updated or date (newest first)
        def get_sort_key(x):
            last_updated = x.get('lastUpdated') or x.get('last_updated')
            if last_updated:
                if hasattr(last_updated, 'timestamp'):
                    return last_updated.timestamp()
                elif isinstance(last_updated, str):
                    try:
                        from datetime import datetime
                        return datetime.fromisoformat(last_updated.replace('Z', '+00:00')).timestamp()
                    except:
                        pass
            date_str = x.get('date', '')
            return date_str if date_str else '0'
        
        daily_usage_list.sort(key=get_sort_key, reverse=True)
        
        # Pagination
        from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
        page = request.GET.get('page', 1)
        paginator = Paginator(daily_usage_list, 20)
        
        try:
            usage_page = paginator.page(page)
        except PageNotAnInteger:
            usage_page = paginator.page(1)
        except EmptyPage:
            usage_page = paginator.page(paginator.num_pages)
        
        context = {
            'daily_usage': usage_page,
            'paginator': paginator,
            'search_term': search_term,
            'search_date': search_date,
            'messages': get_message_list(request),
        }
        return render(request, 'manage_daily_usage.html', context)
    
    except Exception as e:
        messages.error(request, f'Error accessing daily usage: {str(e)}')
        return render(request, 'manage_daily_usage.html', {
            'daily_usage': [],
            'paginator': None,
            'search_term': '',
            'search_date': '',
            'messages': get_message_list(request),
        })

def view_collection(request, collection_name):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    if not request.session.get('delete_data_verified'):
        return redirect(f'/admin/verify-delete-pin/?next={request.path}')
    
    if collection_name not in COLLECTIONS:
        messages.error(request, 'Invalid collection name')
        return redirect('delete_data')
    
    try:
        docs = db.collection(collection_name).stream()
        documents = []
        
        for doc in docs:
            doc_data = doc.to_dict()
            doc_data['id'] = doc.id
            documents.append(doc_data)
        
        context = {
            'collection_name': collection_name,
            'documents': documents,
        }
        return render(request, 'view_collection.html', context)
    
    except Exception as e:
        messages.error(request, f'Error accessing collection: {str(e)}')
        return redirect('delete_data')

# views.py - Add these imports
import cloudinary.uploader
from datetime import datetime
import uuid
import base64
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
# views.py - Update the manage_ads function
def manage_ads(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    
    # Get all ads from the ads collection
    ads_data = {}
    
    try:
        ads_ref = db.collection('ads')
        ads_docs = ads_ref.stream()
        
        for doc in ads_docs:
            data = doc.to_dict()
            doc_id = doc.id
            print(f"Debug: Found document {doc_id} with data: {data}")  # Debug
            
            # Handle different ad types from ALL documents
            if 'banner_Ads' in data and isinstance(data['banner_Ads'], list):
                # Add is_active field if missing and convert timestamp
                for ad in data['banner_Ads']:
                    if 'is_active' not in ad:
                        ad['is_active'] = True
                    # Keep timestamp as datetime object for template filtering
                    # Don't convert to string - let template handle with to_ist filter
                    # If timestamp needs to be converted, use IST format
                    if hasattr(ad.get('timestamp'), 'strftime'):
                        ist = pytz.timezone('Asia/Kolkata')
                        ts = ad['timestamp']
                        if ts.tzinfo:
                            ts = ts.astimezone(ist)
                        else:
                            ts = ist.localize(ts)
                        ad['timestamp'] = ts.strftime("%A, %B %d, %Y - %I:%M %p")
                
                # Append to existing list or create new
                if 'banner_ads' not in ads_data:
                    ads_data['banner_ads'] = []
                ads_data['banner_ads'].extend(data['banner_Ads'])
                
            if 'marquee_Ads' in data and isinstance(data['marquee_Ads'], list):
                for ad in data['marquee_Ads']:
                    if 'is_active' not in ad:
                        ad['is_active'] = True
                    # Keep timestamp as datetime object for template filtering
                    # Don't convert to string - let template handle with to_ist filter
                
                if 'marquee_ads' not in ads_data:
                    ads_data['marquee_ads'] = []
                ads_data['marquee_ads'].extend(data['marquee_Ads'])
                
            if 'popup_Ads' in data and isinstance(data['popup_Ads'], list):
                for ad in data['popup_Ads']:
                    if 'is_active' not in ad:
                        ad['is_active'] = True
                    # Keep timestamp as datetime object for template filtering
                    # Don't convert to string - let template handle with to_ist filter
                
                if 'popup_ads' not in ads_data:
                    ads_data['popup_ads'] = []
                ads_data['popup_ads'].extend(data['popup_Ads'])
                
    except Exception as e:
        print(f"Error loading ads: {str(e)}")
        messages.error(request, f'Error loading ads: {str(e)}')
    
    # Initialize empty lists if not found
    ads_data.setdefault('banner_ads', [])
    ads_data.setdefault('marquee_ads', [])
    ads_data.setdefault('popup_ads', [])
    
    print(f"Debug: Final ads data - Banner: {len(ads_data['banner_ads'])}, Marquee: {len(ads_data['marquee_ads'])}, Popup: {len(ads_data['popup_ads'])}")  # Debug
    
    return render(request, 'manage_ads.html', {
        'ads_data': ads_data,
        'ad_image_rules': rules_for_browser(),
        'messages': get_message_list(request)
    })

# views.py - Update the add_ad function to handle images for all ad types
@csrf_exempt
def add_ad(request):
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'})
    
    if request.method == 'POST':
        try:
            ad_type = request.POST.get('ad_type')  # banner, marquee, popup
            image_file = request.FILES.get('image_file')
            message = request.POST.get('message', '')
            link_url = request.POST.get('link_url', '')
            
            print(f"Debug: Adding {ad_type} ad - message: {message}, link: {link_url}")
            
            if not ad_type:
                return JsonResponse({'success': False, 'error': 'Ad type is required'})
            
            # Require image for ALL ad types
            if not image_file:
                return JsonResponse({'success': False, 'error': 'Image is required for all ad types'})

            image_error = validate_ad_image(ad_type, image_file)
            if image_error:
                return JsonResponse({'success': False, 'error': image_error}, status=400)
            
            # Generate unique ID
            ad_id = base64.urlsafe_b64encode(uuid.uuid4().bytes).decode('utf-8')[:12]
            
            image_url = ""
            # Upload image for ALL ad types
            if image_file:
                try:
                    upload_result = cloudinary.uploader.upload(
                        image_file,
                        folder=f"{ad_type}_ads",
                        public_id=f"{ad_type}_{ad_id}",
                        overwrite=True,
                        resource_type="image"
                    )
                    image_url = upload_result['secure_url']
                    print(f"Debug: Image uploaded to: {image_url}")
                except Exception as upload_error:
                    return JsonResponse({'success': False, 'error': f'Image upload failed: {str(upload_error)}'})

            # Create ad data - ALL types have image_url now
            ad_data = {
                'id': ad_id,
                'message': message,
                'link': link_url,
                'image_url': image_url,  # This line ensures ALL ad types get image_url
                'timestamp': now().astimezone(pytz.timezone('Asia/Kolkata')).strftime("%A, %B %d, %Y - %I:%M %p"),
                'is_active': True
            }
            
            # Find the correct document ID (use the one that already exists)
            ads_ref = db.collection('ads')
            ads_docs = list(ads_ref.stream())
            
            target_doc_id = None
            
            # Look for existing document with any ads field
            for doc in ads_docs:
                data = doc.to_dict()
                if 'banner_Ads' in data or 'marquee_Ads' in data or 'popup_Ads' in data:
                    target_doc_id = doc.id
                    break
            
            # If no existing document found, use the first one or create new
            if not target_doc_id and ads_docs:
                target_doc_id = ads_docs[0].id
            elif not target_doc_id:
                target_doc_id = 'Tj0a1J50TeKUVjmWvg26'  # Use a default ID
            
            print(f"Debug: Using document ID: {target_doc_id}")
            
            # Get or create the main ads document
            ads_ref = db.collection('ads').document(target_doc_id)
            ads_doc = ads_ref.get()
            
            if ads_doc.exists:
                current_data = ads_doc.to_dict()
            else:
                current_data = {}
            
            # Update the specific ad type array
            field_name = f"{ad_type}_Ads"
            if field_name not in current_data:
                current_data[field_name] = []
            
            current_data[field_name].append(ad_data)
            
            # Save to Firestore
            ads_ref.set(current_data)
            
            return JsonResponse({'success': True, 'message': f'{ad_type.capitalize()} ad added successfully'})
            
        except Exception as e:
            print(f"Debug: Error in add_ad: {str(e)}")
            import traceback
            print(f"Debug: Traceback: {traceback.format_exc()}")
            return JsonResponse({'success': False, 'error': str(e)})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

# Update the update_ad function to handle images for all ad types
@csrf_exempt
def update_ad(request):
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'})
    
    if request.method == 'POST':
        try:
            ad_type = request.POST.get('ad_type')
            ad_id = request.POST.get('ad_id')
            message = request.POST.get('message')
            link_url = request.POST.get('link_url')
            is_active = request.POST.get('is_active')
            image_file = request.FILES.get('image_file')
            
            print(f"Debug: Updating {ad_type} ad {ad_id}")

            if image_file:
                image_error = validate_ad_image(ad_type, image_file)
                if image_error:
                    return JsonResponse({'success': False, 'error': image_error}, status=400)
            
            # Find the correct document across all ads documents
            ads_ref = db.collection('ads')
            ads_docs = list(ads_ref.stream())
            
            updated = False
            target_doc_id = None
            
            for doc in ads_docs:
                current_data = doc.to_dict()
                field_name = f"{ad_type}_Ads"
                
                if field_name in current_data and isinstance(current_data[field_name], list):
                    # Find and update the specific ad
                    for ad in current_data[field_name]:
                        if ad.get('id') == ad_id:
                            if message is not None:
                                ad['message'] = message
                            if link_url is not None:
                                ad['link'] = link_url
                            if is_active is not None:
                                ad['is_active'] = is_active == 'true'
                            
                            # Handle image update for ALL ad types
                            if image_file:
                                try:
                                    upload_result = cloudinary.uploader.upload(
                                        image_file,
                                        folder=f"{ad_type}_ads",
                                        public_id=f"{ad_type}_{ad_id}",
                                        overwrite=True,
                                        resource_type="image"
                                    )
                                    ad['image_url'] = upload_result['secure_url']
                                except Exception as upload_error:
                                    return JsonResponse({'success': False, 'error': f'Image upload failed: {str(upload_error)}'})
                            
                            ad['timestamp'] = now().astimezone(pytz.timezone('Asia/Kolkata')).strftime("%A, %B %d, %Y - %I:%M %p")
                            updated = True
                            target_doc_id = doc.id
                            break
                
                if updated:
                    break
            
            if not updated:
                return JsonResponse({'success': False, 'error': 'Ad not found'})
            
            # Save updated data
            if target_doc_id:
                ads_ref.document(target_doc_id).set(current_data)
            
            return JsonResponse({'success': True, 'message': f'{ad_type.capitalize()} ad updated successfully'})
            
        except Exception as e:
            print(f"Debug: Error in update_ad: {str(e)}")
            return JsonResponse({'success': False, 'error': str(e)})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

@csrf_exempt
def delete_ad(request):
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'})
    
    if request.method == 'POST':
        try:
            ad_type = request.POST.get('ad_type')
            ad_id = request.POST.get('ad_id')
            
            print(f"Debug: Deleting {ad_type} ad {ad_id}")
            
            # Find the correct document across all ads documents
            ads_ref = db.collection('ads')
            ads_docs = list(ads_ref.stream())
            
            deleted = False
            target_doc_id = None
            
            for doc in ads_docs:
                current_data = doc.to_dict()
                field_name = f"{ad_type}_Ads"
                
                if field_name in current_data and isinstance(current_data[field_name], list):
                    original_count = len(current_data[field_name])
                    current_data[field_name] = [ad for ad in current_data[field_name] if ad.get('id') != ad_id]
                    
                    if len(current_data[field_name]) != original_count:
                        deleted = True
                        target_doc_id = doc.id
                        
                        # Delete image from Cloudinary for banner and popup ads
                        if ad_type in ['banner', 'popup']:
                            try:
                                # Find the deleted ad to get image URL
                                for ad in current_data[field_name]:
                                    if ad.get('id') == ad_id and 'image_url' in ad:
                                        image_url = ad['image_url']
                                        if 'cloudinary.com' in image_url:
                                            public_id = image_url.split('/')[-1].split('.')[0]
                                            cloudinary.uploader.destroy(public_id)
                                        break
                            except Exception as e:
                                print(f"Warning: Could not delete Cloudinary image: {str(e)}")
                        break
            
            if not deleted:
                return JsonResponse({'success': False, 'error': 'Ad not found'})
            
            # Save updated data
            if target_doc_id:
                ads_ref.document(target_doc_id).set(current_data)
            
            return JsonResponse({'success': True, 'message': f'{ad_type.capitalize()} ad deleted successfully'})
            
        except Exception as e:
            print(f"Debug: Error in delete_ad: {str(e)}")
            return JsonResponse({'success': False, 'error': str(e)})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

def get_active_banner_ads_for_landing():
    """Active banner ads for the public landing page."""
    try:
        banner_ads = []
        for doc in db.collection('ads').stream():
            data = doc.to_dict() or {}
            ads = data.get('banner_Ads')
            if not isinstance(ads, list):
                continue
            for ad in ads:
                if ad.get('is_active', True) and ad.get('image_url'):
                    banner_ads.append(ad)
        return banner_ads
    except Exception as e:
        logger.warning('Failed to load landing banner ads: %s', e)
        return []


@csrf_exempt
def get_active_ads(request, ad_type):
    """API endpoint to get active ads for mobile app"""
    try:
        ads_ref = db.collection('ads').document('Tj0a1J50TeKUVjmWvg26')
        ads_doc = ads_ref.get()
        
        if not ads_doc.exists:
            return JsonResponse({'success': True, 'ads': []})
        
        current_data = ads_doc.to_dict()
        field_name = f"{ad_type}_Ads"
        
        if field_name not in current_data:
            return JsonResponse({'success': True, 'ads': []})
        
        # Filter active ads
        active_ads = [ad for ad in current_data[field_name] if ad.get('is_active', True)]
        
        return JsonResponse({'success': True, 'ads': active_ads})
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})
import logging
import datetime  # Add this import
from django.utils.timezone import now  # Better alternative

logger = logging.getLogger(__name__)

def feedback_page(request):
    """Render the feedback page"""
    return render(request, 'feedback.html')

@csrf_exempt
def submit_feedback(request):
    """Public feedback submission → Firestore `feedbacks` (pending until approved)."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid request method'}, status=405)

    try:
        if request.content_type and 'application/json' in request.content_type:
            data = json.loads(request.body.decode('utf-8') or '{}')
        elif request.headers.get('X-Requested-With') == 'XMLHttpRequest' and request.body:
            try:
                data = json.loads(request.body.decode('utf-8') or '{}')
            except json.JSONDecodeError:
                data = request.POST
        else:
            data = request.POST

        name = (data.get('name') or '').strip()
        email = (data.get('email') or '').strip()
        feedback_text = (data.get('feedback') or '').strip()
        try:
            rating = int(data.get('rating') or 0)
        except (TypeError, ValueError):
            rating = 0

        if not name:
            return JsonResponse({'status': 'error', 'message': 'Name is required'})
        if rating < 1 or rating > 5:
            return JsonResponse({'status': 'error', 'message': 'Please provide a rating from 1 to 5'})
        if not feedback_text:
            return JsonResponse({'status': 'error', 'message': 'Feedback message is required'})

        from admin_app.feedback_service import create_feedback

        create_feedback(
            name=name,
            email=email,
            rating=rating,
            feedback=feedback_text,
            status='pending',
            is_approved=False,
        )

        # Best-effort admin email (do not fail the user if email fails).
        try:
            send_feedback_email({
                'name': name,
                'email': email or 'Not provided',
                'vehicle': data.get('vehicle', ''),
                'rating': rating,
                'feedback': feedback_text,
                'notification_method': data.get('notification_method', 'website'),
            })
        except Exception as mail_err:
            logger.error('Feedback email failed: %s', mail_err)

        return JsonResponse({
            'status': 'success',
            'message': (
                'Thank you! Your feedback has been submitted successfully '
                'and will be reviewed.'
            ),
        })
    except Exception as e:
        logger.error('Error in submit_feedback: %s', e)
        return JsonResponse({
            'status': 'error',
            'message': 'An error occurred. Please try again.',
        }, status=500)


def approved_feedbacks_api(request):
    """Public JSON of approved feedbacks for the landing page carousel."""
    try:
        from admin_app.feedback_service import list_approved_feedbacks
        items = list_approved_feedbacks(limit=40)
        payload = [{
            'id': i['id'],
            'name': i['name'],
            'rating': i['rating'],
            'feedback': i['feedback'],
            'createdAt': i.get('createdAt') or '',
            'profileImage': i.get('profileImage') or '',
        } for i in items]
        return JsonResponse({'status': 'success', 'feedbacks': payload})
    except Exception as e:
        logger.error('approved_feedbacks_api error: %s', e)
        return JsonResponse({
            'status': 'error',
            'message': 'Unable to load feedback right now.',
            'feedbacks': [],
        }, status=500)


def send_feedback_email(feedback_data):
    """Send feedback email to admin"""
    subject = f"New Feedback Received - Rating: {feedback_data['rating']}/5"
    
    # Use timezone-aware timestamp in IST
    ist = pytz.timezone('Asia/Kolkata')
    current_time = now().astimezone(ist)
    
    html_message = render_to_string('feedback_email.html', {
        'name': feedback_data.get('name', 'Anonymous'),
        'email': feedback_data.get('email', 'Not provided'),
        'vehicle': feedback_data.get('vehicle', 'Not specified'),
        'rating': feedback_data.get('rating', 0),
        'feedback': feedback_data.get('feedback', 'No feedback provided'),
        'timestamp': current_time.strftime("%A, %B %d, %Y - %I:%M %p"),
        'notification_method': feedback_data.get('notification_method', 'Not specified')
    })
    
    plain_message = f"""
    New Feedback Received
    
    Name: {feedback_data.get('name', 'Anonymous')}
    Email: {feedback_data.get('email', 'Not provided')}
    Vehicle: {feedback_data.get('vehicle', 'Not specified')}
    Rating: {feedback_data.get('rating', 0)}/5
    Notification Method: {feedback_data.get('notification_method', 'Not specified')}
    
    Feedback:
    {feedback_data.get('feedback', 'No feedback provided')}
    
    Timestamp: {current_time.strftime("%A, %B %d, %Y - %I:%M %p")}
    """
    
    try:
        send_mail(
            subject=subject,
            message=plain_message,
            html_message=html_message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[getattr(settings, 'FEEDBACK_EMAIL', 'admin@sudo.com')],  # Safe fallback
            fail_silently=False
        )
        return True
    except Exception as e:
        logger.error(f"Failed to send feedback email: {str(e)}")
        return False

from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

def view_feedback(request):
    """Feedback Management dashboard + searchable list."""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    from admin_app.feedback_service import compute_stats, list_all_feedbacks

    try:
        feedback_list = list_all_feedbacks()
        stats = compute_stats(feedback_list)
    except Exception as e:
        messages.error(request, f'Error loading feedback: {str(e)}')
        feedback_list = []
        stats = {
            'total': 0, 'pending': 0, 'approved': 0, 'rejected': 0, 'average_rating': 0,
        }

    q = (request.GET.get('q') or '').strip().lower()
    status_filter = (request.GET.get('status') or '').strip().lower()
    rating_filter = (request.GET.get('rating') or '').strip()

    filtered = feedback_list
    if q:
        filtered = [f for f in filtered if q in (f.get('name') or '').lower()]
    if status_filter in ('pending', 'approved', 'rejected'):
        filtered = [f for f in filtered if f.get('status') == status_filter]
    if rating_filter.isdigit():
        rating_val = int(rating_filter)
        filtered = [f for f in filtered if f.get('rating') == rating_val]

    page = request.GET.get('page', 1)
    paginator = Paginator(filtered, 12)
    try:
        feedback_page = paginator.page(page)
    except PageNotAnInteger:
        feedback_page = paginator.page(1)
    except EmptyPage:
        feedback_page = paginator.page(paginator.num_pages)

    return render(request, 'view_feedback.html', {
        'feedback_list': feedback_page,
        'total_feedback': stats['total'],
        'pending_feedback': stats['pending'],
        'approved_feedback': stats['approved'],
        'rejected_feedback': stats['rejected'],
        'average_rating': stats['average_rating'],
        'paginator': paginator,
        'q': request.GET.get('q') or '',
        'status_filter': status_filter,
        'rating_filter': rating_filter,
    })


def delete_feedback(request, feedback_id):
    """Delete a specific feedback entry"""
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')

    try:
        from admin_app.feedback_service import delete_feedback_doc
        delete_feedback_doc(feedback_id)
        messages.success(request, 'Feedback deleted successfully')
    except Exception as e:
        messages.error(request, f'Error deleting feedback: {str(e)}')

    return redirect('view_feedback')


@csrf_exempt
def bulk_delete_feedback(request):
    """Bulk delete feedback entries"""
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'})

    if request.method == 'POST':
        try:
            from admin_app.feedback_service import delete_feedback_doc
            feedback_ids = request.POST.getlist('feedback_ids[]')
            deleted_count = 0
            for feedback_id in feedback_ids:
                try:
                    delete_feedback_doc(feedback_id)
                    deleted_count += 1
                except Exception as e:
                    logger.error('Error deleting feedback %s: %s', feedback_id, e)
            messages.success(request, f'Successfully deleted {deleted_count} feedback entries')
            return JsonResponse({'success': True, 'deleted_count': deleted_count})
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)})

    return JsonResponse({'success': False, 'error': 'Invalid request method'})


def feedback_set_status(request):
    """Approve or reject feedback (admin AJAX)."""
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'}, status=403)
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)

    try:
        from admin_app.feedback_service import STATUS_APPROVED, STATUS_REJECTED, update_feedback
        payload = request.POST
        if request.content_type and 'application/json' in request.content_type:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        feedback_id = (payload.get('id') or '').strip()
        status = (payload.get('status') or '').strip().lower()
        if not feedback_id or status not in (STATUS_APPROVED, STATUS_REJECTED, 'pending'):
            return JsonResponse({'success': False, 'error': 'Invalid id or status'})
        update_feedback(feedback_id, {
            'status': status,
            'isApproved': status == STATUS_APPROVED,
        })
        return JsonResponse({'success': True, 'status': status})
    except Exception as e:
        logger.error('feedback_set_status error: %s', e)
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


def feedback_save(request):
    """Create or update feedback (admin). Supports optional profile image upload."""
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'}, status=403)
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)

    try:
        from admin_app.feedback_service import (
            STATUS_APPROVED,
            create_feedback,
            update_feedback,
            upload_profile_image,
        )
        feedback_id = (request.POST.get('id') or '').strip()
        name = (request.POST.get('name') or '').strip()
        email = (request.POST.get('email') or '').strip()
        feedback_text = (request.POST.get('feedback') or '').strip()
        status = (request.POST.get('status') or 'pending').strip().lower()
        try:
            rating = int(request.POST.get('rating') or 0)
        except (TypeError, ValueError):
            rating = 0

        if not name:
            return JsonResponse({'success': False, 'error': 'Name is required'})
        if rating < 1 or rating > 5:
            return JsonResponse({'success': False, 'error': 'Rating must be 1–5'})
        if not feedback_text:
            return JsonResponse({'success': False, 'error': 'Feedback is required'})
        if status not in ('pending', 'approved', 'rejected'):
            status = 'pending'

        profile_image = ''
        image_file = request.FILES.get('profileImage')
        if image_file:
            profile_image = upload_profile_image(image_file)

        fields = {
            'name': name,
            'email': email,
            'rating': rating,
            'feedback': feedback_text,
            'status': status,
            'isApproved': status == STATUS_APPROVED,
        }
        if profile_image:
            fields['profileImage'] = profile_image

        if feedback_id:
            update_feedback(feedback_id, fields)
            return JsonResponse({'success': True, 'id': feedback_id, 'message': 'Feedback updated'})

        new_id = create_feedback(
            name=name,
            email=email,
            rating=rating,
            feedback=feedback_text,
            status=status,
            is_approved=status == STATUS_APPROVED,
            profile_image=profile_image,
        )
        return JsonResponse({'success': True, 'id': new_id, 'message': 'Feedback created'})
    except Exception as e:
        logger.error('feedback_save error: %s', e)
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


def feedback_detail_api(request, feedback_id):
    """Admin: get one feedback document as JSON."""
    if not request.session.get('admin'):
        return JsonResponse({'success': False, 'error': 'Admin access required'}, status=403)
    try:
        from admin_app.feedback_service import get_feedback
        item = get_feedback(feedback_id)
        if not item:
            return JsonResponse({'success': False, 'error': 'Not found'}, status=404)
        item.pop('_created_raw', None)
        return JsonResponse({'success': True, 'feedback': item})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


def validate_api_key(request):
    """
    Validate API key from request headers.
    API key should be passed in X-API-Key header or Authorization header.
    Expected API key: SudoTag001
    """
    api_key = 'SudoTag001'
    
    # Try to get API key from various header formats
    provided_key = (
        request.headers.get('X-API-Key') or
        request.headers.get('x-api-key') or
        request.META.get('HTTP_X_API_KEY') or
        request.META.get('HTTP_AUTHORIZATION', '').replace('Bearer ', '').replace('ApiKey ', '') or
        request.GET.get('api_key') or
        ''
    )
    
    # Remove 'Bearer ' or 'ApiKey ' prefix if present
    if provided_key.startswith('Bearer '):
        provided_key = provided_key.replace('Bearer ', '')
    if provided_key.startswith('ApiKey '):
        provided_key = provided_key.replace('ApiKey ', '')
    
    return provided_key == api_key


def activate_id_normalize_contact(raw_contact):
    """
    Canonicalize contact from QR activation: valid Indian mobiles become '+91' + 10
    digits; other international-looking values must contain enough digits or are rejected.
    """
    s = str(raw_contact or '').strip().replace(' ', '')
    if not s:
        return 'This field is required', None
    n_try = normalize_phone_number(s)
    if n_try:
        return None, '+91' + n_try
    if s.startswith('+91'):
        return 'Enter a valid 10-digit Indian mobile number', None
    digit_len = sum(1 for c in s if c.isdigit())
    if digit_len < 8:
        return 'Enter a valid phone number', None
    return None, s


def registration_contact_error_and_canonical(raw_value):
    """
    Indian 10-digit mobile required for external / admin registration.
    Stored as '+91' + normalized digits.
    """
    s = str(raw_value or '').strip().replace(' ', '')
    if not s:
        return 'Phone number is required', None
    n = normalize_phone_number(s)
    if not n:
        return 'Enter a valid 10-digit Indian mobile number', None
    return None, '+91' + n


def normalize_vehicle_registration(raw):
    """Uppercase A–Z / 0–9 only, for comparing Indian-style registration strings."""
    if raw is None:
        return ''
    return ''.join(c for c in str(raw).upper().strip() if c.isalnum())


def registration_plate_tail_digits(registration_raw):
    """
    Emergency plate check: the vehicle's own number, i.e. the last run of digits
    in the registration, at most four (KL07CD123 -> '123', KL07CD1 -> '1',
    22BH1234AA -> '1234'). '' when the registration has no digits.
    """
    reg_norm = normalize_vehicle_registration(registration_raw)
    runs = re.findall(r'\d+', reg_norm)
    return runs[-1][-4:] if runs else ''


def plate_tail_matches(entered, expected_tail):
    """Digits only; leading zeros ignored so '0012' and '12' both match '12'."""
    entered_digits = ''.join(c for c in str(entered or '') if c.isdigit())
    if not entered_digits or not expected_tail:
        return False
    return (entered_digits.lstrip('0') or '0') == (expected_tail.lstrip('0') or '0')


def normalize_phone_number(phone_number):
    """
    Normalize an Indian mobile number to exactly 10 digits, or None if invalid.
    Aligns with call_routing `_call_route_norm10`: strips non-digits, optional
    leading 91 (12+ chars) once, optional single leading 0 (11 chars).
    """
    if phone_number is None:
        return None

    digits = ''.join(c for c in str(phone_number).strip() if c.isdigit())
    if not digits:
        return None

    if len(digits) >= 12 and digits.startswith('91'):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]

    if len(digits) == 10 and digits.isdigit():
        return digits

    return None
