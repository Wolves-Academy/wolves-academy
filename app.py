# -*- coding: utf-8 -*-
"""Wolves Sports Academy Manager, Flask app.

Runs locally on the laptop; coaches reach it from anywhere through a
Cloudflare quick tunnel (started automatically if cloudflared.exe is present).
"""
import hashlib
import io
import json
import hmac
import os
import re
import unicodedata
import sys
import subprocess
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (g, Flask, Response, abort, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

import database as db
import security
import feat_staff
import excel_io
import assistant as ai
from i18n import translate

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXPORTS_DIR = os.path.join(BASE_DIR, "exports")

# On Linux hosts (e.g. PythonAnywhere) pin the clock to Jordan time so
# "today" and training-day defaults match the academy, not UTC.
if os.name != "nt":
    # cloud hosts (Vercel/AWS) preset TZ to UTC, so override it: "today" must be Jordan's today
    os.environ["TZ"] = os.environ.get("APP_TZ", "Asia/Amman")
    import time as _time
    if hasattr(_time, "tzset"):
        _time.tzset()

app = Flask(__name__)
# the repo is public, so online the key must come from the host: WSA_SECRET, else a value
# only the server knows (the integration's JWT secret, or a hash of the database URL)
app.secret_key = (os.environ.get("WSA_SECRET") or os.environ.get("SUPABASE_JWT_SECRET")
                  or (hashlib.sha256(("wsa:" + db._pg_url()).encode()).hexdigest() if db._pg_url() else None)
                  or None)
if not app.secret_key:
    # laptop use: a random key kept in a gitignored file (never a constant in the public repo)
    _kf = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".wsa_secret")
    try:
        app.secret_key = open(_kf).read().strip()
    except OSError:
        app.secret_key = ""
    if len(app.secret_key) < 32:
        app.secret_key = os.urandom(32).hex()
        try:
            open(_kf, "w").write(app.secret_key)
        except OSError:
            pass
app.json.ensure_ascii = False
security.init(app)

# bump this string whenever the UI changes so you can confirm a fresh load
BUILD = "v1 · 2026-10-21"
# static files are cached by the browser/CDN; the version changes on every deploy (commit) so updates show at once
ASSET_V = (os.environ.get("VERCEL_GIT_COMMIT_SHA") or "")[:8] or str(int(os.path.getmtime(os.path.join(BASE_DIR, "static", "app.css"))))


@app.after_request
def _no_cache(resp):
    """Never let the browser serve a stale page, this is why UI changes
    sometimes 'don't show up' after a deploy."""
    ct = resp.headers.get("Content-Type", "")
    if ct.startswith("text/html"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


PUBLIC_URL = {"url": None}  # filled by the cloudflared thread
_last_backup_check = {}          # per academy: the first request of the day backs up the academy it belongs to

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DAY_AR = {"Sunday": "الأحد", "Monday": "الاثنين", "Tuesday": "الثلاثاء", "Wednesday": "الأربعاء",
          "Thursday": "الخميس", "Friday": "الجمعة", "Saturday": "السبت"}


# ---------------- auth ----------------

is_local_request = security.is_local_request   # laptop only; never on Vercel or behind a proxy header


def recovery_pin():
    """Break-glass, set only on the host (docs/RECOVERY.md): 8 to 12 digits, anything else is ignored."""
    pin = os.environ.get("RECOVERY_PIN", "")
    return pin if re.fullmatch(r"[0-9]{8,12}", pin) else ""


def _recovery_mark(pin):
    return hmac.new(str(app.secret_key).encode(), pin.encode(), "sha256").hexdigest()


def _recovery_session():
    pin = recovery_pin()
    return bool(pin) and session.get("recovery") == _recovery_mark(pin)


def current_role():
    if session.get("staff_id"):                  # a staff login is never upgraded, not even on the laptop
        row = feat_staff.me()
        if not row:
            session.clear()
            return None
        return "admin" if row["kind"] == "owner" else "staff"
    if is_local_request():
        return "admin"
    role = session.get("role")
    if role == "admin" and feat_staff.has_owner() and not _recovery_session():
        session.clear()                          # PIN sign-in ended when the owner account came into use
        return None
    if role == "intake":
        return "intake"
    if role == "coach":
        # a coach whose profile was disabled or whose code changed is logged out
        con = db.get_db()
        if session.get("pin_ver") is not None:     # coach portal session: ends when the PIN/link changes
            ok = con.execute("SELECT 1 FROM coaches WHERE id=? AND active=1 AND portal_pin_hash IS NOT NULL "
                             "AND pin_ver=?", (session.get("coach_id"), session.get("pin_ver"))).fetchone()
        else:
            ok = con.execute("SELECT 1 FROM coaches WHERE id=? AND active=1 AND code=?",
                             (session.get("coach_id"), session.get("coach_code"))).fetchone()
        con.close()
        if not ok:
            session.clear()
            return None
    return role


def current_coach_id():
    return session.get("coach_id") if current_role() == "coach" else None


def require_role(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            role = current_role()
            if role is None:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "auth"}), 401
                return redirect(url_for("login", next=request.path))
            if role == "staff":
                if not feat_staff.allowed(request.endpoint):
                    if request.path.startswith("/api/") or request.method != "GET":
                        return jsonify({"error": "forbidden"}), 403
                    return redirect(feat_staff.landing())
            elif roles and role not in roles:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "forbidden"}), 403
                return redirect(url_for("attendance_page"))
            return fn(*a, **kw)
        return wrapper
    return deco


def _back(default):
    """The page the user came from, only when it is on this site."""
    ref = urllib.parse.urlparse(request.referrer or "")
    if ref.netloc == request.host:
        return security.safe_local(ref.path + ("?" + ref.query if ref.query else ""), default)
    return default


@app.route("/healthz")
def healthz():
    """Where the app runs vs where the database is, and one round trip's cost (no secrets)."""
    if current_role() != "admin":
        return jsonify({"ok": True})
    import time as _t
    con = db.get_db()
    ms = []
    for _ in range(3):
        t0 = _t.perf_counter()
        con.execute("SELECT 1").fetchone()
        ms.append(round((_t.perf_counter() - t0) * 1000, 1))
    con.close()
    return jsonify({"ok": True, "app_region": os.environ.get("VERCEL_REGION", "local"), "db_ms": ms,
                    "academy": db.current_academy(), "now": datetime.now().isoformat(timespec="seconds")})


