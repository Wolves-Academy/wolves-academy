# -*- coding: utf-8 -*-
"""CliQ two bills: gross revenue stays, the derived fee is one expense line per month, cash is reduced exactly once."""
from harness import *

LAST_MONTH = (T.replace(day=1) - timedelta(days=5)).isoformat()


def _kid(academy="amman", name="Cliq Kid"):
    with db.use_academy(academy):
        con = db.get_db(); pid = new_player(con, name, gid=None); con.close()
    return pid


def _nums(academy="amman"):
    with db.use_academy(academy):
        con = db.get_db()
        db.read_cache_begin()
        try:
            st = db.get_settings()
            return {"fin": db.finance(con), "cash": db.cash_balance(con, st), "proj": db.month_projection(con, st),
                    "weekly": db.weekly_cash(con, 2, st), "rows": db.month_expense_rows(con), "fee": db.cliq_fee(con, T.strftime("%Y-%m")),
                    "cats": db.expenses_by_category(con)}
        finally:
            db.read_cache_end(); con.close()


def gate_numbers():
    pid = _kid()
    base = _nums()
    check(base["cash"] == 0 and not base["rows"] and base["fee"] == 0, "no payments: nothing changes, no fee row")
    with db.use_academy("amman"):
        con = db.get_db()
        db.create_subscription(con, pid, iso(0), price=150, sessions_total=12, amount=150, method="cliq", bank_amount=149.85)
        r = con.execute("SELECT amount, bank_amount FROM payments").fetchone(); con.close()
    check((r["amount"], r["bank_amount"]) == (150, 149.85), "both bills stored")
    n = _nums()
    check(n["fee"] == 0.15, f"fee 15 qirsh = 0.15 JD, got {n['fee']}")
    check(n["fin"]["revenue"] == 150, f"revenue stays the package amount: {n['fin']['revenue']}")
    check(n["fin"]["other"] == 0.15 and n["fin"]["expenses"] == 0.15 and n["fin"]["profit"] == 149.85, f"finance {n['fin']}")
    check(n["cash"] == 149.85, f"net cash = gross - fee exactly once: {n['cash']}")
    check(n["proj"]["received"] == 150 and n["proj"]["costs"] == 0.15, f"projection {n['proj']['received']} / {n['proj']['costs']}")
    check(n["weekly"][-1]["cash"] == 150, "weekly cash stays gross")
    fee_rows = [r for r in n["rows"] if r.get("fee_row")]
    check(len(fee_rows) == 1 and fee_rows[0]["amount"] == 0.15 and fee_rows[0]["id"] is None, "one synthetic, non-editable fee row")
    check(n["cats"] == [{"category": "cliq_fee", "total": 0.15, "share": 100}], f"breakdown {n['cats']}")
    # a second CliQ payment the same month: still one row, fees add up
    with db.use_academy("amman"):
        con = db.get_db(); db.add_payment(con, pid, 100, method="cliq", bank_amount=99.9); con.close()
    n = _nums()
    check(len([r for r in n["rows"] if r.get("fee_row")]) == 1 and n["fee"] == 0.25, "one row, fees add up")
    check(n["cash"] == 249.75 and n["fin"]["revenue"] == 250, f"cash {n['cash']} revenue {n['fin']['revenue']}")
    # cash and CliQ without a bank amount carry no fee
    with db.use_academy("amman"):
        con = db.get_db()
        db.add_payment(con, pid, 10, method="cash", bank_amount=5)           # ignored: not CliQ
        db.add_payment(con, pid, 10, method="cliq")                           # blank: same as the amount
        db.add_payment(con, pid, 10, method="cliq", bank_amount=10)           # equal: no fee
        got = [r["bank_amount"] for r in con.execute("SELECT bank_amount FROM payments ORDER BY id").fetchall()]
        con.close()
    check(got == [149.85, 99.9, None, None, 10.0], f"bank amounts stored {got}")
    check(_nums()["fee"] == 0.25 and _nums()["cash"] == 279.75, "no extra fee")
    # last month's payment: fee belongs to that month, cash still reduced once
    with db.use_academy("amman"):
        con = db.get_db(); db.add_payment(con, pid, 150, pay_date=LAST_MONTH, method="cliq", bank_amount=149.85); con.close()
        con = db.get_db(); lm = db.finance(con, LAST_MONTH[:7]); cash = db.cash_balance(con); con.close()
    check(lm["other"] == 0.15 and lm["revenue"] == 150, f"last month: {lm}")
    check(cash == 429.6, f"cash over two months {cash}")      # 430 gross - 0.4 fees
    # the other academy is untouched
    w = _nums("wolves")
    check(w["cash"] == 0 and w["fee"] == 0 and not w["rows"], "wolves has no fee")
    # the finance page shows the fee in qirsh on a line that cannot be edited
    am = login("amman")
    body = get(am, "/finance").get_data(as_text=True)
    check("−25 qirsh" in body and "/expenses/None/" not in body, "finance page shows the fee in qirsh")
    get(am, "/finance?month=" + LAST_MONTH[:7])
    return "GATE_CLIQ_NUMBERS_OK"


