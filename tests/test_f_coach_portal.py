# -*- coding: utf-8 -*-
"""Coach portal: fixed link + PIN, throttle/lock, isolation, hours, per-hour pay."""
from harness import *

_ip = [0]


def ip():
    """A fresh client address per call, so one test's failures never throttle another."""
    _ip[0] += 1
    return {"headers": {"X-Real-Ip": f"10.77.0.{_ip[0]}"}}


def q(acad, sql, *args):
    with db.use_academy(acad):
        con = db.get_db()
        try:
            rows = con.execute(sql, args).fetchall()
            con.commit()
            return rows
        finally:
            con.close()


def mk_coach(a, acad, name, stype="monthly", amount="0", pin="4821"):
    post(a, "/coaches/save", {"name": name, "salary_type": stype, "salary_amount": amount, "active": "on"})
    cid = q(acad, "SELECT id FROM coaches WHERE name=?", name)[0]["id"]
    r = post(a, f"/coaches/{cid}/portal/pin", {"pin": pin})
    assert r.status_code == 302, r.status_code
    return q(acad, "SELECT * FROM coaches WHERE id=?", cid)[0]


def portal_login(acad, c, pin, **kw):
    pc = appmod.app.test_client()
    r = pc.post(f"/c/{acad}/{c['portal_slug']}", data={"pin": pin}, environ_base=REMOTE, **(kw or ip()))
    return pc, r


