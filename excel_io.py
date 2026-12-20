# -*- coding: utf-8 -*-
"""Excel export/import for Wolves Sports Academy Manager (openpyxl, Arabic-safe)."""
import csv
import io
import json
import os
import re
from datetime import date, datetime, timedelta

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
HEADER_FONT = Font(bold=True, color="FFFFFF")


def _sheet(wb, title, headers, rows, rtl=True):
    ws = wb.create_sheet(title)
    ws.sheet_view.rightToLeft = rtl
    ws.append(headers)
    for c in ws[1]:
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = Alignment(horizontal="center")
    for r in rows:   # text starting with = + - @ would run as a formula in Excel: force it to text
        ws.append([("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v for v in r])
    # auto column widths
    for i, h in enumerate(headers, 1):
        width = len(str(h)) + 4
        for r in rows[:200]:
            v = r[i - 1] if i - 1 < len(r) else ""
            width = max(width, min(len(str(v)) + 4, 45))
        ws.column_dimensions[get_column_letter(i)].width = width
    return ws


def export_all(con, active_count=None):
    """Return xlsx bytes with Players / Subscriptions / Payments / Attendance / Summary sheets."""
    wb = Workbook()
    wb.remove(wb.active)

    players = con.execute(
        "SELECT p.id, p.first_name, p.middle_name, p.last_name, p.birth_date, p.school, p.gender, p.phone, "
        "p.guardian_name, p.guardian_phone, p.parent2_name, p.parent2_phone, "
        "g.name_ar AS grp, p.join_date, p.status, p.notes FROM players p LEFT JOIN groups g ON g.id=p.group_id "
        "ORDER BY p.school, p.full_name"
    ).fetchall()
    _sheet(wb, "Players اللاعبين",
           ["ID", "الاسم الأول", "اسم الأب", "اسم العائلة", "تاريخ الميلاد", "المدرسة", "الجنس", "الهاتف",
            "الأب", "هاتف الأب", "الأم", "هاتف الأم", "المجموعة", "تاريخ الانضمام", "الحالة", "ملاحظات"],
           [tuple(r) for r in players])

    subs = con.execute(
        "SELECT s.id, p.full_name, s.start_date, s.sessions_total, s.sessions_used, s.price, s.expiry_date, s.status "
        "FROM subscriptions s JOIN players p ON p.id=s.player_id ORDER BY s.start_date DESC"
    ).fetchall()
    _sheet(wb, "Subscriptions الاشتراكات",
           ["ID", "اللاعب", "تاريخ البداية", "الحصص الكلية", "الحصص المستخدمة", "السعر", "تاريخ الانتهاء", "الحالة"],
           [tuple(r) for r in subs])

    pays = con.execute(
        "SELECT pm.receipt_no, p.full_name, pm.amount, pm.date, pm.method, pm.note "
        "FROM payments pm JOIN players p ON p.id=pm.player_id ORDER BY pm.date DESC"
    ).fetchall()
    _sheet(wb, "Payments الدفعات",
           ["رقم الإيصال", "اللاعب", "المبلغ (دينار)", "التاريخ", "طريقة الدفع", "ملاحظة"],
           [tuple(r) for r in pays])

    att = con.execute(
        "SELECT a.session_date, p.full_name, g.name_ar, a.status, a.unpaid, a.marked_by "
        "FROM attendance a JOIN players p ON p.id=a.player_id LEFT JOIN groups g ON g.id=a.group_id "
        "ORDER BY a.session_date DESC"
    ).fetchall()
    _sheet(wb, "Attendance الحضور",
           ["التاريخ", "اللاعب", "المجموعة", "الحالة", "غير مدفوع", "سجّله"],
           [(r[0], r[1], r[2], {"present": "حاضر", "absent": "غائب", "excused": "معذور"}.get(r[3], r[3]),
             "نعم" if r[4] else "", r[5]) for r in att])

    # expenses — where the money went
    try:
        exp = con.execute(
            "SELECT date, COALESCE(NULLIF(category,''),'other') c, amount, note FROM expenses "
            "ORDER BY date DESC").fetchall()
    except Exception:
        exp = []
    _sheet(wb, "Expenses المصاريف",
           ["التاريخ / Date", "البند / Category", "المبلغ / Amount (JD)", "الوصف / Description"],
           [tuple(r) for r in exp])

    # coaches & salaries
    try:
        coaches = con.execute(
            "SELECT name, phone, salary_type, salary_amount, active FROM coaches ORDER BY name").fetchall()
    except Exception:
        coaches = []
    _sheet(wb, "Coaches المدربين",
           ["الاسم / Name", "الهاتف / Phone", "نوع الراتب / Salary type", "الراتب / Amount", "فعال / Active"],
           [(r[0], r[1], r[2], r[3], "نعم" if r[4] else "لا") for r in coaches])

    month = date.today().strftime("%Y-%m")
    revenue = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE date LIKE ?",
                          (month + "%",)).fetchone()["s"]
    try:
        other_exp = con.execute("SELECT COALESCE(SUM(amount),0) s FROM expenses WHERE date LIKE ?",
                                (month + "%",)).fetchone()["s"]
    except Exception:
        other_exp = 0
    kpis = [
        ("اللاعبين الفعالين / Active players", active_count),
        ("إيراد هذا الشهر / Revenue this month (JD)", revenue),
        ("مصاريف هذا الشهر / Expenses this month (JD)", other_exp),
        ("اشتراكات فعالة / Active subscriptions",
         con.execute("SELECT COUNT(*) c FROM subscriptions WHERE status='active'").fetchone()["c"]),
        ("حصص غير مدفوعة / Unpaid sessions",
         con.execute("SELECT COUNT(*) c FROM attendance WHERE unpaid=1").fetchone()["c"]),
        ("تاريخ التصدير / Exported at", datetime.now().strftime("%Y-%m-%d %H:%M")),
    ]
    _sheet(wb, "Summary الملخص", ["البند / Item", "القيمة / Value"], kpis)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


PLAYER_TEMPLATE_HEADERS = ["Full name / الاسم الكامل*", "Birth date / تاريخ الميلاد (YYYY-MM-DD)",
                           "Gender / الجنس (M/F)", "School / المدرسة", "Player phone / هاتف اللاعب",
                           "Father name / اسم الأب", "Father phone / هاتف الأب",
                           "Mother name / اسم الأم", "Mother phone / هاتف الأم",
                           "Group / المجموعة", "Notes / ملاحظات"]
EXAMPLE_MARK = "احذف هذا الصف"

# Column order used when a file has no header row (older templates / plain lists)
DEFAULT_COLS = ["name", "birth", "gender", "phone", "guardian_name", "guardian_phone", "group", "notes"]


def players_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "Players"
    ws.sheet_view.rightToLeft = True
    ws.append(PLAYER_TEMPLATE_HEADERS)
    for c in ws[1]:
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
    ws.append(["عمر خالد", "2013-05-01", "M", "Amman Baccalaureate School", "", "خالد أحمد", "0791234567",
               "سارة محمود", "0781234567", "", "Example / مثال - " + EXAMPLE_MARK])
    for i in range(1, len(PLAYER_TEMPLATE_HEADERS) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 26
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_EXACT = {"/": "gender", "in/out": "status", "status": "status", "الحالة": "status"}
MAX_ROWS = 5000
_OUT = ("out", "left", "خارج", "مغادر", "منسحب")
# compared with spaces, hyphens and underscores removed (see plan_players)
_CB = ("cb", "callback", "كولباك")                      # saved as status Callback; Out and Callback both count as not active
_FRZ = ("frz", "frozen", "freeze", "مجمد", "مجمّد")     # saved as Frozen, with an open freeze like the Freeze button
_TRIAL = ("tryout", "trial", "تجريبي")                            # a trial (Wolves): status active + lead 'trial', how the app marks one
_NOT_ACTIVE = ("left", "callback")                      # "left" is stored, shown as Out
_IN = ("in", "active", "داخل", "مستمر", "فعال", "فعّال", "نشط")      # blank = the column has no answer for this row: left as active, as before


_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\ufeff]")      # marks WhatsApp/Word paste into Arabic text
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")   # Arabic-Indic and Persian digits


def _clean(s):
    return " ".join(_INVISIBLE.sub("", str(s if s is not None else "")).split())


def _field_for(header):
    """Which player field a header cell means (English or Arabic), or None."""
    h = _clean(header).lower()
    if h.replace(" ", "") in _EXACT:
        return _EXACT[h.replace(" ", "")]
    kw = lambda *ks: any(k in h for k in ks)
    if kw("nationality", "الجنسية"):
        return None
    phone = kw("phone", "mobile", "هاتف", "موبايل", "رقم")
    if kw("ولي", "father", "guardian", "parent", "الأب", "الاب") and not kw("parent 2"):
        return "guardian_phone" if phone else "guardian_name"
    if kw("mother", "الأم", "الام", "parent 2"):
        return "parent2_phone" if phone else "parent2_name"
    if phone and kw("family", "عائل"):          # "Family Phone#"; a bare "Family Name" is a surname
        return "guardian_phone"
    if kw("school", "مدرس"):
        return "school"
    if kw("birth", "dob", "brdy", "bday", "ميلاد"):
        return "birth"
    if re.search(r"\bage\b", h) or "العمر" in h:
        return "age"
    if kw("gender", "sex", "الجنس"):
        return "gender"
    if kw("group", "مجموع"):
        return "group"
    if kw("note", "ملاحظ"):
        return "notes"
    if phone:
        return "phone"
    if "name" in h or re.search(r"(?<!\w)(ال)?اسم(?!\w)", h):
        return "name"
    return None


_NAME_WORDS = {"name", "names", "player", "players", "اسم", "الاسم", "الاسماء", "الأسماء", "لاعب", "اللاعب"}


def _is_name_label(cell):
    """A short cell made of name words ("Name", "First Name", "Student Name", "اسم اللاعب")."""
    words = re.split(r"\W+", _clean(cell).lower())
    return 0 < len([w for w in words if w]) <= 3 and any(w in _NAME_WORDS for w in words)


def _header_map(row):
    """{field: column} when the row is a header row, else None. It needs a name column plus a second
    recognised column (or a column that is just "Name"), so a title row or a list of names is not one."""
    cols = {}
    for i, cell in enumerate(row):
        f = _field_for(cell)
        if f and f not in cols:
            cols[f] = i
    if "name" not in cols:
        return None
    return cols if len(cols) >= 2 or _is_name_label(row[cols["name"]]) else None


def _phone(v):
    """Jordanian mobiles in any common form -> 07XXXXXXXX: Excel drops the leading 0
    (791234567), contact exports add the country code (+962 79 123 4567)."""
    v = (v or "").strip().translate(_DIGITS)
    if v.endswith(".0"):
        v = v[:-2]
    digits = re.sub(r"\D", "", v)
    m = re.fullmatch(r"(?:00962|962)?0?(7\d{8})", digits)
    return "0" + m.group(1) if m else v


def _ymd(y, mo, d):
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return ""


def _year(s):
    y = int(s)
    return y if len(s) == 4 else y + (2000 if y <= date.today().year % 100 else 1900)


def _date(v):
    """YYYY-MM-DD from an ISO date, an Excel serial, D/M/YYYY (as written in Jordan), M/D/YY (the
    academy sheet's "BRDY MM/DD/YY"), or 25-Apr-13 / 25 April 2013. '' when unreadable."""
    v = _clean(v).translate(_DIGITS)
    if re.fullmatch(r"\d{5}(\.0)?", v):     # a General-formatted Excel cell holds the day number
        n = int(float(v))
        return (date(1899, 12, 30) + timedelta(days=n)).isoformat() if 10000 < n < 60000 else ""
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T].*)?", v)
    if m:
        return _ymd(*(int(x) for x in m.groups()))
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})", v)
    if m:
        a, b, y = int(m[1]), int(m[2]), _year(m[3])
        for d, mo in ((a, b), (b, a)) if len(m[3]) == 4 else ((b, a), (a, b)):   # (day, month)
            if _ymd(y, mo, d):
                return _ymd(y, mo, d)
        return ""
    m = re.fullmatch(r"(\d{1,2})[ /.-]+([A-Za-z]{3,9})\.?[ /.,-]+(\d{4}|\d{2})", v)
    if m and m[2][:3].lower() in _MONTHS:
        return _ymd(_year(m[3]), _MONTHS[m[2][:3].lower()], int(m[1]))
    m = re.fullmatch(r"([A-Za-z]{3,9})\.?[ /.-]+(\d{1,2}),?[ /.-]+(\d{4}|\d{2})", v)
    if m and m[1][:3].lower() in _MONTHS:
        return _ymd(_year(m[3]), _MONTHS[m[1][:3].lower()], int(m[2]))
    return ""


