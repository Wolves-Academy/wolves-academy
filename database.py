# -*- coding: utf-8 -*-
"""Wolves Sports Academy Manager, SQLite layer: schema, seed data, helpers, backups."""
import json
import os
import re
import shutil
import sys
import sqlite3
import threading as _threading
import time
import contextlib
import contextvars
from datetime import date, datetime, timedelta
from functools import lru_cache

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("WSA_DB_PATH") or os.path.join(BASE_DIR, "academy.db")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")

# ---------- two separate academies in one app ----------
# amman = the live academy (Postgres schema "public", file academy.db): never moved or renamed.
# wolves = the Ma'arif private-sessions academy (Postgres schema "wolves", file wolves.db).
# Everything below the connection layer is single-academy code: the current academy is a
# per-request ContextVar that get_db() and the SQL translator read.
ACADEMIES = {
    "amman": {"schema": "public", "file": None, "receipt": "AM", "name_en": "Amman Academy",
              "name_ar": "أكاديمية عمّان", "model": "group"},
    "wolves": {"schema": "wolves", "file": "wolves.db", "receipt": "WF", "name_en": "Wolves Academy",
               "name_ar": "أكاديمية وولفز", "model": "private"},
}
_ACAD = contextvars.ContextVar("academy", default="amman")


def current_academy():
    return _ACAD.get()


def set_academy(slug):
    if slug not in ACADEMIES:
        raise ValueError("unknown academy")
    _ACAD.set(slug)


@contextlib.contextmanager
def use_academy(slug):
    """Run a block against another academy (intake role, tests)."""
    if slug not in ACADEMIES:
        raise ValueError("unknown academy")
    tok = _ACAD.set(slug)
    try:
        yield
    finally:
        _ACAD.reset(tok)


def academy_info(slug=None):
    return ACADEMIES[slug or _ACAD.get()]


def _schema():
    return ACADEMIES[_ACAD.get()]["schema"]


def sqlite_path(slug=None):
    f = ACADEMIES[slug or _ACAD.get()]["file"]
    return DB_PATH if not f else os.path.join(os.path.dirname(DB_PATH), f)

DEFAULT_SETTINGS = {
    "monthly_price": 85,
    "sessions_per_month": 12,
    "expiry_days": 35,
    "training_days": ["Sunday", "Tuesday", "Thursday"],
    "academy_phone": "",
    "coach_pin": "1234",
    "admin_pin": "0000",
    "template_renewal": "مرحبا، اشتراك [الاسم] بأكاديمية Wolves Sports Academy قرّب يخلص (ضل [X] حصص). للتجديد: [السعر] دينار بالشهر. يعطيكم العافية.",
    "template_absence": "مرحبا، لاحظنا غياب [الاسم] عن تمرين اليوم, إن شاء الله كل شي تمام؟",
    # subscription bundles the admin can pick at renewal
    "bundles": [
        {"name_en": "Monthly", "name_ar": "شهري", "sessions": 12, "price": 85},
    ],
    # training-day schedule over time: [{"from": "YYYY-MM-DD", "days": [...]}].
    # Empty = training_days applies to all dates. Changing days "from a date"
    # appends an entry so past sessions keep their original schedule.
    "schedule_history": [],
    # whole-academy days off (Eid, court closed): [{"date": "YYYY-MM-DD", "note": ""}]
    "closed_days": [],
    # cash in the box before the app started tracking (for the running balance)
    "opening_balance": 0,
    # quick "log a session" costs: each is priced per booking / per unit and
    # entered with a quantity (3 groups = 3 court bookings)
    "cost_presets": [],
}

SEED_GROUPS = [
    ("أشبال", "Kids (U-10)", 5, 9, "mixed", "Sun/Tue/Thu", "4:00-5:30"),
    ("ناشئين", "Juniors (U-14)", 10, 13, "M", "Sun/Tue/Thu", "5:30-7:00"),
    ("شباب", "Youth (U-18)", 14, 17, "M", "Sun/Tue/Thu", "7:00-8:30"),
    ("رجال", "Men", 18, 99, "M", "Sun/Tue/Thu", "8:30-10:00"),
    ("سيدات", "Ladies", 14, 99, "F", "Sun/Tue/Thu", "3:00-4:00"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_ar TEXT NOT NULL,
    name_en TEXT NOT NULL,
    min_age INTEGER DEFAULT 0,
    max_age INTEGER DEFAULT 99,
    gender TEXT DEFAULT 'mixed',
    schedule_days TEXT DEFAULT 'Sun/Tue/Thu',
    time_slot TEXT DEFAULT '',
    wa_link TEXT DEFAULT '',               -- WhatsApp group invite link
    slots TEXT DEFAULT ''                  -- JSON [{"day":"Sunday","time":"5:00-6:30"}], empty = academy days
);
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,               -- derived: first + middle + last
    first_name TEXT DEFAULT '',
    middle_name TEXT DEFAULT '',
    last_name TEXT DEFAULT '',
    school TEXT DEFAULT '',
    birth_date TEXT,
    gender TEXT DEFAULT 'M',
    phone TEXT DEFAULT '',
    guardian_name TEXT DEFAULT '',         -- father
    guardian_phone TEXT DEFAULT '',
    parent2_name TEXT DEFAULT '',          -- mother
    parent2_phone TEXT DEFAULT '',
    group_id INTEGER REFERENCES groups(id),
    join_date TEXT,
    notes TEXT DEFAULT '',
    photo TEXT DEFAULT '',
    status TEXT DEFAULT 'active',          -- active / frozen / left (shown as Out) / callback
    trial_used INTEGER DEFAULT 0,
    frozen_at TEXT,                         -- date freezing started (NULL if not frozen)
    slots TEXT DEFAULT ''                   -- own schedule "3:*,5:Saturday", empty = all of group_id's days
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    start_date TEXT NOT NULL,
    sessions_total INTEGER DEFAULT 12,
    sessions_used INTEGER DEFAULT 0,
    price REAL DEFAULT 20,
    expiry_date TEXT NOT NULL,
    status TEXT DEFAULT 'active'            -- active / expired / finished
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    subscription_id INTEGER REFERENCES subscriptions(id),
    amount REAL NOT NULL,
    date TEXT NOT NULL,
    method TEXT DEFAULT 'cash',             -- cash / cliq / other
    note TEXT DEFAULT '',
    receipt_no TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    session_date TEXT NOT NULL,
    group_id INTEGER REFERENCES groups(id),
    status TEXT NOT NULL,                   -- present / absent / excused
    marked_by TEXT DEFAULT '',
    marked_at TEXT,
    deducted INTEGER DEFAULT 0,             -- did this row consume a session?
    unpaid INTEGER DEFAULT 0,               -- present with no active subscription
    UNIQUE(player_id, session_date)
);
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coaches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    salary_type TEXT DEFAULT 'monthly',    -- monthly / session
    salary_amount REAL DEFAULT 0,
    active INTEGER DEFAULT 1,
    join_date TEXT,
    code TEXT UNIQUE,                      -- personal login code, set by the admin
    last_login TEXT
);
CREATE TABLE IF NOT EXISTS coach_attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL REFERENCES coaches(id),
    session_date TEXT NOT NULL,
    check_in TEXT,                         -- time the coach checked in (HH:MM)
    method TEXT DEFAULT '',                -- qr / whatsapp / admin
    UNIQUE(coach_id, session_date)
);
CREATE TABLE IF NOT EXISTS checkin_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT UNIQUE NOT NULL,
    coach_id INTEGER REFERENCES coaches(id), -- NULL = court QR for any coach, else that coach's WhatsApp link
    expires TEXT NOT NULL,
    used_at TEXT
);
CREATE TABLE IF NOT EXISTS coach_logins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL REFERENCES coaches(id),
    at TEXT NOT NULL,
    ip TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    category TEXT DEFAULT 'other',
    amount REAL NOT NULL,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS salary_payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL REFERENCES coaches(id),
    month TEXT NOT NULL,                   -- YYYY-MM the salary is for
    amount REAL NOT NULL,
    date TEXT NOT NULL,                    -- day the money was handed over
    method TEXT DEFAULT 'cash'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    kind TEXT DEFAULT 'other',             -- school / outdoor / indoor / tournament / collab / sponsorship / other
    partner TEXT DEFAULT '',               -- school, sponsor or collab partner name
    location TEXT DEFAULT '',
    date TEXT NOT NULL,
    start_time TEXT DEFAULT '',
    end_time TEXT DEFAULT '',
    amount REAL,                           -- sponsorship / fee in JD (optional)
    notes TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (          -- Wolves clubs / teams (players.team_id)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS player_freezes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    start_date TEXT NOT NULL,              -- first frozen day
    end_date TEXT                          -- first active day again (NULL = still frozen)
);
"""

# expenses.recurring values
EXP_ONCE, EXP_MONTHLY, EXP_PER_SESSION = 0, 1, 2


# ---------- connection: SQLite locally, Postgres (Supabase) when DATABASE_URL is set ----------

def _pg_url():
    if os.environ.get("VERCEL_ENV") == "preview" and not os.environ.get("WSA_PREVIEW_DB_OK"):
        return ""          # a preview without its own database never connects to anything real
    # DATABASE_URL set by hand, or POSTGRES_URL from the Supabase <-> Vercel integration
    url = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
    if "?" in url:
        # the integration adds Prisma/Supabase-only params (supa=, pgbouncer=) that libpq rejects
        from urllib.parse import parse_qsl, urlencode
        base, q = url.split("?", 1)
        keep = [(k, v) for k, v in parse_qsl(q) if k not in ("supa", "pgbouncer", "connection_limit")]
        url = base + ("?" + urlencode(keep) if keep else "")
    return url


class Row(dict):
    """A result row usable like sqlite3.Row: row["col"], row[0], keys(), dict(row), tuple(row)."""
    def __getitem__(self, k):
        if isinstance(k, int):
            return list(self.values())[k]
        return dict.__getitem__(self, k)

    def __iter__(self):
        return iter(self.values())


_SUM_EQ = re.compile(r"SUM\(\s*([\w.]+)\s*=\s*'([^']*)'\s*\)", re.I)


_TABLES = ("coach_attendance", "checkin_tokens", "coach_logins", "salary_payouts", "player_freezes",
           "subscriptions", "attendance", "payments", "settings", "expenses", "players", "coaches",
           "groups", "events", "login_attempts", "packages", "trials", "makeups", "coach_days",
           "wa_sends", "wa_send_items", "teams")
_TABLE_RE = re.compile(r"(?<![\w.])(" + "|".join(_TABLES) + r")(?!\w)")

# Feature modules add their own tables/migrations through this registry (see feat_*.py):
#   db.register_feature(schema_sql, migrate_fn)  -> extra CREATE TABLE text + an additive migration
EXTRA_SCHEMA = []
EXTRA_MIGRATIONS = []


def register_feature(schema_sql="", migrate=None):
    if schema_sql:
        EXTRA_SCHEMA.append(schema_sql)
        for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", schema_sql):
            if t not in _TABLES:
                _TABLE_NAMES.add(t)
        _rebuild_table_re()
    if migrate:
        EXTRA_MIGRATIONS.append(migrate)


_TABLE_NAMES = set(_TABLES)


def _rebuild_table_re():
    global _TABLE_RE
    names = sorted(_TABLE_NAMES, key=len, reverse=True)
    _TABLE_RE = re.compile(r"(?<![\w.])(" + "|".join(names) + r")(?!\w)")
    _pg_sql.cache_clear()


def strip_comments(sql):
    """Remove `-- line comments` that sit outside 'string literals' (an apostrophe in a comment must not open a string)."""
    out = []
    for line in sql.split("\n"):
        in_str, cut = False, None
        for i, ch in enumerate(line):
            if ch == "'":
                in_str = not in_str
            elif not in_str and line.startswith("--", i):
                cut = i
                break
        out.append(line if cut is None else line[:cut])
    return "\n".join(out)


def _qualify(sql, schema):
    """Prefix every table name with its schema, leaving 'string literals' untouched."""
    sql = strip_comments(sql)
    parts = re.split(r"('(?:[^']|'')*')", sql)
    return "".join(p if i % 2 else _TABLE_RE.sub(schema + r".\1", p) for i, p in enumerate(parts))


@lru_cache(maxsize=4096)
def _pg_sql(sql, schema="public"):
    """Translate this app's SQLite dialect to Postgres. Returns (sql, is_insert)."""
    if schema != "public":
        sql = _qualify(sql, schema)
    s = _SUM_EQ.sub(r"SUM(CASE WHEN \1='\2' THEN 1 ELSE 0 END)", sql)
    s = re.sub(r"\bINTEGER PRIMARY KEY AUTOINCREMENT\b", "SERIAL PRIMARY KEY", s)
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s)
    s = re.sub(r"\bLIKE\b", "ILIKE", s)              # SQLite LIKE ignores case
    ignore = bool(re.match(r"\s*INSERT OR IGNORE\b", s, re.I))
    s = re.sub(r"^\s*INSERT OR IGNORE\b", "INSERT", s, flags=re.I)
    is_insert = bool(re.match(r"\s*INSERT\b", s, re.I))
    s = s.replace("%", "%%").replace("?", "%s")
    if ignore:
        s += " ON CONFLICT DO NOTHING"
    if is_insert and "RETURNING" not in s.upper():
        s += " RETURNING id"
    return s, is_insert


