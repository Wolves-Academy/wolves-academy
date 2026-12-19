# -*- coding: utf-8 -*-
"""Finance reports, the active-player rule, and the preview guard."""
import io
import os
import subprocess

from harness import *

MONTH = T.strftime("%Y-%m")


def _seed(academy):
    with db.use_academy(academy):
        set_days(ALL7)
        con = db.get_db()
        a = new_player(con, "Act Kid", gid=None)
        f = new_player(con, "Frozen Old", status="frozen", gid=None)     # frozen, package long over
        new_player(con, "Never Kid", gid=None)
        old = new_player(con, "Old Kid", gid=None)
        db.create_subscription(con, a, iso(0), price=40, sessions_total=12, amount=40, method="cliq", bank_amount=39.85)
        db.create_subscription(con, old, iso(-400), price=30, sessions_total=12, amount=30, pay_date=iso(-400))
        db.create_subscription(con, f, iso(-200), price=5, sessions_total=1, amount=5, pay_date=iso(0))
        con.execute("INSERT INTO events (title,kind,date,amount) VALUES ('Cup','tournament',?,100)", (iso(0),))
        con.execute("INSERT INTO events (title,kind,date,amount) VALUES ('Later','tournament',?,999)", (iso(40),))
        con.execute("INSERT INTO expenses (date,category,amount,note) VALUES (?,'other',7,'x')", (iso(0),))
        con.commit()
        con.close()


def gate_money():
    _seed("amman")
    with db.use_academy("amman"):
        con = db.get_db()
        import feat_reports
        d = feat_reports.build(con, MONTH)
        fin = db.finance(con, MONTH)
        balance = db.cash_balance(con)
        con.close()
    m = d["month_sources"]
    check(m["packages"] == 40 and m["sessions"] == 5 and m["tournaments"] == 100, f"sources {m}")
    check(m["in"] == fin["revenue"] == 145, f"matches finance revenue {m['in']} {fin['revenue']}")
    check(m["cliq"] == 40 and m["cash"] == 5, "split by method")
    check(abs(m["out"] - 7.15) < 0.001, f"out = expense + CliQ fee, got {m['out']}")
    check(abs(sum(r["out"] for r in d["daily"]) + d["untied"] - m["out"]) < 0.001, "daily adds up to the month")
    check(abs(sum(r["in"] for r in d["daily"]) - m["in"]) < 0.001, "daily money in adds up")
    net = sum(r["net"] for r in d["yearly"])
    check(abs(net - balance) < 0.01, f"all years net {net} = cash box {balance}")
    am = login("amman")
    body = get(am, "/reports").get_data(as_text=True)
    check("Finance reports" in body and "145" in body, "page renders the totals")
    from openpyxl import load_workbook
    r = get(am, "/reports/export")
    check(r.status_code == 200 and len(load_workbook(io.BytesIO(r.data)).sheetnames) == 5, "excel has five sheets")
    am.set_cookie("lang", "ar")
    check(get(am, "/reports?month=garbage").status_code == 200, "arabic + bad month")
    check(get(am, "/reports/export").status_code == 200, "arabic excel")
    wo = login("wolves")
    with db.use_academy("wolves"):
        con = db.get_db()
        other = feat_reports.build(con, MONTH)
        con.close()
    check(other["month_sources"]["in"] == 0 and get(wo, "/reports").status_code == 200, "academies are separate")
    check(get(appmod.app.test_client(), "/reports").status_code == 302, "login required")
    check(get(appmod.app.test_client(), "/reports/export").status_code == 302, "export needs login")
    return "GATE_REPORTS_MONEY_OK"


def gate_active():
    _seed("amman")
    am = login("amman")
    with db.use_academy("amman"):
        con = db.get_db()
        import feat_renewals
        with appmod.app.test_request_context():
            s = feat_renewals.standing(con, appmod)
        con.close()
    check((len(s["subscribed"]), len(s["frozen"]), s["none"]) == (1, 1, 2), f"standing {s}")
    active = get(am, "/players?status=active").get_data(as_text=True)
    inactive = get(am, "/players?status=inactive").get_data(as_text=True)
    check("Act Kid" in active and "Frozen Old" in active and "Never Kid" not in active and "Old Kid" not in active,
          "active filter = subscribed + frozen")
    check("Never Kid" in inactive and "Old Kid" in inactive and "Act Kid" not in inactive, "inactive filter")
    check("Old Kid" not in get(am, "/dashboard").get_data(as_text=True), "dashboard drops players gone 3 months")
    check("Frozen Old" in get(am, "/renewals?tab=active").get_data(as_text=True), "frozen listed as active")
    check("Frozen Old" not in get(am, "/renewals?tab=none").get_data(as_text=True), "frozen not in no-subscription")
    with db.use_academy("amman"):
        con = db.get_db()
        two = new_player(con, "Two Packs", gid=None)
        db.create_subscription(con, two, iso(-3), price=40, sessions_total=12, amount=40)
        db.create_subscription(con, two, iso(-1), price=5, sessions_total=1, amount=5)
        with appmod.app.test_request_context():
            check(two in feat_renewals.standing(con, appmod)["live"], "running package beats a newer ended one")
        con.close()
    for url in ("/analytics", "/export/all", "/reports"):
        check(get(am, url).status_code == 200, url)
    return "GATE_ACTIVE_RULE_OK"