@app.route("/sw.js")
def service_worker():
    """Served from the root so it controls the whole app (installable PWA)."""
    resp = send_file(os.path.join(BASE_DIR, "static", "sw.js"), mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/manifest.webmanifest")
def manifest():
    with open(os.path.join(BASE_DIR, "static", "manifest.webmanifest"), encoding="utf-8") as f:
        m = json.load(f)
    a = db.academy_info()                 # the installed app carries the name of the academy you signed in to
    m.update(name=a["name_en"], short_name=a["name_en"].split(" ")[0], id="/?a=" + db.current_academy(),
             description="Players, attendance, coaches and money for " + a["name_en"] + ".")
    return Response(json.dumps(m), mimetype="application/manifest+json")


def admin_pin_ok(academy, pin):
    """One rule for every place an academy's admin PIN is accepted: online, a default PIN opens nothing."""
    with db.use_academy(academy):
        real = str(db.get_settings().get("admin_pin") or "")
    if os.environ.get("VERCEL") and real in ("", "0000", "1234"):
        return False
    return security.same(pin, real)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    chosen = request.values.get("academy")
    chosen = chosen if chosen in ("amman", "wolves", "intake") else (session.get("academy") or "amman")
    if request.method == "POST":
        pin = (request.form.get("pin") or "").strip()
        nxt = security.safe_local(request.args.get("next"), "")
        store = "amman" if chosen == "intake" else chosen          # where failures are stored
        tkey = "intake:" + security.client_ip() if chosen == "intake" else None   # ...but counted on their own
        recover = request.args.get("recover") and recovery_pin()
        if recover:
            store, tkey = "amman", "recover:" + security.client_ip()
        if not security.attempt(store, tkey):
            return render_template("login.html", error=translate(current_lang(), "too_many_tries"),
                                   chosen=chosen), 429
        if recover:
            if security.same(pin, recover):
                security.clear(store, tkey)
                session.clear()
                session.update(role="admin", academy="wolves", admin_of=sorted(db.ACADEMIES),
                               recovery=_recovery_mark(recover))
                return redirect("/staff")
        elif chosen == "intake":
            if security.intake_code_ok(pin):
                security.clear(store, tkey)
                session.clear()
                session.update(role="intake")
                session.permanent = True
                return redirect(url_for("intake_page"))
        else:
            with db.use_academy(chosen):
                st = db.get_settings()
                con = db.get_db()
                try:
                    is_admin = not feat_staff.has_owner() and admin_pin_ok(chosen, pin)
                    if not is_admin and not feat_staff.has_owner() and security.same(pin, st.get("admin_pin")):
                        error = translate(current_lang(), "x_default_pin")
                    coach = None if is_admin else db.coach_by_code(con, pin)
                    if coach:
                        # every coach has a personal code, so each login is tracked by name
                        db.record_coach_login(con, coach["id"], security.client_ip())
                finally:
                    con.close()
            if is_admin:
                security.clear(store)
                # admin PINs typed on this device; both of them may manage owner and trials accounts
                known = set()
                if session.get("role") == "admin" and not session.get("staff_id"):
                    known = set(session.get("admin_of") or [session.get("academy")]) & set(db.ACADEMIES)
                session.clear()
                session.update(role="admin", academy=chosen, admin_of=sorted(known | {chosen}))
                session.permanent = True
                return redirect(nxt or url_for("dashboard"))
            if coach:
                security.clear(store)
                session.clear()
                session.update(role="coach", academy=chosen, coach_id=coach["id"], coach_code=coach["code"],
                               coach_name=coach["name"])
                session.permanent = True
                return redirect(nxt if nxt.startswith("/checkin/") else url_for("attendance_page"))
        error = error or translate(current_lang(), "sf_err_code" if feat_staff.has_owner() else "wrong_pin")
    code_only = feat_staff.has_owner() and not (request.args.get("recover") and recovery_pin())
    if (request.method == "GET" and code_only and not request.args.get("code") and chosen != "intake"
            and not request.args.get("next", "").startswith("/checkin/")):
        return redirect(url_for("staff_login"))
    return render_template("login.html", error=error, chosen=chosen, code_only=code_only)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.before_request
def _page_read_cache():
    db.req_conns_begin()      # first: everything below may open a connection
    # page views read shared tables once (see database._cached); writes always go to the database
    if request.method == "GET":
        db.read_cache_begin()
    if db._FREEZE_SYNC["day"] != date.today().isoformat() and current_role():
        con = db.get_db()   # once a day: dated freezes start/end by themselves
        try:
            db.sync_freeze_status(con)
        finally:
            con.close()


@app.teardown_request
def _page_read_cache_end(exc=None):
    db.read_cache_end()
    if db.req_conns_end():    # a handler forgot close(): hand the slot back, and say where
        app.logger.warning("connection left open by %s %s", request.method, request.endpoint)


@app.before_request
def daily_backup_hook():
    t = date.today().isoformat()
    if db.is_postgres():
        return                     # Supabase backs up the database; cloud disks are read-only
    slug = db.current_academy()
    if _last_backup_check.get(slug) != t:
        _last_backup_check[slug] = t
        try:                       # a full disk or a missing file must never turn the day's first page view into a 500
            db.backup_db()
            con = db.get_db()
            try:
                excel_io.weekly_auto_export(con, EXPORTS_DIR, "academy-export-" if slug == "amman" else slug + "-export-")
            finally:
                con.close()
        except Exception:
            app.logger.exception("daily backup/export failed for %s", slug)


def current_lang():
    lang = request.cookies.get("lang", "en")
    return lang if lang in ("en", "ar") else "en"


@app.route("/lang/<code>")
def set_lang(code):
    resp = redirect(_back(url_for("home")))
    if code in ("en", "ar"):
        resp.set_cookie("lang", code, max_age=60 * 60 * 24 * 365)
    return resp


@app.context_processor
def inject_globals():
    lang = current_lang()
    return {
        "role": current_role(), "DAY_AR": DAY_AR, "lang": lang,
        "pin_login": not feat_staff.has_owner(),
        "dir": "rtl" if lang == "ar" else "ltr",
        "t": lambda key, **kw: translate(lang, key, **kw),
        "wa_num": jordan_wa_number,
        "BUILD": BUILD, "ASSET_V": ASSET_V, "academy_slug": session.get("academy") or "",
        "academy": db.academy_info(),
        "coach_name": session.get("coach_name") if current_role() == "coach" else None,
        "logo_svg_uri": LOGO_SVG_URI,
    }


LOGO_SVG_URI = urllib.parse.quote(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-10 -40 350 232">'
    '<path fill="#6EA3EE" d="M0 0H106C142 0 162 20 152 50L146 68H114L120 50C124 37 117 30 104 30H32V104H0Z"/>'
    '<path fill="#4A4B50" d="M0 128C0 124 3 122 7 122H110C127 122 137 116 145 102L203 5C205 2 208 0 212 0H238'
    'C242 0 245 2 247 5L330 152H296L225 26L177 110C160 140 140 152 108 152H7C3 152 0 150 0 146Z"/>'
    '<path fill="#4A4B50" d="M201 97H287L301 122H187Z"/></svg>')


# ---------------- helpers ----------------

def marker():
    """Who is acting: the coach's own name, or "admin"."""
    if session.get("staff_id") and feat_staff.me():
        return feat_staff.me()["name"]
    return session.get("coach_name") if current_role() == "coach" else "admin"


def _iso(v):
    """A clean YYYY-MM-DD string or None (guards date fields from the browser)."""
    try:
        return date.fromisoformat((v or "").strip()[:10]).isoformat()
    except (ValueError, AttributeError):
        return None


def _shift_month(d, delta):
    y = d.year + (d.month - 1 + delta) // 12
    m = (d.month - 1 + delta) % 12 + 1
    return date(y, m, 1)


def month_options(con=None, back=15, fwd=2):
    """Every recent month is selectable (not just months that already have data),
    plus any historical month that does have records."""
    base = date.today().replace(day=1)
    opts = {_shift_month(base, i).strftime("%Y-%m") for i in range(-back, fwd + 1)}
    if con is not None:
        for table in ("payments", "expenses"):
            try:
                for r in con.execute(f"SELECT DISTINCT substr(date,1,7) m FROM {table}").fetchall():
                    if r["m"]:
                        opts.add(r["m"])
            except Exception:
                pass
    return sorted(opts, reverse=True)


def jordan_wa_number(phone):
    """07XXXXXXXX -> 9627XXXXXXXX for wa.me links."""
    p = re.sub(r"\D", "", phone or "")
    if p.startswith("07") and len(p) == 10:
        return "962" + p[1:]
    if p.startswith("9627"):
        return p
    return p


def wa_link(phone, text):
    return f"https://wa.me/{jordan_wa_number(phone)}?text={urllib.parse.quote(text)}"


def render_template_msg(tpl, name, sessions_left=None, price=None):
    msg = tpl.replace("[الاسم]", name)
    if sessions_left is not None:
        msg = msg.replace("[X]", str(sessions_left))
    if price is not None:
        msg = msg.replace("[السعر]", str(price))
    return msg


def with_owed_wa(owed):
    """Attach a polite WhatsApp reminder link to every row of money_owed()."""
    for r in owed["rows"]:
        if r.get("phone"):
            msg = (f"مرحبا، ضايل على {r['name']} مبلغ {r['total']:g} دينار لأكاديمية Wolves Sports Academy. "
                   "بنقدّر تسديده بأقرب وقت، ويعطيكم العافية.")
            r["wa"] = wa_link(r["phone"], msg)
    return owed


def next_training_day(settings, from_date=None):
    """Today if it's a training day, else the next training day."""
    d = from_date or date.today()
    tdays = set(settings.get("training_days") or [])
    for i in range(8):
        cand = d + timedelta(days=i)
        if cand.strftime("%A") in tdays:
            return cand
    return d


def player_sub_info(con, player, settings=None):
    """Active-subscription summary dict for a player row."""
    settings = settings or db.get_settings()
    sub = db.get_active_subscription(con, player["id"], settings)
    if not sub:
        # is there a recent non-active sub? (for "needs renewal" context)
        last = next(iter(db._player_subs(con, player["id"])), None)
        return {"active": False, "sub": dict(last) if last else None, "left": 0, "days_left": 0,
                "upcoming": False, "next_session": None, "needs_renewal": True}
    prog = db.sub_progress(con, sub, settings)
    upcoming = date.fromisoformat(sub["start_date"]) > date.today()
    return {"active": True, "sub": dict(sub), "left": prog["left"], "used": prog["used"],
            "days_left": prog["days_left"], "upcoming": upcoming,
            "next_session": next((d.isoformat() for d in prog["dates"] if d >= date.today()), None),
            "needs_renewal": not upcoming and (prog["left"] <= 2 or prog["days_left"] <= 5)}


def _standing(con):
    import feat_renewals                    # one rule for "active": running package or frozen
    return feat_renewals.standing(con, sys.modules[__name__])


def _live_by_group(con, live):
    out = {}
    for r in con.execute("SELECT id, group_id FROM players").fetchall():
        if r["id"] in live:
            out[r["group_id"]] = out.get(r["group_id"], 0) + 1
    return out


# ---------------- pages ----------------

@app.route("/")
def home():
    role = current_role()
    if role is None:
        return redirect(url_for("login"))
    if role == "coach":
        return redirect(url_for("attendance_page"))
    if role == "staff":
        return redirect(feat_staff.landing())
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
@require_role("admin")
def dashboard():
    con = db.get_db()
    st = db.get_settings()
    month = date.today().strftime("%Y-%m")
    today = date.today().isoformat()
    live = _standing(con)["live"]
    recent = (date.today() - timedelta(days=90)).isoformat()

    kpis = {
        "active_players": len(live),
        "present_today": con.execute(
            "SELECT COUNT(*) c FROM attendance WHERE session_date=? AND status='present'", (today,)).fetchone()["c"],
        "revenue_month": con.execute(
            "SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?", (month + "%",)).fetchone()["s"],
        "unpaid_count": db.unpaid_sessions(con),
        "attendance_rate": db.month_attendance_rate(con, month),
    }

    # renewal alerts
    alerts = []
    players = con.execute(
        "SELECT p.*, g.name_ar AS group_name FROM players p LEFT JOIN groups g ON g.id=p.group_id "
        "WHERE p.status='active' ORDER BY p.full_name").fetchall()
    for p in players:
        info = player_sub_info(con, p, st)
        if not info["active"] and (info["sub"] or {}).get("expiry_date", "") < recent:
            continue                        # gone 3 months: the renewals "No subscription" list has them
        if info["needs_renewal"]:
            left = info["left"] if info["active"] else 0
            msg = render_template_msg(st["template_renewal"], p["full_name"], left, st["monthly_price"])
            alerts.append({
                "player": dict(p), "left": left,
                "days_left": info["days_left"] if info["active"] else 0,
                "active": info["active"],
                "used": info.get("used", 0) if info["active"] else 0,
                "total": (info["sub"] or {}).get("sessions_total") or st["sessions_per_month"],
                "wa": wa_link(p["guardian_phone"] or p["parent2_phone"] or p["phone"], msg),
            })
    # ranked like a departures board: lapsed first, then fewest days left
    alerts.sort(key=lambda a: (a["active"], a["days_left"], a["left"]))

    # unpaid sessions list
    unpaid = con.execute(
        "SELECT a.session_date, p.id AS pid, p.full_name, p.guardian_phone, g.name_ar AS group_name "
        "FROM attendance a JOIN players p ON p.id=a.player_id LEFT JOIN groups g ON g.id=a.group_id "
        "WHERE a.unpaid=1 AND p.status NOT IN ('left','callback') ORDER BY a.session_date DESC").fetchall()

    # players a coach added, waiting for admin approval
    pending = con.execute(
        "SELECT p.id, p.full_name, p.guardian_phone, p.added_by, "
        + ("COALESCE(NULLIF(g.name_en,''), g.name_ar)" if current_lang() == "en" else "COALESCE(NULLIF(g.name_ar,''), g.name_en)")
        + " AS group_name FROM players p "
        "LEFT JOIN groups g ON g.id=p.group_id WHERE p.status='pending' ORDER BY p.id DESC").fetchall()

    # charts data
    att_sessions = con.execute(
        "SELECT session_date, SUM(status='present') present FROM attendance "
        "GROUP BY session_date ORDER BY session_date DESC LIMIT 12").fetchall()
    att_chart = [{"d": r["session_date"][5:], "v": r["present"]} for r in reversed(att_sessions)]
    rev_rows = con.execute(
        "SELECT substr(date,1,7) m, SUM(amount) s FROM payments GROUP BY m ORDER BY m DESC LIMIT 6").fetchall()
    rev_chart = [{"d": r["m"], "v": r["s"]} for r in reversed(rev_rows)]
    grp_rows = con.execute(
        "SELECT id, name_ar n FROM groups").fetchall()
    in_group = _live_by_group(con, live)
    grp_chart = [{"d": r["n"], "v": in_group.get(r["id"], 0)} for r in grp_rows]

    # birthdays this month
    mm = date.today().strftime("%m")
    bdays = [dict(p) for p in players if p["birth_date"] and p["birth_date"][5:7] == mm]
    fin = db.finance(con, month, st)
    owed = with_owed_wa(db.money_owed(con, st))
    balance = db.cash_balance(con, st)
    projection = db.month_projection(con, st)
    frozen_count = con.execute("SELECT COUNT(*) c FROM players WHERE status='frozen'").fetchone()["c"]
    today_costs = db.session_costs_on(con, today)
    salaries_owed = db.salaries_unpaid(con)
    today_training = db.is_training_day(today, st)
    con.close()
    return render_template("dashboard.html", kpis=kpis, alerts=alerts, unpaid=unpaid,
                           pending=pending, att_chart=att_chart, rev_chart=rev_chart,
                           grp_chart=grp_chart, bdays=bdays, fin=fin, public_url=PUBLIC_URL["url"],
                           owed=owed, balance=balance, projection=projection,
                           frozen_count=frozen_count, today_training=today_training,
                           today_costs=today_costs, salaries_owed=salaries_owed,
                           presets=st.get("cost_presets") or [],
                           today=today, month=month)


# ---------------- players ----------------

@app.route("/players")
@require_role("admin")
def players_page():
    con = db.get_db()
    q = (request.args.get("q") or "").strip()
    group_id = request.args.get("group") or ""
    gender = request.args.get("gender") or ""
    status = request.args.get("status") or ""
    renewal = request.args.get("renewal") == "1"
    if status == "renewal":                        # the Status dropdown's "Needs renewal"
        status, renewal = "", True
    pkg = status if status in ("withpkg", "nopkg", "noprice") else ""   # package filters
    if pkg == "noprice" and not feat_staff.sees_money():
        pkg = status = ""
    if pkg:
        status = "active"
    standing_filter = not pkg and status in ("active", "inactive")   # by subscription, not the stored flag
    limit = max(60, min(5000, request.args.get("limit", type=int) or 60))   # long lists load 60 at a time
    school = request.args.get("school")            # None = any, "" = no school set
    if school == "__all":
        school = None
    sort = request.args.get("sort") if request.args.get("sort") in ("name", "school", "group", "age") else "name"

    gcol = "COALESCE(NULLIF(g.name_en,''), g.name_ar)" if current_lang() == "en" else "COALESCE(NULLIF(g.name_ar,''), g.name_en)"
    sql = f"SELECT p.*, {gcol} AS group_name FROM players p LEFT JOIN groups g ON g.id=p.group_id WHERE 1=1"
    args = []
    if q:
        sql += (" AND (LOWER(p.full_name) LIKE ? OR LOWER(p.school) LIKE ? OR p.phone LIKE ? "
                "OR p.guardian_phone LIKE ? OR p.parent2_phone LIKE ?)")
        args += [f"%{q.lower()}%"] * 5
    if school is not None:
        sql += " AND COALESCE(p.school,'')=?"
        args.append(school.strip())
    if group_id:
        sql += " AND p.group_id=?"
        args.append(group_id)
    if gender:
        sql += " AND p.gender=?"
        args.append(gender)
    if status and not standing_filter:
        sql += " AND p.status=?"
        args.append(status)
    sql += {"name": " ORDER BY p.full_name", "school": " ORDER BY COALESCE(NULLIF(p.school,''),'~'), p.full_name",
            "group": " ORDER BY g.id, p.full_name", "age": " ORDER BY p.birth_date DESC, p.full_name"}[sort]
    rows = con.execute(sql, args).fetchall()
    live = _standing(con)["live"]
    if standing_filter:
        rows = [r for r in rows if (r["id"] in live) == (status == "active") and r["status"] != "pending"]

    st = db.get_settings()
    players = []
    whole = renewal or pkg     # these filters need every player's package; otherwise only the shown page
    for p in (rows if whole else rows[:limit]):
        info = player_sub_info(con, p, st)
        if renewal and not info["needs_renewal"]:
            continue
        if (pkg == "withpkg" and not info["active"]) or (pkg == "nopkg" and info["active"]):
            continue
        if pkg == "noprice" and not (info["active"] and not (info["sub"] or {}).get("price")):
            continue
        players.append({"p": dict(p), "info": info})
    total = len(players) if whole else len(rows)
    players = players[:limit]
    groups = con.execute("SELECT * FROM groups").fetchall()
    # counts for the group tabs / status filter (unfiltered, so tabs stay stable)
    group_counts = {r["group_id"]: r["c"] for r in con.execute(
        "SELECT group_id, COUNT(*) c FROM players WHERE status IN ('active','frozen','pending') GROUP BY group_id")}
    status_counts = {r["status"]: r["c"] for r in con.execute(
        "SELECT status, COUNT(*) c FROM players GROUP BY status")}
    everyone = sum(status_counts.values())
    status_counts["inactive"] = everyone - status_counts.get("pending", 0) - len(live)
    status_counts["active"] = len(live)
    # schools with player counts, for the school filter / sorting
    schools = con.execute("SELECT COALESCE(school,'') s, COUNT(*) c FROM players WHERE status IN ('active','frozen','pending') "
                          "GROUP BY COALESCE(school,'') ORDER BY c DESC, s").fetchall()
    con.close()
    return render_template("players.html", players=players, groups=groups, total=total, limit=limit,
                           group_counts=group_counts, status_counts=status_counts, schools=schools,
                           q=q, f_group=group_id, f_gender=gender, f_status=pkg or status, f_renewal=renewal,
                           f_school=school, f_sort=sort)


# ---- quick setup: fix groups / gender / packages for many players fast ----

@app.route("/players/setup")
@require_role("admin")
def players_setup():
    """One screen to sort out hundreds of players: group, gender, birth date and the
    package (price, start, paid), row by row or for a whole selection at once."""
    con = db.get_db()
    st = db.get_settings()
    q = (request.args.get("q") or "").strip().lower()
    need = request.args.get("need") or ""
    group_id = request.args.get("group") or ""
    limit = max(40, min(2000, request.args.get("limit", type=int) or 40))
    sql = "SELECT * FROM players WHERE status IN ('active','frozen','pending')"
    args = []
    if q:
        sql += " AND (LOWER(full_name) LIKE ? OR phone LIKE ? OR guardian_phone LIKE ?)"
        args += [f"%{q}%"] * 3
    if group_id == "none" or need == "nogroup":
        sql += " AND group_id IS NULL"
    elif group_id:
        sql += " AND group_id=?"
        args.append(group_id)
    if need == "nobirth":
        sql += " AND COALESCE(birth_date,'')=''"
    rows = con.execute(sql + " ORDER BY full_name", args).fetchall()
    out = []
    whole = need in ("noprice", "nopkg", "renewal")
    for p in (rows if whole else rows[:limit]):
        info = player_sub_info(con, p, st)
        sub = info["sub"] if info["active"] else None
        if need == "noprice" and not (sub and not sub.get("price")):
            continue
        if need == "nopkg" and sub:
            continue
        if need == "renewal" and not info["needs_renewal"]:
            continue
        out.append({"p": p, "info": info, "sub": sub})
    total = len(out) if whole else len(rows)
    groups = con.execute("SELECT * FROM groups ORDER BY id").fetchall()
    counts = {
        "nogroup": con.execute("SELECT COUNT(*) n FROM players WHERE group_id IS NULL "
                               "AND status IN ('active','frozen','pending')").fetchone()["n"],
        "noprice": con.execute("SELECT COUNT(*) n FROM subscriptions WHERE status='active' AND COALESCE(price,0)=0")
        .fetchone()["n"],
    }
    con.close()
    return render_template("players_setup.html", rows=out[:limit], total=total, limit=limit, groups=groups,
                           q=request.args.get("q") or "", need=need, f_group=group_id, counts=counts,
                           settings=st, today=date.today().isoformat())


def _quick_apply(con, pid, d, st):
    """Apply one quick-setup change set to a player. Keys present in d are changed:
    group_id, gender, birth_date, price, start_date, sessions, paid (bool), renew (bool)."""
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if not p:
        return None
    if "group_id" in d:
        con.execute("UPDATE players SET group_id=? WHERE id=?", (int(d["group_id"]) if str(d["group_id"]).isdigit() else None, pid))
    if d.get("gender") in ("M", "F"):
        con.execute("UPDATE players SET gender=? WHERE id=?", (d["gender"], pid))
    if "birth_date" in d:
        con.execute("UPDATE players SET birth_date=? WHERE id=?", (_iso(d["birth_date"]) or "", pid))
    con.commit()
    price = d.get("price")
    price = float(price) if price not in (None, "") else None
    start = _iso(d.get("start_date"))
    sessions = int(d["sessions"]) if str(d.get("sessions") or "").isdigit() else None
    info = player_sub_info(con, p, st)
    sub = info["sub"] if info["active"] else None
    if d.get("renew"):   # next package, starting the day after the current one ends
        if not start:
            start = date.today().isoformat()
            if sub and sub.get("expiry_date") and sub["expiry_date"] >= start:
                start = (date.fromisoformat(sub["expiry_date"]) + timedelta(days=1)).isoformat()
        db.create_subscription(con, pid, start, price=price, sessions_total=sessions,
                               amount=None if d.get("paid") else 0)
    elif price is not None or start or sessions:
        if sub:
            db.update_subscription(con, sub["id"], start_date=start, price=price, sessions_total=sessions)
            if d.get("paid"):   # settle what's still open on this package
                paid = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE subscription_id=?",
                                   (sub["id"],)).fetchone()["s"]
                rest = (price if price is not None else (sub.get("price") or 0)) - paid
                if rest > 0:
                    db.add_payment(con, pid, rest, sub_id=sub["id"])
            db.refresh_unpaid(con, pid, st)
        else:
            db.create_subscription(con, pid, start or date.today().isoformat(), price=price, sessions_total=sessions,
                                   amount=None if d.get("paid") else 0)
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    info = player_sub_info(con, p, st)
    s = info["sub"] if info["active"] else None
    return {"id": pid, "group_id": p["group_id"], "gender": p["gender"], "birth_date": p["birth_date"],
            "price": (s or {}).get("price"), "start": (s or {}).get("start_date"), "left": info["left"],
            "expiry": (s or {}).get("expiry_date"), "active": info["active"]}


@app.route("/api/players/quick", methods=["POST"])
@require_role("admin")
def api_players_quick():
    """Save one row of Quick setup, or the same change for many players (ids)."""
    data = request.get_json(force=True)
    ids = [int(i) for i in (data.get("ids") or [data.get("id")]) if str(i).isdigit()][:2000]
    change = {k: v for k, v in (data.get("set") or {}).items()
              if k in ("group_id", "gender", "birth_date", "price", "start_date", "sessions", "paid", "renew")}
    con = db.get_db()
    st = db.get_settings()
    out = [r for r in (_quick_apply(con, pid, change, st) for pid in ids) if r]
    con.close()
    return jsonify({"ok": True, "players": out})