class _PgCursor:
    def __init__(self, cur, is_insert):
        self._cur = cur
        self.rowcount = cur.rowcount
        self.lastrowid = None
        if is_insert:
            row = cur.fetchone() if cur.description else None
            self.lastrowid = row["id"] if row else None

    def fetchone(self):
        return self._cur.fetchone() if self._cur.description else None

    def fetchall(self):
        return self._cur.fetchall() if self._cur.description else []

    def __iter__(self):
        return iter(self.fetchall())


# Connections taken during one web request (Postgres only). Both academies share one small pool, so a handler
# that raises between get_db() and close() would otherwise keep a slot forever and starve everyone on that
# instance. app.py opens the list first thing in a request and hands back anything still out when it ends.
_REQ = _threading.local()


def req_conns_begin():
    _REQ.cons = []


def req_conns_end():
    """Return connections a request left open. Never raises: it runs while the response is being sent.
    Returns how many were still out (0 on SQLite, where each connection is its own file handle)."""
    cons, _REQ.cons = getattr(_REQ, "cons", None), None
    left = 0
    for c in cons or ():
        try:
            if c.raw is not None:
                left += 1
                c.close()
        except Exception:
            pass
    return left


class _PgConn:
    """Same surface as the sqlite3 connection this app uses."""
    def __init__(self, raw):
        self.raw = raw
        cons = getattr(_REQ, "cons", None)
        if cons is not None:
            cons.append(self)

    def execute(self, sql, params=()):
        q, is_insert = _pg_sql(sql, _schema())
        cur = self.raw.cursor(row_factory=_pg_row_factory)
        cur.execute(q, tuple(params) if params else None)
        return _PgCursor(cur, is_insert)

    def executemany(self, sql, seq):
        for p in seq:
            self.execute(sql, p)

    def executescript(self, script):
        for stmt in (x.strip() for x in strip_comments(script).split(";")):
            if stmt:
                self.execute(stmt)

    def commit(self):
        pass                                          # autocommit: every statement is saved at once

    def rollback(self):
        pass

    def close(self):
        # once only: a second putconn of a connection another request has meanwhile taken would share it
        raw, self.raw = self.raw, None
        if raw is not None:
            _pg_pool().putconn(raw)


def _pg_row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


_POOL = {}


def _pg_pool():
    url = _pg_url()
    if url not in _POOL:
        from psycopg_pool import ConnectionPool
        # Supabase's transaction pooler does not support prepared statements
        _POOL[url] = ConnectionPool(url, min_size=1, max_size=int(os.environ.get("DB_POOL_MAX", "8")),
                                    kwargs={"autocommit": True, "prepare_threshold": None}, open=True,
                                    timeout=10)
    return _POOL[url]


def is_postgres():
    return bool(_pg_url())


def get_db():
    if is_postgres():
        return _PgConn(_pg_pool().getconn())
    con = sqlite3.connect(sqlite_path())
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


COPY_TABLES = ["groups", "players", "subscriptions", "payments", "attendance", "settings", "coaches",
               "coach_attendance", "checkin_tokens", "coach_logins", "expenses", "salary_payouts", "events",
               "player_freezes"]


def copy_from(src_url):
    """Moving to a new database (e.g. Tokyo -> Frankfurt): copy every table from src_url into
    this database, once, while this one has no players yet. Ids are kept, sequences moved on.
    Returns rows copied per table, or None when there was nothing to do."""
    import psycopg
    dst_url = _pg_url()
    if not dst_url or not src_url or src_url.strip() == dst_url:
        return None
    with psycopg.connect(dst_url, autocommit=True, prepare_threshold=None) as dst, \
            psycopg.connect(src_url.strip(), autocommit=True, prepare_threshold=None) as src:
        if not src.execute("SELECT COUNT(*) FROM players").fetchone()[0]:
            return None
        done = {}
        with dst.transaction():
            # transaction-scoped lock: safe on Supabase's transaction pooler; a second cold
            # start at the same moment skips, and a copied database is never copied again
            if not dst.execute("SELECT pg_try_advisory_xact_lock(424242)").fetchone()[0] \
                    or dst.execute("SELECT COUNT(*) FROM players").fetchone()[0]:
                return None
            dst.execute("TRUNCATE " + ", ".join(COPY_TABLES) + " RESTART IDENTITY CASCADE")
            for t in COPY_TABLES:
                dcols = {r[0] for r in dst.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s",
                    (t,)).fetchall()}
                cur = src.execute(f"SELECT * FROM {t}")
                idx = [i for i, c in enumerate(cur.description) if c.name in dcols]
                cols = [cur.description[i].name for i in idx]
                rows = [tuple(r[i] for i in idx) for r in cur.fetchall()]
                if rows:
                    with dst.cursor() as w:
                        w.executemany(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                                      rows)
                if "id" in dcols:
                    dst.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), "
                                f"GREATEST((SELECT COALESCE(MAX(id), 0) FROM {t}), 1))")
                done[t] = len(rows)
    _SETTINGS["data"] = None
    return done


@contextlib.contextmanager
def atomic(con):
    """All-or-nothing block: BEGIN..COMMIT on Postgres (safe on the transaction pooler: one backend per
    transaction), a normal transaction on SQLite. Use for multi-row writes (convert, make-up, send)."""
    if isinstance(con, _PgConn):
        with con.raw.transaction():
            yield con
    else:
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise


def _columns(con, table):
    if is_postgres():
        return {r["column_name"] for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name=? AND table_schema=?",
            (table, _schema())).fetchall()}
    return {r["name"] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}


SCHEMA_V = 3   # bump when SCHEMA/_migrate change; a cold start skips setup when the DB is current


ACADEMY_DEFAULTS = {
    # wolves: private sessions, its own prices/packages; admin PIN comes from WOLVES_ADMIN_PIN when set
    "wolves": {"monthly_price": 120, "sessions_per_month": 8, "expiry_days": 45,
               "bundles": [], "template_renewal": "مرحبا، باقة [الاسم] بأكاديمية وولفز قرّب تخلص (ضل [X] جلسات). للتجديد: [السعر] دينار. يعطيكم العافية."},
}


def _src(fn):
    import inspect
    try:
        return inspect.getsource(fn)
    except (OSError, TypeError):
        return getattr(fn, "__qualname__", "")


def _schema_version():
    import hashlib
    h = hashlib.sha1((SCHEMA + "".join(EXTRA_SCHEMA) + "".join(_src(f) for f in EXTRA_MIGRATIONS) + _src(_migrate)
                      + getattr(sys.modules[__name__], "MIGRATE_REV", "")).encode()).hexdigest()[:8]
    return f"{SCHEMA_V}.{h}"


def init_db(academy=None):
    if academy:
        with use_academy(academy):
            return init_db()
    con = get_db()
    try:
        if is_postgres() and _schema() != "public":
            con.execute("CREATE SCHEMA IF NOT EXISTS " + _schema())
        if _is_current(con):
            return                # ~30 round trips saved on every serverless cold start
        if isinstance(con, _PgConn):
            # one cold start at a time: DDL + data setup in a single transaction under an advisory lock
            with con.raw.transaction():
                con.raw.execute("SET LOCAL lock_timeout = '15s'")
                con.raw.execute("SELECT pg_advisory_xact_lock(%s)", (7340 + list(ACADEMIES).index(_ACAD.get()),))
                if not _is_current(con):
                    _init_body(con)
        else:
            _init_body(con)
    finally:
        con.close()


def _is_current(con):
    if isinstance(con, _PgConn) and not con.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema=? AND table_name='settings'",
            (_schema(),)).fetchone():
        return False                       # no tables yet (a failing query would abort the init transaction)
    try:
        row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    except Exception:
        return False                       # no tables yet (SQLite: error; Postgres: caught by the schema probe)
    if not row:
        return False
    data = json.loads(row["data"])
    env_pin = os.environ.get(_ACAD.get().upper() + "_ADMIN_PIN")
    if env_pin and data.get("admin_pin") in ("0000", "1234", "", None) and env_pin != data.get("admin_pin"):
        return False                       # the host set a real PIN after the first start: apply it
    return data.get("schema_v") == _schema_version()


def _init_body(con):
    con.executescript(SCHEMA)
    _migrate(con)
    for extra in EXTRA_SCHEMA:
        con.executescript(extra)
    _enable_rls(con, "".join(EXTRA_SCHEMA))      # feature tables exist only now, not when _migrate ran
    for fn in EXTRA_MIGRATIONS:
        fn(con)
    if con.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"] == 0 and _ACAD.get() == "amman":
        con.executemany(
            "INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot) VALUES (?,?,?,?,?,?,?)",
            SEED_GROUPS,
        )
    if con.execute("SELECT COUNT(*) c FROM settings").fetchone()["c"] == 0:
        first = dict(DEFAULT_SETTINGS)
        first.update(ACADEMY_DEFAULTS.get(_ACAD.get(), {}))
        first["admin_pin"] = os.environ.get(_ACAD.get().upper() + "_ADMIN_PIN") or first["admin_pin"]
        if _ACAD.get() != "amman":
            first["wolves_pricing"] = True        # the one-time Amman price reset must not run here
        con.execute("INSERT INTO settings (id, data) VALUES (1, ?)", (json.dumps(first, ensure_ascii=False),))
    # salary Due/Paid tracking starts the month this version first ran: earlier
    # months were settled outside the app and must not show up as owed
    row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    data = json.loads(row["data"])
    changed = False
    if "salary_tracking_from" not in data:
        data["salary_tracking_from"] = date.today().strftime("%Y-%m")
        changed = True
    if not data.get("wolves_pricing"):
        # first Wolves start: replace prices copied from Dream (20 JD a month, its bundles
        # and court/water prices), but only while nothing was sold or spent yet
        if not con.execute("SELECT 1 FROM subscriptions LIMIT 1").fetchone():
            data["monthly_price"] = DEFAULT_SETTINGS["monthly_price"]
            data["bundles"] = DEFAULT_SETTINGS["bundles"]
        if not con.execute("SELECT 1 FROM expenses LIMIT 1").fetchone():
            data["cost_presets"] = []
        data.pop("deduct_on_absence", None)
        data["wolves_pricing"] = True
        changed = True
    if not data.get("trial_fix"):
        # the add-player form used to tick "trial used" by default, so nobody got a free
        # trial: give it back to everyone who never had a trial mark or a package
        con.execute("UPDATE players SET trial_used=0 WHERE trial_used=1 "
                    "AND NOT EXISTS (SELECT 1 FROM attendance a WHERE a.player_id=players.id AND a.trial=1) "
                    "AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.player_id=players.id)")
        data["trial_fix"] = True
        changed = True
    env_pin = os.environ.get(_ACAD.get().upper() + "_ADMIN_PIN")
    if env_pin and data.get("admin_pin") in ("0000", "1234", "", None) and data.get("admin_pin") != env_pin:
        data["admin_pin"] = env_pin          # a default PIN never survives once the host sets a real one
        changed = True
    if data.get("schema_v") != _schema_version():
        data["schema_v"] = _schema_version()
        changed = True
    if changed:
        con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
    con.commit()


