# -*- coding: utf-8 -*-
"""Named packages per academy (name, sessions, price). The renew sheet and the new-player form pick one;
the subscription keeps package_id + package_name. Plan: docs/PLAN_TWO_ACADEMIES.md sections 5 and 6."""
import json
import math
import sys

from flask import g, redirect, render_template, request, url_for

import database as db

SCHEMA = """
-- rev 1 named packages, one set per academy
CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_en TEXT NOT NULL,
    name_ar TEXT NOT NULL,
    sessions INTEGER NOT NULL,
    price REAL NOT NULL,
    active INTEGER DEFAULT 1,
    sort INTEGER DEFAULT 0
);
"""


def migrate(con):
    """Additive: package columns on subscriptions, and a one-time copy of settings.bundles into an empty packages table."""
    scols = db._columns(con, "subscriptions")
    if "package_id" not in scols:
        con.execute("ALTER TABLE subscriptions ADD COLUMN package_id INTEGER")
    if "package_name" not in scols:
        con.execute("ALTER TABLE subscriptions ADD COLUMN package_name TEXT DEFAULT ''")
    copy_bundles(con)


def copy_bundles(con):
    """Idempotent: only while packages is empty AND the settings flag is unset. Runs once, then never again."""
    row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    if not row:                      # brand new database: the app falls back to settings.bundles until packages exist
        return 0
    data = json.loads(row["data"])
    if data.get("packages_copied") or con.execute("SELECT 1 FROM packages LIMIT 1").fetchone():
        return 0
    n = 0
    for i, b in enumerate(data.get("bundles", db.DEFAULT_SETTINGS["bundles"]) or []):
        try:
            sessions, price = int(b["sessions"]), float(b["price"])
        except (KeyError, TypeError, ValueError):
            continue
        con.execute("INSERT INTO packages (name_en,name_ar,sessions,price,active,sort) VALUES (?,?,?,?,1,?)",
                    (b.get("name_en") or b.get("name_ar") or f"{sessions} sessions",
                     b.get("name_ar") or b.get("name_en") or f"{sessions}", sessions, price, i))
        n += 1
    data["packages_copied"] = True
    con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
    return n


db.register_feature(SCHEMA, migrate)


def active_packages():
    """What the sale forms offer: active packages once the academy has any, else the legacy settings.bundles.
    One query per request."""
    key = ("pkgs", db.current_academy())
    if getattr(g, "_pkgs_key", None) != key:
        con = db.get_db()
        try:
            rows = con.execute("SELECT * FROM packages ORDER BY sort, id").fetchall()
        finally:
            con.close()
        st = db.get_settings()
        g._pkgs = [dict(r) for r in rows if r["active"]] if rows else \
            ([] if st.get("packages_copied") else list(st.get("bundles") or []))
        g._pkgs_key = key
    return g._pkgs


def _int(v):
    return int(v) if str(v).strip().isascii() and str(v).strip().lstrip("-").isdecimal() and len(str(v)) < 9 else None


def _clean(f):
    """(name_en, name_ar, sessions, price, sort) from a form, or None when invalid."""
    en, ar = (f.get("name_en") or "").strip()[:60], (f.get("name_ar") or "").strip()[:60]
    en, ar = en or ar, ar or en
    try:
        sessions, price, sort = _int(f.get("sessions")), float(f.get("price")), _int(f.get("sort") or 0)
    except (TypeError, ValueError):
        return None
    if not en or sessions is None or sort is None or not 1 <= sessions <= 200 or not math.isfinite(price) or not 0 <= price <= 10000:
        return None
    return en, ar, sessions, round(price, 3), sort


def register(app):
    admin = sys.modules[app.import_name].require_role("admin")
    app.add_template_global(active_packages, "pkgs")

    @app.route("/packages")
    @admin
    def packages_page():
        con = db.get_db()
        rows = con.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM subscriptions s WHERE s.package_id=p.id) AS used "
            "FROM packages p ORDER BY p.active DESC, p.sort, p.id").fetchall()
        con.close()
        return render_template("packages.html", rows=rows, err=request.args.get("err"))

    @app.route("/packages/save", methods=["POST"])
    @admin
    def packages_save():
        vals = _clean(request.form)
        if not vals:
            return redirect(url_for("packages_page", err=1))
        pid = request.form.get("id", type=int)
        con = db.get_db()
        if pid:
            con.execute("UPDATE packages SET name_en=?, name_ar=?, sessions=?, price=?, sort=? WHERE id=?",
                        vals + (pid,))
        else:
            con.execute("INSERT INTO packages (name_en,name_ar,sessions,price,sort,active) VALUES (?,?,?,?,?,1)", vals)
        con.commit()
        con.close()
        return redirect(url_for("packages_page"))

    @app.route("/packages/<int:pid>/toggle", methods=["POST"])
    @admin
    def packages_toggle(pid):
        con = db.get_db()
        con.execute("UPDATE packages SET active=CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (pid,))
        con.commit()
        con.close()
        return redirect(url_for("packages_page"))

    @app.route("/packages/<int:pid>/delete", methods=["POST"])
    @admin
    def packages_delete(pid):
        """Deleted when nothing was ever sold with it, otherwise only deactivated (history keeps its name)."""
        con = db.get_db()
        with db.atomic(con):
            if con.execute("SELECT 1 FROM subscriptions WHERE package_id=? LIMIT 1", (pid,)).fetchone():
                con.execute("UPDATE packages SET active=0 WHERE id=?", (pid,))
            else:
                con.execute("DELETE FROM packages WHERE id=?", (pid,))
        con.close()
        return redirect(url_for("packages_page"))
