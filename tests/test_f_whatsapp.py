# -*- coding: utf-8 -*-
"""WhatsApp (Wolves only): cost, confirm token, dedupe/skips, failure isolation, webhook, dry-run, isolation."""
import hashlib
import hmac
import json
import re
from datetime import date, timedelta
from harness import *
import feat_whatsapp as wa

wa.SEND_DELAY = 0
for k in ("WA_ACCESS_TOKEN", "WA_PHONE_NUMBER_ID", "META_APP_SECRET", "WA_VERIFY_TOKEN"):
    os.environ.pop(k, None)


def setup_wolves():
    """group 1 with: ok, sibling pair sharing a number, no number, opt-out, invalid number."""
    with db.use_academy("wolves"):
        con = db.get_db()
        con.execute("INSERT INTO groups (name_ar,name_en,slots) VALUES (?,?,?)",
                    ("مجموعة", "Sat Group", json.dumps([{"day": "Saturday", "time": "5:00-6:00"}])))
        gid = con.execute("SELECT MAX(id) m FROM groups").fetchone()["m"]
        con.commit()
        new_player(con, "Ali", gid=gid, guardian_phone="0791111111")
        new_player(con, "Sara", gid=gid, guardian_phone="+962 79 111 1111")      # same number as Ali
        new_player(con, "Omar", gid=gid, guardian_phone="0782222222")
        new_player(con, "NoNum", gid=gid, guardian_phone="12345")
        new_player(con, "OptOut", gid=gid, guardian_phone="0773333333", wa_opt_out=1)
        new_player(con, "Left", gid=gid, status="left", guardian_phone="0794444444")
        st = db.get_settings()
        st["wa_templates"] = [{"name": "session_reminder", "language": "ar", "category": "utility",
                               "params": ["player_name", "session_time"]},
                              {"name": "promo", "language": "en", "category": "marketing", "params": ["player_name"]}]
        db.save_settings(st)
    return gid


def preview(c, gid, tpl="session_reminder"):
    r = post(c, "/whatsapp/preview", {"group_id": gid, "template": tpl})
    return r, re.findall(r'name="confirm" value="([^"]+)"', r.get_data(as_text=True))


def gate_academy():
    setup_wolves()
    a = login("amman")
    for url in ("/whatsapp", "/whatsapp/history", "/whatsapp/history/1"):
        check(get(a, url).status_code == 404, f"amman admin blocked {url}")
    check(post(a, "/whatsapp/preview", {"group_id": 1, "template": "x"}).status_code == 404, "amman preview 404")
    check(post(a, "/whatsapp/send", {"group_id": 1}).status_code == 404, "amman send 404")
    check(post(a, "/whatsapp/templates", {"name": "x"}).status_code == 404, "amman templates 404")
    w = login("wolves")
    r = get(w, "/whatsapp")
    check(r.status_code == 200 and "session_reminder" in r.get_data(as_text=True), "wolves admin sees page")
    check(get(login("amman"), "/dashboard").status_code == 200, "amman dashboard still fine")
    return "GATE_ACADEMY_OK"


def gate_cost():
    check(wa.cost("utility", 10)["total"] == 0.091 and wa.cost("marketing", 10)["total"] == 0.392, "cost math")
    check(wa.to_e164("0791234567") == "962791234567" and wa.to_e164("00962791234567") == "962791234567"
          and wa.to_e164("791234567") == "962791234567" and wa.to_e164("0711234567") is None
          and wa.to_e164("065123456") is None, "e164")
    check(wa.clean_param("a\nb\t c      d") == "a b c d" and wa.clean_param("") == "-" and len(wa.clean_param("x" * 500)) == 60, "param clean")
    gid = setup_wolves()
    r, tok = preview(login("wolves"), gid)
    html = r.get_data(as_text=True)
    check(r.status_code == 200 and tok, "preview has confirm token")
    check("$0.0091" in html and "$0.0182" in html, "utility rate and total for 2 recipients")
    r2, _ = preview(login("wolves"), gid, "promo")
    check("$0.0392" in r2.get_data(as_text=True) and "$0.0784" in r2.get_data(as_text=True), "marketing totals")
    return "GATE_COST_OK"


