# Facebook Checker — Standalone Backend (Flask API)
# Checks Facebook UIDs/usernames ONLY, through one logged-in Facebook
# account (session cookies) or in public mode.
#
# The user logs in once (with their own Facebook session cookies, pasted
# by themselves — never a password), the session is saved next to this
# script, and every check runs through that session until it is banned
# or the user logs out. Use a SPARE Facebook account, never the main one.
#
# Facebook check logic (reused from the Social Checker backend, verified
# 2026-12-02):
#   * Public mode: strict Graph picture + ?fields gate, plus an
#     m.facebook viewability gate before LIVE and a viewable-profile
#     rescue when Graph cannot decide. LIVE only with a real scontent
#     photo AND a loadable object.
#   * Session mode: m.facebook.com/<uid> with the session cookies is
#     the authority. Live = profile page loads / vanity
#     /p/<Name>-<UID>/ redirect. Removed/banned = redirect to /login/,
#     an empty shell, or "content isn't available" = SUSPENDED. A 500
#     "Error Facebook" page = NOT_FOUND.
#
# Install: pip install flask requests
# Run: python facebook.py  -> http://localhost:5003
# Termux: python facebook.py  (separate session from the
# other backends; this one is port 5003, so it never clashes with
# backend.py / backend1.py on 5000, the Telegram backend on 5001,
# or the TikTok backend on 5002).
#
# Per-row cookies (from the website's Excel upload): a row's own
# cookie can be sent with that row's check (POST /check with
# {"uid": ..., "cookies": ...}) and is used only for that one
# check — it is never saved, never logged and never returned.
#
# STRICT rule for the per-row cookie flow (check_facebook_with_cookies):
# LIVE means THIS row's cookie successfully logged in — m.facebook
# serves the real profile page with that session, AND the cookie is
# first confirmed alive (the m.facebook home page loads logged-in
# with it). A public profile loads even without a session, so a
# viewable profile with a dead/unconfirmed cookie is UNKNOWN, never
# LIVE. A cookie that cannot log in (redirect to /login/, an empty
# shell, "content isn't available") or a missing cookie is NEVER
# LIVE. A failed login maps to SUSPENDED only when the public
# cross-check confirms the account itself is gone (SUSPENDED /
# NOT_FOUND); a public LIVE verdict never counts — it becomes UNKNOWN
# (the cookie looks dead/expired). No cookie at all -> UNKNOWN.
# There is no public-mode LIVE fallback anywhere in this flow.
#
# Session storage: facebook_session.json next to this script:
#   {"cookies": "...", "username": "...", "uid": "...", "saved_at": "..."}
# NEVER commit facebook_session.json anywhere — the cookie is as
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
        jsonify({"uid": "", "status": "ERROR", "detail": "server error"})
    ), 500


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Mobile (iPhone) headers. m.facebook.com serves the real profile page
# to mobile requests.
MOB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------- Session (login once, saved to disk) ----------------

def _session_path():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "facebook_session.json")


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
                "uid": data.get("uid"),
                "saved_at": data.get("saved_at")}
    except Exception:
        return None


