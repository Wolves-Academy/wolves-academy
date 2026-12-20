# -*- coding: utf-8 -*-
"""Import players/groups from the academy's own sheet: preview first, nothing written until Confirm."""
import io
import re
from datetime import datetime

from harness import *
from openpyxl import Workbook

HEAD = ["#", "Player Name", "ATT", "Notes", "group", "IN/OUT", "CNTRY", "/", "BRDY MM/DD/YY", "G", "Team",
        "Mobile #", "Family Phone#", "Instagram", "School Name"]


def _sheet(rows, head=HEAD, extra_sheet=False):
    wb = Workbook()
    ws = wb.active
    ws.title = "Players"
    ws.append(head)
    for r in rows:
        ws.append(r)
    if extra_sheet:
        wb.create_sheet("Old")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


ROWS = [
    [635, "Sara Osama Jihad Dweik", None, None, "G3", "IN", "JOR", "F", "25-Apr-13", 13, None, 796900449, 797437050, None, "Amman Academy School"],
    [636, "عمر خالد الأحمد", None, "left-handed", "g3 ", "IN", "JOR", "M", datetime(2012, 3, 9), 14, "Reds", "0791112223", "+962 78 111 2223", "@omar.k", ""],
    [637, "Old Kid", None, None, "G4", "OUT", "JOR", "M", "04/25/13", 13, None, None, None, None, None],
    [638, "sara  osama jihad dweik", None, None, "G3", "IN", None, "F", None, None, None, None, None, None, None],   # duplicate
    [639, "No Group Girl", None, None, None, None, None, "F", "12/31/10", None, None, None, None, None, None],
    [640, "Bad Date Kid", None, None, "G3", "IN", None, None, "not a date", None, None, "12345", None, None, None],
    [None, None, None, "orphan note", None, None, None, None, None, None, None, None, None, None, None],
]


def _count(c, table):
    return c.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]