def gate_confirm():
    gid = setup_wolves()
    c = login("wolves")
    for form in ({"group_id": gid, "template": "session_reminder"},
                 {"group_id": gid, "template": "session_reminder", "confirm": "garbage"}):
        check(post(c, "/whatsapp/send", form).status_code == 400, "send without valid token refused")
    _, tok = preview(c, gid)
    check(post(c, "/whatsapp/send", {"group_id": gid, "template": "promo", "confirm": tok[0]}).status_code == 400, "token bound to template")
    # recipient list changes after the preview
    with db.use_academy("wolves"):
        con = db.get_db(); new_player(con, "Late", gid=gid, guardian_phone="0795555555"); con.close()
    check(post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]}).status_code == 400,
          "token bound to recipient list")
    _, tok = preview(c, gid)
    r = post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]})
    check(r.status_code == 302, "valid confirm sends")
    check(post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]}).status_code == 409, "token single use")
    return "GATE_CONFIRM_OK"


def gate_rules():
    gid = setup_wolves()
    c = login("wolves")
    _, tok = preview(c, gid)
    r = post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]})
    check(r.status_code == 302, "send ok")
    with db.use_academy("wolves"):
        con = db.get_db()
        s = con.execute("SELECT * FROM wa_sends").fetchone()
        items = {i["player_name"]: i for i in con.execute("SELECT * FROM wa_send_items").fetchall()}
        con.close()
    check(s["recipients"] == 2 and s["sent"] == 2 and s["provider"] == "dry-run", "dry-run default, 2 numbers")
    check(items["Ali / Sara"]["status"] == "sent" and items["Ali / Sara"]["provider_msg_id"].startswith("dry_") and items["Ali / Sara"]["phone"] == "962791111111", "Ali sent once")
    check(items["Sara"]["status"] == "skipped" and items["Sara"]["reason"] == "shared_number", "sibling deduped")
    check(items["NoNum"]["reason"] == "no_valid_number" and items["OptOut"]["reason"] == "opt_out", "skip reasons")
    check("Left" not in items, "inactive player ignored")
    check(abs(s["est_cost"] - 0.0182) < 1e-9, "estimated cost of sent")
    h = get(c, f"/whatsapp/history/{s['id']}").get_data(as_text=True)
    check("Ali" in h and get(c, "/whatsapp/history").status_code == 200, "history pages")
    # deterministic dry-run id
    p = wa.DryRunProvider()
    check(p.send_template("962791111111", "t", "ar", ["a"]) == p.send_template("962791111111", "t", "ar", ["a"]), "deterministic id")
    # opt-out toggle
    with db.use_academy("wolves"):
        con = db.get_db(); pid = con.execute("SELECT id FROM players WHERE full_name='Omar'").fetchone()["id"]; con.close()
    post(c, "/whatsapp/optout", {"player_id": pid, "out": "1"})
    _, recs = None, None
    with db.use_academy("wolves"):
        con = db.get_db(); send, sk = wa.recipients(con, gid); con.close()
    check(len(send) == 1 and any(x["name"] == "Omar" and x["reason"] == "opt_out" for x in sk), "opt-out honoured")
    return "GATE_RULES_OK"


class Flaky(wa.WhatsAppProvider):
    name = "flaky"
    calls = []

    def send_template(self, to, template, language, params):
        Flaky.calls.append(to)
        if to.endswith("1111111"):
            raise RuntimeError("boom")
        return True, "wamid." + to, ""


