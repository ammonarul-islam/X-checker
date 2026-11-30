# Social Checker — Unified Backend (Flask API)
# Live-checks Twitter/X, TikTok, Instagram by username and Facebook by UID.
# No API key or token is required for any platform.
# Twitter logic is unchanged from the X Checker backend (Syndication first,
# then x.com HTML fallback). TikTok / Instagram / Facebook use public
# profile-page checks with browser headers.
# Install: pip install flask requests
# Run: python backend.py  -> http://localhost:5000
# CORS: every OPTIONS preflight is answered directly with 204 + full CORS
# headers, and after_request adds CORS to all responses (same fix as the
# X Checker backend), so a hosted frontend on another origin can call it.
import time
import random
import json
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
        if f'"uniqueid":"{username.lower()}"' in low or f'"unique_id":"{username.lower()}"' in low:
            return "LIVE", "profile data"
        if f"tiktok.com/@{username.lower()}" in low and ('"nickname"' in low or '"signature"' in low or "og:title" in low):
            return "LIVE", "profile page"
        # NOTE: no SUSPENDED detection here — the "account has been banned"
        # string also ships inside TikTok's JS bundle on every profile page,
        # including nonexistent accounts, so it cannot tell a banned account
        # from a missing one. A banned account therefore comes back as
        # NOT_FOUND/UNKNOWN rather than a false SUSPENDED.
        if "couldn't find this account" in low or "couldn’t find this account" in low:
            return "NOT_FOUND", "not found text"
        if "user not found" in low:
            return "NOT_FOUND", "not found text"
        if "log in" in low and f"@{username.lower()}" not in low:
            return "UNKNOWN", "login wall"
        return "UNKNOWN", "no profile markers"
    except Exception as e:
        return "ERROR", str(e)


# ---------------- Instagram (by username) ----------------

def check_instagram(username):
    try:
        url = f"https://www.instagram.com/{username}/"
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        page = r.text or ""
        low = page.lower()
        if r.status_code == 404:
            return "NOT_FOUND", "HTTP 404"
        if "sorry, this page isn't available" in low or "sorry, this page isn’t available" in low:
            return "NOT_FOUND", "not available text"
        if "account has been disabled" in low or "this account has been disabled" in low:
            return "SUSPENDED", "disabled text"
        # Live profile: the page embeds this exact username in profile JSON.
        if f'"username":"{username.lower()}"' in low:
            return "LIVE", "profile data"
        if f"instagram.com/{username.lower()}" in low and ('"full_name"' in low or '"biography"' in low or "og:title" in low):
            return "LIVE", "profile page"
        if "log in" in low:
            return "UNKNOWN", "login wall"
        return "UNKNOWN", "no profile markers"
    except Exception as e:
        return "ERROR", str(e)


# ---------------- Facebook (by UID) ----------------

def check_facebook(uid):
    try:
        url = f"https://www.facebook.com/profile.php?id={uid}"
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        page = r.text or ""
        low = page.lower()
        if r.status_code == 404:
            return "NOT_FOUND", "HTTP 404"
        if "this content isn't available" in low or "this content isn’t available" in low:
            return "NOT_FOUND", "content not available"
        if "the page you requested can't be displayed" in low:
            return "NOT_FOUND", "page not displayed"
        if "account has been disabled" in low or "this account has been disabled" in low:
            return "SUSPENDED", "disabled text"
        # Live profile: the page carries this UID as an entity and a name.
        if f"profile.php?id={uid}" in low and ('"entity_id"' in low or '"owner"' in low or "og:title" in low):
            return "LIVE", "profile page"
        if "log into facebook" in low or "log in to facebook" in low:
            return "UNKNOWN", "login wall"
        return "UNKNOWN", "no profile markers"
    except Exception as e:
        return "ERROR", str(e)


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
    delay = float(data.get("delay", 0.7))
    results = []
    for u in usernames:
        results.append(check_one(platform, u))
        time.sleep(random.uniform(delay, delay + 0.5))
    summary = {k: sum(1 for r in results if r["status"] == k) for k in ["LIVE", "SUSPENDED", "NOT_FOUND", "UNKNOWN", "ERROR"]}
    return jsonify({"platform": platform, "results": results, "summary": summary, "total": len(results)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
