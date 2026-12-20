# -*- coding: utf-8 -*-
"""Wolves only: trials, referrals, absence and make-up booking (docs/PLAN_TWO_ACADEMIES.md slices 5 and 6).

The make-up credit is applied by the schedule (database._sub_progress), not by a counter: a missed date with a
booked or done make-up is skipped, the make-up date joins the schedule, the first N dates win."""
import sys
from datetime import date, datetime, timedelta

from flask import abort, jsonify, redirect, render_template, request, url_for

import database as db
from i18n import translate

SOURCES = ("instagram", "friend", "school", "walk_in", "whatsapp", "other")
METHODS = ("cash", "cliq", "card", "bank")      # the form offers cash and cliq
SLOT_CAPACITY = 1          # private sessions: one player per slot and day (regular roster + make-ups)
PENDING_DAYS = 60          # absences older than this are no longer offered a make-up

SCHEMA = """
-- rev 1
CREATE TABLE IF NOT EXISTS makeups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_id INTEGER NOT NULL REFERENCES subscriptions(id),
    player_id INTEGER NOT NULL REFERENCES players(id),
    missed_date TEXT NOT NULL,
    makeup_date TEXT NOT NULL DEFAULT '',
    group_id INTEGER,
    slot TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'booked',
    created_at TEXT DEFAULT '',
    UNIQUE (player_id, missed_date)
);
CREATE INDEX IF NOT EXISTS ix_makeups_sub ON makeups (sub_id);
"""


class OpsError(Exception):
    """code = the suffix of the wo_err_<code> message."""


def _lang():
    return request.cookies.get("lang", "en") if request.cookies.get("lang") in ("en", "ar") else "en"


# ---------------- trials ----------------

def convert_trial(con, pid, sessions, price, start_date, method="cash", package_id=None, bank_amount=None):
    """Approve a trial and start its package. The hook a named package (slice 2) will call as well."""
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if not p or p["lead"] != "trial" or p["status"] not in ("pending", "active"):
        raise OpsError("trial")
    if con.execute("SELECT 1 FROM subscriptions WHERE player_id=? LIMIT 1", (pid,)).fetchone():
        raise OpsError("joined")
    with db.atomic(con):
        con.execute("UPDATE players SET status='active' WHERE id=? AND status='pending'", (pid,))
        sid, _ = db.create_subscription(con, pid, start_date, price=price, sessions_total=sessions, method=method,
                                        package_id=package_id, bank_amount=bank_amount)
    return sid


def not_joining(con, pid):
    con.execute("UPDATE players SET status='left' WHERE id=? AND lead='trial' AND status IN ('pending','active')",
                (pid,))
    con.commit()


def trial_rows(con):
    return con.execute(
        "SELECT p.id, p.full_name, p.status, p.join_date, p.source, p.referred_by_id, p.referred_by_name, "
        "p.guardian_phone, p.phone FROM players p WHERE p.lead='trial' AND p.status IN ('pending','active') "
        "AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.player_id=p.id) ORDER BY p.id DESC").fetchall()


# ---------------- source / referral fields of the player form ----------------

def form_error(f, player):
    """A trial must say how it heard about us."""
    trial = bool(f.get("lead_trial")) or bool(player and player["lead"] == "trial")
    return trial and f.get("source") not in SOURCES


def _int_id(s):
    """A posted id as an int, or None (ASCII digits only, so '²' or a 40-digit string cannot raise)."""
    s = (s or "").strip()
    return int(s) if s.isascii() and s.isdigit() and len(s) < 10 else None


def save_form_fields(con, pid, f):
    src = f.get("source") if f.get("source") in SOURCES else ""
    name = " ".join((f.get("referred_by_name") or "").split())[:80]
    ref = None
    if name:
        rid = _int_id(f.get("referred_by_id"))
        hit = con.execute("SELECT id, full_name FROM players WHERE id=?", (rid,)).fetchone() if rid else None
        if not hit or hit["full_name"].strip().lower() != name.lower():
            hit = db.find_duplicate_player(con, name)
        ref = hit["id"] if hit and hit["id"] != pid else None
        if hit:
            name = hit["full_name"]
    tid = _int_id(f.get("team_id"))
    tid = db.team_id(con, f.get("team_new")) if (f.get("team_new") or "").strip() else (
        tid if tid and con.execute("SELECT 1 FROM teams WHERE id=?", (tid,)).fetchone() else None)
    con.execute("UPDATE players SET source=?, referred_by_id=?, referred_by_name=?, lead=?, team_id=? WHERE id=?",
                (src, ref, name, "trial" if f.get("lead_trial") else "", tid, pid))
    con.commit()


