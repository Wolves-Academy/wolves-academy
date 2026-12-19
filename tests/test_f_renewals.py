# -*- coding: utf-8 -*-
"""Renewal dashboard: buckets, hidden old players, WhatsApp link, no writes on GET, bounded queries at 2,800 x 6."""
import time
import urllib.parse

from harness import *

PHONE = "0791234567"


def _pkg(con, pid, start, sessions=12, price=40):
    return db.create_subscription(con, pid, iso(start), price=price, sessions_total=sessions, amount=price)[0]


def _seed(academy):
    """Players spread over every bucket. All days are training days, so a package of N sessions lasts N days."""
    with db.use_academy(academy):
        set_days(ALL7)
        con = db.get_db()
        ids = {}
        for key, name, kw in (("active", "Act Kid", {}), ("due", "Due Kid", {"guardian_phone": PHONE}),
                              ("edge", "Edge Kid", {}), ("lapsed", "Old Kid", {"guardian_phone": PHONE}),
                              ("none", "Nopkg Kid", {}), ("left", "Left Kid", {"status": "left"}),
                              ("future", "Future Kid", {}), ("both", "Both Kid", {}), ("frozen", "Frozen Kid", {}),
                              ("pending", "Pend Kid", {"status": "pending"})):
            ids[key] = new_player(con, name, gid=None, **kw)
        _pkg(con, ids["active"], -3)                    # 12 daily sessions: 9 days left
        _pkg(con, ids["due"], -40)                      # ended 29 days ago
        _pkg(con, ids["edge"], -110)                    # ended 99 days ago: no subscription
        _pkg(con, ids["lapsed"], -130)
        _pkg(con, ids["left"], -130)
        _pkg(con, ids["pending"], -3)
        _pkg(con, ids["future"], 10)
        _pkg(con, ids["both"], -3); _pkg(con, ids["both"], 20)
        _pkg(con, ids["frozen"], -10, sessions=20)
        con.execute("INSERT INTO player_freezes (player_id, start_date) VALUES (?,?)", (ids["frozen"], iso(-2)))
        con.execute("UPDATE players SET status='frozen' WHERE id=?", (ids["frozen"],))
        con.commit(); con.close()
    return ids


def _tab(c, tab, extra=""):
    r = get(c, f"/renewals?tab={tab}{extra}")
    check(r.status_code == 200, f"/renewals?tab={tab} status {r.status_code}")
    return r.get_data(as_text=True)


def gate_lists():
    ids = _seed("amman")
    am = login("amman")
    due, act = _tab(am, "due"), _tab(am, "active")
    lap = none = _tab(am, "none")
    for key, where in (("due", due), ("active", act), ("both", act), ("future", act), ("frozen", act),
                       ("lapsed", lap), ("edge", lap), ("none", none), ("left", none)):
        n = {"due": "Due Kid", "active": "Act Kid", "both": "Both Kid", "future": "Future Kid", "frozen": "Frozen Kid",
             "lapsed": "Old Kid", "edge": "Edge Kid", "none": "Nopkg Kid", "left": "Left Kid"}[key]
        check(n in where, f"{n} is listed in its bucket")
    # nobody is listed twice or in the wrong place; old players are hidden from the working lists
    for n in ("Old Kid", "Edge Kid", "Nopkg Kid", "Left Kid", "Pend Kid"):
        check(n not in due and n not in act, f"{n} hidden from due/active")
    check("Pend Kid" not in lap and "Pend Kid" not in none, "pending players are nowhere")
    check("Due Kid" not in none, "recently ended is not in no-subscription")
    check("Due Kid" not in act and "Act Kid" not in due, "buckets do not overlap")
    check("Future Kid" in act and "Starts" in act, "future package is active and says when it starts")
    # the Players page still lists everybody
    body = get(am, "/players?q=Old").get_data(as_text=True)
    check("Old Kid" in body, "old player still on the Players page")
    # WhatsApp reminder: wa.me link with the academy's Arabic message, filled in
    import re
    link = urllib.parse.unquote(re.search(r'https://wa\.me/[^"]+', due).group(0).replace("&amp;", "&"))
    check("wa.me/962791234567" in link, "wa link number " + link[:40])
    check("خلص" in link and "Due Kid" in link and "[الاسم]" not in link and "40" in link and "Wolves" in link, "amman wording filled in: " + link)
    # renew action goes to the player card sheet
    check(f"/players/{ids['due']}#renew" in due, "renew link")
    # Arabic UI renders
    am.set_cookie("lang", "ar")
    check(get(am, "/renewals").status_code == 200, "arabic page")
    # coach / anonymous cannot open it
    check(get(appmod.app.test_client(), "/renewals").status_code == 302, "login required")
    # dashboard card
    check("/renewals" in get(am, "/dashboard").get_data(as_text=True), "dashboard card links to renewals")
    return "GATE_RENEWALS_LISTS_OK"


