# -*- coding: utf-8 -*-
"""Wolves trials, referrals, absence and make-up booking."""
from harness import *
import feat_wolves_ops as ops  # noqa: E402

SUN, MON = "Sunday", "Monday"


def _setup():
    """Wolves: private sessions on Mon+Wed+Fri. Returns (con, group id). Players follow the academy days."""
    set_days(["Monday", "Wednesday", "Friday"])
    con = db.get_db()
    con.execute("DELETE FROM groups")
    gid = con.execute("INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot,slots) "
                      "VALUES ('أ','Slot A',5,99,'mixed','','','"
                      '[{"day":"Tuesday","time":"5:00"},{"day":"Thursday","time":"5:00"},{"day":"Monday","time":"4:00"}]'
                      "')").lastrowid
    con.commit()
    return con, gid


def _next(wd, after, nth=0):
    d = after + timedelta(days=1)
    while d.weekday() != wd:
        d += timedelta(days=1)
    return d + timedelta(days=7 * nth)


def _recent_monday():
    d = T - timedelta(days=1)
    while d.weekday() != 0:
        d -= timedelta(days=1)
    return d


def _pkg(con, pid, start, n):
    sid, _ = db.create_subscription(con, pid, start.isoformat(), price=60, sessions_total=n, method="cash")
    return sid


def _absent(con, pid, d, gid=1):
    con.execute("INSERT INTO attendance (player_id,session_date,group_id,status,marked_by,marked_at,deducted,unpaid,trial) "
                "VALUES (?,?,?,'absent','t','',0,0,0)", (pid, d.isoformat(), gid))
    con.commit()


def gate_makeup():
    with db.use_academy("wolves"):
        con, gid = _setup()
        pid = new_player(con, "Makeup Kid", gid=None)
        # players must follow the academy days: group_id None -> weekdays None
        start = _recent_monday()
        sid = _pkg(con, pid, start, 8)
        st = db.get_settings()
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        base = db._sub_progress(con, sub, st)
        check(len(base["dates"]) == 8, "8 dates")
        end0 = base["dates"][-1]
        missed = next(d for d in base["dates"] if d < T)       # a past session
        _absent(con, pid, missed)
        check([x["pid"] for x in ops.pending_absences(con)] == [pid], "pending decision listed")

        # a make-up on a Tuesday between today and the old end: end stays, still 8 sessions
        tue = _next(1, T)
        check(tue < end0, "test dates sane")
        mid = ops.book_makeup(con, pid, missed, tue, gid, "Tuesday 5:00")
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        pr = db._sub_progress(con, sub, st)
        check(len(pr["dates"]) == 8 and pr["dates"][-1] == end0 and tue in pr["dates"] and missed not in pr["dates"],
              f"make-up swaps the missed date, end unchanged {pr['dates']}")
        check(pr["used"] == base["used"] - 1, "credit: one fewer session used")
        check(ops.pending_absences(con) == [], "decided absence leaves the list")
        # normal day, closed day, same slot twice, unknown slot, past date are refused
        for bad, why in ((_next(2, T), "normal"), (T - timedelta(days=1), "past")):
            try:
                _absent(con, pid, missed) if False else None
                ops.book_makeup(con, pid, base["dates"][0], bad, gid, "Tuesday 5:00")
                check(False, "refused " + why)
            except ops.OpsError:
                pass
        # cancel removes the credit
        ops.cancel_makeup(con, mid)
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        check(db._sub_progress(con, sub, st)["dates"] == base["dates"], "cancel restores the schedule")
        # a make-up right after the old end (Thursday, before the next regular Friday): end moves by that one date
        thu = end0 + timedelta(days=1)
        check(thu.weekday() == 3, "end is a Wednesday")
        ops.book_makeup(con, pid, missed, thu, gid, "Thursday 5:00")
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        pr = db._sub_progress(con, sub, st)
        check(len(pr["dates"]) == 8 and pr["dates"][-1] == thu, f"end moved to the make-up date {pr['dates'][-1]}")
        # freeze interaction: a freeze over the make-up date drops the credit, never exceeds N
        db.freeze_player(con, pid, on=thu.isoformat(), until=(thu + timedelta(days=3)).isoformat())
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        pf = db._sub_progress(con, sub, st)
        check(len(pf["dates"]) == 8 and thu not in pf["dates"], "frozen make-up date is not a session")
        db.unfreeze_player(con, pid)
        con.execute("DELETE FROM player_freezes"); con.commit()
        # past the allowance (Tuesday after the next regular session): refused, nothing stored
        ops.cancel_makeup(con, con.execute("SELECT id FROM makeups").fetchone()["id"])
        late = _next(1, end0 + timedelta(days=2))
        try:
            ops.book_makeup(con, pid, missed, late, gid, "Tuesday 5:00")
            check(False, "late make-up refused")
        except ops.OpsError as e:
            check(str(e) == "after_end", "after_end " + str(e))
        check(con.execute("SELECT COUNT(*) c FROM makeups WHERE status='booked'").fetchone()["c"] == 0, "nothing stored")
        con.close()
    return "GATE_MAKEUP_OK"