def gate_link():
    a, w = login("amman"), login("wolves")
    ca = mk_coach(a, "amman", "Coach Link", pin="4821")
    cw = mk_coach(w, "wolves", "Coach Wolf", pin="1357")
    check(len(ca["portal_slug"]) >= 12 and ca["portal_slug"] != cw["portal_slug"], "random slug per coach")
    check(ca["portal_pin_hash"] and "4821" not in ca["portal_pin_hash"], "PIN stored hashed")
    check("4821" not in get(a, f"/coaches/{ca['id']}").get_data(as_text=True), "PIN never displayed")
    check(ca["portal_slug"] in get(a, f"/coaches/{ca['id']}").get_data(as_text=True), "admin sees the link")
    check(get(a, "/coaches").status_code == 200, "coaches list renders")
    # form + login
    pc = appmod.app.test_client()
    r = pc.get(f"/c/amman/{ca['portal_slug']}", environ_base=REMOTE, **ip())
    check(r.status_code == 200 and b'name="pin"' in r.data, "link shows the PIN form with no session")
    pc, r = portal_login("amman", ca, "9999")
    check(r.status_code == 401 and b"Wrong PIN" in r.data, "wrong PIN is 401")
    wrong_body = r.data
    pc, r = portal_login("amman", ca, "4821")
    check(r.status_code == 302 and r.headers["Location"].endswith("/portal"), "right PIN opens the portal")
    page = get(pc, "/portal")
    check(page.status_code == 200 and b"Coach Link" in page.data, "portal shows the coach")
    # uniform 404, no probing
    bodies = set()
    for url in ("/c/amman/aaaaaaaaaaaa", "/c/mars/" + ca["portal_slug"], f"/c/wolves/{ca['portal_slug']}", "/c/amman/x"):
        rr = appmod.app.test_client().get(url, environ_base=REMOTE, **ip())
        check(rr.status_code == 404, f"{url} is 404")
        bodies.add(rr.data)
    check(len(bodies) == 1, "all unknown links give the same page")
    check(q("amman", "SELECT portal_fails f FROM coaches WHERE id=?", ca["id"])[0]["f"] == 0, "reset on success")
    # isolation: the amman session lives in amman only
    check(pc.get("/c/wolves/" + cw["portal_slug"], environ_base=REMOTE, **ip()).status_code == 200, "wolves link opens")
    page = get(pc, "/portal")
    check(b"Coach Link" in page.data and b"Coach Wolf" not in page.data, "amman session still amman")
    r = pc.post("/portal/confirm", headers={"X-Academy": "wolves"}, environ_base=REMOTE)
    check(r.status_code == 409, "stale/foreign academy refused")
    with pc.session_transaction() as s:
        check(s.get("academy") == "amman" and s.get("role") == "coach", "session bound to amman")
        s["academy"] = "wolves"        # even a swapped academy cannot reuse the coach: wolves has no such PIN version
        s["coach_id"] = 999
    check(get(pc, "/portal").status_code == 302, "coach id from another academy is not valid")
    # coach cannot reach admin pages or change a PIN
    pc, _ = portal_login("amman", ca, "4821")
    for u in ("/finance", "/coaches", f"/coaches/{ca['id']}", "/settings", "/players", "/dashboard", "/payments",
              f"/coaches/{ca['id']}/hours"):
        rr = get(pc, u)
        check(rr.status_code == 302 and rr.headers["Location"].endswith("/attendance"), f"coach blocked from {u}")
    rr = post(pc, f"/coaches/{ca['id']}/portal/pin", {"pin": "0000"})
    check(rr.status_code == 302 and q("amman", "SELECT portal_pin_hash h FROM coaches WHERE id=?", ca["id"])[0]["h"]
          == ca["portal_pin_hash"], "coach cannot set a PIN")
    check(get(pc, "/attendance").status_code == 200, "coach keeps attendance")
    # PIN reset kills the session; old PIN stops working
    post(a, f"/coaches/{ca['id']}/portal/pin", {"pin": "2468"})
    check(get(pc, "/portal").status_code == 302 and get(pc, "/attendance").status_code == 302, "PIN reset ends sessions")
    ca2 = q("amman", "SELECT * FROM coaches WHERE id=?", ca["id"])[0]
    check(portal_login("amman", ca2, "4821")[1].status_code == 401, "old PIN refused")
    pc, r = portal_login("amman", ca2, "2468")
    check(r.status_code == 302, "new PIN works")
    # new link kills the old link and the session
    post(a, f"/coaches/{ca['id']}/portal/link")
    ca3 = q("amman", "SELECT * FROM coaches WHERE id=?", ca["id"])[0]
    check(ca3["portal_slug"] != ca["portal_slug"] and get(pc, "/portal").status_code == 302, "new link ends the session")
    check(appmod.app.test_client().get(f"/c/amman/{ca['portal_slug']}", environ_base=REMOTE, **ip()).status_code == 404,
          "old link is 404")
    # bad PIN format from admin
    check("cp_error" in post(a, f"/coaches/{ca['id']}/portal/pin", {"pin": "12a4"}).headers["Location"], "PIN must be 4 digits")
    # deactivating the coach ends the portal session and the link
    pc, _ = portal_login("amman", ca3, "2468")
    post(a, "/coaches/save", {"id": ca["id"], "name": "Coach Link", "salary_type": "monthly", "salary_amount": "0"})
    check(get(pc, "/portal").status_code == 302, "deactivated coach is out")
    check(appmod.app.test_client().get(f"/c/amman/{ca3['portal_slug']}", environ_base=REMOTE, **ip()).status_code == 404,
          "deactivated coach link is 404")
    # the personal login code flow still works
    cw_code = q("wolves", "SELECT code FROM coaches WHERE id=?", cw["id"])[0]["code"]
    c2 = appmod.app.test_client()
    r = c2.post("/login", data={"academy": "wolves", "pin": cw_code}, environ_base=REMOTE, **ip())
    check(r.status_code == 302 and get(c2, "/attendance").status_code == 200 and get(c2, "/portal").status_code == 200,
          "personal code login unchanged")
    return "GATE_LINK_OK"