def _name_parts(src):
    """(first, middle, last) trimmed. Invisible format characters (zero-width, bidi marks, soft hyphen:
    what a paste from WhatsApp or Word brings) are dropped; control characters count as spaces."""
    def get(k):
        s = "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(src.get(k) or "")
                    if unicodedata.category(c) != "Cf")
        return " ".join(s.split())[:60]
    return get("first_name"), get("middle_name"), get("last_name")


def _name3(src):
    """(first, middle, last) from the three name fields, or None unless all three have text.
    Control and zero-width characters count as spaces, so a part of only those is empty."""
    parts = _name_parts(src)
    return parts if all(parts) else None


def _dup_player(con, parts, exclude_id=None):
    """Same person already on file: the full 3-part name, or first+last of an older 2-part record."""
    first, middle, last = parts
    return (db.find_duplicate_player(con, db.compose_name(*parts), exclude_id=exclude_id)
            or db.find_duplicate_player(con, f"{first} {last}", exclude_id=exclude_id))


@app.route("/players/new", methods=["GET", "POST"])
@app.route("/players/<int:pid>/edit", methods=["GET", "POST"])
@require_role("admin")
def player_form(pid=None):
    con = db.get_db()
    player = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone() if pid else None
    if pid and not player:
        con.close()
        abort(404)
    error = None
    if request.method == "POST":
        f = request.form
        gphone = (f.get("guardian_phone") or "").strip()
        mphone = (f.get("parent2_phone") or "").strip()
        first, middle, last = _name_parts(f)
        full = db.compose_name(first, middle, last)
        if any(ph and not re.fullmatch(r"07\d{8}", ph) for ph in (gphone, mphone)):
            error = translate(current_lang(), "invalid_guardian")
        elif not first or not last:
            error = translate(current_lang(), "w_name_required")
        elif not pid and not middle:                      # new players need all three; old records may have two
            error = translate(current_lang(), "nm3_required")
        elif dup := (db.find_duplicate_player(con, full, exclude_id=pid)
                     or (not pid and db.find_duplicate_player(con, f"{first} {last}"))):
            error = translate(current_lang(), "dup_player").replace("{n}", dup["full_name"])
            if dup["full_name"] != full:        # an older record without a middle name
                error += " " + translate(current_lang(), "nm3_twin_hint")
        elif db.academy_info()["model"] == "private" and __import__("feat_wolves_ops").form_error(f, player):
            error = translate(current_lang(), "wo_source_required")
        else:
            group_id, slots = _schedule_from_form(con, f)
            new_status = f.get("status") or "active"
            old_status = player["status"] if player else None
            # freezing goes through freeze_player below so the freeze history stays right
            stored_status = old_status if new_status == "frozen" or old_status == "frozen" else new_status
            vals = (full, first, middle, last, (f.get("school_new") or "").strip() or (f.get("school") or "").strip(),
                    f.get("birth_date") or "", f.get("gender") or "M",
                    (f.get("phone") or "").strip(), (f.get("guardian_name") or "").strip(), gphone,
                    (f.get("parent2_name") or "").strip(), mphone,
                    group_id, f.get("join_date") or date.today().isoformat(),
                    (f.get("notes") or "").strip(), stored_status or "active",
                    1 if f.get("trial_used") else 0, slots)
            cols = ("full_name,first_name,middle_name,last_name,school,birth_date,gender,phone,guardian_name,"
                    "guardian_phone,parent2_name,parent2_phone,group_id,join_date,notes,status,trial_used,slots")
            if player:
                feat_staff.note(f"edited player #{pid} {full}" + (f", group {player['group_id']} -> {group_id}"
                                if player["group_id"] != group_id else ""))
                con.execute(f"UPDATE players SET {', '.join(c + '=?' for c in cols.split(','))} WHERE id=?",
                            vals + (pid,))
                con.commit()
                if db.academy_info()["model"] == "private":
                    __import__("feat_wolves_ops").save_form_fields(con, pid, f)
                __import__("feat_whatsapp").save_contact(con, pid, f)
                if new_status == "frozen" and old_status != "frozen":
                    db.freeze_player(con, pid)
                elif old_status == "frozen" and new_status != "frozen":
                    db.unfreeze_player(con, pid)
                    if new_status != "active":
                        con.execute("UPDATE players SET status=? WHERE id=?", (new_status, pid))
                        con.commit()
                con.close()
                return redirect(url_for("player_card", pid=pid))
            cur = con.execute(f"INSERT INTO players ({cols}) VALUES ({','.join('?' * len(vals))})", vals)
            con.commit()
            new_id = cur.lastrowid
            feat_staff.note(f"added player #{new_id} {full}")
            if db.academy_info()["model"] == "private":
                __import__("feat_wolves_ops").save_form_fields(con, new_id, f)
            __import__("feat_whatsapp").save_contact(con, new_id, f)
            if new_status == "frozen":
                db.freeze_player(con, new_id)
            # a new player normally means they just paid, start their subscription
            if f.get("create_sub") and feat_staff.sees_money():
                try:
                    db.create_subscription(
                        con, new_id,
                        f.get("sub_start") or f.get("join_date") or date.today().isoformat(),
                        price=(f.get("sub_price") or None),
                        sessions_total=(f.get("sub_sessions") or None),
                        method=(f.get("sub_method") or "cash"),
                        amount=(f.get("sub_paid") if f.get("sub_paid") not in (None, "") else (f.get("sub_price") or None)),
                        pay_date=_iso(f.get("sub_pay_date")), package_id=f.get("sub_package"),
                        bank_amount=f.get("sub_bank"))
                except ValueError:       # bad bank amount: the player is saved, finish the package on the card
                    con.close()
                    return redirect(url_for("player_card", pid=new_id) + "#renew")
            con.close()
            return redirect(url_for("player_card", pid=new_id))
    groups = con.execute("SELECT * FROM groups").fetchall()
    st = db.get_settings()
    used = [r["school"] for r in con.execute(
        "SELECT DISTINCT school FROM players WHERE COALESCE(school,'')!='' ORDER BY school").fetchall()]
    # schools already used first (incl. any typed once), then the known Amman list
    schools = used + sorted(s for s in AMMAN_SCHOOLS if s.lower() not in {u.lower() for u in used})
    con.close()
    gsl = {g["id"]: db.group_slots(g) for g in groups}
    # ticked schedule boxes: what was just submitted, else the player's own schedule
    if request.method == "POST":
        picked = set(request.form.getlist("slot"))
    else:
        picked = set()
        for tok in (db.player_tokens(player) if player else []):
            gid, day = tok.split(":", 1)
            gs = gsl.get(int(gid)) if gid.isdigit() else None
            if day == "*" and gs:
                picked |= {f"{gid}:{s['day']}" for s in gs}
            else:
                picked.add(tok)
    return render_template("player_form.html", player=player, groups=groups, error=error, gsl=gsl, picked=picked,
                           settings=st, today=date.today().isoformat(), schools=schools, form=request.form)


def _schedule_from_form(con, f):
    """(group_id, slots) from the player form: ticked days of any group. A group whose
    every day is ticked is stored as 'gid:*' so later changes to that group carry over."""
    group_id = int(f.get("group_id")) if (f.get("group_id") or "").isdigit() else None
    picked = [s for s in f.getlist("slot") if ":" in s]
    if not picked:
        return group_id, ""
    by_group = {}
    for s in picked:
        gid, day = s.split(":", 1)
        if gid.isdigit():
            by_group.setdefault(int(gid), set()).add(day)
    groups = {g["id"]: g for g in con.execute("SELECT * FROM groups").fetchall()}
    toks = []
    for gid, days in by_group.items():
        if gid not in groups:
            continue
        gdays = set(db.group_days(groups[gid]))
        toks += [f"{gid}:*"] if ("*" in days or (gdays and gdays <= days)) else [f"{gid}:{d}" for d in sorted(days)]
    if group_id is None and toks:
        group_id = int(toks[0].split(":")[0])
    return group_id, db.tokens_to_store(group_id, toks)


@app.route("/api/suggest-group")
@require_role("admin")
def api_suggest_group():
    con = db.get_db()
    gid = db.suggest_group(con, request.args.get("birth_date", ""), request.args.get("gender", "M"))
    con.close()
    return jsonify({"group_id": gid})


@app.route("/players/<int:pid>")
@require_role("admin")
def player_card(pid):
    con = db.get_db()
    gcol = "COALESCE(NULLIF(g.name_en,''), g.name_ar)" if current_lang() == "en" else "COALESCE(NULLIF(g.name_ar,''), g.name_en)"
    p = con.execute(
        f"SELECT p.*, {gcol} AS group_name, tm.name AS team_name FROM players p LEFT JOIN groups g ON g.id=p.group_id "
        "LEFT JOIN teams tm ON tm.id=p.team_id WHERE p.id=?",
        (pid,)).fetchone()
    if not p:
        con.close()
        abort(404)
    st = db.get_settings()
    info = player_sub_info(con, p)
    subs = con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date DESC", (pid,)).fetchall()
    pays = con.execute("SELECT * FROM payments WHERE player_id=? ORDER BY date DESC, id DESC", (pid,)).fetchall()
    att = con.execute(
        "SELECT * FROM attendance WHERE player_id=? ORDER BY session_date DESC LIMIT 30", (pid,)).fetchall()
    att_stats = db.attendance_rate(con, pid)
    balance = db.player_balance(con, pid)
    freezes = con.execute("SELECT * FROM player_freezes WHERE player_id=? ORDER BY start_date DESC",
                          (pid,)).fetchall()
    trial_row = con.execute(
        "SELECT session_date FROM attendance WHERE player_id=? AND trial=1 ORDER BY session_date LIMIT 1",
        (pid,)).fetchone()
    trial_date = trial_row["session_date"] if trial_row else None
    msg = render_template_msg(st["template_renewal"], p["full_name"], info["left"], st["monthly_price"])
    wa = wa_link(p["guardian_phone"] or p["parent2_phone"] or p["phone"], msg)
    prev_expiry, suggested_start = _renewal_start(info)
    schedule = _schedule_lines(con, p)
    con.close()
    if not feat_staff.sees_money():
        pays, subs, balance = [], [], 0
        if info.get("sub"):
            info = {**info, "sub": {**dict(info["sub"]), "price": None}}
        wa = wa_link(p["guardian_phone"] or p["parent2_phone"] or p["phone"], "")
    return render_template("player_card.html", p=p, info=info, subs=subs, pays=pays, att=att,
                           att_stats=att_stats, wa=wa, settings=st, prev_expiry=prev_expiry,
                           suggested_start=suggested_start, balance=balance, freezes=freezes,
                           trial_date=trial_date, today=date.today().isoformat(), schedule=schedule)


def _schedule_lines(con, p):
    """['Juniors: Sun/Tue 5:00', 'Youth: Sat 6:00'] for the player card."""
    lang = current_lang()
    groups = {g["id"]: g for g in con.execute("SELECT * FROM groups").fetchall()}
    out = []
    for tok in db.player_tokens(p):
        gid, day = tok.split(":", 1)
        g = groups.get(int(gid)) if gid.isdigit() else None
        if not g:
            continue
        slots = db.group_slots(g)
        if day != "*":
            slots = [s for s in slots if s["day"] == day]
        name = g["name_ar"] if lang == "ar" else g["name_en"]
        out.append((name, db.slots_label(slots, lang) or translate(lang, "w_grp_academy_days")))
    if not p["slots"]:   # just their group's days: the group name is already on the card
        g = groups.get(p["group_id"])
        lbl = db.slots_label(db.group_slots(g), lang) if g else ""
        return [lbl] if lbl else []
    merged = {}
    for name, lbl in out:   # "3:Sunday,3:Tuesday" -> one line per group
        merged.setdefault(name, []).append(lbl)
    return [f"{n}: {' · '.join(v)}" for n, v in merged.items()]


def _renewal_start(info):
    """Renewal start suggestion: the day after the current package ends (early
    renewal), else the day after the last package ended if it lapsed within
    ~5 weeks (forgot to renew), else today. Returns (prev_expiry, start)."""
    prev_expiry = None
    suggested_start = date.today().isoformat()
    if info["sub"] and info["sub"].get("expiry_date"):
        nxt = (date.fromisoformat(info["sub"]["expiry_date"]) + timedelta(days=1)).isoformat()
        if info["sub"]["expiry_date"] >= date.today().isoformat():
            prev_expiry = nxt
            suggested_start = nxt
        elif (date.today() - date.fromisoformat(nxt)).days <= 35:
            suggested_start = nxt
    return prev_expiry, suggested_start


@app.route("/api/players/<int:pid>/renew-info")
@require_role("admin")
def api_renew_info(pid):
    """What the quick-renew sheet on the attendance page needs for one player."""
    con = db.get_db()
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if not p:
        con.close()
        return jsonify({"error": "not_found"}), 404
    info = player_sub_info(con, p)
    _, start = _renewal_start(info)
    balance = db.player_balance(con, pid)
    con.close()
    return jsonify({"id": pid, "name": p["full_name"], "suggested_start": start,
                    "left": info["left"], "active": info["active"], "balance": balance})


def _no_player(con, pid):
    """A 404 reply (connection closed) when this academy has no player `pid`, else None. Ids repeat across the two
    academies, so an id from the other one is simply unknown here; without this the database foreign key answers 500."""
    if con.execute("SELECT 1 FROM players WHERE id=?", (pid,)).fetchone():
        return None
    con.close()
    return jsonify({"error": "not_found"}), 404


