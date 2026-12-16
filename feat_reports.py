# -*- coding: utf-8 -*-
"""Finance reports (/reports): player counts, revenue by source, daily / monthly / yearly cash flow, Excel.
Read-only. Cash rules are the cash box's (money received up to today, month_expense_total, salaries when paid),
so "out" can differ from the finance page's profit view while salaries are still unpaid. Each academy reads only its own schema."""
import io
import re
import sys
from datetime import date

from flask import render_template, request, send_file

import database as db
import excel_io
from i18n import translate

SOURCES = ("packages", "sessions", "tournaments", "sponsorship", "events")
IN_COLS = ("cash", "cliq", "other_pay")


def _zero():
    return dict.fromkeys(IN_COLS + SOURCES + ("in", "out"), 0.0)


def _add_in(row, amount, source, method=None):
    row["in"] += amount
    row[source] += amount
    if method:
        row[method] += amount


def _finish(label, row):
    out = {k: round(row[k], 3) for k in _zero()}
    out.update(label=label, net=round(row["in"] - row["out"], 3))
    return out


def _sum(rows, label):
    total = _zero()
    for r in rows:
        for k in total:
            total[k] += r[k]
    return _finish(label, total)


def build(con, month, st=None):
    """{'daily', 'daily_total', 'untied', 'monthly', 'yearly', 'month_sources', 'year_sources'} for `month`."""
    st = st or db.get_settings()
    today, this_month = db.today_str(), date.today().strftime("%Y-%m")
    months, days = {}, {}
    for p in con.execute("SELECT pm.date, pm.amount, pm.method, pm.bank_amount, s.sessions_total FROM payments pm "
                         "LEFT JOIN subscriptions s ON s.id=pm.subscription_id WHERE pm.date<=?", (today,)).fetchall():
        source = "packages" if (p["sessions_total"] or 0) > 1 else "sessions"
        method = p["method"] if p["method"] in ("cash", "cliq") else "other_pay"
        _add_in(months.setdefault(p["date"][:7], _zero()), p["amount"], source, method)
        if p["date"].startswith(month):
            day = days.setdefault(p["date"], _zero())
            _add_in(day, p["amount"], source, method)
            if p["bank_amount"] is not None and p["bank_amount"] < p["amount"]:
                day["out"] += p["amount"] - p["bank_amount"]
    for e in con.execute("SELECT date, amount, kind FROM events WHERE amount>0 AND date<=?", (today,)).fetchall():
        source = {"tournament": "tournaments", "sponsorship": "sponsorship"}.get(e["kind"], "events")
        _add_in(months.setdefault(e["date"][:7], _zero()), e["amount"], source)
        if e["date"].startswith(month):
            _add_in(days.setdefault(e["date"], _zero()), e["amount"], source)
    paid = {}
    for s in con.execute("SELECT date, amount FROM salary_payouts WHERE date<=?", (today,)).fetchall():
        paid[s["date"][:7]] = paid.get(s["date"][:7], 0) + s["amount"]
        if s["date"].startswith(month):
            days.setdefault(s["date"], _zero())["out"] += s["amount"]

    # money out per month, from the first month anything happened
    starts = [m for m in months if m <= this_month] + list(paid)
    for sql in ("SELECT MIN(date) m FROM expenses", "SELECT MIN(join_date) m FROM coaches WHERE active=1"):
        v = con.execute(sql).fetchone()["m"]
        if v:
            starts.append(v[:7])
    tracked = st.get("salary_tracking_from") or this_month
    for m in db._months_from(min(starts), this_month) if starts else []:
        out = db.month_expense_total(con, m, st) + paid.get(m, 0)
        if m < tracked:
            out += db.month_salaries(con, m)          # settled before payouts were tracked
        if out:
            months.setdefault(m, _zero())["out"] += out

    for r in db.month_expense_rows(con, month, st) if month <= this_month else []:
        if r["kind"] == db.EXP_ONCE and not r.get("fee_row") and r["date"] <= today:
            days.setdefault(r["date"], _zero())["out"] += r["amount"]

    year = month[:4]
    daily = [_finish(d, days[d]) for d in sorted(days)]
    month_row = _finish(month, months.get(month, _zero()))
    in_year = [_finish(m, months[m]) for m in sorted(months) if m.startswith(year)]
    yearly = [_sum([months[m] for m in months if m.startswith(y)], y) for y in sorted({m[:4] for m in months})]
    return {"daily": daily, "untied": round(month_row["out"] - sum(r["out"] for r in daily), 3),
            "daily_total": month_row, "monthly": in_year, "yearly": yearly,
            "month_sources": month_row, "year_sources": _sum(in_year, year)}


def _month_arg():
    m = request.args.get("month") or ""
    if re.fullmatch(r"(19|20)\d\d-(0[1-9]|1[0-2])", m):
        return m
    return date.today().strftime("%Y-%m")


def _workbook(lang, month, data, counts):
    from openpyxl import Workbook

    def tr(k):
        return translate(lang, "x_rp_" + k)

    wb = Workbook()
    wb.remove(wb.active)

    def sheet(title, headers, rows):
        excel_io._sheet(wb, re.sub(r"[\\/*?:\[\]]", " ", title)[:31], headers, rows, lang == "ar")

    sheet(tr("title"), [tr("date"), month],
          [(tr("subscribed"), counts["subscribed"]), (tr("frozen"), counts["frozen"]), (tr("no_sub"), counts["none"])])
    sheet(tr("sources"), [tr("sources"), month, month[:4]],
          [(tr(s), data["month_sources"][s], data["year_sources"][s]) for s in SOURCES]
          + [(tr("total"), data["month_sources"]["in"], data["year_sources"]["in"])])
    cols = IN_COLS + ("in", "out", "net")
    head = [tr("date")] + [tr(c) for c in cols]

    def rows(items):
        return [[r["label"]] + [r[c] for c in cols] for r in items]

    daily = rows(data["daily"])
    if data["untied"]:
        daily.append([tr("untied"), "", "", "", "", data["untied"], -data["untied"]])
    daily.append([tr("total")] + [data["daily_total"][c] for c in cols])
    sheet(tr("daily"), head, daily)
    sheet(tr("monthly"), head, rows(data["monthly"]))
    sheet(tr("yearly"), head, rows(data["yearly"]))
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def register(app):
    host = sys.modules[app.import_name]

    def load():
        month = _month_arg()
        con = db.get_db()
        try:
            data = build(con, month)
            who = host._standing(con)
            months = host.month_options(con)
        finally:
            con.close()
        if month not in months:
            months.insert(0, month)
        counts = {"subscribed": len(who["subscribed"]), "frozen": len(who["frozen"]), "none": who["none"]}
        return month, months, data, counts

    @app.route("/reports")
    @host.require_role("admin")
    def reports_page():
        month, months, data, counts = load()
        return render_template("reports.html", month=month, months=months, d=data, counts=counts,
                               sources=SOURCES, cols=IN_COLS + ("in", "out", "net"))

    @app.route("/reports/export")
    @host.require_role("admin")
    def reports_export():
        month, _, data, counts = load()
        return send_file(_workbook(host.current_lang(), month, data, counts), as_attachment=True,
                         download_name=f"{db.current_academy()}-finance-{month}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
