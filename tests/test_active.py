# -*- coding: utf-8 -*-
"""Active = current subscription or frozen: Players filter, its count and the dashboard agree."""
import os
import re
import sys
import tempfile
from datetime import date, timedelta

os.environ.pop("DATABASE_URL", None)
os.environ.pop("POSTGRES_URL", None)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
import database as db  # noqa: E402

TMP = tempfile.mkdtemp()
db.DB_PATH = os.path.join(TMP, "t.db")
db.BACKUP_DIR = os.path.join(TMP, "b")
import app as appmod  # noqa: E402
from i18n import translate  # noqa: E402


def iso(n):
    return (date.today() + timedelta(days=n)).isoformat()


con = db.get_db()
ids = {}
for name, status in (("Cur Kid", "active"), ("Gone Kid", "active"), ("Never Kid", "active"),
                     ("Frozen Kid", "frozen"), ("Left Paid", "active")):
    ids[name] = con.execute("INSERT INTO players (full_name, join_date, status, trial_used) VALUES (?,?,?,1)",
                            (name, iso(-500), status)).lastrowid
con.commit()
db.create_subscription(con, ids["Cur Kid"], iso(0), price=40, sessions_total=12, amount=40)
db.create_subscription(con, ids["Gone Kid"], iso(-400), price=40, sessions_total=12, amount=40)
db.create_subscription(con, ids["Left Paid"], iso(0), price=40, sessions_total=12, amount=40)
con.execute("UPDATE players SET status='left' WHERE id=?", (ids["Left Paid"],))
con.commit()
pin = db.get_settings()["admin_pin"]
con.close()

c = appmod.app.test_client()
remote = {"REMOTE_ADDR": "10.1.1.5"}
assert c.post("/login", data={"pin": str(pin)}, environ_base=remote).status_code == 302
c.set_cookie("lang", "en")
page = c.get("/players?status=active", environ_base=remote).get_data(as_text=True)
for name in ("Cur Kid", "Frozen Kid"):
    assert name in page, name + " should be Active"
for name in ("Gone Kid", "Never Kid", "Left Paid"):
    assert name not in page, name + " should not be Active"
assert translate("en", "no_active_sub") not in page
assert int(re.search(r'value="active"[^>]*>[^<(]*\((\d+)\)', page).group(1)) == 2
dash = c.get("/dashboard", environ_base=remote).get_data(as_text=True)
assert int(re.search(r'href="/players\?status=active"[^>]*><div[^>]*>(\d+)<', dash).group(1)) == 2
everyone = c.get("/players", environ_base=remote).get_data(as_text=True)
assert all(n in everyone for n in ids)
print("GATE_ACTIVE_OK")
