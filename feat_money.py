# -*- coding: utf-8 -*-
"""The simple money screens: two big buttons, find a player by name, one-column payment and expense forms."""
import sys
from datetime import date

from flask import abort, redirect, render_template, request, url_for

import database as db


def register(app):
    host = sys.modules[app.import_name]
    admin = host.require_role("admin")       # staff accounts pass through their role's page list

    def categories(st):
        return host.EXPENSE_CATEGORIES + [c for c in st.get("extra_categories", []) if c not in host.EXPENSE_CATEGORIES]

    def cat_name(c):
        key = "exp_cat_" + (c or "other")
        word = host.translate(host.current_lang(), key)
        return c if word == key else word

    app.add_template_global(cat_name, "cat_name")
    host.all_expense_categories = categories

    @app.route("/money")
    @admin
    def money_home():
        return render_template("money_home.html", saved=request.args.get("saved"))

    @app.route("/money/pay")
    @admin
    def money_pay():
        con = db.get_db()
        try:
            # owes = the package balance, the same figure the payment screen shows; visits without a package
            # are not cleared by a payment, only by a renewal
            rows = {r["id"]: r for r in db.money_owed(con)["rows"]}
            people = [{"id": p["id"], "name": p["full_name"], "owes": rows.get(p["id"], {}).get("balance", 0),
                       "renew": bool(rows.get(p["id"], {}).get("unpaid"))}
                      for p in con.execute("SELECT id, full_name FROM players WHERE status<>'pending'").fetchall()]
        finally:
            con.close()
        people.sort(key=lambda r: (-r["owes"], not r["renew"], r["name"]))
        return render_template("money_pay.html", people=people)

    @app.route("/money/pay/<int:pid>")
    @admin
    def money_pay_form(pid):
        con = db.get_db()
        try:
            p = con.execute("SELECT id, full_name FROM players WHERE id=?", (pid,)).fetchone()
            if not p:
                abort(404)
            balance = db.player_balance(con, pid)
            sub = con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
            unpaid = con.execute("SELECT COUNT(*) c FROM attendance WHERE player_id=? AND unpaid=1", (pid,)).fetchone()["c"]
        finally:
            con.close()
        return render_template("money_pay_form.html", p=p, balance=balance, sub=sub, unpaid=unpaid,
                               today=date.today().isoformat())

    @app.route("/money/expense", methods=["GET", "POST"])
    @admin
    def money_expense():
        st, error, form = db.get_settings(), None, request.form
        if request.method == "POST":
            try:
                amount = float(form.get("amount") or 0)
            except ValueError:
                amount = 0
            category = form.get("category")
            if not 0 < amount < 1_000_000:
                error = "mn_err_amount"
            elif category not in categories(st):
                error = "mn_err_category"
            else:
                on = host._iso(form.get("date")) or date.today().isoformat()
                con = db.get_db()
                con.execute("INSERT INTO expenses (date, category, amount, note) VALUES (?,?,?,?)",
                            (on, category, amount, (form.get("note") or "").strip()[:200]))
                con.commit()
                con.close()
                import feat_staff
                feat_staff.note(f"expense {amount:g} JD ({category})")
                return redirect(url_for("money_home", saved="expense"))
        month = date.today().strftime("%Y-%m")
        con = db.get_db()
        try:
            recent = con.execute("SELECT date, category, amount, note FROM expenses WHERE date LIKE ? "
                                 "ORDER BY id DESC LIMIT 5", (month + "%",)).fetchall()
        finally:
            con.close()
        return render_template("money_expense.html", categories=categories(st), recent=recent, form=form,
                               error=error, today=date.today().isoformat()), 400 if error else 200

    @app.route("/money/category", methods=["POST"])
    @admin
    def money_category():
        if host.current_role() != "admin":
            abort(403)
        name = " ".join((request.form.get("name") or "").replace("<", " ").split())[:30]
        st = db.get_settings()
        if name and name not in categories(st):
            st["extra_categories"] = st.get("extra_categories", []) + [name]
            db.save_settings(st)
        return redirect(url_for("money_expense"))
