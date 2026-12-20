# -*- coding: utf-8 -*-
"""Renewal dashboard (/renewals). Active = a running package or frozen. Ended up to 90 days ago = needs renewal.
Longer than that, never subscribed, or left = the "No subscription" list.
Read-only and bounded: a handful of queries however many players there are (spec: docs/PLAN_TWO_ACADEMIES.md section 6)."""
import sys
from datetime import date, timedelta

from flask import render_template, request

import database as db
from i18n import translate

LAPSE_DAYS = 90           # ended longer ago than this = moves to the "No subscription" list
LOOKBACK = LAPSE_DAYS + 120    # a package is assumed shorter than 120 days, so older ones cannot be running or due
PAGE = 100

SCHEMA = """
-- rev 1 latest-package lookups per player
CREATE INDEX IF NOT EXISTS idx_subs_player_start ON subscriptions(player_id, start_date);
"""
db.register_feature(SCHEMA)

# players the working lists look at: a recent or future package, or a freeze that is still open
_CAND = ("p.status NOT IN ('left','callback','pending') AND (EXISTS (SELECT 1 FROM subscriptions s WHERE s.player_id=p.id "
         "AND (s.start_date>=? OR s.expiry_date>=?)) OR p.status='frozen' OR EXISTS (SELECT 1 FROM player_freezes f WHERE f.player_id=p.id AND f.end_date IS NULL))")
_PCOLS = "p.id, p.full_name, p.status, p.group_id, p.guardian_phone, p.parent2_phone, p.phone"


def _phone(p):
    return p["guardian_phone"] or p["parent2_phone"] or p["phone"] or ""


def _wa(host, p, price):
    """wa.me reminder in Arabic for a player whose package ended (the academy's own wording)."""
    if not any(ch.isdigit() for ch in _phone(p)):
        return ""
    msg = translate("ar", "rn_wa_ended_" + db.current_academy())
    msg = host.render_template_msg(msg, p["full_name"], None, f"{price:g}" if price else "")
    return host.wa_link(_phone(p), msg)


def _names(con, lang):
    """{package id: display name} (one query)."""
    return {r["id"]: (r["name_ar"] if lang == "ar" else r["name_en"])
            for r in con.execute("SELECT id, name_en, name_ar FROM packages").fetchall()}


def _item(p, sub, groups, names, lang):
    g = groups.get(p["group_id"])
    return {"id": p["id"], "name": p["full_name"], "frozen": p["status"] == "frozen", "phone": _phone(p),
            "group": (g["name_ar"] if lang == "ar" else g["name_en"]) if g else "",
            "package": names.get(sub["package_id"]) or sub["package_name"] or "", "price": sub["price"] or 0,
            "total": sub["sessions_total"]}


def compute(con, host, lang="en", today=None, settings=None):
    """{'active': [...], 'due': [...]} from the calendar math (db.sub_progress through the read cache).
    Never writes: get_active_subscription (which syncs rows) is not used here."""
    own = getattr(db._RC, "data", None) is None       # HEAD / scripts: the cache keeps it to a few queries
    if own:
        db.read_cache_begin()
    try:
        return _compute(con, host, lang, today, settings)
    finally:
        if own:
            db.read_cache_end()


def _cannot_outlive(newer, prog, older, private):
    """True when the older package cannot still be running after the newer one (progress `prog`) has ended.
    Both count real sessions from their own start on one shared calendar (same player, same closed days
    and freezes), so an older package outlasts a newer one only with MORE sessions. Saves computing every
    old package of every lapsed player. Always computed instead: private academies (make-ups move an end
    date), a newer package with no calendar dates, legacy paused days, and rows with no sessions (they
    keep their stored expiry)."""
    paused = lambda s: "paused_days" in s.keys() and (s["paused_days"] or 0)
    return (not private and bool(prog["dates"]) and not paused(older) and not paused(newer)
            and 0 < int(older["sessions_total"] or 0) <= int(newer["sessions_total"] or 0))