def gate_lock():
    a = login("amman")
    c = mk_coach(a, "amman", "Coach Lock", pin="1111")
    slug = c["portal_slug"]
    # 5 wrong in the window locks the link; even the right PIN is refused, with a generic page
    codes = [portal_login("amman", c, "2222")[1].status_code for _ in range(5)]
    check(codes == [401, 401, 401, 401, 429], f"fifth wrong PIN locks: {codes}")
    pc, r = portal_login("amman", c, "1111")
    check(r.status_code == 429 and b"locked" in r.data.lower(), "right PIN refused while locked")
    check(appmod.app.test_client().get(f"/c/amman/{slug}", environ_base=REMOTE, **ip()).status_code == 429, "GET shows locked")
    check("locked" in get(a, f"/coaches/{c['id']}").get_data(as_text=True).lower(), "admin sees it is locked")
    # admin unlock
    post(a, f"/coaches/{c['id']}/portal/unlock")
    pc, r = portal_login("amman", c, "1111")
    check(r.status_code == 302, "unlock lets the coach in")
    # hard lock after 10 consecutive failures, regardless of the window
    q("amman", "UPDATE coaches SET portal_fails=10 WHERE id=?", c["id"])
    q("amman", "DELETE FROM login_attempts")
    check(portal_login("amman", c, "1111")[1].status_code == 429, "hard lock holds with an empty window")
    post(a, f"/coaches/{c['id']}/portal/unlock")
    check(portal_login("amman", c, "1111")[1].status_code == 302, "admin reset clears the hard lock")
    # counter counts consecutive failures only
    portal_login("amman", c, "0000"); portal_login("amman", c, "0000")
    check(q("amman", "SELECT portal_fails f FROM coaches WHERE id=?", c["id"])[0]["f"] == 2, "failures counted")
    portal_login("amman", c, "1111")
    check(q("amman", "SELECT portal_fails f FROM coaches WHERE id=?", c["id"])[0]["f"] == 0, "success resets the count")
    # a link with no PIN behaves like a wrong PIN, never a different answer
    q("amman", "UPDATE coaches SET portal_pin_hash=NULL WHERE id=?", c["id"])
    check(portal_login("amman", c, "1111")[1].status_code == 401, "no PIN set looks like a wrong PIN")
    # per-IP throttle: one address cannot spray many links
    one = {"headers": {"X-Real-Ip": "10.88.8.8"}}
    for i in range(10):
        appmod.app.test_client().get(f"/c/amman/zzzzzzzzzz{i:02d}", environ_base=REMOTE, **one)
    r = appmod.app.test_client().get(f"/c/amman/{slug}", environ_base=REMOTE, **one)
    check(r.status_code == 429, "per-IP throttle")
    # ... and portal guessing cannot lock the admin out, from the same address too
    r = appmod.app.test_client().post("/login", data={"academy": "amman", "pin": db.get_settings()["admin_pin"]},
                                      environ_base=REMOTE, **one)
    check(r.status_code == 302, "admin login still works from a throttled portal address")
    n_ip = q("amman", "SELECT COUNT(*) n FROM login_attempts WHERE key LIKE 'ip:%'")[0]["n"]
    check(n_ip == 0, "portal failures do not count as admin login failures")
    # wolves is separate
    w = login("wolves")
    cw = mk_coach(w, "wolves", "Coach Wlock", pin="3333")
    for _ in range(5):
        portal_login("wolves", cw, "0000")
    post(a, f"/coaches/{c['id']}/portal/pin", {"pin": "1111"})
    check(portal_login("amman", c, "1111")[1].status_code == 302, "locking a wolves link does not touch amman")
    return "GATE_LOCK_OK"


