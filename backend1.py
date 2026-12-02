# Social Checker — Unified Backend (Flask API)
# Live-checks Twitter/X, TikTok, Instagram by username and Facebook by UID.
# No API key or token is required for any platform.
# Twitter logic is unchanged from the X Checker backend (Syndication first,
# then x.com HTML fallback).
# TikTok: profile page (uniqueId marker) with oEmbed fallback.
# Instagram: profile page requested with a mobile (iPhone) User-Agent —
# the desktop page is an identical generic shell for live and missing
# accounts, but the mobile page embeds the profile JSON for live accounts
# and a bare "<title>Instagram</title>" for missing ones.
# Facebook UID: Graph picture endpoint (no token) first, then the mobile
# profile page title (a real name = live, bare "Facebook"/"Error Facebook"
# = missing). All methods were verified 2026-11-30 against known-live and
# known-nonexistent samples (see check_* docstrings).
# Install: pip install flask requests
# Run: python backend.py  -> http://localhost:5000
# CORS: every OPTIONS preflight is answered directly with 204 + full CORS
# headers, and after_request adds CORS to all responses (same fix as the
# X Checker backend), so a hosted frontend on another origin can call it.
import time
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
    """Fallback: TikTok's public oEmbed endpoint. Verified 2026-11-30:
    live accounts (khaby.lame, tiktok) return 200 with author_name;
    nonexistent ones return 400 with {"message":"Something went wrong"}."""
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
        if r.status_code == 400 and "Something went wrong" in (r.text or ""):
            return "NOT_FOUND", "oEmbed not found"
        return "UNKNOWN", "oEmbed HTTP %s" % r.status_code
    except Exception as e:
        return "UNKNOWN", "oEmbed error: %s" % e


def check_tiktok(username):
    try:
        url = f"https://www.tiktok.com/@{username}"
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        page = r.text or ""
        low = page.lower()
        if r.status_code == 404:
            return "NOT_FOUND", "HTTP 404"
        # Live profile FIRST: TikTok's page always contains the
        # "couldn't find this account" string somewhere in its JS bundle,
        # even for live accounts, so the not-found text must NOT be
        # checked before the profile markers. A live account embeds its
        # exact uniqueId in the page; a nonexistent one does not.
        # Verified 2026-11-30: khaby.lame and tiktok -> uniqueId marker
        # present; zzqxjkwnonexist12345 -> absent.
        if f'"uniqueid":"{username.lower()}"' in low or f'"unique_id":"{username.lower()}"' in low:
            return "LIVE", "profile data"
        if f"tiktok.com/@{username.lower()}" in low and ('"nickname"' in low or '"signature"' in low or "og:title" in low):
            return "LIVE", "profile page"
        # NOTE: no SUSPENDED detection here — the "account has been banned"
        # string also ships inside TikTok's JS bundle on every profile page,
        # including nonexistent accounts, so it cannot tell a banned account
        # from a missing one. A banned account therefore comes back as
        # NOT_FOUND/UNKNOWN rather than a false SUSPENDED.
        #
        # No LIVE marker on the profile page. The page's own "couldn't
        # find this account" text is NOT trusted as the verdict: that
        # string also ships inside TikTok's JS bundle, so a captcha /
        # login-wall / blocked page carries it even for a live account
        # and would give a false NOT_FOUND (this is what happens on
        # some phone/mobile IPs). Ask the oEmbed endpoint instead —
        # 200 with author_name means live, 400 "Something went wrong"
        # means missing. If oEmbed cannot decide either, the honest
        # answer is UNKNOWN (the account may be missing or this IP may
        # be blocked); a retry can settle it.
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


def _facebook_mobile_not_found(uid):
    """Narrow fallback used ONLY when the Graph check cannot decide
    (UNKNOWN). Returns True only when m.facebook.com answers HTTP 500
    with an "Error Facebook" title for this UID — the signal a
    nonexistent UID gives there (verified 2026-12-02: UID
    999999999999999999 -> 500 + "Error Facebook"; live UID 4 -> 200
    "Mark Zuckerberg"; live UID 5 -> 200 "Facebook"). Anything else
    (200, 302, other titles, network error) returns False, so this
    fallback can only turn an UNKNOWN into a NOT_FOUND, never into a
    LIVE and never into a SUSPENDED."""
    try:
        r = requests.get(
            "https://m.facebook.com/profile.php?id=%s" % uid,
            headers=MOB_HEADERS, timeout=15, allow_redirects=False)
        if r.status_code != 500:
            return False
        page = (r.text or "").lower()
        if "<title>error facebook</title>" in page:
            return True
        return False
    except Exception:
        return False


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
    """Wrapper around the strict Graph check. The Graph rules are
    unchanged (LIVE only with a real scontent photo AND a loadable
    object; anything else is SUSPENDED / NOT_FOUND / UNKNOWN, never
    LIVE on weak evidence). The only addition: when Graph cannot
    decide (UNKNOWN — e.g. Graph unreachable or rate-limited from
    this IP), the m.facebook error page is consulted, and ONLY a
    clear "Error Facebook" (HTTP 500) turns that UNKNOWN into a
    NOT_FOUND. A live-but-unverifiable UID stays UNKNOWN, never LIVE."""
    status, detail = _check_facebook_graph(uid)
    if status == "UNKNOWN" and _facebook_mobile_not_found(uid):
        return "NOT_FOUND", "m.facebook: Error Facebook (Graph undecided)"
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
