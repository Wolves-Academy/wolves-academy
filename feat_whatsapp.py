# -*- coding: utf-8 -*-
"""WhatsApp Cloud API (Wolves academy only): one approved template message per player of a group,
cost shown first, confirm token bound to the preview. No chatbot. See docs/WHATSAPP.md.

Credentials come from env vars (WA_ACCESS_TOKEN, WA_PHONE_NUMBER_ID, WA_WABA_ID, META_APP_ID, META_APP_SECRET,
WA_VERIFY_TOKEN, WA_ES_CONFIG_ID, WA_GRAPH_VERSION) or from the embedded-signup token stored in settings.
Without a token + phone number id the DryRunProvider is used (logs only)."""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import time
from datetime import date, datetime, timedelta
import urllib.error
import urllib.parse
import urllib.request

from flask import abort, jsonify, redirect, render_template, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

import database as db
import security

log = logging.getLogger("whatsapp")

ACADEMY = "wolves"
# USD per delivered message, Jordan (Rest of Middle East market). Update when Meta changes the rate card.
RATES = {"utility": 0.0091, "marketing": 0.0392}
MAX_RECIPIENTS = 150          # per send (a send runs inside one web request)
SEND_DELAY = 0.05             # seconds between API calls (about 20 msg/s, far under Meta's default limit)
CONFIRM_MAX_AGE = 1800        # seconds the preview stays confirmable
FIELDS = ("player_name", "group_name", "session_time", "details")
REMINDER = "training_reminder"   # always means tomorrow's session
# usable once the same-named templates are approved in Meta (exact texts: docs/WHATSAPP.md); a saved one wins
BUILTIN = [{"name": REMINDER, "language": "ar", "category": "utility",
            "params": ["player_name", "group_name", "session_time"]},
           {"name": "academy_notice", "language": "ar", "category": "marketing",
            "params": ["player_name", "group_name", "details"]}]
DETAILS_CAP = 500
PREFS = ("", "father", "mother", "both", "player")
AUDIENCES = ("parents", "players")   # chosen per send; parents = each player's receiving parent
GRAPH = "https://graph.facebook.com"
RANK = {"queued": 0, "sent": 1, "delivered": 2, "read": 3}

SCHEMA = """-- rev 1
CREATE TABLE IF NOT EXISTS wa_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nonce TEXT UNIQUE,
    group_id INTEGER, group_name TEXT DEFAULT '',
    template_name TEXT NOT NULL, language TEXT DEFAULT '', category TEXT DEFAULT 'utility',
    rate REAL DEFAULT 0, recipients INTEGER DEFAULT 0, sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0, est_cost REAL DEFAULT 0,
    status TEXT DEFAULT 'sending', provider TEXT DEFAULT '', created_by TEXT DEFAULT '', created_at TEXT
);
CREATE TABLE IF NOT EXISTS wa_send_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    send_id INTEGER NOT NULL REFERENCES wa_sends(id),
    player_id INTEGER, player_name TEXT DEFAULT '', phone TEXT DEFAULT '',
    status TEXT DEFAULT 'queued', reason TEXT DEFAULT '', provider_msg_id TEXT DEFAULT '', updated_at TEXT
);
"""


def _migrate(con):
    if "wa_opt_out" not in db._columns(con, "players"):
        con.execute("ALTER TABLE players ADD COLUMN wa_opt_out INTEGER DEFAULT 0")
    cols = db._columns(con, "players")
    for col, kind in (("contact_pref", "TEXT DEFAULT ''"), ("father_no_contact", "INTEGER DEFAULT 0"),
                      ("mother_no_contact", "INTEGER DEFAULT 0")):
        if col not in cols:
            con.execute(f"ALTER TABLE players ADD COLUMN {col} {kind}")
    cols = db._columns(con, "wa_sends")
    if "dedupe_key" not in cols:
        con.execute("ALTER TABLE wa_sends ADD COLUMN dedupe_key TEXT")
    if "audience" not in cols:
        con.execute("ALTER TABLE wa_sends ADD COLUMN audience TEXT DEFAULT 'parents'")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS wa_sends_dedupe ON wa_sends (dedupe_key)")


