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

### 1. App reads → API (sudo repo, branch `sudotag-api-migration`)

App writes already go through the API (bf228729). About 140 read sites
remain. Each becomes an API endpoint (reading through `firestore_db()`), and
each live listener becomes `watchApi(key, topic, load)` refreshed by
`api/refresh_ping.send(...)` after the server writes.

| Area | App files | Notes |
|---|---|---|
| Vehicles, QR, multipurpose | vehicle_store, qr_code_store, usermodel_provider, edit_vehicle_cubit, add_new_vehicle, multipurpose_* screens, notification_detail_screen | search by plate returns public fields only |
| Vehicle documents, parking, scans | vehicle_document_store, parking_spot_store, vehicle_scan_store, dashboard, document_reminder_service | |
| Fleet, drivers, calls, transfers | fleet_store, call_repository, voice_call_history_service, call_history_screen, vehicle_transfer_store | |
| Users (own + other people's public profile) | user_store, login_cubit, profile, settings_page, complete_user_profile_screen, usermodel_provider, user_profile_photo_utils, chat tiles | other users: name/photo only |
| Settings, blocks, family | user_store, blocked_users_store, family_member_store, multipurpose_connect_screen | `/me/*` reads exist; switch the app |
| Notifications, in-app inbox | notification_store, in_app_notification_global_listener, notification_inbox_hive_sync, home_widget_sync, call_history_screen | |
| Chat | chat_store, chat_cubit, conversation_screen, chat_message_hive_sync, chat_repository_impl | |
| Community | community_store (posts, likes, saves, comments, profiles) | |
| CivicSense | civic_store (reports, owner alerts, awareness, stats, points, ledger, leaderboard) | |
| Partner Programme | partner_repository, partner_models | |
| Referrals | referral_store | `/referrals` exists; switch the app |
| App config, ads, plan prices, update policy | app_update_service, dashboard (ads), admin_plan_prices | |
| Presence, session, location, FCM token reads | user_presence_service, active_session_guard, location_store, fcm_token_service | |
| Lost mode, scan notify, call routing | lost_mode_*_service, vehicle_scan_notify_service, sudotag_call_routing_service | |

When done: `cloud_firestore` is removed from `pubspec.yaml`. Nothing in the
app can touch Firestore after that.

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