def _norm_cell(v):
    if isinstance(v, (datetime, date)):
        return v.strftime("%Y-%m-%d")
    return str(v).strip() if v is not None else ""


def _read_rows(file_storage, filename, meta):
    """[(row number in the file, [cells])] from .xlsx / .csv / .tsv / .txt. Blank rows are dropped.
    meta gets the sheet read and the sheets left unread."""
    filename = (filename or getattr(file_storage, "filename", "") or "").lower()
    stream = getattr(file_storage, "stream", file_storage)
    magic = b""
    try:   # sniff the leading bytes so a raw BytesIO (no filename) is still detected
        pos = stream.tell()
        head = stream.read(4)
        stream.seek(pos)
        magic = head if isinstance(head, bytes) else head.encode("utf-8", "replace")
    except Exception:
        pass
    if filename.endswith(".xlsx") or magic[:2] == b"PK":
        wb = load_workbook(stream, data_only=True)
        ws = wb.active
        meta["sheet"] = ws.title
        meta["other_sheets"] = [s for s in wb.sheetnames if s != ws.title]
        raw, real = [], 0
        for r in ws.iter_rows(values_only=True):
            raw.append([_norm_cell(c) for c in r])
            real += any(raw[-1])
            if real > MAX_ROWS + 10:
                raise ValueError(f"more than {MAX_ROWS} rows: split the file")
    else:
        text = stream.read()
        if isinstance(text, bytes):
            try:
                text = text.decode("utf-8-sig")                 # Excel's CSV adds a BOM
            except UnicodeDecodeError:
                text = text.decode("cp1256", errors="replace")  # Excel's "CSV" in Arabic Windows
        if filename.endswith(".txt"):
            raw = [[ln.strip()] for ln in text.splitlines()]
        else:
            head = "\n".join(text.lstrip().split("\n")[:5])
            delim = "\t" if filename.endswith(".tsv") else max(",;\t", key=head.count)
            raw = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delim)]
    out = [(n, r) for n, r in enumerate(raw, start=1) if any(c.strip() for c in r)]
    if len(out) > MAX_ROWS + 10:
        raise ValueError(f"more than {MAX_ROWS} rows: split the file")
    return out


