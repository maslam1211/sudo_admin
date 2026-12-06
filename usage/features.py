"""Endpoint -> the feature name shown on the Usage page."""

from __future__ import annotations

import re

# First match wins; patterns run against the route template without "api/v1/".
RULES: list[tuple[str, str]] = [
    (r'^(auth|phone)/', 'Sign-in'),
    (r'^me/notifications', 'Notifications'),
    (r'^notifications', 'Notifications'),
    (r'^me/family', 'Family sharing'),
    (r'^me/blocks', 'Blocking'),
    (r'^me/(session|presence|fcm-token|app-version|daily-usage|password-changed)', 'App session'),
    (r'^me/delete-account', 'Account deletion'),
    (r'^me/civic-terms', 'Civic Sense'),
    (r'^me', 'Profile & settings'),
    (r'^vehicles/[^/]+/documents|^documents', 'Vehicle documents'),
    (r'^vehicles/[^/]+/contact|contact', 'Contact owner'),
    (r'^scans', 'QR scans'),
    (r'^vehicles', 'Vehicles'),
    (r'^qr', 'QR stickers'),
    (r'^multipurpose-qrs', 'Smart Tags'),
    (r'^parking-spots', 'Parking'),
    (r'^transfers', 'Ownership transfer'),
    (r'^calls', 'Calls'),
    (r'^fleet', 'Fleet'),
    (r'^chats', 'Chat'),
    (r'^community', 'Community'),
    (r'^civic', 'Civic Sense'),
    (r'^(checkout|orders|subscriptions|webhooks)', 'Checkout'),
    (r'^(referrals|referral-codes)', 'Referrals'),
    (r'^partners', 'Partner Programme'),
    (r'^(uploads|media)', 'Photos'),
    (r'^push', 'Push sending'),
    (r'^store', 'Data reads'),
    (r'^(app-config|appconfig|config)', 'App config'),
    (r'^admin', 'Admin'),
]
_COMPILED = [(re.compile(p), name) for p, name in RULES]

SKIPPED = re.compile(r'^(health|docs|openapi\.json|media)(/|$)')


def route_of(path: str, resolver_route: str | None) -> str:
    route = (resolver_route or path or '').split('api/v1/', 1)[-1].strip('/')
    return route[:200]


def feature_for(route: str) -> str:
    for pattern, name in _COMPILED:
        if pattern.search(route):
            return name
    return 'Other'