def _enable_rls(con, sql):
    if is_postgres():
        # Supabase also serves every public table over its web API; with row level security on
        # and no policies that API sees nothing, while this app (the table owner) is unaffected
        on = {r[0] for r in con.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relrowsecurity", (_schema(),)).fetchall()}
        for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", sql):
            if t not in on:      # ENABLE takes a heavy lock on a live table, so only when it is needed
                con.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")


def _migrate(con):
    """Add columns introduced after the first release, without touching existing data."""
    cols = _columns(con, "players")
    if "added_by" not in cols:
        con.execute("ALTER TABLE players ADD COLUMN added_by TEXT DEFAULT ''")
    acols = _columns(con, "attendance")
    if "trial" not in acols:
        con.execute("ALTER TABLE attendance ADD COLUMN trial INTEGER DEFAULT 0")
    gcols = _columns(con, "groups")
    if "wa_link" not in gcols:
        con.execute("ALTER TABLE groups ADD COLUMN wa_link TEXT DEFAULT ''")
    if "slots" not in gcols:
        con.execute("ALTER TABLE groups ADD COLUMN slots TEXT DEFAULT ''")
        # the free-text days/time typed before become real per-day slots; text left at the
        # form's old default takes the academy's real training days so packages count as before
        row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
        academy = "/".join((json.loads(row["data"]) if row else {}).get("training_days")
                           or DEFAULT_SETTINGS["training_days"])
        for g in con.execute("SELECT id, schedule_days, time_slot FROM groups").fetchall():
            text = g["schedule_days"] if (g["schedule_days"] or "Sun/Tue/Thu") != "Sun/Tue/Thu" else academy
            con.execute("UPDATE groups SET slots=? WHERE id=?",
                        (json.dumps(parse_days_text(text, g["time_slot"])), g["id"]))
    if "slots" not in cols:
        con.execute("ALTER TABLE players ADD COLUMN slots TEXT DEFAULT ''")
    for col, ddl in (("lead", "TEXT DEFAULT ''"), ("source", "TEXT DEFAULT ''"), ("referred_by_id", "INTEGER"),
                     ("referred_by_name", "TEXT DEFAULT ''"), ("team_id", "INTEGER")):     # team_id: Wolves club / team (teams table)
        if col not in cols:                     # intake / trial / referral tracking (additive)
            con.execute(f"ALTER TABLE players ADD COLUMN {col} {ddl}")
    if "method" not in _columns(con, "coach_attendance"):
        con.execute("ALTER TABLE coach_attendance ADD COLUMN method TEXT DEFAULT ''")
    scols = _columns(con, "subscriptions")
    if "paused_days" not in scols:
        con.execute("ALTER TABLE subscriptions ADD COLUMN paused_days INTEGER DEFAULT 0")
    ecols = _columns(con, "expenses")
    if ecols and "recurring" not in ecols:
        con.execute("ALTER TABLE expenses ADD COLUMN recurring INTEGER DEFAULT 0")
    if ecols and "end_date" not in ecols:
        con.execute("ALTER TABLE expenses ADD COLUMN end_date TEXT")
    if ecols and "qty" not in ecols:
        con.execute("ALTER TABLE expenses ADD COLUMN qty REAL DEFAULT 1")
        con.execute("ALTER TABLE expenses ADD COLUMN unit_price REAL")
    _enable_rls(con, SCHEMA)
    # players frozen before freeze periods existed get an open freeze row
    for p in con.execute("SELECT id, frozen_at FROM players WHERE status='frozen' AND frozen_at IS NOT NULL").fetchall():
        has = con.execute("SELECT 1 FROM player_freezes WHERE player_id=? AND end_date IS NULL",
                          (p["id"],)).fetchone()
        if not has:
            con.execute("INSERT INTO player_freezes (player_id, start_date) VALUES (?,?)",
                        (p["id"], p["frozen_at"]))
    # a frozen player marked present must never count as an unpaid session
    con.execute(
        "UPDATE attendance SET unpaid=0 WHERE unpaid=1 AND EXISTS (SELECT 1 FROM player_freezes f "
        "WHERE f.player_id=attendance.player_id AND attendance.session_date >= f.start_date "
        "AND (f.end_date IS NULL OR attendance.session_date < f.end_date))")


_SETTINGS = {}      # (db url, file, academy) -> (time, json); one entry per academy, never swapped


def get_settings():
    # settings are read by nearly every helper; on a remote database a 5-second copy saves
    # dozens of round trips per page (ponytail: per-process cache, 5s staleness across workers)
    key = (_pg_url(), sqlite_path(), _ACAD.get())
    hit = _SETTINGS.get(key)
    if hit and time.time() - hit[0] < 5:
        return json.loads(hit[1])
    con = get_db()
    row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    con.close()
    data = dict(DEFAULT_SETTINGS)
    data.update(ACADEMY_DEFAULTS.get(_ACAD.get(), {}))
    if row:
        data.update(json.loads(row["data"]))
    _SETTINGS[key] = (time.time(), json.dumps(data))
    return data


def save_settings(data):
    con = get_db()
    con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
    con.commit()
    con.close()
    _SETTINGS.pop((_pg_url(), sqlite_path(), _ACAD.get()), None)


# ---------- business helpers ----------

def today_str():
    return date.today().isoformat()


_WD = {"Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3,
       "Friday": 4, "Saturday": 5, "Sunday": 6}
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_EPOCH = date(2000, 1, 1)


def _d(v):
    return v if isinstance(v, date) else date.fromisoformat(v)


# ----- per-group / per-player schedules -----
# A group trains on its own days and times (slots). A player follows all of their group's
# days unless they pick their own: tokens "gid:*" (every day of that group) or "gid:Saturday".
# A player can train with more than one group this way.

WEEK_ORDER = ["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]  # Jordan's week


def parse_days_text(days_text, time_text=""):
    """'Sun/Tue/Thu' (+ one time for all) -> slots. Unknown words are ignored."""
    out = []
    for w in re.split(r"[/,\s]+", days_text or ""):
        day = next((n for n in WEEK_ORDER if w and n.lower().startswith(w.lower()[:3])), None)
        if day and all(s["day"] != day for s in out):
            out.append({"day": day, "time": (time_text or "").strip()})
    return sorted(out, key=lambda s: WEEK_ORDER.index(s["day"]))


def group_slots(g):
    """[{'day', 'time'}] of a group row in week order; empty = follows the academy's training days."""
    return list(_parse_slots((g["slots"] if "slots" in g.keys() else "") or ""))


@lru_cache(maxsize=256)
def _parse_slots(raw):
    try:
        data = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return ()
    out = [s for s in data if isinstance(s, dict) and s.get("day") in _WD]
    return tuple(sorted(out, key=lambda s: WEEK_ORDER.index(s["day"])))


def slots_label(slots, lang="en"):
    """'Sat 6:00 · Sun 5:00' for display."""
    ar = {"Saturday": "السبت", "Sunday": "الأحد", "Monday": "الاثنين", "Tuesday": "الثلاثاء",
          "Wednesday": "الأربعاء", "Thursday": "الخميس", "Friday": "الجمعة"}
    times = {s.get("time") for s in slots}
    name = (lambda d: ar[d]) if lang == "ar" else (lambda d: d[:3])
    if len(times) == 1:   # same time every day: "Sun/Tue/Thu 5:00"
        t = times.pop()
        return "/".join(name(s["day"]) for s in slots) + (f" {t}" if t else "")
    return " · ".join(f'{name(s["day"])} {s.get("time") or ""}'.strip() for s in slots)


def _groups_map(con):
    cached = _cached(con, "groups", lambda c: {r["id"]: Row(dict(r)) for r in c.execute("SELECT * FROM groups").fetchall()})
    if cached is not None:
        return cached
    return {r["id"]: r for r in con.execute("SELECT * FROM groups").fetchall()}


def _player_row(con, player_id):
    cached = _cached(con, "players", lambda c: {r["id"]: Row(dict(r)) for r in c.execute("SELECT * FROM players").fetchall()})
    if cached is not None:
        return cached.get(player_id)
    return con.execute("SELECT * FROM players WHERE id=?", (player_id,)).fetchone()


def player_tokens(p):
    """The player's schedule tokens; no own pick = every day of their group."""
    raw = ((p["slots"] if "slots" in p.keys() else "") or "")
    toks = [t.strip() for t in raw.split(",") if ":" in t]
    if not toks and p["group_id"]:
        toks = [f"{p['group_id']}:*"]
    return toks


def tokens_to_store(p_group_id, toks):
    """What goes in players.slots: '' when it's just 'all of my group'."""
    toks = list(dict.fromkeys(t for t in toks if ":" in t))
    return "" if toks == [f"{p_group_id}:*"] or not toks else ",".join(toks)


def player_group_ids(p):
    return {int(t.split(":")[0]) for t in player_tokens(p) if t.split(":")[0].isdigit()}


def player_weekdays(con, player_id):
    """Weekday ints the player trains on, or None to follow the academy's training days."""
    p = _player_row(con, player_id)
    return weekdays_of(p, _groups_map(con)) if p else None


def weekdays_of(p, groups):
    """Weekday ints of a player row (or {'group_id', 'slots'}) given {gid: group row}."""
    wds = set()
    for tok in player_tokens(p):
        gid, day = tok.split(":", 1)
        g = groups.get(int(gid)) if gid.isdigit() else None
        if not g:
            continue
        gdays = {_WD[s["day"]] for s in group_slots(g)}
        if day == "*":
            if not gdays:
                return None   # that group trains on the academy days
            wds |= gdays
        elif day in _WD:
            wds.add(_WD[day])
    return wds or None


def group_days(g):
    """Weekday names a group trains on; empty = the academy's training days."""
    return [s["day"] for s in group_slots(g)]


def on_roster(p, gid, d, g=None):
    """Is player p on group gid's sheet on date d? On a day the group doesn't normally
    train (an extra session) every member shows."""
    wd = WEEKDAY_NAMES[_d(d).weekday()]
    mine = [t.split(":", 1)[1] for t in player_tokens(p) if t.split(":")[0] == str(gid)]
    if not mine:
        return False
    gd = group_days(g) if g is not None else []
    return "*" in mine or wd in mine or (gd and wd not in gd)


# ----- training-day schedule (changes over time) -----

def schedule_entries(settings=None):
    """The schedule as [(from_date, {weekday ints})], oldest first. Each entry
    applies from its date until the next entry starts."""
    settings = settings or get_settings()
    out = []
    for e in settings.get("schedule_history") or []:
        try:
            out.append((_d(e["from"]), {_WD[x] for x in e.get("days", []) if x in _WD}))
        except (KeyError, ValueError, TypeError):
            continue
    out.sort(key=lambda x: x[0])
    if not out:
        out = [(_EPOCH, {_WD[x] for x in (settings.get("training_days") or []) if x in _WD})]
    return out


def weekdays_on(entries, d):
    cur = entries[0][1] if entries else set()
    for frm, wds in entries:
        if frm <= d:
            cur = wds
        else:
            break
    return cur


def closed_dates(settings=None):
    """Days off for the whole academy (a cancelled session of one group is not one)."""
    settings = settings or get_settings()
    out = set()
    for c in settings.get("closed_days") or []:
        if isinstance(c, dict) and c.get("group_id"):
            continue
        try:
            out.add(_d(c["date"] if isinstance(c, dict) else c))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def training_weekdays(settings=None):
    """Weekday ints (0=Mon) the academy trains on today."""
    return weekdays_on(schedule_entries(settings), date.today())


def days_on(settings, d):
    """Training-day names in force on date d."""
    wds = weekdays_on(schedule_entries(settings), _d(d))
    return [n for n in WEEKDAY_NAMES if _WD[n] in wds]


def set_training_days(settings, days, effective_from):
    """Change the training days from `effective_from` onward. Earlier dates keep
    the schedule they actually had, so past session counts never move."""
    days = [d for d in WEEKDAY_NAMES if d in set(days)]
    hist = list(settings.get("schedule_history") or [])
    if not hist:
        hist = [{"from": _EPOCH.isoformat(), "days": list(settings.get("training_days") or [])}]
    if days_on({**settings, "schedule_history": hist}, effective_from) != days:
        hist = [h for h in hist if h["from"] < effective_from]
        hist.append({"from": effective_from, "days": days})
    settings["schedule_history"] = hist
    settings["training_days"] = days_on(settings, date.today())
    return settings


def is_training_day(d, settings=None):
    settings = settings or get_settings()
    d = _d(d)
    return d.weekday() in weekdays_on(schedule_entries(settings), d) and d not in closed_dates(settings)


def scheduled_session_dates(start_iso, count, wds):
    """The next `count` dates on/after start_iso whose weekday is in wds (fixed schedule)."""
    if not wds or count <= 0:
        return []
    d = _d(start_iso)
    out = []
    for _ in range(count * 12 + 90):
        if d.weekday() in wds:
            out.append(d)
            if len(out) >= count:
                break
        d += timedelta(days=1)
    return out


def session_dates(start, count, settings=None, skip=None, wds=None):
    """The next `count` real sessions on/after `start`: training days per the
    schedule in force on each date (or the player's own weekdays `wds`), minus
    closed days and any date `skip(d)` rejects (a player's freeze)."""
    settings = settings or get_settings()
    entries = schedule_entries(settings)
    closed = closed_dates(settings)
    if count <= 0 or not (wds or any(w for _, w in entries)):
        return []
    d = _d(start)
    out = []
    for _ in range(3660):
        if (d.weekday() in wds if wds else d.weekday() in weekdays_on(entries, d)) \
                and d not in closed and not (skip and skip(d)):
            out.append(d)
            if len(out) >= count:
                break
        d += timedelta(days=1)
    return out


def sessions_between(d1, d2, settings=None):
    """Every training session date in [d1, d2] (inclusive)."""
    settings = settings or get_settings()
    entries = schedule_entries(settings)
    closed = closed_dates(settings)
    d, end, out = _d(d1), _d(d2), []
    while d <= end:
        if d.weekday() in weekdays_on(entries, d) and d not in closed:
            out.append(d)
        d += timedelta(days=1)
    return out


# ----- freezes -----

# ---------- per-page read cache ----------
# On a remote database each query is a network round trip, and list pages ask the same
# per-player questions 60+ times. During a page view (GET) these tables are read once,
# grouped by player, and answered from memory. Writes (POST) never use the cache.
_RC = _threading.local()


def read_cache_begin():
    _RC.data = {}


def read_cache_end():
    _RC.data = None


def _rc():
    """This page view's cache for the CURRENT academy (ids repeat across academies), or None when off."""
    data = getattr(_RC, "data", None)
    return None if data is None else data.setdefault(_ACAD.get(), {})


def _cached(con, key, loader):
    """Grouped table snapshot for this page view, or None when the cache is off."""
    data = _rc()
    if data is None:
        return None
    if key not in data:
        data[key] = loader(con)
    return data[key]


def _group(rows, key="player_id"):
    out = {}
    for r in rows:
        out.setdefault(r[key], []).append(Row(dict(r)))
    return out


def _player_subs(con, player_id):
    """Subscriptions of a player, newest first."""
    allsubs = _cached(con, "subs", lambda c: _group(c.execute(
        "SELECT * FROM subscriptions ORDER BY start_date DESC, id DESC").fetchall()))
    if allsubs is not None:
        return allsubs.get(player_id, [])
    return con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date DESC, id DESC",
                       (player_id,)).fetchall()


def freeze_ranges(con, player_id):
    """[(start, end_exclusive_or_None)] for a player, oldest first."""
    allf = _cached(con, "freezes", lambda c: _group(c.execute(
        "SELECT player_id, start_date, end_date FROM player_freezes ORDER BY start_date").fetchall()))
    if allf is not None:
        return [(_d(r["start_date"]), _d(r["end_date"]) if r["end_date"] else None)
                for r in allf.get(player_id, [])]
    rows = con.execute("SELECT start_date, end_date FROM player_freezes WHERE player_id=? ORDER BY start_date",
                       (player_id,)).fetchall()
    return [(_d(r["start_date"]), _d(r["end_date"]) if r["end_date"] else None) for r in rows]


def _freeze_skipper(ranges):
    """skip(d) for session math. An open freeze covers its start up to today;
    future sessions are projected as if the player returns tomorrow."""
    if not ranges:
        return None
    today = date.today()

    def skip(d):
        for s, e in ranges:
            if d >= s and (d < e if e else d <= max(today, s)):
                return True
        return False
    return skip


def group_closed_dates(settings, group_id):
    """Dates when only this group's session was cancelled."""
    if not group_id:
        return set()
    return {_d(c["date"]) for c in settings.get("closed_days") or []
            if isinstance(c, dict) and c.get("group_id") and int(c["group_id"]) == int(group_id)}


def player_skipper(con, player_id, settings):
    """skip(d) for a player's session math: their freezes + their groups' cancelled sessions."""
    fs = _freeze_skipper(freeze_ranges(con, player_id))
    p = _player_row(con, player_id)
    gclosed = set()
    for gid in (player_group_ids(p) if p else ()):
        gclosed |= group_closed_dates(settings, gid)
    if not gclosed:
        return fs
    return lambda d: d in gclosed or bool(fs and fs(d))


def frozen_on(con, player_id, d):
    sk = _freeze_skipper(freeze_ranges(con, player_id))
    return bool(sk and sk(_d(d)))


# ----- subscriptions -----

def sub_progress(con, sub, settings=None):
    """Calendar-based progress for a subscription.

    Sessions are the next `sessions_total` training days from start_date, using
    the schedule in force on each date and skipping closed days and the player's
    freeze periods. A session is consumed when its date passes, attended or not.
    Returns {total, used, left, expiry, days_left, active, dates}.
    """
    # pages ask about the same package several times (list, owed, projection): once per page view
    rc = _rc()
    key = ("prog", sub["id"], sub["start_date"], sub["sessions_total"], sub["player_id"])
    if rc is not None and key in rc:
        return rc[key]
    out = _sub_progress(con, sub, settings)
    if rc is not None:
        rc[key] = out
    return out


def _makeup_pairs(con, sub, settings, skip):
    """[(missed, makeup)] booked/done make-ups of this subscription that still hold (not on a closed or
    frozen day). Private-session academies only: any other academy costs zero queries."""
    if ACADEMIES[_ACAD.get()]["model"] != "private":
        return []
    allm = _cached(con, ("makeups", _ACAD.get()), lambda c: _group(c.execute(
        "SELECT sub_id, missed_date, makeup_date FROM makeups WHERE status IN ('booked','done')").fetchall(),
        "sub_id"))
    rows = allm.get(sub["id"], []) if allm is not None else con.execute(
        "SELECT missed_date, makeup_date FROM makeups WHERE sub_id=? AND status IN ('booked','done')",
        (sub["id"],)).fetchall()
    closed = closed_dates(settings) if rows else ()
    pairs = [(_d(r["missed_date"]), _d(r["makeup_date"])) for r in rows]
    return [(m, u) for m, u in pairs if u not in closed and not (skip and skip(u))]


def _makeup_on_mark(con, player_id, d, status):
    """Attendance hook (private academies): present on a make-up date = done; a missed date that is no
    longer absent loses its make-up."""
    if ACADEMIES[_ACAD.get()]["model"] != "private":
        return
    if status == "present":
        con.execute("UPDATE makeups SET status='done' WHERE player_id=? AND makeup_date=? AND status='booked'",
                    (player_id, d))
    else:
        con.execute("UPDATE makeups SET status='booked' WHERE player_id=? AND makeup_date=? AND status='done'",
                    (player_id, d))
    if status != "absent":
        con.execute("UPDATE makeups SET status='cancelled' WHERE player_id=? AND missed_date=? AND status='booked'",
                    (player_id, d))
    con.commit()


def _sub_progress(con, sub, settings=None):
    settings = settings or get_settings()
    total = int(sub["sessions_total"] or 0)
    # legacy: freezes before player_freezes existed shifted the calendar by N days
    paused = int(sub["paused_days"]) if ("paused_days" in sub.keys() and sub["paused_days"]) else 0
    today = date.today()
    skip = player_skipper(con, sub["player_id"], settings)
    mk = _makeup_pairs(con, sub, settings, skip)
    if mk:      # a missed session with a make-up is skipped, the make-up date joins the schedule, first N win
        missed = {m for m, _ in mk}
        skip = (lambda d, s0=skip: d in missed or bool(s0 and s0(d)))
    sched = session_dates(sub["start_date"], total + len(mk), settings, skip,
                          player_weekdays(con, sub["player_id"]))
    if mk:
        sched = sorted(set(sched) | {u for _, u in mk})[:total]
    else:
        sched = sched[:total]
    if sched:
        expiry_iso = (sched[-1] + timedelta(days=paused)).isoformat()
        cutoff = today - timedelta(days=paused)
        used = max(0, min(total, sum(1 for s in sched if s <= cutoff)))
    else:
        used = max(0, min(total, int(sub["sessions_used"] or 0)))
        expiry_iso = sub["expiry_date"]
    left = total - used
    exp = _d(expiry_iso)
    return {"total": total, "used": used, "left": left, "expiry": expiry_iso,
            "days_left": (exp - today).days, "active": today <= exp,
            "dates": sched}


def get_active_subscription(con, player_id, settings=None):
    """Return the player's active subscription (most recent), keeping the stored
    sessions_used / expiry_date / status in sync with the calendar. Else None."""
    settings = settings or get_settings()
    subs = _player_subs(con, player_id)
    today = date.today()
    progs = [(s, sub_progress(con, s, settings)) for s in subs]
    live = [s for s, p in progs if p["active"]]
    # the package running today wins; otherwise the next one waiting to start
    current = [s for s in live if _d(s["start_date"]) <= today]
    found = current[0]["id"] if current else (live[-1]["id"] if live else None)
    dirty = False
    for s, prog in progs:
        if s["id"] == found:
            new_status = "active"
        elif prog["active"]:
            new_status = "active" if _d(s["start_date"]) > today else "finished"
        else:
            new_status = "finished" if prog["used"] >= prog["total"] else "expired"
        if (s["sessions_used"] != prog["used"] or s["expiry_date"] != prog["expiry"] or s["status"] != new_status):
            con.execute("UPDATE subscriptions SET sessions_used=?, expiry_date=?, status=? WHERE id=?",
                        (prog["used"], prog["expiry"], new_status, s["id"]))
            if isinstance(s, dict):          # cached copy: keep it in step with the row
                s.update(sessions_used=prog["used"], expiry_date=prog["expiry"], status=new_status)
            dirty = True
    if dirty:
        con.commit()
    if getattr(_RC, "data", None) is not None:
        return next((s for s in subs if s["id"] == found), None)
    return con.execute("SELECT * FROM subscriptions WHERE id=?", (found,)).fetchone() if found else None


def covered_on(con, player_id, d, settings=None):
    """True if a subscription period (start .. live expiry) covers date d."""
    settings = settings or get_settings()
    d = _d(d)
    for s in con.execute("SELECT * FROM subscriptions WHERE player_id=?", (player_id,)).fetchall():
        if _d(s["start_date"]) <= d <= _d(sub_progress(con, s, settings)["expiry"]):
            return True
    return False


def refresh_unpaid(con, player_id, settings=None):
    """Recompute the unpaid flag on every 'present' mark of a player: unpaid means
    no subscription covered that date, it wasn't the free trial and the player
    wasn't frozen. A late (backdated) renewal therefore clears old flags."""
    settings = settings or get_settings()
    subs = con.execute("SELECT * FROM subscriptions WHERE player_id=?", (player_id,)).fetchall()
    periods = [(_d(s["start_date"]), _d(sub_progress(con, s, settings)["expiry"])) for s in subs]
    skip = _freeze_skipper(freeze_ranges(con, player_id))
    for a in con.execute("SELECT id, session_date, status, unpaid, COALESCE(trial,0) trial "
                         "FROM attendance WHERE player_id=?", (player_id,)).fetchall():
        d = _d(a["session_date"])
        covered = any(s <= d <= e for s, e in periods)
        want = 1 if (a["status"] == "present" and not a["trial"] and not covered
                     and not (skip and skip(d))) else 0
        if want != a["unpaid"]:
            con.execute("UPDATE attendance SET unpaid=? WHERE id=?", (want, a["id"]))
    con.commit()


def next_receipt_no(con):
    year = date.today().year
    prefix = f"{ACADEMIES[_ACAD.get()]['receipt']}-{year}-"
    row = con.execute(
        "SELECT receipt_no FROM payments WHERE receipt_no LIKE ? ORDER BY id DESC LIMIT 1", (prefix + "%",)
    ).fetchone()
    n = int(row["receipt_no"].split("-")[-1]) + 1 if row else 1
    return f"{prefix}{n:04d}"


def subscription_expiry(start_date, sessions_total, settings=None):
    """The date the subscription ends = the Nth session from the start date.
    Falls back to start + expiry_days if no training days are configured."""
    settings = settings or get_settings()
    sched = session_dates(start_date, int(sessions_total), settings)
    if sched:
        return sched[-1].isoformat()
    return (_d(start_date) + timedelta(days=int(settings.get("expiry_days", 35)))).isoformat()


def norm_bank(amount, method, bank):
    """bank_amount to store: None unless a CliQ payment names what reached the bank (0 <= bank <= amount)."""
    if method != "cliq" or bank in (None, ""):
        return None
    bank = float(bank)
    if not (0 <= bank <= float(amount)) or bank != bank:
        raise ValueError("bank_amount")
    return round(bank, 3)


def create_subscription(con, player_id, start_date, price=None, sessions_total=None,
                        method="cash", note="", amount=None, pay_date=None, package_id=None, bank_amount=None):
    """New subscription + payment in one flow. `price` is what the package costs,
    `amount` what was actually handed over now (less = balance owed; 0 = nothing
    paid yet, no payment row). Returns (sub_id, receipt_no or None)."""
    st = get_settings()
    price = float(price if price not in (None, "") else st["monthly_price"])
    sessions_total = int(sessions_total if sessions_total not in (None, "") else st["sessions_per_month"])
    amount = float(amount if amount not in (None, "") else price)
    bank = norm_bank(amount, method, bank_amount) if amount > 0 else None
    expiry = subscription_expiry(start_date, sessions_total, st)
    con.execute(
        "UPDATE subscriptions SET status='finished' WHERE player_id=? AND status='active'", (player_id,)
    )
    cur = con.execute(
        "INSERT INTO subscriptions (player_id,start_date,sessions_total,sessions_used,price,expiry_date,status,paused_days) "
        "VALUES (?,?,?,0,?,?,'active',0)",
        (player_id, start_date, sessions_total, price, expiry),
    )
    sub_id = cur.lastrowid
    pk = con.execute("SELECT id, name_en, name_ar FROM packages WHERE id=?", (int(package_id),)).fetchone() \
        if str(package_id or "").isascii() and str(package_id or "").isdecimal() and len(str(package_id)) < 9 else None
    if pk:        # which named package was sold (the price and sessions above stay what was typed)
        con.execute("UPDATE subscriptions SET package_id=?, package_name=? WHERE id=?",
                    (pk["id"], pk["name_en"] or pk["name_ar"], sub_id))
    receipt = None
    if amount > 0:
        receipt = next_receipt_no(con)
        con.execute(
            "INSERT INTO payments (player_id,subscription_id,amount,date,method,note,receipt_no,bank_amount) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (player_id, sub_id, amount, pay_date or today_str(), method, note, receipt, bank),
        )
    con.commit()
    refresh_unpaid(con, player_id, st)
    return sub_id, receipt


def add_payment(con, player_id, amount, pay_date=None, method="cash", note="", sub_id=None, bank_amount=None):
    """Record money received against a player's balance (attached to their
    latest subscription unless one is given). Returns the receipt number."""
    if sub_id is None:
        row = con.execute("SELECT id FROM subscriptions WHERE player_id=? ORDER BY start_date DESC, id DESC LIMIT 1",
                          (player_id,)).fetchone()
        sub_id = row["id"] if row else None
    bank = norm_bank(amount, method, bank_amount)
    receipt = next_receipt_no(con)
    con.execute(
        "INSERT INTO payments (player_id,subscription_id,amount,date,method,note,receipt_no,bank_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (player_id, sub_id, float(amount), pay_date or today_str(), method, note, receipt, bank))
    con.commit()
    return receipt


def player_balance(con, player_id):
    """What the player still owes: package prices minus money received (>0 = owes)."""
    sums = _cached(con, "balances", lambda c: (
        {r["player_id"]: r["s"] for r in c.execute(
            "SELECT player_id, COALESCE(SUM(price),0) s FROM subscriptions GROUP BY player_id").fetchall()},
        {r["player_id"]: r["s"] for r in c.execute(
            "SELECT player_id, COALESCE(SUM(amount),0) s FROM payments GROUP BY player_id").fetchall()}))
    if sums is not None:
        return round((sums[0].get(player_id) or 0) - (sums[1].get(player_id) or 0), 2)
    owed = con.execute("SELECT COALESCE(SUM(price),0) s FROM subscriptions WHERE player_id=?",
                       (player_id,)).fetchone()["s"]
    paid = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE player_id=?",
                       (player_id,)).fetchone()["s"]
    return round(owed - paid, 2)


def update_subscription(con, sub_id, start_date=None, sessions_total=None, sessions_used=None,
                        price=None, expiry_date=None, status=None):
    """Edit a subscription (fix a wrong one). Expiry is always derived from the
    calendar, so only start/total/price matter."""
    sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if not sub:
        return
    st = get_settings()
    start_date = start_date or sub["start_date"]
    sessions_total = int(sessions_total if sessions_total is not None else sub["sessions_total"])
    price = float(price if price is not None else sub["price"])
    expiry = expiry_date or subscription_expiry(start_date, sessions_total, st)
    con.execute(
        "UPDATE subscriptions SET start_date=?, sessions_total=?, price=?, expiry_date=? WHERE id=?",
        (start_date, sessions_total, price, expiry, sub_id))
    con.commit()
    get_active_subscription(con, sub["player_id"], st)
    refresh_unpaid(con, sub["player_id"], st)


def delete_subscription(con, sub_id, drop_payments=True):
    """Delete a subscription (e.g. added by mistake). Optionally remove its payments
    so revenue isn't inflated by the false entry."""
    sub = con.execute("SELECT player_id FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if ACADEMIES[_ACAD.get()]["model"] == "private":
        con.execute("DELETE FROM makeups WHERE sub_id=?", (sub_id,))
    if drop_payments:
        con.execute("DELETE FROM payments WHERE subscription_id=?", (sub_id,))
    else:
        con.execute("UPDATE payments SET subscription_id=NULL WHERE subscription_id=?", (sub_id,))
    con.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
    con.commit()
    if sub:
        refresh_unpaid(con, sub["player_id"])


def reset_finance(con, include_recurring=False):
    """Wipe all money records (test data / fresh start): payments, subscriptions,
    salary payouts and expenses. Players, groups, coaches and attendance stay.
    Recurring monthly costs (rent...) are kept unless include_recurring."""
    counts = {}
    for table in ("payments", "subscriptions", "salary_payouts"):
        counts[table] = con.execute(f"SELECT COUNT(*) n FROM {table}").fetchone()["n"]
    exp_where = "" if include_recurring else " WHERE COALESCE(recurring,0)=0"
    counts["expenses"] = con.execute("SELECT COUNT(*) n FROM expenses" + exp_where).fetchone()["n"]
    con.execute("DELETE FROM payments")
    con.execute("DELETE FROM makeups")
    con.execute("DELETE FROM subscriptions")
    con.execute("DELETE FROM salary_payouts")
    con.execute("DELETE FROM expenses" + exp_where)
    # no package covers any session any more: every 'present' mark is unpaid
    # (except free trials); frozen players get the exact per-player check
    con.execute("UPDATE attendance SET deducted=0, unpaid=CASE WHEN status='present' "
                "AND COALESCE(trial,0)=0 THEN 1 ELSE 0 END")
    con.commit()
    for r in con.execute("SELECT DISTINCT player_id FROM player_freezes").fetchall():
        refresh_unpaid(con, r["player_id"])
    con.commit()
    return counts


def delete_player(con, player_id):
    """Permanently remove a player and everything linked to them."""
    if ACADEMIES[_ACAD.get()]["model"] == "private":
        con.execute("DELETE FROM makeups WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM attendance WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM payments WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM subscriptions WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM player_freezes WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM players WHERE id=?", (player_id,))
    con.commit()


def mark_attendance(con, player_id, session_date, group_id, status, marked_by=""):
    """Set/update attendance. Sessions are consumed by the calendar, not by
    attendance; this only records the mark and flags trial / unpaid."""
    st = get_settings()
    existing = con.execute(
        "SELECT * FROM attendance WHERE player_id=? AND session_date=?", (player_id, session_date)
    ).fetchone()

    # give the free trial back if an existing trial mark is being cleared/changed
    if existing and ("trial" in existing.keys()) and existing["trial"]:
        con.execute("UPDATE players SET trial_used=0 WHERE id=?", (player_id,))

    if status is None or status == "none":
        if existing:
            con.execute("DELETE FROM attendance WHERE id=?", (existing["id"],))
        con.commit()
        _makeup_on_mark(con, player_id, session_date, "none")
        return {"status": "none", "unpaid": False, "trial": False}

    unpaid = 0
    trial = 0
    player = con.execute("SELECT status, trial_used FROM players WHERE id=?", (player_id,)).fetchone()
    frozen = (player and player["status"] == "frozen") or frozen_on(con, player_id, session_date)
    if status == "present" and not frozen and not covered_on(con, player_id, session_date, st):
        # free trial once for a brand-new player (no subscription ever),
        # otherwise the session is unpaid until a subscription covers it
        ever_subbed = con.execute(
            "SELECT 1 FROM subscriptions WHERE player_id=? LIMIT 1", (player_id,)).fetchone()
        if player and not player["trial_used"] and not ever_subbed:
            con.execute("UPDATE players SET trial_used=1 WHERE id=?", (player_id,))
            trial = 1
        else:
            unpaid = 1

    now = datetime.now().isoformat(timespec="seconds")
    if existing:
        con.execute(
            "UPDATE attendance SET status=?, group_id=?, marked_by=?, marked_at=?, deducted=0, unpaid=?, trial=? WHERE id=?",
            (status, group_id, marked_by, now, unpaid, trial, existing["id"]),
        )
    else:
        con.execute(
            "INSERT INTO attendance (player_id,session_date,group_id,status,marked_by,marked_at,deducted,unpaid,trial) "
            "VALUES (?,?,?,?,?,?,0,?,?)",
            (player_id, session_date, group_id, status, marked_by, now, unpaid, trial),
        )
    con.commit()
    _makeup_on_mark(con, player_id, session_date, status)
    return {"status": status, "unpaid": bool(unpaid), "trial": bool(trial)}


def freeze_player(con, player_id, on=None, until=None):
    """Freeze from date `on` (default today; may be backdated). With `until` (last frozen
    day) the freeze is a fixed period that may lie in the future, e.g. a trip; it starts
    and ends by itself (sync_freeze_status). The session calendar stops for the whole
    freeze, so no sessions are lost."""
    if until:
        start, last = _d(on or today_str()), _d(until)
        if last < start:
            start, last = last, start
        con.execute("INSERT INTO player_freezes (player_id, start_date, end_date) VALUES (?,?,?)",
                    (player_id, start.isoformat(), (last + timedelta(days=1)).isoformat()))
        con.commit()
        sync_freeze_status(con, force=True)
        refresh_unpaid(con, player_id)
        return
    on = min(_d(on or today_str()), date.today()).isoformat()
    if not con.execute("SELECT 1 FROM player_freezes WHERE player_id=? AND end_date IS NULL",
                       (player_id,)).fetchone():
        con.execute("INSERT INTO player_freezes (player_id, start_date) VALUES (?,?)", (player_id, on))
    con.execute("UPDATE players SET status='frozen', frozen_at=? WHERE id=?", (on, player_id))
    con.commit()
    refresh_unpaid(con, player_id)


class _PerAcademy(dict):
    """{"day": ...} that holds one value per academy, so one academy's sync never skips another's."""
    def __getitem__(self, k):
        return dict.get(self, (_ACAD.get(), k))

    def __setitem__(self, k, v):
        dict.__setitem__(self, (_ACAD.get(), k), v)


_FREEZE_SYNC = _PerAcademy()


def sync_freeze_status(con, force=False):
    """Status follows dated freezes: frozen while today is inside one, active after it ends.
    Runs once a day per process (two UPDATEs)."""
    today = today_str()
    if _FREEZE_SYNC["day"] == today and not force:
        return
    inside = ("EXISTS (SELECT 1 FROM player_freezes f WHERE f.player_id=players.id AND f.start_date<=? "
              "AND (f.end_date IS NULL OR f.end_date>?))")
    con.execute(f"UPDATE players SET status='active', frozen_at=NULL WHERE status='frozen' AND NOT {inside} "
                "AND EXISTS (SELECT 1 FROM player_freezes f WHERE f.player_id=players.id)", (today, today))
    con.execute(f"UPDATE players SET status='frozen', frozen_at=? WHERE status='active' AND {inside}",
                (today, today, today))
    con.commit()
    _FREEZE_SYNC["day"] = today


def unfreeze_player(con, player_id, on=None):
    """Back to active from date `on` (default today; may be backdated)."""
    on = min(_d(on or today_str()), date.today())
    row = con.execute("SELECT * FROM player_freezes WHERE player_id=? AND end_date IS NULL",
                      (player_id,)).fetchone()
    if not row:   # a dated freeze running today: end it early
        row = con.execute("SELECT * FROM player_freezes WHERE player_id=? AND start_date<=? AND end_date>?",
                          (player_id, on.isoformat(), on.isoformat())).fetchone()
    if row:
        if on <= _d(row["start_date"]):
            con.execute("DELETE FROM player_freezes WHERE id=?", (row["id"],))  # cancelled same day
        else:
            con.execute("UPDATE player_freezes SET end_date=? WHERE id=?", (on.isoformat(), row["id"]))
    con.execute("UPDATE players SET status='active', frozen_at=NULL WHERE id=?", (player_id,))
    con.commit()
    refresh_unpaid(con, player_id)


def suggest_group(con, birth_date, gender):
    """Suggest group id from age + gender."""
    if not birth_date:
        return None
    try:
        bd = date.fromisoformat(birth_date)
    except ValueError:
        return None
    age = (date.today() - bd).days // 365
    rows = con.execute("SELECT * FROM groups").fetchall()
    best = None
    for g in rows:
        if g["min_age"] <= age <= g["max_age"] and (g["gender"] == "mixed" or g["gender"] == gender):
            # prefer gender-specific match over mixed
            if best is None or (best["gender"] == "mixed" and g["gender"] != "mixed"):
                best = g
    return best["id"] if best else None


def attendance_rate(con, player_id):
    """Present / (present + absent) over a player's whole history. Excused is ignored.
    Returns {rate, present, absent, excused, total, streak}."""
    allatt = _cached(con, "attendance", lambda c: _group(c.execute(
        "SELECT player_id, status, session_date FROM attendance ORDER BY session_date DESC").fetchall()))
    rows = allatt.get(player_id, []) if allatt is not None else con.execute(
        "SELECT status, session_date FROM attendance WHERE player_id=? ORDER BY session_date DESC",
        (player_id,)).fetchall()
    present = sum(1 for r in rows if r["status"] == "present")
    absent = sum(1 for r in rows if r["status"] == "absent")
    excused = sum(1 for r in rows if r["status"] == "excused")
    counted = present + absent
    rate = round(present * 100 / counted) if counted else None
    # current streak: consecutive most-recent presents (excused doesn't break it)
    streak = 0
    for r in rows:
        if r["status"] == "present":
            streak += 1
        elif r["status"] == "excused":
            continue
        else:
            break
    return {"rate": rate, "present": present, "absent": absent, "excused": excused,
            "total": present + absent + excused, "streak": streak}


def month_attendance_rate(con, month=None):
    """Overall present/(present+absent) for a YYYY-MM month (default current)."""
    month = month or date.today().strftime("%Y-%m")
    row = con.execute(
        "SELECT SUM(status='present') p, SUM(status='absent') a FROM attendance "
        "WHERE session_date LIKE ?", (month + "%",)).fetchone()
    p, a = (row["p"] or 0), (row["a"] or 0)
    return round(p * 100 / (p + a)) if (p + a) else None


# ---------- coaches & finance ----------

def month_bounds(month):
    first = date(int(month[:4]), int(month[5:7]), 1)
    nxt = date(first.year + (first.month // 12), first.month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def month_sessions(month=None, settings=None, upto_today=True):
    """Training sessions in a month (by default only those already held)."""
    month = month or date.today().strftime("%Y-%m")
    first, last = month_bounds(month)
    if upto_today:
        last = min(last, date.today())
    return len(sessions_between(first, last, settings)) if last >= first else 0


def coach_month_sessions(con, coach_id, month=None):
    month = month or date.today().strftime("%Y-%m")
    counts = _cached(con, "coach_days", lambda c: {(r["coach_id"], r["m"]): r["n"] for r in c.execute(
        "SELECT coach_id, substr(session_date, 1, 7) m, COUNT(*) n FROM coach_attendance "
        "GROUP BY coach_id, substr(session_date, 1, 7)").fetchall()})
    if counts is not None:
        return counts.get((coach_id, month), 0)
    return con.execute(
        "SELECT COUNT(*) c FROM coach_attendance WHERE coach_id=? AND session_date LIKE ?",
        (coach_id, month + "%")).fetchone()["c"]


def coach_month_hours(con, coach_id, month=None):
    """Hours the coach confirmed in the coach portal this month."""
    month = month or date.today().strftime("%Y-%m")
    return round(con.execute("SELECT COALESCE(SUM(confirmed_hours),0) h FROM coach_days WHERE coach_id=? "
                             "AND day LIKE ? AND confirmed_at IS NOT NULL", (coach_id, month + "%")).fetchone()["h"], 2)


def coach_unconfirmed_hours(con, coach_id, month=None):
    """Hours the admin scheduled (up to today) that the coach has not confirmed yet."""
    month = month or date.today().strftime("%Y-%m")
    return round(con.execute("SELECT COALESCE(SUM(hours),0) h FROM coach_days WHERE coach_id=? AND day LIKE ? "
                             "AND day<=? AND confirmed_at IS NULL",
                             (coach_id, month + "%", date.today().isoformat())).fetchone()["h"], 2)


def coach_month_cost(con, coach, month=None):
    """What an active coach costs this month: monthly = fixed; session = sessions x rate.
    Nothing is charged for months before the coach joined."""
    month = month or date.today().strftime("%Y-%m")
    if not coach["active"]:
        return 0
    if coach["join_date"] and month < coach["join_date"][:7]:
        return 0
    if coach["salary_type"] == "session":
        return coach_month_sessions(con, coach["id"], month) * (coach["salary_amount"] or 0)
    if coach["salary_type"] == "hour":      # confirmed hours only: unconfirmed scheduled hours pay nothing
        return round(coach_month_hours(con, coach["id"], month) * (coach["salary_amount"] or 0), 3)
    return coach["salary_amount"] or 0


_HAS_RECURRING = set()


def _has_recurring(con):
    if _ACAD.get() in _HAS_RECURRING:      # the schema doesn't change while the app runs
        return True
    try:
        ok = "recurring" in _columns(con, "expenses")
    except Exception:
        return False
    if ok:
        _HAS_RECURRING.add(_ACAD.get())
    return ok


def month_expense_rows(con, month=None, settings=None, projected=False):
    """Effective expenses for a month, as dicts with an attributed `amount`:
    - one-off: dated in the month
    - monthly: every month from its start until it is stopped (end_date)
    - per session (court rent, water): unit price x sessions held in the month
      from its start date (projected=True counts the whole month's schedule).
    Each row also carries `unit`, `kind` and `sessions`."""
    month = month or date.today().strftime("%Y-%m")
    rows = _month_expense_rows(con, month, settings, projected)
    fee = cliq_fee(con, month, projected)
    if fee:      # one synthetic line, so net cash = gross payments - fee exactly once
        rows.append({"id": None, "date": month + "-01", "category": "cliq_fee", "amount": fee, "note": "",
                     "unit": fee, "kind": EXP_ONCE, "sessions": 0, "recurring": 0, "fee_row": True})
    return rows


def cliq_fee(con, month, projected=False):
    """JD kept by the bank on CliQ payments dated in `month` (amount - bank_amount; only dates up to today
    unless projected). Derived, never stored."""
    fees = _cached(con, "cliq_fees", lambda c: [(r["date"], r["amount"] - r["bank_amount"]) for r in c.execute(
        "SELECT date, amount, bank_amount FROM payments WHERE bank_amount IS NOT NULL AND bank_amount<amount"
    ).fetchall()])
    if fees is None:
        fees = [(r["date"], r["amount"] - r["bank_amount"]) for r in con.execute(
            "SELECT date, amount, bank_amount FROM payments WHERE bank_amount IS NOT NULL AND bank_amount<amount "
            "AND date LIKE ?", (month + "%",)).fetchall()]
    today = today_str()
    return round(sum(f for d, f in fees if d.startswith(month) and (projected or d <= today)), 3)


def _month_expense_rows(con, month, settings, projected):
    if not _has_recurring(con):
        return [dict(r, unit=r["amount"], kind=EXP_ONCE, sessions=0)
                for r in con.execute("SELECT * FROM expenses WHERE date LIKE ?", (month + "%",)).fetchall()]
    settings = settings or get_settings()
    first, last = month_bounds(month)
    out = []
    for r in con.execute("SELECT * FROM expenses ORDER BY date").fetchall():
        kind = int(r["recurring"] or 0)
        start = r["date"] or ""
        end = r["end_date"] if "end_date" in r.keys() else None
        row = dict(r, unit=r["amount"], kind=kind, sessions=0)
        if kind == EXP_ONCE:
            if start.startswith(month):
                out.append(row)
        elif kind == EXP_MONTHLY:
            if start[:7] <= month and (not end or end[:7] >= month):
                out.append(row)
        elif kind == EXP_PER_SESSION:
            if start[:7] > month or (end and end[:7] < month):
                continue
            lo = max(first, _d(start))
            hi = last if projected else min(last, date.today())
            if end:
                hi = min(hi, _d(end))
            n = len(sessions_between(lo, hi, settings)) if hi >= lo else 0
            row.update(amount=round((r["amount"] or 0) * n, 2), sessions=n)
            out.append(row)
    return out


def month_expense_total(con, month=None, settings=None, projected=False):
    return round(sum((r["amount"] or 0) for r in month_expense_rows(con, month, settings, projected)), 2)


def expenses_by_category(con, month=None, settings=None):
    """Where the money went this month: [{category, total, share}] biggest first."""
    agg = {}
    for r in month_expense_rows(con, month, settings):
        cat = r["category"] or "other"
        agg[cat] = agg.get(cat, 0) + (r["amount"] or 0)
    total = sum(agg.values())
    out = [{"category": c, "total": round(v, 2), "share": round(v * 100 / total) if total else 0}
           for c, v in agg.items() if v]
    return sorted(out, key=lambda x: x["total"], reverse=True)


def month_salaries(con, month):
    return sum(coach_month_cost(con, c, month) for c in con.execute("SELECT * FROM coaches WHERE active=1").fetchall())


def salary_paid(con, coach_id, month):
    return round(con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE coach_id=? AND month=?",
                             (coach_id, month)).fetchone()["s"], 2)


def salary_status(con, coach, month):
    """{due, paid, left, state} for one coach and month. state: paid / partial /
    due / none (nothing earned, e.g. a per-session coach who didn't work)."""
    due = round(coach_month_cost(con, coach, month), 2)
    paid = salary_paid(con, coach["id"], month)
    left = round(max(due - paid, 0), 2)
    state = "none" if due <= 0 and paid <= 0 else ("paid" if left <= 0 else ("partial" if paid > 0 else "due"))
    return {"due": due, "paid": paid, "left": left, "state": state}


def salaries_unpaid(con, upto_month=None, settings=None):
    """Salary still owed to coaches for every tracked month up to upto_month."""
    upto_month = upto_month or date.today().strftime("%Y-%m")
    settings = settings or get_settings()
    tracked = settings.get("salary_tracking_from") or upto_month
    total, rows = 0.0, []
    for c in con.execute("SELECT * FROM coaches WHERE active=1").fetchall():
        start = max((c["join_date"] or upto_month)[:7], tracked)
        for m in _months_from(min(start, upto_month), upto_month):
            st = salary_status(con, c, m)
            if st["left"] > 0:
                total += st["left"]
                rows.append({"coach_id": c["id"], "name": c["name"], "month": m, "left": st["left"]})
    return {"total": round(total, 2), "rows": rows}


def log_session_costs(con, on, quantities, settings=None, note=""):
    """Record one session's costs from presets: {preset_key: qty}. Each line is
    stored as an expense with qty x unit price. Returns the total logged."""
    settings = settings or get_settings()
    presets = {p["key"]: p for p in settings.get("cost_presets") or []}
    total = 0.0
    for key, qty in quantities.items():
        p = presets.get(key)
        try:
            qty = float(qty or 0)
        except (TypeError, ValueError):
            qty = 0
        if not p or qty <= 0:
            continue
        price = float(p.get("price") or 0)
        amount = round(qty * price, 2)
        con.execute("INSERT INTO expenses (date, category, amount, note, recurring, qty, unit_price) "
                    "VALUES (?,?,?,?,0,?,?)",
                    (on, p.get("category") or "other", amount,
                     (note or p.get("name_en") or key).strip(), qty, price))
        total += amount
    con.commit()
    return round(total, 2)


def session_costs_on(con, on):
    """Expense lines logged for a session date (court, water...)."""
    return con.execute("SELECT * FROM expenses WHERE date=? AND COALESCE(recurring,0)=0 "
                       "AND category IN ('court_rent','water') ORDER BY id", (on,)).fetchall()


def _session_values(con, settings):
    """Every subscription's session dates with the value of one session
    (price / sessions). This is how money is *earned*, as opposed to received."""
    out = []
    for s in con.execute("SELECT * FROM subscriptions").fetchall():
        total = int(s["sessions_total"] or 0)
        if total <= 0:
            continue
        dates = sub_progress(con, s, settings)["dates"]
        out.append(((s["price"] or 0) / total, dates))
    return out


def earned_between(con, d1, d2, settings=None, _values=None):
    """Revenue earned by sessions that took place in [d1, d2] (not after today)."""
    settings = settings or get_settings()
    values = _values if _values is not None else _session_values(con, settings)
    d1, d2 = _d(d1), min(_d(d2), date.today())
    return round(sum(v * sum(1 for x in dates if d1 <= x <= d2) for v, dates in values), 2)


def unpaid_sessions(con):
    """Present marks not covered by any subscription (excludes trials and frozen)."""
    return con.execute("SELECT COUNT(*) c FROM attendance a JOIN players p ON p.id=a.player_id "
                       "WHERE a.unpaid=1 AND p.status NOT IN ('left','callback')").fetchone()["c"]


def money_owed(con, settings=None):
    """Money owed to the academy: outstanding package balances + unpaid sessions
    valued at the standard per-session price. Returns dict with per-player rows."""
    settings = settings or get_settings()
    per_session = float(settings.get("monthly_price") or 0) / max(1, int(settings.get("sessions_per_month") or 12))
    rows = []
    unpaid_by = {r["player_id"]: r["c"] for r in con.execute(
        "SELECT player_id, COUNT(*) c FROM attendance WHERE unpaid=1 GROUP BY player_id").fetchall()}
    for p in con.execute("SELECT id, full_name, guardian_phone, parent2_phone, phone FROM players WHERE status NOT IN ('left','callback')").fetchall():
        bal = player_balance(con, p["id"])
        unpaid = unpaid_by.get(p["id"], 0)
        if bal > 0 or unpaid:
            rows.append({"id": p["id"], "name": p["full_name"], "phone": p["guardian_phone"] or p["parent2_phone"] or p["phone"],
                         "balance": max(bal, 0), "unpaid": unpaid,
                         "total": round(max(bal, 0) + unpaid * per_session, 2)})
    rows.sort(key=lambda r: r["total"], reverse=True)
    return {"rows": rows, "balances": round(sum(r["balance"] for r in rows), 2),
            "unpaid_value": round(sum(r["unpaid"] for r in rows) * per_session, 2),
            "total": round(sum(r["total"] for r in rows), 2), "per_session": round(per_session, 2)}


def finance(con, month=None, settings=None, _values=None):
    """Money picture for a month.
    revenue  = cash actually received (payments dated in the month)
    earned   = value of sessions delivered in the month (smooths lumpy payments)
    expenses = coach salaries + other expenses (per-session ones as held so far)
    profit   = revenue - expenses (cash view); earned_profit = earned - expenses."""
    month = month or date.today().strftime("%Y-%m")
    settings = settings or get_settings()
    first, last = month_bounds(month)
    revenue = con.execute(
        "SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?", (month + "%",)).fetchone()["s"]
    sponsor = event_income(con, month + "%", today_str())
    revenue += sponsor
    salaries = month_salaries(con, month)
    other = month_expense_total(con, month, settings)
    expenses = round(salaries + other, 2)
    profit = round(revenue - expenses, 2)
    earned = earned_between(con, first, last, settings, _values)
    margin = round(profit * 100 / revenue) if revenue else None
    return {"revenue": round(revenue, 2), "sponsor": sponsor, "earned": earned, "salaries": round(salaries, 2), "other": other,
            "expenses": expenses, "profit": profit, "earned_profit": round(earned - expenses, 2),
            "margin": margin}


def event_income(con, date_like, upto):
    """Sponsorship / event money with a date matching date_like, up to `upto`."""
    return round(con.execute("SELECT COALESCE(SUM(amount),0) s FROM events WHERE amount>0 AND date LIKE ? AND date<=?",
                             (date_like, upto)).fetchone()["s"], 2)


def _months_from(first_month, last_month):
    out, d = [], date.fromisoformat(first_month + "-01")
    end = date.fromisoformat(last_month + "-01")
    while d <= end:
        out.append(d.strftime("%Y-%m"))
        d = (d + timedelta(days=32)).replace(day=1)
    return out


def cash_balance(con, settings=None):
    """Cash the academy should be holding right now: opening balance + every
    payment received - every expense to date - salaries actually paid out."""
    settings = settings or get_settings()
    this_month = date.today().strftime("%Y-%m")
    starts = []
    for sql in ("SELECT MIN(date) m FROM payments", "SELECT MIN(date) m FROM expenses",
                "SELECT MIN(join_date) m FROM coaches WHERE active=1"):
        v = con.execute(sql).fetchone()["m"]
        if v:
            starts.append(v[:7])
    paid_in = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date<=?",
                          (today_str(),)).fetchone()["s"] + event_income(con, "%", today_str())
    # salaries count when actually handed over, so the balance is real cash
    paid_out = con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE date<=?",
                           (today_str(),)).fetchone()["s"]
    tracked = settings.get("salary_tracking_from") or this_month
    out = 0.0
    for m in _months_from(min(starts), this_month) if starts else []:
        out += month_expense_total(con, m, settings)
        if m < tracked:
            out += month_salaries(con, m)   # settled before payouts were tracked
    return round(float(settings.get("opening_balance") or 0) + paid_in - paid_out - out, 2)


def month_projection(con, settings=None):
    """Where this month should land: cash received so far + renewals falling due
    before month end, minus the full month's costs (per-session costs for every
    scheduled session). Lets you see a slow week coming."""
    settings = settings or get_settings()
    today = date.today()
    month = today.strftime("%Y-%m")
    first, last = month_bounds(month)
    received = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?",
                           (month + "%",)).fetchone()["s"] + event_income(con, month + "%", today_str())
    due = []
    for p in con.execute("SELECT id, full_name FROM players WHERE status='active'").fetchall():
        sub = get_active_subscription(con, p["id"], settings)
        if sub and today <= _d(sub["expiry_date"]) <= last:
            due.append({"id": p["id"], "name": p["full_name"], "date": sub["expiry_date"], "amount": sub["price"],
                        "used": sub["sessions_used"], "total": sub["sessions_total"]})
    # sponsorships / paid events still ahead this month
    for e in con.execute("SELECT id, title, date, amount FROM events WHERE amount>0 AND date LIKE ? AND date>?",
                         (month + "%", today_str())).fetchall():
        due.append({"id": None, "name": e["title"], "date": e["date"], "amount": e["amount"], "used": 0, "total": 0})
    expected_in = round(sum(d["amount"] or 0 for d in due), 2)
    costs = round(month_salaries(con, month) + month_expense_total(con, month, settings, projected=True), 2)
    due.sort(key=lambda d: d["date"])
    return {"received": round(received, 2), "expected_in": expected_in, "costs": costs,
            "landing": round(received + expected_in - costs, 2), "due": due}