def gate_failure():
    gid = setup_wolves()
    wa.get_provider = lambda: Flaky()
    c = login("wolves")
    _, tok = preview(c, gid)
    post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]})
    with db.use_academy("wolves"):
        con = db.get_db()
        s = con.execute("SELECT * FROM wa_sends").fetchone()
        st = {i["player_name"]: i["status"] for i in con.execute("SELECT * FROM wa_send_items").fetchall()}
        con.close()
    check(len(Flaky.calls) == 2 and st["Ali / Sara"] == "failed" and st["Omar"] == "sent", "failure isolated: " + str(st))
    check(s["sent"] == 1 and s["failed"] == 1 and s["status"] == "done" and abs(s["est_cost"] - 0.0091) < 1e-9, "totals")
    # payload shape of the real provider
    seen = {}
    wa._http = lambda m, u, t=None, b=None: (seen.update(m=m, u=u, t=t, b=b) or (200, {"messages": [{"id": "wamid.X"}]}))
    ok, mid, _ = wa.CloudApiProvider("555", "TOK", "v21.0").send_template("962791234567", "tpl", "ar", ["Ali", "5:00"])
    check(ok and mid == "wamid.X" and seen["u"].endswith("/v21.0/555/messages") and seen["t"] == "TOK", "cloud url/token")
    b = seen["b"]
    check(b["type"] == "template" and b["template"]["name"] == "tpl" and b["template"]["language"]["code"] == "ar"
          and b["template"]["components"][0]["parameters"][1] == {"type": "text", "text": "5:00"}, "cloud payload")
    return "GATE_FAILURE_OK"


def gate_webhook():
    gid = setup_wolves()
    c = login("wolves")
    _, tok = preview(c, gid)
    post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]})
    with db.use_academy("wolves"):
        con = db.get_db(); mid = con.execute("SELECT provider_msg_id m FROM wa_send_items WHERE player_name='Ali / Sara'").fetchone()["m"]; con.close()
    anon = appmod.app.test_client()
    os.environ["WA_VERIFY_TOKEN"] = "vt"; os.environ["META_APP_SECRET"] = "sek"
    check(get(anon, "/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=vt&hub.challenge=99").get_data(as_text=True) == "99", "challenge ok")
    check(get(anon, "/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=bad&hub.challenge=99").status_code == 403, "challenge bad token")

    def hook(status, secret="sek", errors=None):
        st = {"id": mid, "status": status}
        if errors:
            st["errors"] = errors
        body = json.dumps({"entry": [{"changes": [{"value": {"statuses": [st]}}]}]}).encode()
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return anon.post("/whatsapp/webhook", data=body, content_type="application/json",
                         headers={"X-Hub-Signature-256": sig}, environ_base=REMOTE)

    def status():
        with db.use_academy("wolves"):
            con = db.get_db(); r = con.execute("SELECT status FROM wa_send_items WHERE provider_msg_id=?", (mid,)).fetchone()["status"]; con.close()
        return r
    check(hook("delivered", secret="wrong").status_code == 403 and status() == "sent", "bad signature rejected")
    check(anon.post("/whatsapp/webhook", data=b"{}", environ_base=REMOTE).status_code == 403, "missing signature rejected")
    check(hook("delivered").status_code == 200 and status() == "delivered", "delivered")
    check(hook("read").status_code == 200 and status() == "read", "read")
    hook("delivered")
    check(status() == "read", "never moves backwards")
    hook("failed", errors=[{"code": 131026, "title": "undeliverable"}])
    check(status() == "failed", "failed wins")
    os.environ.pop("META_APP_SECRET")
    check(hook("read").status_code == 403, "no app secret configured -> refuse")
    return "GATE_WEBHOOK_OK"


def gate_signup():
    setup_wolves()
    c = login("wolves")
    os.environ["META_APP_ID"] = "123"; os.environ["META_APP_SECRET"] = "sek"
    calls = []

    def fake(m, u, t=None, b=None):
        calls.append((m, u))
        return (200, {"access_token": "EAAB1234secretWXYZ"}) if "oauth/access_token" in u else (200, {"success": True})
    wa._http = fake
    r = post(c, "/whatsapp/signup", {"code": "abc", "phone_number_id": "111", "waba_id": "222"})
    j = r.get_json()
    check(j["ok"] and j["last4"] == "WXYZ" and "EAAB1234" not in r.get_data(as_text=True), "signup stores, shows last4 only")
    check(any("222/subscribed_apps" in u for _, u in calls), "subscribed app")
    check(j["registered"] is None and not any("/register" in u for _, u in calls), "no PIN, no register call")
    j = post(c, "/whatsapp/signup", {"code": "abc", "phone_number_id": "111", "waba_id": "222", "pin": "123456"}).get_json()
    check(j["registered"] and any("111/register" in u for _, u in calls), "number registered with PIN")
    page = get(c, "/whatsapp").get_data(as_text=True)
    check("WXYZ" in page, "last4 shown")
    check("EAAB1234secret" not in page, "token never in page")
    check(wa.get_provider().name == "cloud-api", "stored token switches to cloud provider")
    check(post(c, "/whatsapp/signup", {"code": "abc", "phone_number_id": "x", "waba_id": "2"}).status_code == 400, "bad ids refused")
    return "GATE_SIGNUP_OK"