def referral_counts(con, pid):
    r = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN EXISTS (SELECT 1 FROM subscriptions s WHERE s.player_id=p.id) "
        "THEN 1 ELSE 0 END),0) j FROM players p WHERE p.referred_by_id=?", (pid,)).fetchone()
    return {"total": r["n"], "joined": r["j"]}


def referral_report(con):
    rows = con.execute(
        "SELECT p.id, p.full_name, p.source, p.lead, p.referred_by_id, "
        "(SELECT COUNT(*) FROM subscriptions s WHERE s.player_id=p.id) subs FROM players p").fetchall()
    src, ref = {}, {}
    for r in rows:
        joined = 1 if r["subs"] else 0
        if r["source"]:
            s = src.setdefault(r["source"], {"source": r["source"], "n": 0, "trials": 0, "trial_joined": 0, "joined": 0})
            s["n"] += 1
            s["joined"] += joined
            if r["lead"] == "trial":
                s["trials"] += 1
                s["trial_joined"] += joined
        if r["referred_by_id"]:
            x = ref.setdefault(r["referred_by_id"], {"id": r["referred_by_id"], "n": 0, "joined": 0})
            x["n"] += 1
            x["joined"] += joined
    names = {r["id"]: r["full_name"] for r in rows}
    top = sorted(({**x, "name": names.get(x["id"], "?")} for x in ref.values()),
                 key=lambda x: (-x["n"], -x["joined"], x["name"]))[:20]
    trials = [r for r in rows if r["lead"] == "trial"]
    tj = sum(1 for r in trials if r["subs"])
    return {"sources": sorted(src.values(), key=lambda s: -s["n"]), "top": top, "trials": len(trials),
            "trials_joined": tj, "rate": round(tj * 100 / len(trials)) if trials else None}


# ---------------- absence and make-up ----------------

def _sub_of(con, pid, d, st):
    """The package whose schedule holds date d (a deducted session), else None."""
    for s in db._player_subs(con, pid):
        if d in db.sub_progress(con, s, st)["dates"]:
            return s
    return None


def pending_absences(con, st=None):
    """Absent marks of the last PENDING_DAYS with a package session on that day and no decision yet."""
    st = st or db.get_settings()
    since = (date.today() - timedelta(days=PENDING_DAYS)).isoformat()
    rows = con.execute(
        "SELECT a.player_id pid, a.session_date d, p.full_name name FROM attendance a "
        "JOIN players p ON p.id=a.player_id WHERE a.status='absent' AND a.session_date>=? AND p.status NOT IN ('left','callback') "
        "AND NOT EXISTS (SELECT 1 FROM makeups m WHERE m.player_id=a.player_id AND m.missed_date=a.session_date) "
        "ORDER BY a.session_date DESC LIMIT 200", (since,)).fetchall()
    return [dict(r) for r in rows if _sub_of(con, r["pid"], db._d(r["d"]), st)]


def slot_options(con, lang="en"):
    """[(value 'gid|slot', label)] of every group slot (a group without slots offers itself)."""
    out = []
    for g in con.execute("SELECT * FROM groups ORDER BY id").fetchall():
        name = (g["name_ar"] if lang == "ar" else g["name_en"]) or g["name_ar"] or g["name_en"]
        slots = db.group_slots(g)
        for s in slots or [None]:
            slot = f'{s["day"]} {s.get("time") or ""}'.strip() if s else ""
            out.append((f'{g["id"]}|{slot}', f"{name} " + (db.slots_label([s], lang) if s else "")))
    return out


def player_makeups(con, pid):
    return con.execute(
        "SELECT m.*, COALESCE(g.name_en, g.name_ar) gname FROM makeups m LEFT JOIN groups g ON g.id=m.group_id "
        "WHERE m.player_id=? AND m.status IN ('booked','done') ORDER BY m.makeup_date DESC", (pid,)).fetchall()


