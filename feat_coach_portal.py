# -*- coding: utf-8 -*-
"""Coach portal (slice 7): a fixed link per coach + 4-digit PIN, the admin sets each day's hours, the coach
confirms them. Public URL carries the academy (`/c/<academy>/<slug>`) because the link must work with no session.
Per-hour pay lives in database.coach_month_cost (salary type `hour`)."""
import re
import secrets
import sys
from datetime import date, datetime, timedelta, timezone

from flask import abort, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import database as db
import security

SCHEMA = """-- rev 1
CREATE TABLE IF NOT EXISTS coach_days (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL REFERENCES coaches(id),
    day TEXT NOT NULL,
    start_time TEXT DEFAULT '',
    end_time TEXT DEFAULT '',
    hours REAL DEFAULT 0,
    confirmed_at TEXT,
    confirmed_hours REAL,
    note TEXT DEFAULT '',
    UNIQUE(coach_id, day)
);
"""
SLUG_RE = re.compile(r"[A-Za-z0-9_-]{12,32}")
WRONG_LIMIT = 5        # wrong PINs per link in the window
HARD_LIMIT = 10        # consecutive wrong PINs, then locked until the admin unlocks
IP_LIMIT = 10          # wrong PINs / unknown links per IP in the window (a gym shares one address)
MAX_DAY_HOURS = 16
_DUMMY = {}            # hash checked when the link has no PIN, so timing does not tell


def _migrate(con):
    cols = db._columns(con, "coaches")
    for col, ddl in (("portal_slug", "TEXT"), ("portal_pin_hash", "TEXT"), ("pin_ver", "INTEGER DEFAULT 0"),
                     ("portal_fails", "INTEGER DEFAULT 0")):
        if col not in cols:
            con.execute(f"ALTER TABLE coaches ADD COLUMN {col} {ddl}")


db.register_feature(SCHEMA, _migrate)


# ---------- helpers ----------

def _since():
    return (datetime.now(timezone.utc) - timedelta(minutes=security.WINDOW_MIN)).strftime("%Y-%m-%dT%H:%M:%S")


def _count(con, key):
    return con.execute("SELECT COUNT(*) c FROM login_attempts WHERE key=? AND at>?", (key, _since())).fetchone()["c"]


def _new_slug(con):
    while True:
        s = secrets.token_urlsafe(9)          # 12 url-safe characters, 72 bits
        if not con.execute("SELECT 1 FROM coaches WHERE portal_slug=?", (s,)).fetchone():
            return s


def _locked(con, coach):
    return (coach["portal_fails"] or 0) >= HARD_LIMIT or _count(con, "portal:" + coach["portal_slug"]) >= WRONG_LIMIT


def _minutes(s):
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (s or "").strip())
    if not m:
        raise ValueError(s)
    return int(m[1]) * 60 + int(m[2])


def _span(start, end):
    """(start, end, hours) from two HH:MM strings; ValueError when empty, reversed or over a day's cap."""
    a, b = _minutes(start), _minutes(end)
    hours = round((b - a) / 60, 2)
    if not 0 < hours <= MAX_DAY_HOURS:
        raise ValueError("span")
    return f"{a // 60:02d}:{a % 60:02d}", f"{b // 60:02d}:{b % 60:02d}", hours


def _iso(s):
    try:
        return date.fromisoformat((s or "")[:10]).isoformat()
    except ValueError:
        return None


def _sunday(d):
    return d - timedelta(days=(d.weekday() + 1) % 7)


# ---------- the feature ----------