@app.route("/api/players/<int:pid>/renew", methods=["POST"])
@require_role("admin")
def api_renew(pid):
    data = request.get_json(force=True)
    con = db.get_db()
    if (gone := _no_player(con, pid)):
        return gone
    start = _iso(data.get("start_date")) or date.today().isoformat()
    try:
        sub_id, receipt = db.create_subscription(
            con, pid, start,
            price=data.get("price"), amount=data.get("amount"),
            sessions_total=data.get("sessions_total"),
            method=data.get("method", "cash"), note=data.get("note", ""),
            pay_date=_iso(data.get("pay_date")), package_id=data.get("package_id"),
            bank_amount=data.get("bank_amount"))
    except ValueError:
        con.close()
        return jsonify({"error": "bank_amount"}), 400
    sub = con.execute("SELECT expiry_date FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    con.close()
    feat_staff.note(f"renewed player #{pid}: price {data.get('price')}, paid {data.get('amount')}, receipt {receipt}")
    return jsonify({"ok": True, "subscription_id": sub_id, "receipt_no": receipt,
                    "expiry": sub["expiry_date"] if sub else None})


@app.route("/api/players/<int:pid>/pay", methods=["POST"])
@require_role("admin")
def api_pay(pid):
    """Money received toward a player's outstanding balance."""
    data = request.get_json(force=True)
    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return jsonify({"error": "amount"}), 400
    con = db.get_db()
    if (gone := _no_player(con, pid)):
        return gone
    try:
        receipt = db.add_payment(con, pid, amount, _iso(data.get("pay_date")),
                                 data.get("method", "cash"), (data.get("note") or "").strip(),
                                 bank_amount=data.get("bank_amount"))
    except ValueError:
        con.close()
        return jsonify({"error": "bank_amount"}), 400
    bal = db.player_balance(con, pid)
    con.close()
    feat_staff.note(f"payment {amount:g} from player #{pid}, receipt {receipt}")
    return jsonify({"ok": True, "receipt_no": receipt, "balance": bal})


@app.route("/api/sub-preview")
@require_role("admin")
def api_sub_preview():
    """Live preview for the renewal sheet: the dates a package would cover."""
    start = _iso(request.args.get("start")) or date.today().isoformat()
    n = max(1, min(200, request.args.get("sessions", type=int) or 12))
    st = db.get_settings()
    con = db.get_db()
    pid = request.args.get("pid", type=int)
    if pid:   # renewal: this player's own days, freezes and cancelled sessions
        dates = db.session_dates(start, n, st, db.player_skipper(con, pid, st), db.player_weekdays(con, pid))
    else:     # new-player form: the days ticked in its schedule
        wds = _weekdays_of_slots(con, request.args.get("slots", ""))
        dates = db.session_dates(start, n, st, None, wds)
    con.close()
    return jsonify({"start": start, "first": dates[0].isoformat() if dates else None,
                    "end": dates[-1].isoformat() if dates else None, "count": len(dates)})


def _weekdays_of_slots(con, slots_csv):
    """'3:Sunday,4:*' -> weekday ints (None = academy days)."""
    groups = {g["id"]: g for g in con.execute("SELECT * FROM groups").fetchall()}
    return db.weekdays_of({"group_id": None, "slots": slots_csv}, groups)


@app.route("/api/players/<int:pid>/freeze", methods=["POST"])
@require_role("admin")
def api_freeze(pid):
    data = request.get_json(silent=True) or {}
    con = db.get_db()
    if (gone := _no_player(con, pid)):
        return gone
    db.freeze_player(con, pid, _iso(data.get("date")), _iso(data.get("until")))
    con.close()
    return jsonify({"ok": True})


@app.route("/freezes/<int:fid>/delete", methods=["POST"])
@require_role("admin")
def freeze_delete(fid):
    """Remove a planned or mistaken freeze period."""
    con = db.get_db()
    row = con.execute("SELECT player_id FROM player_freezes WHERE id=?", (fid,)).fetchone()
    if row:
        con.execute("DELETE FROM player_freezes WHERE id=?", (fid,))
        con.commit()
        db.sync_freeze_status(con, force=True)
        db.refresh_unpaid(con, row["player_id"])
    con.close()
    return redirect(url_for("player_card", pid=row["player_id"]) if row else url_for("players_page"))


@app.route("/api/players/<int:pid>/unfreeze", methods=["POST"])
@require_role("admin")
def api_unfreeze(pid):
    data = request.get_json(silent=True) or {}
    con = db.get_db()
    if (gone := _no_player(con, pid)):
        return gone
    db.unfreeze_player(con, pid, _iso(data.get("date")))
    con.close()
    return jsonify({"ok": True})


@app.route("/api/players/<int:pid>/approve", methods=["POST"])
@require_role("admin")
def api_approve(pid):
    con = db.get_db()
    con.execute("UPDATE players SET status='active' WHERE id=? AND status='pending'", (pid,))
    feat_staff.note(f"approved player #{pid}")
    con.commit()
    con.close()
    return jsonify({"ok": True})


@app.route("/api/players/<int:pid>/reject", methods=["POST"])
@require_role("admin")
def api_reject(pid):
    """Reject a pending player. Delete if they have no records yet, else mark 'left'."""
    con = db.get_db()
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if p and p["status"] == "pending":
        has_att = con.execute("SELECT 1 FROM attendance WHERE player_id=? LIMIT 1", (pid,)).fetchone()
        has_pay = con.execute("SELECT 1 FROM payments WHERE player_id=? LIMIT 1", (pid,)).fetchone()
        if has_att or has_pay:
            con.execute("UPDATE players SET status='left' WHERE id=?", (pid,))
        else:
            con.execute("DELETE FROM players WHERE id=?", (pid,))
        con.commit()
    con.close()
    return jsonify({"ok": True})


@app.route("/players/<int:pid>/delete", methods=["POST"])
@require_role("admin")
def player_delete(pid):
    con = db.get_db()
    db.delete_player(con, pid)
    con.close()
    return redirect(url_for("players_page"))


@app.route("/api/players/<int:pid>/delete", methods=["POST"])
@require_role("admin")
def api_player_delete(pid):
    """Remove a player added by mistake, straight from the attendance sheet."""
    con = db.get_db()
    p = con.execute("SELECT full_name FROM players WHERE id=?", (pid,)).fetchone()
    if not p:
        con.close()
        return jsonify({"error": "not_found"}), 404
    db.delete_player(con, pid)
    con.close()
    print("[players] deleted by admin:", pid)
    return jsonify({"ok": True, "name": p["full_name"]})


@app.route("/subscriptions/<int:sid>/edit", methods=["POST"])
@require_role("admin")
def subscription_edit(sid):
    f = request.form
    con = db.get_db()
    sub = con.execute("SELECT player_id FROM subscriptions WHERE id=?", (sid,)).fetchone()
    if sub:
        db.update_subscription(
            con, sid,
            start_date=(f.get("start_date") or None),
            sessions_total=(f.get("sessions_total") or None),
            sessions_used=(f.get("sessions_used") or None),
            price=(f.get("price") or None),
            expiry_date=(f.get("expiry_date") or None),
            status=(f.get("status") or None))
    pid = sub["player_id"] if sub else None
    feat_staff.note(f"edited subscription #{sid} of player #{pid}: price {f.get('price')}, sessions {f.get('sessions_total')}")
    con.close()
    return redirect(url_for("player_card", pid=pid) if pid else url_for("players_page"))


@app.route("/payments/<int:pay_id>/edit", methods=["POST"])
@require_role("admin")
def payment_edit(pay_id):
    """Fix a payment recorded with the wrong amount / method / date."""
    f = request.form
    con = db.get_db()
    pay = con.execute("SELECT * FROM payments WHERE id=?", (pay_id,)).fetchone()
    if pay:
        amount = float(f.get("amount") or pay["amount"])
        method = (f.get("method") or pay["method"]).strip()
        pdate = (f.get("date") or pay["date"]).strip()
        note = (f.get("note") if f.get("note") is not None else pay["note"]).strip()
        try:   # CliQ: what reached the bank (blank = the same as amount); other methods clear it
            bank = db.norm_bank(amount, method, f["bank_amount"] if "bank_amount" in f else pay["bank_amount"])
        except ValueError:
            con.close()
            return jsonify({"error": "bank_amount"}), 400
        con.execute("UPDATE payments SET amount=?, method=?, date=?, note=?, bank_amount=? WHERE id=?",
                    (amount, method, pdate, note, bank, pay_id))
        feat_staff.note(f"edited payment #{pay_id}: {pay['amount']:g} {pay['method']} {pay['date']} -> {amount:g} {method} {pdate}")
        con.commit()
    pid = pay["player_id"] if pay else None
    con.close()
    return redirect(security.safe_local(request.form.get("back")) if request.form.get("back") else (url_for("player_card", pid=pid) if pid else url_for("payments_page")))


@app.route("/payments/<int:pay_id>/delete", methods=["POST"])
@require_role("admin")
def payment_delete(pay_id):
    con = db.get_db()
    pay = con.execute("SELECT player_id FROM payments WHERE id=?", (pay_id,)).fetchone()
    pid = pay["player_id"] if pay else None
    con.execute("DELETE FROM payments WHERE id=?", (pay_id,))
    con.commit()
    con.close()
    return redirect(security.safe_local(request.form.get("back")) if request.form.get("back") else (url_for("player_card", pid=pid) if pid else url_for("payments_page")))


@app.route("/settings/reset-finance", methods=["POST"])
@require_role("admin")
def reset_finance():
    """Danger zone: wipe all money records. Needs the word RESET typed in."""
    if (request.form.get("confirm_word") or "").strip().upper() != "RESET":
        return redirect(url_for("settings_page", reset="typo") + "#danger")
    con = db.get_db()
    counts = db.reset_finance(con, include_recurring=bool(request.form.get("include_recurring")))
    con.close()
    print("[finance] reset by admin:", counts)
    return redirect(url_for("settings_page", reset="done") + "#danger")


@app.route("/subscriptions/<int:sid>/delete", methods=["POST"])
@require_role("admin")
def subscription_delete(sid):
    con = db.get_db()
    sub = con.execute("SELECT player_id FROM subscriptions WHERE id=?", (sid,)).fetchone()
    pid = sub["player_id"] if sub else None
    db.delete_subscription(con, sid, drop_payments=bool(request.form.get("drop_payments")))
    con.close()
    return redirect(url_for("player_card", pid=pid) if pid else url_for("players_page"))


# ---------------- attendance ----------------

@app.route("/attendance")
@require_role("admin", "coach")
def attendance_page():
    con = db.get_db()
    st = db.get_settings()
    groups = con.execute("SELECT * FROM groups").fetchall()
    con.close()
    # always default to today (Jordan time); coach can step days with the arrows
    default_date = date.today().isoformat()
    schedule = [{"from": f.isoformat(), "days": [n for n in db.WEEKDAY_NAMES if db._WD[n] in w]}
                for f, w in db.schedule_entries(st)]
    closed = sorted(d.isoformat() for d in db.closed_dates(st))
    closed_groups = [f'{c["date"]}|{c["group_id"]}' for c in st.get("closed_days") or []
                     if isinstance(c, dict) and c.get("group_id")]
    gdays = {g["id"]: db.group_days(g) for g in groups}
    glabel = {g["id"]: db.slots_label(db.group_slots(g), current_lang()) or g["time_slot"] for g in groups}
    return render_template("attendance.html", groups=groups, default_date=default_date, gdays=gdays, glabel=glabel,
                           today=default_date, schedule=schedule, closed=closed, closed_groups=closed_groups,
                           settings=st, real_today=date.today().isoformat())


def _roster(con, gid, sdate, statuses=("active", "frozen", "pending")):
    """Players on group gid's sheet for sdate: its members on that weekday, incl. players
    from other groups who picked this group's day (see database.on_roster)."""
    g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    rows = con.execute("SELECT * FROM players WHERE status IN (%s) ORDER BY full_name"
                       % ",".join("?" * len(statuses)), statuses).fetchall()
    return [p for p in rows if db.on_roster(p, gid, sdate, g)], g


def _group_trains(g, sdate, st):
    days = db.group_days(g) if g else []
    if not days:
        return db.is_training_day(sdate, st)
    d = date.fromisoformat(sdate)
    return db.WEEKDAY_NAMES[d.weekday()] in days and d not in db.closed_dates(st)


def _tile(con, p, st, m=None):
    """One player tile on the attendance sheet."""
    info = player_sub_info(con, p, st)
    # early renewal already recorded: a newer package waits after the current one
    cur_start = (info["sub"] or {}).get("start_date") if info["active"] else None
    queued = bool(cur_start) and any(s["start_date"] > cur_start for s in db._player_subs(con, p["id"]))
    return {
        "id": p["id"], "name": p["full_name"], "queued": queued,
        "status": m["status"] if m else "none",
        "left": info["left"], "paid": info["active"],
        "total": (info["sub"] or {}).get("sessions_total") or 0 if info["active"] else 0,
        "unpaid": bool(m and m["unpaid"]) and feat_staff.sees_money(),
        "trial": bool(m and "trial" in m.keys() and m["trial"]),
        # never paid and never had the free trial: the first session is free
        "trial_ok": not p["trial_used"] and not db._player_subs(con, p["id"]),
        "pending": p["status"] == "pending",
    }


def _off_sheet(con, p, st, marked):
    """True for a player whose package ran out: no active subscription, not a first-timer
    still owed the free trial, and nothing recorded for this day. They are handled from the
    dashboard renewal list / player card until they renew, so they stay off the sheet."""
    if marked or p["status"] == "pending":
        return False
    if db.get_active_subscription(con, p["id"], st):
        return False
    has_subs = bool(db._player_subs(con, p["id"]))
    return has_subs or bool(p["trial_used"])


@app.route("/api/attendance")
@require_role("admin", "coach")
def api_attendance_list():
    gid = request.args.get("group", type=int)
    sdate = request.args.get("date") or date.today().isoformat()
    sdate = _iso(sdate) or date.today().isoformat()
    con = db.get_db()
    st = db.get_settings()
    players, g = _roster(con, gid, sdate)
    marks = {r["player_id"]: r for r in con.execute(
        "SELECT * FROM attendance WHERE session_date=? AND group_id=?", (sdate, gid)).fetchall()}
    out, frozen = [], []
    for p in players:
        # frozen players are off the sheet: they can't be marked or billed
        if p["status"] == "frozen" or db.frozen_on(con, p["id"], sdate):
            frozen.append({"id": p["id"], "name": p["full_name"]})
            continue
        if _off_sheet(con, p, st, p["id"] in marks):
            continue
        out.append(_tile(con, p, st, marks.get(p["id"])))
    if db.academy_info()["model"] == "private":          # booked make-ups sit on that day's sheet
        have = {t["id"] for t in out}
        for m in con.execute("SELECT player_id FROM makeups WHERE group_id=? AND makeup_date=? "
                             "AND status IN ('booked','done')", (gid, sdate)).fetchall():
            mp = con.execute("SELECT * FROM players WHERE id=? AND status NOT IN ('left','callback')", (m["player_id"],)).fetchone()
            if mp and mp["id"] not in have:
                out.append({**_tile(con, mp, st, marks.get(mp["id"])), "makeup": True})
    con.close()
    return jsonify({"players": out, "frozen": frozen, "date": sdate, "training": _group_trains(g, sdate, st)})


@app.route("/api/players/brief")
@require_role("admin", "coach")
def api_players_brief():
    """Every current player (name + group) for the 'add an existing player' search."""
    con = db.get_db()
    lang = current_lang()
    rows = con.execute(
        "SELECT p.id, p.full_name, p.status, g.name_ar, g.name_en FROM players p LEFT JOIN groups g ON g.id=p.group_id "
        "WHERE p.status IN ('active','pending','frozen') ORDER BY p.full_name").fetchall()
    con.close()
    return jsonify([{"id": r["id"], "name": r["full_name"], "status": r["status"],
                     "group": (r["name_ar"] if lang == "ar" else r["name_en"]) or r["name_ar"] or ""} for r in rows])


@app.route("/api/attendance/add-existing", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_add_existing():
    """Put an existing player in this group: from now on they train with it on all its days."""
    data = request.get_json(force=True)
    pid, gid = int(data.get("player_id") or 0), int(data.get("group_id") or 0)
    sdate = _iso(data.get("date")) or date.today().isoformat()
    con = db.get_db()
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if not p or not con.execute("SELECT 1 FROM groups WHERE id=?", (gid,)).fetchone():
        con.close()
        return jsonify({"error": "missing"}), 400
    if not p["group_id"]:
        con.execute("UPDATE players SET group_id=? WHERE id=?", (gid, pid))
    else:
        toks = [t for t in db.player_tokens(p) if t.split(":")[0] != str(gid)] + [f"{gid}:*"]
        con.execute("UPDATE players SET slots=? WHERE id=?", (db.tokens_to_store(p["group_id"], toks), pid))
    con.commit()
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    m = con.execute("SELECT * FROM attendance WHERE player_id=? AND session_date=?", (pid, sdate)).fetchone()
    tile = _tile(con, p, db.get_settings(), m)
    con.close()
    return jsonify({"ok": True, "player": tile})


@app.route("/api/attendance/add-player", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_add_player():
    data = request.get_json(force=True)
    parts = _name3(data)
    gid = data.get("group_id")
    if not gid:
        return jsonify({"error": "missing"}), 400
    if not parts:
        return jsonify({"error": "name3", "msg": translate(current_lang(), "nm3_required")}), 400
    name = db.compose_name(*parts)
    gphone = (data.get("guardian_phone") or "").strip()
    if gphone and not re.fullmatch(r"07\d{8}", gphone):
        return jsonify({"error": "bad_phone"}), 400
    con = db.get_db()
    dup = _dup_player(con, parts)
    if dup:
        con.close()
        return jsonify({"error": "duplicate", "player_id": dup["id"], "name": dup["full_name"]}), 409
    grp = con.execute("SELECT * FROM groups WHERE id=?", (int(gid),)).fetchone()
    gender = grp["gender"] if grp and grp["gender"] in ("M", "F") else "M"
    # admins adding this way still create a pending row so it's reviewed like any other
    pid = db.add_pending_player(con, name, int(gid), guardian_phone=gphone,
                                gender=gender, added_by=marker(), parts=parts)
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    info = player_sub_info(con, p)
    con.close()
    return jsonify({"ok": True, "player": {
        "id": pid, "name": name, "status": "none",
        "left": info["left"], "paid": info["active"], "frozen": False, "pending": True}})


def _coach_on_court(con, sdate):
    """A coach taking a group's attendance is on court that day (counts for their pay),
    also when they fill in yesterday's sheet late."""
    if current_role() == "coach" and current_coach_id():
        on = _iso(sdate)
        if on and on <= date.today().isoformat():
            db.coach_check_in(con, current_coach_id(), on, "marks")


@app.route("/api/attendance/mark", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_mark():
    data = request.get_json(force=True)
    con = db.get_db()
    pl = con.execute("SELECT status FROM players WHERE id=?", (int(data["player_id"]),)).fetchone()
    if not pl or pl["status"] == "frozen":
        con.close()
        return jsonify({"error": "frozen"}), 409
    result = db.mark_attendance(
        con, int(data["player_id"]), data["date"], int(data["group_id"]),
        data["status"], marked_by=marker())
    _coach_on_court(con, data["date"])
    # return fresh sessions-left for the badge
    p = con.execute("SELECT * FROM players WHERE id=?", (int(data["player_id"]),)).fetchone()
    info = player_sub_info(con, p)
    trial_ok = not p["trial_used"] and not con.execute(
        "SELECT 1 FROM subscriptions WHERE player_id=? LIMIT 1", (p["id"],)).fetchone()
    con.close()
    return jsonify({"ok": True, "status": result["status"], "unpaid": result["unpaid"] and feat_staff.sees_money(),
                    "trial": result.get("trial", False), "trial_ok": trial_ok,
                    "left": info["left"], "paid": info["active"]})


@app.route("/api/attendance/mark-all-present", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_mark_all():
    """One-tap: mark every not-yet-present player in the group present."""
    data = request.get_json(force=True)
    gid = int(data["group_id"])
    sdate = data["date"]
    con = db.get_db()
    st = db.get_settings()
    existing = {r["player_id"]: r["status"] for r in con.execute(
        "SELECT player_id, status FROM attendance WHERE session_date=? AND group_id=?",
        (sdate, gid)).fetchall()}
    players = [p for p in _roster(con, gid, sdate, ("active", "pending"))[0]
               if not db.frozen_on(con, p["id"], sdate)
               and not _off_sheet(con, p, st, p["id"] in existing)]
    _coach_on_court(con, sdate)
    for p in players:
        if existing.get(p["id"]) != "present":
            db.mark_attendance(con, p["id"], sdate, gid, "present", marked_by=marker())
    con.close()
    return jsonify({"ok": True})


@app.route("/api/attendance/summary")
@require_role("admin", "coach")
def api_attendance_summary():
    gid = request.args.get("group", type=int)
    sdate = request.args.get("date") or date.today().isoformat()
    if not gid:
        return jsonify({"error": "group"}), 400
    con = db.get_db()
    g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    if not g:
        con.close()
        return jsonify({"error": "not_found"}), 404
    rows = con.execute(
        "SELECT p.full_name, a.status FROM attendance a JOIN players p ON p.id=a.player_id "
        "WHERE a.session_date=? AND a.group_id=? ORDER BY p.full_name", (sdate, gid)).fetchall()
    con.close()
    present = [r["full_name"] for r in rows if r["status"] == "present"]
    absent = [r["full_name"] for r in rows if r["status"] == "absent"]
    excused = [r["full_name"] for r in rows if r["status"] == "excused"]
    d = date.fromisoformat(sdate)
    day_ar = DAY_AR.get(d.strftime("%A"), "")
    lines = [f"Wolves Sports Academy, ملخص تمرين {g['name_ar']}",
             f"التاريخ: {day_ar} {d.strftime('%d/%m/%Y')}",
             f"الحضور ({len(present)}): " + ("، ".join(present) if present else "-")]
    if absent:
        lines.append(f"الغياب ({len(absent)}): " + "، ".join(absent))
    if excused:
        lines.append(f"معذورين ({len(excused)}): " + "، ".join(excused))
    lines.append("يعطيكم العافية.")
    return jsonify({"present": present, "absent": absent, "excused": excused, "text": "\n".join(lines)})


# ---------------- payments ----------------

@app.route("/payments")
@require_role("admin")
def payments_page():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    method = request.args.get("method") or ""
    con = db.get_db()
    sql = ("SELECT pm.*, p.full_name FROM payments pm JOIN players p ON p.id=pm.player_id "
           "WHERE pm.date LIKE ?")
    args = [month + "%"]
    if method:
        sql += " AND pm.method=?"
        args.append(method)
    sql += " ORDER BY pm.date DESC, pm.id DESC"
    rows = con.execute(sql, args).fetchall()
    total = sum(r["amount"] for r in rows)
    months = month_options(con)
    if month not in months:
        months.insert(0, month)
    con.close()
    return render_template("payments.html", rows=rows, total=total, month=month,
                           months=months, method=method)


@app.route("/payments/export")
@require_role("admin")
def payments_export():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    method = request.args.get("method") or ""
    con = db.get_db()
    sql = ("SELECT pm.receipt_no, p.full_name, pm.amount, pm.date, pm.method, pm.note "
           "FROM payments pm JOIN players p ON p.id=pm.player_id WHERE pm.date LIKE ?")
    args = [month + "%"]
    if method:
        sql += " AND pm.method=?"
        args.append(method)
    rows = con.execute(sql + " ORDER BY pm.date", args).fetchall()
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    excel_io._sheet(wb, f"Payments {month}",
                    ["رقم الإيصال", "اللاعب", "المبلغ", "التاريخ", "الطريقة", "ملاحظة"],
                    [tuple(r) for r in rows])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    con.close()
    return send_file(buf, as_attachment=True, download_name=f"payments-{db.current_academy()}-{month}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/receipt/<int:payment_id>")
@require_role("admin")
def receipt(payment_id):
    con = db.get_db()
    pm = con.execute(
        "SELECT pm.*, p.full_name FROM payments pm JOIN players p ON p.id=pm.player_id WHERE pm.id=?",
        (payment_id,)).fetchone()
    sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (pm["subscription_id"],)).fetchone() if pm and pm["subscription_id"] else None
    con.close()
    if not pm:
        abort(404)
    return render_template("receipt.html", pm=pm, sub=sub)


# ---------------- settings & groups ----------------

@app.route("/settings", methods=["GET", "POST"])
@require_role("admin")
def settings_page():
    st = db.get_settings()
    saved = False
    if request.method == "POST":
        f = request.form
        st["monthly_price"] = float(f.get("monthly_price") or 85)
        st["sessions_per_month"] = int(f.get("sessions_per_month") or 12)
        st["expiry_days"] = int(f.get("expiry_days") or 35)
        new_days = f.getlist("training_days")
        if new_days:
            # schedule changes apply from a date, so past sessions never move
            db.set_training_days(st, new_days, _iso(f.get("days_from")) or date.today().isoformat())
        try:
            st["opening_balance"] = float(f.get("opening_balance") or 0)
        except ValueError:
            pass
        st["academy_phone"] = (f.get("academy_phone") or "").strip()
        new_admin = (f.get("admin_pin") or "").strip()
        _c = db.get_db()
        # the admin PIN must never equal a coach's personal code (login checks admin first)
        if new_admin and not _c.execute("SELECT 1 FROM coaches WHERE code=?", (new_admin,)).fetchone():
            st["admin_pin"] = new_admin
        _c.close()
        st["template_renewal"] = f.get("template_renewal") or st["template_renewal"]
        st["template_absence"] = f.get("template_absence") or st["template_absence"]
        # bundles (parallel arrays; keep rows that have a name)
        b_en = f.getlist("bundle_name_en"); b_ar = f.getlist("bundle_name_ar")
        b_se = f.getlist("bundle_sessions"); b_pr = f.getlist("bundle_price")
        bundles = []
        for i in range(len(b_en)):
            name_en = (b_en[i] or "").strip()
            name_ar = (b_ar[i] if i < len(b_ar) else "").strip()
            if not name_en and not name_ar:
                continue
            try:
                bundles.append({"name_en": name_en or name_ar, "name_ar": name_ar or name_en,
                                "sessions": int(b_se[i] or 1), "price": float(b_pr[i] or 0)})
            except (ValueError, IndexError):
                continue
        # the form marks each list, so deleting every row really saves an empty list
        if f.get("bundles_form"):
            st["bundles"] = bundles
        # session cost presets (court / lights / water ...), priced per unit
        p_key = f.getlist("preset_key"); p_en = f.getlist("preset_name_en"); p_ar = f.getlist("preset_name_ar")
        p_pr = f.getlist("preset_price"); p_cat = f.getlist("preset_category")
        presets = []
        for i in range(len(p_en)):
            name_en = (p_en[i] or "").strip()
            name_ar = (p_ar[i] if i < len(p_ar) else "").strip()
            if not name_en and not name_ar:
                continue
            try:
                price = float(p_pr[i] or 0)
            except (ValueError, IndexError):
                continue
            key = (p_key[i] if i < len(p_key) else "") or re.sub(r"\W+", "_", (name_en or name_ar).lower()).strip("_") or f"p{i}"
            cat = (p_cat[i] if i < len(p_cat) else "") or "other"
            presets.append({"key": key, "name_en": name_en or name_ar, "name_ar": name_ar or name_en,
                            "price": price, "category": cat if cat in EXPENSE_CATEGORIES else "other"})
        if f.get("presets_form"):
            st["cost_presets"] = presets
        db.save_settings(st)
        saved = True
    con = db.get_db()
    groups = con.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM players p WHERE p.group_id=g.id) AS player_count "
        "FROM groups g").fetchall()
    con.close()
    group_error = request.args.get("group_error", type=int)
    shown_url = coach_access_url()
    history = sorted(st.get("schedule_history") or [], key=lambda h: h["from"], reverse=True)
    closed = sorted(st.get("closed_days") or [], key=lambda c: c["date"], reverse=True)
    return render_template("settings.html", st=st, saved=saved, groups=groups,
                           all_days=list(DAY_AR.keys()), public_url=shown_url,
                           group_error=group_error, history=history, closed=closed,
                           today=date.today().isoformat(), categories=EXPENSE_CATEGORIES)


@app.route("/settings/closed-days", methods=["POST"])
@require_role("admin")
def closed_days_save():
    """Add or remove an academy day off (no session: subscriptions extend)."""
    st = db.get_settings()
    days = [c for c in (st.get("closed_days") or []) if isinstance(c, dict)]
    d = _iso(request.form.get("date"))
    if request.form.get("remove") and d:
        gid = int(request.form.get("group_id") or 0) or None
        days = [c for c in days if not (c.get("date") == d and (c.get("group_id") or None) == gid)]
    elif d:
        days = [c for c in days if c.get("date") != d]
        days.append({"date": d, "note": (request.form.get("note") or "").strip()[:60]})
    st["closed_days"] = days
    db.save_settings(st)
    # sessions moved: unpaid flags may change for everyone who trained that day
    con = db.get_db()
    for p in con.execute("SELECT DISTINCT player_id FROM attendance WHERE session_date=?", (d,)).fetchall():
        db.refresh_unpaid(con, p["player_id"], st)
    con.close()
    return redirect(url_for("settings_page") + "#schedule")


def _wa_group_link(v):
    """Keep only https WhatsApp links (group invites / wa.me); anything else is dropped."""
    v = (v or "").strip()
    return v[:300] if re.match(r"^https://(chat\.whatsapp\.com|wa\.me)/[\w/?=&.-]+$", v) else ""


@app.route("/api/keepalive")
def api_keepalive():
    """Daily ping from the Vercel cron (vercel.json): one tiny query so the free
    Supabase project never counts as inactive and pauses itself. Reads no data.
    If CRON_SECRET is set in Vercel, only Vercel's own call is accepted."""
    secret = os.environ.get("CRON_SECRET")
    if secret and request.headers.get("Authorization") != f"Bearer {secret}":
        return jsonify({"error": "auth"}), 401
    try:
        con = db.get_db()
        try:
            con.execute("SELECT 1").fetchone()
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001 - report, don't crash the cron
        print("[keepalive] database unreachable:", type(e).__name__)
        return jsonify({"ok": False}), 503
    return jsonify({"ok": True, "at": datetime.now().isoformat(timespec="seconds")})


@app.route("/groups/save", methods=["POST"])
@require_role("admin")
def groups_save():
    f = request.form
    con = db.get_db()
    gid = f.get("id")
    # each training day has its own start time (e.g. Sunday 5:00, Saturday 6:00)
    slots = [{"day": d, "time": (f.get("time_" + d) or "").strip()[:20]}
             for d in db.WEEK_ORDER if f.get("day_" + d)]
    vals = (f.get("name_ar", "").strip(), f.get("name_en", "").strip(),
            int(f.get("min_age") or 0), int(f.get("max_age") or 99),
            f.get("gender") or "mixed", "/".join(s["day"][:3] for s in slots),
            db.slots_label(slots), _wa_group_link(f.get("wa_link")), json.dumps(slots))
    if gid:
        con.execute("UPDATE groups SET name_ar=?,name_en=?,min_age=?,max_age=?,gender=?,schedule_days=?,time_slot=?,"
                    "wa_link=?,slots=? WHERE id=?", vals + (gid,))
    else:
        con.execute("INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot,wa_link,slots) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", vals)
    con.commit()
    con.close()
    feat_staff.note(f"{'edited' if gid else 'created'} group {vals[1] or vals[0]}")
    return redirect(security.safe_local(f.get("back"), url_for("groups_page")))


@app.route("/groups/<int:gid>/delete", methods=["POST"])
@require_role("admin")
def groups_delete(gid):
    back = security.safe_local(request.form.get("back"), url_for("groups_page"))
    con = db.get_db()
    count = con.execute("SELECT COUNT(*) c FROM players WHERE group_id=?", (gid,)).fetchone()["c"]
    if count > 0:
        con.close()
        sep = "&" if "?" in back else "?"
        return redirect(f"{back}{sep}group_error={gid}")
    con.execute("DELETE FROM groups WHERE id=?", (gid,))
    con.commit()
    con.close()
    return redirect(back)


@app.route("/api/groups/<int:gid>/members")
@require_role("admin")
def api_group_members(gid):
    """Who is in a group: main members and players who join it on extra days."""
    con = db.get_db()
    rows = con.execute("SELECT id, full_name, group_id, slots, status FROM players "
                       "WHERE status IN ('active','frozen','pending') ORDER BY full_name").fetchall()
    con.close()
    out = [{"id": p["id"], "name": p["full_name"], "main": p["group_id"] == gid, "status": p["status"]}
           for p in rows if gid in db.player_group_ids(p)]
    return jsonify({"members": out})


@app.route("/api/groups/<int:gid>/remove", methods=["POST"])
@require_role("admin")
def api_group_remove(gid):
    """Take a player out of a group they were put in by mistake. The player stays:
    an extra group just goes; for the main group, another group they train with
    takes over, else they're left without a group (shown under 'no group')."""
    pid = int((request.get_json(silent=True) or {}).get("player_id") or 0)
    con = db.get_db()
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if not p or gid not in db.player_group_ids(p):
        con.close()
        return jsonify({"error": "not_in_group"}), 404
    rest = [t for t in db.player_tokens(p) if t.split(":")[0] != str(gid)]
    main = p["group_id"]
    if main == gid:
        others = [int(t.split(":")[0]) for t in rest if t.split(":")[0].isdigit()]
        main = others[0] if others else None
    slots = db.tokens_to_store(main, rest) if main else ""
    con.execute("UPDATE players SET group_id=?, slots=? WHERE id=?", (main, slots, pid))
    con.commit()
    g = con.execute("SELECT name_en, name_ar FROM groups WHERE id=?", (main,)).fetchone() if main else None
    con.close()
    return jsonify({"ok": True, "name": p["full_name"],
                    "now_in": (g["name_ar"] if current_lang() == "ar" else g["name_en"]) if g else None})


@app.route("/groups")
@require_role("admin")
def groups_page():
    con = db.get_db()
    groups = con.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM players p WHERE p.group_id=g.id AND p.status IN ('active','frozen','pending')) AS player_count "
        "FROM groups g ORDER BY g.id").fetchall()
    con.close()
    group_error = request.args.get("group_error", type=int)
    gslots = {g["id"]: {s["day"]: s["time"] for s in db.group_slots(g)} for g in groups}
    glabel = {g["id"]: db.slots_label(db.group_slots(g), current_lang()) for g in groups}
    return render_template("groups.html", groups=groups, group_error=group_error, gslots=gslots, glabel=glabel,
                           week=db.WEEK_ORDER)


