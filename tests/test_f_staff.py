# -*- coding: utf-8 -*-
"""Staff accounts: each role reaches only its own pages, money and the other academy never leak."""
import os
import re
from datetime import date
from pathlib import Path

from harness import *
import feat_staff  # noqa: E402

PW = "sesame-99"
PRICE = 73.37          # a price that appears nowhere else: finding it on a screen means money leaked
AMMAN_KID = "Zaidan Ammanonly Kid"
WOLVES_KID = "Qusai Wolvesonly Kid"


def _account(kind, academy="wolves", user=None):
    user = user or kind
    with db.use_academy("amman"):
        con = db.get_db()
        con.execute("INSERT INTO staff (username,name,kind,academy,pass_hash,created_at) VALUES (?,?,?,?,?,?)",
                    (user, user.title(), kind, academy, feat_staff.generate_password_hash(PW), "2026-01-01"))
        con.commit()
        con.close()


def _signin(user, pw=PW):
    c = appmod.app.test_client()
    r = post(c, "/staff/login", {"username": user, "password": pw})
    assert r.status_code == 302, f"staff login {user}: {r.status_code}"
    return c


def _seed():
    ids = {}
    for slug, name in (("amman", AMMAN_KID), ("wolves", WOLVES_KID)):
        with db.use_academy(slug):
            con = db.get_db()
            if not con.execute("SELECT 1 FROM groups").fetchone():
                con.execute("INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot) "
                            "VALUES ('أ','Group A',5,99,'mixed','','')")
                con.commit()
            gid = con.execute("SELECT id FROM groups LIMIT 1").fetchone()["id"]
            pid = new_player(con, name, gid=gid, guardian_phone="0791234567")
            db.create_subscription(con, pid, iso(-3), price=PRICE, sessions_total=12, method="cash")
            ids[slug] = (pid, gid)
            con.close()
    return ids


def _every_route():
    for rule in appmod.app.url_map.iter_rules():
        url = rule.rule
        for arg in rule.arguments:
            url = re.sub(r"<(?:\w+:)?%s>" % arg, "amman" if arg == "academy" else "1", url)
        for m in rule.methods & {"GET", "POST"}:
            yield rule.endpoint, m, url


def _req(c, method, url):
    return (get if method == "GET" else post)(c, url)


def gate_matrix():
    _seed()
    for kind in ("finance", "players", "trials"):
        _account(kind)
    for kind in ("finance", "players", "trials"):
        allow = feat_staff.ALLOW[kind] | feat_staff.COMMON
        for ep, method, url in _every_route():
            if ep in allow:
                continue
            c = _signin(kind)          # fresh each time: /logout and friends must not mask later routes
            r = _req(c, method, url)
            blocked = r.status_code == 403 or (r.status_code == 302 and method == "GET"
                                               and r.headers["Location"].endswith(_home(kind)))
            check(blocked, f"{kind} reached {method} {url} ({ep}) -> {r.status_code}")
            with db.use_academy("amman"):
                con = db.get_db()
                con.execute("DELETE FROM login_attempts")
                con.commit()
                con.close()
        c = _signin(kind)
        r = get(c, "/")
        check(r.status_code == 302 and r.headers["Location"].endswith(_home(kind)), f"{kind} home")
        check(get(c, _home(kind)).status_code == 200, f"{kind} landing page opens")
    return "GATE_MATRIX_OK"


def _home(kind):
    return {"finance": "/money", "players": "/players", "trials": "/staff/trials"}[kind]