def book_makeup(con, pid, missed, when, gid, slot):
    """Book a make-up for an absence; returns the makeups id. Raises OpsError(code) on any rule."""
    st = db.get_settings()
    today = date.today()
    missed, when = db._d(missed), db._d(when)
    p = con.execute("SELECT id, status FROM players WHERE id=?", (pid,)).fetchone()
    g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    if not p or p["status"] in ("left", "callback") or not g:
        raise OpsError("missing")
    if not con.execute("SELECT 1 FROM attendance WHERE player_id=? AND session_date=? AND status='absent'",
                       (pid, missed.isoformat())).fetchone():
        raise OpsError("not_absent")
    old = con.execute("SELECT * FROM makeups WHERE player_id=? AND missed_date=?", (pid, missed.isoformat())).fetchone()
    if old and old["status"] != "cancelled":
        raise OpsError("exists")
    sub = _sub_of(con, pid, missed, st)
    if not sub:
        raise OpsError("no_package")
    if when < today or when == missed:
        raise OpsError("past")
    wds = db.player_weekdays(con, pid)
    if (when.weekday() in wds) if wds else (when.weekday() in db.weekdays_on(db.schedule_entries(st), when)):
        raise OpsError("normal_day")
    skip = db.player_skipper(con, pid, st)
    if when in db.closed_dates(st) or when in db.group_closed_dates(st, gid) or (skip and skip(when)):
        raise OpsError("closed")
    nxt = [s["start_date"] for s in db._player_subs(con, pid) if s["start_date"] > sub["start_date"]]
    if nxt and when.isoformat() >= min(nxt):
        raise OpsError("next_package")
    slots = db.group_slots(g)
    day = db.WEEKDAY_NAMES[when.weekday()]
    if slots:
        if not any(f'{s["day"]} {s.get("time") or ""}'.strip() == slot and s["day"] == day for s in slots):
            raise OpsError("slot")
        if len([x for x in con.execute("SELECT id FROM players WHERE status IN ('active','pending') AND id!=?",
                                       (pid,)).fetchall()
                if db.on_roster(db._player_row(con, x["id"]), gid, when, g)]) >= SLOT_CAPACITY:
            raise OpsError("slot_taken")
    elif slot:
        raise OpsError("slot")
    taken = con.execute("SELECT COUNT(*) c FROM makeups WHERE group_id=? AND COALESCE(slot,'')=? AND makeup_date=? "
                        "AND status IN ('booked','done') AND player_id!=?",
                        (gid, slot, when.isoformat(), pid)).fetchone()["c"]
    if taken >= SLOT_CAPACITY:
        raise OpsError("slot_taken")
    now = datetime.now().isoformat(timespec="seconds")
    with db.atomic(con):
        if old:
            con.execute("UPDATE makeups SET sub_id=?, makeup_date=?, group_id=?, slot=?, status='booked', "
                        "created_at=? WHERE id=?", (sub["id"], when.isoformat(), gid, slot, now, old["id"]))
            mid = old["id"]
        else:
            mid = con.execute("INSERT INTO makeups (sub_id,player_id,missed_date,makeup_date,group_id,slot,status,"
                              "created_at) VALUES (?,?,?,?,?,?,'booked',?)",
                              (sub["id"], pid, missed.isoformat(), when.isoformat(), gid, slot, now)).lastrowid
        if when not in db._sub_progress(con, sub, st)["dates"]:     # past the package end allowance
            raise OpsError("after_end")
    db.get_active_subscription(con, pid, st)
    db.refresh_unpaid(con, pid, st)
    return mid


def cancel_makeup(con, mid):
    m = con.execute("SELECT * FROM makeups WHERE id=? AND status='booked'", (mid,)).fetchone()
    if not m:
        raise OpsError("missing")
    con.execute("UPDATE makeups SET status='cancelled' WHERE id=?", (mid,))
    con.commit()
    db.get_active_subscription(con, m["player_id"])
    db.refresh_unpaid(con, m["player_id"])


def keep_deducted(con, pid, missed):
    """The admin decides there is no make-up: the session simply stays deducted."""
    st = db.get_settings()
    sub = _sub_of(con, pid, db._d(missed), st)
    if not sub:
        raise OpsError("no_package")
    if not con.execute("SELECT 1 FROM makeups WHERE player_id=? AND missed_date=?", (pid, missed)).fetchone():
        con.execute("INSERT INTO makeups (sub_id,player_id,missed_date,makeup_date,status,created_at) "
                    "VALUES (?,?,?,'','cancelled',?)", (sub["id"], pid, missed, datetime.now().isoformat(timespec="seconds")))
        con.commit()


# ---------------- template helper + routes ----------------

