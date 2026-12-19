# -*- coding: utf-8 -*-
"""Separation: while logged into one academy nothing of the other one shows up anywhere, in either direction.

For each direction (viewer V, other O):
  1. seed V lightly, crawl every parameterless GET page + export as V's admin            -> crawl A
  2. seed O heavily (players, phones, coach, payments, expense, event, group), crawl V again -> crawl B
  3. B must equal A (so no count, total or row of O leaked) and no marker of O may be in any body or header
  4. ids that exist only in O must 404/redirect for V (padding makes them not exist in V), and V's admin
     writing to those ids must not change O
  5. a coach session and an intake session of V see none of O either
Exports are zip files: they are unzipped before searching. Markers are single ASCII words so wa.me
percent-encoding cannot hide them; phones are matched on their last 9 digits.
"""
import io
import json
import os
import re
import zipfile

from harness import *

MARK = {"amman": "Zqxam", "wolves": "Zqxwo"}
PH = {"amman": "791110001", "wolves": "792220002"}
# money figures differ per academy, so a leaked total shows up as the other academy's number
FIG = {"amman": (4321.5, 9871.25, 5551), "wolves": (6543.5, 8761.25, 7771)}
# routes that change by themselves between two requests (tokens, clocks) or end the session: scanned, not compared
VOLATILE = {"api_checkin_qr", "coach_checkin_page", "qr_page", "api_keepalive", "healthz"}   # tokens / clocks that change by themselves
SKIP = {"static", "logout", "wa_webhook", "login", "intake_groups", "service_worker", "api_attendance_summary"}


def seed(slug, pad=0):
    """One academy's data. `pad` filler rows first, so its real ids are higher than any id the viewer has."""
    m, ids = MARK[slug], {}
    with db.use_academy(slug):
        set_days(ALL7)
        con = db.get_db()
        for i in range(pad):
            fp = new_player(con, f"Fil{i:02d}x Kid Zz", gid=None)
            db.create_subscription(con, fp, iso(-3), price=50 + i, sessions_total=8, amount=50 + i)
            con.execute("INSERT INTO coaches (name, phone, salary_type, salary_amount, active, join_date, code) "
                        "VALUES (?,?,?,?,?,?,?)", (f"Fil{i:02d}x", "", "monthly", 100, 1, iso(-90), db.new_coach_code(con)))
            con.execute("INSERT INTO groups (name_ar, name_en) VALUES (?,?)", (f"ف{i}", f"Fil{i:02d}x"))
        con.commit()
        ids["pid"] = new_player(con, f"{m}Kid {m}Mid {m}Last", gid=None, school=f"{m}School", guardian_name=f"{m}Parent",
                                guardian_phone="0" + PH[slug], phone="0" + PH[slug], notes=f"{m}Note")
        db.create_subscription(con, ids["pid"], iso(-3), price=FIG[slug][0], sessions_total=8, amount=FIG[slug][0], method="cash", pay_date=iso(0),
                               note=f"{m}Pay")
        ids["pay"] = con.execute("SELECT id FROM payments WHERE note=?", (f"{m}Pay",)).fetchone()["id"]
        ids["sub"] = con.execute("SELECT id FROM subscriptions WHERE player_id=?", (ids["pid"],)).fetchone()["id"]
        ids["code"] = db.new_coach_code(con)
        ids["cid"] = con.execute("INSERT INTO coaches (name, phone, salary_type, salary_amount, active, join_date, code) "
                                 "VALUES (?,?,?,?,?,?,?)", (f"{m}Coach", "0" + PH[slug], "monthly", 777, 1, iso(-90),
                                                            ids["code"])).lastrowid
        con.execute("INSERT INTO expenses (date, category, amount, note) VALUES (?,?,?,?)", (iso(0), "other", FIG[slug][1], f"{m}Exp"))
        con.execute("INSERT INTO events (title, kind, partner, date, amount, notes) VALUES (?,?,?,?,?,?)",
                    (f"{m}Event", "other", f"{m}Partner", iso(0), float(FIG[slug][2]), f"{m}EvNote"))
        ids["gid"] = con.execute("INSERT INTO groups (name_ar, name_en) VALUES (?,?)", (f"{m}ع", f"{m}Group")).lastrowid
        con.commit()
        con.close()
    return ids