def gate_coaches():
    """The players account runs the coaches, and never sees or changes what they are paid."""
    _seed()
    for kind in ("finance", "players", "trials"):
        _account(kind)
    with db.use_academy("wolves"):
        con = db.get_db()
        con.execute("INSERT INTO coaches (name,code,phone,salary_type,salary_amount,active) "
                    "VALUES ('Coach Sami','55667','0791234567','monthly',437.5,1)")
        con.commit()
        cid = con.execute("SELECT id FROM coaches WHERE name='Coach Sami'").fetchone()["id"]
        con.close()

    def coach(name="Coach Sami"):
        with db.use_academy("wolves"):
            con = db.get_db()
            r = con.execute("SELECT * FROM coaches WHERE name=?", (name,)).fetchone()
            con.close()
        return r

    c = _signin("players")
    for url in ("/coaches", f"/coaches/{cid}", f"/coaches/{cid}/hours", "/coaches/checkin", "/api/coaches"):
        r = get(c, url)
        text = r.get_data(as_text=True)
        check(r.status_code == 200, f"players {url} -> {r.status_code}")
        check("437" not in text and "salary_amount" not in text, f"players {url} shows the salary")
    check('href="/coaches"' in get(c, "/players").get_data(as_text=True), "coaches in the menu")
    r = post(c, "/coaches/save", {"id": cid, "name": "Coach Sami", "phone": "0790000000", "active": "on",
                                  "code": "55667", "salary_type": "hour", "salary_amount": "1", "back": "/coaches"})
    row = coach()
    check(r.status_code == 302 and row["phone"] == "0790000000", "players edits a coach")
    check(row["salary_amount"] == 437.5 and row["salary_type"] == "monthly", "salary untouched by players")
    post(c, "/coaches/save", {"name": "Coach New", "active": "on", "salary_amount": "900", "back": "/coaches"})
    check(coach("Coach New")["salary_amount"] == 0, "players cannot set a salary on a new coach")
    check(post(c, f"/coaches/{cid}/portal/pin", {"pin": "4821"}).status_code == 302 and coach()["portal_pin_hash"],
          "players sets the coach PIN")
    check(c.post(f"/coaches/{cid}/present", json={}, environ_base=REMOTE).status_code == 200, "coach marked present")
    check(post(c, f"/coaches/{cid}/pay", {"amount": "5"}).status_code == 403, "players cannot pay a coach")
    check(post(c, f"/coaches/{cid}/delete", {}).status_code == 403, "players cannot delete a coach")
    r = c.post("/api/assistant", json={"q": "how do i add a coach"}, environ_base=REMOTE).get_json()
    check(r["links"] and r["links"][0]["href"] == "/coaches", "Wolfie points at coaches")
    r = c.post("/api/assistant", json={"q": "وين ساعات المدرب"}, environ_base=REMOTE).get_json()
    check(r["links"] and r["links"][0]["href"] == "/coaches", "Wolfie points at coaches (Arabic)")
    with db.use_academy("wolves"):
        pin = str(db.get_settings()["admin_pin"])
    r = post(c, "/coaches/save", {"id": cid, "name": "Coach Sami", "active": "on", "code": pin, "back": "/coaches"})
    check("code_error" not in r.headers["Location"] and coach()["code"] == "55667", "players cannot probe the admin PIN")
    check('name="code"' not in get(c, f"/coaches/{cid}").get_data(as_text=True), "no code field for players")
    with db.use_academy("wolves"):
        con = db.get_db()
        con.execute("INSERT INTO events (date,title,kind,amount) VALUES ('2099-01-01','Cup','other',612.5)")
        con.commit()
        con.close()
    k = appmod.app.test_client()
    post(k, "/login?code=1", {"pin": "55667", "academy": "wolves"})
    r = get(k, "/events")
    check(r.status_code == 200 and "Cup" in r.get_data(as_text=True), "coach sees the schedule")
    check("612" not in r.get_data(as_text=True), "coach sees no event money")
    check(post(c, f"/coaches/{cid}/hours/save", {"week": "2026-12-20", "start_2026-12-21": "16:00",
                                                 "end_2026-12-21": "18:00"}).status_code == 302, "players edits hours")
    with db.use_academy("amman"):
        con = db.get_db()
        logged = {r["endpoint"] for r in con.execute("SELECT endpoint FROM staff_log").fetchall()}
        con.close()
    check({"coach_hours_save", "coach_present", "coaches_save"} <= logged, f"coach edits are logged: {logged}")
    for kind in ("finance", "trials"):
        check(get(_signin(kind), "/coaches").status_code == 302, f"{kind} has no coaches page")
    page = get(c, "/players").get_data(as_text=True)
    check('<textarea id="chatInput"' in page, "chat box wraps what is typed")
    check(".chat-body > * { flex-shrink:0; }" in page, "a long answer scrolls instead of being squeezed")
    check('wolfie-btn' in page and 'aria-label="Your AI assistant"' in page and "wolfie-fab" not in page, "Wolfie is a docked logo button")
    return "GATE_COACHES_OK"