def save_contact(con, pid, f):
    """Player form fields; the form only shows them in the WhatsApp academy."""
    if "contact_pref" not in f:
        return
    pref = f.get("contact_pref")
    con.execute("UPDATE players SET contact_pref=?, father_no_contact=?, mother_no_contact=? WHERE id=?",
                (pref if pref in PREFS else "", 1 if f.get("father_no_contact") else 0,
                 1 if f.get("mother_no_contact") else 0, pid))
    con.commit()


# ---------------- numbers, parameters, cost ----------------

def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def to_e164(phone):
    """Jordan mobile -> '9627XXXXXXXX' (digits, E.164 without '+'), or None. 07/7/962/00962 forms accepted."""
    p = re.sub(r"\D", "", phone or "")
    if p.startswith("00"):
        p = p[2:]
    if len(p) == 9 and p.startswith("7"):
        p = "962" + p
    elif len(p) == 10 and p.startswith("07"):
        p = "962" + p[1:]
    return p if re.fullmatch(r"9627[789]\d{7}", p) else None


def clean_param(text, cap=60):
    """Meta rejects newlines, tabs and 4+ consecutive spaces in template parameters; empty is rejected too."""
    s = re.sub(r"[\r\n\t]+", " ", str(text or ""))
    s = re.sub(r" {2,}", " ", s).strip()[:cap].strip()
    return s or "-"


def cost(category, n):
    rate = RATES.get(category, RATES["marketing"])
    return {"rate": rate, "total": round(rate * n, 4)}


# ---------------- providers ----------------

def _http(method, url, token=None, body=None):
    """(status, json) using only urllib. Errors come back as a status, never an exception; tokens are never logged."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw, code = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    except Exception as e:  # noqa: BLE001 - network down, DNS, timeout
        return 0, {"error": {"message": type(e).__name__}}
    try:
        return code, json.loads(raw or b"{}")
    except ValueError:
        return code, {}


class WhatsAppProvider:
    name = ""

    def send_template(self, to, template, language, params):
        """-> (ok, provider_message_id, error_text)"""
        raise NotImplementedError


class DryRunProvider(WhatsAppProvider):
    name = "dry-run"

    def send_template(self, to, template, language, params):
        log.info("[wa dry-run] template=%s lang=%s to=***%s params=%d", template, language, to[-3:], len(params))
        mid = "dry_" + hashlib.sha1(f"{to}|{template}|{language}|{'|'.join(params)}".encode()).hexdigest()[:16]
        return True, mid, ""


class CloudApiProvider(WhatsAppProvider):
    name = "cloud-api"

    def __init__(self, phone_number_id, token, version):
        self.phone_number_id, self.token, self.version = phone_number_id, token, version

    def send_template(self, to, template, language, params):
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "template",
                "template": {"name": template, "language": {"code": language},
                             "components": [{"type": "body",
                                             "parameters": [{"type": "text", "text": p} for p in params]}]
                             if params else []}}
        code, js = _http("POST", f"{GRAPH}/{self.version}/{self.phone_number_id}/messages", self.token, body)
        msgs = js.get("messages") or []
        if 200 <= code < 300 and msgs:
            return True, str(msgs[0].get("id", "")), ""
        err = js.get("error") or {}
        return False, "", f"{err.get('code', code)}: {str(err.get('message', 'error'))[:160]}"


def credentials():
    """(token, phone_number_id, waba_id) from env first, then the embedded-signup values in settings."""
    st = db.get_settings()
    return (os.environ.get("WA_ACCESS_TOKEN") or st.get("wa_token") or "",
            os.environ.get("WA_PHONE_NUMBER_ID") or st.get("wa_phone_id") or "",
            os.environ.get("WA_WABA_ID") or st.get("wa_waba_id") or "")


def get_provider():
    token, pid, _ = credentials()
    if token and pid:
        return CloudApiProvider(pid, token, os.environ.get("WA_GRAPH_VERSION", "v21.0"))
    return DryRunProvider()


# ---------------- recipients ----------------

def templates():
    saved = [t for t in db.get_settings().get("wa_templates", []) if isinstance(t, dict)]
    names = {t.get("name") for t in saved}
    return saved + [t for t in BUILTIN if t["name"] not in names]


def find_template(name):
    return next((t for t in templates() if t.get("name") == name), None)


def blocked_numbers(con):
    """Numbers nobody may message, from EVERY player (any group or status): a sibling's record never brings
    one back. Opt-out covers all of that player's numbers, a "don't contact" flag that parent's number."""
    out = set()
    for p in con.execute("SELECT guardian_phone, parent2_phone, phone, wa_opt_out, father_no_contact, mother_no_contact "
                         "FROM players WHERE wa_opt_out=1 OR father_no_contact=1 OR mother_no_contact=1").fetchall():
        for col, flag in (("guardian_phone", "father_no_contact"), ("parent2_phone", "mother_no_contact"), ("phone", None)):
            if p["wa_opt_out"] or (flag and p[flag]):
                out.add(to_e164(p[col]))
    out.discard(None)
    return out


