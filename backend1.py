# Social Checker — Unified Backend (Flask API)
# Live-checks Twitter/X, TikTok, Instagram by username and Facebook by UID.
# No API key or token is required for any platform.
# Twitter logic is unchanged from the X Checker backend (Syndication first,
# then x.com HTML fallback).
# TikTok: profile page's __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON
# (webapp.user-detail.statusCode — TikTok's own codes: 0 = OK,
# 10221 = USER_BAN, 10202 = page not found) with oEmbed only as a
# fallback when the page carries no rehydration JSON (captcha/shell).
# Optional TikTok session: if the user's own TikTok account cookies
# are supplied (env var TIKTOK_COOKIES, or a tiktok_cookies.txt file
# next to this script), the profile request is sent as a logged-in
# user (browser-like headers + Cookie), and TikTok's own user search
# API is tried as an extra fallback before oEmbed. Without cookies
# the behaviour is exactly as before (public checks only).
# Facebook UID: strict Graph picture + ?fields gate, plus an
# m.facebook viewability gate before LIVE (a profile that redirects
# to login is banned/disabled, not live) and a viewable-profile
# rescue when Graph cannot decide.
# Instagram: profile page requested with a mobile (iPhone) User-Agent —
# the desktop page is an identical generic shell for live and missing
# accounts, but the mobile page embeds the profile JSON for live accounts
# and a bare "<title>Instagram</title>" for missing ones.
# Facebook UID: strict Graph picture + ?fields gate (LIVE only
# with a real scontent photo AND a loadable object), plus an
# m.facebook viewability gate before LIVE and a viewable-profile
# rescue when Graph cannot decide (see check_facebook).
# Install: pip install flask requests
# Run: python backend.py  -> http://localhost:5000
# CORS: every OPTIONS preflight is answered directly with 204 + full CORS
# headers, and after_request adds CORS to all responses (same fix as the
# X Checker backend), so a hosted frontend on another origin can call it.
import time
import re
import json
import os
import requests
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

TW_HEADERS = dict(HEADERS)
TW_HEADERS["Accept"] = "application/json, text/plain, */*"
TW_HEADERS["Referer"] = "https://platform.twitter.com/"
TW_HEADERS["Origin"] = "https://platform.twitter.com"

# Mobile (iPhone) headers. Instagram serves a generic shell to desktop
# anonymous requests but the real profile page to mobile ones.
MOB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SYNDICATION_URL = "https://syndication.twitter.com/srv/timeline-profile/screen-name/{username}"
SUSPENDED_PATTERNS = ["account suspended", "this account has been suspended", "account is suspended", "temporarily restricted"]
NOT_FOUND_PATTERNS = ["this account doesn\u2019t exist", "this account doesn't exist", "hmm...this page doesn\u2019t exist", "try searching for another"]

# ---------------- TikTok session (optional, user-supplied) ----------------
# TikTok serves a captcha/block page to datacentre and mobile IPs, so
# anonymous profile checks come back UNKNOWN. A real logged-in session
# (the user's own TikTok account cookies) makes TikTok treat the
# requests as a normal user — that is the fix the user asked for:
# one of their own accounts logs in, and the backend checks the other
# usernames through that session.
#
# Where the cookies come from (in order):
#   1. env var TIKTOK_COOKIES — the whole Cookie header value, e.g.
#      "sessionid=...; sid_tt=...; msToken=...; ttwid=..."
#   2. a file named tiktok_cookies.txt next to this script, one line
#      with the same value (a bare "sessionid=..." also works).
# If neither exists the backend behaves exactly as before (public
# checks only). The cookie value is NEVER logged or returned anywhere.
def _load_tiktok_cookies():
    env = os.environ.get("TIKTOK_COOKIES", "").strip()
    if env:
        return env
    try:
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "tiktok_cookies.txt")
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        if not lines:
            return None
        value = "; ".join(lines)
        if value.lower().startswith("cookie:"):
            value = value[len("cookie:"):].strip()
        return value or None
    except Exception:
        return None


TIKTOK_COOKIES = _load_tiktok_cookies()
print("TikTok session: loaded" if TIKTOK_COOKIES
      else "TikTok session: not found — public checks only", flush=True)


# Browser-like headers for TikTok requests (the profile page and the
# search API both expect a normal browser, not a bare script).
TT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
}


def _tiktok_headers():
    """Headers for TikTok requests. Without a session this is exactly
    the request as before (HEADERS, no Cookie) — no behaviour change.
    With a session it is browser-like (Referer) plus the Cookie."""
    if not TIKTOK_COOKIES:
        return HEADERS
    h = dict(TT_HEADERS)
    h["Cookie"] = TIKTOK_COOKIES
    return h

