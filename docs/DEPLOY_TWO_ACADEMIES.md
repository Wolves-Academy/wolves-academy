# Deploy and rollback: two academies

Amman = Postgres schema `public` (existing live data, never moved). Wolves = schema `wolves` (created empty on first start).
Migrations are additive and run by the app itself on the first request (`init_db`, advisory-locked, one transaction per academy). Nothing existing is rewritten except: the one-time copy of old `settings.bundles` into the `packages` table, and the idempotent unpaid-flag fix already in the base.

## Before anything touches production

1. Vercel env, scope each to **Production only**: `DATABASE_URL`, `WSA_SECRET` (random 32+ chars), `AMMAN_ADMIN_PIN`, `WOLVES_ADMIN_PIN` (not 0000/1234), `WSA_INTAKE_CODE`, `CRON_SECRET`.
2. Preview deployments must not see the production database. Give Preview its own database, or leave `DATABASE_URL` unset there. A preview refuses to start on a database unless `WSA_PREVIEW_DB_OK=1`.
3. Put the production `DATABASE_URL` in a gitignored `D:\Wolves Sports Academy\.env.prod` (never in chat, never in git).
4. Backup: `python tools/backup.py` writes `backups/prod-<stamp>/` (JSON per table + MANIFEST with row counts). Read-only. Keep the folder.
5. Dry run: `tools/restore.py` into a scratch Postgres, compare the MANIFEST counts.

## Apply

1. Merge `feat/two-academies` to `main` (Vercel deploys).
2. Open `/login` once. Both academies initialise. Check `/healthz` as admin: `schema_v` and `ok`.
3. Log in as Amman admin: player count and finance totals equal the MANIFEST. Log in as Wolves: empty, own pricing.
4. Add the custom domain in Vercel.

## Rollback

- Code problem, data fine: Vercel, Deployments, previous deployment, Instant Rollback. Old code ignores the new tables and columns, so this is safe by itself.
- Data damaged (should not happen, changes are additive): stop writes, `python tools/restore.py backups/prod-<stamp> --wipe`, verify counts against MANIFEST.
- Wolves schema can be dropped without touching Amman: `DROP SCHEMA wolves CASCADE` (only if empty or you have a backup).

## Not done by the build

Applying anything to the real database. That needs `.env.prod` and an explicit go from the owner.