def contact_numbers(p, blocked, audience="parents"):
    """-> (numbers to message for this player, True if none is left because someone said not to)."""
    father, mother, own = (to_e164(p[k]) for k in ("guardian_phone", "parent2_phone", "phone"))
    pref = "player" if audience == "players" else p["contact_pref"] or ""
    asked = {"father": [father], "mother": [mother], "both": [father, mother], "player": [own]}.get(pref, [father, mother])
    father, mother, own = (None if n in blocked else n for n in (father, mother, own))
    want = {"father": [father], "mother": [mother], "both": [father, mother],
            "player": [own]}.get(pref, [father or mother])
    phones = [n for n in dict.fromkeys(want) if n]
    return phones, not phones and any(asked)


def recipients(con, gid, on=None, audience="parents"):
    """-> (send, skipped). send = [{ids, names, phone}] one entry per distinct number; skipped = [{id, name, reason}].
    on = a session date: only the players who train with this group that weekday (and are not frozen then)."""
    g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    if not g:
        return [], []
    blocked = blocked_numbers(con)
    by_phone, skipped = {}, []
    for p in con.execute("SELECT * FROM players WHERE status='active' ORDER BY full_name").fetchall():
        if int(gid) not in db.player_group_ids(p):
            continue
        if on and (not {f"{gid}:*", f"{gid}:{db.WEEKDAY_NAMES[on.weekday()]}"} & set(db.player_tokens(p))
                   or db.frozen_on(con, p["id"], on)):
            continue
        phones, refused = ([], False) if p["wa_opt_out"] else contact_numbers(p, blocked, audience)
        if not phones:
            skipped.append({"id": p["id"], "name": p["full_name"],
                            "reason": "opt_out" if p["wa_opt_out"] else
                            "do_not_contact" if refused else "no_valid_number"})
            continue
        if all(n in by_phone for n in phones):
            skipped.append({"id": p["id"], "name": p["full_name"], "reason": "shared_number"})
        for n in phones:
            r = by_phone.setdefault(n, {"ids": [], "names": [], "phone": n})
            r["ids"].append(p["id"])
            r["names"].append(p["full_name"])
    return list(by_phone.values()), skipped


def session_time_on(g, d, settings):
    """The group's session time on date d, '' if it has no time set, None if there is no session."""
    if d in db.closed_dates(settings) or d in db.group_closed_dates(settings, g["id"]):
        return None
    day = db.WEEKDAY_NAMES[d.weekday()]
    slots = db.group_slots(g)
    if slots:
        times = [s.get("time") or "" for s in slots if s["day"] == day]
        return ", ".join(filter(None, times)) if times else None
    return (g["time_slot"] or "") if day in db.days_on(settings, d) else None