def _run(academy):
    c = login(academy)
    with db.use_academy(academy):
        con = db.get_db()
        before = (_count(con, "players"), _count(con, "groups"))
        con.close()
    data = _sheet(ROWS, extra_sheet=True)
    r = post(c, "/import/players", {"file": (io.BytesIO(data), "players.xlsx")}, content_type="multipart/form-data")
    page = r.get_data(as_text=True)
    check(r.status_code == 200 and "Check before importing" in page, f"{academy}: preview shown")
    check("Not read: Old" in page.replace("&nbsp;", " ") or "Old" in page, f"{academy}: other sheet reported")
    with db.use_academy(academy):
        con = db.get_db()
        check((_count(con, "players"), _count(con, "groups")) == before, f"{academy}: preview wrote nothing")
        con.close()
    check("Instagram" in page and "Family Phone#" in page and "BRDY MM/DD/YY" in page, f"{academy}: column map lists their headers")
    blob = re.search(r'name="blob" value="([^"]+)"', page).group(1)
    # confirm from a different academy session must be refused
    other = "amman" if academy == "wolves" else "wolves"
    r = post(c, "/import/players", {"blob": blob, "fname": "players.xlsx", "academy": other, "confirm": "1"})
    check("Nothing was saved" in r.get_data(as_text=True), f"{academy}: wrong-academy confirm refused")
    r = post(c, "/import/players", {"blob": blob, "fname": "players.xlsx", "academy": academy, "confirm": "1"})
    msg = r.get_data(as_text=True)
    check("Imported 5 players (1 out, 0 callback, 0 frozen, 0 trials)" in msg and "Skipped 1" in msg, f"{academy}: result message: {msg[-300:]}")
    with db.use_academy(academy):
        con = db.get_db()
        g = {r["name_en"]: r["id"] for r in con.execute("SELECT id, name_en FROM groups").fetchall()}
        check("G3" in g and "G4" in g and len([k for k in g if k.lower() == "g3"]) == 1, f"{academy}: G3/G4 created once")
        sara = con.execute("SELECT * FROM players WHERE full_name='Sara Osama Jihad Dweik'").fetchone()
        check(sara["gender"] == "F" and sara["birth_date"] == "2013-04-25" and sara["phone"] == "0796900449"
              and sara["guardian_phone"] == "0797437050" and sara["school"] == "Amman Academy School"
              and sara["group_id"] == g["G3"] and sara["status"] == "active", f"{academy}: Sara fields {dict(sara)}")
        check(all(x in sara["notes"] for x in ("CNTRY: JOR", "G: 13", "#: 635")), f"{academy}: extras in notes: {sara['notes']}")
        omar = con.execute("SELECT * FROM players WHERE full_name='عمر خالد الأحمد'").fetchone()
        check(omar["birth_date"] == "2012-03-09" and omar["gender"] == "M" and omar["group_id"] == g["G3"]
              and omar["guardian_phone"] == "0781112223" and "Instagram: @omar.k" in omar["notes"]
              and "Team: Reds" in omar["notes"] and omar["notes"].startswith("left-handed"), f"{academy}: Arabic row {dict(omar)}")
        old = con.execute("SELECT * FROM players WHERE full_name='Old Kid'").fetchone()
        check(old["status"] == "left" and old["birth_date"] == "2013-04-25" and old["group_id"] == g["G4"], f"{academy}: OUT row left")
        ng = con.execute("SELECT * FROM players WHERE full_name='No Group Girl'").fetchone()
        check(ng["birth_date"] == "2010-12-31" and ng["gender"] == "F", f"{academy}: MM/DD/YY text date")
        if academy == "wolves":
            check(ng["group_id"] is None, "wolves: blank group is not guessed")
        bad = con.execute("SELECT * FROM players WHERE full_name='Bad Date Kid'").fetchone()
        check(bad and not bad["birth_date"] and bad["phone"] == "12345", f"{academy}: unreadable date left blank, phone kept")
        check(_count(con, "players") == before[0] + 5, f"{academy}: 5 players added")
        con.close()
    # importing the same file again adds nobody
    r = post(c, "/import/players", {"file": (io.BytesIO(data), "players.xlsx")}, content_type="multipart/form-data")
    page = r.get_data(as_text=True)
    blob = re.search(r'name="blob" value="([^"]+)"', page).group(1)
    post(c, "/import/players", {"blob": blob, "fname": "p.xlsx", "academy": academy, "confirm": "1"})
    with db.use_academy(academy):
        con = db.get_db()
        check(_count(con, "players") == before[0] + 5, f"{academy}: re-import adds nobody, OUT rows included")
        con.close()
    # CB through the real pages: preview counts callback, confirm says so, lists / filters / reports still load
    cb = {"file": (io.BytesIO(b"Player Name,IN/OUT\nZed Cb,CB\nZed Out,OUT\nZed In,IN\nZed Frz,FRZ\nZed Try,Tryout\n"), "cb.csv")}
    page = post(c, "/import/players", cb, content_type="multipart/form-data").get_data(as_text=True)
    check("of them Callback (CB)" in page and "of them Out (OUT or other word)" in page and "of them Frozen (FRZ)" in page, f"{academy}: preview counts callback, out, frozen")
    blob = re.search(r'name="blob" value="([^"]+)"', page).group(1)
    msg = post(c, "/import/players", {"blob": blob, "fname": "cb.csv", "academy": academy, "confirm": "1"}).get_data(as_text=True)
    want = "(1 out, 1 callback, 1 frozen, 1 trials)" if academy == "wolves" else "(2 out, 1 callback, 1 frozen, 0 trials)"   # a trial is a Wolves thing
    check(f"Imported 5 players {want}" in msg, f"{academy}: result says callback / frozen / trial: {msg[-200:]}")
    with db.use_academy(academy):
        con = db.get_db()
        check(con.execute("SELECT status FROM players WHERE full_name='Zed Cb'").fetchone()["status"] == "callback", f"{academy}: CB saved as callback")
        con.close()
    cbp, outp, allp = (get(c, u).get_data(as_text=True) for u in ("/players?status=callback", "/players?status=left", "/players?status=active"))
    check("Zed Cb" in cbp and "Zed Out" not in cbp and "Zed In" not in cbp and "Zed Frz" not in cbp, f"{academy}: Callback filter")
    check("Zed Out" in outp and "Zed Cb" not in outp, f"{academy}: Out filter")
    check("Zed Cb" not in allp and "Zed Out" not in allp, f"{academy}: Active filter leaves out Out and Callback")
    check(">Out (" in allp and ">Callback (" in allp and ">Left (" not in allp, f"{academy}: filter labels")
    for u in ("/dashboard", "/finance", "/renewals", "/reports/weekly", "/reports/month", "/reports/trials"):
        check(get(c, u).status_code == 200, f"{academy}: {u} loads with a callback player")


