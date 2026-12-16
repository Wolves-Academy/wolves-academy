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
- CliQ fee = bank amount - package price entered in qirsh (1 JD = 1000 qirsh by convention used in the brief: 150 vs 149.85 = 150 qirsh... see slice 4 notes).
- Meta WhatsApp credentials, templates approval and the embedded-signup config are supplied by the owner.