def gate_isolation():
    gid = setup_wolves()
    c = login("wolves")
    _, tok = preview(c, gid)
    post(c, "/whatsapp/send", {"group_id": gid, "template": "session_reminder", "confirm": tok[0]})
    with db.use_academy("amman"):
        con = db.get_db()
        check(con.execute("SELECT COUNT(*) c FROM wa_sends").fetchone()["c"] == 0, "amman wa_sends empty")
        check(con.execute("SELECT COUNT(*) c FROM wa_send_items").fetchone()["c"] == 0, "amman items empty")
        check("wa_templates" not in db.get_settings(), "amman settings untouched")
        con.close()
    with db.use_academy("wolves"):
        con = db.get_db()
        check(con.execute("SELECT COUNT(*) c FROM wa_sends").fetchone()["c"] == 1, "wolves has the send")
        con.close()
    return "GATE_ISOLATION_OK"


def add_group(name, days, time="5:00"):
    with db.use_academy("wolves"):
        con = db.get_db()
        con.execute("INSERT INTO groups (name_ar,name_en,slots) VALUES (?,?,?)",
                    (name, name, json.dumps([{"day": d, "time": time} for d in days])))
        gid = con.execute("SELECT MAX(id) m FROM groups").fetchone()["m"]
        con.commit()
        con.close()
    return gid


def add(gid, name, **kw):
    with db.use_academy("wolves"):
        con = db.get_db(); new_player(con, name, gid=gid, **kw); con.close()


def rows(sql, *a):
    with db.use_academy("wolves"):
        con = db.get_db(); out = con.execute(sql, a).fetchall(); con.close()
    return out


def tokens_of(r):
    return re.findall(r'name="confirm" value="([^"]+)"', r.get_data(as_text=True))


def gate_remind():
    tomorrow = date.today() + timedelta(days=1)
    day = db.WEEKDAY_NAMES[tomorrow.weekday()]
    other = db.WEEKDAY_NAMES[(tomorrow.weekday() + 1) % 7]
    gid, off = add_group("Tomorrow", [day], "6:15"), add_group("NotTomorrow", [other])
    add(gid, "Ali", guardian_phone="0791111111")
    add(off, "Zed", guardian_phone="0796666666")
    add(gid, "OtherDay", guardian_phone="0797777777", slots=f"{gid}:{other}")
    c = login("wolves")
    page = get(c, "/groups").get_data(as_text=True)
    check(f"/whatsapp/remind/{gid}" in page, "wolves admin has the group icon")
    check("/whatsapp/remind/" not in get(login("amman"), "/groups").get_data(as_text=True), "amman has no icon")
    check(get(login("amman"), f"/whatsapp/remind/{gid}").status_code == 404, "amman remind 404")
    r = get(c, f"/whatsapp/remind/{off}")
    check(r.status_code == 200 and not tokens_of(r) and "no session tomorrow" in r.get_data(as_text=True), "nothing to send")
    r = get(c, f"/whatsapp/remind/{gid}")
    html = r.get_data(as_text=True)
    check("6:15" in html and "Send 1 messages" in html and "OtherDay" not in html, "tomorrow's time, only who trains")
    tok, tok2 = tokens_of(r)[0], tokens_of(get(c, f"/whatsapp/remind/{gid}"))[0]
    form = {"group_id": gid, "template": "training_reminder"}
    check(post(c, "/whatsapp/send", {**form, "confirm": tok}).status_code == 302, "sends")
    check(post(c, "/whatsapp/send", {**form, "confirm": tok2}).status_code == 409, "same group+template+date refused")
    r = get(c, f"/whatsapp/remind/{gid}")
    check(not tokens_of(r) and "Already sent" in r.get_data(as_text=True), "preview says already sent")
    # race: the check passes for both, the unique index lets only one row in
    real, wa.already_sent = wa.already_sent, lambda con, key: False
    tok3 = tokens_of(get(c, f"/whatsapp/remind/{gid}"))[0]
    check(post(c, "/whatsapp/send", {**form, "confirm": tok3}).status_code == 409, "index blocks a race")
    wa.already_sent = real
    check(len(rows("SELECT id FROM wa_sends")) == 1, "one send row")
    # every attempt failed -> retry allowed
    with db.use_academy("wolves"):
        con = db.get_db(); con.execute("UPDATE wa_send_items SET status='failed'"); con.commit(); con.close()
    tok = tokens_of(get(c, f"/whatsapp/remind/{gid}"))[0]
    check(post(c, "/whatsapp/send", {**form, "confirm": tok}).status_code == 302, "retry after total failure")
    # cancelled session
    with db.use_academy("wolves"):
        st = db.get_settings(); st["closed_days"] = [{"date": tomorrow.isoformat(), "group_id": gid}]; db.save_settings(st)
    check(not tokens_of(get(c, f"/whatsapp/remind/{gid}")), "cancelled session: nothing to send")
    # notice needs its text, which is bound to the confirm token
    nf = {"group_id": off, "template": "academy_notice"}
    check(not tokens_of(post(c, "/whatsapp/preview", nf)), "notice without text")
    tok = tokens_of(post(c, "/whatsapp/preview", {**nf, "details": "Cup on Friday"}))[0]
    check(post(c, "/whatsapp/send", {**nf, "details": "changed", "confirm": tok}).status_code == 400, "text bound")
    check(post(c, "/whatsapp/send", {**nf, "details": "Cup on Friday", "confirm": tok}).status_code == 302, "notice sends")
    return "GATE_REMIND_OK"


