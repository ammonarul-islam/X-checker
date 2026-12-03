# TikTok Checker — Standalone Backend (Flask API)
# Checks TikTok usernames ONLY, through one logged-in TikTok account.
# The user logs in once (with their own TikTok session cookies, pasted
# by themselves — never a password), the session is saved next to this
# script, and every check runs through that session until it is banned
# or the user logs out.
#
# Why a session: TikTok serves a captcha/block page to datacentre and
# mobile IPs, so anonymous profile checks come back UNKNOWN. A real
# logged-in session makes TikTok treat the requests as a normal user.
# Without a session the backend still works in public mode, exactly
# like the Social Checker TikTok check (rehydration JSON first,
# oEmbed only as a fallback).
#
# TikTok check logic (reused from the Social Checker backend):
#   profile page's __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON
#   (webapp.user-detail.statusCode — TikTok's own codes: 0 = OK,
#   10221 = USER_BAN, 10202 = page not found); with a session,
#   TikTok's own user search API is tried as an extra fallback
#   (exact uniqueId match -> LIVE; a miss stays UNKNOWN, never
#   NOT_FOUND/SUSPENDED — the search index may lag).
#
# Install: pip install flask requests
# Run: python tiktok_backend.py  -> http://localhost:5002
# Termux: python tiktok_backend.py  (separate session from the
# other backends; this one is port 5002, so it never clashes with
# backend.py / backend1.py on 5000 or the Telegram backend on 5001).
#
# Session storage: tiktok_session.json next to this script:
#   {"cookies": "...", "username": "...", "saved_at": "..."}
# NEVER commit tiktok_session.json anywhere — the cookie is as
# sensitive as a password. The cookie value is NEVER logged or
# returned by any endpoint.
import time
import re
import json
import os
import requests
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify

app = Flask(__name__)

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Max-Age": "86400",
    # Required for Private Network Access: the HTTPS page calls the
    # phone's local backend (127.0.0.1), so the browser sends a
    # preflight with Access-Control-Request-Private-Network and blocks
    # the real request unless this header is present in the reply.
    "Access-Control-Allow-Private-Network": "true",
}


def _cors_response(resp):
    for k, v in CORS_HEADERS.items():
        resp.headers[k] = v
    return resp


@app.before_request
def handle_preflight():
    if request.method == "OPTIONS":
        return _cors_response(jsonify({})), 204


@app.after_request
def add_cors(resp):
    return _cors_response(resp)


@app.errorhandler(404)
def not_found(e):
    return _cors_response(jsonify({"error": "not found"})), 404


@app.errorhandler(405)
def method_not_allowed(e):
    return _cors_response(jsonify({"error": "method not allowed"})), 405


@app.errorhandler(500)
def server_error(e):
    return _cors_response(
        jsonify({"username": "", "status": "ERROR", "detail": "server error"})
    ), 500


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Browser-like headers for TikTok requests (the profile page and the
# search API both expect a normal browser, not a bare script).
TT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
}


# ---------------- Session (login once, saved to disk) ----------------

def _session_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "tiktok_session.json")


def _normalize_cookies(raw):
    """Accept a pasted Cookie header value: one line, several lines,
    or with a leading 'Cookie:' label. Returns the joined value."""
    if not raw:
        return ""
    parts = [ln.strip() for ln in str(raw).splitlines() if ln.strip()]
    value = "; ".join(parts)
    if value.lower().startswith("cookie:"):
        value = value[len("cookie:"):].strip()
    return value