# ---------------- assistant (fake AI) ----------------

@app.route("/api/assistant/suggestions")
@require_role("admin")
def api_assistant_suggestions():
    return jsonify({"suggestions": ai.suggestions(current_lang(), feat_staff.can)})


@app.route("/api/assistant", methods=["POST"])
@require_role("admin")
def api_assistant():
    q = (request.get_json(force=True).get("q") or "").strip()
    lang = current_lang()
    con = db.get_db()
    reply = ai.ask(con, q[:200], lang, feat_staff.can)
    st = db.get_settings()
    # enrich rows with a ready WhatsApp link (renewal template)
    for row in reply.get("rows", []):
        phone = row.get("phone")
        if phone:
            msg = render_template_msg(st["template_renewal"], row["name"], row.get("left", ""), st["monthly_price"]) \
                if feat_staff.sees_money() else ""      # the renewal text carries the price
            row["wa"] = wa_link(phone, msg)
    con.close()
    return jsonify(reply)


@app.route("/api/assistant/act", methods=["POST"])
@require_role("admin")
def api_assistant_act():
    """The only things Wolfie can change, each after a confirm tap and a fresh permission check."""
    data = request.get_json(silent=True) or {}
    ar = current_lang() == "ar"
    name = " ".join(str(data.get("name") or "").split())[:40]
    if data.get("action") != "create_group" or not name:
        return jsonify({"error": "invalid"}), 400
    if not feat_staff.can("groups_save"):
        return jsonify({"error": "forbidden"}), 403
    con = db.get_db()
    try:
        if con.execute("SELECT 1 FROM groups WHERE LOWER(name_en)=LOWER(?) OR name_ar=?", (name, name)).fetchone():
            return jsonify({"kind": "text", "rows": [],
                            "text": "في مجموعة بهالاسم." if ar else "A group with that name already exists."})
        con.execute("INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot,wa_link,slots) "
                    "VALUES (?,?,0,99,'mixed','','','','[]')", (name, name))
        con.commit()
    finally:
        con.close()
    feat_staff.note(f"created group {name} (Wolfie)")
    return jsonify({"kind": "links", "rows": [],
                    "text": f"انعملت «{name}». حدد أيام التمرين من المجموعات." if ar
                    else f'Created "{name}". Set its training days in Groups.',
                    "links": [{"label": "المجموعات" if ar else "Groups", "href": "/groups"}]})