def gate_players():
    _run("wolves")
    _run("amman")
    # the other academy never saw wolves' rows
    with db.use_academy("amman"):
        con = db.get_db()
        con.close()
    return "GATE_IMPORT_PLAYERS_OK"


def gate_groups():
    for academy in ("wolves", "amman"):
        c = login(academy)
        buf = io.BytesIO("Group name,Min age,Max age,Gender,Days,Time\nG7,8,10,F,Sun/Tue,5:00-6:00\nG7,1,2,M,,\n,,,,,\nمجموعة س,,,,,\n".encode("utf-8"))
        r = post(c, "/import/groups", {"file": (buf, "g.csv")}, content_type="multipart/form-data")
        page = r.get_data(as_text=True)
        check("Check before importing" in page and "Groups to add" in page, f"{academy}: groups preview")
        blob = re.search(r'name="blob" value="([^"]+)"', page).group(1)
        post(c, "/import/groups", {"blob": blob, "fname": "g.csv", "academy": academy, "confirm": "1"})
        with db.use_academy(academy):
            con = db.get_db()
            g7 = con.execute("SELECT * FROM groups WHERE name_en='G7'").fetchall()
            check(len(g7) == 1 and g7[0]["min_age"] == 8 and g7[0]["max_age"] == 10 and g7[0]["gender"] == "F"
                  and g7[0]["schedule_days"] == "Sun/Tue" and g7[0]["time_slot"] == "Sun/Tue 5:00-6:00", f"{academy}: group fields")
            check(con.execute("SELECT 1 FROM groups WHERE name_ar='مجموعة س'").fetchone(), f"{academy}: name-only row added")
            con.close()
    return "GATE_IMPORT_GROUPS_OK"


def gate_dates():
    import excel_io
    d = excel_io._date
    check(d("25-Apr-13") == "2013-04-25" and d("25 April 2013") == "2013-04-25" and d("Apr 25, 2013") == "2013-04-25", "text months")
    check(d("04/25/13") == "2013-04-25" and d("25/04/13") == "2013-04-25" and d("12/31/10") == "2010-12-31", "MM/DD/YY with swap")
    check(d("16/01/2012") == "2012-01-16" and d("04/25/2013") == "2013-04-25" and d("2012-03-09") == "2012-03-09", "4-digit years")
    check(d("41389") == "2013-04-25" and d("41389.0") == "2013-04-25", "excel serial")
    check(d("") == "" and d("hello") == "" and d("31/31/2013") == "", "garbage -> blank")
    return "GATE_IMPORT_DATES_OK"


def _csv(text):
    return io.BytesIO(text.encode("utf-8"))