# ---------------- Twitter / X (unchanged from X Checker) ----------------

def check_via_syndication(username):
    try:
        url = f"{SYNDICATION_URL.format(username=username)}?t={int(time.time())}"
        r = requests.get(url, headers=TW_HEADERS, timeout=15)
        if r.status_code == 429:
            return "BLOCKED"
        if r.status_code == 200:
            body = r.text
            try:
                data = json.loads(body)
                props = data.get("props", {}) or {}
                page_props = props.get("pageProps", {}) or {}
                timeline = page_props.get("timeline", {}) or {}
                entries = timeline.get("entries", []) or []
                user_obj = page_props.get("user") or timeline.get("user") or data.get("user")
                if user_obj and isinstance(user_obj, dict):
                    return "LIVE"
                if entries:
                    return "LIVE"
                if page_props.get("notFound") or data.get("notFound"):
                    return "NOT_FOUND"
                if page_props.get("suspended") or data.get("suspended"):
                    return "SUSPENDED"
            except json.JSONDecodeError:
                pass
            page_lower = body.lower()
            if any(p in page_lower for p in SUSPENDED_PATTERNS):
                return "SUSPENDED"
            if any(p in page_lower for p in NOT_FOUND_PATTERNS):
                return "NOT_FOUND"
        return "UNKNOWN"
    except Exception:
        return "ERROR"


def check_via_html(username):
    try:
        url = f"https://x.com/{username}"
        r = requests.get(url, headers=TW_HEADERS, timeout=15, allow_redirects=True)
        page = (r.text or "").lower()
        if any(p in page for p in SUSPENDED_PATTERNS):
            return "SUSPENDED"
        if any(p in page for p in NOT_FOUND_PATTERNS):
            return "NOT_FOUND"
        if r.status_code == 404:
            return "NOT_FOUND"
        if 'property="og:title"' in page or "property='og:title'" in page:
            if f"@{username.lower()}" in page or f"({username.lower()})" in page:
                return "LIVE"
        if "log in to x" in page or "sign in to x" in page:
            return "LOGIN_WALL"
        return "UNKNOWN"
    except Exception:
        return "ERROR"


def check_twitter(username):
    status = check_via_syndication(username)
    detail = "Syndication"
    if status in ["BLOCKED", "UNKNOWN", "ERROR"]:
        status = check_via_html(username)
        detail = "HTML fallback"
        if status == "LOGIN_WALL":
            status = "UNKNOWN"
    return status, detail


# ---------------- TikTok (by username) ----------------

def check_tiktok_oembed(username):
    """oEmbed fallback, used ONLY when the profile page carries no
    rehydration JSON (captcha/shell page). Verified 2026-11-30:
    live accounts (khaby.lame, tiktok) return 200 with author_name;
    nonexistent ones return 400 with {"message":"Something went wrong"}.
    NOTE: oEmbed cannot tell a banned account from a nonexistent one
    (both return 400 — verified 2026-12-02 on ophenya, rendy_vlad,
    jiezou16, kreekcraft), so a 400 here is NOT a NOT_FOUND verdict:
    when the profile page itself was unreadable, the request may have
    been blocked, and a live account behind a block would wrongly
    read as missing. Only a 200 with an author is a verdict (LIVE);
    anything else is UNKNOWN."""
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
    Anything else is UNKNOWN: search may lag behind (a live account
    may not be indexed yet), so a miss is never a NOT_FOUND or
    SUSPENDED verdict on its own."""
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


def _tiktok_rehydration(page):
    """Parse the profile page's __UNIVERSAL_DATA_FOR_REHYDRATION__
    JSON and return (statusCode, userInfo-or-None). Returns
    (None, None) when the page carries no rehydration JSON — i.e. it
    is a captcha/shell page, not a real profile response.
    TikTok's own status codes (from its web JS): 0 = OK,
    10202 = page not found, 10221 = USER_BAN, 10222 = USER_PRIVATE.
    Verified 2026-12-02: live khaby.lame -> 0 with userInfo;
    nonexistent zzqxjkwnonexist12345 -> 10221, no userInfo;
    permanently banned ophenya / rendy_vlad / jiezou16 /
    kreekcraft -> 10221, no userInfo. So 10221 means the account is
    GONE (banned or never existed) and TikTok does not distinguish
    the two on the public page — it is reported as SUSPENDED,
    TikTok's own USER_BAN, because the user's lists are accounts
    that existed and were banned; a never-existed handle reads the
    same way and that is a known limitation of TikTok's public page."""
    m = re.search(
        r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
        page, re.S)
    if not m:
        return None, None
    try:
        data = json.loads(m.group(1))
    except Exception:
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
            # The old substring checks are gone on purpose — the
            # "couldn't find this account" / ban strings ship inside
            # TikTok's JS bundle on EVERY profile page (live ones
            # included), and the loose "tiktok.com/@u + nickname"
            # check could fire LIVE on a blocked/banned page. The
            # rehydration JSON is the only authoritative signal.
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
        # No rehydration JSON: captcha/shell page, not a profile
        # response. With a session, try TikTok's own search next —
        # a logged-in search can still find the account. Only a
        # positive search answer counts; a miss stays UNKNOWN (never
        # NOT_FOUND/SUSPENDED — the search index may lag). Without a
        # session, or after a search miss, only oEmbed can still
        # speak, and only a positive answer counts — a negative one
        # may just be the block.
        if TIKTOK_COOKIES:
            status, detail = check_tiktok_search(username)
            if status == "LIVE":
                return status, detail
        return check_tiktok_oembed(username)
    except Exception:
        return check_tiktok_oembed(username)


