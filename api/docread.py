"""Who may read which document: firestore.rules (read side) on the server.

The app reads through /api/v1/store/* instead of Firestore. Each document a
query or get returns passes `allowed()`, a port of the read rules in the
app's firestore.rules (2026-12-01). Anything not listed is denied, like the
rules' default `match /{document=**}`.

Rules are filters here: a list query returns only the documents the caller
may read (Firestore refused the whole query instead). Nothing extra is ever
returned.
"""

from __future__ import annotations

from typing import Callable

# Fields never sent to anyone but the account owner (push tokens, sessions).
PRIVATE_USER_FIELDS = ('fcmToken', 'fcmTokens', 'activeDeviceId', 'activeSessionId',
                       'activeDevice', 'deviceToken', 'apnsToken', 'voipToken')


class Reader:
    """The caller, plus the few lookups rules make with get()/exists()."""

    def __init__(self, db, uid: str, claims: dict | None = None):
        self.db = db
        self.uid = uid
        self.admin = bool((claims or {}).get('admin') is True)
        self._cache: dict[str, dict | None] = {}

    def doc(self, path: str) -> dict | None:
        if path not in self._cache:
            snap = self.db.document(path).get() if hasattr(self.db, 'document') else \
                _doc_ref(self.db, path).get()
            self._cache[path] = snap.to_dict() if snap.exists else None
        return self._cache[path]

    def community_member(self) -> bool:
        p = self.doc(f'community_profiles/{self.uid}') or {}
        return p.get('isCommunityMember') is True and p.get('agreementAccepted') is True

    def owns_vehicle(self, vehicle_id) -> bool:
        if not isinstance(vehicle_id, str) or not vehicle_id:
            return False
        v = self.doc(f'vehicles/{vehicle_id}')
        return bool(v) and v.get('ownerId') == self.uid

    def in_chat(self, chat_id: str) -> bool:
        chat = self.doc(f'chats/{chat_id}') or {}
        return self.uid in (chat.get('userIds') or [])

    def my_contact(self):
        return (self.doc(f'users/{self.uid}') or {}).get('contactNumber')


def _doc_ref(db, path: str):
    parts = path.split('/')
    ref = db.collection(parts[0]).document(parts[1])
    for i in range(2, len(parts), 2):
        ref = ref.collection(parts[i]).document(parts[i + 1])
    return ref


def _field_is(name: str) -> Callable:
    return lambda r, ids, d, lst: d.get(name) == r.uid


def _any_field(*names: str) -> Callable:
    return lambda r, ids, d, lst: any(d.get(n) == r.uid for n in names)


def _or_admin(rule: Callable) -> Callable:
    return lambda r, ids, d, lst: r.admin or rule(r, ids, d, lst)


AUTH = lambda r, ids, d, lst: True                       # noqa: E731
OWNER_ID = lambda r, ids, d, lst: ids[0] == r.uid       # {userId} is the first wildcard  # noqa: E731
ADMIN = lambda r, ids, d, lst: r.admin                   # noqa: E731
MEMBER = lambda r, ids, d, lst: r.community_member()     # noqa: E731


def _transfer(r, ids, d, lst):
    if d.get('fromOwnerId') == r.uid or d.get('toUserId') == r.uid:
        return True
    contact = r.my_contact()
    return contact is not None and contact == d.get('toContact')


def _vehicle_document(r, ids, d, lst):
    return d.get('userId') == r.uid or r.owns_vehicle(d.get('vehicleId'))


def _multipurpose(r, ids, d, lst):
    return True if not lst else d.get('userID') == r.uid   # get: anyone; list: own only