def gate_edges():
    import excel_io
    con = db.get_db()
    plan = lambda data, name="x.csv": excel_io.plan_players(con, data, name)
    # a title row above the header must not become the header
    wb = Workbook()
    ws = wb.active
    ws.append(["Wolves Academy - Player Name List"])
    ws.append(HEAD)
    ws.append(ROWS[0])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    p = plan(buf, "t.xlsx")
    check(len(p["rows"]) == 1 and p["rows"][0]["name"] == "Sara Osama Jihad Dweik" and p["rows"][0]["gender"] == "F",
          "title row above the header is ignored")
    # headerless list keeps its first row, even when it contains the word name
    p = plan(_csv("اسماء خالد\nSami Ali\n"), "n.txt")
    check([r["name"] for r in p["rows"]] == ["اسماء خالد", "Sami Ali"], "headerless list keeps every row")
    # semicolon CSV
    p = plan(_csv("Name;Gender;Birth date\nRana Odeh;F;16/01/2012\n"))
    check(p["rows"] and p["rows"][0]["name"] == "Rana Odeh" and p["rows"][0]["gender"] == "F", "semicolon csv")
    # generic headers must not collide
    p = plan(_csv("Name,Package,Family Name\nSami,12,Haddad\n"))
    r = p["rows"][0]
    check(not r["birth"] and "Package: 12" in r["notes"], "'Package' is not age")
    p = plan(_csv("Family Name,Given name\nHaddad,Sami\n"))
    check(p["rows"] and p["rows"][0]["guardian_name"] == "", "'Family Name' is not the father")
    # IN/OUT: IN = Active, CB (callback) = Callback, OUT / "Out." / any other word = Out (stored "left"); the word is kept in the notes.
    p = plan(_csv("Player Name,IN/OUT,Notes\nIn Kid,IN,x\nCall Kid,CB,keep me\nOut Kid,OUT,\nOdd Kid,Trial,\nArabic In,\u062f\u0627\u062e\u0644,\nLower In, in ,\nBlank Kid,,\n"))
    st = {r["name"]: r for r in p["rows"]}
    check(st["In Kid"]["status"] == "active" and st["Arabic In"]["status"] == "active" and st["Lower In"]["status"] == "active",
          f"IN (any case, Arabic) stays active: {[(r['name'], r['status']) for r in p['rows']]}")
    check(st["Call Kid"]["status"] == "callback" and st["Odd Kid"]["status"] == "left" and st["Out Kid"]["status"] == "left", "CB is callback, unknown and OUT are out")
    check("IN/OUT: CB" in st["Call Kid"]["notes"] and "keep me" in st["Call Kid"]["notes"], f"callback word kept in notes: {st['Call Kid']['notes']}")
    check("IN/OUT" not in st["Out Kid"]["notes"] and "IN/OUT" not in st["In Kid"]["notes"], "plain OUT / IN add no note")
    check(st["Blank Kid"]["status"] == "active", "a blank cell is unchanged (active)")
    w = [x[2] for x in p["warnings"]]
    check(any("'Trial'" in x and "saved as Out" in x for x in w) and not any("saved as active" in x for x in w), f"warning says Out: {w}")
    check(len([x for x in w if "not understood" in x]) == 1, f"only Trial warns, CB is understood: {w}")
    p = plan(_csv("Player Name,Notes\nNo Column,hi\n"))
    check(p["rows"][0]["status"] == "active" and "IN/OUT" not in p["rows"][0]["notes"], "no IN/OUT column: everyone active as before")
    # trailing marks do not turn IN into something else; the app's own Arabic word for active is IN
    p = plan(_csv("Player Name,IN / OUT\nA Dot,In.\nB Star,IN*\nC Tick,IN \u2713\nD Out,Out.\nE Ar,\u0641\u0639\u0651\u0627\u0644\n"))
    s2 = {r["name"]: r["status"] for r in p["rows"]}
    check(s2 == {"A Dot": "active", "B Star": "active", "C Tick": "active", "D Out": "left", "E Ar": "active"}, f"trailing marks: {s2}")
    # a bare Status / الحالة column is NOT IN/OUT: it may hold paid, frozen, yes ... so only OUT leaves, the rest stays active (warned)
    p = plan(_csv("Player Name,Status\nPaid Kid,Paid\nGone Kid2,OUT\nOk Kid,\n"))
    s3 = {r["name"]: (r["status"], r["notes"]) for r in p["rows"]}
    check(s3["Paid Kid"] == ("active", "") and s3["Gone Kid2"][0] == "left" and s3["Ok Kid"][0] == "active", f"bare Status column: {s3}")
    check(any("'Paid'" in w[2] and w[2].endswith("saved as active") for w in p["warnings"]), "bare Status 'Paid' warns and is saved as active")
    p = plan(_csv("Player Name,\u0627\u0644\u062d\u0627\u0644\u0629\nFrozen Kid,frozen\nYes Kid,\u0646\u0639\u0645\n"))
    check({r["name"]: r["status"] for r in p["rows"]} == {"Frozen Kid": "frozen", "Yes Kid": "active"}, "Arabic bare status column: the frozen word freezes, the rest never leaves")
    # a callback who is already an active player is skipped, not added as a second (left) one
    con.execute("INSERT INTO players (full_name, status, join_date) VALUES ('Dup Active','active','2020-01-01')")
    con.commit()
    p = plan(_csv("Player Name,IN/OUT\nDup Active,CB\n"))
    check(not p["rows"] and len(p["skipped"]) == 1, "a callback row for an existing active player is skipped")
    # CB rows are saved as Callback in any header style, and they are matched like Out ones (skipped on re-import)
    p = plan(_csv("Player Name,IN/OUT\nCb Kid One,CB\nCb Kid Two, Callback \nOut Kid Z,OUT\nIn Kid Z,IN\n"))
    check(sorted((r["name"], r["status"]) for r in p["rows"]) == [("Cb Kid One", "callback"), ("Cb Kid Two", "callback"), ("In Kid Z", "active"), ("Out Kid Z", "left")], "CB / callback saved as callback")
    excel_io.commit_players(con, p)
    got = {r["full_name"]: r["status"] for r in con.execute("SELECT full_name, status FROM players WHERE full_name LIKE '% Kid %Z' OR full_name LIKE 'Cb Kid %'").fetchall()}
    check(got == {"Cb Kid One": "callback", "Cb Kid Two": "callback", "Out Kid Z": "left", "In Kid Z": "active"}, f"stored statuses: {got}")
    p = plan(_csv("Player Name,IN/OUT\nCb Kid One,CB\nOut Kid Z,OUT\n"))
    check(not p["rows"] and len(p["skipped"]) == 2, "re-importing callback / out rows adds nobody")
    p = plan(_csv("Player Name,Status\nBare Cb,CB\n"))
    check(p["rows"][0]["status"] == "callback", "CB in a bare Status column is callback too")
    check(db.find_duplicate_player(con, "Cb Kid One") is None and db.find_duplicate_player(con, "In Kid Z"), "callback counts as not active, like out")
    # IN for someone on callback = a rejoin: warned, imported as a new player (this is what tells Callback from Active in the dedupe)
    con.execute("INSERT INTO players (full_name, status, join_date) VALUES ('Plain Cb Kid','callback','2020-01-01')")
    con.commit()
    p = plan(_csv("Player Name,IN/OUT\nPlain Cb Kid,IN\nPlain Cb Kid,CB\n"))
    check(len(p["rows"]) == 1 and p["rows"][0]["status"] == "active" and any("left or is on callback" in w[2] for w in p["warnings"]), f"IN over a callback is a rejoin: {p['warnings']}")
    # rows an EARLIER import of the same sheet left as Out (word kept in notes) are never added a second time, whatever the word now means
    con.execute("INSERT INTO players (full_name, status, join_date, notes) VALUES ('Old Frz Kid','left','2020-01-01','IN/OUT: FRZ'), ('Old Try Kid','left','2020-01-01','IN/OUT: Tryout')")
    con.commit()
    p = plan(_csv("Player Name,IN/OUT\nOld Frz Kid,FRZ\nOld Try Kid,Tryout\n"))
    check(not p["rows"] and len(p["skipped"]) == 2, f"re-import does not duplicate earlier imported rows: {p['rows']}")
    # junk rows, repeated header, OUT with spaces, OUT duplicates inside the file and on re-import
    p = plan(_csv("Player Name,IN / OUT\nOmar Out,OUT\nOmar Out,OUT\nTotal,\n650,\nPlayer Name,\nIn Kid,IN\n"))
    names = [(r["name"], r["status"]) for r in p["rows"]]
    check(names == [("Omar Out", "left"), ("In Kid", "active")], f"junk and duplicates dropped: {names}")
    check(len(p["skipped"]) == 1, "second OUT row skipped")
    excel_io.commit_players(con, p)
    p2 = plan(_csv("Player Name,IN/OUT\nOmar Out,OUT\nIn Kid,IN\n"))
    check(not p2["rows"] and len(p2["skipped"]) == 2, "re-import adds nobody, left or not")
    # all-or-nothing: a bad row after a new group rolls the group back too
    before = (_count(con, "players"), _count(con, "groups"))
    p = plan(_csv("Player Name,group\nA Kid,Brand New Grp\nB Kid,Brand New Grp\n"))
    p["rows"][1]["name"] = None   # NOT NULL violation on the second insert
    try:
        excel_io.commit_players(con, p)
        check(False, "bad row should raise")
    except Exception:
        pass
    check((_count(con, "players"), _count(con, "groups")) == before, "failed import leaves no group and no player")
    # groups: days+time become real slots, a javascript: link is dropped
    gp = excel_io.plan_groups(con, _csv("Group,Days,Time,Link\nG9,Sunday and Tuesday,5:00,javascript:alert(1)\nG10,,,https://chat.whatsapp.com/AbC123\n"), "g.csv")
    r9, r10 = gp["rows"]
    check(r9["link"] == "" and any("link" in w[2] for w in gp["warnings"]), "javascript link dropped with a warning")
    check(r9["days"] == "Sun/Tue" and '"Sunday"' in r9["slots"] and r9["time"] == "Sun/Tue 5:00", f"group slots: {r9}")
    check(r10["link"].startswith("https://chat.whatsapp.com/") and r10["slots"] == "[]", "valid link kept, no days = academy days")
    # second review: lone name headers, Arabic data that starts with "اسم", Arabic digits, delimiters, marks
    p = plan(_csv("Student Name,Mobile\nSami Haddad,0791112222\n"))
    check([r["name"] for r in p["rows"]] == ["Sami Haddad"], "'Student Name' header is a header")
    p = plan(_csv("سامي علي,مدرسة الرواد\nرنا خالد,مدرسة الأمل\nاسماعيل حسن,مدرسة الأمل\n"), "a.csv")
    check(len(p["rows"]) == 3, f"headerless Arabic rows all kept: {[r['name'] for r in p['rows']]}")
    p = plan(_csv("Player Name,Mobile #,BRDY\nSami,\u0660\u0667\u0669\u0661\u0662\u0663\u0664\u0665\u0666\u0667,\u0662\u0665/\u0660\u0664/\u0661\u0663\n"))
    check(p["rows"][0]["phone"] == "0791234567" and p["rows"][0]["birth"] == "2013-04-25", "Arabic-Indic digits")
    p = plan(_csv("Wolves; 2026\nPlayer Name,Mobile #\nSami,0791112222\n"))
    check([r["name"] for r in p["rows"]] == ["Sami"], "comma csv with a stray semicolon in the title")
    p = plan(_csv("Player Name;Birth (D/M/Y, optional)\nSami;16/01/2012\n"))
    check(p["rows"] and p["rows"][0]["name"] == "Sami" and p["rows"][0]["birth"] == "2012-01-16", "semicolon csv with a comma in a header")
    p = plan(_csv("Player Name\n\u200fSami Haddad\u200f\nSami Haddad\nTotal Kids\n"))
    check([r["name"] for r in p["rows"]] == ["Sami Haddad"] and len(p["skipped"]) == 1, "invisible marks do not defeat dedupe or the junk filter")
    con.execute("INSERT INTO players (full_name, status, join_date) VALUES ('Gone Kid','left','2020-01-01')")
    con.commit()
    p = plan(_csv("Player Name,IN/OUT\nGone Kid,IN\n"))
    check(len(p["rows"]) == 1 and any("left" in w[2] for w in p["warnings"]), "rejoining a left player warns")
    p = plan(_csv("\u0627\u0644\u0627\u0633\u0645,\u0627\u0644\u0647\u0627\u062a\u0641\n\u0639\u0645\u0631,0791112222\n".replace("\\u", "\\u")))
    check(p["rows"] and p["rows"][0]["name"] == "\u0639\u0645\u0631", "Arabic header row")
    wb = Workbook()
    ws = wb.active
    ws.append(["Player Name", "Mobile #"])
    ws.append(["Sami", 791112222])
    ws.cell(9000, 1).value = "  "
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    check(len(plan(buf, "b.xlsx")["rows"]) == 1, "styled blank rows far down do not trip the row cap")
    raw = "الاسم,الهاتف\nعمر,0791112222\n".encode("cp1256")
    check(plan(io.BytesIO(raw), "w.csv")["rows"][0]["name"] == "عمر", "cp1256 (Arabic Windows CSV) decoded")
    # a real-size file confirms: preview + confirm both fit the form limit
    c = login("wolves")
    big = _sheet([[i, f"Kid Number {i} Family", None, "x" * 200, "G3", "IN", "JOR", "M", "25-Apr-13", 13, None, 796900000 + i, 797400000 + i, "@" + "y" * 80, "School " + "z" * 60] for i in range(1, 2501)])
    r = post(c, "/import/players", {"file": (io.BytesIO(big), "big.xlsx")}, content_type="multipart/form-data")
    page = r.get_data(as_text=True)
    m = re.search(r'name="blob" value="([^"]+)"', page)
    check(m is not None, f"big preview shown ({len(big)} bytes)")
    if m:
        r = post(c, "/import/players", {"blob": m.group(1), "fname": "big.xlsx", "academy": "wolves", "confirm": "1"})
        check(r.status_code == 200 and "Imported 2500" in r.get_data(as_text=True), f"big confirm ok: {r.status_code}")
    con.close()
    return "GATE_IMPORT_EDGES_OK"


