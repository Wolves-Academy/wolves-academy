# -*- coding: utf-8 -*-
"""Staff accounts: each person has their own login, a role, and an activity log.

Deny by default: a staff session reaches the endpoints listed for its role and nothing else
(security._guard calls gate() on every request). Owners act as admin in both academies.
The two tables live in the Amman (public) schema only; every query goes through _db()."""
import contextlib
import hashlib
import logging
import re
import secrets
import sys
from datetime import date, datetime, timedelta, timezone

from flask import abort, g, make_response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import database as db
import security

SCHEMA = """-- rev 1
CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, academy TEXT NOT NULL,
    pass_hash TEXT NOT NULL, active INTEGER DEFAULT 1, ver INTEGER DEFAULT 1,
    created_at TEXT, last_login TEXT, last_seen TEXT
);
CREATE TABLE IF NOT EXISTS staff_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_id INTEGER NOT NULL, at TEXT NOT NULL, academy TEXT DEFAULT '', method TEXT DEFAULT '',
    endpoint TEXT DEFAULT '', path TEXT DEFAULT '', status INTEGER DEFAULT 200, detail TEXT DEFAULT ''
);
"""

KINDS = ("finance", "players", "trials", "owner")
CROSS = ("owner", "trials")          # these two reach both academies
MIN_PASSWORD = 6
LINK_HOURS = 72

COMMON = {"static", "service_worker", "manifest", "set_lang", "healthz", "login", "logout", "home",
          "staff_login", "staff_me", "staff_password", "staff_setup", "api_assistant", "api_assistant_suggestions", "api_assistant_act"}
ATTENDANCE = {"attendance_page", "api_attendance_list", "api_players_brief", "api_attendance_add_existing",
              "api_attendance_add_player", "api_attendance_mark", "api_attendance_mark_all",
              "api_attendance_summary"}
ALLOW = {
    # money in and out; reads players, never edits or deletes them
    "finance": {"money_home", "money_pay", "money_pay_form", "money_expense", "finance_page", "payments_page", "payments_export", "receipt", "analytics_page", "reports_page",
                "reports_export", "report_month", "report_weekly", "report_trials", "renewals_page", "players_page", "player_card", "api_renew", "api_renew_info",
                "api_pay", "api_sub_preview", "payment_edit", "subscription_edit"},
    # players and groups; no money
    "players": ATTENDANCE | {"players_page", "player_card", "player_form", "api_suggest_group", "api_approve",
                             "api_freeze", "api_unfreeze", "groups_page", "groups_save", "api_group_members",
                             "api_group_remove", "makeup_book", "makeup_cancel", "makeup_keep",
                             # runs the coaches too; pay and delete stay with finance and the owners
                             "coaches_page", "coach_detail", "coaches_save", "coach_present", "api_coaches_day",
                             "coach_checkin_page", "api_checkin_qr", "coach_wa_checkin", "coach_hours_page",
                             "coach_hours_save", "coach_hours_bulk", "coach_hours_delete", "portal_set_pin",
                             "portal_new_link", "portal_unlock"},
    # trials in both academies, plus attendance in their own
    "trials": ATTENDANCE | {"staff_trials", "staff_trial_decline", "intake_page", "intake_groups", "intake_add"},
}
# what the activity log calls each thing, so it reads as words, not addresses
PAGES = {
    "dashboard": ("Dashboard", "الرئيسية"), "attendance_page": ("Attendance", "الحضور"), "players_page": ("Players", "اللاعبين"),
    "player_card": ("Player profile", "ملف لاعب"), "player_form": ("Player form", "نموذج لاعب"), "finance_page": ("Finance", "المالية"),
    "payments_page": ("Payments", "الدفعات"), "analytics_page": ("Insights", "التحليلات"), "reports_page": ("Reports", "التقارير"),
    "renewals_page": ("Renewals", "التجديدات"), "groups_page": ("Groups", "المجموعات"), "groups_save": ("Groups", "المجموعات"),
    "staff_trials": ("Trials", "التجارب"), "intake_page": ("Add trial", "إضافة تجربة"), "intake_add": ("Add trial", "إضافة تجربة"),
    "staff_login": ("Signed in", "دخل"), "logout": ("Signed out", "طلع"), "staff_me": ("Name and password", "الاسم وكلمة السر"),
    "staff_password": ("Password", "كلمة السر"), "staff_admin": ("Staff accounts", "حسابات الموظفين"),
    "staff_save": ("Staff accounts", "حسابات الموظفين"), "staff_link": ("Setup link", "رابط إعداد"),
    "staff_log_page": ("Activity log", "سجل النشاط"), "staff_switch": ("Switched academy", "بدّل الأكاديمية"),
    "api_attendance_mark": ("Marked attendance", "سجّل حضور"), "api_attendance_mark_all": ("Marked attendance", "سجّل حضور"),
    "api_pay": ("Recorded a payment", "سجّل دفعة"), "money_home": ("Money", "المصاري"),
    "money_pay": ("Record payment", "تسجيل دفعة"), "money_pay_form": ("Record payment", "تسجيل دفعة"),
    "money_expense": ("Add expense", "إضافة مصروف"), "api_renew": ("Renewed", "جدّد اشتراك"),
    "coaches_page": ("Coaches", "المدربين"), "coach_detail": ("Coach profile", "ملف مدرب"),
    "coaches_save": ("Saved a coach", "حفظ مدرب"), "coach_present": ("Coach attendance", "حضور مدرب"),
    "coach_hours_page": ("Coach hours", "ساعات المدرب"), "coach_hours_save": ("Saved coach hours", "حفظ ساعات مدرب"),
    "coach_hours_bulk": ("Saved coach hours", "حفظ ساعات مدرب"), "coach_hours_delete": ("Removed coach hours", "حذف ساعات مدرب"),
    "coach_checkin_page": ("Coach check-in", "تسجيل دخول المدربين"), "coach_wa_checkin": ("Sent check-in link", "بعت رابط دخول"),
    "portal_set_pin": ("Set a coach PIN", "حط رقم سري لمدرب"), "portal_new_link": ("New coach link", "رابط مدرب جديد"),
    "portal_unlock": ("Unlocked a coach", "فك قفل مدرب"),
}