def _academy_groups(con):
    """{normalised name: id} for every group of the current academy, Arabic and English names."""
    out = {}
    for r in con.execute("SELECT id, name_ar, name_en FROM groups").fetchall():
        for nm in (r["name_ar"], r["name_en"]):
            if _clean(nm):
                out[_clean(nm).lower()] = r["id"]
    return out


def plan_players(con, file_storage, filename=None, guess=None):
    """Read a players file and say what an import WOULD do. Writes nothing.

    Columns are matched by header (English or Arabic), in any order; columns we have no field
    for are kept in the notes as "Header: value". A group named in the file that does not exist
    yet is created, never guessed; a blank group is guessed from age only when `guess` is given.
    """
    from database import academy_info, norm_name
    from team_names import canon
    private = academy_info()["model"] == "private"
    meta = {"sheet": "", "other_sheets": []}
    rows = _read_rows(file_storage, filename, meta)
    cols, header, extras, skipped_above = None, None, [], 0
    cands = [(len(m), -i, i, m) for i, (_, r) in enumerate(rows[:6]) for m in [_header_map(r)] if m]
    if cands:
        _, _, i, cols = max(cands)    # the row that maps the most columns (not a title row above it)
        header, rows = rows[i][1], rows[i + 1:]
        skipped_above = i
    else:
        cols = {f: n for n, f in enumerate(DEFAULT_COLS)}
    if header:
        extras = [(i, _clean(c)) for i, c in enumerate(header) if _clean(c) and i not in cols.values()]
    colmap = [(_clean(header[i]), f) for f, i in cols.items()] if header else []
    # Wolves: a "Team" / "Club" column also sets the player's team (the "Team: x" note is kept too)
    team_i = next((i for i, lbl in extras if private and lbl.lower() in ("team", "club", "team name", "فريق", "الفريق", "نادي", "النادي")), None)
    gmap = _academy_groups(con)
    names, left_names = set(), set()   # a rejoining player may match a left one; two OUT rows may not match
    for r in con.execute("SELECT full_name, status, notes FROM players").fetchall():
        # a row an earlier import of this sheet left behind (its "IN/OUT: word" note) counts as already there, whatever its
        # status, so importing the sheet again never adds a second copy
        again = r["status"] in _NOT_ACTIVE and "IN/OUT:" not in (r["notes"] or "")
        (left_names if again else names).add(norm_name(r["full_name"]))
    plan = {"sheet": meta["sheet"], "other_sheets": meta["other_sheets"], "colmap": colmap,
            "extras": [lbl for _, lbl in extras], "rows": [], "skipped": [], "warnings": [],
            "new_groups": {}, "n_nogroup": 0, "n_nogender": 0, "n_short": 0}
    warn = lambda n, name, msg: plan["warnings"].append((n, name, msg))
    if skipped_above:
        warn(1, "", f"{skipped_above} row(s) above the header were ignored")
    for n, row in rows:
        g = lambda f: (row[cols[f]].strip() if f in cols and len(row) > cols[f] else "")
        name = _clean(g("name"))
        if any(EXAMPLE_MARK in c for c in row):
            continue
        if not name:
            warn(n, "", "no name, row skipped")
            continue
        hdr_name = _clean(header[cols["name"]]).lower() if header else ""
        if not re.search(r"[^\W\d_]", name) or name.lower() in (hdr_name, "المجموع") or re.match(r"(sub)?totals?\b", name.lower()):
            warn(n, name, "not a player name, row skipped")
            continue
        st = _clean(g("status")).lower().rstrip(".:*?!✓✔ ")
        # in a column headed IN/OUT: IN = Active, OUT = Out, CB = Callback, FRZ = Frozen, Tryout = a trial (Wolves), any other
        # word = Out; the original word is kept in the notes. A bare "Status" column often holds other things (paid, yes),
        # so there an unknown word stays active. No such column, or a blank cell = active.
        sk = re.sub(r"[\s_-]+", "", st)
        trial = private and sk in _TRIAL
        odd = bool(st) and st not in _OUT and st not in _IN and sk not in _CB and sk not in _FRZ and not trial
        strict = bool(header) and "status" in cols and _clean(header[cols["status"]]).lower().replace(" ", "") == "in/out"
        odd_left = odd and strict
        status = ("left" if st in _OUT or odd_left else "callback" if sk in _CB else "frozen" if sk in _FRZ else "active")
        key = norm_name(name)
        if key in names or (status in _NOT_ACTIVE and key in left_names):
            plan["skipped"].append((n, name))
            continue
        if status not in _NOT_ACTIVE and key in left_names:
            warn(n, name, "matches a player who left or is on callback: imported as a new player")
        raw_birth = g("birth")
        birth = _date(raw_birth)
        age = g("age").translate(_DIGITS).split(".")[0]
        if raw_birth and not birth:
            warn(n, name, f"birth date '{raw_birth}' not understood")
        if not birth and age.isdecimal():
            birth = f"{date.today().year - int(age)}-01-01"
        gd = g("gender").upper()
        if gd.startswith("F") or any(k in gd for k in ("أنثى", "انثى", "بنت")):
            gender = "F"
        else:
            gender = "M"
            if not gd.startswith("M") and "ذكر" not in gd:
                plan["n_nogender"] += 1
        if odd:
            warn(n, name, f"IN/OUT '{g('status')}' not understood, saved as " + ("Out (kept in notes)" if strict else "active"))
        phones = {f: _phone(g(f)) for f in ("phone", "guardian_phone", "parent2_phone")}
        for f, p in phones.items():
            if p and not re.fullmatch(r"07\d{8}", p):
                warn(n, name, f"phone '{p}' is not a Jordan mobile, kept as written")
        gname, group_id, group_new = _clean(g("group")), None, ""
        if gname:
            gk = gname.lower()
            group_id = gmap.get(gk)
            if group_id is None:
                group_new = gk
                plan["new_groups"].setdefault(gk, gname)
        else:
            plan["n_nogroup"] += 1
            if guess:
                group_id = guess(con, birth, gender)
        notes = " | ".join(([g("notes")] if g("notes") else []) + ([f"IN/OUT: {_clean(g('status'))}"] if strict and st and st not in _IN and st not in _OUT else []) +
                           [f"{lbl}: {row[i].strip()}" for i, lbl in extras if i < len(row) and row[i].strip()])
        parts = name.split()
        plan["n_short"] += len(parts) < 3          # a count in the preview, not a rejection: real sheets have "Jana Dabbas"
        plan["rows"].append({
            "n": n, "name": name, "first": parts[0], "middle": " ".join(parts[1:-1]),
            "last": parts[-1] if len(parts) > 1 else "", "birth": birth, "gender": gender,
            "school": g("school"), "phone": phones["phone"], "guardian_name": g("guardian_name"),
            "guardian_phone": phones["guardian_phone"], "parent2_name": g("parent2_name"),
            "parent2_phone": phones["parent2_phone"], "group_id": group_id, "group_new": group_new,
            "notes": notes, "status": status, "group_label": gname, "lead": "trial" if trial else "",
            "team": canon(row[team_i]) if team_i is not None and team_i < len(row) else ""})
        (left_names if status in _NOT_ACTIVE else names).add(key)
    return plan