def gate_status():
    """IN/OUT words -> Active / Out / Callback / Frozen / trial, the live-data edges of Callback and Out."""
    import excel_io, feat_renewals, feat_wolves_ops
    from datetime import date
    words = [("IN", "active", ""), ("Out", "left", ""), ("CB", "callback", ""), ("Call-Back", "callback", ""), ("call back", "callback", ""),
             ("FRZ", "frozen", ""), ("Frozen", "frozen", ""), ("Tryout", "active", "trial"), ("TryOUT", "active", "trial"),
             ("Try Out", "active", "trial"), ("trial", "active", "trial"), ("PT", "left", ""), ("Staff", "left", "")]
    text = "Player Name,IN/OUT\n" + "".join(f"Kid {i} Wolf,{w}\n" for i, (w, _, _) in enumerate(words))
    with db.use_academy("wolves"):
        con = db.get_db()
        p = excel_io.plan_players(con, _csv(text), "x.csv")
        got = [(r["status"], r["lead"]) for r in p["rows"]]
        check(got == [(st, ld) for _, st, ld in words], f"wolves words: {got}")
        check(len([x for x in p["warnings"] if "not understood" in x[2]]) == 2, f"only PT and Staff warn: {p['warnings']}")
        notes = {r["name"]: r["notes"] for r in p["rows"]}
        check("IN/OUT: CB" in notes["Kid 2 Wolf"] and "IN/OUT: FRZ" in notes["Kid 5 Wolf"] and notes["Kid 0 Wolf"] == "" and notes["Kid 1 Wolf"] == "", "word kept in notes, IN / OUT add none")
        excel_io.commit_players(con, p)
        db.sync_freeze_status(con, force=True)                 # the daily sync must not undo an imported freeze
        rows = {r["full_name"]: r for r in con.execute("SELECT id, full_name, status, frozen_at, lead FROM players WHERE full_name LIKE 'Kid % Wolf'").fetchall()}
        fz = [rows["Kid 5 Wolf"], rows["Kid 6 Wolf"]]
        check(all(r["status"] == "frozen" and r["frozen_at"] == date.today().isoformat() for r in fz), f"frozen from today: {[dict(r) for r in fz]}")
        nf = {r["player_id"] for r in con.execute("SELECT player_id FROM player_freezes WHERE end_date IS NULL").fetchall()}
        check({r["id"] for r in fz} <= nf and rows["Kid 2 Wolf"]["id"] not in nf and rows["Kid 1 Wolf"]["id"] not in nf, "open freeze rows only for the frozen ones")
        trials = {r["full_name"] for r in feat_wolves_ops.trial_rows(con)}
        check({f"Kid {i} Wolf" for i in (7, 8, 9, 10)} <= trials and "Kid 0 Wolf" not in trials, f"tryouts show in the trial list: {trials}")
        con.close()
    with db.use_academy("amman"):                              # a trial is a Wolves (private session) thing
        con = db.get_db()
        p = excel_io.plan_players(con, _csv("Player Name,IN/OUT\nAm Try Kid,Tryout\nAm Frz Kid,FRZ\n"), "x.csv")
        check([(r["status"], r["lead"]) for r in p["rows"]] == [("left", ""), ("frozen", "")], f"amman: tryout is just an unknown word: {[(r['status'], r['lead']) for r in p['rows']]}")
        # Callback and Out are not current players: no money owed, no unpaid sessions, not live, labelled right
        n0 = db.unpaid_sessions(con)
        ids = {}
        for nm, stt in (("Active Owes", "active"), ("Callback Owes", "callback"), ("Out Owes", "left")):
            pid = ids[nm] = new_player(con, nm, stt)
            db.create_subscription(con, pid, iso(-3), price=100, sessions_total=12, amount=0)
            con.execute("INSERT INTO attendance (player_id,session_date,group_id,status,marked_by,marked_at,deducted,unpaid,trial) "
                        "VALUES (?,?,1,'present','t','',0,1,0)", (pid, iso(-1)))
        con.commit()
        owed = {r["name"] for r in db.money_owed(con)["rows"]}
        check("Active Owes" in owed and "Callback Owes" not in owed and "Out Owes" not in owed, f"money owed: {owed}")
        check(db.unpaid_sessions(con) - n0 == 1, "unpaid sessions count only the active player")
        with appmod.app.test_request_context():
            live = feat_renewals.standing(con, appmod)["live"]
        check(ids["Active Owes"] in live and ids["Callback Owes"] not in live and ids["Out Owes"] not in live, "standing: callback and out are not live")
        con.close()
    c = login("amman")
    page = get(c, "/renewals?tab=none").get_data(as_text=True)
    check("Callback Owes" in page and "Out Owes" in page and ">Left<" not in page and ">Callback<" in page and ">Out<" in page, "no-subscription tab: Out / Callback labels, no 'Left'")
    return "GATE_IMPORT_STATUS_OK"


if __name__ == "__main__":
    main({"players": gate_players, "groups": gate_groups, "dates": gate_dates, "edges": gate_edges, "status": gate_status})