# ---------------- analytics ----------------

@app.route("/analytics")
@require_role("admin")
def analytics_page():
    con = db.get_db()
    st = db.get_settings()
    today = date.today()
    month = today.strftime("%Y-%m")
    prev_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")

    live = _standing(con)["live"]
    total_players = con.execute("SELECT COUNT(*) c FROM players WHERE status NOT IN ('pending','left','callback')").fetchone()["c"]
    active = len(live)
    in_group = _live_by_group(con, live)
    rate = db.month_attendance_rate(con, month)
    prev_rate = db.month_attendance_rate(con, prev_month)
    rev = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?", (month + "%",)).fetchone()["s"]
    prev_rev = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?", (prev_month + "%",)).fetchone()["s"]

    # charts
    att_rows = con.execute(
        "SELECT session_date, SUM(status='present') p, SUM(status='absent') a FROM attendance "
        "GROUP BY session_date ORDER BY session_date DESC LIMIT 12").fetchall()
    att_chart = [{"d": r["session_date"][5:], "v": (round(r["p"]*100/(r["p"]+r["a"])) if (r["p"]+r["a"]) else 0)}
                 for r in reversed(att_rows)]
    rev_rows = con.execute(
        "SELECT substr(date,1,7) m, SUM(amount) s FROM payments GROUP BY m ORDER BY m DESC LIMIT 6").fetchall()
    rev_chart = [{"d": r["m"][2:], "v": r["s"]} for r in reversed(rev_rows)]
    grp_rows = con.execute(
        "SELECT COALESCE(g.name_ar, g.name_en) n, g.id gid FROM groups g").fetchall()
    grp_chart = []
    for g in grp_rows:
        gr = con.execute(
            "SELECT SUM(status='present') p, SUM(status='absent') a FROM attendance WHERE group_id=?",
            (g["gid"],)).fetchone()
        cnt = in_group.get(g["gid"], 0)
        att = round(gr["p"]*100/(gr["p"]+gr["a"])) if (gr["p"] and (gr["p"]+gr["a"])) else 0
        grp_chart.append({"d": g["n"], "players": cnt, "rate": att})

    # new players per month (last 6)
    new_rows = con.execute(
        "SELECT substr(join_date,1,7) m, COUNT(*) c FROM players WHERE join_date!='' "
        "GROUP BY m ORDER BY m DESC LIMIT 6").fetchall()
    new_chart = [{"d": r["m"][2:], "v": r["c"]} for r in reversed(new_rows)]

    # at-risk: active players whose attendance rate < 50% (min 3 sessions)
    at_risk = []
    for p in con.execute("SELECT * FROM players").fetchall():
        if p["id"] not in live:
            continue
        s = db.attendance_rate(con, p["id"])
        if s["rate"] is not None and s["total"] >= 3 and s["rate"] < 50:
            at_risk.append({"id": p["id"], "name": p["full_name"], "rate": s["rate"]})
    at_risk.sort(key=lambda x: x["rate"])

    # best group by attendance
    ranked = [g for g in grp_chart if g["players"] > 0]
    best_group = max(ranked, key=lambda g: g["rate"]) if ranked else None

    # ----- auto-generated "AI" insights -----
    insights = []
    if rate is not None and prev_rate is not None:
        diff = rate - prev_rate
        if diff >= 3:
            insights.append({"tone": "ok", "text": ai_insight_att_up(current_lang(), diff, rate)})
        elif diff <= -3:
            insights.append({"tone": "bad", "text": ai_insight_att_down(current_lang(), abs(diff), rate)})
    if best_group:
        insights.append({"tone": "ok", "text": ai_insight_best_group(current_lang(), best_group)})
    if at_risk:
        insights.append({"tone": "warn", "text": ai_insight_at_risk(current_lang(), len(at_risk))})
    if prev_rev and rev:
        if rev >= prev_rev * 1.05:
            insights.append({"tone": "ok", "text": ai_insight_rev(current_lang(), "up", rev, prev_rev)})
        elif rev <= prev_rev * 0.95:
            insights.append({"tone": "warn", "text": ai_insight_rev(current_lang(), "down", rev, prev_rev)})
    if not insights:
        insights.append({"tone": "muted", "text": (
            "لسا ما في بيانات كافية لتحليل, سجّل حضور ودفعات أكثر." if current_lang() == "ar"
            else "Not enough data yet, log more attendance and payments.")})

    vals = db._session_values(con, st)
    fin = db.finance(con, month, st, vals)
    # revenue vs expenses vs profit across recent months (for a column chart)
    fin_months = []
    d0 = today.replace(day=1)
    for i in range(5, -1, -1):
        mm = _shift_month(d0, -i).strftime("%Y-%m")
        f = db.finance(con, mm, st, vals)
        fin_months.append({"d": mm[2:], "rev": f["revenue"], "earned": f["earned"],
                           "exp": f["expenses"], "profit": f["profit"]})
    con.close()
    return render_template("analytics.html",
                           kpi={"total": total_players, "active": active, "rate": rate or 0, "revenue": rev},
                           att_chart=att_chart, rev_chart=rev_chart, grp_chart=grp_chart,
                           new_chart=new_chart, at_risk=at_risk[:6], insights=insights,
                           best_group=best_group, fin=fin, fin_months=fin_months)


def ai_insight_att_up(lang, diff, rate):
    return (f"الحضور ارتفع {diff} نقطة عن الشهر الماضي ووصل {rate}٪, استمر بنفس الروتين." if lang == "ar"
            else f"Attendance is up {diff} points vs last month, now {rate}%. Keep the routine going.")


def ai_insight_att_down(lang, diff, rate):
    return (f"الحضور نزل {diff} نقطة لـ {rate}٪, فكّر تبعث تذكير للأهالي." if lang == "ar"
            else f"Attendance dropped {diff} points to {rate}%. Consider a reminder to parents.")


def ai_insight_best_group(lang, g):
    return (f"أعلى مجموعة حضوراً: {g['d']} بنسبة {g['rate']}٪." if lang == "ar"
            else f"Top group by attendance: {g['d']} at {g['rate']}%.")


def ai_insight_at_risk(lang, n):
    return (f"{n} لاعب حضورهم أقل من 50٪, معرّضين يتركوا، تابعهم." if lang == "ar"
            else f"{n} players are below 50% attendance, at risk of dropping out. Follow up.")


def ai_insight_rev(lang, dirn, rev, prev):
    if dirn == "up":
        return (f"الإيراد أعلى من الشهر الماضي ({rev:g} مقابل {prev:g} دينار)." if lang == "ar"
                else f"Revenue is higher than last month ({rev:g} vs {prev:g} JD).")
    return (f"الإيراد أقل من الشهر الماضي ({rev:g} مقابل {prev:g} دينار)." if lang == "ar"
            else f"Revenue is lower than last month ({rev:g} vs {prev:g} JD).")


# ---------------- finance: coaches, salaries, expenses, profit ----------------

# preset expense categories (label comes from i18n as exp_cat_<key>)
# well-known Amman schools for the player form's school suggestions; any other
# school typed once is kept (it comes back from the players table)
AMMAN_SCHOOLS = [
    "Abdul Hamid Sharaf School", "Ahliyyah School for Girls", "Al Ittihad Schools", "Al Manhal International School",
    "Al Rawabi School", "Al-Asriya Schools", "Al-Ra'ed Al-Arabi School", "Alliance Academy Jordan",
    "American Community School", "Amman Academy", "Amman Baccalaureate School", "Amman National School",
    "Bishop's School", "Cambridge High School", "Dar Al-Arqam Schools", "De La Salle College (Frères)",
    "International Academy Amman", "International Community School", "International School of Choueifat Amman",
    "Islamic Educational College", "Islamic Scientific College", "Jordan Baptist School", "Jubilee School",
    "King Abdullah II School for Excellence", "King's Academy", "Lycée Français International d'Amman",
    "Mada International Academy", "Mashrek International School", "Modern American School",
    "Modern Montessori School", "National Orthodox School", "New English School", "Our Lady of Nazareth School",
    "Philadelphia National Schools", "Rosary Sisters School", "Sands National Academy", "Terra Santa College",
    "Theodor Schneller School", "University of Jordan Model School", "Public school",
]

EXPENSE_CATEGORIES =["court_rent", "water", "equipment", "transport", "utilities",
                      "maintenance", "referees", "marketing", "salaries", "other"]

@app.route("/finance")
@require_role("admin")
def finance_page():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    con = db.get_db()
    st = db.get_settings()
    fin = db.finance(con, month, st)
    today = date.today().isoformat()
    is_current = month == date.today().strftime("%Y-%m")
    projection = db.month_projection(con, st) if is_current else None
    owed = with_owed_wa(db.money_owed(con, st))
    balance = db.cash_balance(con, st)
    weekly = db.weekly_cash(con, 8, st)
    fixed_monthly = (db.month_salaries(con, month) + db.month_expense_total(con, month, st, projected=True)
                     - db.cliq_fee(con, month, True))     # the bank fee follows revenue, it is not fixed
    runway = round(balance / fixed_monthly, 1) if fixed_monthly > 0 and balance > 0 else None
    sessions_held = db.month_sessions(month, st)
    salaries_owed = db.salaries_unpaid(con)
    presets = st.get("cost_presets") or []
    today_costs = db.session_costs_on(con, today)
    coaches = []
    for c in con.execute("SELECT * FROM coaches ORDER BY active DESC, name").fetchall():
        present_today = con.execute(
            "SELECT 1 FROM coach_attendance WHERE coach_id=? AND session_date=?", (c["id"], today)).fetchone()
        coaches.append({**dict(c),
                        "sessions": db.coach_month_sessions(con, c["id"], month),
                        "cost": db.coach_month_cost(con, c, month),
                        "salary": db.salary_status(con, c, month),
                        "hours": db.coach_month_hours(con, c["id"], month),
                        "unconfirmed": db.coach_unconfirmed_hours(con, c["id"], month),
                        "payouts": con.execute("SELECT * FROM salary_payouts WHERE coach_id=? AND month=? "
                                               "ORDER BY date", (c["id"], month)).fetchall(),
                        "present_today": bool(present_today)})
    expenses = db.month_expense_rows(con, month, st)
    expenses = sorted(expenses, key=lambda r: (r["kind"], r["date"]), reverse=True)
    breakdown = db.expenses_by_category(con, month, st)
    # last month's expenses, so recurring ones (court rent…) can be copied in one tap
    prev_month = _shift_month(date.fromisoformat(month + "-01"), -1).strftime("%Y-%m")
    prev_count = con.execute("SELECT COUNT(*) c FROM expenses WHERE date LIKE ? AND COALESCE(recurring,0)=0",
                             (prev_month + "%",)).fetchone()["c"]
    months = month_options(con)
    if month not in months:
        months.insert(0, month)
    con.close()
    return render_template("finance.html", fin=fin, coaches=coaches, expenses=expenses,
                           breakdown=breakdown, categories=all_expense_categories(st),
                           prev_month=prev_month, prev_count=prev_count,
                           month=month, months=months, today=today, projection=projection,
                           owed=owed, balance=balance, weekly=weekly, runway=runway,
                           sessions_held=sessions_held, is_current=is_current,
                           salaries_owed=salaries_owed, presets=presets, today_costs=today_costs)


@app.route("/coaches/save", methods=["POST"])
@require_role("admin")
def coaches_save():
    f = request.form
    back = security.safe_local(f.get("back"), url_for("coaches_page"))
    con = db.get_db()
    cid = f.get("id")
    # personal login code: 4-8 digits, unique, never the admin PIN; blank = generate
    code = re.sub(r"\D", "", (f.get("code") if feat_staff.can("finance_page") else "") or "")
    if not code:
        code = (con.execute("SELECT code FROM coaches WHERE id=?", (cid,)).fetchone() or {"code": None})["code"] \
            if cid else None
        code = code or db.new_coach_code(con)
    taken = con.execute("SELECT 1 FROM coaches WHERE code=? AND id!=?", (code, cid or 0)).fetchone()
    if not (4 <= len(code) <= 8) or taken or code == str(db.get_settings().get("admin_pin")):
        con.close()
        sep = "&" if "?" in back else "?"
        return redirect(f"{back}{sep}code_error=1")
    pay_type, pay = f.get("salary_type") or "monthly", float(f.get("salary_amount") or 0)
    if not feat_staff.can("finance_page"):       # whoever cannot see salaries cannot change them either
        old = con.execute("SELECT salary_type, salary_amount FROM coaches WHERE id=?", (cid,)).fetchone() if cid else None
        pay_type, pay = (old["salary_type"], old["salary_amount"]) if old else ("monthly", 0)
    vals = (f.get("name", "").strip(), (f.get("phone") or "").strip(), pay_type, pay,
            1 if f.get("active") else 0, code)
    if cid:
        con.execute("UPDATE coaches SET name=?,phone=?,salary_type=?,salary_amount=?,active=?,code=? WHERE id=?",
                    vals + (cid,))
    else:
        con.execute("INSERT INTO coaches (name,phone,salary_type,salary_amount,active,code,join_date) "
                    "VALUES (?,?,?,?,?,?,?)", vals + (date.today().isoformat(),))
    con.commit()
    con.close()
    return redirect(back)