def gate_contact():
    gid = add_group("G", ["Saturday"])
    two = dict(guardian_phone="0791000001", parent2_phone="0791000002", phone="0791000003")
    add(gid, "P", **two)

    def got(**kw):
        with db.use_academy("wolves"):
            con = db.get_db()
            v = dict(contact_pref="", father_no_contact=0, mother_no_contact=0, **two)
            v.update(kw)
            con.execute(f"UPDATE players SET {', '.join(k + '=?' for k in v)}", tuple(v.values()))
            con.commit()
            send, skipped = wa.recipients(con, gid)
            con.close()
        return [r["phone"][-1] for r in send], [s["reason"] for s in skipped]
    check(got()[0] == ["1"], "default father")
    check(got(guardian_phone="")[0] == ["2"], "default falls to mother")
    check(got(contact_pref="mother")[0] == ["2"] and got(contact_pref="player")[0] == ["3"], "mother / player")
    check(got(contact_pref="both")[0] == ["1", "2"], "both")
    check(got(contact_pref="both", father_no_contact=1)[0] == ["2"], "no-contact beats both")
    check(got(contact_pref="father", father_no_contact=1) == ([], ["do_not_contact"]), "father refused")
    check(got(contact_pref="both", parent2_phone="0791000001")[0] == ["1"], "one copy per number")
    add(gid, "Q", guardian_phone="0791000009", parent2_phone="0791000001")
    check(got(contact_pref="", father_no_contact=1, guardian_phone="0791000001", parent2_phone="")[0] == [], "blocked for siblings too")
    # player form saves the three fields
    c = login("wolves")
    pid = rows("SELECT id FROM players WHERE full_name='P'")[0]["id"]
    check('name="contact_pref"' in get(c, f"/players/{pid}/edit").get_data(as_text=True), "fields on the form")
    with db.use_academy("wolves"):
        con = db.get_db(); wa.save_contact(con, pid, {"contact_pref": "both", "mother_no_contact": "1"}); con.close()
    p = rows("SELECT * FROM players WHERE id=?", pid)[0]
    check((p["contact_pref"], p["father_no_contact"], p["mother_no_contact"]) == ("both", 0, 1), "saved")
    check('name="contact_pref"' not in get(login("amman"), "/players/new").get_data(as_text=True), "amman form unchanged")
    return "GATE_CONTACT_OK"