def gate_playerlist():
    """Renewal is only nagged where it applies, and a missing group leaves no stray dash."""
    _seed()
    _account("players")
    with db.use_academy("wolves"):
        con = db.get_db()
        for name, status in (("Gone Person Outside", "left"), ("Ring Person Back", "callback")):
            con.execute("INSERT INTO players (full_name,status,school,trial_used,join_date) VALUES (?,?,'IAS',1,'2026-01-01')",
                        (name, status))
        con.commit()
        con.close()
    c = _signin("players")
    for name in ("Gone Person", "Ring Person"):
        text = get(c, "/players?q=" + name.replace(" ", "+")).get_data(as_text=True)
        check(name in text and "needs renewal" not in text, f"{name}: no renewal nag")
        check("IAS · -" not in text, f"{name}: no dash for a missing group")
    return "GATE_PLAYERLIST_OK"


def gate_money_and_academy():
    ids = _seed()
    wid, wgid = ids["wolves"]
    for kind in ("finance", "players", "trials"):
        _account(kind)
    money = "73.37"
    pages = {"players": ["/players", "/players?status=noprice", f"/players/{wid}", f"/players/{wid}/edit",
                         "/players/new", "/groups", "/attendance", f"/api/attendance?group={wgid}",
                         "/api/players/brief", f"/api/groups/{wgid}/members"],
             "trials": ["/staff/trials", "/attendance", f"/api/attendance?group={wgid}", "/intake"],
             "finance": ["/finance", "/payments", "/renewals", "/analytics", "/reports", "/players", f"/players/{wid}"]}
    for kind, urls in pages.items():
        c = _signin(kind)
        for u in urls:
            r = get(c, u)
            text = r.get_data(as_text=True)
            check(r.status_code == 200, f"{kind} {u} -> {r.status_code}")
            if u != "/staff/trials":
                check(AMMAN_KID not in text, f"{kind} {u} shows an Amman player")
            if kind != "finance":
                check(money not in text, f"{kind} {u} shows a price")
    c = _signin("finance")
    check(money in get(c, f"/players/{wid}").get_data(as_text=True), "finance sees the price")
    # a new player by the players role never creates money, whatever is posted
    c = _signin("players")
    r = post(c, "/players/new", {"first_name": "Nour", "middle_name": "Sami", "last_name": "Test", "gender": "M",
                                 "group_id": str(wgid), "create_sub": "1", "sub_price": "99", "sub_paid": "99",
                                 "source": "friend"})
    check(r.status_code == 302, f"players add -> {r.status_code}")
    with db.use_academy("wolves"):
        con = db.get_db()
        row = con.execute("SELECT id, added_by FROM players WHERE full_name LIKE 'Nour%'").fetchone()
        check(row is not None, "player saved in the staff member's academy")
        check(row and not con.execute("SELECT 1 FROM subscriptions WHERE player_id=?", (row["id"],)).fetchone(),
              "no subscription created by a no-money role")
        con.close()
    return "GATE_MONEY_OK"


def gate_trials():
    _seed()
    _account("trials", "amman")
    c = _signin("trials")
    for slug, nm in (("amman", "Amtrial"), ("wolves", "Wotrial")):
        r = post(c, "/intake/add", {"academy": slug, "kind": "player", "first_name": nm, "middle_name": "A",
                                    "last_name": "Kid", "phone": "0790000000", "source": "friend"})
        check(r.status_code == 200 and r.get_json()["kind"] == "trial", f"trial add {slug}: {r.status_code}")
    text = get(c, "/staff/trials").get_data(as_text=True)
    check("Amtrial" in text and "Wotrial" in text, "both academies listed")
    with db.use_academy("wolves"):
        con = db.get_db()
        tid = con.execute("SELECT id FROM players WHERE full_name LIKE 'Wotrial%'").fetchone()["id"]
        paid = con.execute("SELECT id FROM players WHERE full_name=?", (WOLVES_KID,)).fetchone()["id"]
        con.close()
    post(c, f"/staff/trials/wolves/{tid}/decline")
    post(c, f"/staff/trials/wolves/{paid}/decline")
    with db.use_academy("wolves"):
        con = db.get_db()
        st = {r["id"]: r["status"] for r in con.execute("SELECT id, status FROM players").fetchall()}
        con.close()
        check(st[tid] == "left" and st[paid] == "active", "decline touches trials only")
    return "GATE_TRIALS_OK"


