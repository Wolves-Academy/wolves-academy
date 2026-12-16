# Plan: one app, two separate academies

Branch `feat/two-academies`. Base = the live purple Wolves app (Amman). Dream Academy is out of scope.

## 1. Decisions

| Topic | Decision | Why |
|---|---|---|
| Academies | `amman` (today's live app, group style) and `wolves` (Ma'arif branch, private sessions) | Owner brief |
| Isolation | Separate storage per academy. Postgres: `amman` = existing `public` schema (not moved, not renamed), `wolves` = new schema `wolves`. SQLite (local/tests): `academy.db` and `wolves.db` | Live Amman data is never copied or altered beyond additive columns; rollback = drop schema `wolves` |
| Selection | `ContextVar CURRENT_ACADEMY`, set per request from the signed session only, never from query/header | IDOR / cross-academy leaks |
| Postgres access | Pooler is transaction mode + autocommit, so `SET search_path` is unsafe. The SQL translator schema-qualifies table names (outside string literals) | Zero changes to ~300 existing queries |
| Roles | `admin` (per academy), `coach` (per academy), `intake` (cross-academy, add players/trials only) | Owner brief |
| Features | New code in blueprints/modules per feature, tests in `tests/` | Parallel builders without merge fights |

## 2. Slices (each ships with tests, in this order)