@app.route("/coaches")
@require_role("admin")
def coaches_page():
    """Coach profiles: login codes, last login, days worked, salary this month."""
    con = db.get_db()
    month = date.today().strftime("%Y-%m")
    coaches = []
    for c in con.execute("SELECT * FROM coaches ORDER BY active DESC, name").fetchall():
        coaches.append({**dict(c), "days": db.coach_month_sessions(con, c["id"], month),
                        "salary": db.salary_status(con, c, month),
                        "unconfirmed": db.coach_unconfirmed_hours(con, c["id"], month),
                        "today": con.execute("SELECT check_in FROM coach_attendance WHERE coach_id=? AND session_date=?",
                                             (c["id"], date.today().isoformat())).fetchone()})
    con.close()
    return render_template("coaches.html", coaches=coaches, code_error=request.args.get("code_error"))


@app.route("/coaches/<int:cid>")
@require_role("admin")
def coach_detail(cid):
    con = db.get_db()
    c = con.execute("SELECT * FROM coaches WHERE id=?", (cid,)).fetchone()
    if not c:
        con.close()
        abort(404)
    logins = con.execute("SELECT * FROM coach_logins WHERE coach_id=? ORDER BY at DESC LIMIT 40", (cid,)).fetchall()
    days = con.execute("SELECT * FROM coach_attendance WHERE coach_id=? ORDER BY session_date DESC LIMIT 60",
                       (cid,)).fetchall()
    marks = con.execute("SELECT COUNT(*) n FROM attendance WHERE marked_by=?", (c["name"],)).fetchone()["n"]
    month = date.today().strftime("%Y-%m")
    salary = db.salary_status(con, c, month)
    month_days = db.coach_month_sessions(con, cid, month)
    con.close()
    return render_template("coach_detail.html", c=c, logins=logins, days=days, marks=marks, salary=salary,
                           month_days=month_days, today=date.today().isoformat(),
                           yesterday=(date.today() - timedelta(days=1)).isoformat(),
                           code_error=request.args.get("code_error"))


# ---- coach check-in: scan the court QR on the admin's screen, or tap a WhatsApp link ----

def _qr_svg_uri(text):
    import base64
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def _checked_in_today(con):
    return [dict(r) for r in con.execute(
        "SELECT c.id, c.name, ca.check_in, ca.method FROM coach_attendance ca JOIN coaches c ON c.id=ca.coach_id "
        "WHERE ca.session_date=? ORDER BY ca.check_in", (date.today().isoformat(),)).fetchall()]


@app.route("/coaches/checkin")
@require_role("admin")
def coach_checkin_page():
    """Admin screen with the rotating court QR + a WhatsApp link per coach."""
    con = db.get_db()
    coaches = con.execute("SELECT * FROM coaches WHERE active=1 ORDER BY name").fetchall()
    con.close()
    return render_template("coach_checkin.html", coaches=coaches, minutes=db.QR_TOKEN_MINUTES)


@app.route("/api/checkin/qr")
@require_role("admin")
def api_checkin_qr():
    con = db.get_db()
    url = f"{coach_access_url()}/checkin/{db.new_checkin_token(con)}?a={db.current_academy()}"
    inn = _checked_in_today(con)
    con.close()
    return jsonify({"qr": _qr_svg_uri(url), "in": inn})


@app.route("/coaches/<int:cid>/wa-checkin")
@require_role("admin")
def coach_wa_checkin(cid):
    """Open WhatsApp with a one-time link that checks this coach in today."""
    con = db.get_db()
    c = con.execute("SELECT * FROM coaches WHERE id=? AND active=1", (cid,)).fetchone()
    if not c or not c["phone"]:
        con.close()
        abort(404)
    url = f"{coach_access_url()}/checkin/{db.new_checkin_token(con, cid)}?a={db.current_academy()}"
    con.close()
    return redirect(wa_link(c["phone"], translate(current_lang(), "w_wa_checkin_msg", n=c["name"], u=url)))


@app.route("/checkin/<token>", methods=["GET", "POST"])
def checkin_link(token):
    a = request.args.get("a")
    if not session.get("academy") and a in db.ACADEMIES:
        db.set_academy(a)                 # a coach opening the WhatsApp link has no session yet
    con = db.get_db()
    tok = db.checkin_token(con, token)
    if not tok:
        con.close()
        return render_template("checkin.html", state="expired")
    cid = tok["coach_id"]
    if cid is None:                       # court QR: the scanning coach must be signed in
        if current_role() != "coach":
            con.close()
            return redirect(url_for("login", next=request.path))
        cid = current_coach_id()
    coach = con.execute("SELECT * FROM coaches WHERE id=? AND active=1", (cid,)).fetchone()
    if not coach:
        con.close()
        return render_template("checkin.html", state="expired")
    today = date.today().isoformat()
    if request.method == "POST":
        db.coach_check_in(con, cid, today, "whatsapp" if tok["coach_id"] else "qr")
        if tok["coach_id"]:
            con.execute("UPDATE checkin_tokens SET used_at=? WHERE id=?",
                        (datetime.now().isoformat(timespec="seconds"), tok["id"]))
            con.commit()
    row = con.execute("SELECT check_in FROM coach_attendance WHERE coach_id=? AND session_date=?",
                      (cid, today)).fetchone()
    con.close()
    return render_template("checkin.html", state="done" if row else "ready", coach=coach,
                           check_in=row["check_in"] if row else None)


@app.route("/api/coach/me")
@require_role("coach")
def api_coach_me():
    con = db.get_db()
    row = con.execute("SELECT check_in FROM coach_attendance WHERE coach_id=? AND session_date=?",
                      (current_coach_id(), date.today().isoformat())).fetchone()
    con.close()
    return jsonify({"name": session.get("coach_name"), "checked_in": bool(row),
                    "check_in": row["check_in"] if row else None})


@app.route("/coaches/<int:cid>/delete", methods=["POST"])
@require_role("admin")
def coaches_delete(cid):
    con = db.get_db()
    has_att = con.execute("SELECT 1 FROM coach_attendance WHERE coach_id=? LIMIT 1", (cid,)).fetchone() or \
        con.execute("SELECT 1 FROM coach_days WHERE coach_id=? LIMIT 1", (cid,)).fetchone() or \
        con.execute("SELECT 1 FROM salary_payouts WHERE coach_id=? LIMIT 1", (cid,)).fetchone()
    if has_att:
        con.execute("UPDATE coaches SET active=0 WHERE id=?", (cid,))  # keep history
    else:
        con.execute("DELETE FROM coaches WHERE id=?", (cid,))
    con.commit()
    con.close()
    return redirect(url_for("finance_page"))


@app.route("/api/coaches")
@require_role("admin", "coach")
def api_coaches_day():
    """Active coaches and whether each worked on a date (attendance sheet strip)."""
    on = _iso(request.args.get("date")) or date.today().isoformat()
    con = db.get_db()
    here = {r["coach_id"]: r for r in con.execute(
        "SELECT coach_id, check_in, method FROM coach_attendance WHERE session_date=?", (on,)).fetchall()}
    rows = [{"id": c["id"], "name": c["name"], "present": c["id"] in here,
             "check_in": here[c["id"]]["check_in"] if c["id"] in here else None,
             "method": here[c["id"]]["method"] if c["id"] in here else None}
            for c in con.execute("SELECT id, name FROM coaches WHERE active=1 ORDER BY name").fetchall()]
    con.close()
    return jsonify({"date": on, "coaches": rows})


@app.route("/coaches/<int:cid>/pay", methods=["POST"])
@require_role("admin")
def coach_pay(cid):
    """Record a salary handed to a coach for a month (amount defaults to what's left)."""
    f = request.form
    month = (f.get("month") or date.today().strftime("%Y-%m"))[:7]
    con = db.get_db()
    c = con.execute("SELECT * FROM coaches WHERE id=?", (cid,)).fetchone()
    if c:
        try:
            amount = float(f.get("amount") or 0)
        except ValueError:
            amount = 0
        if amount <= 0:
            amount = db.salary_status(con, c, month)["left"]
        if amount > 0:
            con.execute("INSERT INTO salary_payouts (coach_id, month, amount, date, method) VALUES (?,?,?,?,?)",
                        (cid, month, amount, _iso(f.get("date")) or date.today().isoformat(),
                         f.get("method") or "cash"))
            con.commit()
    con.close()
    back = f.get("back") or ""
    return redirect(back if back.startswith("/reports/") else url_for("finance_page", month=month) + "#coaches")


@app.route("/salary/<int:sid>/delete", methods=["POST"])
@require_role("admin")
def salary_delete(sid):
    con = db.get_db()
    row = con.execute("SELECT month FROM salary_payouts WHERE id=?", (sid,)).fetchone()
    con.execute("DELETE FROM salary_payouts WHERE id=?", (sid,))
    con.commit()
    con.close()
    return redirect(url_for("finance_page", month=row["month"] if row else None) + "#coaches")


@app.route("/expenses/session-log", methods=["POST"])
@require_role("admin")
def expenses_session_log():
    """Log one session's bookings and water with quantities."""
    f = request.form
    on = _iso(f.get("date")) or date.today().isoformat()
    st = db.get_settings()
    qty = {p["key"]: f.get("qty_" + p["key"]) for p in st.get("cost_presets") or []}
    con = db.get_db()
    db.log_session_costs(con, on, qty, st)
    con.close()
    return redirect(security.safe_local(f.get("back"), url_for("finance_page", month=on[:7])))


@app.route("/coaches/<int:cid>/present", methods=["POST"])
@require_role("admin")
def coach_present(cid):
    """Toggle a coach's attendance for a date (default today)."""
    con = db.get_db()
    if not con.execute("SELECT 1 FROM coaches WHERE id=?", (cid,)).fetchone():
        con.close()
        return jsonify({"error": "not_found"}), 404
    data = request.get_json(silent=True) or {}
    today = _iso(data.get("date") or request.form.get("date")) or date.today().isoformat()
    row = con.execute("SELECT id FROM coach_attendance WHERE coach_id=? AND session_date=?",
                      (cid, today)).fetchone()
    if row:
        con.execute("DELETE FROM coach_attendance WHERE id=?", (row["id"],))
        present = False
    else:
        con.execute("INSERT INTO coach_attendance (coach_id, session_date, method) VALUES (?,?,'admin')", (cid, today))
        present = True
    con.commit()
    con.close()
    if request.form.get("back", "").startswith("/coaches/"):   # coach page form (add / remove a day)
        return redirect(security.safe_local(request.form["back"]))
    return jsonify({"ok": True, "present": present})


@app.route("/expenses/save", methods=["POST"])
@require_role("admin")
def expenses_save():
    f = request.form
    con = db.get_db()
    con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES (?,?,?,?,?)",
                (_iso(f.get("date")) or date.today().isoformat(), (f.get("category") or "other").strip(),
                 float(f.get("amount") or 0), (f.get("note") or "").strip(), _exp_kind(f)))
    con.commit()
    con.close()
    return redirect(url_for("finance_page", month=(f.get("date") or "")[:7] or None))


@app.route("/expenses/<int:eid>/edit", methods=["POST"])
@require_role("admin")
def expenses_edit(eid):
    """Correct an expense (wrong amount, category, date or description)."""
    f = request.form
    con = db.get_db()
    e = con.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    if e:
        con.execute("UPDATE expenses SET date=?, category=?, amount=?, note=?, recurring=? WHERE id=?",
                    (_iso(f.get("date")) or e["date"],
                     (f.get("category") or e["category"] or "other").strip(),
                     float(f.get("amount") or e["amount"]),
                     (f.get("note") if f.get("note") is not None else e["note"]).strip(),
                     _exp_kind(f), eid))
        con.commit()
    month = (f.get("date") or (e["date"] if e else ""))[:7]
    con.close()
    return redirect(url_for("finance_page", month=month or None))


def _exp_kind(f):
    """once / monthly / session -> expenses.recurring (0/1/2)."""
    return {"monthly": db.EXP_MONTHLY, "session": db.EXP_PER_SESSION}.get(
        f.get("kind") or ("monthly" if f.get("recurring") else ""), db.EXP_ONCE)


@app.route("/expenses/<int:eid>/stop", methods=["POST"])
@require_role("admin")
def expenses_stop(eid):
    """End a monthly / per-session expense from today (history stays intact)."""
    con = db.get_db()
    con.execute("UPDATE expenses SET end_date=? WHERE id=?",
                (_iso(request.form.get("date")) or date.today().isoformat(), eid))
    con.commit()
    con.close()
    return redirect(_back(url_for("finance_page")))


@app.route("/expenses/<int:eid>/resume", methods=["POST"])
@require_role("admin")
def expenses_resume(eid):
    con = db.get_db()
    con.execute("UPDATE expenses SET end_date=NULL WHERE id=?", (eid,))
    con.commit()
    con.close()
    return redirect(_back(url_for("finance_page")))


@app.route("/expenses/<int:eid>/delete", methods=["POST"])
@require_role("admin")
def expenses_delete(eid):
    con = db.get_db()
    con.execute("DELETE FROM expenses WHERE id=?", (eid,))
    con.commit()
    con.close()
    return redirect(_back(url_for("finance_page")))


@app.route("/expenses/copy", methods=["POST"])
@require_role("admin")
def expenses_copy():
    """Copy last month's expenses into this month (court rent and other regulars)."""
    src = request.form.get("from_month")
    dst = request.form.get("to_month")
    if not src or not dst:
        return redirect(url_for("finance_page"))
    con = db.get_db()
    rows = con.execute("SELECT * FROM expenses WHERE date LIKE ? AND COALESCE(recurring,0)=0",
                       (src + "%",)).fetchall()
    for r in rows:
        day = (r["date"] or "")[8:10] or "01"
        # clamp the day so e.g. the 31st doesn't fall outside a shorter month
        y, m = int(dst[:4]), int(dst[5:7])
        last_day = (_shift_month(date(y, m, 1), 1) - timedelta(days=1)).day
        new_date = f"{dst}-{min(int(day), last_day):02d}"
        con.execute("INSERT INTO expenses (date, category, amount, note) VALUES (?,?,?,?)",
                    (new_date, r["category"], r["amount"], r["note"]))
    con.commit()
    con.close()
    return redirect(url_for("finance_page", month=dst))


# ---------------- cancel a training day + reports ----------------

@app.route("/api/attendance/cancel-day", methods=["POST"])
@require_role("admin")
def api_cancel_day():
    """Cancel a session (rain, holiday): marks removed, every package extends."""
    data = request.get_json(force=True)
    on = _iso(data.get("date"))
    if not on:
        return jsonify({"error": "date"}), 400
    con = db.get_db()
    gid = data.get("group_id")
    removed = db.cancel_session(con, on, data.get("note") or "", group_id=int(gid) if str(gid or "").isdigit() else None)
    con.close()
    return jsonify({"ok": True, "removed": removed})


@app.route("/reports/weekly")
@require_role("admin")
def report_weekly():
    start = db.week_start(_iso(request.args.get("week")) or date.today().isoformat())
    con = db.get_db()
    rep = db.weekly_report(con, start)
    con.close()
    return render_template("report_weekly.html", rep=rep,
                           prev=(start - timedelta(days=7)).isoformat(),
                           next=(start + timedelta(days=7)).isoformat(),
                           is_current=start == db.week_start())