def _compute(con, host, lang, today, settings):
    today = today or date.today()
    st = settings or db.get_settings()
    since = (today - timedelta(days=LOOKBACK)).isoformat()
    people = con.execute(f"SELECT {_PCOLS} FROM players p WHERE {_CAND} ORDER BY p.full_name", (since, since)).fetchall()
    subs = {}
    for s in con.execute(f"SELECT * FROM subscriptions WHERE player_id IN (SELECT p.id FROM players p WHERE {_CAND}) "
                         "ORDER BY player_id, start_date DESC, id DESC", (since, since)).fetchall():
        subs.setdefault(s["player_id"], []).append(s)
    groups, names = db._groups_map(con), _names(con, lang)
    private = db.academy_info()["model"] == "private"        # make-ups can move a package's end: no shortcut there
    active, due = [], []
    for p in people:
        mine = subs.get(p["id"])
        if not mine:
            if p["status"] == "frozen":                 # frozen counts as active, package or not
                active.append({"id": p["id"], "name": p["full_name"], "frozen": True, "phone": _phone(p),
                               "group": "", "package": "", "price": 0})
            continue
        latest = mine[0]
        prog = db.sub_progress(con, latest, st)
        if latest["start_date"] > today.isoformat() or not prog["active"]:
            # one waits to start, or a newer drop-in already ended: show the package running now
            ended = latest["start_date"] <= today.isoformat()
            for older in mine[1:]:
                if older["start_date"] <= today.isoformat():
                    if ended and _cannot_outlive(latest, prog, older, private):
                        continue
                    running = db.sub_progress(con, older, st)
                    if running["active"]:
                        latest, prog = older, running
                        break
        it = _item(p, latest, groups, names, lang)
        if prog["active"] or it["frozen"]:
            it.update(left=prog["left"], expiry=prog["expiry"], days_left=prog["days_left"],
                      starts=latest["start_date"] if latest["start_date"] > today.isoformat() else "")
            active.append(it)
        else:
            ago = (today - date.fromisoformat(prog["expiry"])).days
            if ago <= LAPSE_DAYS:
                it.update(expiry=prog["expiry"], days_ago=ago, wa=_wa(host, p, it["price"]))
                due.append(it)
    active.sort(key=lambda i: (i["frozen"], i.get("days_left", 0), i.get("left", 0), i["name"]))   # ending soon first, frozen last
    due.sort(key=lambda i: (i["days_ago"], i["name"]))                        # freshest first
    return {"active": active, "due": due}


def _nosub_sql(con, host, lang, today, offset):
    """Who has no subscription: ended more than LAPSE_DAYS ago, never had one, or left. One page, on demand."""
    cut = (today - timedelta(days=LAPSE_DAYS)).isoformat()
    base = ("FROM players p LEFT JOIN subscriptions s ON s.id=(SELECT s2.id FROM subscriptions s2 WHERE s2.player_id=p.id "
            "ORDER BY s2.start_date DESC, s2.id DESC LIMIT 1) WHERE p.status NOT IN ('pending','frozen') "
            "AND (p.status IN ('left','callback') OR s.id IS NULL OR s.expiry_date<?)")
    total = con.execute("SELECT COUNT(*) c " + base, (cut,)).fetchone()["c"]
    rows = con.execute(f"SELECT {_PCOLS}, s.expiry_date, s.price, s.sessions_total, s.package_id, s.package_name "
                       f"{base} ORDER BY CASE WHEN s.expiry_date IS NULL THEN 1 ELSE 0 END, s.expiry_date DESC, "
                       f"p.full_name, p.id LIMIT {PAGE} OFFSET {int(offset)}", (cut,)).fetchall()
    groups, names = db._groups_map(con), _names(con, lang)
    out = []
    for r in rows:
        it = _item(r, r, groups, names, lang)
        it["is_left"] = r["status"] in ("left", "callback")
        it["is_callback"] = r["status"] == "callback"
        if r["expiry_date"]:
            it.update(expiry=r["expiry_date"], days_ago=(today - date.fromisoformat(r["expiry_date"])).days)
            if not it["is_left"]:
                it["wa"] = _wa(host, r, it["price"])
        out.append(it)
    return out, total


def standing(con, host):
    """Who counts as active today: {'subscribed': ids, 'frozen': ids, 'live': both, 'none': head count}.
    Everyone else (except not-yet-approved players) has no subscription."""
    running = compute(con, host, host.current_lang())["active"]
    frozen = {r["id"] for r in con.execute("SELECT id FROM players WHERE status='frozen'").fetchall()}
    left = {r["id"] for r in con.execute("SELECT id FROM players WHERE status IN ('left','callback')").fetchall()}
    subscribed = {i["id"] for i in running} - frozen - left
    total = con.execute("SELECT COUNT(*) c FROM players WHERE status!='pending'").fetchone()["c"]
    live = subscribed | frozen
    return {"subscribed": subscribed, "frozen": frozen, "live": live, "none": max(0, total - len(live))}


def summary(host):
    """Counts for the dashboard card (cheap once the page caches are warm)."""
    con = db.get_db()
    try:
        r = compute(con, host, host.current_lang())
        return {"active": len(r["active"]), "due": len(r["due"])}
    except Exception:       # a card must never take the dashboard down
        return {"active": 0, "due": 0}
    finally:
        con.close()


HOST = "app"


def register(app):
    global HOST
    HOST = app.import_name
    host = sys.modules[HOST]
    app.add_template_global(lambda: summary(host), "renewal_summary")

    @app.route("/renewals")
    @host.require_role("admin")
    def renewals_page():
        lang = host.current_lang()
        tab = request.args.get("tab") if request.args.get("tab") in ("active", "due", "none") else "due"
        page = max(0, request.args.get("page", 0, type=int))
        today = date.today()
        con = db.get_db()
        try:
            r = compute(con, host, lang, today)
            rows, total = r.get(tab), None
            if tab == "none":
                rows, total = _nosub_sql(con, host, lang, today, page * PAGE)
        finally:
            con.close()
        counts = {"active": len(r["active"]), "due": len(r["due"])}
        return render_template("renewals.html", tab=tab, rows=rows, counts=counts, total=total, page=page, per=PAGE,
                               lapse_days=LAPSE_DAYS)
