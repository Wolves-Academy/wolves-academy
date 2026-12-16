# -*- coding: utf-8 -*-
"""Shared test harness for feature tests (tests/test_f_*.py). Each gate runs in its own process on a fresh
temp database for BOTH academies.

    from harness import *
    def gate_x(): ...; return "GATE_X_OK"
    main({"x": gate_x})        # python tests/test_f_x.py x|all
"""
import os
import subprocess
import sys
import tempfile
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# never let a test run against a real database: DROP SCHEMA below would wipe it
_u = os.environ.get("DATABASE_URL", "")
if _u and not any(h in _u for h in ("127.0.0.1", "localhost", "[::1]")) and not os.environ.get("WSA_TEST_DB_OK"):
    sys.exit("REFUSED: DATABASE_URL is not local. Unset it, or set WSA_TEST_DB_OK=1 for a throwaway database.")
if not os.environ.get("WSA_TEST_DB_OK"):
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("POSTGRES_URL", None)
sys.path.insert(0, ROOT)
os.chdir(ROOT)
import database as db  # noqa: E402

TMP = tempfile.mkdtemp()
db.DB_PATH = os.path.join(TMP, "t.db")
db.BACKUP_DIR = os.path.join(TMP, "b")
import app as appmod  # noqa: E402

appmod.EXPORTS_DIR = os.path.join(TMP, "x")
T = date.today()
ALL7 = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
REMOTE = {"REMOTE_ADDR": "10.1.1.5"}
FAILS = []


def iso(n):
    return (T + timedelta(days=n)).isoformat()


def check(cond, msg):
    if not cond:
        FAILS.append(msg)
        print("  FAIL:", msg)


def set_days(days):
    st = db.get_settings()
    st.update(training_days=days, schedule_history=[], closed_days=[])
    db.save_settings(st)


def new_player(con, name, status="active", gid=1, **kw):
    cols = {"full_name": name, "group_id": gid, "join_date": iso(-60), "status": status, "trial_used": 1, **kw}
    cur = con.execute(f"INSERT INTO players ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      tuple(cols.values()))
    con.commit()
    return cur.lastrowid


def login(academy, pin=None, role="admin"):
    """A logged-in test client for an academy (admin by default). Remote address, so no localhost shortcut."""
    c = appmod.app.test_client()
    if pin is None:
        with db.use_academy(academy):
            pin = db.get_settings()["admin_pin"]
    r = c.post("/login", data={"academy": academy, "pin": str(pin)}, environ_base=REMOTE)
    assert r.status_code == 302, f"login {academy} failed {r.status_code}"
    return c


def get(c, url, **kw):
    return c.get(url, environ_base=REMOTE, **kw)


def post(c, url, data=None, **kw):
    return c.post(url, data=data, environ_base=REMOTE, **kw)


def main(gates):
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which == "all":
        bad = 0
        for n in gates:
            out = subprocess.run([sys.executable, "-u", sys.argv[0], n], capture_output=True, text=True)
            print(out.stdout.strip().splitlines()[-1] if out.stdout.strip() else out.stderr[-600:])
            bad += out.returncode != 0
        sys.exit(1 if bad else 0)
    print(f"== {which}")
    tok = gates[which]()
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        sys.exit(1)
    print(tok)