@app.route("/reports/month")
@require_role("admin")
def report_month():
    month = (request.args.get("month") or date.today().strftime("%Y-%m"))[:7]
    if not re.match(r"^\d{4}-\d{2}$", month):
        month = date.today().strftime("%Y-%m")
    con = db.get_db()
    rep = db.month_report(con, month, active_count=len(_standing(con)["live"]))
    with_owed_wa(rep["owed"])
    con.close()
    first = date.fromisoformat(month + "-01")
    return render_template("report_month.html", rep=rep,
                           prev=_shift_month(first, -1).strftime("%Y-%m"), next=_shift_month(first, 1).strftime("%Y-%m"),
                           is_current=month == date.today().strftime("%Y-%m"))


@app.route("/reports/trials")
@require_role("admin")
def report_trials():
    con = db.get_db()
    rep = db.trials_report(con)
    con.close()
    return render_template("report_trials.html", rep=rep)


# ---------------- events (schools, outdoor, collabs, sponsorships) ----------------

EVENT_KINDS = ["school", "outdoor", "indoor", "tournament", "collab", "sponsorship", "other"]


@app.route("/events")
@require_role("admin", "coach")
def events_page():
    """Every coach sees the schedule; only the admin adds or edits."""
    con = db.get_db()
    today = date.today().isoformat()
    upcoming = con.execute("SELECT * FROM events WHERE date>=? ORDER BY date, start_time", (today,)).fetchall()
    past = con.execute("SELECT * FROM events WHERE date<? ORDER BY date DESC, start_time DESC LIMIT 20",
                       (today,)).fetchall()
    con.close()
    return render_template("events.html", upcoming=upcoming, past=past, kinds=EVENT_KINDS, today=today)


@app.route("/events/save", methods=["POST"])
@require_role("admin")
def events_save():
    f = request.form
    title = (f.get("title") or "").strip()
    on = _iso(f.get("date"))
    if title and on:
        try:
            amount = float(f.get("amount")) if (f.get("amount") or "").strip() else None
        except ValueError:
            amount = None
        kind = f.get("kind") if f.get("kind") in EVENT_KINDS else "other"
        vals = (title, kind, (f.get("partner") or "").strip(), (f.get("location") or "").strip(), on,
                (f.get("start_time") or "").strip()[:5], (f.get("end_time") or "").strip()[:5], amount,
                (f.get("notes") or "").strip())
        con = db.get_db()
        if f.get("id"):
            con.execute("UPDATE events SET title=?, kind=?, partner=?, location=?, date=?, start_time=?, "
                        "end_time=?, amount=?, notes=? WHERE id=?", vals + (f.get("id"),))
        else:
            con.execute("INSERT INTO events (title, kind, partner, location, date, start_time, end_time, amount, notes) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", vals)
        con.commit()
        con.close()
    return redirect(url_for("events_page"))


@app.route("/events/<int:eid>/delete", methods=["POST"])
@require_role("admin")
def events_delete(eid):
    con = db.get_db()
    con.execute("DELETE FROM events WHERE id=?", (eid,))
    con.commit()
    con.close()
    return redirect(url_for("events_page"))


# ---------------- excel ----------------

@app.route("/export/all")
@require_role("admin")
def export_all():
    con = db.get_db()
    data = excel_io.export_all(con, len(_standing(con)["live"]))
    con.close()
    return send_file(io.BytesIO(data), as_attachment=True,
                     download_name=f"{db.current_academy()}-academy-{date.today().isoformat()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/import/template")
@require_role("admin")
def import_template():
    return send_file(io.BytesIO(excel_io.players_template()), as_attachment=True,
                     download_name="players-template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.errorhandler(413)
def too_large(_e):
    return translate(current_lang(), "imp_toobig"), 413


def _import_counts(plan):
    """How many rows of an import preview / result are Out, Callback, Frozen, trials."""
    rows = plan["rows"]
    return {"left": sum(r.get("status") == "left" for r in rows), "callback": sum(r.get("status") == "callback" for r in rows),
            "frozen": sum(r.get("status") == "frozen" for r in rows), "trial": sum(r.get("lead") == "trial" for r in rows)}


def _import_flow(kind):
    """Upload -> preview (writes nothing) -> Confirm -> save. Always into the academy you are logged into."""
    import base64
    lang = current_lang()
    t = lambda k, **kw: translate(lang, k, **kw)
    done = lambda msg, back="/players": render_template("import_result.html", msg=msg, back=back)
    back = "/players" if kind == "players" else "/groups"
    if request.form.get("blob"):           # second step: the preview carries the file with it
        if request.form.get("academy") != db.current_academy():
            return done(t("imp_wrong_academy"), back)
        try:
            raw, fname = base64.b64decode(request.form["blob"]), request.form.get("fname", "")
        except ValueError:
            return done(t("imp_failed", e="bad file data"), back)
    else:
        file = request.files.get("file")
        if not file:
            return redirect(back)
        raw, fname = file.read(), file.filename
    if len(raw) > 2_000_000:
        return done(t("imp_toobig"), back)
    con = db.get_db()
    try:
        if kind == "players":
            guess = db.suggest_group if db.academy_info()["model"] == "group" else None
            plan = excel_io.plan_players(con, io.BytesIO(raw), fname, guess)
        else:
            plan = excel_io.plan_groups(con, io.BytesIO(raw), fname)
        if not plan["rows"] and not plan["skipped"]:
            return done(t("imp_empty" if kind == "players" else "imp_empty_groups"), back)
        if request.form.get("confirm"):
            if kind == "players":
                n, g = excel_io.commit_players(con, plan)
                k = _import_counts(plan)
                msg = t("imp_done", i=n, l=k["left"], c=k["callback"], f=k["frozen"], tr=k["trial"], g=g, s=len(plan["skipped"]))
            else:
                msg = t("imp_done_groups", i=excel_io.commit_groups(con, plan), s=len(plan["skipped"]))
            return done(msg, back)
        academy = db.academy_info()
        return render_template("import_preview.html", plan=plan, kind=kind, back=back,
                               acad_slug=db.current_academy(), academy_name=academy["name_ar" if lang == "ar" else "name_en"],
                               blob=base64.b64encode(raw).decode(), fname=fname,
                               counts=_import_counts(plan))
    except Exception as e:
        return done(t("imp_failed", e=f"{type(e).__name__}: {str(e)[:120]}"), back)
    finally:
        con.close()


@app.route("/import/players", methods=["POST"])
@require_role("admin")
def import_players():
    return _import_flow("players")


@app.route("/import/groups", methods=["POST"])
@require_role("admin")
def import_groups():
    return _import_flow("groups")


# ---------------- QR / connection info ----------------

@app.route("/qr")
@require_role("admin")
def qr_page():
    url = coach_access_url()
    import base64
    import qrcode
    import qrcode.image.svg
    # SVG needs no Pillow and stays sharp when printed for the gym wall
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return render_template("qr.html", url=url, qr_b64=b64, tunnel=(url != f"http://{get_local_ip()}:8000"))


def coach_access_url():
    """The URL coaches should use to reach this app: the real public hostname
    when reached through one (e.g. PythonAnywhere), else the Cloudflare tunnel
    if running, else the laptop's LAN IP for same-WiFi access."""
    host = (request.host or "").split(":")[0]
    if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("192.168.") \
            and not host.startswith("10.") and host != get_local_ip():
        return request.url_root.rstrip("/")
    return PUBLIC_URL["url"] or f"http://{get_local_ip()}:8000"


def get_local_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


# ---------------- cloudflared tunnel ----------------

def start_tunnel():
    """Start a Cloudflare quick tunnel if cloudflared.exe exists next to app.py."""
    exe = os.path.join(BASE_DIR, "cloudflared.exe")
    if not os.path.exists(exe):
        print("[i] cloudflared.exe not found - public link disabled. "
              "Download it from https://github.com/cloudflare/cloudflared/releases and place it next to app.py")
        return
    def run():
        proc = subprocess.Popen(
            [exe, "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        for line in proc.stdout:
            m = re.search(r"(https://[a-z0-9-]+\.trycloudflare\.com)", line)
            if m and not PUBLIC_URL["url"]:
                PUBLIC_URL["url"] = m.group(1)
                print("\n" + "=" * 60)
                print(f"  Public URL ready:\n  {PUBLIC_URL['url']}")
                print(f"  Open the QR page on the laptop: http://127.0.0.1:8000/qr")
                print("=" * 60 + "\n")
    threading.Thread(target=run, daemon=True).start()


def _startup_error(e, retry=True):
    """Readable reason on the page instead of a bare 500 (credentials hidden)."""
    if db._pg_url():
        try:  # the pool only says "timeout"; one direct attempt gives the real reason
            import psycopg
            psycopg.connect(db._pg_url(), connect_timeout=8).close()
        except Exception as direct:  # noqa: BLE001
            e = direct
    msg = re.sub(r"://[^@\s]*@", "://***@", f"{type(e).__name__}: {e}")
    msg = re.sub(r"password=\S+", "password=***", msg)
    if retry and not db._pg_url() and os.environ.get("VERCEL"):
        msg = "No database configured: set DATABASE_URL (Supabase Transaction pooler URI) in Vercel. " + msg
    print("[startup]", msg)

    state = {"down": True, "last_try": time.monotonic()}

    @app.before_request
    def _db_down():
        # self-heal: a paused/restarting database comes back without a redeploy
        if not state["down"]:
            return None
        if retry and time.monotonic() - state["last_try"] > 10:
            state["last_try"] = time.monotonic()
            try:
                db.init_db()
                state["down"] = False
                print("[startup] database reachable again")
                return None
            except Exception as again:  # noqa: BLE001
                print("[startup] still down:", type(again).__name__)
        from markupsafe import escape
        return (f"<h1>Wolves Sports Academy is not connected to its database</h1><p>{escape(msg)}</p>"
                "<p>Fix the Vercel environment variables, then redeploy.</p>", 503)


# ---------------- intake: the only cross-academy role (adds players / trials, nothing else) ----------------

INTAKE_SOURCES = ("instagram", "friend", "school", "walk_in", "whatsapp", "other")


def _one_academy_admin():
    """The shared-PIN admin stays inside their academy; an owner's account reaches both."""
    return current_role() == "admin" and not session.get("staff_id")


@app.route("/intake")
def intake_page():
    if current_role() not in ("intake", "admin", "staff"):    # staff reach here only if their role allows it
        return redirect(url_for("login", academy="intake"))
    return render_template("intake.html", academies=db.ACADEMIES, sources=INTAKE_SOURCES)


@app.route("/intake/groups")
def intake_groups():
    """Group names for the chosen academy only (id + name), nothing else."""
    if current_role() not in ("intake", "admin", "staff"):
        return jsonify({"error": "auth"}), 401
    slug = request.args.get("academy")
    if slug not in db.ACADEMIES or (_one_academy_admin() and slug != db.current_academy()):
        return jsonify({"error": "academy"}), 400
    with db.use_academy(slug):
        con = db.get_db()
        try:
            rows = con.execute("SELECT id, name_en, name_ar FROM groups ORDER BY id").fetchall()
        finally:
            con.close()
    return jsonify({"groups": [{"id": r["id"], "name": r["name_en"] or r["name_ar"]} for r in rows]})


def _clean(v, n):
    return re.sub(r"[\x00-\x1f]", " ", (v or "").strip())[:n]


@app.route("/intake/add", methods=["POST"])
def intake_add():
    if current_role() not in ("intake", "admin", "staff"):
        return jsonify({"error": "auth"}), 401
    f = request.form
    slug = f.get("academy")
    if slug not in db.ACADEMIES or (_one_academy_admin() and slug != db.current_academy()):
        return jsonify({"error": "academy"}), 400      # an admin adds to their own academy only
    kind = "trial" if f.get("kind") == "trial" or current_role() == "staff" else "player"
    parts = _name3(f)
    phone = re.sub(r"[^\d+]", "", f.get("phone") or "")[:16]
    if not parts:
        return jsonify({"error": "invalid", "msg": translate(current_lang(), "nm3_required")}), 400
    name = db.compose_name(*parts)
    if len(phone) < 7:
        return jsonify({"error": "invalid", "msg": translate(current_lang(), "x_intake_invalid")}), 400
    gender = "F" if f.get("gender") == "F" else "M"
    birth = _iso(f.get("birth_date")) or ""
    source = f.get("source") if f.get("source") in INTAKE_SOURCES else ""
    referred = _clean(f.get("referred_by"), 80)
    if kind == "trial" and slug == "wolves" and not source:
        return jsonify({"error": "invalid", "msg": translate(current_lang(), "wo_source_required")}), 400
    g.log_academy = slug          # the activity log records where it was added, not where the person sits
    with db.use_academy(slug):
        con = db.get_db()
        try:
            recent = con.execute("SELECT COUNT(*) c FROM players WHERE added_by='intake' AND join_date=?",
                                 (db.today_str(),)).fetchone()["c"]
            if recent >= 300:                                   # runaway script guard
                return jsonify({"error": "limit"}), 429
            if _dup_player(con, parts):        # yes/no only: intake works across both academies
                return jsonify({"error": "duplicate", "msg": translate(current_lang(), "x_intake_dup")}), 409
            gid = f.get("group_id")
            gid = int(gid) if gid and gid.isdigit() and con.execute(
                "SELECT 1 FROM groups WHERE id=?", (int(gid),)).fetchone() else None
            pid = db.add_pending_player(con, name, gid, guardian_phone=phone, gender=gender,
                                        birth_date=birth, added_by="intake", parts=parts)
            ref_id = None
            if referred:
                # exact (case-insensitive) match on an existing player links the referral count
                hit = db.find_duplicate_player(con, referred)
                ref_id = hit["id"] if hit else None
            con.execute("UPDATE players SET lead=?, source=?, referred_by_id=?, referred_by_name=? WHERE id=?",
                        ("trial" if kind == "trial" else "", source, ref_id, referred, pid))
            con.commit()
        finally:
            con.close()
    feat_staff.note(f"added {kind} #{pid} {name} ({slug})")
    return jsonify({"ok": True, "id": pid, "academy": slug, "kind": kind})


# feature modules (each owns its routes, tables, strings and tests): see docs/PLAN_TWO_ACADEMIES.md
FEATURES = ["feat_packages", "feat_renewals", "feat_cliq", "feat_wolves_ops", "feat_coach_portal",
            "feat_whatsapp", "feat_reports", "feat_staff", "feat_money"]
for _name in FEATURES:
    try:
        __import__(_name).register(app)
    except ModuleNotFoundError as _e:
        if _e.name != _name:
            raise

# idempotent, also covers WSGI hosting where __main__ never runs
def _init_academy(slug):
    try:
        db.init_db(slug)
    except Exception as e:  # noqa: BLE001 - one academy failing must not take the other down
        if slug == "amman":
            raise
        print("[startup] wolves unavailable:", type(e).__name__)
        _WOLVES_DOWN.append(str(e))


_WOLVES_DOWN = []
_PREVIEW_BLOCKED = os.environ.get("VERCEL_ENV") == "preview" and not os.environ.get("WSA_PREVIEW_DB_OK")
try:
    if _PREVIEW_BLOCKED:
        # a preview deploy must never migrate the production database by accident
        raise RuntimeError("Preview deployments need their own database: set DATABASE_URL for the Preview "
                           "environment only, then set WSA_PREVIEW_DB_OK=1 there.")
    _init_academy("amman")             # the live academy first, then the new one
    _init_academy("wolves")
    # moving databases: MIGRATE_FROM_URL = the old database; its data is copied in once,
    # while the new one is still empty. A failed copy blocks the app instead of running empty.
    if os.environ.get("MIGRATE_FROM_URL"):
        copied = db.copy_from(os.environ["MIGRATE_FROM_URL"])
        if copied:
            print("[migrate] copied:", copied)
except Exception as e:  # noqa: BLE001 - surfaced on every page until fixed
    _startup_error(e, retry=not _PREVIEW_BLOCKED)

if __name__ == "__main__":
    db.backup_db()
    print("\nWolves Sports Academy Manager")
    print(f"   On this laptop:   http://127.0.0.1:8000")
    print(f"   On same network:  http://{get_local_ip()}:8000")
    start_tunnel()
    app.run(host="0.0.0.0", port=8000, debug=False)