def gate_audience():
    tomorrow = date.today() + timedelta(days=1)
    gid = add_group("A", [db.WEEKDAY_NAMES[tomorrow.weekday()]])
    add(gid, "Kid", guardian_phone="0791000001", phone="0791000003")
    add(gid, "NoPhone", guardian_phone="0791000002")
    add(gid, "Blocked", parent2_phone="0791000004", phone="0791000004", mother_no_contact=1)
    c = login("wolves")
    form = {"group_id": gid, "template": "training_reminder"}
    r = get(c, f"/whatsapp/remind/{gid}")
    html, parents_tok = r.get_data(as_text=True), tokens_of(r)[0]
    check("Send 2 messages" in html and "+962791000003" not in html, "parents by default")
    r = post(c, "/whatsapp/preview", {**form, "audience": "players"})
    html, players_tok = r.get_data(as_text=True), tokens_of(r)[0]
    check("Send 1 messages" in html and "+962791000003" in html and "+962791000001" not in html, "player numbers only")
    check(post(c, "/whatsapp/send", {**form, "audience": "players", "confirm": parents_tok}).status_code == 400
          and post(c, "/whatsapp/send", {**form, "confirm": players_tok}).status_code == 400, "audience bound to token")
    check(post(c, "/whatsapp/send", {**form, "audience": "players", "confirm": players_tok}).status_code == 302, "players send")
    reasons = {i["player_name"]: i["reason"] for i in rows("SELECT * FROM wa_send_items WHERE status='skipped'")}
    check(reasons == {"NoPhone": "no_valid_number", "Blocked": "do_not_contact"}, "players skips: " + str(reasons))
    check(not tokens_of(post(c, "/whatsapp/preview", {**form, "audience": "players"})), "players: already sent")
    check(post(c, "/whatsapp/send", {**form, "confirm": parents_tok}).status_code == 302, "parents is its own send")
    check([s["audience"] for s in rows("SELECT * FROM wa_sends ORDER BY id")] == ["players", "parents"], "recorded")
    check("Players" in get(c, "/whatsapp/history").get_data(as_text=True), "shown in history")
    page = get(c, "/players/new").get_data(as_text=True)
    check("Receiving parent" in page and 'value="player"' not in page, "profile field")
    with db.use_academy("wolves"):
        con = db.get_db(); con.execute("UPDATE players SET contact_pref='player' WHERE full_name='Kid'"); con.commit(); con.close()
    pid = rows("SELECT id FROM players WHERE full_name='Kid'")[0]["id"]
    check('value="player" selected' in get(c, f"/players/{pid}/edit").get_data(as_text=True), "saved player value kept")
    return "GATE_AUDIENCE_OK"


def gate_blocked():
    gid, other = add_group("B1", ["Saturday"]), add_group("B2", ["Sunday"])
    # flagged / opted-out records sit in another group, frozen or left; group gid has the siblings
    add(other, "F", guardian_phone="0791000001", father_no_contact=1)
    add(gid, "M", status="frozen", parent2_phone="0791000002", mother_no_contact=1)
    add(other, "O", guardian_phone="0791000003", phone="0791000004", wa_opt_out=1)
    add(other, "L", status="left", guardian_phone="0791000005", wa_opt_out=1)
    add(gid, "Sib1", guardian_phone="0791000001", phone="0791000002")
    add(gid, "Sib2", guardian_phone="0791000003", phone="0791000001")
    add(gid, "Sib3", guardian_phone="0791000005", phone="0791000004")
    add(gid, "Fallback", guardian_phone="0791000001", parent2_phone="0791000009", phone="0791000003")
    for audience, want in (("parents", ["962791000009"]), ("players", [])):
        with db.use_academy("wolves"):
            con = db.get_db(); send, skipped = wa.recipients(con, gid, audience=audience); con.close()
        check([r["phone"] for r in send] == want, f"{audience}: blocked numbers never messaged: {send}")
        check({s["reason"] for s in skipped} == {"do_not_contact"}, f"{audience}: reasons {skipped}")
    return "GATE_BLOCKED_OK"


if __name__ == "__main__":
    main({"academy": gate_academy, "cost": gate_cost, "confirm": gate_confirm, "rules": gate_rules,
          "failure": gate_failure, "webhook": gate_webhook, "signup": gate_signup, "isolation": gate_isolation,
          "remind": gate_remind, "contact": gate_contact, "audience": gate_audience, "blocked": gate_blocked})