def gate_forms():
    pid = _kid()
    am = login("amman")
    renew = lambda **kw: post(am, f"/api/players/{pid}/renew", json={"price": 150, "amount": 150, "sessions_total": 12,
                                                                       "start_date": iso(0), "method": "cliq", **kw})
    for bad in (151, -1, "abc", "nan"):
        r = renew(bank_amount=bad)
        check(r.status_code == 400 and r.get_json()["error"] == "bank_amount", f"renew refuses bank {bad!r}")
    with db.use_academy("amman"):
        con = db.get_db(); check(con.execute("SELECT COUNT(*) c FROM subscriptions").fetchone()["c"] == 0, "nothing saved on refusal"); con.close()
    r = renew(bank_amount=149.85)
    check(r.status_code == 200, "renew with both bills")
    with db.use_academy("amman"):
        con = db.get_db(); pay = con.execute("SELECT * FROM payments").fetchone(); con.close()
    check(pay["bank_amount"] == 149.85, "stored")
    # pay form
    r = post(am, f"/api/players/{pid}/pay", json={"amount": 20, "method": "cliq", "bank_amount": 25})
    check(r.status_code == 400, "pay refuses bank > amount")
    r = post(am, f"/api/players/{pid}/pay", json={"amount": 20, "method": "cliq", "bank_amount": 19.9})
    check(r.status_code == 200, "pay with both bills")
    # new player form
    r = post(am, "/players/new", {"first_name": "Form", "middle_name": "A", "last_name": "Kid", "gender": "M", "create_sub": "1", "sub_price": "50",
                                  "sub_paid": "50", "sub_sessions": "12", "sub_start": iso(0), "sub_method": "cliq", "sub_bank": "49.9"})
    check(r.status_code == 302, "new player form")
    with db.use_academy("amman"):
        con = db.get_db(); b = con.execute("SELECT bank_amount FROM payments WHERE amount=50").fetchone()["bank_amount"]; con.close()
    check(b == 49.9, "new player form stores the bank amount")
    # edit: keep fee consistent
    pid1 = pay["id"]
    r = post(am, f"/payments/{pid1}/edit", {"amount": "100", "method": "cliq", "date": iso(0), "note": ""})
    check(r.status_code == 400, "lowering the amount below the bank amount is refused")
    r = post(am, f"/payments/{pid1}/edit", {"amount": "100", "method": "cliq", "bank_amount": "99.9", "date": iso(0), "note": ""})
    check(r.status_code == 302, "edit with new bank amount")
    r = post(am, f"/payments/{pid1}/edit", {"amount": "50", "method": "cliq", "date": iso(0), "note": "x"})   # old form: no field
    check(r.status_code == 400, "old form without the field keeps the bank amount and is checked against it")
    r = post(am, f"/payments/{pid1}/edit", {"amount": "100", "method": "cliq", "date": iso(0), "note": "x"})
    with db.use_academy("amman"):
        con = db.get_db(); row = con.execute("SELECT * FROM payments WHERE id=?", (pid1,)).fetchone(); con.close()
    check(row["bank_amount"] == 99.9 and row["note"] == "x", "bank amount kept when the form has no field")
    r = post(am, f"/payments/{pid1}/edit", {"amount": "100", "method": "cliq", "bank_amount": "", "date": iso(0), "note": ""})
    with db.use_academy("amman"):
        con = db.get_db(); row = con.execute("SELECT bank_amount FROM payments WHERE id=?", (pid1,)).fetchone(); con.close()
    check(row["bank_amount"] is None, "blank bank amount = same as amount")
    post(am, f"/payments/{pid1}/edit", {"amount": "100", "method": "cliq", "bank_amount": "99.9", "date": iso(0), "note": ""})
    # cliq -> cash clears the bank amount, so the fee disappears
    post(am, f"/payments/{pid1}/edit", {"amount": "100", "method": "cash", "bank_amount": "99.9", "date": iso(0), "note": ""})
    with db.use_academy("amman"):
        con = db.get_db(); row = con.execute("SELECT bank_amount FROM payments WHERE id=?", (pid1,)).fetchone(); con.close()
    check(row["bank_amount"] is None, "cliq -> cash clears bank_amount")
    return "GATE_CLIQ_FORMS_OK"


def gate_receipt():
    pid = _kid()
    am = login("amman")
    with db.use_academy("amman"):
        con = db.get_db()
        db.create_subscription(con, pid, iso(0), price=150, sessions_total=12, amount=150, method="cliq", bank_amount=149.85)
        db.add_payment(con, pid, 10, method="cash")
        rows = con.execute("SELECT id FROM payments ORDER BY id").fetchall(); con.close()
    body = get(am, f"/receipt/{rows[0]['id']}").get_data(as_text=True)
    check("150" in body and "149.85" in body and "15 qirsh" in body, "receipt shows both bills and the fee")
    check("qirsh" not in get(am, f"/receipt/{rows[1]['id']}").get_data(as_text=True), "cash receipt unchanged")
    check("149.85" in get(am, "/payments").get_data(as_text=True), "payments list shows the bank amount")
    card = get(am, f"/players/{pid}").get_data(as_text=True)
    check('name="bank_amount"' in card and "data-cliq-method" in card, "player card forms have the bank field")
    check("data-cliq-method" in get(am, "/attendance").get_data(as_text=True), "renew sheet has the bank field")
    check("sub_bank" in get(am, "/players/new").get_data(as_text=True), "new player form has the bank field")
    # deleting the payment removes the fee
    post(am, f"/payments/{rows[0]['id']}/delete")
    with db.use_academy("amman"):
        con = db.get_db(); fee = db.cliq_fee(con, T.strftime("%Y-%m")); con.close()
    check(fee == 0, "fee gone with the payment")
    return "GATE_CLIQ_RECEIPT_OK"


if __name__ == "__main__":
    main({"numbers": gate_numbers, "forms": gate_forms, "receipt": gate_receipt})