def plan(con, g, tpl, details, audience="parents"):
    """Everything a send depends on. problem != '' means nothing can be sent.
    key = one send per group + template + session date (today if not about a session) + audience."""
    audience = audience if audience in AUDIENCES else "parents"
    d, extra, problem, on = date.today(), {}, "", None
    if tpl["name"] == REMINDER:
        d = on = d + timedelta(days=1)
        when = session_time_on(g, d, db.get_settings())
        problem = "no_session" if when is None else ("no_time" if not when else "")
        extra["session_time"] = when or ""
    key = f"{g['id']}|{tpl['name']}|{d.isoformat()}|{audience}"
    if "details" in tpl.get("params", []):
        details = " ".join((details or "").split())[:DETAILS_CAP]
        extra["details"] = details
        problem = problem or ("" if details else "need_details")
        key += "|" + hashlib.sha1(details.encode()).hexdigest()[:12]
    send, skipped = ([], []) if problem else recipients(con, g["id"], on, audience)
    return {"send": send, "skipped": skipped, "extra": extra, "key": key, "problem": problem,
            "audience": audience}


def already_sent(con, key):
    """True unless every earlier attempt for this key failed (queued = unknown, counts as sent)."""
    return bool(con.execute(
        "SELECT 1 FROM wa_sends s JOIN wa_send_items i ON i.send_id=s.id WHERE s.dedupe_key=? "
        "AND i.status IN ('queued','sent','delivered','read') LIMIT 1", (key,)).fetchone())


def params_for(tpl, r, g, extra=None):
    lang_ar = str(tpl.get("language", "")).startswith("ar")
    vals = {"player_name": " / ".join(r["names"]),
            "group_name": g["name_ar" if lang_ar else "name_en"] or g["name_en"] or g["name_ar"],
            "session_time": db.slots_label(db.group_slots(g), "ar" if lang_ar else "en"),
            **(extra or {})}
    return [clean_param(vals.get(f, ""), DETAILS_CAP if f == "details" else 60) for f in tpl.get("params", [])]


def _stamp(app):
    return app.config["WA_SIGNER"]


def _digest(pl):
    return hashlib.sha1(json.dumps([[r["phone"] for r in pl["send"]], pl["extra"], pl["key"]]).encode()).hexdigest()


def preview_token(app, gid, tpl_name, pl):
    recs, h = pl["send"], _digest(pl)
    return _stamp(app).dumps({"g": int(gid), "t": tpl_name, "n": len(recs), "h": h, "k": secrets.token_hex(8)})


def token_ok(app, token, gid, tpl_name, pl):
    try:
        d = _stamp(app).loads(token or "", max_age=CONFIRM_MAX_AGE)
    except BadSignature:
        return None
    return d["k"] if (d["g"], d["t"], d["n"], d["h"]) == (int(gid), tpl_name, len(pl["send"]), _digest(pl)) else None


# ---------------- routes ----------------