def weekly_cash(con, weeks=8, settings=None):
    """Last N weeks (Sat-Fri, Jordan work week): cash received vs revenue earned
    by sessions held. Cash jumps around; earned stays steady."""
    settings = settings or get_settings()
    values = _session_values(con, settings)
    today = date.today()
    start = today - timedelta(days=(today.weekday() - 5) % 7)   # last Saturday
    out = []
    for i in range(weeks - 1, -1, -1):
        w0 = start - timedelta(days=7 * i)
        w1 = w0 + timedelta(days=6)
        cash = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date BETWEEN ? AND ?",
                           (w0.isoformat(), w1.isoformat())).fetchone()["s"]
        out.append({"d": w0.strftime("%d/%m"), "cash": round(cash, 2),
                    "earned": earned_between(con, w0, w1, settings, values)})
    return out


def norm_name(name):
    """Name as compared for duplicates: case and extra spaces do not matter."""
    return " ".join((name or "").split()).casefold()


def team_id(con, name):
    """The id of the team a name means (team_names merge map, case-insensitive); created when new. None = no team."""
    from team_names import canon
    name = canon(name)
    if not name:
        return None
    row = con.execute("SELECT id FROM teams WHERE LOWER(name)=?", (name.lower(),)).fetchone()
    return row["id"] if row else con.execute("INSERT INTO teams (name) VALUES (?)", (name,)).lastrowid