def gate_accounts():
    _seed()
    admin = login("amman")
    base = {"username": "rana", "name": "Rana", "kind": "players", "academy": "amman", "password": PW}
    check(post(admin, "/staff/save", base).status_code == 302, "PIN admin creates own-academy account")
    with db.use_academy("wolves"):
        wpin = db.get_settings()["admin_pin"]
    for bad in ({"username": "boss", "kind": "owner"}, {"username": "wf", "academy": "wolves"},
                {"username": "tr", "kind": "trials"}):
        check(post(admin, "/staff/save", {**base, **bad}).status_code == 400, f"refused without other PIN {bad}")
    post(admin, "/login", {"academy": "wolves", "pin": "999999"})
    check(post(admin, "/staff/save", {**base, "username": "boss", "kind": "owner"}).status_code == 400, "a wrong PIN adds nothing")
    both = login("amman")
    check(post(both, "/login", {"academy": "wolves", "pin": wpin}).status_code == 302, "second PIN")
    check(post(both, "/staff/save", {**base, "username": "Boss", "name": "", "kind": "owner"}).status_code == 302,
          "owner with both PINs, any case, no display name")
    with db.use_academy("amman"):
        con = db.get_db()
        rows = {r["username"]: dict(r) for r in con.execute("SELECT * FROM staff").fetchall()}
        con.close()
    check(set(rows) == {"rana", "boss"} and PW not in rows["rana"]["pass_hash"], "stored hashed")
    # one-academy admin cannot edit the owner, nor promote their own staff
    check(post(admin, "/staff/save", {**base, "id": rows["boss"]["id"], "name": "x"}).status_code == 400, "no demote")
    check(post(admin, "/staff/save", {**base, "id": rows["rana"]["id"], "kind": "owner",
                                      "active": "1"}).status_code == 400, "no promote")
    rana = _signin("rana")
    check(get(rana, "/staff").status_code != 200, "staff cannot manage accounts")
    post(rana, "/staff/me", {"name": "Rana K"})
    check("Rana K" in get(rana, "/staff/me").get_data(as_text=True), "own display name")
    post(rana, "/staff/me", {"name": "Rana K", "kind": "owner"})
    check(get(rana, "/finance").status_code == 302, "role not self-editable")
    post(admin, "/staff/save", {**base, "id": rows["rana"]["id"], "password": ""})     # active unticked
    r = get(rana, "/players")
    check(r.status_code == 302 and "/login" in r.headers["Location"], "switched off = signed out at once")
    # owner: both academies, and the log shows what staff did
    boss = _signin("boss")
    check(AMMAN_KID in get(boss, "/players").get_data(as_text=True), "owner home academy")
    post(boss, "/staff/switch/wolves")
    text = get(boss, "/players").get_data(as_text=True)
    check(WOLVES_KID in text and AMMAN_KID not in text, "owner switched academy")
    log = get(boss, "/staff/log")
    check(log.status_code == 200 and "name: Rana -&gt; Rana K" in log.get_data(as_text=True), "log has the change")
    with db.use_academy("wolves"):
        con = db.get_db()
        check(con.execute("SELECT COUNT(*) c FROM staff").fetchone()["c"] == 0, "wolves holds no accounts")
        con.close()
    for _ in range(25):
        r = post(appmod.app.test_client(), "/staff/login", {"username": "boss", "password": "nope-nope"})
    check(r.status_code == 429, "guessing is throttled")
    with db.use_academy("amman"):
        apin = db.get_settings()["admin_pin"]
    r = post(appmod.app.test_client(), "/login?code=1", {"academy": "amman", "pin": apin})
    check(r.status_code != 429, "staff guessing never locks the code box")
    return "GATE_ACCOUNTS_OK"


