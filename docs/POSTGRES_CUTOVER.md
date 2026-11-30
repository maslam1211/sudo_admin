# PostgreSQL cutover: no SudoTag data in Firestore

Decided 2026-12-01. After the cutover every document lives in PostgreSQL.
Firebase keeps **Auth** (sign-in) and **FCM** (push) only. All users switch
at once (not per user), and app builds older than the release that carries
the API switch are forced to update.

## How the switch works

`api/pgstore.py` is a Firestore-compatible client over
`mirror_firestore_document`, the table that already holds a full copy of
Firestore. `api.firebase.firestore_db()` returns:

| `DATA_STORE` | store |
|---|---|
| `firestore` (default) | Firestore, as today |
| `postgres` | `PgClient` on PostgreSQL |

Every server module (API services, admin panel, worker, partner engine,
civic, push) already gets its database from `firestore_db()`. Flipping the
variable moves them all together, with no per-module rewrite. The domain
tables (accounts, vehicles, activity, social, civic, partners, commerce,
referrals) keep being filled from the document store by the same
`_copy`/`import_*` code.

`SUDOTAG_TEST_PGSTORE=1 python manage.py test` runs the whole suite on the
PostgreSQL store (632 OK on SQLite and on PostgreSQL 16).

Guards:
- `mirror_firebase` reads real Firestore only, and skips Firestore once
  `DATA_STORE=postgres`, so stale Firestore data can never overwrite
  PostgreSQL.
- `EMAIL_DELIVERY=firebase` (Firestore "Trigger Email" extension) is refused
  with `DATA_STORE=postgres`. Use SMTP.

## What must be done before the switch

The switch is safe only when nothing reads or writes Firestore directly.

### 1. App reads → API — done (2026-12-01)

App writes already went through the API (bf228729). The app's reads now go
through `/api/v1/store/get` and `/api/v1/store/query` (api/routers/store.py).
On the app side, `ApiFirestore.instance`
(lib/data/services/api_firestore.dart) replaces every
`FirebaseFirestore.instance`, with the same query API, so model code did not
change. Each returned document passes `api/docread.py`, a port of the read
side of firestore.rules (default deny). Other users' push and session tokens
are never returned. Live screens reload on refresh pushes, on resume, and on
a short poll (5–60 s by collection).

The app still depends on the `cloud_firestore` package for the `Timestamp`,
`GeoPoint` and `FieldValue` types only. It makes no Firestore calls.
Follow-up: drop the package once the models use plain `DateTime`.

Follow-up: queries return at most 2,000 documents. Move unbounded counters
(e.g. activated QRs) to `count()`.

### 2. Cloud Functions retired

Everything is ported except `sudoAiChat`. Port it, then delete all
functions. Set `CLOUD_FUNCTIONS_RETIRED=1` at the switch, so the server sends
the pushes the functions used to send.

### 3. Server reachable and current

The VPS (104.237.2.231) has been unreachable since 2026-11-29. Nothing after
5fc31d6 is deployed, and `RAZORPAY_WEBHOOK_SECRET` is not in
`/etc/sudotag/sudotag.env` yet.

## Switch day (runbook)

1. Release the app build with the API switch. In app config set
   `forceUpdate` for every older build, and wait for adoption.
2. Deploy the server (still `DATA_STORE=firestore`). Run the test suite with
   `SUDOTAG_TEST_PGSTORE=1` on the server's PostgreSQL.
3. Maintenance window: Firestore rules → deny all writes (old builds stop
   writing).
4. `python manage.py mirror_firebase --skip-storage`: final full copy.
   Check that the run status is `ok`.
5. Set `DATA_STORE=postgres` and `CLOUD_FUNCTIONS_RETIRED=1` in
   `/etc/sudotag/sudotag.env`. Restart gunicorn and `sudotag-worker`.
6. Smoke test: sign in (new and existing user), add a vehicle, scan a QR,
   chat, checkout, admin panel lists, partner sweep in worker logs.
7. Delete the Cloud Functions. Firestore rules → deny all reads and writes.
8. Keep the Firestore data read-only for 30 days as a backup, then export
   it to the server and delete it.

Rollback (before step 7 only): set `DATA_STORE=firestore` and restart.
Anything written in PostgreSQL after step 5 would then be missing from
Firestore. Export those rows (`update_time` after the switch) first.

## Known limits of the PostgreSQL store

- Queries load one collection's live rows and filter in Python, after
  pushing plain-string `==`/`in` filters into SQL. That's fine at today's
  size (hundreds to a few thousand documents per collection). Add expression
  indexes on hot fields, or move a hot collection to its own table, when one
  grows large.
- No real-time listeners (the app uses `watchApi` + refresh pings instead).