# ---------------- Instagram (by username) ----------------

def check_instagram(username):
    """Verified 2026-11-30: the DESKTOP profile page is an identical
    ~538 KB generic shell for live and missing accounts (no markers),
    and web_profile_info returns 429 anonymously, so neither can tell
    them apart. The MOBILE (iPhone UA) profile page does: live accounts
    (instagram, nasa, cristiano) embed "username":"<name>" and have a
    title like "Instagram (@instagram) ..."; missing accounts
    (zzqxjkwnonexist12345, qqwzxkjvnonexist99) have no username JSON
    and a bare "<title>Instagram</title>"."""
    uname = username.lower()
    try:
        url = f"https://www.instagram.com/{username}/"
        r = requests.get(url, headers=MOB_HEADERS, timeout=15, allow_redirects=True)
        page = r.text or ""
        low = page.lower()
        if r.status_code == 404:
            return "NOT_FOUND", "HTTP 404"
        if "account has been disabled" in low or "this account has been disabled" in low:
            return "SUSPENDED", "disabled text"
        if f'"username":"{uname}"' in low:
            return "LIVE", "mobile profile data"
        title = ""
        if "<title>" in low and "</title>" in low:
            title = low[low.find("<title>") + 7:low.find("</title>")].strip()
        if f"(@{uname})" in title:
            return "LIVE", "mobile profile title"
        if title == "instagram":
            return "NOT_FOUND", "mobile bare title (no such account)"
        # Mobile page gave no verdict: try the desktop page markers.
        try:
            r2 = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
            page2 = (r2.text or "").lower()
            if r2.status_code == 404:
                return "NOT_FOUND", "HTTP 404"
            if "sorry, this page isn't available" in page2 or "sorry, this page isn’t available" in page2:
                return "NOT_FOUND", "not available text"
            if f'"username":"{uname}"' in page2:
                return "LIVE", "profile data"
            if f"instagram.com/{uname}" in page2 and ('"full_name"' in page2 or '"biography"' in page2 or "og:title" in page2):
                return "LIVE", "profile page"
        except Exception:
            pass
        return "UNKNOWN", "no profile markers (mobile HTTP %s)" % r.status_code
    except Exception as e:
        return "ERROR", str(e)


# ---------------- Facebook (by UID) ----------------

def _graph_json(url):
    """GET a Graph endpoint, return (http_status, parsed_json_or_None, raw_text)."""
    r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
    try:
        data = r.json()
    except Exception:
        data = None
    return r.status_code, data, (r.text or "")