0. Security baseline (from red-team): CSRF, rate-limited login, secret required in prod, safe redirects, headers, export formula escaping, upload cap, no localhost-admin in cloud.
1. Tenancy core: academy context, two stores, academy picker at login, per-academy settings/cache/brand, backup + rollback tooling, intake role. Tests: cross-academy isolation.
2. Named packages per academy (price, sessions, validity) replacing `bundles`.
3. Renewal dashboard: hide old players, 60-day window then "Lapsed" list, plus active subscriptions.
4. CliQ: two bills per payment (package amount, bank amount); difference is the "CliQ fee" in qirsh, shown in Finance.
5. Wolves: trials with source ("how did you hear") and "referred by", convert to player, referral count.
6. Wolves: absence flow. Make-up booking (group/slot) until package end, otherwise auto-deduct.
7. Coach portal (both): fixed per-coach link + 4-digit PIN, admin sets the day's hours, coach confirms.
8. Wolves: WhatsApp Cloud API (Meta Tech Provider embedded signup), template per slot, cost shown first, no chatbot. Built behind a provider interface with a dry-run mode (real send needs the owner's Meta credentials).
9. Apple-style redesign + motion (last), reduced-motion respected, no emojis.

## 3. Safety for live Amman data

1. `tools/backup.py`: full dump of every table to a timestamped JSON + SQL file (read-only). Run BEFORE any deploy.
2. Migrations are additive only (`ADD COLUMN`, `CREATE TABLE IF NOT EXISTS`), idempotent, versioned in `settings.schema_v`.
3. Test order: local SQLite -> local Postgres clone (restored backup) -> Vercel preview with a separate database -> production.
4. Rollback: redeploy previous Vercel deployment (instant), restore tables from the backup file; new tables/columns are unused by the old code, so code rollback alone is safe.

## 4. Assumptions to confirm (flagged in the final report)

- A Wolves "private session" is a booked slot with its own coach; a player holds a package of N private sessions on the calendar model already in the app.
- "Make-up booked" gives the player a credit that moves the package end by one session.
- CliQ fee = package price - amount that reached the bank, shown in qirsh (100 qirsh = 1 JD): 150.000 vs 149.850 = 0.150 JD = 15 qirsh.
- Meta WhatsApp credentials, templates approval and the embedded-signup config are supplied by the owner.

## 5. Slice specs (what each builder implements)

Common rules: new tables go through `db.register_feature(schema_sql, migrate_fn)` (additive only, `IF NOT EXISTS`,
`-- rev N` comment bumped when the SQL changes); routes in `feat_<name>.py` `register(app)`; strings in
`i18n_x_<name>.py` (EN + AR dicts, Jordanian dialect, no emojis, no em dashes); templates in `templates/`;
tests in `tests/test_f_<name>.py` using `tests/harness.py`; every query runs in the current academy only.
Money is JD (REAL), shown with 2 decimals, fees in qirsh (1 JD = 100 qirsh).

### Slice 2 Named packages (both academies, own set each)
`packages(id, name_en, name_ar, sessions, price, valid_days, active, sort)`. Admin CRUD page `/packages`.
Replaces `settings.bundles` in the renew sheet and new-player form: picking a package fills sessions + price;
the subscription stores `package_id` and `package_name` (new columns). Existing `bundles` are copied into
packages once (Amman). Wolves starts with none. Deleting a package that has subscriptions only deactivates it.

### Slice 3 Renewal dashboard (both)
Page `/renewals` (admin) + a dashboard card. Hides everyone whose last package ended more than 60 days ago
("old players", about 1,600 in Amman). Lists: Active (package running, with sessions left and end date, ending soon first),
Ended in the last 60 days (needs renewal, one-tap WhatsApp reminder link and renew), and a separate "Lapsed" tab
(> 60 days) that is loaded on demand. Players list/search keeps working for everybody. Must stay fast with 1,600+ players
(no per-player queries, use the read cache helpers or one SQL).

### Slice 4 CliQ two bills (both)
`payments` gets `bank_amount REAL` (NULL = same as amount) and `fee REAL DEFAULT 0`. Method `cliq`: the form asks the
package amount and the bank amount; fee = amount - bank_amount (must be >= 0). Finance shows revenue = package
amounts, a new expense line "CliQ fee" (sum of fees, shown in qirsh), and the cash balance uses bank_amount for CliQ
rows. Receipt shows both. Editing a payment keeps the fee consistent. Existing payments have fee 0.

### Slice 5 Trials + referrals (Wolves only)
Intake already stores `players.lead='trial'`, `source`, `referred_by_id/name`. Add `/trials` page (admin): pending
and active trials with source and referrer, "Convert to player" (choose package, creates subscription) and "Not joining".
Add/edit forms get "How did you hear about us" (fixed list) and "Referred by" (player picker). Player card shows
"Referrals: N" (players whose referred_by_id is this player, split joined/total). Report: sources breakdown + conversion.

### Slice 6 Absence and make-up (Wolves only)
`makeups(id, player_id, missed_date, makeup_date, group_id, slot, status booked|done|cancelled, created_at)`.
Attendance "absent" for a Wolves player creates a pending decision on the admin dashboard. Admin either books a
make-up (pick group/slot + date; allowed while today <= package end date) or does nothing: then the session stays
deducted (the calendar already counted it). A booked make-up credits one session: `sub_progress` reduces used by the
number of booked/done make-ups, which moves the package end by one session. Cancelling a make-up removes the credit.
Marking the player present on the make-up date marks it done. Amman is unchanged.

### Slice 7 Coach portal (both)
`coach_days(id, coach_id, day, start_time, end_time, hours, confirmed_at, confirmed_hours, note)`. Admin sets
each coach's hours per day (page under /coaches, bulk "same hours on training days"). Coach opens a fixed link
`/c/<slug>` (random 12-char slug per coach, stored on coaches.portal_slug) and enters a 4-digit PIN
(coaches.portal_pin_hash). Throttled per link (5 wrong, 15 min lock) and per IP via `security`. Portal shows today's
hours + today's groups with attendance marking, and one "Confirm my hours" button, which writes `confirmed_at` and also
the existing coach check-in. Per-hour salary type feeds from confirmed hours. The portal session is a role "coach"
session bound to the academy of the link, so it can only use coach screens.

### Slice 8 WhatsApp Cloud API (Wolves only)
No chatbot. `wa_sends`, `wa_send_items`. Admin picks a slot (group), a template (approved by Meta; name + language +
parameter mapping stored in settings), sees "N recipients, category utility ($0.0091 each, total) or marketing
($0.0392 each, total)" BEFORE sending, confirms, and the app sends one message per player individually through the
Graph API with a provider interface (`WhatsAppProvider`: `send_template`). Credentials (phone number id, WABA id, token)
come from env/settings; embedded-signup callback stores the token. Without credentials the provider runs in dry-run
mode (logs only), which is the default and what tests use. Opt-out and per-recipient status are stored.
Jordan rates are configurable constants. Sending requires admin and a confirm token from the cost preview.

### Slice 9 Apple-style redesign
Last. Tokens, type scale (SF-like system stack), translucent materials, spring-feel transitions, press feedback,
view transitions between pages, skeletons; `prefers-reduced-motion` respected; both themes; RTL; no emojis.