def register(app):
    am = sys.modules[app.import_name]           # the app module (also when run as __main__)
    require_role, current_coach_id = am.require_role, am.current_coach_id

    def lang():
        return am.current_lang()

    def info(cid):
        """Everything the admin panel on the coach page needs (a jinja global)."""
        con = db.get_db()
        try:
            c = con.execute("SELECT * FROM coaches WHERE id=?", (cid,)).fetchone()
            if not c:
                return None
            month = date.today().strftime("%Y-%m")
            slug = c["portal_slug"]
            url = qr = None
            if slug:
                url = f"{am.coach_access_url()}/c/{db.current_academy()}/{slug}"
                try:
                    qr = am._qr_svg_uri(url)
                except Exception:   # noqa: BLE001 - the QR is a nicety, the link works without it
                    qr = None
            return {"url": url, "qr": qr, "has_pin": bool(c["portal_pin_hash"]),
                    "locked": bool(slug) and _locked(con, c), "fails": c["portal_fails"] or 0,
                    "hours_month": db.coach_month_hours(con, cid, month),
                    "unconfirmed": db.coach_unconfirmed_hours(con, cid, month)}
        finally:
            con.close()

    app.jinja_env.globals["portal_info"] = info

    # ---- public: the coach's link ----

    def _page(state, acad, status=200, **kw):
        with db.use_academy(acad):
            return render_template("portal_login.html", state=state, acad=acad, **kw), status

    @app.route("/c/<academy>/<slug>", methods=["GET", "POST"])
    def portal_login(academy, slug):
        if academy not in db.ACADEMIES:
            abort(404)
        ip = security.client_ip()
        with db.use_academy(academy):
            con = db.get_db()
            try:
                if _count(con, "pip:" + ip) >= IP_LIMIT:
                    return _page("locked", academy, 429)
                coach = con.execute("SELECT * FROM coaches WHERE portal_slug=? AND active=1",
                                    (slug,)).fetchone() if SLUG_RE.fullmatch(slug) else None
                if not coach:
                    security.record_failure(academy, "pip:" + ip)     # link guessing is throttled per IP
                    abort(404)
                if _locked(con, coach):
                    return _page("locked", academy, 429)
                if request.method == "GET":
                    return _page("form", academy)
                pin = (request.form.get("pin") or "").strip()
                if "h" not in _DUMMY:
                    _DUMMY["h"] = generate_password_hash("0000")
                # reserve the attempt BEFORE checking the PIN, so a burst of parallel guesses cannot all slip through
                security.record_failure(academy, "portal:" + slug)
                security.record_failure(academy, "pip:" + ip)
                con.execute("UPDATE coaches SET portal_fails=COALESCE(portal_fails,0)+1 WHERE id=?", (coach["id"],))
                con.commit()
                coach = con.execute("SELECT * FROM coaches WHERE id=?", (coach["id"],)).fetchone()
                if (coach["portal_fails"] or 0) > HARD_LIMIT or _count(con, "portal:" + slug) > WRONG_LIMIT \
                        or _count(con, "pip:" + ip) > IP_LIMIT:
                    return _page("locked", academy, 429)
                good = check_password_hash(coach["portal_pin_hash"] or _DUMMY["h"], pin)   # constant-time compare
                if not (good and coach["portal_pin_hash"] and re.fullmatch(r"\d{4}", pin)):
                    if (coach["portal_fails"] or 0) >= HARD_LIMIT or _count(con, "portal:" + slug) >= WRONG_LIMIT:
                        return _page("locked", academy, 429)      # this wrong PIN used up the allowance
                    return _page("form", academy, 401, error=True)
                with db.atomic(con):
                    con.execute("UPDATE coaches SET portal_fails=0 WHERE id=?", (coach["id"],))
                    con.execute("DELETE FROM login_attempts WHERE key IN (?,?)", ("portal:" + slug, "pip:" + ip))
                db.record_coach_login(con, coach["id"], ip)
                session.clear()
                session.update(role="coach", academy=academy, coach_id=coach["id"], coach_code=coach["code"],
                               coach_name=coach["name"], pin_ver=coach["pin_ver"] or 0)
                session.permanent = True
                return redirect("/portal")
            finally:
                con.close()

    # ---- the coach's own page ----

    ERRORS = {"nohours", "hours", "note"}

    @app.route("/portal")
    @require_role("coach")
    def portal_home():
        cid, today = current_coach_id(), date.today()
        st = db.get_settings()
        con = db.get_db()
        try:
            coach = con.execute("SELECT * FROM coaches WHERE id=?", (cid,)).fetchone()
            row = con.execute("SELECT * FROM coach_days WHERE coach_id=? AND day=?", (cid, today.isoformat())).fetchone()
            recent = con.execute("SELECT * FROM coach_days WHERE coach_id=? AND day>=? AND day<=? ORDER BY day DESC",
                                 (cid, (today - timedelta(days=13)).isoformat(), today.isoformat())).fetchall()
            wd = db.WEEKDAY_NAMES[today.weekday()]
            closed = today in db.closed_dates(st)
            groups = [] if closed else [g for g in con.execute("SELECT * FROM groups ORDER BY id").fetchall()
                                        if wd in db.group_days(g)]
            month_hours = db.coach_month_hours(con, cid, today.strftime("%Y-%m"))
        finally:
            con.close()
        err = request.args.get("e") if request.args.get("e") in ERRORS else None
        cap = min(MAX_DAY_HOURS, round(row["hours"] + 2, 2)) if row else 0
        return render_template("portal.html", coach=coach, row=row, recent=recent, groups=groups, cap=cap,
                               month_hours=month_hours, err=err, ok=bool(request.args.get("ok")),
                               today=today.isoformat(), glabel={g["id"]: db.slots_label(db.group_slots(g), lang())
                                                                or g["time_slot"] for g in groups})

    @app.route("/portal/confirm", methods=["POST"])
    @require_role("coach")
    def portal_confirm():
        cid, today = current_coach_id(), date.today().isoformat()
        con = db.get_db()
        try:
            row = con.execute("SELECT * FROM coach_days WHERE coach_id=? AND day=?", (cid, today)).fetchone()
            if not row:
                return redirect("/portal?e=nohours")
            if row["confirmed_at"]:
                return redirect("/portal?ok=1")
            raw = (request.form.get("hours") or "").strip().replace(",", ".")
            note = (request.form.get("note") or "").strip()[:200]
            try:
                hours = round(float(raw), 2) if raw else row["hours"]
            except ValueError:
                return redirect("/portal?e=hours")
            if not 0 < hours <= min(MAX_DAY_HOURS, row["hours"] + 2):
                return redirect("/portal?e=hours")
            if hours != row["hours"] and not note:
                return redirect("/portal?e=note")
            now = datetime.now()
            with db.atomic(con):
                cur = con.execute("UPDATE coach_days SET confirmed_at=?, confirmed_hours=?, note=? "
                                  "WHERE id=? AND confirmed_at IS NULL",
                                  (now.isoformat(timespec="seconds"), hours, note or row["note"] or "", row["id"]))
                if cur.rowcount:
                    con.execute("INSERT OR IGNORE INTO coach_attendance (coach_id, session_date, check_in, method) "
                                "VALUES (?,?,?,'portal')", (cid, today, now.strftime("%H:%M")))
        finally:
            con.close()
        return redirect("/portal?ok=1")

    # ---- admin: PIN, link, unlock ----

    def _back(cid, q=""):
        return redirect(f"/coaches/{cid}{q}#portal")

    def _coach(con, cid):
        c = con.execute("SELECT * FROM coaches WHERE id=?", (cid,)).fetchone()
        if not c:
            con.close()
            abort(404)
        return c

    @app.route("/coaches/<int:cid>/portal/pin", methods=["POST"])
    @require_role("admin")
    def portal_set_pin(cid):
        pin = (request.form.get("pin") or "").strip()
        con = db.get_db()
        try:
            c = _coach(con, cid)
            if not re.fullmatch(r"\d{4}", pin):
                return _back(cid, "?cp_error=pin")
            with db.atomic(con):      # a new PIN signs every open portal session out (pin_ver)
                con.execute("UPDATE coaches SET portal_pin_hash=?, pin_ver=COALESCE(pin_ver,0)+1, portal_fails=0, "
                            "portal_slug=? WHERE id=?",
                            (generate_password_hash(pin), c["portal_slug"] or _new_slug(con), cid))
                con.execute("DELETE FROM login_attempts WHERE key=?", ("portal:" + (c["portal_slug"] or ""),))
        finally:
            con.close()
        return _back(cid)

    @app.route("/coaches/<int:cid>/portal/link", methods=["POST"])
    @require_role("admin")
    def portal_new_link(cid):
        con = db.get_db()
        try:
            c = _coach(con, cid)
            with db.atomic(con):
                con.execute("UPDATE coaches SET portal_slug=?, pin_ver=COALESCE(pin_ver,0)+1, portal_fails=0 "
                            "WHERE id=?", (_new_slug(con), cid))
                con.execute("DELETE FROM login_attempts WHERE key=?", ("portal:" + (c["portal_slug"] or ""),))
        finally:
            con.close()
        return _back(cid)

    @app.route("/coaches/<int:cid>/portal/unlock", methods=["POST"])
    @require_role("admin")
    def portal_unlock(cid):
        con = db.get_db()
        try:
            c = _coach(con, cid)
            with db.atomic(con):
                con.execute("UPDATE coaches SET portal_fails=0 WHERE id=?", (cid,))
                con.execute("DELETE FROM login_attempts WHERE key=?", ("portal:" + (c["portal_slug"] or ""),))
        finally:
            con.close()
        return _back(cid)

    # ---- admin: the day's hours ----

    @app.route("/coaches/<int:cid>/hours")
    @require_role("admin")
    def coach_hours_page(cid):
        con = db.get_db()
        try:
            c = _coach(con, cid)
            start = _sunday(date.fromisoformat(_iso(request.args.get("week")) or date.today().isoformat()))
            days = [start + timedelta(days=i) for i in range(7)]
            have = {r["day"]: r for r in con.execute(
                "SELECT * FROM coach_days WHERE coach_id=? AND day>=? AND day<=?",
                (cid, days[0].isoformat(), days[-1].isoformat())).fetchall()}
        finally:
            con.close()
        return render_template("coach_hours.html", c=c, days=days, have=have, week=start.isoformat(),
                               prev=(start - timedelta(days=7)).isoformat(),
                               nxt=(start + timedelta(days=7)).isoformat(), today=date.today().isoformat(),
                               err=request.args.get("e"), added=request.args.get("added"),
                               wd=db.WEEKDAY_NAMES)

    @app.route("/coaches/<int:cid>/hours/save", methods=["POST"])
    @require_role("admin")
    def coach_hours_save(cid):
        f = request.form
        start = _sunday(date.fromisoformat(_iso(f.get("week")) or date.today().isoformat()))
        bad = 0
        con = db.get_db()
        try:
            _coach(con, cid)
            with db.atomic(con):
                for i in range(7):
                    day = (start + timedelta(days=i)).isoformat()
                    s, e = (f.get("start_" + day) or "").strip(), (f.get("end_" + day) or "").strip()
                    row = con.execute("SELECT * FROM coach_days WHERE coach_id=? AND day=?", (cid, day)).fetchone()
                    if not s and not e:
                        if row and not row["confirmed_at"]:          # a confirmed day is pay history: it stays
                            con.execute("DELETE FROM coach_days WHERE id=?", (row["id"],))
                        continue
                    try:
                        s, e, hours = _span(s, e)
                    except ValueError:
                        bad += 1
                        continue
                    note = (f.get("note_" + day) or "").strip()[:200]
                    if row:
                        con.execute("UPDATE coach_days SET start_time=?, end_time=?, hours=?, note=? WHERE id=?",
                                    (s, e, hours, note, row["id"]))
                    else:
                        con.execute("INSERT INTO coach_days (coach_id, day, start_time, end_time, hours, note) "
                                    "VALUES (?,?,?,?,?,?)", (cid, day, s, e, hours, note))
        finally:
            con.close()
        return redirect(f"/coaches/{cid}/hours?week={start.isoformat()}" + ("&e=time" if bad else ""))

    @app.route("/coaches/<int:cid>/hours/bulk", methods=["POST"])
    @require_role("admin")
    def coach_hours_bulk(cid):
        """The same hours on every training day for the next N weeks (days that already have hours are kept)."""
        f = request.form
        try:
            s, e, hours = _span(f.get("start"), f.get("end"))
            weeks = max(1, min(12, int(f.get("weeks") or 1)))
        except ValueError:
            return redirect(f"/coaches/{cid}/hours?e=time")
        first = date.fromisoformat(_iso(f.get("from")) or date.today().isoformat())
        added = 0
        con = db.get_db()
        try:
            _coach(con, cid)
            dates = db.sessions_between(first, first + timedelta(days=weeks * 7 - 1))
            with db.atomic(con):
                for d in dates:
                    if not con.execute("SELECT 1 FROM coach_days WHERE coach_id=? AND day=?",
                                       (cid, d.isoformat())).fetchone():
                        con.execute("INSERT INTO coach_days (coach_id, day, start_time, end_time, hours) "
                                    "VALUES (?,?,?,?,?)", (cid, d.isoformat(), s, e, hours))
                        added += 1
        finally:
            con.close()
        return redirect(f"/coaches/{cid}/hours?week={first.isoformat()}&added={added}")

    @app.route("/coaches/<int:cid>/hours/<int:did>/delete", methods=["POST"])
    @require_role("admin")
    def coach_hours_delete(cid, did):
        con = db.get_db()
        try:
            row = con.execute("SELECT day FROM coach_days WHERE id=? AND coach_id=? AND confirmed_at IS NULL",
                              (did, cid)).fetchone()
            if row:
                con.execute("DELETE FROM coach_days WHERE id=?", (did,))
                con.commit()
        finally:
            con.close()
        return redirect(f"/coaches/{cid}/hours?week={row['day'] if row else ''}")