class _Ops:
    """`wops` in templates (Wolves only). Each call opens its own short connection."""
    sources = SOURCES

    def _run(self, fn, *a):
        con = db.get_db()
        try:
            return fn(con, *a)
        finally:
            con.close()

    def people(self):
        return self._run(lambda c: c.execute(
            "SELECT id, full_name FROM players WHERE status NOT IN ('left','callback') ORDER BY full_name").fetchall())

    def teams(self):
        return self._run(lambda c: c.execute("SELECT id, name FROM teams ORDER BY name").fetchall())

    def pending(self):
        return self._run(pending_absences)

    def slots(self):
        return self._run(slot_options, _lang())

    def card(self, pid):
        return self._run(lambda c: {"ref": referral_counts(c, pid), "makeups": player_makeups(c, pid)})


def register(app):
    mod = sys.modules[app.import_name]
    require_role = mod.require_role
    db.register_feature(SCHEMA)

    @app.context_processor
    def _ctx():
        return {"wops": _Ops() if db.academy_info()["model"] == "private" else None}

    def wolves(fn):
        """Admin only, and a plain 404 for any other academy."""
        @require_role("admin")
        def inner(*a, **kw):
            if db.current_academy() != "wolves":
                abort(404)
            return fn(*a, **kw)
        inner.__name__ = fn.__name__
        return inner

    def api(fn):
        def inner(*a, **kw):
            con = db.get_db()
            try:
                return jsonify({"ok": True, "id": fn(con, *a, **kw)})
            except OpsError as e:
                return jsonify({"error": str(e), "msg": translate(_lang(), "wo_err_" + str(e))}), 400
            finally:
                con.close()
        inner.__name__ = fn.__name__
        return inner

    @app.route("/trials")
    @wolves
    def trials_page():
        con = db.get_db()
        try:
            rows = trial_rows(con)
            st = db.get_settings()
        finally:
            con.close()
        return render_template("wops/trials.html", rows=rows, sources=SOURCES, methods=METHODS,
                               today=date.today().isoformat(), settings=st)

    @app.route("/trials/<int:pid>/convert", methods=["POST"])
    @wolves
    @api
    def trial_convert(con, pid):
        f = request.form
        try:
            sessions, price = int(f.get("sessions") or 0), float(f.get("price") or -1)
            start = date.fromisoformat(f.get("start_date") or "").isoformat()
        except ValueError:
            raise OpsError("invalid")
        if sessions < 1 or price < 0 or f.get("method", "cash") not in METHODS:
            raise OpsError("invalid")
        pkg = f.get("package_id") or ""
        pkg = int(pkg) if pkg.isdigit() else None
        bank = None
        if f.get("method") == "cliq" and (f.get("bank_amount") or "").strip():
            try:
                bank = float(f["bank_amount"])
            except ValueError:
                raise OpsError("invalid")
            if bank < 0 or bank > price:
                raise OpsError("invalid")
        return convert_trial(con, pid, sessions, price, start, f.get("method", "cash"), pkg, bank)

    @app.route("/trials/<int:pid>/decline", methods=["POST"])
    @wolves
    @api
    def trial_decline(con, pid):
        not_joining(con, pid)
        return pid

    @app.route("/reports/referrals")
    @wolves
    def referrals_report():
        con = db.get_db()
        try:
            rep = referral_report(con)
        finally:
            con.close()
        return render_template("wops/referrals.html", rep=rep)

    @app.route("/api/makeups/book", methods=["POST"])
    @wolves
    @api
    def makeup_book(con):
        f = request.form
        gid, _, slot = (f.get("slot") or "").partition("|")
        if not (f.get("player_id") or "").isdigit() or not gid.isdigit():
            raise OpsError("invalid")
        try:
            date.fromisoformat(f.get("missed") or "")
            date.fromisoformat(f.get("date") or "")
        except ValueError:
            raise OpsError("invalid")
        return book_makeup(con, int(f["player_id"]), f["missed"], f["date"], int(gid), slot)

    @app.route("/api/makeups/<int:mid>/cancel", methods=["POST"])
    @wolves
    @api
    def makeup_cancel(con, mid):
        cancel_makeup(con, mid)
        return mid

    @app.route("/api/makeups/keep", methods=["POST"])
    @wolves
    @api
    def makeup_keep(con):
        f = request.form
        if not (f.get("player_id") or "").isdigit():
            raise OpsError("invalid")
        try:
            date.fromisoformat(f.get("missed") or "")
        except ValueError:
            raise OpsError("invalid")
        keep_deducted(con, int(f["player_id"]), f["missed"])
        return int(f["player_id"])
