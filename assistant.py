# -*- coding: utf-8 -*-
"""Wolfie, the academy helper.

NOT a real LLM. An Arabic/English normalization + intent-matching engine over
the SQLite DB. Returns structured replies the chat drawer renders (player names
become clickable rows with WhatsApp buttons). Bilingual: Jordanian Arabic + EN.
"""
import re
from datetime import date, timedelta

import database as db

_DIAC = re.compile(r"[ؗ-ًؚ-ْٰـ]")


def normalize(text):
    if not text:
        return ""
    t = text.strip().lower()
    t = _DIAC.sub("", t)
    t = t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    t = t.replace("ة", "ه").replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي")
    for ar, en in zip("٠١٢٣٤٥٦٧٨٩", "0123456789"):
        t = t.replace(ar, en)
    return re.sub(r"\s+", " ", t).strip()


def _has(text, *words):
    return any(w in text for w in words)


def _extract_int(text):
    m = re.search(r"\d+", text)
    return int(m.group()) if m else None


SUGGESTIONS = {
    "en": ["Who needs renewal?", "Who owes money?", "Cash in the box", "Salaries due",
           "Revenue this month", "Who was absent today?", "Frozen players", "Attendance rate"],
    "ar": ["مين بده تجديد؟", "مين عليه مصاري؟", "قديش بالصندوق؟", "رواتب مستحقة",
           "قديش دخل هالشهر؟", "مين غاب اليوم؟", "اللاعبين المجمدين", "نسبة الحضور"],
}


_NEEDS = [("api_pay",), ("api_pay",), ("api_pay",), ("api_pay",), ("api_pay",), ("attendance_page",),
          ("player_card",), ("attendance_page",)]          # one per SUGGESTIONS entry, same order
_HOW = {"en": [("How do I add a player?", "player_form"), ("How do I take attendance?", "attendance_page"),
               ("How many trials?", "staff_trials")],
        "ar": [("كيف أضيف لاعب؟", "player_form"), ("كيف آخذ الحضور؟", "attendance_page"), ("كم تجربة عنا؟", "staff_trials")]}


def suggestions(lang, can):
    lang = lang if lang in SUGGESTIONS else "en"
    out = [s for s, need in zip(SUGGESTIONS[lang], _NEEDS) if all(can(e) for e in need)]
    return (out + [q for q, ep in _HOW[lang] if can(ep)])[:8]


def _reply(text, rows=None, kind="text"):
    return {"kind": kind, "text": text, "rows": rows or []}


def _live(con):
    """Active players: a running package or frozen (same rule as the screens)."""
    import sys
    import feat_renewals
    return feat_renewals.standing(con, sys.modules[feat_renewals.HOST])["live"]


def _active_players(con):
    live = _live(con)
    return [p for p in con.execute("SELECT * FROM players ORDER BY full_name").fetchall() if p["id"] in live]


def _row(p, sub):
    return {"id": p["id"], "name": p["full_name"],
            "phone": p["guardian_phone"] or p["phone"], "sub": sub}


def _links(text, *links):
    return {"kind": "links", "text": text, "rows": [], "links": [{"label": l, "href": h} for l, h in links]}


def _denied(ar):
    return _reply("هاد مش ضمن صلاحيتك." if ar else "That is not part of your account.")


