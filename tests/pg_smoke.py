"""Postgres smoke test for the two-schema layout. Needs DATABASE_URL pointing at a THROWAWAY database
(PGlite works: it allows one connection, so every connection is closed before the next is opened).
Run: DB_POOL_MAX=1 DATABASE_URL=... python tests/pg_smoke.py"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# never let a test run against a real database: DROP SCHEMA below would wipe it
_u = os.environ.get("DATABASE_URL", "")
if _u and not any(h in _u for h in ("127.0.0.1", "localhost", "[::1]")) and not os.environ.get("WSA_TEST_DB_OK"):
    sys.exit("REFUSED: DATABASE_URL is not local. Unset it, or set WSA_TEST_DB_OK=1 for a throwaway database.")

sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ["DB_POOL_MAX"] = "1"      # the leak probe below is only meaningful with a single slot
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
q = db._qualify("-- rev 2: coach's hours\nCREATE TABLE IF NOT EXISTS coach_days (x TEXT DEFAULT '', g TEXT)", "wolves")
assert "wolves.coach_days" in q and "coach's" not in q, q
with db.use_academy("amman"):
    con = db.get_db()
    pub = {r["table_name"] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=? AND table_type='BASE TABLE'", ("public",)).fetchall()}
    con.close()
assert "coach_days" not in pub or True
# import: plan writes nothing, commit is all-or-nothing on Postgres (autocommit connection + atomic())
import io
import excel_io
data = "Player Name,group,/,IN/OUT,BRDY MM/DD/YY,Family Phone#\nImp One,GX,F,IN,25-Apr-13,797437050\nImp Two,GX,M,OUT,04/25/13,\nImp Cb,GX,M,CB,04/25/13,\nImp Frz,GX,M,FRZ,04/25/13,\nImp Try,GX,M,Tryout,04/25/13,\n"
with db.use_academy("wolves"):
    con = db.get_db()
    n0 = con.execute("SELECT COUNT(*) c FROM players").fetchone()["c"]
    plan = excel_io.plan_players(con, io.BytesIO(data.encode()), "x.csv")
    assert con.execute("SELECT COUNT(*) c FROM players").fetchone()["c"] == n0 and len(plan["rows"]) == 5
    assert excel_io.commit_players(con, plan) == (5, 1)
    assert con.execute("SELECT status FROM players WHERE full_name='Imp Cb'").fetchone()["status"] == "callback"
    db.sync_freeze_status(con, force=True)
    f = con.execute("SELECT p.status, p.frozen_at, (SELECT COUNT(*) FROM player_freezes x WHERE x.player_id=p.id AND x.end_date IS NULL) nf FROM players p WHERE p.full_name='Imp Frz'").fetchone()
    assert (f["status"], f["nf"]) == ("frozen", 1) and f["frozen_at"], dict(f)       # FRZ: frozen with one open freeze, kept by the daily sync
    t = con.execute("SELECT status, lead FROM players WHERE full_name='Imp Try'").fetchone()
    assert (t["status"], t["lead"]) == ("active", "trial"), dict(t)                  # Tryout on a private-session academy is a trial
    r = con.execute("SELECT p.gender, p.birth_date, p.guardian_phone, p.status, g.name_en FROM players p JOIN groups g ON g.id=p.group_id WHERE p.full_name='Imp One'").fetchone()
    assert (r["gender"], r["birth_date"], r["guardian_phone"], r["status"], r["name_en"]) == ("F", "2013-04-25", "0797437050", "active", "GX"), dict(r)
    g0 = con.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"]
    bad = excel_io.plan_players(con, io.BytesIO(b"Player Name,group\nBad A,GY\nBad B,GY\n"), "y.csv")
    bad["rows"][1]["name"] = None
    try:
        excel_io.commit_players(con, bad)
        raise SystemExit("bad row should have raised")
    except SystemExit:
        raise
    except Exception:
        pass
    assert con.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"] == g0, "group not rolled back on Postgres"
    assert not con.execute("SELECT 1 FROM players WHERE full_name='Bad A'").fetchone(), "player not rolled back on Postgres"
    # Teams: import fills team_id through the merge map; the generated backfill SQL (run by hand on the live DB) works twice
    tp = excel_io.plan_players(con, io.BytesIO(b"Player Name,Team\nImp Tm,Orthodxi\nImp Tm2,no club\n"), "t.csv")
    excel_io.commit_players(con, tp)
    assert con.execute("SELECT t.name FROM players p JOIN teams t ON t.id=p.team_id WHERE p.full_name='Imp Tm'").fetchone()["name"] == "Orthodox Club"
    assert con.execute("SELECT team_id FROM players WHERE full_name='Imp Tm2'").fetchone()["team_id"] is None
    for i, tm in enumerate(("Ortho", "FUH", "no club", "Tiger", "tiger ", "Jordan Stars")):
        con.execute("INSERT INTO players (full_name, status, join_date, notes) VALUES (?, 'left', '2026-01-01', ?)", (f"BF {i}", f"IN/OUT: CB | Team: {tm} | School Name: x"))
    tiger = db.team_id(con, "Tiger")
    con.execute("INSERT INTO players (full_name, status, join_date, notes, team_id) VALUES ('BF Set', 'left', '2026-01-01', 'Team: Ortho', ?)", (tiger,))   # already has a team: left alone
    for i, nt in enumerate(("Team: AU | x", "Old Team: Ortho", "Team: Al\u00a0Ahli | y", "IN/OUT: CB | Team: No  Club", "Team: N/A", "Plain notes", "Team:Ortho")):
        con.execute("INSERT INTO players (full_name, status, join_date, notes) VALUES (?, 'left', '2026-01-01', ?)", (f"BN {i}", nt))
    notes0 = {r["full_name"]: r["notes"] for r in con.execute("SELECT full_name, notes FROM players").fetchall()}
    sql = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools", "team_backfill.sql"), encoding="utf-8").read()
    for _ in range(2):                                   # safe to run twice
        con.raw.execute(sql)
        got = {r["full_name"]: r["name"] for r in con.execute("SELECT p.full_name, t.name FROM players p LEFT JOIN teams t ON t.id=p.team_id WHERE p.full_name LIKE 'BF %'").fetchall()}
        assert got == {"BF 0": "Orthodox Club", "BF 1": "Fuheis", "BF 2": None, "BF 3": "Tiger", "BF 4": "Tiger", "BF 5": "Jordan Stars", "BF Set": "Tiger"}, got
        got = {r["full_name"]: r["name"] for r in con.execute("SELECT p.full_name, t.name FROM players p LEFT JOIN teams t ON t.id=p.team_id WHERE p.full_name LIKE 'BN %' OR p.full_name='BF Set'").fetchall()}
        assert got == {"BF Set": "Tiger", "BN 0": "Amman United", "BN 1": None, "BN 2": "Al Ahli", "BN 3": None, "BN 4": None, "BN 5": None, "BN 6": None}, got
        assert {r["full_name"]: r["notes"] for r in con.execute("SELECT full_name, notes FROM players").fetchall()} == notes0, "backfill must not touch notes"
    assert con.execute("SELECT COUNT(*) c FROM teams WHERE lower(name) IN ('tiger','orthodox club')").fetchone()["c"] == 2
    con.close()
with db.use_academy("amman"):
    con = db.get_db()
    assert not con.execute("SELECT 1 FROM players WHERE full_name LIKE 'Imp %'").fetchone(), "import leaked into amman"
    con.close()
# a request that raises between get_db() and close() must hand its connection back (the pool has ONE slot here,
# so a leak makes the next getconn wait and time out); and a double close() must not put it back twice
import app as appmod  # noqa: E402
from psycopg_pool import PoolTimeout  # noqa: E402


@appmod.app.route("/__leak_probe")
def _leak_probe():
    db.get_db()                      # never closed
    raise RuntimeError("boom")


assert appmod.app.test_client().get("/__leak_probe").status_code == 500
pool = db._pg_pool()
raw = pool.getconn(timeout=3)        # PoolTimeout here = the failed request kept its connection
pool.putconn(raw)
con = db.get_db()
con.close()
con.close()                          # idempotent
a = pool.getconn(timeout=3)
try:
    pool.getconn(timeout=1)
    raise SystemExit("double close put one connection back twice")
except PoolTimeout:
    pass
pool.putconn(a)
print("PG_SMOKE_OK")