def _load_session():
    """Read the saved session file. Returns a dict or None."""
    try:
        with open(_session_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        cookies = _normalize_cookies(data.get("cookies") or "")
        if not cookies:
            return None
        return {"cookies": cookies,
                "username": data.get("username"),
                "saved_at": data.get("saved_at")}
    except Exception:
        return None


def _save_session(cookies, username):
    data = {"cookies": cookies, "username": username,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = _session_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, _session_path())
    return data


def _clear_session_file():
    try:
        os.remove(_session_path())
    except Exception:
        pass


SESSION = _load_session()
TIKTOK_COOKIES = SESSION["cookies"] if SESSION else None
print("TikTok session: loaded%s" % (
    " as @%s" % SESSION["username"] if SESSION and SESSION.get("username")
    else "") if TIKTOK_COOKIES
    else "TikTok session: not found — public checks only", flush=True)


def _tiktok_headers(cookies=None):
    """Headers for TikTok requests. Without a session this is exactly
    the public request (HEADERS, no Cookie). With a session it is
    browser-like (Referer) plus the Cookie."""
    use = cookies if cookies is not None else TIKTOK_COOKIES
    if not use:
        return HEADERS
    h = dict(TT_HEADERS)
    h["Cookie"] = use
    return h


def _mode():
    return "session" if TIKTOK_COOKIES else "public"

# ---------------- TikTok check (reused logic) ----------------

def check_tiktok_oembed(username):
    """oEmbed fallback, used ONLY when the profile page carries no
    rehydration JSON (captcha/shell page). Only a 200 with an author
    is a verdict (LIVE); anything else is UNKNOWN — a 400 cannot
    tell a banned account from a nonexistent one, and a blocked
    live account would wrongly read as missing."""
    try:
        url = f"https://www.tiktok.com/oembed?url=https://www.tiktok.com/@{username}"
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        if r.status_code == 200:
            try:
                data = r.json()
            except Exception:
                return "UNKNOWN", "oEmbed bad JSON"
            if data.get("author_name") or data.get("author_url"):
                return "LIVE", "oEmbed profile"
            return "UNKNOWN", "oEmbed no author"
        return "UNKNOWN", "oEmbed HTTP %s" % r.status_code
    except Exception as e:
        return "UNKNOWN", "oEmbed error: %s" % e


def check_tiktok_search(username):
    """Session-only fallback: TikTok's own user search API. Called
    only when a session cookie is loaded and the profile page gave
    no rehydration JSON (captcha/shell page). An exact uniqueId
    match (case-insensitive) in the returned user_list means the
    account exists and is served to a logged-in user -> LIVE.
    Anything else is UNKNOWN: search may lag behind, so a miss is
    never a NOT_FOUND or SUSPENDED verdict on its own."""
    uname = username.lower()
    try:
        url = ("https://www.tiktok.com/api/search/user/full/?keyword=%s"
               % requests.utils.quote(username))
        r = requests.get(url, headers=_tiktok_headers(), timeout=15,
                         allow_redirects=True)
        if r.status_code != 200:
            return "UNKNOWN", "search HTTP %s" % r.status_code
        try:
            data = r.json()
        except Exception:
            return "UNKNOWN", "search bad JSON"
        users = data.get("user_list") or []
        for entry in users:
            info = (entry or {}).get("user_info") or {}
            uid = str(info.get("uniqueId") or "").lower()
            if uid and uid == uname:
                return "LIVE", "search exact match (session)"
        return "UNKNOWN", "search no exact match"
    except Exception as e:
        return "UNKNOWN", "search error: %s" % e


def _rehydration_json(page):
    """Parse the page's __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON.
    Returns the parsed dict, or None when the page carries no
    rehydration JSON (captcha/shell page)."""
    m = re.search(
        r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
        page, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def _tiktok_rehydration(page):
    """Return (statusCode, userInfo-or-None) for a profile page.
    Returns (None, None) when the page carries no rehydration JSON.
    TikTok's own status codes: 0 = OK, 10202 = page not found,
    10221 = USER_BAN, 10222 = USER_PRIVATE. 10221 means the account
    is GONE (banned or never existed) — TikTok does not distinguish
    the two on the page, so it is reported as SUSPENDED."""
    data = _rehydration_json(page)
    if data is None:
        return None, None
    detail = (data.get("__DEFAULT_SCOPE__") or {}).get("webapp.user-detail") or {}
    return detail.get("statusCode"), detail.get("userInfo")


def check_tiktok(username):
    uname = username.lower()
    try:
        url = f"https://www.tiktok.com/@{username}"
        r = requests.get(url, headers=_tiktok_headers(), timeout=15, allow_redirects=True)
        page = r.text or ""
        if r.status_code == 404:
            return "NOT_FOUND", "HTTP 404"
        code, user_info = _tiktok_rehydration(page)
        if code is not None:
            # A real profile response: TikTok's own statusCode decides.
            if code == 0:
                if isinstance(user_info, dict):
                    uid = (user_info.get("user") or {}).get("uniqueId", "")
                    if str(uid).lower() == uname:
                        return "LIVE", "profile data (statusCode 0)"
                    if uid:
                        return "NOT_FOUND", "statusCode 0 but different handle (renamed)"
                return "UNKNOWN", "statusCode 0 but no matching userInfo"
            if code == 10221:
                return "SUSPENDED", "TikTok USER_BAN (banned or never existed)"
            if code == 10202:
                return "NOT_FOUND", "TikTok statusCode 10202 (page not found)"
            return "UNKNOWN", "TikTok statusCode %s" % code
        # No rehydration JSON: captcha/shell page. With a session,
        # try TikTok's own search next — only a positive search
        # answer counts. Without a session, or after a search miss,
        # only oEmbed can still speak, and only a positive answer
        # counts — a negative one may just be the block.
        if TIKTOK_COOKIES:
            status, detail = check_tiktok_search(username)
            if status == "LIVE":
                return status, detail
        return check_tiktok_oembed(username)
    except Exception:
        return check_tiktok_oembed(username)


# ---------------- Login validation ----------------

def _extract_logged_in_user(page):
    """Find the logged-in user's uniqueId in a TikTok page.
    Returns (username-or-None, is_logged_in). ONLY the
    webapp.app-context scope is trusted: the homepage's
    rehydration JSON carries the viewer there (a 'user' object
    with uniqueId + secUid). Other scopes must NOT be searched —
    webapp.foryou.video holds feed videos whose authors look
    identical (uniqueId + secUid) but are NOT the viewer; a
    whole-page search falsely 'logs in' as a random creator.
    A logged-out page has no user in app-context; a captcha/shell
    page has no rehydration JSON at all."""
    data = _rehydration_json(page)
    if data is None:
        return None, False
    scope = data.get("__DEFAULT_SCOPE__") or {}
    ctx = scope.get("webapp.app-context") or {}
    if not isinstance(ctx, dict):
        return None, False
    # 1. The viewer object in app-context.
    for key in ("user", "userInfo"):
        user = ctx.get(key) or {}
        if isinstance(user, dict) and user.get("uniqueId"):
            return str(user.get("uniqueId")), True
    # 2. Explicit login flag in app-context.
    if ctx.get("isLogin"):
        return None, True
    # 3. Restricted fallback: a user object with uniqueId + secUid
    #    INSIDE app-context only (app-context never holds feed
    #    authors, so anything found here is the viewer).
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("uniqueId") and node.get("secUid"):
                found.append(str(node.get("uniqueId")))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(ctx)
    if found:
        return found[0], True
    return None, False


def _validate_session(cookies):
    """Check pasted cookies against TikTok's homepage. Returns
    (ok, username-or-None, error-or-None). Never raises."""
    if "sessionid" not in cookies.lower():
        return False, None, "no sessionid in cookies"
    try:
        r = requests.get("https://www.tiktok.com/", headers=_tiktok_headers(cookies),
                         timeout=20, allow_redirects=True)
        page = r.text or ""
        username, logged_in = _extract_logged_in_user(page)
        if logged_in:
            return True, username, None
        if _rehydration_json(page) is None:
            return False, None, "TikTok served a block/captcha page — try again, or copy fresh cookies"
        return False, None, "session invalid or expired — log in to TikTok in your browser and copy fresh cookies"
    except Exception as e:
        return False, None, "could not reach TikTok: %s" % e


# ---------------- API routes ----------------

@app.route("/", methods=["GET", "OPTIONS"])
def home():
    return jsonify({"ok": True, "service": "TikTok Checker Backend",
                    "platform": "tiktok", "mode": _mode(),
                    "logged_in": bool(TIKTOK_COOKIES),
                    "username": SESSION.get("username") if SESSION else None,
                    "endpoints": ["/check?username=<name>", "/check-batch (POST)",
                                  "/api/login (POST)", "/api/session", "/api/logout (POST)",
                                  "/api/status"]})


@app.route("/api/status", methods=["GET", "OPTIONS"])
def api_status():
    return jsonify({"ok": True, "service": "TikTok Checker Backend",
                    "logged_in": bool(TIKTOK_COOKIES),
                    "username": SESSION.get("username") if SESSION else None,
                    "saved_at": SESSION.get("saved_at") if SESSION else None,
                    "mode": _mode()})


@app.route("/api/session", methods=["GET", "OPTIONS"])
def api_session():
    return jsonify({"logged_in": bool(TIKTOK_COOKIES),
                    "username": SESSION.get("username") if SESSION else None,
                    "saved_at": SESSION.get("saved_at") if SESSION else None,
                    "mode": _mode()})


@app.route("/api/login", methods=["POST", "OPTIONS"])
def api_login():
    global TIKTOK_COOKIES, SESSION
    data = request.get_json(silent=True) or {}
    cookies = _normalize_cookies(data.get("cookies") or "")
    if not cookies:
        return jsonify({"error": "cookies missing — paste your TikTok session cookies"}), 400
    ok, username, err = _validate_session(cookies)
    if not ok:
        return jsonify({"error": err or "session invalid/expired"}), 400
    saved = _save_session(cookies, username)
    TIKTOK_COOKIES = cookies
    SESSION = saved
    return jsonify({"ok": True, "logged_in": True, "username": username,
                    "saved_at": saved["saved_at"],
                    "mode": "session"})


@app.route("/api/logout", methods=["POST", "OPTIONS"])
def api_logout():
    global TIKTOK_COOKIES, SESSION
    TIKTOK_COOKIES = None
    SESSION = None
    _clear_session_file()
    return jsonify({"ok": True, "logged_in": False, "mode": "public"})


@app.route("/check", methods=["GET", "OPTIONS"])
def check_single():
    value = (request.args.get("username") or "").strip().lstrip("@")
    if not value:
        return jsonify({"error": "username missing, use /check?username=khaby.lame"}), 400
    status, detail = check_tiktok(value)
    return jsonify({"username": value, "status": status, "detail": detail,
                    "mode": _mode()})


@app.route("/check-batch", methods=["POST", "OPTIONS"])
def check_batch():
    data = request.get_json(silent=True) or {}
    usernames = data.get("usernames") or []
    usernames = [str(u).strip().lstrip("@") for u in usernames if str(u).strip()]
    if not usernames:
        return jsonify({"error": "usernames list missing, send {\"usernames\": [\"a\", \"b\"]}"}), 400
    # No delay between checks: each check starts as soon as a worker
    # is free (5 concurrent) and takes only as long as that check
    # itself takes. Nothing here is bound to a clock.
    def _one(u):
        status, detail = check_tiktok(u)
        return {"username": u, "status": status, "detail": detail,
                "mode": _mode()}

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_one, usernames))
    summary = {k: sum(1 for r in results if r["status"] == k)
               for k in ["LIVE", "SUSPENDED", "NOT_FOUND", "UNKNOWN", "ERROR"]}
    return jsonify({"results": results, "summary": summary,
                    "total": len(results), "mode": _mode()})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5002)),
            debug=False, threaded=True)