def what(entry, lang):
    """One activity-log line in words; unknown actions keep their address so nothing is hidden."""
    if entry["detail"]:
        return entry["detail"]
    label = PAGES.get(entry["endpoint"])
    if not label:
        return f"{entry['method']} {entry['path']}"
    return label[1 if lang == "ar" else 0]


LANDING = {"finance": "money_home", "players": "players_page", "trials": "staff_trials", "owner": "dashboard"}


def _migrate(con):
    cols = db._columns(con, "staff")
    for col in ("setup_hash", "setup_expires"):        # one-time setup link: only its hash is kept
        if col not in cols:
            con.execute(f"ALTER TABLE staff ADD COLUMN {col} TEXT")


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _bad_password(pw, confirm):
    if not MIN_PASSWORD <= len(pw) <= 200:
        return "sf_err_pass"
    return "sf_err_match" if pw != confirm else None


@contextlib.contextmanager
def _db():
    with db.use_academy("amman"):
        con = db.get_db()
        try:
            yield con
        finally:
            con.close()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def me():
    """The signed-in staff row, or None. Read from the database once per request, so switching
    someone off or changing their role takes effect on their very next click."""
    if not session.get("staff_id"):
        return None
    if "staff_row" not in g:
        with _db() as con:
            row = con.execute("SELECT * FROM staff WHERE id=? AND active=1 AND ver=?",
                              (session.get("staff_id"), session.get("staff_ver"))).fetchone()
        g.staff_row = dict(row) if row else None
    return g.staff_row


def has_owner():
    """True once an owner has signed in with username and password: from then on the admin PIN is off.
    A password nobody has used yet does not count, so a typo cannot lock everyone out."""
    if "has_owner" not in g:
        with _db() as con:
            g.has_owner = con.execute("SELECT 1 FROM staff WHERE kind='owner' AND active=1 "
                                      "AND last_login IS NOT NULL").fetchone() is not None
    return g.has_owner


def allowed(endpoint, row=None):
    row = row or me()
    if not row:
        return False
    return row["kind"] == "owner" or endpoint in COMMON or endpoint in ALLOW.get(row["kind"], ())


def can(endpoint):
    """For templates: may the person looking at this page use that endpoint?"""
    if session.get("staff_id"):
        return allowed(endpoint)
    return endpoint not in ("staff_me", "staff_trials")    # shared PIN: one academy, no personal account


