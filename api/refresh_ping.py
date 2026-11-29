"""Silent "your data changed" pings to the app over FCM.

The app reads from the API instead of Firestore listeners. When the server
changes a user's data outside a request that user made (a Razorpay webhook,
an admin edit, another user's action), it sends a data-only FCM message

    {type: 'refresh', topics: 'subscriptions,fleet'}

and the app reloads those topics (lib/service/api_refresh_bus.dart). Nothing
is shown to the user. Sending never fails the caller: a missed ping only
means the app catches up when it next comes to the foreground.
"""

from __future__ import annotations

import logging
from typing import Iterable

logger = logging.getLogger(__name__)


def _token(db, uid: str) -> str:
    snap = db.collection('users').document(uid).get()
    if not snap.exists:
        return ''
    return str((snap.to_dict() or {}).get('fcmToken') or '').strip()


def build_message(token: str, topics: Iterable[str]):
    from firebase_admin import messaging

    return messaging.Message(
        token=token,
        data={'type': 'refresh', 'topics': ','.join(sorted({t for t in topics if t}))},
        android=messaging.AndroidConfig(priority='normal'),
        apns=messaging.APNSConfig(
            headers={'apns-push-type': 'background', 'apns-priority': '5'},
            payload=messaging.APNSPayload(aps=messaging.Aps(content_available=True)),
        ),
    )


def send(db, uid: str, *topics: str) -> bool:
    """Ping [uid]'s device to reload [topics]. Returns True when sent."""
    uid = (uid or '').strip()
    if not uid or not topics:
        return False
    try:
        token = _token(db, uid)
        if not token:
            return False
        from firebase_admin import messaging

        messaging.send(build_message(token, topics))
        return True
    except Exception:
        logger.warning('refresh ping to %s (%s) not sent', uid, ','.join(topics), exc_info=True)
        return False