def gate_wolfie():
    ids = _seed()
    for kind in ("finance", "players", "trials"):
        _account(kind)
    questions = ["who owes money", "cash in the box", "revenue this month", "best month", "salaries due",
                 "who needs renewal", "today summary", "مين عليه مصاري", "قديش دخل هالشهر", WOLVES_KID,
                 "how do i record a payment", "how do i add a player", "create group Falcons", "how many trials",
                 "how many players left", "Group A group info", "frozen players", "who was absent today"]

    def answers(user):
        c = _signin(user)
        out = {}
        for q in questions:
            r = c.post("/api/assistant", json={"q": q}, environ_base=REMOTE)
            check(r.status_code == 200, f"{user} ask {q!r} -> {r.status_code}")
            out[q] = r.get_data(as_text=True) if r.status_code != 200 else str(r.get_json())
        return c, out

    for kind in ("players", "trials"):
        c, a = answers(kind)
        for q, text in a.items():
            check("73.37" not in text and " JD" not in text and "دينار" not in text, f"{kind} money leak on {q!r}: {text[:150]}")
            check(AMMAN_KID not in text, f"{kind} academy leak on {q!r}")
    _, a = answers("players")
    check("'confirm'" in a["create group Falcons"] and "/players/new" in a["how do i add a player"], "players actions")
    c, a = answers("finance")
    check("/players/new" not in a["how do i add a player"] and "'confirm'" not in a["create group Falcons"],
          "finance gets no editing help")
    r = c.post("/api/assistant/act", json={"action": "create_group", "name": "Falcons"}, environ_base=REMOTE)
    check(r.status_code == 403, f"finance create group -> {r.status_code}")
    c = _signin("players")
    r = c.post("/api/assistant/act", json={"action": "create_group", "name": "Falcons"}, environ_base=REMOTE)
    check(r.status_code == 200 and "links" in r.get_json(), "players creates the group")
    with db.use_academy("wolves"):
        con = db.get_db()
        check(con.execute("SELECT COUNT(*) c FROM groups WHERE name_en='Falcons'").fetchone()["c"] == 1, "one group")
        con.close()
    for q in ("how many players are without a package", "how many players have 1 session left"):
        r = c.post("/api/assistant", json={"q": q}, environ_base=REMOTE).get_json()
        check("Players out" not in r["text"], f"wrong count answer for {q!r}: {r['text']}")
    r = c.post("/api/assistant", json={"q": "how do i add a player to a group"}, environ_base=REMOTE).get_json()
    check(r["links"][0]["href"] == "/players", "add player to group points at players")
    r = login("wolves").post("/api/assistant", json={"q": "how many trials"}, environ_base=REMOTE).get_json()
    check("Amman" not in r["text"], f"PIN admin sees the other academy: {r['text']}")
    _account("owner")
    o = _signin("owner")
    for slug in db.ACADEMIES:
        check(o.get(f"/intake/groups?academy={slug}", environ_base=REMOTE).status_code == 200, f"owner intake {slug}")
    t = _signin("trials")
    check('name="kind" value="trial"' in t.get("/intake", environ_base=REMOTE).get_data(as_text=True), "staff intake is trial only")
    r = t.post("/api/assistant", json={"q": WOLVES_KID}, environ_base=REMOTE).get_json()
    check(not r["rows"], "trials cannot look players up")
    p = _signin("players")
    for bad in ("admin", "Owner"):
        r = p.post("/staff/me", data={"name": bad}, environ_base=REMOTE)
        check(r.status_code == 400, f"taken name {bad!r} -> {r.status_code}")
    return "GATE_WOLFIE_OK"


