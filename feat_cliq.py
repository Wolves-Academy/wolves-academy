# -*- coding: utf-8 -*-
"""CliQ two bills: a payment keeps the package amount (revenue) and, for CliQ, what reached the bank.
fee = amount - bank_amount is derived (database.cliq_fee) and shown as one synthetic "CliQ fee" expense
line per month. Forms and receipt live in the shared templates; this module owns the column."""
import database as db


def migrate(con):
    if "bank_amount" not in db._columns(con, "payments"):      # NULL = the bank got the full amount
        con.execute("ALTER TABLE payments ADD COLUMN bank_amount REAL")


db.register_feature("", migrate)


def register(app):
    pass