def _facebook_mobile_profile_state(uid):
    """Fetch m.facebook.com/profile.php?id=<uid> and classify what it
    actually serves. Returns one of:
      "viewable" — the object is served as a real profile:
        * the request ends on a vanity page /p/<Name>-<uid>/ (the
          live user accounts redirect here, e.g. /p/Olivia-Ava-.../),
        * or it stays on profile.php and the page is a real profile:
          a title with a real name (UID 4 -> "Mark Zuckerberg"), a
          JS redirect stub to profile.php?id=<uid>&hpir=1 (live
          users 5/6), or Follow buttons in the body (live page
          20531316728).
      "login" — the request ends on a login page (final URL contains
        /login/). The banned InfoWars page (80256732576) does this
        most of the time; a live object never does.
      "shell" — HTTP 200 on profile.php with a bare "Facebook"
        title and no profile signals at all (no name, no hpir
        redirect, no Follow buttons): the empty 43 KB JS shell
        Facebook serves for removed objects. Seen for the banned
        InfoWars page and for removed/ambiguous UIDs; never for a
        live object. This is NOT viewable.
      "error" — HTTP 500 with an "Error Facebook" title (the signal
        a nonexistent UID gives: 999999999999999999).
      "unknown" — anything else (other status, network error,
        unexpected page): no verdict may be drawn from it.
    Measured 2026-12-02: the state is stable for clear cases
    (live objects always viewable, banned page mostly login and
    sometimes shell, nonexistent always 500), but ambiguous
    objects flip between login and shell — so check_facebook
    confirms any state it acts on with a second fetch. The
    "viewable" signals above were verified against the user's own
    samples: their 27 live UIDs all redirect to /p/<Name>-<uid>/
    vanity pages, while the 2 no-photo UIDs only ever serve login
    or the empty shell, never a name."""
    try:
        r = requests.get(
            "https://m.facebook.com/profile.php?id=%s" % uid,
            headers=MOB_HEADERS, timeout=15, allow_redirects=True)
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
        # Vanity profile page /p/<Name>-<uid>/ — a live profile.
        if re.search(r"/p/[^/]+-%s/?" % re.escape(uid), final):
            return "viewable"
        if "profile.php" in final:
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


def _check_facebook_graph(uid):
    """Facebook UID check — STRICT, never LIVE by default.

    Verified 2026-11-30 by probing from this machine. The old method
    (Graph picture alone, then m.facebook title) over-reported LIVE
    because a banned/disabled account can keep its photo and its name
    in the mobile title. Two findings forced the rewrite:

    1) The m.facebook mobile title is NOT a live signal: live user
       UID 4 has title "mark zuckerberg", but live users UID 5 and
       UID 6 have the bare title "facebook", and live page
       20531316728 also has the bare title "facebook". Title is no
       longer used for any verdict.
    2) The Graph picture URL is the real discriminator:
       - LIVE objects return 200 with a REAL scontent photo URL
         (UIDs 4, 5, 6 and page 20531316728). NOTE: is_silhouette
         is true even for these, so only the URL host matters.
       - The BANNED InfoWars page (UID 80256732576, removed by
         Facebook in 2018-2019) returns 200 with the STATIC
         silhouette gif (static.xx.fbcdn.net), i.e. its photo was
         stripped. Same gif for probably-nonexistent UIDs
         100000000000001 / 100002000000000.
       - Nonexistent UID 999999999999999999 returns 400
         "does not exist"; UID 123456789012345 returns 400
         "(#100) nonexisting field (picture)".
    3) The Graph ?fields=id,name gate (the banned-user catcher):
       - Live user -> 400 code 104 "access token required"
         (object exists). Live page -> 403 code 200
         "(#200) Provide valid app ID" (object exists).
       - Not-loadable object -> 400 code 100 "Unsupported get
         request. Object ... does not exist, cannot be loaded
         due to missing permissions..." (UID 999999999999999999).
         A banned/disabled account is treated by Graph as
         not-loadable, so a UID with a photo in the picture index
         that ?fields says is not loadable is SUSPENDED.
         NOTE: this last step is proven for the nonexistent case
         and for the banned PAGE case (InfoWars: fields code 200
         + silhouette gif -> SUSPENDED); it is NOT directly proven
         on a banned USER uid, because no banned user's UID could
         be obtained to test with. If a banned user somehow still
         returns code 104/200 from ?fields, it falls through to
         UNKNOWN below, never to LIVE.

    Rules: LIVE only when BOTH the picture is a real scontent photo
    AND ?fields confirms the object exists (code 104 or 200).
    Anything else is SUSPENDED / NOT_FOUND / UNKNOWN, never LIVE.
    """
    try:
        # 1. Graph picture.
        try:
            p_status, p_data, p_raw = _graph_json(
                f"https://graph.facebook.com/{uid}/picture?redirect=false")
        except Exception as e:
            return "UNKNOWN", "Graph picture request failed: %s" % e
        if p_status == 400:
            err = p_raw.lower()
            if "does not exist" in err or "nonexisting field (picture)" in err:
                return "NOT_FOUND", "Graph: object does not exist"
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
                f"https://graph.facebook.com/{uid}?fields=id,name")
        except Exception as e:
            return "UNKNOWN", "Graph fields request failed: %s" % e
        ferr = (f_data or {}).get("error") or {}
        f_code = ferr.get("code")
        f_msg = (ferr.get("message") or "").lower()
        if ("does not exist" in f_msg or "cannot be loaded" in f_msg
                or "unsupported get request" in f_msg):
            # Not loadable, yet the picture index still knows it:
            # it existed once and was removed/banned.
            return "SUSPENDED", "Graph: object not loadable (banned/disabled)"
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
    """Wrapper around the strict Graph check, with an m.facebook
    viewability gate. Graph rules are unchanged (LIVE only with a
    real scontent photo AND a loadable object; anything else is
    SUSPENDED / NOT_FOUND / UNKNOWN, never LIVE on weak evidence).

    The m.facebook profile state gates or rescues a Graph verdict:
    1) GATE before LIVE: a Graph LIVE candidate must also be
       viewable on m.facebook. The known gap was a banned USER
       whose photo was not stripped and whose Graph ?fields still
       returns code 104/200 — it fell through to LIVE. A banned /
       disabled object is not viewable: its m.facebook profile
       redirects to the login page or serves the empty shell
       (proven on the banned InfoWars page 80256732576; live UIDs
       4/5/6, live page 20531316728 and the user's 27 live UIDs
       all serve real profiles). So a CONFIRMED not-viewable state
       (two separate fetches both login or shell) turns the LIVE
       candidate into SUSPENDED. If the mobile fetch itself fails,
       the Graph LIVE stands — a flaky fetch must not punish a
       live account. NOTE: this gate is proven for a banned PAGE;
       it is NOT directly proven on a banned USER uid, because no
       banned user's UID could be obtained to test with. If a live
       UID ever flips to SUSPENDED after this change, that UID is
       the counter-example and the gate must be revisited.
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
       set a photo is still viewable (vanity page / name / Follow
       buttons). That combination returns SUSPENDED instead of
       UNKNOWN. Verified on the user's own samples: their 2
       no-photo UIDs (61596999217014, 61596865932884) never serve
       a name or a vanity page, only login/shell, while their 27
       live UIDs all serve vanity pages with real names."""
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