def gate_links():
    _seed()
    admin, anon = login("amman"), appmod.app.test_client()

    def row(user):
        with db.use_academy("amman"):
            con = db.get_db()
            try:
                return dict(con.execute("SELECT * FROM staff WHERE username=?", (user,)).fetchone())
            finally:
                con.close()

    def sql(q, *a):
        with db.use_academy("amman"):
            con = db.get_db()
            con.execute(q, a)
            con.commit()
            con.close()

    def token(resp):
        m = re.search(r"/staff/setup#([A-Za-z0-9_-]{20,})", resp.get_data(as_text=True))
        check(resp.status_code == 200 and m, f"a link is shown ({resp.status_code})")
        check("no-store" in resp.headers.get("Cache-Control", ""), "link page is not cached")
        return m.group(1) if m else ""

    def use(tok, pw="Fresh-pass-1", again=None):
        sql("DELETE FROM login_attempts")
        return post(anon, "/staff/setup", {"token": tok, "password": pw, "confirm": pw if again is None else again})

    base = {"username": "rana", "name": "Rana", "kind": "players", "academy": "amman"}
    tok = token(post(admin, "/staff/save", base))
    for _ in range(8):
        post(anon, "/staff/setup", {"token": tok, "password": "Aaaaaa1", "confirm": "Bbbbbb1"})
    check(post(anon, "/staff/setup", {"token": "x" * 40, "password": "Aaaaaa1", "confirm": "Aaaaaa1"}).status_code == 400,
          "typos do not lock setup")
    check(row("rana")["pass_hash"] == "" and tok not in str(row("rana")), "no password, only a hash of the link")
    for pw in ("", "x", "nope-nope"):
        sql("DELETE FROM login_attempts")
        check(post(anon, "/staff/login", {"username": "rana", "password": pw}).status_code == 200, f"no login with {pw!r}")
    check(get(anon, "/staff/setup").status_code == 200, "setup page opens without signing in")
    check(use(tok, "abc").status_code == 400, "short password")
    check(use(tok, again="Other-pass-1").status_code == 400, "passwords must match")
    r = use(tok)
    check(r.status_code == 200 and "rana" in r.get_data(as_text=True), "password set, username shown")
    check(use(tok, "Second-pass-1").status_code == 400, "single use")
    with db.use_academy("amman"):
        con = db.get_db()
        check(con.execute("SELECT academy FROM staff_log WHERE endpoint='staff_setup'").fetchone()["academy"] == "amman",
              "setup logged under the account's academy")
        con.close()
    _signin("rana", "Fresh-pass-1")

    old = token(post(admin, "/staff/link", {**base, "id": row("rana")["id"], "active": "1"}))
    new = token(post(admin, "/staff/link", {**base, "id": row("rana")["id"], "active": "1"}))
    check(use(old).status_code == 400, "a new link cancels the old one")
    sql("UPDATE staff SET setup_expires='2020-01-01T00:00:00' WHERE username='rana'")
    check(use(new).status_code == 400, "expired link")
    new = token(post(admin, "/staff/link", {**base, "id": row("rana")["id"], "active": "1"}))
    post(admin, "/staff/save", {**base, "id": row("rana")["id"]})               # switched off
    check(use(new).status_code == 400, "no link for a switched-off account")
    post(admin, "/staff/save", {**base, "id": row("rana")["id"], "active": "1"})
    new = token(post(admin, "/staff/link", {**base, "id": row("rana")["id"], "active": "1"}))
    post(admin, "/staff/save", {**base, "id": row("rana")["id"], "kind": "finance", "active": "1"})
    check(use(new).status_code == 400, "changing the role cancels the pending link")

    with db.use_academy("wolves"):
        wpin = db.get_settings()["admin_pin"]
    boss = {"username": "boss", "name": "Boss", "kind": "owner", "academy": "amman"}
    check(post(admin, "/staff/save", boss).status_code == 400, "owner needs the other PIN")
    both = login("amman")
    post(both, "/login", {"academy": "wolves", "pin": wpin})
    btok = token(post(both, "/staff/save", boss))
    check(post(admin, "/staff/link", {**boss, "id": row("boss")["id"], "active": "1"}).status_code == 400,
          "owner link needs the other PIN")
    post(admin, "/staff/link", {"id": row("boss")["id"], "name": "Boss", "kind": "players", "academy": "amman",
                                "active": "1"})
    check(row("boss")["kind"] == "owner", "the link button never edits the account")
    check(use(btok).status_code == 200, "a refused request leaves the link alone")
    staffer = _signin("rana", "Fresh-pass-1")
    check(post(staffer, "/staff/link", {"id": row("boss")["id"]}).status_code != 200, "staff cannot make links")

    a, b = _signin("rana", "Fresh-pass-1"), _signin("rana", "Fresh-pass-1")

    def change(cur, pw, again=None):
        sql("DELETE FROM login_attempts")
        return post(a, "/staff/password", {"current": cur, "password": pw, "confirm": pw if again is None else again})

    check(change("wrong-one", "Changed-pass-1").status_code == 400, "current password required")
    check(change("Fresh-pass-1", "abc").status_code == 400, "six characters")
    check(change("Fresh-pass-1", "Changed-pass-1", "Changed-pass-2").status_code == 400, "confirm")
    check(change("Fresh-pass-1", "Changed-pass-1").status_code == 200, "changed")
    check(get(a, "/staff/me").status_code == 200, "stays signed in here")
    check(get(b, "/staff/me").status_code == 302, "signed out everywhere else")
    _signin("rana", "Changed-pass-1")
    codes = [post(a, "/staff/password", {"current": "no-no-no", "password": "Zzzzzz1", "confirm": "Zzzzzz1"}).status_code
             for _ in range(25)]
    check(429 in codes, "current password guessing is throttled")
    with db.use_academy("amman"):
        con = db.get_db()
        log = " ".join(str(dict(r)) for r in con.execute("SELECT * FROM staff_log").fetchall())
        con.close()
    check(not any(t in log for t in (tok, new, btok)) and "Changed-pass-1" not in log, "no secrets in the log")
    return "GATE_LINKS_OK"