def _name_taken(name, own_id=None):
    """A display name is what attendance and the log show, so it cannot be someone else's."""
    low = name.casefold()
    if low in ("admin", "intake", "الإدارة", "الادارة"):
        return True
    with _db() as con:
        if any(r["name"].casefold() == low and r["id"] != own_id
               for r in con.execute("SELECT id, name FROM staff").fetchall()):
            return True
    for slug in db.ACADEMIES:
        with db.use_academy(slug):
            con = db.get_db()
            try:
                if any((r["name"] or "").casefold() == low for r in con.execute("SELECT name FROM coaches").fetchall()):
                    return True
            finally:
                con.close()
    return False


def sees_money():
    return can("api_pay")


def landing():
    row = me()
    return url_for(LANDING[row["kind"]] if row else "login")


def note(text):
    """Extra line for the activity log (what changed)."""
    if session.get("staff_id"):
        g.staff_note = (g.get("staff_note", "") + " " + text).strip()[:300]


def gate():
    """First thing on every request for a staff session: academy, then permission."""
    if not session.get("staff_id"):
        return None
    row = me()
    if not row:
        session.clear()
        db.set_academy("amman")
        return None                      # signed out: the page's own guard sends them to the login
    g.staff_log_id = row["id"]
    if row["kind"] != "owner":
        session["academy"] = row["academy"]       # only owners may look at the other academy
    db.set_academy(session.get("academy") if session.get("academy") in db.ACADEMIES else row["academy"])
    if request.endpoint and not allowed(request.endpoint, row):
        if request.path.startswith("/api/") or request.method != "GET":
            return {"error": "forbidden"}, 403
        g.staff_denied = True
        return redirect(landing())
    return None


def _log(resp):
    sid = g.get("staff_log_id")
    ep = request.endpoint
    if not sid or ep in (None, "static", "service_worker", "manifest", "healthz", "set_lang"):
        return resp
    writes = request.method not in ("GET", "HEAD", "OPTIONS")
    page = request.method == "GET" and not request.path.startswith(("/api/", "/intake/groups"))
    if not (writes or page or resp.status_code in (401, 403)) or ep == "api_assistant":
        return resp
    try:
        now = _now()
        with _db() as con:
            con.execute("INSERT INTO staff_log (staff_id,at,academy,method,endpoint,path,status,detail) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (sid, now, (request.view_args or {}).get("academy") or g.get("log_academy") or db_academy(), request.method, ep, request.path[:200],
                         403 if g.get("staff_denied") else resp.status_code, g.get("staff_note", "")))
            con.execute("UPDATE staff SET last_seen=? WHERE id=?", (now, sid))
            con.commit()
    except Exception:          # the action already happened: a logging failure must never turn it into an error
        logging.getLogger("staff").exception("activity log failed")
    return resp


def db_academy():
    return session.get("academy") if session.get("academy") in db.ACADEMIES else "amman"


def _clean_name(v):
    return " ".join(re.sub(r"[\x00-\x1f<>]", " ", v or "").split())[:40]


def _start_session(row):
    session.clear()
    session.update(role="staff", staff_id=row["id"], staff_ver=row["ver"], academy=row["academy"])
    session.permanent = True