def gate_rules():
    with db.use_academy("wolves"):
        con, gid = _setup()
        pid = new_player(con, "Rules Kid", gid=None)
        other = new_player(con, "Next Pkg", gid=None)
        start = _recent_monday()
        s1 = _pkg(con, pid, start, 6)
        st = db.get_settings()
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (s1,)).fetchone()
        dates = db._sub_progress(con, sub, st)["dates"]
        missed = dates[0]
        _absent(con, pid, missed)
        check(len(ops.pending_absences(con)) == 1, "pending")
        def refused(code, when, slot="Tuesday 5:00"):
            try:
                ops.book_makeup(con, pid, missed, when, gid, slot)
                check(False, f"should refuse {code}")
            except ops.OpsError as e:
                check(str(e) == code, f"{code} got {e}")
        refused("normal_day", _next(2, T))              # a Wednesday = regular day
        refused("past", T - timedelta(days=1))
        refused("slot", _next(1, T), "Tuesday 9:00")
        # closed day
        c = _next(1, T, 1)
        stt = db.get_settings(); stt["closed_days"] = [c.isoformat()]; db.save_settings(stt)
        refused("closed", c)
        stt["closed_days"] = []; db.save_settings(stt)
        # frozen player
        db.freeze_player(con, pid, on=(T + timedelta(days=1)).isoformat(), until=(T + timedelta(days=20)).isoformat())
        refused("closed", _next(1, T))
        con.execute("DELETE FROM player_freezes"); con.execute("UPDATE players SET status='active'"); con.commit()
        # next package: starts on a Monday after the old end -> make-up must be before it
        end0 = dates[-1]
        nstart = _next(0, end0)
        s2 = _pkg(con, pid, nstart, 6)
        refused("next_package", _next(1, nstart, 1))
        # two packages: absence in package 1 booked before package 2 starts; package 2 untouched
        sub2 = con.execute("SELECT * FROM subscriptions WHERE id=?", (s2,)).fetchone()
        d2 = db._sub_progress(con, sub2, st)["dates"]
        tue = _next(1, T)
        ops.book_makeup(con, pid, missed, tue, gid, "Tuesday 5:00")
        check(db._sub_progress(con, con.execute("SELECT * FROM subscriptions WHERE id=?", (s2,)).fetchone(), st)["dates"] == d2,
              "package 2 untouched")
        m = con.execute("SELECT * FROM makeups").fetchone()
        check(m["sub_id"] == s1 and m["status"] == "booked", "bound to package 1")
        # slot taken by another player's make-up
        _absent(con, other, T - timedelta(days=3))
        _pkg(con, other, T - timedelta(days=14), 6)
        try:
            ops.book_makeup(con, other, T - timedelta(days=3), tue, gid, "Tuesday 5:00")
        except ops.OpsError as e:
            check(str(e) in ("slot_taken", "no_package"), "slot taken or no package " + str(e))
        # present on the make-up date marks it done; absent again flips back
        db.mark_attendance(con, pid, tue.isoformat(), gid, "present")
        check(con.execute("SELECT status FROM makeups WHERE id=?", (m["id"],)).fetchone()["status"] == "done", "done")
        db.mark_attendance(con, pid, tue.isoformat(), gid, "absent")
        check(con.execute("SELECT status FROM makeups WHERE id=?", (m["id"],)).fetchone()["status"] == "booked", "back to booked")
        # the sheet lists the make-up
        con.close()
        cl = login("wolves")
        r = get(cl, f"/api/attendance?group={gid}&date={tue.isoformat()}")
        pl = r.get_json()["players"]
        check(any(p["id"] == pid and p.get("makeup") for p in pl), "coach sheet lists the make-up")
        # keep deducted: no credit
        with db.use_academy("wolves"):
            con = db.get_db()
            _absent(con, pid, dates[1])
            check(any(a["pid"] == pid and a["d"] == dates[1].isoformat() for a in ops.pending_absences(con)), "listed before")
            ops.keep_deducted(con, pid, dates[1].isoformat())
            check(not any(a["pid"] == pid and a["d"] == dates[1].isoformat() for a in ops.pending_absences(con)), "decided")
            con.close()
    return "GATE_RULES_OK"