def gate_hours():
    a = login("amman")
    with db.use_academy("amman"):
        set_days(ALL7)
    c = mk_coach(a, "amman", "Coach Hours", stype="hour", amount="5")
    cid, today = c["id"], iso(0)
    wk = f"/coaches/{cid}/hours"
    check(get(a, wk).status_code == 200, "hours page renders")
    r = post(a, wk + "/save", {"week": today, "start_" + today: "11:00", "end_" + today: "09:00"})
    check("e=time" in r.headers["Location"] and not q("amman", "SELECT 1 FROM coach_days"), "reversed times refused")
    post(a, wk + "/save", {"week": today, "start_" + today: "09:00", "end_" + today: "11:30", "note_" + today: "gym"})
    row = q("amman", "SELECT * FROM coach_days WHERE coach_id=?", cid)[0]
    check(row["hours"] == 2.5 and row["note"] == "gym", "day saved with hours")
    r = post(a, wk + "/bulk", {"start": "16:00", "end": "18:00", "weeks": "2", "from": today})
    check("added=13" in r.headers["Location"], "bulk adds the other training days: " + r.headers["Location"])
    n = q("amman", "SELECT COUNT(*) n FROM coach_days WHERE coach_id=?", cid)[0]["n"]
    check(n == 14 and q("amman", "SELECT hours FROM coach_days WHERE day=?", today)[0]["hours"] == 2.5, "bulk keeps existing day")
    fut = q("amman", "SELECT id FROM coach_days WHERE day=?", iso(5))[0]["id"]
    post(a, f"{wk}/{fut}/delete")
    check(not q("amman", "SELECT 1 FROM coach_days WHERE id=?", fut), "admin deletes a day")
    # the coach confirms today
    pc, _ = portal_login("amman", c, "4821")
    page = get(pc, "/portal")
    check(b"Confirm my hours" in page.data and b"2.5 h" in page.data, "portal shows today's hours and the button")
    check(b'/attendance?group=' in page.data or b"No groups" in page.data, "groups block present")
    r = post(pc, "/portal/confirm")
    row = q("amman", "SELECT * FROM coach_days WHERE coach_id=? AND day=?", cid, today)[0]
    att = q("amman", "SELECT method FROM coach_attendance WHERE coach_id=? AND session_date=?", cid, today)
    check(row["confirmed_hours"] == 2.5 and row["confirmed_at"], "scheduled hours confirmed")
    check(att and att[0]["method"] == "portal", "check-in row with method portal")
    post(pc, "/portal/confirm", {"hours": "1"})
    check(q("amman", "SELECT confirmed_hours h FROM coach_days WHERE id=?", row["id"])[0]["h"] == 2.5, "confirm is one-shot")
    check(b"Confirmed: 2.5" in get(pc, "/portal").data, "portal shows the confirmation")
    check(q("amman", "SELECT 1 FROM coach_days WHERE day=? AND confirmed_at IS NULL", iso(1)), "other days stay unconfirmed")
    post(a, wk + "/save", {"week": today})        # clearing a confirmed day does not erase pay history
    check(q("amman", "SELECT 1 FROM coach_days WHERE id=?", row["id"]), "confirmed day is kept")
    r = post(a, f"{wk}/{row['id']}/delete")
    check(q("amman", "SELECT 1 FROM coach_days WHERE id=?", row["id"]), "confirmed day cannot be deleted")
    # last 14 days list, unconfirmed shown to admin
    q("amman", "INSERT INTO coach_days (coach_id, day, start_time, end_time, hours, confirmed_at, confirmed_hours) "
      "VALUES (?,?,?,?,?,?,?)", cid, iso(-3), "10:00", "12:00", 2, iso(-3) + "T12:00:00", 1.5)
    q("amman", "INSERT INTO coach_days (coach_id, day, start_time, end_time, hours) VALUES (?,?,?,?,?)",
      cid, iso(-1), "10:00", "13:00", 3)
    page = get(pc, "/portal").get_data(as_text=True)
    check("1.5 h" in page and "not confirmed" in page, "last 14 days list")
    fin = get(a, "/finance").get_data(as_text=True)
    check("unconfirmed" in fin and "Per hour" in fin, "finance shows unconfirmed hours and hour type")
    check("unconfirmed" in get(a, "/coaches").get_data(as_text=True), "coach list shows unconfirmed")
    check("unconfirmed" in get(a, f"/coaches/{cid}").get_data(as_text=True), "coach page shows unconfirmed")
    # adjusting: capped, needs a note
    c2 = mk_coach(a, "amman", "Coach Adj", stype="hour", amount="4", pin="5555")
    pc2, _ = portal_login("amman", c2, "5555")
    check("e=nohours" in post(pc2, "/portal/confirm").headers["Location"], "no hours set, nothing to confirm")
    q("amman", "INSERT INTO coach_days (coach_id, day, start_time, end_time, hours) VALUES (?,?,?,?,?)",
      c2["id"], today, "10:00", "12:00", 2)
    check("e=hours" in post(pc2, "/portal/confirm", {"hours": "5"}).headers["Location"], "over the cap refused")
    check("e=hours" in post(pc2, "/portal/confirm", {"hours": "0"}).headers["Location"], "zero refused")
    check("e=note" in post(pc2, "/portal/confirm", {"hours": "3"}).headers["Location"], "different hours need a note")
    post(pc2, "/portal/confirm", {"hours": "3", "note": "stayed late"})
    r2 = q("amman", "SELECT * FROM coach_days WHERE coach_id=?", c2["id"])[0]
    check(r2["confirmed_hours"] == 3 and r2["note"] == "stayed late", "adjusted hours with note")
    # a session coach: the portal confirmation counts as a session
    c3 = mk_coach(a, "amman", "Coach Sess", stype="session", amount="10", pin="6666")
    q("amman", "INSERT INTO coach_days (coach_id, day, start_time, end_time, hours) VALUES (?,?,?,?,?)",
      c3["id"], today, "10:00", "12:00", 2)
    pc3, _ = portal_login("amman", c3, "6666")
    post(pc3, "/portal/confirm")
    with db.use_academy("amman"):
        con = db.get_db()
        check(db.coach_month_sessions(con, c3["id"], today[:7]) == 1, "portal check-in counts as a session")
        con.close()
    return "GATE_HOURS_OK"