def gate_same():
    """Players filter and its count, dashboard and reports show one and the same active set, both academies."""
    import re
    import feat_renewals
    from i18n import translate
    for academy in ("amman", "wolves"):
        _seed(academy)
        with db.use_academy(academy):
            con = db.get_db()
            new_player(con, "Frozen Bare", status="frozen", gid=None)
            new_player(con, "Left Paid", status="left", gid=None)
            pid = con.execute("SELECT id FROM players WHERE full_name='Left Paid'").fetchone()["id"]
            db.create_subscription(con, pid, iso(0), price=40, sessions_total=12, amount=40)
            con.execute("UPDATE players SET status='left' WHERE id=?", (pid,))
            drop = new_player(con, "Ended Yesterday", gid=None)
            db.create_subscription(con, drop, iso(-1), price=5, sessions_total=1, amount=5)
            con.commit()
            con.close()
        c = login(academy)
        c.set_cookie("lang", "en")
        page = get(c, "/players?status=active").get_data(as_text=True)
        for name in ("Act Kid", "Frozen Old", "Frozen Bare"):
            check(name in page, f"{academy}: {name} is active")
        for name in ("Never Kid", "Old Kid", "Left Paid", "Ended Yesterday"):
            check(name not in page, f"{academy}: {name} is not active")
        check(translate("en", "no_active_sub") not in page, f"{academy}: no 'no subscription' row under Active")
        option = int(re.search(r'value="active"[^>]*>[^<(]*\((\d+)\)', page).group(1))
        dash = int(re.search(r'href="/players\?status=active"[^>]*><div[^>]*>(\d+)<',
                             get(c, "/dashboard").get_data(as_text=True)).group(1))
        with db.use_academy(academy):
            con = db.get_db()
            with appmod.app.test_request_context():
                s = feat_renewals.standing(con, appmod)
            con.close()
        check((option, dash, len(s["live"])) == (3, 3, 3), f"{academy}: filter {option}, dashboard {dash}, shared {len(s['live'])}")
        check((len(s["subscribed"]), len(s["frozen"])) == (1, 2), f"{academy}: reports split {s}")
    return "GATE_ACTIVE_SAME_OK"


def gate_latepin():
    """WOLVES_ADMIN_PIN added after the database already exists still replaces the default PIN."""
    db.init_db("wolves")
    os.environ["WOLVES_ADMIN_PIN"] = "582913"
    try:
        db.init_db("wolves")
        with db.use_academy("wolves"):
            check(db.get_settings()["admin_pin"] == "582913", "late env PIN applied")
        with db.use_academy("amman"):
            check(db.get_settings()["admin_pin"] != "582913", "amman PIN untouched")
    finally:
        del os.environ["WOLVES_ADMIN_PIN"]
    return "GATE_LATEPIN_OK"


def gate_preview():
    """A blocked preview must never touch the database, not even on the 10 s self-heal retry."""
    code = (
        "import os,sys,time; sys.path.insert(0, os.getcwd())\n"
        "import database as db\n"
        "calls=[]; db.init_db=lambda *a: calls.append(1)\n"
        "import app\n"
        "real=time.monotonic; time.monotonic=lambda: real()+60\n"
        "r=app.app.test_client().get('/login')\n"
        "print(r.status_code, len(calls), repr(db._pg_url()))\n")
    # no local-admin shortcut: the test client is on localhost, and an admin request would run the daily
    # freeze sync against whatever local SQLite file exists (none in a fresh checkout)
    env = dict(os.environ, VERCEL_ENV="preview", DATABASE_URL="postgresql://u:p@127.0.0.1:1/x", WSA_NO_LOCAL_ADMIN="1")
    env.pop("WSA_PREVIEW_DB_OK", None)
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True).stdout
    check(out.strip().splitlines()[-1:] == ["503 0 ''"], "blocked preview: " + out)
    return "GATE_PREVIEW_GUARD_OK"


if __name__ == "__main__":
    main({"money": gate_money, "active": gate_active, "same": gate_same, "preview": gate_preview, "latepin": gate_latepin})