def commit_players(con, plan):
    """Save a plan: its new groups, then its players, all or nothing. -> (players, groups created)."""
    from database import atomic
    made = {}
    with atomic(con):
        for gk, gname in plan["new_groups"].items():
            made[gk] = con.execute("INSERT INTO groups (name_ar,name_en) VALUES (?,?)", (gname, gname)).lastrowid
        today = date.today().isoformat()
        from database import team_id
        for r in plan["rows"]:
            pid = con.execute(
                "INSERT INTO players (full_name,first_name,middle_name,last_name,birth_date,gender,school,phone,"
                "guardian_name,guardian_phone,parent2_name,parent2_phone,group_id,join_date,notes,status,lead,frozen_at,team_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["name"], r["first"], r["middle"], r["last"], r["birth"], r["gender"], r["school"], r["phone"],
                 r["guardian_name"], r["guardian_phone"], r["parent2_name"], r["parent2_phone"],
                 r["group_id"] or made.get(r["group_new"]), today, r["notes"], r["status"], r.get("lead", ""),
                 today if r["status"] == "frozen" else None, team_id(con, r.get("team")))).lastrowid
            if r["status"] == "frozen":     # same as the Freeze button: an open freeze from today, so the calendar and the daily sync agree
                con.execute("INSERT INTO player_freezes (player_id, start_date) VALUES (?,?)", (pid, today))
    return len(plan["rows"]), len(made)


