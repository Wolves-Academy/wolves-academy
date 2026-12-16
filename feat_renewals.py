# -*- coding: utf-8 -*-
"""Renewal dashboard (/renewals): who is running, who just ended (renew now) and who lapsed.
Old players (ended more than 60 days ago) are hidden from the working lists; the Players page still lists everyone.
Read-only and bounded: a handful of queries however many players there are (spec: docs/PLAN_TWO_ACADEMIES.md section 6)."""
import sys
from datetime import date, timedelta

from flask import render_template, request

import database as db
from i18n import translate

LAPSE_DAYS = 60           # ended longer ago than this = lapsed
LOOKBACK = LAPSE_DAYS + 120    # a package is assumed shorter than 120 days, so older ones cannot be running or due
PAGE = 100

SCHEMA = """
-- rev 1 latest-package lookups per player
CREATE INDEX IF NOT EXISTS idx_subs_player_start ON subscriptions(player_id, start_date);
"""
db.register_feature(SCHEMA)

# players the working lists look at: a recent or future package, or a freeze that is still open
_CAND = ("p.status NOT IN ('left','pending') AND (EXISTS (SELECT 1 FROM subscriptions s WHERE s.player_id=p.id "
         "AND (s.start_date>=? OR s.expiry_date>=?)) OR EXISTS (SELECT 1 FROM player_freezes f WHERE f.player_id=p.id AND f.end_date IS NULL))")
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
    active, due = [], []
    for p in people:
        mine = subs.get(p["id"])
        if not mine:
            continue
        latest = mine[0]
        prog = db.sub_progress(con, latest, st)
        if latest["start_date"] > today.isoformat() and len(mine) > 1:
            running = db.sub_progress(con, mine[1], st)     # a package waits to start: show the one running now
            if running["active"]:
                latest, prog = mine[1], running
        it = _item(p, latest, groups, names, lang)
        if prog["active"]:
            it.update(left=prog["left"], expiry=prog["expiry"], days_left=prog["days_left"],
                      starts=latest["start_date"] if latest["start_date"] > today.isoformat() else "")
            active.append(it)
        else:
            ago = (today - date.fromisoformat(prog["expiry"])).days
            if ago <= LAPSE_DAYS:
                it.update(expiry=prog["expiry"], days_ago=ago, wa=_wa(host, p, it["price"]))
                due.append(it)
    active.sort(key=lambda i: (i["days_left"], i["left"], i["name"]))       # ending soon first
    due.sort(key=lambda i: (i["days_ago"], i["name"]))                        # freshest first
    return {"active": active, "due": due}


def _lapsed_sql(con, host, lang, today, offset):
    """Latest package ended more than LAPSE_DAYS ago (stored expiry, kept in step by the app). One page, on demand."""
    cut = (today - timedelta(days=LAPSE_DAYS)).isoformat()
    base = ("FROM players p JOIN subscriptions s ON s.player_id=p.id WHERE p.status NOT IN ('left','pending') "
            "AND s.id=(SELECT s2.id FROM subscriptions s2 WHERE s2.player_id=p.id ORDER BY s2.start_date DESC, s2.id DESC LIMIT 1) "
            "AND s.expiry_date<?")
    total = con.execute("SELECT COUNT(*) c " + base, (cut,)).fetchone()["c"]
    rows = con.execute(f"SELECT {_PCOLS}, s.expiry_date, s.price, s.sessions_total, s.package_id, s.package_name "
                       f"{base} ORDER BY s.expiry_date DESC, p.id LIMIT {PAGE} OFFSET {int(offset)}", (cut,)).fetchall()
    groups, names = db._groups_map(con), _names(con, lang)
    out = []
    for r in rows:
        it = _item(r, r, groups, names, lang)
        it.update(expiry=r["expiry_date"], days_ago=(today - date.fromisoformat(r["expiry_date"])).days,
                  wa=_wa(host, r, it["price"]))
        out.append(it)
    return out, total


def _nopackage_sql(con, lang, offset):
    """Players who never had a package, plus everyone marked left."""
    base = ("FROM players p WHERE p.status!='pending' AND (p.status='left' OR NOT EXISTS "
            "(SELECT 1 FROM subscriptions s WHERE s.player_id=p.id))")
    total = con.execute("SELECT COUNT(*) c " + base).fetchone()["c"]
    rows = con.execute(f"SELECT {_PCOLS} {base} ORDER BY p.full_name LIMIT {PAGE} OFFSET {int(offset)}").fetchall()
    groups = db._groups_map(con)
    out = []
    for r in rows:
        g = groups.get(r["group_id"])
        out.append({"id": r["id"], "name": r["full_name"], "is_left": r["status"] == "left", "phone": _phone(r),
                    "group": (g["name_ar"] if lang == "ar" else g["name_en"]) if g else ""})
    return out, total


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


def register(app):
    host = sys.modules[app.import_name]
    app.add_template_global(lambda: summary(host), "renewal_summary")

    @app.route("/renewals")
    @host.require_role("admin")
    def renewals_page():
        lang = host.current_lang()
        tab = request.args.get("tab") if request.args.get("tab") in ("active", "due", "lapsed", "none") else "due"
        page = max(0, request.args.get("page", 0, type=int))
        today = date.today()
        con = db.get_db()
        try:
            r = compute(con, host, lang, today)
            rows, total = r.get(tab), None
            if tab == "lapsed":
                rows, total = _lapsed_sql(con, host, lang, today, page * PAGE)
            elif tab == "none":
                rows, total = _nopackage_sql(con, lang, page * PAGE)
        finally:
            con.close()
        counts = {"active": len(r["active"]), "due": len(r["due"])}
        return render_template("renewals.html", tab=tab, rows=rows, counts=counts, total=total, page=page, per=PAGE,
                               lapse_days=LAPSE_DAYS)