def _save_session(cookies, username, uid):
    data = {"cookies": cookies, "username": username, "uid": uid,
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
FB_COOKIES = SESSION["cookies"] if SESSION else None
print("Facebook session: loaded%s" % (
    " as %s" % (SESSION["username"] or SESSION.get("uid") or "")
    if SESSION and (SESSION.get("username") or SESSION.get("uid"))
    else "") if FB_COOKIES
    else "Facebook session: not found — public checks only", flush=True)


def _mode():
    return "session" if FB_COOKIES else "public"


def _fb_headers(cookies=None):
    """Headers for Facebook requests. Without a session this is the
    mobile request (MOB_HEADERS, no Cookie). With a session it is the
    same mobile request plus the Cookie."""
    use = cookies if cookies is not None else FB_COOKIES
    if not use:
        return MOB_HEADERS
    h = dict(MOB_HEADERS)
    h["Cookie"] = use
    return h


# ---------------- Facebook check (reused logic) ----------------

def _mobile_profile_url(uid):
    """m.facebook URL for a numeric UID or a vanity username."""
    if str(uid).isdigit():
        return "https://m.facebook.com/profile.php?id=%s" % uid
    return "https://m.facebook.com/%s" % requests.utils.quote(str(uid))


def _facebook_mobile_profile_state(uid, cookies=None):
    """Fetch m.facebook.com/<uid> and classify what it actually
    serves. Returns one of:
      "viewable" — the object is served as a real profile:
        * the request ends on a vanity page /p/<Name>-<uid>/ (the
          live user accounts redirect here),
        * or it stays on profile.php and the page is a real profile:
          a title with a real name (UID 4 -> "Mark Zuckerberg"), a
          JS redirect stub to profile.php?id=<uid>&hpir=1 (live
          users 5/6), or Follow buttons in the body (live page
          20531316728).
      "login" — the request ends on a login page (final URL contains
        /login/). The banned InfoWars page (80256732576) does this
        most of the time; a live object never does.
      "shell" — HTTP 200 with a bare "Facebook" title and no profile
        signals at all (no name, no hpir redirect, no Follow
        buttons): the empty JS shell Facebook serves for removed
        objects. Also covers the "content isn't available" /
        "content not found" page for removed objects. This is NOT
        viewable.
      "error" — HTTP 500 with an "Error Facebook" title (the signal
        a nonexistent UID gives: 999999999999999999).
      "unknown" — anything else (other status, network error,
        unexpected page): no verdict may be drawn from it.
    Measured 2026-12-02: the state is stable for clear cases
    (live objects always viewable, banned page mostly login and
    sometimes shell, nonexistent always 500), but ambiguous
    objects flip between login and shell — so check_facebook
    confirms any state it acts on with a second fetch."""
    try:
        r = requests.get(
            _mobile_profile_url(uid),
            headers=_fb_headers(cookies), timeout=15, allow_redirects=True)
        final = (r.url or "").lower()
        page = r.text or ""
        low = page.lower()
        if "/login/" in final or "/login?" in final:
            return "login"
        if r.status_code == 500:
            if "<title>error facebook</title>" in low:
                return "error"
            return "unknown"
        if r.status_code != 200:
            return "unknown"
        # Removed-object page: "This content isn't available right now".
        if "content isn't available" in low or "content not found" in low:
            return "shell"
        # Vanity profile page /p/<Name>-<uid>/ — a live profile.
        if str(uid).isdigit() and re.search(r"/p/[^/]+-%s/?" % re.escape(str(uid)), final):
            return "viewable"
        # Any other final URL (vanity /<name>/, profile.php): a real
        # profile shows a name title, an hpir redirect stub, or
        # Follow buttons; otherwise it is the empty shell.
        if True:
            title = ""
            m = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
            if m:
                title = m.group(1).strip().lower()
            if title and title != "facebook":
                return "viewable"
            if "hpir=" in low:
                return "viewable"
            if "follow" in low:
                return "viewable"
            return "shell"
        return "unknown"
    except Exception:
        return "unknown"


def _graph_json(url):
    """GET a Graph endpoint, return (http_status, parsed_json_or_None, raw_text)."""
    r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
    try:
        data = r.json()
    except Exception:
        data = None
    return r.status_code, data, (r.text or "")


def _check_facebook_graph(uid):
    """Facebook UID check — STRICT, never LIVE by default.

    Verified 2026-11-30 by probing from this machine:
    1) The Graph picture URL is the real discriminator:
       - LIVE objects return 200 with a REAL scontent photo URL
         (UIDs 4, 5, 6 and page 20531316728).
       - The BANNED InfoWars page (UID 80256732576) returns 200
         with the STATIC silhouette gif (static.xx.fbcdn.net).
       - Nonexistent UID 999999999999999999 returns 400
         "does not exist"; UID 123456789012345 returns 400
         "(#100) nonexisting field (picture)".
    2) The Graph ?fields=id,name gate (the banned-user catcher):
       - Live user -> 400 code 104 "access token required"
         (object exists). Live page -> 403 code 200
         "(#200) Provide valid app ID" (object exists).
       - Not-loadable object -> 400 code 100 "Unsupported get
         request. Object ... does not exist, cannot be loaded
         due to missing permissions..." A banned/disabled account
         is treated by Graph as not-loadable, so a UID with a
         photo in the picture index that ?fields says is not
         loadable is SUSPENDED.

    Rules: LIVE only when BOTH the picture is a real scontent photo
    AND ?fields confirms the object exists (code 104 or 200).
    Anything else is SUSPENDED / NOT_FOUND / UNKNOWN, never LIVE.
    """
    try:
        # 1. Graph picture.
        try:
            p_status, p_data, p_raw = _graph_json(
                "https://graph.facebook.com/%s/picture?redirect=false" % uid)
        except Exception as e:
            return "UNKNOWN", "Graph picture request failed: %s" % e
        if p_status == 400:
            err = p_raw.lower()
            if "does not exist" in err or "nonexisting field (picture)" in err:
                if str(uid).isdigit():
                    return "NOT_FOUND", "Graph: object does not exist"
                # A vanity username (not a numeric UID) cannot be
                # resolved by the unauthenticated Graph endpoint at
                # all — Graph answers 400 "does not exist" even for
                # live profiles (verified: "zuck"). That is not a
                # NOT_FOUND verdict; leave it UNKNOWN so the
                # m.facebook viewability rescue can decide.
                return "UNKNOWN", "Graph: cannot resolve username without a token"
            return "UNKNOWN", "Graph picture 400"
        if p_status != 200 or not isinstance(p_data, dict):
            return "UNKNOWN", "Graph picture HTTP %s" % p_status
        pic = ((p_data.get("data") or {}).get("url")) or ""
        has_photo = "scontent" in pic
        is_silhouette = (not has_photo) and "static.xx.fbcdn.net" in pic
        if not has_photo and not is_silhouette:
            return "UNKNOWN", "Graph picture: unexpected URL"
        # 2. Graph ?fields gate — the object must be loadable.
        try:
            f_status, f_data, f_raw = _graph_json(
                "https://graph.facebook.com/%s?fields=id,name" % uid)
        except Exception as e:
            return "UNKNOWN", "Graph fields request failed: %s" % e
        ferr = (f_data or {}).get("error") or {}
        f_code = ferr.get("code")
        f_msg = (ferr.get("message") or "").lower()
        if ("does not exist" in f_msg or "cannot be loaded" in f_msg
                or "unsupported get request" in f_msg):
            if str(uid).isdigit():
                # Not loadable, yet the picture index still knows it:
                # it existed once and was removed/banned.
                return "SUSPENDED", "Graph: object not loadable (banned/disabled)"
            # Vanity username: Graph cannot resolve it unauthenticated,
            # so this is not a verdict — leave it UNKNOWN.
            return "UNKNOWN", "Graph: cannot resolve username without a token"
        if f_code == 104 or f_code == 200:
            # Object exists.
            if has_photo:
                return "LIVE", "Graph picture + fields (exists)"
            if f_code == 200:
                # Page exists but its photo was stripped: the
                # InfoWars (banned page) pattern.
                return "SUSPENDED", "Graph: page exists but photo stripped (removed)"
            # User exists but has no profile photo: cannot tell a
            # live no-photo account from a removed one here.
            return "UNKNOWN", "Graph: exists but no profile photo (ambiguous)"
        return "UNKNOWN", "Graph fields: %s" % ((f_raw or "")[:80] or "HTTP %s" % f_status)
    except Exception as e:
        return "ERROR", str(e)


def check_facebook(uid):
    """Public check: the strict Graph check, with an m.facebook
    viewability gate. Graph rules are unchanged (LIVE only with a
    real scontent photo AND a loadable object; anything else is
    SUSPENDED / NOT_FOUND / UNKNOWN, never LIVE on weak evidence).

    The m.facebook profile state gates or rescues a Graph verdict:
    1) GATE before LIVE: a Graph LIVE candidate must also be
       viewable on m.facebook. A banned / disabled object is not
       viewable: its m.facebook profile redirects to the login
       page or serves the empty shell. So a CONFIRMED not-viewable
       state (two separate fetches both login or shell) turns the
       LIVE candidate into SUSPENDED.
    2) RESCUE for UNKNOWN: when Graph cannot decide (e.g. it is
       rate-limited from this IP — the usual reason live accounts
       show UNKNOWN), a CONFIRMED viewable m.facebook profile
       (two separate fetches both viewable) means the object
       exists and is served, so UNKNOWN becomes LIVE; an "Error
       Facebook" (HTTP 500) still means NOT_FOUND.
    3) NO-PHOTO + NOT-VIEWABLE = REMOVED: when Graph says the
       object exists but has no profile photo (static silhouette)
       and m.facebook confirms it is not viewable (login/shell
       twice), the account is gone — a live account that never
       set a photo is still viewable. That combination returns
       SUSPENDED instead of UNKNOWN. Verified on the user's own
       samples: their 2 no-photo UIDs (61596999217014,
       61596865932884) never serve a name or a vanity page, only
       login/shell, while their 27 live UIDs all serve vanity
       pages with real names."""
    status, detail = _check_facebook_graph(uid)
    if status == "LIVE":
        state = _facebook_mobile_profile_state(uid)
        if state in {"login", "shell"} and _facebook_mobile_profile_state(uid) in {"login", "shell"}:
            return "SUSPENDED", "m.facebook: profile not viewable (banned/disabled, confirmed)"
        return status, detail
    if status == "UNKNOWN":
        state = _facebook_mobile_profile_state(uid)
        if state == "error":
            return "NOT_FOUND", "m.facebook: Error Facebook (Graph undecided)"
        if state in {"login", "shell"}:
            if _facebook_mobile_profile_state(uid) in {"login", "shell"}:
                if detail.startswith("Graph: exists but no profile photo"):
                    return "SUSPENDED", "m.facebook: no photo and profile not viewable (removed)"
            return status, detail
        if state == "viewable":
            if _facebook_mobile_profile_state(uid) == "viewable":
                return "LIVE", "m.facebook: profile viewable (Graph undecided, confirmed)"
            return status, detail
        return status, detail
    return status, detail


def check_facebook_session(uid):
    """Session check: with a valid session, m.facebook.com/<uid>
    is the authority. Live = profile page loads / vanity
    /p/<Name>-<UID>/ redirect. Removed/banned = redirect to
    /login/, an empty shell, or "content isn't available" —
    SUSPENDED (confirmed with a second fetch). A 500 "Error
    Facebook" page = NOT_FOUND. If the mobile fetch itself gives
    no verdict, fall back to the public Graph logic."""
    state = _facebook_mobile_profile_state(uid, cookies=FB_COOKIES)
    if state == "viewable":
        return "LIVE", "m.facebook (session): profile viewable"
    if state == "error":
        return "NOT_FOUND", "m.facebook (session): Error Facebook"
    if state in {"login", "shell"}:
        if _facebook_mobile_profile_state(uid, cookies=FB_COOKIES) in {"login", "shell"}:
            return "SUSPENDED", "m.facebook (session): profile not viewable (banned/disabled, confirmed)"
        return "UNKNOWN", "m.facebook (session): profile state unclear"
    # No verdict from the session fetch: fall back to public logic.
    return check_facebook(uid)


def check_facebook_uid(value):
    """One check, session mode when logged in, public mode otherwise."""
    value = str(value).strip().lstrip("@")
    if FB_COOKIES:
        return check_facebook_session(value)
    return check_facebook(value)


def _cookie_session_alive(cookies):
    """Is this row cookie a live logged-in session? Fetch the
    m.facebook home page with the cookie: a dead/expired cookie is
    served the login page ("Facebook - log in or sign up"); a live
    session is served the logged-in home. Returns True (alive),
    False (dead), or None (cannot tell — network error or an
    unexpected page). Never raises, never logs the cookie."""
    try:
        r = requests.get("https://m.facebook.com/",
                         headers=_fb_headers(cookies), timeout=15,
                         allow_redirects=True)
        final = (r.url or "").lower()
        page = (r.text or "").lower()
        if "/login/" in final or "/login?" in final:
            return False
        if "log in or sign up" in page or "log into facebook" in page:
            return False
        if r.status_code != 200:
            return None
        return True
    except Exception:
        return None


def check_facebook_with_cookies(uid, cookies):
    """Check one UID with that row's own cookies (from the Excel
    file's cookie column), instead of the single logged-in session.

    STRICT rule — LIVE means this row's cookie successfully logged
    in: m.facebook serves the real profile page with that session.
    A public profile loads even without any session, so "viewable"
    alone does NOT prove the cookie logged in — a viewable profile
    only counts as LIVE when the cookie is first confirmed alive
    (the m.facebook home page loads logged-in with it). The exact
    mapping:
      * viewable + cookie confirmed alive -> LIVE (the cookie
        logged in and the profile loads).
      * viewable + cookie dead / unconfirmed -> UNKNOWN. The
        profile may just be publicly viewable; the login cannot
        be confirmed, so the row must not show LIVE.
      * HTTP 500 "Error Facebook" -> NOT_FOUND (the UID itself
        does not exist).
      * login/shell (confirmed with a second fetch) -> the cookie
        could not log in. The UID is then cross-checked in public
        mode ONLY to decide between gone and undecided:
          - public SUSPENDED / NOT_FOUND -> that verdict (the
            account itself is confirmed gone/unavailable).
          - public LIVE -> UNKNOWN. A public LIVE never counts
            here: the cookie is dead/expired, so the login cannot
            be confirmed and the row must not show LIVE.
          - public UNKNOWN -> UNKNOWN.
      * no cookie at all -> UNKNOWN. A row without a cookie can
        never be LIVE.
      * any other state (no verdict from the cookie fetch) ->
        UNKNOWN.
    There is NO public-mode LIVE fallback in this flow: no public
    check can ever make a cookie-checked row LIVE. The cookie is
    used for this one check only and is never saved, never logged
    and never returned."""
    cookies = _normalize_cookies(cookies)
    uid = str(uid).strip().lstrip("@")
    if not cookies:
        return "UNKNOWN", "no cookie for this row — login required, never LIVE without one"
    state = _facebook_mobile_profile_state(uid, cookies=cookies)
    if state == "viewable":
        # The profile loads — but it may load only because it is
        # public. Confirm the cookie is a live session before
        # calling it LIVE.
        alive = _cookie_session_alive(cookies)
        if alive is True:
            return "LIVE", "m.facebook (row cookie): profile viewable — cookie logged in"
        if alive is False:
            return "UNKNOWN", "row cookie could not log in — profile is publicly viewable, login not confirmed"
        return "UNKNOWN", "row cookie session could not be confirmed"
    if state == "error":
        return "NOT_FOUND", "m.facebook (row cookie): Error Facebook"
    if state in {"login", "shell"}:
        if _facebook_mobile_profile_state(uid, cookies=cookies) in {"login", "shell"}:
            # The cookie could not log in. The public check decides
            # only whether the account itself is gone — it can never
            # make this row LIVE.
            pub_status, pub_detail = check_facebook(uid)
            if pub_status in {"SUSPENDED", "NOT_FOUND"}:
                return pub_status, pub_detail
            return "UNKNOWN", "row cookie could not log in (public check: %s) — login not confirmed" % pub_status
        return "UNKNOWN", "m.facebook (row cookie): profile state unclear"
    return "UNKNOWN", "m.facebook (row cookie): no verdict from the session fetch"


# ---------------- Login validation ----------------

def _profile_display_name(uid, cookies):
    """Fetch the m.facebook profile page and pull the display name
    from the vanity URL (/p/<Name>-<uid>/) or the page title.
    Returns the name or None. Never raises."""
    try:
        r = requests.get(_mobile_profile_url(uid),
                         headers=_fb_headers(cookies), timeout=15,
                         allow_redirects=True)
        page = r.text or ""
        if str(uid).isdigit():
            m = re.search(r"/p/([^/]+)-%s/?" % re.escape(str(uid)), r.url or "")
            if m:
                name = requests.utils.unquote(m.group(1)).replace("-", " ").strip()
                if name:
                    return name
        m = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
        if m:
            t = m.group(1).strip()
            if t and t.lower() != "facebook":
                return t
        return None
    except Exception:
        return None


def _validate_session(cookies):
    """Check pasted cookies against the user's own m.facebook
    profile. Returns (ok, name-or-None, uid-or-None, error-or-None).
    The c_user cookie holds the logged-in user's numeric ID; the
    profile page must load as a viewable profile for the session
    to count as valid. Never raises."""
    m = re.search(r"(?:^|;\s*)c_user=(\d+)", cookies)
    uid = m.group(1) if m else None
    if not uid:
        return False, None, None, "no c_user in cookies — copy the full Cookie header from a logged-in Facebook session"
    try:
        state = _facebook_mobile_profile_state(uid, cookies=cookies)
        if state == "viewable":
            name = _profile_display_name(uid, cookies)
            return True, name, uid, None
        if state in {"login", "shell"}:
            return False, None, None, "session invalid or expired — log in to Facebook in your browser and copy fresh cookies"
        if state == "error":
            return False, None, None, "Facebook returned an error for your own profile — try again, or copy fresh cookies"
        return False, None, None, "could not confirm the session — Facebook served an unexpected page; copy fresh cookies and try again"
    except Exception as e:
        return False, None, None, "could not reach Facebook: %s" % e


# ---------------- API routes ----------------

@app.route("/", methods=["GET", "OPTIONS"])
def home():
    return jsonify({"ok": True, "service": "Facebook Checker Backend",
                    "platform": "facebook", "mode": _mode(),
                    "logged_in": bool(FB_COOKIES),
                    "username": SESSION.get("username") if SESSION else None,
                    "uid": SESSION.get("uid") if SESSION else None,
                    "endpoints": ["/check?uid=<uid-or-username>", "/check (POST, {\"uid\": ..., \"cookies\": ...} for a per-row cookie)", "/check-batch (POST)",
                                  "/api/login (POST)", "/api/session", "/api/logout (POST)",
                                  "/api/status"]})


@app.route("/api/status", methods=["GET", "OPTIONS"])
def api_status():
    return jsonify({"ok": True, "service": "Facebook Checker Backend",
                    "logged_in": bool(FB_COOKIES),
                    "username": SESSION.get("username") if SESSION else None,
                    "uid": SESSION.get("uid") if SESSION else None,
                    "saved_at": SESSION.get("saved_at") if SESSION else None,
                    "mode": _mode()})


@app.route("/api/session", methods=["GET", "OPTIONS"])
def api_session():
    return jsonify({"logged_in": bool(FB_COOKIES),
                    "username": SESSION.get("username") if SESSION else None,
                    "uid": SESSION.get("uid") if SESSION else None,
                    "saved_at": SESSION.get("saved_at") if SESSION else None,
                    "mode": _mode()})


@app.route("/api/login", methods=["POST", "OPTIONS"])
def api_login():
    global FB_COOKIES, SESSION
    data = request.get_json(silent=True) or {}
    cookies = _normalize_cookies(data.get("cookies") or "")
    if not cookies:
        return jsonify({"error": "cookies missing — paste your Facebook session cookies"}), 400
    ok, username, uid, err = _validate_session(cookies)
    if not ok:
        return jsonify({"error": err or "session invalid/expired"}), 400
    saved = _save_session(cookies, username, uid)
    FB_COOKIES = cookies
    SESSION = saved
    return jsonify({"ok": True, "logged_in": True, "username": username,
                    "uid": uid, "saved_at": saved["saved_at"],
                    "mode": "session"})


@app.route("/api/logout", methods=["POST", "OPTIONS"])
def api_logout():
    global FB_COOKIES, SESSION
    FB_COOKIES = None
    SESSION = None
    _clear_session_file()
    return jsonify({"ok": True, "logged_in": False, "mode": "public"})


@app.route("/check", methods=["GET", "POST", "OPTIONS"])
def check_single():
    if request.method == "POST":
        # Per-row cookie check: {"uid": "4", "cookies": "c_user=...; xs=..."}
        # The cookie is used for this one check only — never saved,
        # never logged, never returned. POST /check is the file flow,
        # so it ALWAYS uses the strict per-row rule: without a cookie
        # that logs in, a row is never LIVE (missing cookie -> UNKNOWN).
        data = request.get_json(silent=True) or {}
        value = str(data.get("uid") or data.get("username") or "").strip().lstrip("@")
        if not value:
            return jsonify({"error": "uid missing, send {\"uid\": \"4\"}"}), 400
        cookies = _normalize_cookies(data.get("cookies") or "")
        status, detail = check_facebook_with_cookies(value, cookies)
        return jsonify({"uid": value, "username": value, "status": status,
                        "detail": detail, "mode": _mode()})
    value = (request.args.get("uid") or request.args.get("username") or "").strip().lstrip("@")
    if not value:
        return jsonify({"error": "uid missing, use /check?uid=4"}), 400
    status, detail = check_facebook_uid(value)
    return jsonify({"uid": value, "username": value, "status": status,
                    "detail": detail, "mode": _mode()})


@app.route("/check-batch", methods=["POST", "OPTIONS"])
def check_batch():
    data = request.get_json(silent=True) or {}
    values = data.get("uids") or data.get("usernames") or data.get("items") or []
    # Each item is a plain UID string, or {"uid": ..., "cookies": ...}
    # for a per-row cookie check of just that UID. Dict items are the
    # file flow and always use the strict per-row rule (no cookie that
    # logs in -> never LIVE); plain strings keep the legacy public
    # check, unchanged.
    jobs = []
    for u in values:
        if isinstance(u, dict):
            uid = str(u.get("uid") or u.get("username") or "").strip().lstrip("@")
            cookies = _normalize_cookies(u.get("cookies") or "")
            if uid:
                jobs.append((uid, cookies, True))
        elif str(u).strip():
            jobs.append((str(u).strip().lstrip("@"), "", False))
    if not jobs:
        return jsonify({"error": "uids list missing, send {\"uids\": [\"4\", \"5\"]}"}), 400
    # No delay between checks: each check starts as soon as a worker
    # is free (5 concurrent) and takes only as long as that check
    # itself takes. Nothing here is bound to a clock.
    def _one(job):
        u, cookies, strict = job
        try:
            if strict:
                status, detail = check_facebook_with_cookies(u, cookies)
            else:
                status, detail = check_facebook_uid(u)
        except Exception as e:
            # One row's failure must never fail the batch.
            status, detail = "ERROR", str(e)
        return {"uid": u, "username": u, "status": status, "detail": detail,
                "mode": _mode()}

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_one, jobs))
    summary = {k: sum(1 for r in results if r["status"] == k)
               for k in ["LIVE", "SUSPENDED", "NOT_FOUND", "UNKNOWN", "ERROR"]}
    return jsonify({"results": results, "summary": summary,
                    "total": len(results), "mode": _mode()})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5003)),
            debug=False, threaded=True)