def find_duplicate_player(con, full_name, exclude_id=None):
    """The existing player (not left / callback) with this same name, or None. One person, one record."""
    key = norm_name(full_name)
    if not key:
        return None
    for r in con.execute("SELECT id, full_name, status FROM players WHERE status NOT IN ('left','callback')").fetchall():
        if r["id"] != exclude_id and norm_name(r["full_name"]) == key:
            return r
    return None


def add_pending_player(con, full_name, group_id, guardian_phone="", gender="M",
                       birth_date="", added_by="coach", parts=None):
    """Quick add from the court: minimal fields, status=pending for admin review.
    parts = (first, middle, last) when the form collected them separately."""
    if parts:
        first, middle, last = parts
        full_name = compose_name(first, middle, last)
    else:
        words = full_name.split()
        first, middle, last = (words[0] if words else ""), "", (" ".join(words[1:]) if len(words) > 1 else "")
    cur = con.execute(
        "INSERT INTO players (full_name,first_name,middle_name,last_name,birth_date,gender,phone,guardian_name,"
        "guardian_phone,group_id,join_date,notes,status,trial_used,added_by) "
        "VALUES (?,?,?,?,?,?,?,'',?,?,?,'','pending',0,?)",
        (full_name.strip(), first, middle, last, birth_date, gender, "", guardian_phone.strip(),
         group_id, today_str(), added_by),
    )
    con.commit()
    return cur.lastrowid


