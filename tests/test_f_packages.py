# -*- coding: utf-8 -*-
"""Named packages: CRUD per academy, sold through renew / new player, one-time bundles copy, deactivate when used."""
import json

from harness import *
import feat_packages  # noqa: E402


def _pk(c, **kw):
    d = {"name_en": "Gold", "name_ar": "ذهبي", "sessions": "12", "price": "40", "sort": "1", **kw}
    return post(c, "/packages/save", d)


def gate_crud():
    am, wo = login("amman"), login("wolves")
    check(get(appmod.app.test_client(), "/packages").status_code == 302, "packages needs a login")
    check(get(am, "/packages").status_code == 200, "admin sees /packages")
    # fresh DB: nothing in packages, the forms fall back to the legacy bundles
    with db.use_academy("amman"):
        con = db.get_db(); check(con.execute("SELECT COUNT(*) c FROM packages").fetchone()["c"] == 0, "starts empty"); con.close()
    # invalid input is refused
    for bad in ({"sessions": "0"}, {"sessions": "x"}, {"price": "-1"}, {"price": "nan"}, {"name_en": "", "name_ar": ""}):
        r = _pk(am, **bad)
        check("err=1" in (r.headers.get("Location") or ""), f"rejected {bad}")
    check(_pk(am).status_code == 302 and _pk(am, name_en="Silver", name_ar="", sessions="8", price="30", sort="2").status_code == 302, "created")
    with db.use_academy("amman"):
        con = db.get_db(); rows = con.execute("SELECT * FROM packages ORDER BY sort").fetchall(); con.close()
    check([r["name_en"] for r in rows] == ["Gold", "Silver"], "two packages")
    check(rows[1]["name_ar"] == "Silver", "missing Arabic name copied from English")
    # own set per academy
    with db.use_academy("wolves"):
        con = db.get_db(); check(con.execute("SELECT COUNT(*) c FROM packages").fetchone()["c"] == 0, "wolves has none"); con.close()
    check("Gold" not in get(wo, "/packages").get_data(as_text=True), "wolves page does not list amman packages")
    check("Gold" in get(am, "/packages").get_data(as_text=True), "amman page lists them")
    # the renew sheet chips show the packages (not the legacy bundles) and carry the id
    body = get(am, "/attendance").get_data(as_text=True)
    check('data-pid="%d"' % rows[0]["id"] in body and "Gold" in body, "attendance renew sheet lists packages")
    # edit, deactivate, delete (unused), isolation of ids
    gid = rows[0]["id"]
    post(am, "/packages/save", {"id": gid, "name_en": "Gold+", "name_ar": "ذهبي", "sessions": "16", "price": "50", "sort": "1"})
    post(am, f"/packages/{gid}/toggle")
    with db.use_academy("amman"):
        con = db.get_db(); r = con.execute("SELECT * FROM packages WHERE id=?", (gid,)).fetchone(); con.close()
    check(r["name_en"] == "Gold+" and r["sessions"] == 16 and r["active"] == 0, "edited and deactivated")
    check("Gold+" not in get(am, "/attendance").get_data(as_text=True), "inactive package not offered")
    post(am, f"/packages/{gid}/toggle")
    post(wo, f"/packages/{gid}/delete")        # wolves admin cannot touch the amman row (same id space is separate)
    with db.use_academy("amman"):
        con = db.get_db(); check(con.execute("SELECT 1 FROM packages WHERE id=?", (gid,)).fetchone(), "other academy delete is a no-op"); con.close()
    post(am, f"/packages/{rows[1]['id']}/delete")
    with db.use_academy("amman"):
        con = db.get_db(); check(not con.execute("SELECT 1 FROM packages WHERE id=?", (rows[1]["id"],)).fetchone(), "unused package deleted"); con.close()
    return "GATE_PACKAGES_CRUD_OK"