def gate_wolvesonly():
    """Finance and players accounts made for Wolves have no way into Amman; only owners and trials cross."""
    _seed()
    for kind in ("finance", "players"):
        _account(kind)
        c = _signin(kind)
        post(c, "/staff/switch/amman")
        for r in (get(c, "/staff/trials"), get(c, "/intake/groups?academy=amman"),
                  post(c, "/intake/add", {"academy": "amman", "kind": "trial", "first_name": "A", "middle_name": "B",
                                          "last_name": "C", "phone": "0790000000"})):
            check(r.status_code in (302, 403, 404) and AMMAN_KID not in r.get_data(as_text=True),
                  f"{kind} reached Amman: {r.status_code}")
        page = get(c, "/players").get_data(as_text=True)
        check(WOLVES_KID in page and AMMAN_KID not in page, f"{kind} stays in Wolves")
    return "GATE_WOLVESONLY_OK"


def gate_forms():
    """Add account is username + password; every format check says its format."""
    admin = login("wolves")
    page = get(admin, "/staff").get_data(as_text=True)
    check("other_pin" not in page and "pattern=" not in page and 'autocomplete="new-password"' in page, "plain add form")
    r = post(admin, "/staff/save", {"username": "Ya nal", "kind": "players", "academy": "wolves"})
    body = r.get_data(as_text=True)
    check(r.status_code == 400 and "3-30 English letters" in body and 'value="Ya nal"' in body, "format said, typing kept")
    check(post(admin, "/staff/save", {"username": "Yanal", "kind": "players", "academy": "wolves"}).status_code == 200,
          "capitals accepted")
    with db.use_academy("amman"):
        con = db.get_db()
        check(con.execute("SELECT name FROM staff WHERE username='yanal'").fetchone()["name"] == "Yanal", "stored lowercase")
        con.close()
    for f in Path(appmod.app.root_path, "templates").glob("*.html"):
        for tag in re.findall(r"<input[^>]*?(?:pattern=|minlength=)(?:\{\{.*?\}\}|[^>])*>", f.read_text(encoding="utf-8"), re.S):
            if "username" not in tag:
                check("data-format" in tag, f"{f.name} field without a format message: {tag[:90]}")
    trial = {"academy": "amman", "kind": "trial", "first_name": "Crossing", "middle_name": "From", "last_name": "Wolves",
             "phone": "0795550001"}
    _account("trials")
    check(post(_signin("trials"), "/intake/add", trial).status_code == 200, "Wolves trials account adds in Amman")
    am = login("amman")
    for url in ("/dashboard", "/players"):
        check("Crossing From Wolves" in get(am, url).get_data(as_text=True), f"Amman admin sees it on {url}")
    check("Crossing From Wolves" not in get(login("wolves"), "/players").get_data(as_text=True), "and Wolves does not")
    with db.use_academy("wolves"):
        wpin = db.get_settings()["admin_pin"]
    both = login("amman")
    post(both, "/login", {"academy": "wolves", "pin": wpin})
    log = get(both, "/staff/log").get_data(as_text=True)
    check("added trial" in log and "POST /intake/add" not in log and "GET /" not in log, "log reads as words")
    return "GATE_FORMS_OK"


def gate_moneyhome():
    """Finance: two buttons, one payment screen, expenses that reach the totals, Wolfie on every page."""
    ids = _seed()
    _account("finance")
    _account("players")
    c = _signin("finance")
    check(get(c, "/").headers["Location"].endswith("/money"), "finance lands on the two buttons")
    home = get(c, "/money").get_data(as_text=True)
    check('href="/money/pay"' in home and 'href="/money/expense"' in home and "wolfie-btn" in home, "buttons and Wolfie")
    check(WOLVES_KID in get(c, "/money/pay").get_data(as_text=True), "search knows the players")
    pid = ids["wolves"][0]
    form = get(c, f"/money/pay/{pid}").get_data(as_text=True)
    check(WOLVES_KID in form and 'id="pBank"' in form, "payment screen")
    r = c.post(f"/api/players/{pid}/pay", json={"amount": 20, "method": "cliq", "bank_amount": 19.8}, environ_base=REMOTE)
    check(r.status_code == 200, f"payment saves ({r.status_code})")
    month = date.today().strftime("%Y-%m")

    def other():
        with db.use_academy("wolves"):
            con = db.get_db()
            try:
                return db.finance(con, month)["other"]
            finally:
                con.close()

    form = get(c, f"/money/pay/{pid}").get_data(as_text=True)
    check('data-m="other"' in form, "other method kept")
    with db.use_academy("wolves"):
        con = db.get_db()
        kid = new_player(con, "No Package Kid")
        con.execute("INSERT INTO attendance (player_id,session_date,status,unpaid) VALUES (?,?,'present',1)", (kid, iso(-1)))
        con.commit()
        con.close()
    page = get(c, "/money/pay").get_data(as_text=True)
    check(re.search(r'"id": %d, "name": "No Package Kid", "owes": 0, "renew": true' % kid, page)
          or re.search(r'"id":%d[^}]*"owes":0[^}]*"renew":true' % kid, page), "no package is not an amount owed")
    form = get(c, f"/money/pay/{kid}").get_data(as_text=True)
    check(f'href="/players/{kid}#renew"' in form and "kept for this player" not in form, "sent to renew, not to pay")
    before = other()
    for bad in ({"amount": "0", "category": "water"}, {"amount": "x", "category": "water"},
                {"amount": "5", "category": "nope"}):
        check(post(c, "/money/expense", bad).status_code == 400, f"refused {bad}")
    check(post(c, "/money/expense", {"amount": "7.5", "category": "water", "note": "x"}).status_code == 302, "expense saved")
    check(round(other() - before, 2) == 7.5, f"expense is in the finance totals: {other() - before}")
    check(post(c, "/money/category", {"name": "Referee food"}).status_code == 403, "only admins add categories")
    admin = login("wolves")
    check(post(admin, "/money/category", {"name": "Snacks"}).status_code == 302, "admin adds a category")
    check("Snacks" in get(c, "/money/expense").get_data(as_text=True), "new category offered")
    check(get(_signin("players"), "/money").status_code == 302, "players staff have no money screens")
    check(f'href="/money/pay/{pid}"' in get(c, f"/players/{pid}").get_data(as_text=True), "profile uses the same screen")
    return "GATE_MONEYHOME_OK"