# ---------- Wolves: names, coach logins, check-in, cancel, reports ----------

def compose_name(first, middle, last):
    return " ".join(p.strip() for p in (first, middle, last) if p and p.strip())


def new_coach_code(con):
    """A 6-digit code nobody else uses (and that isn't the admin PIN)."""
    import secrets
    admin = str(get_settings().get("admin_pin"))
    while True:
        code = f"{secrets.randbelow(900000) + 100000}"
        if code != admin and not con.execute("SELECT 1 FROM coaches WHERE code=?", (code,)).fetchone():
            return code


def coach_by_code(con, code):
    code = (code or "").strip()
    if not code:
        return None
    return con.execute("SELECT * FROM coaches WHERE code=? AND active=1", (code,)).fetchone()


def record_coach_login(con, coach_id, ip=""):
    now = datetime.now().isoformat(timespec="seconds")
    con.execute("INSERT INTO coach_logins (coach_id, at, ip) VALUES (?,?,?)", (coach_id, now, ip or ""))
    con.execute("UPDATE coaches SET last_login=? WHERE id=?", (now, coach_id))
    con.commit()


def coach_check_in(con, coach_id, on=None, method=""):
    """Mark the coach as worked on a date (idempotent). Returns True if new."""
    on = on or today_str()
    t = datetime.now().strftime("%H:%M") if on == today_str() else None
    cur = con.execute("INSERT OR IGNORE INTO coach_attendance (coach_id, session_date, check_in, method) "
                      "VALUES (?,?,?,?)", (coach_id, on, t, method))
    con.commit()
    return cur.rowcount > 0