def gate_wolves():
    _seed("wolves")
    wo, am = login("wolves"), login("amman")
    due = _tab(wo, "due")
    check("Due Kid" in due and "وولفز" in urllib.parse.unquote(due.replace("&amp;", "&")), "wolves wording")
    with db.use_academy("amman"):          # amman has none of these players in this process
        con = db.get_db(); n = con.execute("SELECT COUNT(*) c FROM players").fetchone()["c"]; con.close()
    check(n == 0 and "Due Kid" not in _tab(am, "due"), "academies are separate")
    return "GATE_RENEWALS_WOLVES_OK"


class _Trace:
    """Counts every SQL statement of every connection while installed."""
    def __init__(self):
        self.sql = []
        self._orig = db.get_db

    def __enter__(self):
        def counting():
            c = self._orig()
            c.set_trace_callback(self.sql.append)
            return c
        db.get_db = counting
        return self

    def __exit__(self, *a):
        db.get_db = self._orig


def gate_nowrite():
    ids = _seed("amman")
    am = login("amman")
    _tab(am, "due")                                       # burns the once-a-day maintenance of other hooks
    with db.use_academy("amman"):
        con = db.get_db()
        con.execute("UPDATE subscriptions SET sessions_used=0, status='active', expiry_date='2000-01-01'"); con.commit()
        before = con.execute("SELECT group_concat(id||sessions_used||status||expiry_date) g FROM subscriptions").fetchone()["g"]
        con.close()
    with _Trace() as tr:
        for tab in ("due", "active", "none"):
            _tab(am, tab)
    writes = [s for s in tr.sql if s.lstrip().split(" ")[0].upper() in ("INSERT", "UPDATE", "DELETE", "REPLACE")]
    check(not writes, "GET /renewals wrote: " + str(writes[:3]))
    with db.use_academy("amman"):
        con = db.get_db()
        after = con.execute("SELECT group_concat(id||sessions_used||status||expiry_date) g FROM subscriptions").fetchone()["g"]
        con.close()
    check(before == after, "subscriptions untouched by GET")
    return "GATE_RENEWALS_NOWRITE_OK"


def _bulk(con, lo, hi):
    """Players lo..hi-1, each with 6 packages 35 days apart; the newest started i % 400 days ago."""
    players, subs = [], []
    for i in range(lo, hi):
        players.append((i + 1, f"Perf Kid {i}", iso(-500), "active", 1, PHONE))
        last = -(i % 400)
        for k in range(6):
            start = last - 35 * k
            subs.append((i + 1, iso(start), 12, 12 if start < -40 else 0, 40.0, iso(start + 34), "finished"))
    con.executemany("INSERT INTO players (id, full_name, join_date, status, trial_used, guardian_phone) VALUES (?,?,?,?,?,?)", players)
    con.executemany("INSERT INTO subscriptions (player_id,start_date,sessions_total,sessions_used,price,expiry_date,status) "
                    "VALUES (?,?,?,?,?,?,?)", subs)
    con.commit()