# (path pattern with * for ids, rule). Order does not matter: patterns are exact.
RULES: dict[str, Callable] = {
    'users/*': AUTH,
    'users/*/reward_transactions/*': OWNER_ID,
    'users/*/product_subscriptions/*': OWNER_ID,
    'users/*/vehicles/*': OWNER_ID,
    'users/*/vehicles/*/cart/*': OWNER_ID,
    'users/*/profileSettings/*': OWNER_ID,
    'users/*/user-settings/*': AUTH,
    'vehicles/*': AUTH,
    'vehicle_transfers/*': _transfer,
    'family_members/*': _field_is('ownerId'),
    'fleets/*': _field_is('ownerId'),
    'fleet_drivers/*': _field_is('ownerId'),
    'fleet_shift_logs/*': _field_is('ownerId'),
    'vehicleDocuments/*': _vehicle_document,
    'chats/*': lambda r, ids, d, lst: r.uid in (d.get('userIds') or []),
    'chats/*/messages/*': lambda r, ids, d, lst: r.in_chat(ids[0]),
    'notifications/*': _field_is('userId'),
    'vehicle_scans/*': _any_field('ownerId', 'scannerId'),
    'web_checkout_settings/*': AUTH,
    'orders/*': _field_is('userId'),
    'ads/*': AUTH,
    'daily_usage/*': OWNER_ID,
    'parking_spots/*': AUTH,
    'multipurpose_qrs/*': _multipurpose,
    'qrcodes/*': AUTH,
    'blocked_users/*': _any_field('blockerId', 'blockedUserId'),
    'recentSearches/*': _field_is('userId'),
    'appConfig/*': AUTH,
    'calls/*': _any_field('callerId', 'receiverId'),
    'active_calls/*': _any_field('callerId', 'receiverId'),
    'referrals/*': _or_admin(_field_is('referrerUserId')),
    'referralCodes/*': AUTH,
    'partnerProgram/*': AUTH,
    'partners/*': _or_admin(OWNER_ID),
    'partners/*/private/*': _or_admin(OWNER_ID),
    'partners/*/ledger/*': _or_admin(OWNER_ID),
    'partnerCommissions/*': _or_admin(_field_is('partnerUid')),
    'partnerWithdrawals/*': _or_admin(_field_is('partnerUid')),
    'community_posts/*': MEMBER,
    'community_posts/*/likes/*': MEMBER,
    'community_posts/*/saves/*': MEMBER,
    'community_posts/*/comments/*': MEMBER,
    'community_posts/*/comments/*/likes/*': MEMBER,
    'community_profiles/*': lambda r, ids, d, lst: ids[0] == r.uid or r.community_member(),
    'config/issue_rewards': AUTH,
    'reward_catalog/*': AUTH,
    'reward_redemptions/*': _or_admin(_field_is('uid')),
    'wallet_audit_logs/*': ADMIN,
    'issue_reports/*': _or_admin(_any_field('reporterUid', 'ownerUid')),
    'civic_reports/*': _or_admin(_field_is('reporterUid')),
    'civic_reports_private/*': ADMIN,
    'civic_owner_alerts/*': _or_admin(_field_is('ownerUid')),
    'civic_awareness/*': AUTH,
    'civic_categories/*': AUTH,
    'civic_stats/*': AUTH,
    'civic_report_actions/*': ADMIN,
    'civic_admin_logs/*': ADMIN,
    'civic_points/*': _or_admin(OWNER_ID),
    'civic_points/*/ledger/*': _or_admin(OWNER_ID),
    'civic_leaderboard/*': AUTH,
}


def _match(path: str) -> tuple[Callable | None, list[str]]:
    parts = path.split('/')
    if len(parts) % 2 or not all(parts):
        return None, []
    exact = RULES.get(path)
    if exact is not None:
        return exact, []
    key = '/'.join(p if i % 2 == 0 else '*' for i, p in enumerate(parts))
    ids = [p for i, p in enumerate(parts) if i % 2 == 1]
    return RULES.get(key), ids


def collection_known(collection_path: str) -> bool:
    return _match(f'{collection_path}/x')[0] is not None


def allowed(reader: Reader, path: str, data: dict | None, *, listing: bool = False) -> bool:
    rule, ids = _match(path)
    if rule is None:
        return False
    if data is None:          # a missing document: reading "does not exist" is allowed when the path is
        return True
    try:
        return bool(rule(reader, ids, data, listing))
    except Exception:
        return False


def visible(reader: Reader, path: str, data: dict) -> dict:
    """The document as the caller may see it."""
    parts = path.split('/')
    if len(parts) == 2 and parts[0] == 'users' and parts[1] != reader.uid:
        return {k: v for k, v in data.items() if k not in PRIVATE_USER_FIELDS}
    return data