QR_TOKEN_MINUTES = 5   # the court QR rotates every minute; a photo of it dies within 5


def new_checkin_token(con, coach_id=None):
    """Court QR token (coach_id None, short-lived) or a coach's WhatsApp link
    (valid until midnight, single use)."""
    import secrets
    now = datetime.now()
    if coach_id is None:
        exp = now + timedelta(minutes=QR_TOKEN_MINUTES)
    else:
        exp = datetime.combine(now.date(), datetime.max.time())
    tok = secrets.token_urlsafe(16)
    con.execute("DELETE FROM checkin_tokens WHERE expires < ?", (now.isoformat(timespec="seconds"),))
    con.execute("INSERT INTO checkin_tokens (token, coach_id, expires) VALUES (?,?,?)",
                (tok, coach_id, exp.isoformat(timespec="seconds")))
    con.commit()
    return tok


def checkin_token(con, token):
    """The token row if it can still be used, else None."""
    row = con.execute("SELECT * FROM checkin_tokens WHERE token=?", ((token or "")[:64],)).fetchone()
    if not row or row["used_at"] or row["expires"] < datetime.now().isoformat(timespec="seconds"):
        return None
    return row


def cancel_session(con, on, note="", settings=None, group_id=None):
    """Cancel a session: the whole day for every group (group_id None), or only one
    group's session. Packages of the players affected move forward one session and
    attendance already marked for it is removed. Returns the number of marks deleted."""
    settings = settings or get_settings()
    note = (note or "").strip()[:60]
    days = [c for c in (settings.get("closed_days") or []) if isinstance(c, dict)]
    if group_id:
        group_id = int(group_id)
        days = [c for c in days if not (c.get("date") == on and c.get("group_id") == group_id)]
        days.append({"date": on, "note": note, "group_id": group_id})
        where, args = "session_date=? AND group_id=?", (on, group_id)
    else:
        days = [c for c in days if c.get("date") != on]      # the whole day replaces any group cancels
        days.append({"date": on, "note": note})
        where, args = "session_date=?", (on,)
    settings["closed_days"] = days
    save_settings(settings)
    rows = con.execute(f"SELECT id, player_id, COALESCE(trial,0) trial FROM attendance WHERE {where}",
                       args).fetchall()
    for r in rows:
        if r["trial"]:
            con.execute("UPDATE players SET trial_used=0 WHERE id=?", (r["player_id"],))
    con.execute(f"DELETE FROM attendance WHERE {where}", args)
    con.commit()
    settings = get_settings()
    for p in {r["player_id"] for r in rows}:
        refresh_unpaid(con, p, settings)
    return len(rows)