# (words, endpoint that must be allowed, answer en, answer ar, page, button en, button ar); first match wins
HOWTO = [
    (("expense", "مصروف", "مصاريف"), ("add", "record", "new", "ضيف", "سجل"), "money_expense",
     "Press Add expense, type the amount, choose the category, Save.", "اضغط إضافة مصروف، اكتب المبلغ، اختار النوع، واحفظ.",
     "/money/expense", "Add expense", "إضافة مصروف"),
    (("group", "مجموعه", "كروب", "جروب"), ("player", "لاعب"), "player_form",
     "Open the player, press Edit, pick the group, Save.", "افتح اللاعب، اضغط تعديل، اختار المجموعة، واحفظ.",
     "/players", "Players", "اللاعبين"),
    (("group", "مجموعه", "كروب", "جروب"), ("change", "move", "نقل", "غير", "انقل"), "player_form",
     "Open the player, press Edit, pick the new group, Save.", "افتح اللاعب، اضغط تعديل، اختار المجموعة، واحفظ.",
     "/players", "Players", "اللاعبين"),
    (("group", "مجموعه", "كروب", "جروب"), (), "groups_save",
     "Open Groups and fill the New group form, or type: create group Stars.",
     "افتح المجموعات وعبّي نموذج مجموعة جديدة، أو اكتب: اعمل كروب النجوم.", "/groups", "Groups", "المجموعات"),
    (("trial", "تجربه", "تجريب"), (), "intake_add",
     "Press Add trial, fill the three names and the phone, Save.", "اضغط إضافة تجربة، عبّي الاسم الثلاثي والرقم، واحفظ.",
     "/intake", "Add trial", "إضافة تجربة"),
    (("attendance", "present", "حضور", "غياب"), (), "attendance_page",
     "Open Attendance, pick the group and date, tap each player.", "افتح الحضور، اختار المجموعة والتاريخ، واضغط على كل لاعب.",
     "/attendance", "Attendance", "الحضور"),
    (("pay", "paid", "دفع", "دفعه", "قبض"), (), "api_pay",
     "Press Record payment, type the player's name, then the amount, Save.", "اضغط تسجيل دفعة، اكتب اسم اللاعب، بعدين المبلغ، واحفظ.",
     "/money/pay", "Record payment", "تسجيل دفعة"),
    (("renew", "subscription", "package", "تجديد", "اشتراك"), (), "api_renew",
     "Open the player and press Renew.", "افتح اللاعب واضغط تجديد.", "/renewals", "Renewals", "التجديدات"),
    (("freeze", "تجميد", "جمد"), (), "api_freeze",
     "Open the player and press Freeze.", "افتح اللاعب واضغط تجميد.", "/players", "Players", "اللاعبين"),
    (("coach", "coaches", "مدرب", "المدرب", "مدربين", "المدربين", "كابتن"), (), "coaches_page",
     "Open Coaches. Tap a coach for the link, PIN and hours; Add coach makes a new one.",
     "افتح المدربين. اضغط على المدرب للرابط والرقم السري والساعات، وإضافة مدرب لمدرب جديد.",
     "/coaches", "Coaches", "المدربين"),
    (("player", "لاعب"), (), "player_form",
     "Press New player, fill the form, Save.", "اضغط لاعب جديد، عبّي النموذج، واحفظ.",
     "/players/new", "New player", "لاعب جديد"),
    (("revenue", "money", "cliq", "bank", "expense", "دخل", "ايراد", "كليك", "بنك", "مصاريف"), (), "finance_page",
     "Finance shows income, costs and the CliQ bank fee. Payments shows what each transfer delivered to the bank.",
     "المالية فيها الدخل والمصاريف وعمولة كليك. الدفعات بتبين قديش وصل البنك من كل تحويل.",
     "/finance", "Finance", "المالية"),
    (("staff", "موظف"), (), "staff_admin",
     "Open Staff to add accounts and make setup links.", "افتح الموظفين لإضافة حسابات وعمل روابط الإعداد.",
     "/staff", "Staff", "الموظفين"),
    (("name", "password", "account", "اسمي", "الاسم", "كلمه السر", "حساب"), (), "staff_me",
     "Open Name and password to change either one.", "افتح الاسم وكلمة السر لتغيّرهم.",
     "/staff/me", "Name and password", "الاسم وكلمة السر"),
]

_CREATE_GROUP = re.compile(
    r"^\s*(?:please\s+)?(?:create|add|make|new)\s+(?:a\s+)?(?:new\s+)?group\s+(?:called\s+|named\s+)?(.{1,40}?)\s*$|"
    r"^\s*(?:اعمل|انشئ|أنشئ|انشأ|ضيف|أضف|اضف)\s+(?:لي\s+)?(?:مجموعة|مجموعه|كروب|جروب|قروب)\s+(?:جديدة\s+|جديده\s+)?(?:اسمها\s+|اسمه\s+)?(.{1,40}?)\s*$",
    re.I)