def gate_nopin():
    """Username and password replace the admin PIN once an owner has signed in; coach codes stay."""
    _seed()

    def pin_of(slug):
        with db.use_academy(slug):
            return db.get_settings()["admin_pin"]

    def try_pin(pin, url="/login", academy="wolves"):
        c = appmod.app.test_client()
        r = post(c, url, {"academy": academy, "pin": pin})
        return c, r

    old, r = try_pin(pin_of("wolves"))
    check(r.status_code == 302, "PIN works while there is no owner")
    _account("owner")
    check(try_pin(pin_of("wolves"))[1].status_code == 302, "PIN stays until the owner has really signed in")
    owner = _signin("owner")
    check(try_pin(pin_of("wolves"))[1].status_code == 200, "PIN refused once an owner signed in")
    check(get(old, "/dashboard").status_code == 302, "old PIN session is signed out")
    r = get(appmod.app.test_client(), "/login")
    check(r.status_code == 302 and r.headers["Location"].endswith("/staff/login"), "one login page")
    code = get(appmod.app.test_client(), "/login?code=1").get_data(as_text=True)
    check('name="pin"' in code, "coach code box kept")
    with db.use_academy("wolves"):
        con = db.get_db()
        con.execute("INSERT INTO coaches (name,code,active) VALUES ('Coach T','55667',1)")
        con.commit()
        con.close()
    check(try_pin("55667", "/login?code=1")[1].status_code == 302, "coach code still signs in")

    settings = get(owner, "/settings").get_data(as_text=True)
    check('name="admin_pin"' not in settings, "no admin PIN field")
    before = pin_of("wolves")
    post(owner, "/settings", {"academy_phone": "1"})
    check(pin_of("wolves") == before, "saving settings keeps the stored PIN")

    os.environ.pop("RECOVERY_PIN", None)
    check(try_pin("91827364", "/login?recover=1")[1].status_code == 200, "no recovery without the variable")
    os.environ["RECOVERY_PIN"] = "1234"
    check(try_pin("1234", "/login?recover=1")[1].status_code == 200, "a short recovery PIN is ignored")
    os.environ["RECOVERY_PIN"] = "91827364"
    check(try_pin("11111111", "/login?recover=1")[1].status_code == 200, "wrong recovery PIN")
    rec, r = try_pin("91827364", "/login?recover=1")
    check(r.status_code == 302 and get(rec, "/staff").status_code == 200, "recovery reaches the staff page")
    os.environ.pop("RECOVERY_PIN")
    check(get(rec, "/staff").status_code != 200, "recovery ends with the variable")
    return "GATE_NOPIN_OK"


main({"playerlist": gate_playerlist, "coaches": gate_coaches, "nopin": gate_nopin, "moneyhome": gate_moneyhome, "forms": gate_forms, "wolvesonly": gate_wolvesonly, "links": gate_links, "wolfie": gate_wolfie, "matrix": gate_matrix, "money": gate_money_and_academy, "trials": gate_trials, "accounts": gate_accounts})