def register(app):
    m = sys.modules[app.import_name]
    require_role, jordan_wa_number = m.require_role, m.jordan_wa_number  # noqa: F841 - shared helpers of app.py
    app.config["WA_SIGNER"] = URLSafeTimedSerializer(app.secret_key, salt="wa-send-confirm")
    db.register_feature(SCHEMA, _migrate)

    def wolves_only():
        if db.current_academy() != ACADEMY:
            abort(404)

    @app.context_processor
    def _wa_nav():
        return {"wa_enabled": db.current_academy() == ACADEMY}

    def _groups(con):
        return con.execute("SELECT * FROM groups ORDER BY id").fetchall()

    @app.route("/whatsapp")
    @require_role("admin")
    def wa_home():
        wolves_only()
        token, pid, waba = credentials()
        con = db.get_db()
        try:
            opted = con.execute("SELECT id, full_name FROM players WHERE wa_opt_out=1 ORDER BY full_name").fetchall()
            groups = _groups(con)
        finally:
            con.close()
        return render_template(
            "whatsapp.html", tpls=templates(), groups=groups, opted=opted, rates=RATES, fields=FIELDS,
            mode=get_provider().name, last4=token[-4:] if token else "", phone_id=pid, waba=waba,
            app_id=os.environ.get("META_APP_ID", ""), es_config=os.environ.get("WA_ES_CONFIG_ID", ""),
            graph_version=os.environ.get("WA_GRAPH_VERSION", "v21.0"), saved=request.args.get("saved"))

    @app.route("/whatsapp/templates", methods=["POST"])
    @require_role("admin")
    def wa_templates_save():
        wolves_only()
        out, seen = [], set()
        for n, lang, cat, ps in zip(request.form.getlist("name"), request.form.getlist("language"),
                                    request.form.getlist("category"), request.form.getlist("params")):
            n, lang = n.strip(), lang.strip()
            if not n:
                continue
            fields = [f.strip() for f in ps.split(",") if f.strip()]
            if (not re.fullmatch(r"[a-z0-9_]{1,100}", n) or not re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", lang)
                    or cat not in RATES or any(f not in FIELDS for f in fields) or n in seen or len(out) >= 20):
                return jsonify({"error": "invalid template", "name": n}), 400
            seen.add(n)
            out.append({"name": n, "language": lang, "category": cat, "params": fields})
        st = db.get_settings()
        st["wa_templates"] = out
        db.save_settings(st)
        return redirect(url_for("wa_home", saved=1))

    @app.route("/whatsapp/optout", methods=["POST"])
    @require_role("admin")
    def wa_optout():
        wolves_only()
        con = db.get_db()
        try:
            con.execute("UPDATE players SET wa_opt_out=? WHERE id=?",
                        (1 if request.form.get("out") == "1" else 0, request.form.get("player_id", type=int)))
            con.commit()
        finally:
            con.close()
        return redirect(security.safe_local(request.form.get("next"), "/whatsapp"))

    def _preview(gid, name, details="", audience="parents"):
        tpl = find_template(name)
        con = db.get_db()
        try:
            g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone() if gid else None
            if not g or not tpl:
                abort(400)
            pl = plan(con, g, tpl, details, audience)
            dup = already_sent(con, pl["key"])
        finally:
            con.close()
        send = pl["send"]
        capped = len(send) > MAX_RECIPIENTS
        c = cost(tpl["category"], len(send))
        return render_template(
            "wa_preview.html", g=g, tpl=tpl, send=send, skipped=pl["skipped"], capped=capped, max_n=MAX_RECIPIENTS,
            rate=c["rate"], total=c["total"], mode=get_provider().name, problem=pl["problem"], dup=dup,
            details=pl["extra"].get("details", ""), audience=pl["audience"],
            token=preview_token(app, gid, tpl["name"], pl) if send and not capped and not dup else "",
            sample=params_for(tpl, send[0], g, pl["extra"]) if send else [])

    @app.route("/whatsapp/preview", methods=["POST"])
    @require_role("admin")
    def wa_preview():
        wolves_only()
        return _preview(request.form.get("group_id", type=int), request.form.get("template", ""),
                        request.form.get("details", ""), request.form.get("audience", ""))

    @app.route("/whatsapp/remind/<int:gid>")
    @require_role("admin")
    def wa_remind(gid):
        wolves_only()
        return _preview(gid, REMINDER)

    @app.route("/whatsapp/send", methods=["POST"])
    @require_role("admin")
    def wa_send():
        wolves_only()
        gid, tpl = request.form.get("group_id", type=int), find_template(request.form.get("template", ""))
        con = db.get_db()
        try:
            g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone() if gid else None
            if not g or not tpl:
                abort(400)
            pl = plan(con, g, tpl, request.form.get("details", ""), request.form.get("audience", ""))
            send, skipped = pl["send"], pl["skipped"]
            nonce = token_ok(app, request.form.get("confirm", ""), gid, tpl["name"], pl)
            if not nonce or not send or len(send) > MAX_RECIPIENTS:
                return jsonify({"error": "confirmation missing, expired or the recipient list changed; "
                                         "review the cost preview again"}), 400
            if already_sent(con, pl["key"]):
                return jsonify({"error": "already sent for this group, template and date"}), 409
            provider = get_provider()
            c = cost(tpl["category"], len(send))
            try:
                with db.atomic(con):                     # send row + every item, or nothing
                    # free the key only if that attempt failed completely; UNIQUE(dedupe_key) settles races
                    con.execute("UPDATE wa_sends SET dedupe_key=NULL WHERE dedupe_key=? AND NOT EXISTS "
                                "(SELECT 1 FROM wa_send_items i WHERE i.send_id=wa_sends.id "
                                "AND i.status IN ('queued','sent','delivered','read'))", (pl["key"],))
                    cur = con.execute(
                        "INSERT INTO wa_sends (nonce, dedupe_key, group_id, group_name, template_name, language, category, rate, "
                        "recipients, skipped, provider, created_by, created_at, audience) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (nonce, pl["key"], gid, g["name_en"] or g["name_ar"], tpl["name"], tpl["language"], tpl["category"],
                         c["rate"], len(send), len(skipped), provider.name, m.marker(), _now(), pl["audience"]))
                    sid = cur.lastrowid
                    for r in send:
                        con.execute("INSERT INTO wa_send_items (send_id, player_id, player_name, phone, status, updated_at) "
                                    "VALUES (?,?,?,?,?,?)", (sid, r["ids"][0], " / ".join(r["names"]), r["phone"], "queued", _now()))
                    for s in skipped:
                        con.execute("INSERT INTO wa_send_items (send_id, player_id, player_name, status, reason, updated_at) "
                                    "VALUES (?,?,?,?,?,?)", (sid, s["id"], s["name"], "skipped", s["reason"], _now()))
            except Exception:  # noqa: BLE001 - UNIQUE(nonce) or UNIQUE(dedupe_key)
                log.warning("[wa] send not recorded", exc_info=True)
                return jsonify({"error": "this send was already confirmed"}), 409
            by_phone = {r["phone"]: r for r in send}
            queued = [i["phone"] for i in con.execute(
                "SELECT phone FROM wa_send_items WHERE send_id=? AND status='queued' ORDER BY id", (sid,)).fetchall()]
            sent = failed = 0
            for r in (by_phone[ph] for ph in queued):   # only items still queued, never a sent one twice
                try:
                    ok, mid, err = provider.send_template(r["phone"], tpl["name"], tpl["language"], params_for(tpl, r, g, pl["extra"]))
                except Exception as e:  # noqa: BLE001 - one bad recipient never stops the rest
                    ok, mid, err = False, "", type(e).__name__
                con.execute("UPDATE wa_send_items SET status=?, reason=?, provider_msg_id=?, updated_at=? "
                            "WHERE send_id=? AND phone=? AND status='queued'",
                            ("sent" if ok else "failed", err, mid, _now(), sid, r["phone"]))
                con.commit()
                sent, failed = sent + ok, failed + (not ok)
                if SEND_DELAY:
                    time.sleep(SEND_DELAY)
            con.execute("UPDATE wa_sends SET sent=?, failed=?, est_cost=?, status='done' WHERE id=?",
                        (sent, failed, round(sent * c["rate"], 4), sid))
            con.commit()
        finally:
            con.close()
        import feat_staff
        feat_staff.note(f"WhatsApp {tpl['name']} to {g['name_en'] or g['name_ar']}: {sent} sent, {failed} failed")
        return redirect(url_for("wa_history_one", sid=sid))

    @app.route("/whatsapp/history")
    @require_role("admin")
    def wa_history():
        wolves_only()
        con = db.get_db()
        try:
            rows = con.execute("SELECT * FROM wa_sends ORDER BY id DESC LIMIT 200").fetchall()
        finally:
            con.close()
        return render_template("wa_history.html", sends=rows, send=None, items=[])

    @app.route("/whatsapp/history/<int:sid>")
    @require_role("admin")
    def wa_history_one(sid):
        wolves_only()
        con = db.get_db()
        try:
            s = con.execute("SELECT * FROM wa_sends WHERE id=?", (sid,)).fetchone()
            if not s:
                abort(404)
            items = con.execute("SELECT * FROM wa_send_items WHERE send_id=? ORDER BY id", (sid,)).fetchall()
        finally:
            con.close()
        return render_template("wa_history.html", sends=[], send=s, items=items)

    # ---- embedded signup (Tech Provider): the browser hands us a one-time code, we exchange it server-side ----
    @app.route("/whatsapp/signup", methods=["POST"])
    @require_role("admin")
    def wa_signup():
        wolves_only()
        code = (request.form.get("code") or "").strip()
        pid, waba = (request.form.get(k, "").strip() for k in ("phone_number_id", "waba_id"))
        app_id, secret = os.environ.get("META_APP_ID", ""), os.environ.get("META_APP_SECRET", "")
        if not (code and app_id and secret) or not pid.isdigit() or not waba.isdigit():
            return jsonify({"error": "missing code, ids or server configuration"}), 400
        pin = (request.form.get("pin") or "").strip()
        if pin and not re.fullmatch(r"\d{6}", pin):
            return jsonify({"error": "the PIN is 6 digits"}), 400
        ver = os.environ.get("WA_GRAPH_VERSION", "v21.0")
        q = urllib.parse.urlencode({"client_id": app_id, "client_secret": secret, "code": code})
        status, js = _http("GET", f"{GRAPH}/{ver}/oauth/access_token?{q}")
        token = js.get("access_token") if status == 200 else None
        if not token:
            return jsonify({"error": "code exchange failed"}), 502
        sub, _ = _http("POST", f"{GRAPH}/{ver}/{waba}/subscribed_apps", token)   # webhook subscription, best effort
        reg = None                                   # no PIN given: number already registered (or do it later)
        if pin:
            reg, _ = _http("POST", f"{GRAPH}/{ver}/{pid}/register", token, {"messaging_product": "whatsapp", "pin": pin})
        st = db.get_settings()
        st.update(wa_token=token, wa_phone_id=pid, wa_waba_id=waba)
        db.save_settings(st)
        return jsonify({"ok": True, "last4": token[-4:], "subscribed": sub == 200,
                        "registered": None if reg is None else reg == 200})

    # ---- Meta webhook: no session, always the Wolves store ----
    @app.route("/whatsapp/webhook", methods=["GET", "POST"])
    def wa_webhook():
        if request.method == "GET":
            want = os.environ.get("WA_VERIFY_TOKEN", "")
            if want and request.args.get("hub.mode") == "subscribe" and security.same(request.args.get("hub.verify_token"), want):
                return request.args.get("hub.challenge", ""), 200, {"Content-Type": "text/plain"}
            return "forbidden", 403
        secret = os.environ.get("META_APP_SECRET", "")
        sig = request.headers.get("X-Hub-Signature-256", "")
        good = "sha256=" + hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
        if not secret or not hmac.compare_digest(sig.encode(), good.encode()):
            return "forbidden", 403
        with db.use_academy(ACADEMY):
            apply_statuses(request.get_json(silent=True) or {})
        return "ok", 200


def apply_statuses(payload):
    """Status callbacks -> wa_send_items. Never moves backwards (read stays read); failed always wins."""
    con = db.get_db()
    try:
        for entry in payload.get("entry", []):
            for ch in entry.get("changes", []):
                for st in (ch.get("value") or {}).get("statuses", []):
                    mid, new = st.get("id"), st.get("status")
                    row = con.execute("SELECT id, status FROM wa_send_items WHERE provider_msg_id=?", (mid,)).fetchone() if mid else None
                    if not row:
                        continue
                    if new == "failed":
                        err = (st.get("errors") or [{}])[0]
                        con.execute("UPDATE wa_send_items SET status='failed', reason=?, updated_at=? WHERE id=?",
                                    (f"{err.get('code', '')}: {str(err.get('title', ''))[:120]}", _now(), row["id"]))
                    elif new in RANK and RANK[new] > RANK.get(row["status"], 0):
                        con.execute("UPDATE wa_send_items SET status=?, updated_at=? WHERE id=?", (new, _now(), row["id"]))
        con.commit()
    finally:
        con.close()