def register(app):
    host = sys.modules[app.import_name]
    db.register_feature(SCHEMA, _migrate)
    app.after_request(_log)
    app.add_template_global(can, "can")
    app.add_template_global(sees_money, "sees_money")
    app.add_template_global(what, "log_line")
    dummy = generate_password_hash("no-such-user")

    @app.context_processor
    def _ctx():
        return {"staff": me()}

    @app.route("/staff/login", methods=["GET", "POST"])
    def staff_login():
        error = None
        if request.method == "POST":
            user = (request.form.get("username") or "").strip().lower()[:30]
            pw = request.form.get("password") or ""
            ip_key, user_key = "staff:" + security.client_ip(), "staffu:" + user
            if not (security.attempt("amman", ip_key) and security.attempt("amman", user_key)):
                error = host.translate(host.current_lang(), "too_many_tries")
                return render_template("staff_login.html", error=error), 429
            with _db() as con:
                row = con.execute("SELECT * FROM staff WHERE username=? AND active=1", (user,)).fetchone()
                ok = check_password_hash((row and row["pass_hash"]) or dummy, pw) and row is not None and bool(row["pass_hash"])
                if ok:
                    now = _now()
                    con.execute("UPDATE staff SET last_login=?, last_seen=? WHERE id=?", (now, now, row["id"]))
                    con.commit()
            if ok:
                security.clear("amman", ip_key)
                security.clear("amman", user_key)
                _start_session(dict(row))
                g.pop("staff_row", None)
                g.staff_log_id = row["id"]
                return redirect(landing())
            error = host.translate(host.current_lang(), "sf_wrong")
        return render_template("staff_login.html", error=error)

    @app.route("/staff/me", methods=["GET", "POST"])
    def staff_me():
        row = me()
        if not row:
            return redirect(url_for("staff_login"))
        saved, error = False, None
        if request.method == "POST":
            name = _clean_name(request.form.get("name"))
            if name and _name_taken(name, row["id"]):
                error = host.translate(host.current_lang(), "sf_err_name")
            elif name:
                with _db() as con:
                    con.execute("UPDATE staff SET name=? WHERE id=?", (name, row["id"]))
                    con.commit()
                note(f"name: {row['name']} -> {name}")
                row["name"], saved = name, True
        return render_template("staff_me.html", row=row, saved=saved, error=error), 400 if error else 200

    @app.route("/staff/password", methods=["POST"])
    def staff_password():
        row = me()
        if not row:
            return redirect(url_for("staff_login"))
        f = request.form
        pw, key = f.get("password") or "", "staffu:" + row["username"]

        def page(error=None, code=200):
            return render_template("staff_me.html", row=row, saved=False, error=None, pw_error=error,
                                   pw_saved=not error), code

        lang = host.current_lang()
        if not security.attempt("amman", key):
            return page(host.translate(lang, "too_many_tries"), 429)
        if not check_password_hash(row["pass_hash"], f.get("current") or ""):
            return page(host.translate(lang, "sf_err_current"), 400)
        security.clear("amman", key)
        err = _bad_password(pw, f.get("confirm"))
        if err:
            return page(host.translate(lang, err), 400)
        with _db() as con:
            con.execute("UPDATE staff SET pass_hash=?, setup_hash=NULL, setup_expires=NULL, ver=ver+1 WHERE id=?",
                        (generate_password_hash(pw), row["id"]))
            con.commit()
        session["staff_ver"] = row["ver"] + 1             # this device stays signed in, every other one is out
        g.pop("staff_row", None)
        note("changed own password")
        return page()

    @app.route("/staff/setup", methods=["GET", "POST"])
    def staff_setup():
        """Opened from a one-time link. The token is in the #fragment, so it never reaches a server log."""
        if request.method == "GET":
            return render_template("staff_setup.html", error=None, done=None, token="")
        f = request.form
        token, pw = (f.get("token") or "")[:100], f.get("password") or ""
        lang, key = host.current_lang(), "staff:" + security.client_ip()

        def fail(err, code=400):
            return render_template("staff_setup.html", error=host.translate(lang, err), done=None, token=token), code

        err = _bad_password(pw, f.get("confirm"))      # typos cost no tries: nothing secret is checked here
        if err:
            return fail(err)
        if not security.attempt("amman", key):
            return fail("too_many_tries", 429)
        with _db() as con:
            row = con.execute("SELECT id, username, academy FROM staff WHERE setup_hash=? AND setup_expires>? AND active=1",
                              (_digest(token), _now())).fetchone() if token else None
            if row:
                cur = con.execute("UPDATE staff SET pass_hash=?, setup_hash=NULL, setup_expires=NULL, ver=ver+1 "
                                  "WHERE id=? AND setup_hash=?",
                                  (generate_password_hash(pw), row["id"], _digest(token)))
                if cur.rowcount != 1:                       # someone else used it a moment earlier
                    row = None
                else:
                    con.execute("INSERT INTO staff_log (staff_id,at,academy,method,endpoint,path,status,detail) "
                                "VALUES (?,?,?,?,?,?,?,?)", (row["id"], _now(), row["academy"], "POST", "staff_setup",
                                                             "/staff/setup", 200, "set password from setup link"))
                con.commit()
        if not row:
            return fail("sf_err_link")
        security.clear("amman", key)
        return render_template("staff_setup.html", error=None, done=row["username"], token="")

    @app.route("/staff/switch/<academy>", methods=["POST"])
    def staff_switch(academy):
        row = me()
        if not row or row["kind"] != "owner" or academy not in db.ACADEMIES:
            abort(404)
        session["academy"] = academy
        return redirect(url_for("dashboard"))

    # ---- account management: owners, or an academy's PIN admin ----

    def _manager():
        """('owner', None) for an owner or a both-PIN admin, ('pin', academy) for a one-PIN admin; else 404."""
        row = me()
        if row:
            if row["kind"] != "owner":
                abort(404)
            return "owner", None
        if host.current_role() != "admin":
            abort(404)
        if set(session.get("admin_of", [])) >= set(db.ACADEMIES):   # typed both admin PINs on this device
            return "owner", db.current_academy()
        return "pin", db.current_academy()

    def _mine(who, acad, kind, academy):
        """May this manager touch such an account?"""
        return who == "owner" or (kind not in CROSS and academy == acad)

    def _page(error=None, code=200, link=None, form=None):
        who, acad = _manager()
        with _db() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM staff ORDER BY active DESC, kind, name").fetchall()]
        if who == "pin":
            rows = [r for r in rows if r["academy"] == acad or r["kind"] in CROSS]
        return render_template("staff_admin.html", rows=rows, kinds=KINDS, academies=db.ACADEMIES, who=who,
                               acad=acad, cross=CROSS, error=error, link=link, hours=LINK_HOURS,
                               form=form or {}, other=next(a for a in db.ACADEMIES if a != db.current_academy()),
                               saved=request.args.get("saved")), code

    @app.route("/staff")
    def staff_admin():
        _manager()
        return _page()

    def _new_link(sid, user, name):
        """Replace any earlier link and show the new one once; it cannot be read back later."""
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(hours=LINK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
        with _db() as con:
            con.execute("UPDATE staff SET setup_hash=?, setup_expires=? WHERE id=?", (_digest(token), expires, sid))
            con.commit()
        note(f"setup link for {user}")
        body, code = _page(link={"url": url_for("staff_setup") + "#" + token, "user": user, "name": name})
        resp = make_response(body, code)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/staff/link", methods=["POST"])
    def staff_link():
        who, acad = _manager()
        with _db() as con:
            row = con.execute("SELECT * FROM staff WHERE id=?", (request.form.get("id", type=int),)).fetchone()
        if not row:
            abort(404)
        lang = host.current_lang()
        if not _mine(who, acad, row["kind"], row["academy"]):
            return _page(host.translate(lang, "sf_err_pin"), 400)
        if not row["active"]:
            return _page(host.translate(lang, "sf_err_off"), 400)
        return _new_link(row["id"], row["username"], row["name"])

    @app.route("/staff/save", methods=["POST"])
    def staff_save():
        who, acad = _manager()
        f = request.form
        sid = f.get("id", type=int)
        lang = host.current_lang()
        name = _clean_name(f.get("name"))
        kind, academy = f.get("kind"), f.get("academy")
        pw = f.get("password") or ""
        user = (f.get("username") or "").strip().lower()
        with _db() as con:
            old = con.execute("SELECT * FROM staff WHERE id=?", (sid,)).fetchone() if sid else None
        if not sid and not name and user:      # a new account is just a username: the display name follows it
            name = user.capitalize()
            for n in range(2, 20):
                if not _name_taken(name):
                    break
                name = f"{user.capitalize()} {n}"
        err = None
        if sid and not old:
            abort(404)
        if not name or kind not in KINDS or academy not in db.ACADEMIES:
            err = "sf_err_fields"
        elif (not old or name != old["name"]) and _name_taken(name, sid):
            err = "sf_err_name"
        elif not old and not re.fullmatch(r"[a-z0-9._-]{3,30}", user):
            err = "sf_err_user"
        elif pw and not MIN_PASSWORD <= len(pw) <= 200:
            err = "sf_err_pass"
        elif not (_mine(who, acad, kind, academy) and (not old or _mine(who, acad, old["kind"], old["academy"]))):
            err = "sf_err_pin"
        active = 1 if not old or f.get("active") else 0
        if not err and old and me() and old["id"] == me()["id"] and (kind != "owner" or not active):
            err = "sf_err_self"
        if err:
            return _page(host.translate(lang, err), 400, form=None if old else f)
        with _db() as con:
            if old:
                changed = bool(pw) or kind != old["kind"] or academy != old["academy"] or active != old["active"]
                con.execute("UPDATE staff SET name=?, kind=?, academy=?, active=?, ver=?, pass_hash=? WHERE id=?",
                            (name, kind, academy, active, old["ver"] + (1 if changed else 0),
                             generate_password_hash(pw) if pw else old["pass_hash"], sid))
                if changed:          # a link made for the old role or password must not outlive the change
                    con.execute("UPDATE staff SET setup_hash=NULL, setup_expires=NULL WHERE id=?", (sid,))
                if me() and old["id"] == me()["id"] and changed:
                    session["staff_ver"] = old["ver"] + 1
                    g.pop("staff_row", None)
            else:
                if con.execute("SELECT 1 FROM staff WHERE username=?", (user,)).fetchone():
                    return _page(host.translate(lang, "sf_err_taken"), 400, form=f)
                con.execute("INSERT INTO staff (username,name,kind,academy,pass_hash,created_at) VALUES (?,?,?,?,?,?)",
                            (user, name, kind, academy, generate_password_hash(pw) if pw else "", _now()))
            con.commit()
        note(f"account {old['username'] if old else user}: {kind}/{academy} active={active}"
             + (" password set" if pw else ""))
        if not old and not pw:
            with _db() as con:
                new_id = con.execute("SELECT id FROM staff WHERE username=?", (user,)).fetchone()["id"]
            return _new_link(new_id, user, name)
        return redirect(url_for("staff_admin", saved=1))

    @app.route("/staff/log")
    def staff_log_page():
        who, acad = _manager()
        sid = request.args.get("staff", type=int)
        week = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
        with _db() as con:
            people = [dict(r) for r in con.execute("SELECT * FROM staff ORDER BY active DESC, name").fetchall()]
            if who == "pin":
                people = [p for p in people if p["academy"] == acad and p["kind"] not in CROSS]
            ids = [p["id"] for p in people if not sid or p["id"] == sid]
            rows = []
            if ids:
                marks = ",".join("?" * len(ids))
                # a PIN admin sees only what happened inside their academy, even if the account moved there later
                only, extra = (" AND academy=?", [acad]) if who == "pin" else ("", [])
                rows = [dict(r) for r in con.execute(
                    f"SELECT * FROM staff_log WHERE staff_id IN ({marks}){only} ORDER BY id DESC LIMIT 300",
                    ids + extra).fetchall()]
            only, extra = (" AND academy=?", [acad]) if who == "pin" else ("", [])
            counts = {r["staff_id"]: r["c"] for r in con.execute(
                f"SELECT staff_id, COUNT(*) c FROM staff_log WHERE at>? AND method<>'GET'{only} GROUP BY staff_id",
                [week] + extra).fetchall()}
        names = {p["id"]: p["name"] for p in people}
        return render_template("staff_log.html", people=people, rows=rows, counts=counts, names=names, sid=sid,
                               local=_amman_time)

    # ---- trials, both academies ----

    def _trial_people():
        row = me()
        if not row or row["kind"] not in CROSS:
            abort(404)

    @app.route("/staff/trials")
    def staff_trials():
        _trial_people()
        import feat_wolves_ops as ops
        out = []
        for slug, info in db.ACADEMIES.items():
            with db.use_academy(slug):
                con = db.get_db()
                try:
                    gname = {r["id"]: r["name_en"] or r["name_ar"] for r in
                             con.execute("SELECT id, name_en, name_ar FROM groups").fetchall()}
                    rows = []
                    for r in ops.trial_rows(con):
                        gid = con.execute("SELECT group_id FROM players WHERE id=?", (r["id"],)).fetchone()["group_id"]
                        rows.append({**dict(r), "group": gname.get(gid, "")})
                finally:
                    con.close()
            out.append((slug, info, rows))
        return render_template("staff_trials.html", academies=out)

    @app.route("/staff/trials/<academy>/<int:pid>/decline", methods=["POST"])
    def staff_trial_decline(academy, pid):
        _trial_people()
        if academy not in db.ACADEMIES:
            abort(404)
        import feat_wolves_ops as ops
        with db.use_academy(academy):
            con = db.get_db()
            try:
                ops.not_joining(con, pid)          # only ever touches a trial without a package
            finally:
                con.close()
        note(f"trial not joining: {academy} #{pid}")
        return redirect(url_for("staff_trials"))


def _amman_time(iso):
    """Jordan is UTC+3 all year."""
    if not iso:
        return "-"
    return (datetime.fromisoformat(iso) + timedelta(hours=3)).strftime("%d/%m %H:%M")
