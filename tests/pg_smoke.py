"""Postgres smoke test for the two-schema layout. Needs DATABASE_URL pointing at a THROWAWAY database
(PGlite works: it allows one connection, so every connection is closed before the next is opened).
Run: DB_POOL_MAX=1 DATABASE_URL=... python tests/pg_smoke.py"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ.setdefault("DB_POOL_MAX", "1")
import database as db  # noqa: E402

assert db.is_postgres(), "set DATABASE_URL"
for s in ("wolves", "public"):
    pass
import psycopg  # noqa: E402
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
    c.execute("DROP SCHEMA IF EXISTS wolves CASCADE")
    c.execute("DROP SCHEMA public CASCADE")
    c.execute("CREATE SCHEMA public")
db.init_db()
db.init_db("wolves")


def one(slug, sql, params=()):
    with db.use_academy(slug):
        con = db.get_db()
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchall() if cur._cur.description else []
            return rows, cur.lastrowid
        finally:
            con.close()


rows, a_id = one("amman", "INSERT INTO players (full_name, group_id, status, join_date) VALUES ('A One', 1, 'active', '2026-01-01')")
rows, w_id = one("wolves", "INSERT INTO players (full_name, status, join_date) VALUES ('W One', 'active', '2026-01-01')")
assert one("amman", "SELECT COUNT(*) c FROM players")[0][0]["c"] == 1
assert one("wolves", "SELECT COUNT(*) c FROM players")[0][0]["c"] == 1
assert one("wolves", "SELECT full_name FROM players WHERE full_name='W One' AND status='active'")[0][0]["full_name"] == "W One"
# string literals are not rewritten
one("wolves", "INSERT INTO events (title, date) VALUES ('players groups settings', '2026-01-01')")
assert one("wolves", "SELECT title FROM events")[0][0]["title"] == "players groups settings"
# join, subquery, update with qualified column, alias
one("wolves", "INSERT INTO groups (name_ar, name_en) VALUES ('x','Slot A')")
one("wolves", "UPDATE players SET group_id=1 WHERE EXISTS (SELECT 1 FROM groups g WHERE g.id=1) AND players.id=?", (w_id,))
r = one("wolves", "SELECT p.full_name, g.name_en FROM players p LEFT JOIN groups g ON g.id=p.group_id")[0][0]
assert r["name_en"] == "Slot A", r
assert db.get_settings() is not None
with db.use_academy("wolves"):
    assert db.get_settings()["monthly_price"] == 120
with db.use_academy("amman"):
    assert db.get_settings()["monthly_price"] == 85
cols = None
with db.use_academy("wolves"):
    con = db.get_db(); cols = db._columns(con, "players"); con.close()
assert {"lead", "source", "referred_by_id"} <= cols, cols
print("PG_SMOKE_OK")
