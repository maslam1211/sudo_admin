"""Firebase Admin handles for the API (Auth, Firestore, App Check).

Kept separate from admin_app.views so importing the API does not load the
9,000-line admin views module.
"""

from __future__ import annotations

from functools import lru_cache

from admin_app.firebase_init import ensure_firebase_app


def postgres_is_master() -> bool:
    from django.conf import settings

    return getattr(settings, 'DATA_STORE', 'firestore') == 'postgres'


def firestore_db():
    """The document database every module uses.

    Firestore until the cutover; after it (DATA_STORE=postgres) the
    Firestore-compatible PostgreSQL store, so callers do not change."""
    if postgres_is_master():
        return _pg_client()
    return _firestore_client()


@lru_cache(maxsize=1)
def _pg_client():
    from .pgstore import PgClient

    return PgClient()


@lru_cache(maxsize=1)
def _firestore_client():
    from firebase_admin import firestore

    ensure_firebase_app()
    return firestore.client()


def transactional(fn):
    """Use instead of @firestore.transactional: works on both stores.

        @transactional
        def run(tx, ...): ...
        run(db.transaction(), ...)
    """
    from functools import wraps

    @wraps(fn)
    def wrapper(tx, *args, **kwargs):
        from .pgstore import PgTransaction, run_in_transaction

        if isinstance(tx, PgTransaction):
            return run_in_transaction(tx, fn, *args, **kwargs)
        from google.cloud import firestore as gcf

        return gcf.transactional(fn)(tx, *args, **kwargs)

    return wrapper


def run_transaction(db, fn):
    """Run fn(tx) in a transaction (Firestore: retried on contention).
    Inside fn read with `ref.get(transaction=tx)`, write with tx.set/tx.update."""
    return transactional(fn)(db.transaction())


def verify_id_token(token: str) -> dict:
    from firebase_admin import auth

    return auth.verify_id_token(token, app=ensure_firebase_app())


def verify_app_check_token(token: str) -> dict:
    from firebase_admin import app_check

    return app_check.verify_token(token, app=ensure_firebase_app())


def auth_module():
    from firebase_admin import auth

    ensure_firebase_app()
    return auth