def trials_report(con):
    """Every free trial session with its outcome.
    joined = took a package after the trial; left = marked as left; waiting = neither yet."""
    rows = con.execute(
        "SELECT a.session_date, a.marked_by, p.id pid, p.full_name, p.status, p.guardian_phone, p.school, "
        "COALESCE(g.name_en, g.name_ar) group_en, COALESCE(g.name_ar, g.name_en) group_ar "
        "FROM attendance a JOIN players p ON p.id=a.player_id LEFT JOIN groups g ON g.id=a.group_id "
        "WHERE a.trial=1 ORDER BY a.session_date DESC").fetchall()
    out = []
    for r in rows:
        sub = con.execute("SELECT MIN(start_date) s FROM subscriptions WHERE player_id=?", (r["pid"],)).fetchone()["s"]
        outcome = "joined" if sub else ("left" if r["status"] == "left" else "waiting")
        out.append({**dict(r), "joined_on": sub, "outcome": outcome,
                    "days_since": (date.today() - _d(r["session_date"])).days})
    total = len(out)
    joined = sum(1 for x in out if x["outcome"] == "joined")
    return {"rows": out, "total": total, "joined": joined,
            "waiting": sum(1 for x in out if x["outcome"] == "waiting"),
            "left": sum(1 for x in out if x["outcome"] == "left"),
            "rate": round(joined * 100 / total) if total else None}


def week_start(d=None):
    """Saturday that starts the (Jordanian) work week containing d."""
    d = _d(d or today_str())
    return d - timedelta(days=(d.weekday() - 5) % 7)


def weekly_report(con, start=None, settings=None):
    """One week (Sat-Fri) of the academy at a glance."""
    settings = settings or get_settings()
    w0 = week_start(start)
    w1 = w0 + timedelta(days=6)
    a, b = w0.isoformat(), w1.isoformat()
    held = [x.isoformat() for x in sessions_between(w0, min(w1, date.today()), settings)] if w0 <= date.today() else []
    cancelled = sorted({c["date"] for c in (settings.get("closed_days") or [])
                       if isinstance(c, dict) and a <= c.get("date", "") <= b})
    att = con.execute("SELECT SUM(status='present') p, SUM(status='absent') ab, SUM(status='excused') ex, "
                      "SUM(unpaid) u, SUM(COALESCE(trial,0)) tr FROM attendance WHERE session_date BETWEEN ? AND ?",
                      (a, b)).fetchone()
    p, ab = att["p"] or 0, att["ab"] or 0
    groups = []
    for g in con.execute("SELECT * FROM groups ORDER BY id").fetchall():
        r = con.execute("SELECT SUM(status='present') p, SUM(status='absent') ab FROM attendance "
                        "WHERE group_id=? AND session_date BETWEEN ? AND ?", (g["id"], a, b)).fetchone()
        gp, gab = r["p"] or 0, r["ab"] or 0
        if gp or gab:
            groups.append({"name_en": g["name_en"], "name_ar": g["name_ar"], "present": gp, "absent": gab,
                           "rate": round(gp * 100 / (gp + gab)) if (gp + gab) else None})
    pay = con.execute("SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM payments WHERE date BETWEEN ? AND ?",
                      (a, b)).fetchone()
    ev_in = round(con.execute("SELECT COALESCE(SUM(amount),0) s FROM events WHERE amount>0 AND date BETWEEN ? AND ?",
                              (a, min(b, today_str()))).fetchone()["s"], 2)
    spent = con.execute("SELECT COALESCE(SUM(amount),0) s FROM expenses WHERE COALESCE(recurring,0)=0 "
                        "AND date BETWEEN ? AND ?", (a, b)).fetchone()["s"]
    salaries = con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE date BETWEEN ? AND ?",
                           (a, b)).fetchone()["s"]
    coaches = [{"name": c["name"], "days": c["n"]} for c in con.execute(
        "SELECT c.name, COUNT(ca.id) n FROM coaches c LEFT JOIN coach_attendance ca ON ca.coach_id=c.id "
        "AND ca.session_date BETWEEN ? AND ? WHERE c.active=1 GROUP BY c.id ORDER BY c.name", (a, b)).fetchall()]
    new_players = con.execute("SELECT COUNT(*) c FROM players WHERE join_date BETWEEN ? AND ? AND status!='pending'",
                              (a, b)).fetchone()["c"]
    money_in = round(pay["s"] + ev_in, 2)
    money_out = round(spent + salaries, 2)
    rep = {"start": a, "end": b, "held": held, "cancelled": cancelled,
           "present": p, "absent": ab, "excused": att["ex"] or 0, "unpaid": att["u"] or 0, "trials": att["tr"] or 0,
           "rate": round(p * 100 / (p + ab)) if (p + ab) else None, "groups": groups,
           "payments": pay["n"], "paid_in": round(pay["s"], 2), "events_in": ev_in, "money_in": money_in,
           "spent": round(spent, 2), "salaries": round(salaries, 2), "money_out": money_out,
           "net": round(money_in - money_out, 2), "coaches": coaches, "new_players": new_players}
    rep["text"] = "\n".join([
        f"Wolves Sports Academy - تقرير الأسبوع {w0.strftime('%d/%m')} - {w1.strftime('%d/%m')}",
        f"حصص: {len(held)}" + (f" (ملغية: {len(cancelled)})" if cancelled else ""),
        f"حضور: {p} · غياب: {ab}" + (f" · نسبة الحضور {rep['rate']}%" if rep["rate"] is not None else ""),
        f"لاعبين جدد: {new_players} · حصص تجريبية: {rep['trials']}",
        f"دخل: {money_in:g} دينار · مصاريف: {money_out:g} دينار · الصافي: {rep['net']:g} دينار",
    ])
    return rep


def month_report(con, month=None, settings=None, active_count=None):
    """Month-end close: money in/out, every coach's days and salary still to hand
    over, attendance, players, and who still owes money."""
    settings = settings or get_settings()
    month = month or date.today().strftime("%Y-%m")
    first, last = month_bounds(month)
    a, b = first.isoformat(), last.isoformat()
    fin = finance(con, month, settings)
    pays = con.execute("SELECT COUNT(*) n FROM payments WHERE date BETWEEN ? AND ?", (a, b)).fetchone()["n"]
    paid_out = round(con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE month=?",
                                 (month,)).fetchone()["s"], 2)
    coaches = []
    for c in con.execute("SELECT * FROM coaches WHERE active=1 ORDER BY name").fetchall():
        via = {r["m"] or "admin": r["n"] for r in con.execute(
            "SELECT method m, COUNT(*) n FROM coach_attendance WHERE coach_id=? AND session_date BETWEEN ? AND ? "
            "GROUP BY method", (c["id"], a, b)).fetchall()}
        coaches.append({"id": c["id"], "name": c["name"], "salary_type": c["salary_type"],
                        "rate": c["salary_amount"], "days": sum(via.values()), "via": via,
                        "salary": salary_status(con, c, month)})
    att = con.execute("SELECT SUM(status='present') p, SUM(status='absent') ab, SUM(COALESCE(trial,0)) tr "
                      "FROM attendance WHERE session_date BETWEEN ? AND ?", (a, b)).fetchone()
    p, ab = att["p"] or 0, att["ab"] or 0
    groups = []
    for g in con.execute("SELECT * FROM groups ORDER BY id").fetchall():
        r = con.execute("SELECT SUM(status='present') p, SUM(status='absent') ab FROM attendance "
                        "WHERE group_id=? AND session_date BETWEEN ? AND ?", (g["id"], a, b)).fetchone()
        gp, gab = r["p"] or 0, r["ab"] or 0
        if gp or gab:
            groups.append({"name_en": g["name_en"], "name_ar": g["name_ar"], "present": gp, "absent": gab,
                           "rate": round(gp * 100 / (gp + gab)) if (gp + gab) else None})
    cancelled = sorted({c["date"] for c in (settings.get("closed_days") or [])
                       if isinstance(c, dict) and a <= c.get("date", "") <= b})
    owed = money_owed(con, settings)
    salary_left = round(sum(c["salary"]["left"] for c in coaches), 2)
    rep = {"month": month, "start": a, "end": b, "fin": fin, "payments": pays, "salary_paid": paid_out,
           "salary_left": salary_left, "coaches": coaches,
           "categories": expenses_by_category(con, month, settings),
           "sessions": month_sessions(month, settings), "cancelled": cancelled,
           "present": p, "absent": ab, "trials": att["tr"] or 0,
           "rate": round(p * 100 / (p + ab)) if (p + ab) else None, "groups": groups,
           "active_players": active_count,
           "new_players": con.execute("SELECT COUNT(*) c FROM players WHERE join_date BETWEEN ? AND ? "
                                      "AND status!='pending'", (a, b)).fetchone()["c"],
           "owed": owed}
    # the close checklist: what still needs doing before the month is done
    rep["todo"] = {"salaries": salary_left <= 0, "owed": owed["total"] <= 0}
    rep["text"] = "\n".join([
        f"Wolves Sports Academy - تقرير شهر {first.strftime('%m/%Y')}",
        f"حصص: {rep['sessions']}" + (f" (ملغية: {len(cancelled)})" if cancelled else ""),
        f"حضور: {p} · غياب: {ab}" + (f" · نسبة الحضور {rep['rate']}%" if rep["rate"] is not None else ""),
        f"لاعبين فعالين: {rep['active_players']} · جدد: {rep['new_players']} · تجريبي: {rep['trials']}",
        f"دخل: {fin['revenue']:g} دينار · مصاريف: {fin['expenses']:g} دينار · الصافي: {fin['profit']:g} دينار",
        f"رواتب المدربين: {fin['salaries']:g} دينار (انصرف {paid_out:g}، باقي {salary_left:g})",
        f"ذمم على اللاعبين: {owed['total']:g} دينار",
    ])
    return rep


# ---------- backups ----------

def backup_db(force=False):
    """Copy academy.db to backups/academy-YYYY-MM-DD.db; keep last 30.
    On Supabase the database is backed up by Supabase itself."""
    if is_postgres() or not os.path.exists(sqlite_path()):
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stem = "academy" if _ACAD.get() == "amman" else _ACAD.get()
    target = os.path.join(BACKUP_DIR, f"{stem}-{today_str()}.db")
    if force or not os.path.exists(target):
        shutil.copy2(sqlite_path(), target)
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith(stem + "-") and f.endswith(".db"))
    for old in files[:-30]:
        os.remove(os.path.join(BACKUP_DIR, old))
    return target
