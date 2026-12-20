# -*- coding: utf-8 -*-
"""Wolves club / team: one merge map, a dropdown (with add-new) on the player form, the sheet import fills it."""
import io
import os

from harness import *


def _csv(text):
    return io.BytesIO(text.encode("utf-8"))


def gate_teams():
    import excel_io
    import team_names
    c = team_names.canon
    check(c("Orthodxi") == c(" ortho ") == c("Orthodox club") == "Orthodox Club", "Orthodox spellings merge")
    check(c("Fuhais") == c("FUH") == c("fuhis") == "Fuheis" and c("Ahkli") == c("Ahli") == "Al Ahli", "Fuheis / Al Ahli merge")
    check(c("AU") == c("United") == "Amman United" and c("NES") == c("new english") == "New English", "United / New English merge")
    check(c("Tiger") == "Tiger" and c("Jordan  Stars") == "Jordan Stars", "unlisted: its own team, as written")
    check(c("no club") == "" and c("NO CLUB") == "" and c("") == "" and c(None) == "" and c("N/A") == "" and c("No  Club") == "", "no club = no team")
    check(c("Al\u00a0Ahli") == "Al Ahli" and c("Ortho\u200f") == "Orthodox Club" and c(" fuh\t") == "Fuheis", "nbsp / invisible marks / tabs are blanks")
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "team_backfill.sql"), encoding="utf-8") as fh:
        check(fh.read() == team_names.backfill_sql(), "tools/team_backfill.sql is generated from the merge map (run team_names.backfill_sql())")

    am = login("amman")
    check('name="team_id"' not in get(am, "/players/new").get_data(as_text=True), "amman form has no team field")
    wo = login("wolves")
    page = get(wo, "/players/new").get_data(as_text=True)
    check('name="team_id"' in page and 'name="team_new"' in page and page.count("<label") == page.count("</label>"), "wolves form has the team dropdown + add-new")
    base = {"first_name": "Tia", "middle_name": "Sami", "last_name": "Team", "gender": "F", "status": "active", "group_id": "", "source": "friend", "lead_trial": ""}
    r = post(wo, "/players/new", {**base, "team_new": " tiger "})
    check(r.status_code == 302, f"new player with a new team saves ({r.status_code})")
    r = post(wo, "/players/new", {**base, "first_name": "Tom", "team_new": "TIGER"})
    r = post(wo, "/players/new", {**base, "first_name": "Tam", "team_new": "Ortho"})
    with db.use_academy("wolves"):
        con = db.get_db()
        teams = {t["name"].lower(): t["id"] for t in con.execute("SELECT id, name FROM teams").fetchall()}
        check(sorted(teams) == ["orthodox club", "tiger"], f"one Tiger however typed, Ortho merged: {sorted(teams)}")
        got = {r["first_name"]: r["team_id"] for r in con.execute("SELECT first_name, team_id FROM players WHERE last_name='Team'").fetchall()}
        check(got == {"Tia": teams["tiger"], "Tom": teams["tiger"], "Tam": teams["orthodox club"]}, f"teams saved: {got}")
        tia = con.execute("SELECT id FROM players WHERE first_name='Tia' AND last_name='Team'").fetchone()["id"]
        con.close()
    page = get(wo, f"/players/{tia}/edit").get_data(as_text=True)
    check(f'<option value="{teams["tiger"]}" selected' in page and f'<option value="{teams["orthodox club"]}"' in page, "edit form lists the teams, Tiger selected")
    check("tiger" in get(wo, f"/players/{tia}").get_data(as_text=True), "player card shows the team")
    edit = {k: v for k, v in base.items() if k != "lead_trial"}
    post(wo, f"/players/{tia}/edit", {**edit, "team_id": str(teams["orthodox club"])})
    with db.use_academy("wolves"):
        con = db.get_db()
        check(con.execute("SELECT team_id FROM players WHERE id=?", (tia,)).fetchone()["team_id"] == teams["orthodox club"], "dropdown choice saved")
        con.close()
    post(wo, f"/players/{tia}/edit", {**edit, "team_id": str(teams["tiger"]), "team_new": "Fuhais"})      # typed new team beats the dropdown
    post(wo, f"/players/{tia}/edit", {**edit, "team_id": str(teams["tiger"]), "team_new": "   "})        # blank typed box: the dropdown stands
    with db.use_academy("wolves"):
        con = db.get_db()
        got = con.execute("SELECT t.name FROM players p JOIN teams t ON t.id=p.team_id WHERE p.id=?", (tia,)).fetchone()["name"]
        check(got == "tiger", f"blank team_new does not clear the dropdown: {got}")
        post(wo, f"/players/{tia}/edit", {**edit, "team_id": str(teams["tiger"]), "team_new": "Fuhais"})
        got = con.execute("SELECT t.name FROM players p JOIN teams t ON t.id=p.team_id WHERE p.id=?", (tia,)).fetchone()["name"]
        check(got == "Fuheis", f"team_new beats team_id and is merged: {got}")
        con.close()
    r = post(wo, "/players/new", {**base, "first_name": "Err", "middle_name": "", "team_id": str(teams["tiger"])})   # refused: middle name missing
    check(r.status_code == 200 and f'<option value="{teams["tiger"]}" selected' in r.get_data(as_text=True), "team choice survives a refused save")
    post(wo, f"/players/{tia}/edit", {**edit, "team_id": "²"})                                      # weird digit: ignored, no crash
    post(wo, f"/players/{tia}/edit", {**edit, "first_name": "Tia", "team_id": "999999"})      # an unknown id is ignored, not saved
    with db.use_academy("wolves"):
        con = db.get_db()
        check(con.execute("SELECT team_id FROM players WHERE id=?", (tia,)).fetchone()["team_id"] is None, "unknown / blank team = no team")
        con.close()

    # the sheet import: Team column through the merge map, the note stays, Amman ignores it
    text = "Player Name,Team\nImp Al Orth,Orthodxi\nImp Bo Fuh,FUH\nImp Cy None,no club\nImp Di Tiger,tiger\nImp Ed Blank,\nImp Fa New,Brand New FC\nImp Gi Short\n"
    with db.use_academy("wolves"):
        con = db.get_db()
        p = excel_io.plan_players(con, _csv(text), "t.csv")
        check([r["team"] for r in p["rows"]] == ["Orthodox Club", "Fuheis", "", "tiger", "", "Brand New FC", ""], f"plan teams: {[r['team'] for r in p['rows']]}")
        excel_io.commit_players(con, p)
        got = {r["full_name"]: (r["name"], r["notes"]) for r in con.execute(
            "SELECT p.full_name, t.name, p.notes FROM players p LEFT JOIN teams t ON t.id=p.team_id WHERE p.full_name LIKE 'Imp %'").fetchall()}
        check(got["Imp Al Orth"][0] == "Orthodox Club" and got["Imp Bo Fuh"][0] == "Fuheis" and got["Imp Di Tiger"][0] == "tiger"
              and got["Imp Fa New"][0] == "Brand New FC" and got["Imp Cy None"][0] is None and got["Imp Ed Blank"][0] is None, f"import teams: {got}")
        check("Team: Orthodxi" in got["Imp Al Orth"][1], "the Team note is kept")
        check(con.execute("SELECT COUNT(*) c FROM teams WHERE LOWER(name)='tiger'").fetchone()["c"] == 1, "no second Tiger")
        con.close()
    with db.use_academy("amman"):
        con = db.get_db()
        p = excel_io.plan_players(con, _csv("Player Name,Team\nAm Team Kid,Tiger\n"), "t.csv")
        check(p["rows"][0]["team"] == "" and "Team: Tiger" in p["rows"][0]["notes"], "amman: no team field, the note stays as before")
        con.close()
    return "GATE_TEAMS_OK"


if __name__ == "__main__":
    main({"teams": gate_teams})
