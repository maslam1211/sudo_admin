"""
Custom middleware to exempt API endpoints from CSRF checking
"""
from django.utils.deprecation import MiddlewareMixin

# Classic orange suologo on #000 — injected when a template omits favicon_links.html
_FAVICON_V = '20260711'
_FAVICON_HEAD_SNIPPET = (
    f'<link rel="icon" href="/favicon.ico?v={_FAVICON_V}" sizes="any">\n'
    f'<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32x32.png?v={_FAVICON_V}">\n'
    f'<link rel="icon" type="image/png" sizes="96x96" href="/favicon-96x96.png?v={_FAVICON_V}">\n'
    f'<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v={_FAVICON_V}">\n'
    '<meta name="theme-color" content="#000000">\n'
)


class InjectFaviconMiddleware(MiddlewareMixin):
    """Ensure every HTML page has the site favicon set."""

    def process_response(self, request, response):
        content_type = response.get('Content-Type', '')
        if not content_type.startswith('text/html'):
            return response
        if not hasattr(response, 'content'):
            return response
        try:
            html = response.content.decode(response.charset or 'utf-8')
        except (UnicodeDecodeError, AttributeError):
            return response
        if 'rel="icon"' in html or "rel='icon'" in html:
            return response
        if '</head>' not in html:
            return response
        html = html.replace('</head>', _FAVICON_HEAD_SNIPPET + '</head>', 1)
        response.content = html.encode(response.charset or 'utf-8')
        if 'Content-Length' in response:
            del response['Content-Length']
        return response


class DisableCSRFForAPI(MiddlewareMixin):
    """
    Middleware to disable CSRF checking for all /api/ endpoints.
    This ensures API calls work without CSRF token issues.
    """
    
    def process_request(self, request):
        # Exempt all /api/ paths from CSRF checking
        if request.path.startswith('/admin/api/') or request.path.startswith('/api/'):
            setattr(request, '_dont_enforce_csrf_checks', True)
        return None



class IndiaTimeMiddleware:
    """Show dates and times in India time on every page.

    Firestore stores UTC. Templates often do `|to_ist|date:"…"`, but Django's
    `date` filter converts aware datetimes back to the active timezone, which
    defaults to settings.TIME_ZONE (UTC), so times were shown 5½ hours early.
    Activating Asia/Kolkata per request fixes display without changing how
    anything is stored.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.utils import timezone
        import pytz
        timezone.activate(pytz.timezone('Asia/Kolkata'))
        try:
            return self.get_response(request)
        finally:
            timezone.deactivate()


class AdminSessionGuardMiddleware:
    """Sign admins out after 30 minutes idle or 12 hours in total.

    Runs after the session and messages middleware. Asset and sign-in URLs
    are skipped so they never extend or end a session.
    """

    SKIP_PREFIXES = ('/admin/assets/', '/admin/login', '/admin/verify-auth-pin', '/admin/logout',
                     '/admin/security/setup', '/static/', '/favicon')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = getattr(request, 'session', None)
        if session is not None and session.get('admin') and not request.path.startswith(self.SKIP_PREFIXES):
            import time
            from django.contrib import messages
            from django.shortcuts import redirect
            from django.urls import reverse
            from . import admin_security as sec

            try:
                reason = sec.session_expired(session)
            except Exception:
                reason = 'Please sign in again.'
            if reason:
                session.flush()
                try:
                    messages.info(request, reason)
                except Exception:
                    pass
                return redirect(f"{reverse('verify_auth_pin')}?action=login")
            now = time.time()
            # Write at most once a minute to keep session saves cheap.
            try:
                last_seen = float(session.get('admin_last_seen') or 0)
            except (TypeError, ValueError):
                last_seen = 0
            if now - last_seen > 60:
                session['admin_last_seen'] = now
        return self.get_response(request)