PLATFORMS = {
    "twitter": ("username", check_twitter),
    "tiktok": ("username", check_tiktok),
    "instagram": ("username", check_instagram),
    "facebook": ("uid", check_facebook),
}


def check_one(platform, value):
    platform = (platform or "twitter").lower()
    if platform not in PLATFORMS:
        return {"platform": platform, "username": value, "status": "ERROR", "detail": "unknown platform"}
    _, fn = PLATFORMS[platform]
    value = str(value).strip().lstrip("@")
    status, detail = fn(value)
    return {"platform": platform, "username": value, "status": status, "detail": detail}


# ---------------- API routes ----------------

@app.route("/", methods=["GET", "OPTIONS"])
def home():
    return jsonify({"ok": True, "service": "Social Checker Backend",
                    "platforms": ["twitter", "tiktok", "instagram", "facebook"],
                    "endpoints": ["/check?platform=<name>&username=<name-or-uid>", "/check-batch (POST)"]})


@app.route("/check", methods=["GET", "OPTIONS"])
def check_single():
    platform = (request.args.get("platform") or "twitter").strip().lower()
    value = (request.args.get("username") or request.args.get("uid") or "").strip()
    if not value:
        return jsonify({"error": "username/uid missing, use /check?platform=twitter&username=Siamqllk"}), 400
    if platform not in PLATFORMS:
        return jsonify({"error": "unknown platform, use twitter, tiktok, instagram or facebook"}), 400
    return jsonify(check_one(platform, value))


@app.route("/check-batch", methods=["POST", "OPTIONS"])
def check_batch():
    data = request.get_json(silent=True) or {}
    platform = (data.get("platform") or "twitter").strip().lower()
    usernames = data.get("usernames") or data.get("uids") or []
    usernames = [str(u).strip() for u in usernames if str(u).strip()]
    if platform not in PLATFORMS:
        return jsonify({"error": "unknown platform, use twitter, tiktok, instagram or facebook"}), 400
    if not usernames:
        return jsonify({"error": "usernames list missing, send {\"platform\": \"twitter\", \"usernames\": [\"a\", \"b\"]}"}), 400
    # No delay between checks: each check starts as soon as the previous
    # one finishes and takes only as long as that check itself takes.
    # (An old version slept a fixed time after every item; that wait is
    # gone entirely — nothing here is bound to a clock.)
    results = []
    for u in usernames:
        results.append(check_one(platform, u))
    summary = {k: sum(1 for r in results if r["status"] == k) for k in ["LIVE", "SUSPENDED", "NOT_FOUND", "UNKNOWN", "ERROR"]}
    return jsonify({"platform": platform, "results": results, "summary": summary, "total": len(results)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False, threaded=True)
