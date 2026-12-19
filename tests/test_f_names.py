# -*- coding: utf-8 -*-
"""First, middle and last name are all required on NEW players (form, court add, intake); birth date is picked."""
import os
from harness import *


def gate_names():
    for academy in ("amman", "wolves"):
        c = login(academy)
        page = get(c, "/players/new").get_data(as_text=True)
        check(page.count("<label") == page.count("</label>"), f"{academy}: player form labels balanced")
        check(page.count('aria-hidden="true"> *') >= 3 and 'name="middle_name" required' in page, f"{academy}: three red stars, middle required")
        check('class="birth-pick' in page and 'type="hidden" name="birth_date"' in page and 'type="date" value' not in page.split("birth_date")[1][:80],
              f"{academy}: birth date is a picker")
        base = {"first_name": "Nora", "last_name": "Haddad", "gender": "F", "status": "active", "group_id": "",
                "source": "friend", "lead_trial": ""}
        r = post(c, "/players/new", base)
        check(r.status_code == 200 and ("all required" in r.get_data(as_text=True)), f"{academy}: new player without middle refused")
        with db.use_academy(academy):
            con = db.get_db()
            check(not con.execute("SELECT 1 FROM players WHERE first_name='Nora'").fetchone(), f"{academy}: nothing saved")
            con.close()
        r = post(c, "/players/new", {**base, "middle_name": "Sami"})
        check(r.status_code == 302, f"{academy}: all three saves ({r.status_code})")
        with db.use_academy(academy):
            con = db.get_db()
            p = con.execute("SELECT * FROM players WHERE first_name='Nora'").fetchone()
            check(p and p["full_name"] == "Nora Sami Haddad" and p["middle_name"] == "Sami", f"{academy}: parts stored")
            # an old two-part player still edits and saves
            old = con.execute("INSERT INTO players (full_name,first_name,last_name,status,join_date) VALUES ('Jana Dabbas','Jana','Dabbas','active','2026-01-01')").lastrowid
            con.commit()
            con.close()
        r = post(c, f"/players/{old}/edit", {"first_name": "Jana", "last_name": "Dabbas", "gender": "F", "status": "active", "notes": "x",
                                              "source": "friend"})
        check(r.status_code == 302, f"{academy}: editing a 2-part player still saves ({r.status_code})")
        with db.use_academy(academy):
            con = db.get_db()
            o = con.execute("SELECT full_name, middle_name FROM players WHERE id=?", (old,)).fetchone()
            check(o["full_name"] == "Jana Dabbas" and not o["middle_name"], f"{academy}: 2-part name kept as is")
            con.close()
        # a new 3-part name must still hit the older 2-part record (same first + last)
        r = post(c, "/players/new", {**base, "first_name": "Jana", "middle_name": "Sami", "last_name": "Dabbas"})
        html = r.get_data(as_text=True)
        check(r.status_code == 200 and "Jana Dabbas is already in the system" in html and "add its middle name" in html,
              f"{academy}: form catches the 2-part twin and names the older record")
        # empty-looking parts are empty
        for bad in ("\u200b", "\u200f\ufeff", "\x00", "\u202b", "\u061c", "\u00ad"):
            r = post(c, "/players/new", {**base, "first_name": "Zed", "middle_name": bad, "last_name": "Zee"})
            check(r.status_code == 200 and "all required" in r.get_data(as_text=True), f"{academy}: invisible middle {bad!r} refused")
        # court add
        with db.use_academy(academy):
            con = db.get_db()
            gid = con.execute("INSERT INTO groups (name_ar,name_en) VALUES ('ج','G')").lastrowid
            con.commit()
            con.close()
        r = c.post("/api/attendance/add-player", json={"first_name": "Lina", "last_name": "Omar", "group_id": gid}, environ_base=REMOTE)
        check(r.status_code == 400 and r.get_json()["error"] == "name3", f"{academy}: court add needs 3")
        r = c.post("/api/attendance/add-player", json={"first_name": "Lina", "middle_name": "Ali", "last_name": "Omar", "group_id": gid}, environ_base=REMOTE)
        check(r.status_code == 200, f"{academy}: court add with 3 ok")
        r = c.post("/api/attendance/add-player", json={"name": "Old Style Name", "group_id": gid}, environ_base=REMOTE)
        check(r.status_code == 400, f"{academy}: one-field name no longer accepted")
        r = c.post("/api/attendance/add-player", json={"first_name": "Jana", "middle_name": "Sami", "last_name": "Dabbas", "group_id": gid}, environ_base=REMOTE)
        check(r.status_code == 409 and r.get_json().get("name") == "Jana Dabbas", f"{academy}: court add catches the 2-part twin")
        with db.use_academy(academy):
            con = db.get_db()
            p = con.execute("SELECT * FROM players WHERE first_name='Lina'").fetchone()
            check(p and p["middle_name"] == "Ali" and p["full_name"] == "Lina Ali Omar", f"{academy}: court parts stored")
            con.close()
    # intake
    os.environ["WSA_INTAKE_CODE"] = "777777"
    it = appmod.app.test_client()
    check(it.post("/login", data={"academy": "intake", "pin": "777777"}, environ_base=REMOTE).status_code == 302, "intake login")
    row = {"academy": "wolves", "kind": "player", "phone": "0791234567", "source": "friend"}
    r = it.post("/intake/add", data={**row, "full_name": "Two Parts"}, environ_base=REMOTE)
    check(r.status_code == 400, "intake: two-part name refused")
    r = it.post("/intake/add", data={**row, "first_name": "Rami", "last_name": "Odeh"}, environ_base=REMOTE)
    check(r.status_code == 400, "intake: missing middle refused")
    r = it.post("/intake/add", data={**row, "first_name": "Rami", "middle_name": "Sami", "last_name": "Odeh", "birth_date": "2013-04-25"}, environ_base=REMOTE)
    check(r.status_code == 200 and r.get_json().get("ok"), "intake: three parts ok")
    with db.use_academy("wolves"):
        con = db.get_db()
        p = con.execute("SELECT * FROM players WHERE first_name='Rami'").fetchone()
        check(p and p["middle_name"] == "Sami" and p["birth_date"] == "2013-04-25", "intake: parts and picked birth date stored")
        con.close()
    twin = {**row, "first_name": "Jana", "middle_name": "Sami", "last_name": "Dabbas"}
    with db.use_academy("wolves"):
        con = db.get_db(); con.execute("INSERT INTO players (full_name,first_name,last_name,status,join_date) VALUES ('Jana Dabbas','Jana','Dabbas','active','2026-01-01')"); con.commit(); con.close()
    r = it.post("/intake/add", data=twin, environ_base=REMOTE)
    check(r.status_code == 409 and "Dabbas" not in r.get_data(as_text=True), "intake: catches the 2-part twin without echoing a name")
    r = it.post("/intake/add", data={**row, "first_name": "Ali\x00", "middle_name": "B", "last_name": "C"}, environ_base=REMOTE)
    check(r.status_code == 200, f"intake: control character scrubbed, no crash ({r.status_code})")
    page = it.get("/intake", environ_base=REMOTE).get_data(as_text=True)
    check(page.count("<label") == page.count("</label>"), "intake form labels balanced")
    check(page.count('aria-hidden="true"> *') >= 3 and 'class="birth-pick' in page, "intake form: stars and birth picker")
    return "GATE_NAMES_OK"


if __name__ == "__main__":
    main({"names": gate_names})