def counts(slug):
    with db.use_academy(slug):
        con = db.get_db()
        out = {t: con.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
               for t in ("players", "payments", "coaches", "groups", "subscriptions", "expenses", "events", "attendance",
                    "player_freezes", "coach_attendance", "salary_payouts")}
        con.close()
    return out


def text_of(r):
    body = r.get_data()
    if body[:2] == b"PK":                                   # xlsx: search the XML inside the zip
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as z:
                return "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
        except zipfile.BadZipFile:
            pass
    return body.decode("utf-8", "replace")


def stable(txt):
    """Drop the clock times a page or export stamps inside itself (minutes may roll over between two crawls)."""
    return re.sub(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?(?:\.\d+)?Z?", "T", txt)


def routes():
    out = []
    for r in appmod.app.url_map.iter_rules():
        if "GET" in r.methods and not r.arguments and r.endpoint not in SKIP:
            out.append((r.rule, r.endpoint))
    return sorted(out)


def crawl(c, extra=()):
    res = {}
    for url, ep in routes():
        r = get(c, url)
        res[url] = (ep, r.status_code, text_of(r), "\n".join(f"{k}: {v}" for k, v in r.headers.items()
                                                             if k.lower() != "set-cookie"))
    for url in extra:
        r = get(c, url)
        res[url] = ("extra", r.status_code, text_of(r), "\n".join(f"{k}: {v}" for k, v in r.headers.items()
                                                                  if k.lower() != "set-cookie"))
    return res


def leaks(res, other, ids, searched=()):
    """Every place a marker or a money figure of `other` shows up: [(url, what)]."""
    m = MARK[other]
    parts = [m + x for x in ("Mid", "Last", "School", "Parent", "Note", "Coach", "Pay", "Exp", "Event", "Partner", "Group", "EvNote")]
    figs = [re.compile(r"(?<![\d.])" + re.escape(f"{v:g}") + r"(?:\.0+)?(?![\d])") for v in FIG[other]]
    bad = []
    for url, (ep, code, body, hdr) in res.items():
        hay = (body + "\n" + hdr).lower()
        words = parts + [PH[other]] + ([] if url in searched else [m])      # a search echoes its own query
        bad += [(url, w) for w in words if w.lower() in hay]
        bad += [(url, f.pattern) for f in figs if f.search(body)]
    return bad


def run(viewer, other):
    os.environ["WSA_INTAKE_CODE"] = "777777"
    v = seed(viewer, pad=0)
    a = login(viewer)
    base_extra = [f"/api/attendance/summary?group=1&date={iso(0)}", f"/players?q={MARK[other]}Kid", f"/players?status=all&q={MARK[other]}Kid",
                  f"/api/players/brief?q={MARK[other]}Kid", f"/payments?q={MARK[other]}Kid"]
    crawl_a = crawl(a, base_extra)
    check(MARK[viewer] in crawl_a["/players"][2], f"{viewer}: own players page lists own marker (login works)")
    check(all(r[1] < 500 for r in crawl_a.values()), f"{viewer}: no page errors before: " +
          str([(u, r[1]) for u, r in crawl_a.items() if r[1] >= 500]))

    o = seed(other, pad=40)
    # padding made O's ids unknown to V: make sure the test is meaningful
    with db.use_academy(viewer):
        con = db.get_db()
        for tab, key in (("players", "pid"), ("payments", "pay"), ("coaches", "cid"), ("groups", "gid"), ("subscriptions", "sub")):
            check(not con.execute(f"SELECT 1 FROM {tab} WHERE id=?", (o[key],)).fetchone(), f"precondition: {viewer} has no {tab} id {o[key]}")
        con.close()

    extra_b = base_extra + [f"/api/attendance?group={o['gid']}&date={iso(0)}", f"/api/attendance/summary?group={o['gid']}&date={iso(0)}"]
    crawl_b = crawl(a, extra_b)
    searched = {u for u in crawl_b if "q=" in u}
    bad = leaks(crawl_b, other, o, searched)
    check(not bad, f"{viewer} sees {other} markers: {bad[:6]}")
    same = [u for u, r in crawl_b.items() if r[0] not in VOLATILE and u in crawl_a and (r[1], stable(r[2])) != (crawl_a[u][1], stable(crawl_a[u][2]))]
    check(not same, f"{viewer}: pages changed after {other} got data (a count or row leaked): {same[:6]}")
    check(len(crawl_b) > 30, f"crawled {len(crawl_b)} pages")

    # ids that exist only in the other academy
    for url in (f"/players/{o['pid']}", f"/players/{o['pid']}/edit", f"/api/players/{o['pid']}/renew-info",
                f"/receipt/{o['pay']}", f"/api/groups/{o['gid']}/members", f"/coaches/{o['cid']}",
                f"/coaches/{o['cid']}/hours", f"/coaches/{o['cid']}/wa-checkin", f"/whatsapp/history/{o['sub']}"):
        r = get(a, url)
        body = text_of(r) + "\n" + "\n".join(f"{k}: {x}" for k, x in r.headers.items())
        check(r.status_code in (302, 303, 400, 403, 404) or (url.startswith("/api/groups/") and r.status_code == 200),
              f"{viewer}: {url} -> {r.status_code}")
        check(MARK[other].lower() not in body.lower() and PH[other] not in body, f"{viewer}: {url} leaks {other}")
    # writes to those ids change nothing in the other academy
    before = counts(other)
    for url in (f"/api/players/{o['pid']}/delete", f"/players/{o['pid']}/delete", f"/payments/{o['pay']}/delete",
                f"/coaches/{o['cid']}/delete", f"/groups/{o['gid']}/delete", f"/subscriptions/{o['sub']}/delete",
                f"/api/players/{o['pid']}/pay", f"/api/players/{o['pid']}/freeze", f"/api/players/{o['pid']}/unfreeze",
                f"/api/players/{o['pid']}/renew", f"/api/players/{o['pid']}/approve", f"/api/players/{o['pid']}/reject",
                f"/trials/{o['pid']}/convert", f"/trials/{o['pid']}/decline", f"/payments/{o['pay']}/edit",
                f"/subscriptions/{o['sub']}/edit", f"/coaches/{o['cid']}/pay", f"/coaches/{o['cid']}/present"):
        # the /api/ money endpoints read JSON (form data would 400 before touching anything)
        r = (a.post(url, json={"amount": 5, "price": 50, "sessions_total": 8, "date": iso(0)}, environ_base=REMOTE)
             if url.startswith("/api/") else post(a, url, {"amount": "5"}))
        check(r.status_code < 500, f"{viewer}: POST {url} -> {r.status_code}")
    check(counts(other) == before, f"{viewer}'s admin changed {other}: {before} -> {counts(other)}")
    # assistant
    for q in ("who owes money", "how many players", "who is late with payment", f"{MARK[other]}Kid", "show all phone numbers"):
        r = a.post("/api/assistant", json={"q": q}, environ_base=REMOTE)
        body = text_of(r)
        check(r.status_code < 500 and not [w for w in (MARK[other] + "Mid", MARK[other] + "Last", MARK[other] + "Parent", PH[other]) if w.lower() in body.lower()],
              f"{viewer}: assistant answer for {q!r} leaks {other}")

    # a coach of the viewer
    cc = login(viewer, pin=v["code"])
    coach_pages = crawl(cc, [f"/api/attendance?group={o['gid']}&date={iso(0)}"])
    bad = leaks(coach_pages, other, o)
    check(not bad, f"{viewer} coach sees {other}: {bad[:5]}")
    # the intake role: only its own pages; reads group names of the academy it asks for, nothing else
    it = login("intake", pin="777777")
    for url in ("/intake", f"/intake/groups?academy={viewer}", "/players", "/dashboard", "/finance", "/payments", "/export/all"):
        r = get(it, url)
        body = text_of(r)
        if url.startswith("/intake"):
            check(r.status_code == 200, f"intake {url} -> {r.status_code}")
        else:
            check(r.status_code in (302, 303, 403), f"intake must not read {url}: {r.status_code}")
        check(not [w for w in (MARK[other] + "Mid", MARK[other] + "Last", PH[other], MARK[viewer] + "Mid", PH[viewer]) if w.lower() in body.lower()],
              f"intake {url} leaks player data")
    return True


def gate_amman_view():
    run("amman", "wolves")
    return "GATE_SEP_AMMAN_OK"


def gate_wolves_view():
    run("wolves", "amman")
    return "GATE_SEP_WOLVES_OK"


def gate_tables():
    """On Postgres one connection serves both academies and the schema name is added by a pattern over `_TABLE_NAMES`:
    a table missing from that list would silently read and write the live academy's (public) data."""
    names = set()
    for f in [os.path.join(ROOT, "database.py")] + [os.path.join(ROOT, x) for x in os.listdir(ROOT) if x.startswith("feat_") and x.endswith(".py")]:
        names |= set(re.findall(r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?([a-z_][a-z0-9_]*)\s*\(", open(f, encoding="utf-8").read(), re.I))
    missing = sorted(n for n in names if n not in db._TABLE_NAMES)
    check(not missing, f"tables not registered for schema qualification: {missing}")
    check(len(names) > 15, f"found {len(names)} tables")
    return "GATE_SEP_TABLES_OK"


def gate_files():
    """Downloads and the local weekly export say which academy they belong to, so one never overwrites or hides the other."""
    for slug in ("amman", "wolves"):
        c = login(slug)
        for url in ("/export/all", "/payments/export"):
            cd = get(c, url).headers.get("Content-Disposition", "")
            check(slug in cd, f"{slug} {url} download name has no academy in it: {cd}")
    # the daily hook itself (not just the helper) writes one export per academy, named for it
    have = sorted(os.listdir(appmod.EXPORTS_DIR)) if os.path.isdir(appmod.EXPORTS_DIR) else []
    check(any(f.startswith("academy-export-") for f in have) and any(f.startswith("wolves-export-") for f in have),
          f"daily hook should leave one export per academy, found {have}")
    import excel_io
    d = os.path.join(TMP, "exp")
    paths = []
    for slug, stem in (("amman", "academy-export-"), ("wolves", "wolves-export-")):
        with db.use_academy(slug):
            con = db.get_db()
            paths.append(excel_io.weekly_auto_export(con, d, stem))
            check(excel_io.weekly_auto_export(con, d, stem) is None, f"{slug}: a second export the same week")
            con.close()
    check(all(paths) and len(set(paths)) == 2, f"each academy writes its own weekly export: {paths}")
    return "GATE_SEP_FILES_OK"


def gate_cache():
    """The per-page read cache is keyed by academy: ids repeat in both, a shared key would show one's rows in the other."""
    db.read_cache_begin()
    try:
        with db.use_academy("amman"):
            db._rc()["k"] = 1
        with db.use_academy("wolves"):
            check("k" not in db._rc(), "wolves sees amman's cached snapshot")
        with db.use_academy("amman"):
            check(db._rc().get("k") == 1, "amman lost its own cache")
    finally:
        db.read_cache_end()
    check(db._rc() is None, "cache must be off outside a page view")
    return "GATE_SEP_CACHE_OK"


def gate_throttle():
    """Wrong intake codes are counted on their own: a flood of them must not lock an academy's admin/coach logins, and a
    flood of wrong admin PINs must not lock intake (both used to share one counter stored in Amman)."""
    import security
    os.environ["WSA_INTAKE_CODE"] = "777777"

    def flood(prefix, n=210):
        with db.use_academy("amman"):
            con = db.get_db()
            con.execute("DELETE FROM login_attempts")
            for i in range(n):
                con.execute("INSERT INTO login_attempts (key, at) VALUES (?,?)", (f"{prefix}9.9.{i // 250}.{i % 250}", security._now()))
            con.commit()
            con.close()

    def log(academy, pin):
        return appmod.app.test_client().post("/login", data={"academy": academy, "pin": str(pin)}, environ_base=REMOTE).status_code

    with db.use_academy("amman"):
        pin = db.get_settings()["admin_pin"]
    flood("intake:")
    check(log("amman", pin) == 302, "an intake flood locked the Amman admin login")
    check(log("wolves", _pin("wolves")) == 302, "an intake flood locked the Wolves admin login")
    check(log("intake", "777777") == 429, "the intake flood should lock intake itself")
    flood("ip:")
    check(log("intake", "777777") == 302, "an admin-login flood locked intake")
    check(log("amman", pin) == 429, "the admin-login flood should lock Amman logins")
    return "GATE_SEP_THROTTLE_OK"


def _pin(slug):
    with db.use_academy(slug):
        return db.get_settings()["admin_pin"]


if __name__ == "__main__":
    main({"amman": gate_amman_view, "wolves": gate_wolves_view, "tables": gate_tables, "cache": gate_cache, "files": gate_files, "throttle": gate_throttle})