def import_players(con, file_storage, suggest_group_fn=None, filename=None):
    """Plan + save in one go. Returns (imported, skipped, errors)."""
    plan = plan_players(con, file_storage, filename, guess=suggest_group_fn)
    imported, _ = commit_players(con, plan)
    return imported, len(plan["skipped"]), []


_GROUP_KEYS = (("min_age", ("min", "من عمر", "أدنى", "ادنى")), ("max_age", ("max", "إلى عمر", "الى عمر", "أقصى", "اقصى")),
               ("gender", ("gender", "sex", "الجنس")), ("days", ("day", "أيام", "ايام")),
               ("time", ("time", "وقت", "موعد")), ("link", ("link", "whatsapp", "واتس", "رابط")),
               ("name", ("name", "group", "اسم", "مجموع", "team", "فريق", "فئة")))


def _group_field(header):
    h = _clean(header).lower()
    for f, keys in _GROUP_KEYS:
        if any(k in h for k in keys):
            return f
    return None


_GROUP_LABELS = ("name", "group", "group name", "groups", "الاسم", "اسم", "المجموعة", "اسم المجموعة", "المجموعات")
_WA_LINK = re.compile(r"^https://(chat\.whatsapp\.com|wa\.me)/[\w/?=&.-]+$")


def plan_groups(con, file_storage, filename=None):
    """Read a groups file: name required, everything else optional, existing names skipped."""
    from database import parse_days_text, slots_label
    meta = {"sheet": "", "other_sheets": []}
    rows = _read_rows(file_storage, filename, meta)
    cands = []
    for i, (_, r) in enumerate(rows[:6]):
        m = {}
        for j, c in enumerate(r):
            f = _group_field(c)
            if f and f not in m:
                m[f] = j
        if "name" in m and (len(m) >= 2 or _clean(r[m["name"]]).lower() in _GROUP_LABELS):
            cands.append((len(m), -i, i, m))
    if cands:
        _, _, i, cols = max(cands)
        header, rows = rows[i][1], rows[i + 1:]
    else:
        header, cols = None, {"name": 0}   # a plain list of names
    existing = _academy_groups(con)
    plan = {"sheet": meta["sheet"], "other_sheets": meta["other_sheets"],
            "colmap": [(_clean(header[i]), f) for f, i in cols.items()] if header else [],
            "extras": [], "rows": [], "skipped": [], "warnings": []}
    for n, row in rows:
        g = lambda f: (row[cols[f]].strip() if f in cols and len(row) > cols[f] else "")
        name = _clean(g("name"))
        if not name:
            plan["warnings"].append((n, "", "no name, row skipped"))
            continue
        if name.lower() in existing:
            plan["skipped"].append((n, name))
            continue
        existing[name.lower()] = 0
        ages = []
        for f, dflt in (("min_age", 0), ("max_age", 99)):
            v = g(f).translate(_DIGITS).split(".")[0]
            if v and not v.isdecimal():
                plan["warnings"].append((n, name, f"age '{g(f)}' not understood, using {dflt}"))
            ages.append(int(v) if v.isdecimal() else dflt)
        gd = g("gender").upper()
        gender = "F" if gd.startswith("F") or "إناث" in gd or "بنات" in gd else \
                 "M" if gd.startswith("M") or "ذكور" in gd or "أولاد" in gd else "mixed"
        link = g("link")
        if link and not _WA_LINK.match(link):
            plan["warnings"].append((n, name, "link is not an https WhatsApp link, left blank"))
            link = ""
        slots = parse_days_text(g("days"), g("time")[:20])
        if g("days") and not slots:
            plan["warnings"].append((n, name, f"days '{g('days')}' not understood, group follows the academy days"))
        plan["rows"].append({"n": n, "name": name, "min_age": ages[0], "max_age": ages[1], "gender": gender,
                             "days": "/".join(s["day"][:3] for s in slots), "time": slots_label(slots) if slots else g("time"),
                             "link": link[:300], "slots": json.dumps(slots)})
    return plan


def commit_groups(con, plan):
    from database import atomic
    with atomic(con):
        for r in plan["rows"]:
            con.execute("INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot,wa_link,slots) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (r["name"], r["name"], r["min_age"], r["max_age"], r["gender"], r["days"], r["time"],
                         r["link"], r["slots"]))
    return len(plan["rows"])


def weekly_auto_export(con, exports_dir, stem="academy-export-"):
    """Write a dated full export to /exports if none exists in the last 7 days (per academy: its own `stem`)."""
    os.makedirs(exports_dir, exist_ok=True)
    existing = sorted(f for f in os.listdir(exports_dir) if f.startswith(stem))
    if existing:
        last = existing[-1][len(stem):len(stem) + 10]
        try:
            if (date.today() - date.fromisoformat(last)).days < 7:
                return None
        except ValueError:
            pass
    path = os.path.join(exports_dir, f"{stem}{date.today().isoformat()}.xlsx")
    with open(path, "wb") as f:
        f.write(export_all(con))
    return path