def gate_sell():
    am = login("amman")
    _pk(am, name_en="Gold", sessions="12", price="40")
    with db.use_academy("amman"):
        con = db.get_db(); pk = con.execute("SELECT id FROM packages").fetchone()["id"]
        pid = new_player(con, "Pkg Kid"); con.close()
    r = post(am, f"/api/players/{pid}/renew", json={"price": 40, "amount": 40, "sessions_total": 12, "start_date": iso(0),
                                                       "package_id": pk})
    check(r.status_code == 200, "renew with package")
    with db.use_academy("amman"):
        con = db.get_db(); s = con.execute("SELECT * FROM subscriptions WHERE player_id=?", (pid,)).fetchone(); con.close()
    check(s["package_id"] == pk and s["package_name"] == "Gold" and s["price"] == 40 and s["sessions_total"] == 12, "subscription keeps package")
    # unknown / foreign / garbage ids are ignored, the sale still works
    for bad in (99999, "abc", None, ""):
        r = post(am, f"/api/players/{pid}/renew", json={"price": 10, "amount": 10, "sessions_total": 4, "start_date": iso(40),
                                                           "package_id": bad})
        check(r.status_code == 200, f"renew with bad package {bad!r}")
    with db.use_academy("amman"):
        con = db.get_db(); n = con.execute("SELECT COUNT(*) c FROM subscriptions WHERE package_id IS NULL").fetchone()["c"]; con.close()
    check(n == 4, "bad package ids stored as none: %s" % n)
    # new player form
    r = post(am, "/players/new", {"first_name": "New", "middle_name": "A", "last_name": "Kid", "gender": "M", "create_sub": "1", "sub_price": "40",
                                  "sub_paid": "40", "sub_sessions": "12", "sub_start": iso(0), "sub_package": str(pk)})
    check(r.status_code == 302, "new player form saved")
    with db.use_academy("amman"):
        con = db.get_db()
        s = con.execute("SELECT s.* FROM subscriptions s JOIN players p ON p.id=s.player_id WHERE p.full_name LIKE 'New%'").fetchone()
        con.close()
    check(s and s["package_id"] == pk, "new player sold with package")
    # a package that was sold is only deactivated on delete
    post(am, f"/packages/{pk}/delete")
    with db.use_academy("amman"):
        con = db.get_db(); r = con.execute("SELECT active FROM packages WHERE id=?", (pk,)).fetchone(); con.close()
    check(r and r["active"] == 0, "sold package deactivated, not deleted")
    # the receipt of a sale names the package, even after it was deactivated
    with db.use_academy("amman"):
        con = db.get_db(); pay = con.execute("SELECT id FROM payments WHERE subscription_id=?", (s["id"],)).fetchone(); con.close()
    check("Gold" in get(am, f"/receipt/{pay['id']}").get_data(as_text=True), "receipt shows the package name")
    return "GATE_PACKAGES_SELL_OK"


def gate_copy():
    """settings.bundles -> packages once, idempotent, and the legacy fallback while it has not happened."""
    with db.use_academy("amman"):
        con = db.get_db()
        st = db.get_settings()
        check(len(st["bundles"]) >= 1, "amman has default bundles")
        con.execute("DELETE FROM packages")
        data = json.loads(con.execute("SELECT data FROM settings WHERE id=1").fetchone()["data"])
        data.pop("packages_copied", None)
        con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data),)); con.commit()
        n1 = feat_packages.copy_bundles(con); con.commit()
        n2 = feat_packages.copy_bundles(con); con.commit()
        rows = con.execute("SELECT * FROM packages ORDER BY sort").fetchall()
        check(n1 == len(st["bundles"]) and n2 == 0, f"copied once ({n1}, {n2})")
        check([(r["sessions"], r["price"]) for r in rows] == [(int(b["sessions"]), float(b["price"])) for b in st["bundles"]], "copy keeps sessions and price")
        # an emptied table is not refilled
        con.execute("DELETE FROM packages"); con.commit()
        check(feat_packages.copy_bundles(con) == 0, "flag stops a second copy")
        con.close()
    # wolves starts with no bundles: nothing to copy, and the migration does not fail on an existing database
    with db.use_academy("wolves"):
        con = db.get_db(); feat_packages.migrate(con); feat_packages.migrate(con); con.commit()
        check(con.execute("SELECT COUNT(*) c FROM packages").fetchone()["c"] == 0, "wolves has no packages")
        con.close()
    return "GATE_PACKAGES_COPY_OK"


if __name__ == "__main__":
    main({"crud": gate_crud, "sell": gate_sell, "copy": gate_copy})