def gate_pay():
    a = login("amman")
    h = mk_coach(a, "amman", "Pay Hour", stype="hour", amount="5")
    s = mk_coach(a, "amman", "Pay Session", stype="session", amount="10")
    m = mk_coach(a, "amman", "Pay Monthly", stype="monthly", amount="300")
    first = T.replace(day=1)
    pm = (first - timedelta(days=1))
    month = pm.strftime("%Y-%m")
    q("amman", "UPDATE coaches SET join_date='2020-01-01'")
    for d, conf in ((1, 4.0), (2, 2.5), (3, None)):
        day = f"{month}-{d:02d}"
        q("amman", "INSERT INTO coach_days (coach_id, day, start_time, end_time, hours, confirmed_at, confirmed_hours) "
          "VALUES (?,?,?,?,?,?,?)", h["id"], day, "09:00", "13:00", 4, day + "T13:00:00" if conf else None, conf)
        q("amman", "INSERT INTO coach_days (coach_id, day, start_time, end_time, hours, confirmed_at, confirmed_hours) "
          "VALUES (?,?,?,?,?,?,?)", m["id"], day, "09:00", "13:00", 4, day + "T13:00:00", 4)   # irrelevant to monthly pay
    for d in (1, 2):
        q("amman", "INSERT INTO coach_attendance (coach_id, session_date, method) VALUES (?,?,'qr')", s["id"], f"{month}-{d:02d}")
    with db.use_academy("amman"):
        con = db.get_db()
        rows = {r["name"]: r for r in con.execute("SELECT * FROM coaches").fetchall()}
        check(db.coach_month_cost(con, rows["Pay Hour"], month) == 32.5, "hour: confirmed hours x rate only")
        check(db.coach_month_cost(con, rows["Pay Session"], month) == 20, "session: unchanged")
        check(db.coach_month_cost(con, rows["Pay Monthly"], month) == 300, "monthly: unchanged")
        check(db.coach_unconfirmed_hours(con, h["id"], month) == 4, "unconfirmed hours reported")
        check(db.coach_month_hours(con, h["id"], month) == 6.5, "confirmed hours summed")
        st = db.salary_status(con, rows["Pay Hour"], month)
        check(st["due"] == 32.5 and st["state"] == "due", "salary status for hour coach")
        check(db.coach_month_cost(con, rows["Pay Hour"], first.strftime("%Y-%m")) == 0, "no hours, no pay")
        st = db.get_settings(); st["salary_tracking_from"] = month; db.save_settings(st)
        un = db.salaries_unpaid(con)
        check(any(r["name"] == "Pay Hour" and r["month"] == month and r["left"] == 32.5 for r in un["rows"]),
              "unpaid list includes the hour coach")
        con.close()
    # paying the hour coach reaches a paid state
    post(a, f"/coaches/{h['id']}/pay", {"month": month, "amount": "32.5"})
    with db.use_academy("amman"):
        con = db.get_db()
        check(db.salary_status(con, db.get_db().execute("SELECT * FROM coaches WHERE id=?", (h["id"],)).fetchone(), month)["state"] == "paid",
              "hour coach can be paid")
        con.close()
    check(get(a, f"/finance?month={month}").status_code == 200, "finance page renders for the hour month")
    check(get(a, f"/reports/month?month={month}").status_code == 200, "month report renders")
    return "GATE_PAY_OK"


if __name__ == "__main__":
    main({"link": gate_link, "lock": gate_lock, "hours": gate_hours, "pay": gate_pay})