def gate_perf():
    set_days(["Sunday", "Tuesday", "Thursday"])
    am = login("amman")
    with db.use_academy("amman"):
        con = db.get_db(); _bulk(con, 0, 1400); con.close()
    _tab(am, "due")                                        # warm-up (settings, once-a-day hooks)
    with _Trace() as t1:
        _tab(am, "due")
    with db.use_academy("amman"):
        con = db.get_db(); _bulk(con, 1400, 2800); con.close()
        n = db.get_db().execute("SELECT (SELECT COUNT(*) FROM players) p, (SELECT COUNT(*) FROM subscriptions) s").fetchone()
    check((n["p"], n["s"]) == (2800, 16800), f"bulk data {tuple(n)}")
    _tab(am, "due")
    best, counts = 9.0, []
    for tab in ("due", "active", "due"):
        with _Trace() as t2:
            t0 = time.perf_counter()
            body = _tab(am, tab)
            dt = time.perf_counter() - t0
        counts.append(len(t2.sql))
        if tab == "due":
            best = min(best, dt)
    print(f"  queries 1400 players: {len(t1.sql)}; 2800 players: {counts}; /renewals 2800x6: {best:.2f}s")
    check(abs(counts[0] - len(t1.sql)) <= 3 and counts[0] <= 40, f"query count must not grow per player: {len(t1.sql)} -> {counts}")
    check(best < 1.5, f"/renewals took {best:.2f}s at 2800 players x 6 packages")
    # the old ones really are out of the way
    check(body.count("Perf Kid") < 1500, "old players hidden")
    for tab in ("none",):
        t0 = time.perf_counter(); _tab(am, tab); dt = time.perf_counter() - t0
        check(dt < 1.5, f"{tab} tab took {dt:.2f}s")
    return "GATE_RENEWALS_PERF_OK"


def gate_prune():
    """The shortcut that skips old packages which cannot outlive an ended newer one must never change who is
    listed: same /renewals pages with and without it, over random package mixes, freezes and a closed day."""
    import random
    import feat_renewals as fr
    rnd = random.Random(7)
    set_days(["Sunday", "Tuesday", "Thursday"])
    am = login("amman")
    with db.use_academy("amman"):
        st = db.get_settings(); st["closed_days"] = [iso(-20), iso(-9), iso(3)]; db.save_settings(st)
        con = db.get_db()
        for i in range(90):
            pid = new_player(con, f"Prn Kid {i}", gid=None, guardian_phone=PHONE)
            for _ in range(rnd.randint(1, 5)):
                _pkg(con, pid, rnd.randint(-150, 8), sessions=rnd.choice([1, 2, 4, 8, 12, 24]))
            if i % 7 == 0:
                db.freeze_player(con, pid, on=iso(rnd.randint(-60, -5)), until=iso(rnd.randint(-4, 10)))
        con.close()
    with db.use_academy("amman"):          # control: a big older package still running behind an ended drop-in
        con = db.get_db()
        keep = new_player(con, "Prn Keep", gid=None, guardian_phone=PHONE)
        _pkg(con, keep, -30, sessions=24); _pkg(con, keep, -12, sessions=1)
        con.close()
    pages, hits = {}, []
    orig = fr._cannot_outlive

    def spy(*a):
        hits.append(orig(*a)); return hits[-1]
    try:
        for label, fn in (("with", spy), ("without", lambda *a: False)):
            fr._cannot_outlive = fn
            pages[label] = {t: _tab(am, t) for t in ("active", "due")}
    finally:
        fr._cannot_outlive = orig
    check(pages["with"] == pages["without"], "shortcut changes nothing on the active and due lists")
    check(any(hits) and not all(hits), "the shortcut skipped some older packages and computed others")
    check("Prn Keep" in pages["with"]["active"], "a bigger older package behind an ended drop-in is still listed")
    check(all(pages["with"][t].count("Prn Kid") > 5 for t in ("active", "due")), "both lists have players (the comparison means something)")
    return "GATE_RENEWALS_PRUNE_OK"


if __name__ == "__main__":
    main({"lists": gate_lists, "wolves": gate_wolves, "nowrite": gate_nowrite, "perf": gate_perf, "prune": gate_prune})