def ask(con, raw, lang="en", can=lambda endpoint: True):
    """Return {kind, text, rows, links?, confirm?}. Every answer is limited to what `can` allows the asker."""
    t = normalize(raw)
    ar = lang == "ar"
    st = db.get_settings()
    month = date.today().strftime("%Y-%m")
    money, players, att = can("api_pay"), can("player_card"), can("attendance_page")

    m = _CREATE_GROUP.match(raw or "")
    if m:
        if not can("groups_save"):
            return _denied(ar)
        name = " ".join((m.group(1) or m.group(2)).split())
        return {"kind": "confirm", "rows": [],
                "text": (f"أعمل مجموعة اسمها «{name}»؟" if ar else f'Create a group called "{name}"?'),
                "confirm": {"action": "create_group", "name": name, "label": "إنشاء" if ar else "Create"}}

    if _has(t, "how do", "how to", "how can", "where do", "where is", "كيف", "وين"):
        for words, extra, ep, en, arb, href, len_, lar in HOWTO:
            if _has(t, *words) and (not extra or _has(t, *extra)):
                if not can(ep):
                    return _denied(ar)
                return _links(arb if ar else en, (lar if ar else len_, href))

    if _has(t, "trial", "تجربه", "تجريب"):
        href = "/staff/trials" if can("staff_trials") else ("/trials" if can("trials_page") else None)
        if not href:
            return _denied(ar)
        import feat_wolves_ops as ops
        both = can("staff_trials") and can("intake_add")
        slugs = list(db.ACADEMIES) if both else [db.current_academy()]
        parts = []
        for slug in slugs:
            with db.use_academy(slug):
                c2 = db.get_db()
                try:
                    n = len(ops.trial_rows(c2))
                finally:
                    c2.close()
            info = db.ACADEMIES[slug]
            parts.append(f"{info['name_ar'] if ar else info['name_en']}: {n}")
        text = ("تجارب مفتوحة، " if ar else "Open trials. ") + "، ".join(parts) if ar else "Open trials. " + ", ".join(parts)
        return _links(text, ("التجارب" if ar else "Trials", href))

    if _has(t, "group", "مجموعه", "كروب", "جروب", "قروب"):
        if not (can("groups_page") or att):
            return _denied(ar)
        groups = con.execute("SELECT * FROM groups ORDER BY id").fetchall()
        hit = next((g for g in groups for n in (g["name_en"], g["name_ar"])
                    if n and re.search(r"(?<!\w)" + re.escape(normalize(n)) + r"(?!\w)", t)), None)
        if hit:
            n = con.execute("SELECT COUNT(*) c FROM players WHERE group_id=? AND status IN ('active','frozen','pending')",
                            (hit["id"],)).fetchone()["c"]
            gname = (hit["name_ar"] if ar else hit["name_en"]) or hit["name_ar"]
            when = db.slots_label(db.group_slots(hit), lang) or ("بدون مواعيد" if ar else "no training days set")
            return _reply(f"{gname}: {n} لاعب، {when}." if ar else f"{gname}: {n} players, {when}.")
        return _reply((f"عندنا {len(groups)} مجموعة. اكتب اسم المجموعة لتفاصيلها." if ar
                       else f"There are {len(groups)} groups. Name one for its details."))

    # a player word is required, and whole words only: "without", "sessions left" and money questions are not this
    if _has(t, "how many", "number of", "count", "كم", "عدد") and _has(t, "player", "لاعب") \
            and not _has(t, "session", "package", "حصص", "حصه", "اشتراك", "دخل", "مصاري") \
            and re.search(r"\b(left|quit|out|callback|call back)\b|طلع|ترك|انسحب|طالع|معاوده", t):
        if not (players or money):
            return _denied(ar)
        st_ = "callback" if _has(t, "callback", "call back") else "left"
        n = con.execute("SELECT COUNT(*) c FROM players WHERE status=?", (st_,)).fetchone()["c"]
        if st_ == "callback":
            return _reply(f"للمعاودة: {n}." if ar else f"Callback: {n}.")
        return _reply(f"اللي طلعوا: {n}." if ar else f"Players out: {n}.")

    # money owed (package balances + unpaid sessions)
    if _has(t, "owe", "owed", "debt", "unpaid", "not paid", "balance due", "عليه", "عليهم", "دين", "ديون",
            "ما دفع", "مش مدفوع"):
        if not money:
            return _denied(ar)
        owed = db.money_owed(con, st)
        if not owed["rows"]:
            return _reply("ما في حدا عليه اشي." if ar else "Nobody owes anything.")
        rows = []
        for r in owed["rows"]:
            bits = []
            if r["balance"]:
                bits.append((f"باقي {r['balance']:g} دينار" if ar else f"{r['balance']:g} JD balance"))
            if r["unpaid"]:
                bits.append((f"{r['unpaid']} حصص مش مدفوعة" if ar else f"{r['unpaid']} unpaid sessions"))
            rows.append({"id": r["id"], "name": r["name"], "phone": r["phone"], "sub": " · ".join(bits)})
        return _reply((f"إلكم {owed['total']:g} دينار عند {len(rows)} لاعب:" if ar
                       else f"{owed['total']:g} JD owed by {len(rows)} players:"), rows, kind="owed")

    # cash in the box
    if _has(t, "cash", "box", "in hand", "صندوق", "كاش", "معنا", "رصيد"):
        if not money:
            return _denied(ar)
        bal = db.cash_balance(con, st)
        return _reply((f"المفروض بالصندوق هلأ: {bal:g} دينار (الواصل ناقص كل المصاريف والرواتب المدفوعة)." if ar
                       else f"Cash that should be in the box: {bal:g} JD (received minus all costs and salaries paid)."))

    # salaries
    if _has(t, "salary", "salaries", "coach pay", "رواتب", "راتب", "معاش"):
        if not money:
            return _denied(ar)
        s = db.salaries_unpaid(con)
        if not s["rows"]:
            return _reply("كل الرواتب مدفوعة." if ar else "All salaries are paid.")
        lines = "\n".join(f"{r['name']} · {r['month']} · {r['left']:g}" for r in s["rows"])
        return _reply((f"رواتب مستحقة {s['total']:g} دينار:\n{lines}" if ar
                       else f"Salaries due: {s['total']:g} JD\n{lines}"))

    # frozen
    if _has(t, "frozen", "freeze", "مجمد", "مجمدين", "تجميد"):
        if not players:
            return _denied(ar)
        rows = con.execute("SELECT * FROM players WHERE status='frozen' ORDER BY full_name").fetchall()
        if not rows:
            return _reply("ما في لاعبين مجمدين." if ar else "No frozen players.")
        out = [_row(p, (f"مجمد من {p['frozen_at']}" if ar else f"frozen since {p['frozen_at']}")) for p in rows]
        return _reply((f"{len(rows)} لاعب مجمد:" if ar else f"{len(rows)} frozen players:"), out, kind="frozen")

    # revenue
    if _has(t, "revenue", "income", "money", "earn", "دخل", "ايراد", "مقبوضات", "فلوس", "قبض") \
            and not _has(t, "debt", "unpaid", "دين", "دفع"):
        if not money:
            return _denied(ar)
        if _has(t, "today", "اليوم"):
            v = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date=?",
                            (date.today().isoformat(),)).fetchone()["s"]
            return _reply((f"مقبوضات اليوم: {v:g} دينار." if ar else f"Revenue today: {v:g} JD."))
        v = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?",
                        (month + "%",)).fetchone()["s"]
        return _reply((f"إيراد هذا الشهر: {v:g} دينار." if ar else f"Revenue this month: {v:g} JD."))

    # best month
    if _has(t, "best month", "top month", "افضل شهر", "احسن شهر", "اعلى شهر"):
        if not money:
            return _denied(ar)
        r = con.execute("SELECT substr(date,1,7) m, SUM(amount) s FROM payments "
                        "GROUP BY m ORDER BY s DESC LIMIT 1").fetchone()
        if not r:
            return _reply("ما في بيانات إيراد بعد." if ar else "No revenue data yet.")
        return _reply((f"أفضل شهر: {r['m']} بمبلغ {r['s']:g} دينار." if ar
                       else f"Best month: {r['m']} with {r['s']:g} JD."))

    # attendance rate
    if _has(t, "attendance rate", "rate", "نسبه الحضور", "نسبة الحضور", "معدل الحضور"):
        if not (att or money):
            return _denied(ar)
        rate = db.month_attendance_rate(con, month)
        if rate is None:
            return _reply("ما في حضور مسجّل هالشهر." if ar else "No attendance logged this month.")
        return _reply((f"نسبة الحضور هذا الشهر: {rate}%." if ar
                       else f"Attendance rate this month: {rate}%."))

    # absent today
    if _has(t, "absent", "غاب", "غايب", "غياب"):
        if not att:
            return _denied(ar)
        d = date.today().isoformat()
        rows = con.execute(
            "SELECT p.* FROM attendance a JOIN players p ON p.id=a.player_id "
            "WHERE a.session_date=? AND a.status='absent' ORDER BY p.full_name", (d,)).fetchall()
        if not rows:
            return _reply("ما في غياب اليوم." if ar else "No absences today.")
        out = [_row(p, ("غائب اليوم" if ar else "absent today")) for p in rows]
        return _reply((f"{len(rows)} غابوا اليوم:" if ar else f"{len(rows)} absent today:"),
                      out, kind="absent")

    # present today
    if _has(t, "present today", "who came", "حضر اليوم", "مين حضر", "الحاضرين"):
        if not att:
            return _denied(ar)
        d = date.today().isoformat()
        n = con.execute("SELECT COUNT(*) c FROM attendance WHERE session_date=? AND status='present'",
                        (d,)).fetchone()["c"]
        return _reply((f"حضر اليوم: {n} لاعب." if ar else f"Present today: {n} players."))

    # active count
    if _has(t, "how many", "count", "number", "كم", "قديش", "عدد") \
            and _has(t, "player", "active", "لاعب", "فعال", "لاعبين"):
        if not (players or money):
            return _denied(ar)
        n = len(_live(con))
        return _reply((f"عدد اللاعبين الفعالين: {n}." if ar else f"Active players: {n}."))

    # unpaid
    if _has(t, "unpaid", "not paid", "debt", "owe", "ما دفع", "مدفوع", "دين", "بدون اشتراك"):
        if not money:
            return _denied(ar)
        rows = con.execute(
            "SELECT DISTINCT p.* FROM attendance a JOIN players p ON p.id=a.player_id "
            "WHERE a.unpaid=1 ORDER BY p.full_name").fetchall()
        if not rows:
            return _reply("ما في لاعبين غير مدفوعين." if ar else "No unpaid players.")
        out = [_row(p, ("غير مدفوع" if ar else "unpaid session")) for p in rows]
        return _reply((f"{len(rows)} لاعب غير مدفوع:" if ar else f"{len(rows)} unpaid players:"),
                      out, kind="unpaid")

    # renewal / expiring
    if _has(t, "renew", "expire", "expiring", "ending", "soon",
            "تجديد", "بينتهي", "بيخلص", "قرب", "خلص", "منتهي"):
        if not money:
            return _denied(ar)
        days = _extract_int(t) or 5
        rows = []
        for p in _active_players(con):
            sub = db.get_active_subscription(con, p["id"])
            if not sub:
                rows.append(_row(p, ("اشتراكه خالص" if ar else "no active subscription")))
            else:
                if date.fromisoformat(sub["start_date"]) > date.today():
                    continue  # renewed in advance
                left = sub["sessions_total"] - sub["sessions_used"]
                dleft = (date.fromisoformat(sub["expiry_date"]) - date.today()).days
                if left <= 2 or dleft <= days:
                    rows.append(_row(p, (f"ضل {left} حصص · {dleft} يوم" if ar
                                         else f"{left} left · {dleft}d")))
        if not rows:
            return _reply("ما في حدا بدو تجديد هلق." if ar else "Nobody needs renewal right now.")
        return _reply((f"{len(rows)} لاعب بدهم تجديد:" if ar else f"{len(rows)} players need renewal:"),
                      rows, kind="renewal")

    # birthdays
    if _has(t, "birthday", "عيد ميلاد", "مواليد", "اعياد"):
        if not players:
            return _denied(ar)
        mm = date.today().strftime("%m")
        rows = con.execute("SELECT * FROM players WHERE substr(birth_date,6,2)=? AND status='active' "
                           "ORDER BY substr(birth_date,9,2)", (mm,)).fetchall()
        if not rows:
            return _reply("ما في أعياد ميلاد هالشهر." if ar else "No birthdays this month.")
        out = [_row(p, (p["birth_date"][8:10] + "/" + p["birth_date"][5:7])) for p in rows]
        return _reply((f"{len(rows)} عيد ميلاد هالشهر:" if ar else f"{len(rows)} birthdays this month:"),
                      out, kind="birthday")

    # today summary
    if _has(t, "summary", "today", "what's up", "whats up", "status", "ملخص", "شو صار", "الوضع", "اليوم"):
        d = date.today().isoformat()
        present = con.execute("SELECT COUNT(*) c FROM attendance WHERE session_date=? AND status='present'",
                              (d,)).fetchone()["c"]
        rev = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?",
                          (month + "%",)).fetchone()["s"]
        if not money:
            if not att:
                return _denied(ar)
            return _reply(f"حضر اليوم: {present}" if ar else f"Present today: {present}")
        owed = db.money_owed(con, st)["total"]
        bal = db.cash_balance(con, st)
        if ar:
            return _reply(f"ملخص اليوم:\nحاضرين اليوم: {present}\nإيراد الشهر: {rev:g} دينار\n"
                          f"إلكم عند الناس: {owed:g} دينار\nبالصندوق: {bal:g} دينار")
        return _reply(f"Today's summary:\nPresent today: {present}\nRevenue this month: {rev:g} JD\n"
                      f"Owed to you: {owed:g} JD\nCash in the box: {bal:g} JD")

    # player lookup by name
    hit = _find_player(con, t) if players else None
    if hit:
        p = hit
        sub = db.get_active_subscription(con, p["id"])
        if sub:
            left = sub["sessions_total"] - sub["sessions_used"]
            dleft = (date.fromisoformat(sub["expiry_date"]) - date.today()).days
            line = (f"{p['full_name']}, ضل {left} حصص، بنتهي بعد {dleft} يوم." if ar
                    else f"{p['full_name']}, {left} sessions left, expires in {dleft}d.")
        else:
            line = (f"{p['full_name']}, ما عنده اشتراك فعال." if ar
                    else f"{p['full_name']}, no active subscription.")
        return _reply(line, [_row(p, "")], kind="player")

    return _reply(
        ("ما فهمت عليك تماماً. جرّب تسألني وحدة من هدول:" if ar
         else "I didn't quite get that. Try one of these:"))


def _find_player(con, norm_text):
    best = None
    for r in con.execute("SELECT * FROM players").fetchall():
        nm = normalize(r["full_name"])
        if not nm:
            continue
        toks = [x for x in nm.split() if len(x) >= 2]
        if nm in norm_text or any(x in norm_text for x in toks if len(x) >= 3):
            if best is None or len(nm) > len(normalize(best["full_name"])):
                best = r
    return best