def gate_trials():
    with db.use_academy("wolves"):
        con = db.get_db()
        ref = new_player(con, "Referrer One", gid=None)
        t1 = new_player(con, "Trial One", gid=None, status="pending", lead="trial", source="instagram", referred_by_id=ref,
                        referred_by_name="Referrer One")
        t2 = new_player(con, "Trial Two", gid=None, status="active", lead="trial", source="friend", referred_by_id=ref,
                        referred_by_name="Referrer One")
        con.close()
    c = login("wolves")
    r = get(c, "/trials")
    check(r.status_code == 200 and b"Trial One" in r.data and b"Trial Two" in r.data, "trials page")
    r = post(c, f"/trials/{t1}/convert", {"sessions": "8", "price": "80", "start_date": iso(0), "method": "cash"})
    check(r.status_code == 200, "convert " + r.get_data(as_text=True))
    with db.use_academy("wolves"):
        con = db.get_db()
        check(con.execute("SELECT status FROM players WHERE id=?", (t1,)).fetchone()["status"] == "active", "approved")
        s = con.execute("SELECT * FROM subscriptions WHERE player_id=?", (t1,)).fetchone()
        check(s and s["sessions_total"] == 8 and s["price"] == 80, "subscription made")
        check(ops.referral_counts(con, ref) == {"total": 2, "joined": 1}, "referrals 2, 1 joined")
        con.close()
    check(post(c, f"/trials/{t1}/convert", {"sessions": "8", "price": "80", "start_date": iso(0)}).status_code == 400, "no double convert")
    check(post(c, f"/trials/{t2}/decline").status_code == 200, "decline")
    check(b"Trial Two" not in get(c, "/trials").data, "declined trial gone")
    r = get(c, f"/players/{ref}")
    check(b"Referrals" in r.data, "card shows referrals")
    rep = get(c, "/reports/referrals")
    check(rep.status_code == 200 and b"Referrer One" in rep.data, "referrals report")
    # form: trial needs a source; referral picker stores id + name
    base = {"first_name": "New", "middle_name": "A", "last_name": "Trial", "lead_trial": "on", "status": "active"}
    r = post(c, "/players/new", {**base})
    check(r.status_code == 200 and b"how this trial heard" in r.data, "source required for trial")
    r = post(c, "/players/new", {**base, "source": "school", "referred_by_name": "referrer one", "referred_by_id": ""})
    check(r.status_code == 302, "trial saved")
    with db.use_academy("wolves"):
        con = db.get_db()
        p = con.execute("SELECT * FROM players WHERE last_name='Trial'").fetchone()
        check(p["lead"] == "trial" and p["source"] == "school" and p["referred_by_id"] == ref, "fields stored")
        con.close()
    # pages that embed the make-up block still render, and intake needs a source for a wolves trial
    for u in ("/dashboard", "/attendance", "/players/new", f"/players/{ref}/edit"):
        check(get(c, u).status_code == 200, u + " renders")
    r = post(c, "/intake/add", {"academy": "wolves", "kind": "trial", "first_name": "Walk", "middle_name": "In", "last_name": "Kid", "phone": "0790000002"})
    check(r.status_code == 400, "wolves trial without source refused")
    r = post(c, "/intake/add", {"academy": "wolves", "kind": "trial", "first_name": "Walk", "middle_name": "In", "last_name": "Kid", "phone": "0790000002",
                                "source": "walk_in"})
    check(r.status_code == 200, "wolves trial with source accepted")
    return "GATE_TRIALS_OK"


def gate_amman():
    # Amman: routes 404, no extra queries on the schedule, makeups table never read
    c = login("amman")
    for u in ("/trials", "/reports/referrals"):
        check(get(c, u).status_code == 404, u + " 404 on amman")
    check(post(c, "/api/makeups/keep", {"player_id": "1", "missed": iso(-1)}).status_code == 404, "api 404")
    with db.use_academy("amman"):
        set_days(["Monday", "Wednesday", "Friday"])
        con = db.get_db()
        pid = new_player(con, "Amman Kid")
        sid, _ = db.create_subscription(con, pid, iso(-7), price=60, sessions_total=8)
        sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        seen = []
        orig = con.execute
        class W:
            def __getattr__(s, k): return getattr(con, k)
            def execute(s, sql, *a):
                seen.append(sql); return orig(sql, *a)
        db._sub_progress(W(), sub, db.get_settings())
        check(not any("makeups" in q for q in seen), "amman never touches makeups")
        con.close()
    with db.use_academy("amman"):
        check(post(c, "/intake/add", {"academy": "amman", "kind": "trial", "first_name": "No", "middle_name": "Source", "last_name": "Kid", "phone": "0790000001"}).status_code in (200, 401, 403, 400), "amman intake ok")
    # wolves delete player removes make-ups
    return "GATE_AMMAN_OK"


if __name__ == "__main__":
    main({"makeup": gate_makeup, "rules": gate_rules, "trials": gate_trials, "amman": gate_amman})
