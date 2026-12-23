# -*- coding: utf-8 -*-
"""Security baseline shared by every route: academy selection from the signed session,
cross-site request refusal, login throttling, safe redirects, response headers.

The academy is taken ONLY from the signed session cookie, never from a query string,
header or form field (except the login form, which is validated against a whitelist)."""
import hmac
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import jsonify, redirect, request, session, url_for

import database as db

# the only endpoints an "intake" session may reach (everything else is refused)
INTAKE_ENDPOINTS = {"intake_page", "intake_add", "login", "logout", "static", "service_worker", "manifest",
                    "set_lang", "healthz", "intake_groups", "staff_setup"}
FAIL_LIMIT_IP = 5            # wrong codes per IP in the window
FAIL_LIMIT_ALL = 200          # wrong codes per academy in the window (rotating IPs)
WINDOW_MIN = 15


def client_ip():
    for h in ("X-Real-Ip", "X-Vercel-Forwarded-For"):
        v = request.headers.get(h)
        if v:
            return v.split(",")[0].strip()[:64]
    return (request.remote_addr or "?")[:64]


def safe_local(url, fallback="/"):
    """Only same-site relative paths survive; '//evil.com', 'http://x', backslashes do not."""
    url = (url or "").strip()
    import re
    if url.startswith("/") and not url.startswith("//") and "\\" not in url and not re.search(r"[\x00-\x20\x7f]", url):
        return url
    return fallback


def is_local_request():
    """The developer's own laptop only. Never on Vercel, never behind any proxy header."""
    if os.environ.get("VERCEL") or os.environ.get("WSA_NO_LOCAL_ADMIN"):
        return False
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return False
    for h in ("Cf-Connecting-Ip", "Cf-Ray", "X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "X-Real-Ip",
              "Via", "X-Vercel-Id"):
        if request.headers.get(h):
            return False
    return (request.host or "").split(":")[0] in ("127.0.0.1", "localhost", "::1")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def too_many_failures(academy, prefix="ip:"):
    """True while this IP (or the whole academy) has too many wrong codes in the window."""
    since = (datetime.now(timezone.utc) - timedelta(minutes=WINDOW_MIN)).strftime("%Y-%m-%dT%H:%M:%S")
    with db.use_academy(academy):
        con = db.get_db()
        try:
            ip_n = con.execute("SELECT COUNT(*) c FROM login_attempts WHERE key=? AND at>?",
                               (prefix + client_ip(), since)).fetchone()["c"]
            all_n = con.execute("SELECT COUNT(*) c FROM login_attempts WHERE key LIKE 'ip:%' AND at>?",
                                (since,)).fetchone()["c"]
        finally:
            con.close()
    return ip_n >= FAIL_LIMIT_IP or all_n >= FAIL_LIMIT_ALL


def record_failure(academy, key=None):
    with db.use_academy(academy):
        con = db.get_db()
        try:
            con.execute("INSERT INTO login_attempts (key, at) VALUES (?,?)", (key or "ip:" + client_ip(), _now()))
            con.execute("DELETE FROM login_attempts WHERE at<?",
                        ((datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S"),))
            con.commit()
        finally:
            con.close()


def same(a, b):
    return hmac.compare_digest(str(a or "").encode(), str(b or "").encode())


def intake_code_ok(code):
    want = os.environ.get("WSA_INTAKE_CODE", "")
    return bool(want) and same(code, want)


def init(app):
    secure = bool(os.environ.get("VERCEL"))
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=secure,
                      MAX_CONTENT_LENGTH=4 * 1024 * 1024,
                      MAX_FORM_MEMORY_SIZE=4 * 1024 * 1024)   # the import preview carries the file in a form field

    @app.before_request
    def _guard():
        # 1. academy comes from the signed session only
        slug = session.get("academy")
        db.set_academy(slug if slug in db.ACADEMIES else "amman")
        if session.get("staff_id"):                 # staff: academy from their account, then what their role allows
            import feat_staff
            denied = feat_staff.gate()
            if denied is not None:
                return denied
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            claimed = request.headers.get("X-Academy") or request.form.get("_academy")
            if claimed and session.get("academy") and claimed != session.get("academy"):
                return jsonify({"error": "academy_changed"}), 409   # a stale tab of the other academy
        # 2. refuse cross-site writes (browsers always send Sec-Fetch-Site or Origin on them)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            site = request.headers.get("Sec-Fetch-Site")
            origin = request.headers.get("Origin")
            if site and site not in ("same-origin", "none"):
                return _deny(403)
            if origin and urlparse(origin).netloc != request.host:
                return _deny(403)
        # 3. an intake session reaches the intake endpoints and nothing else
        if session.get("role") == "intake" and not is_local_request():
            if request.endpoint not in INTAKE_ENDPOINTS:
                return _deny(403, to="intake_page")
        return None

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
        if secure:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        ct = resp.headers.get("Content-Type", "")
        if (ct.startswith("application/json") or "spreadsheet" in ct or ct.startswith("text/csv")) \
                and request.endpoint not in ("manifest",):
            resp.headers["Cache-Control"] = "no-store"
        return resp


def _deny(code, to=None):
    if request.path.startswith("/api/") or request.method != "GET" or to is None:
        return jsonify({"error": "forbidden"}), code
    return redirect(url_for(to))


def attempt(academy, key=None):
    """Count this try first, then decide: parallel guesses cannot all pass a check-then-record gap."""
    record_failure(academy, key)
    return not too_many_failures_over(academy, key)


def too_many_failures_over(academy, key=None):
    """Like too_many_failures, but the try just recorded counts, so the limit is exceeded, not reached."""
    since = (datetime.now(timezone.utc) - timedelta(minutes=WINDOW_MIN)).strftime("%Y-%m-%dT%H:%M:%S")
    with db.use_academy(academy):
        con = db.get_db()
        try:
            key = key or "ip:" + client_ip()
            kind = next((k for k in ("intake:", "staffu:", "staff:", "recover:") if key.startswith(k)), "ip:")   # these never lock PIN logins
            ip_n = con.execute("SELECT COUNT(*) c FROM login_attempts WHERE key=? AND at>?",
                               (key, since)).fetchone()["c"]
            all_n = con.execute("SELECT COUNT(*) c FROM login_attempts WHERE key LIKE ? AND at>?",
                                (kind + "%", since)).fetchone()["c"]
        finally:
            con.close()
    limit = 20 if kind == "staffu:" else FAIL_LIMIT_IP     # per account: higher, so a stranger cannot easily lock someone out
    return ip_n > limit or all_n > FAIL_LIMIT_ALL


def clear(academy, key=None):
    with db.use_academy(academy):
        con = db.get_db()
        try:
            con.execute("DELETE FROM login_attempts WHERE key=?", (key or "ip:" + client_ip(),))
            con.commit()
        finally:
            con.close()
