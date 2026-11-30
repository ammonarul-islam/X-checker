# X Checker — Backend only (Flask API)
# Original logic kept: Syndication API first, then HTML check on x.com
# No frontend code, no hardcoded username list, no print() UI.
# Install: pip install flask requests
# Run: python backend.py  -> http://localhost:5000
# Fixed 2026-11-30: proper CORS preflight (OPTIONS) handling.
# Browsers send an OPTIONS preflight before calling /check from a
# different origin (e.g. the hosted X Checker page). The old file
# relied on Flask's automatic OPTIONS reply, which did not always
# carry CORS headers, so the browser blocked the real GET and the
# frontend showed ERROR for every username. This version answers
# OPTIONS itself with full CORS headers, so the GET always goes through.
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
}


def _cors_response(resp):
    for k, v in CORS_HEADERS.items():
        resp.headers[k] = v
    return resp


# Answer every OPTIONS preflight directly, before routing.
# Without this, Flask returns 405 for OPTIONS on /check and the
# browser never sends the real request.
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
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://platform.twitter.com/",
    "Origin": "https://platform.twitter.com",
}
SYNDICATION_URL = "https://syndication.twitter.com/srv/timeline-profile/screen-name/{username}"
SUSPENDED_PATTERNS = ["account suspended", "this account has been suspended", "account is suspended", "temporarily restricted"]
NOT_FOUND_PATTERNS = ["this account doesn\u2019t exist", "this account doesn't exist", "hmm...this page doesn\u2019t exist", "try searching for another"]

def check_via_syndication(username):
    try:
        url = f"{SYNDICATION_URL.format(username=username)}?t={int(time.time())}"
        r = requests.get(url, headers=HEADERS, timeout=15)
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
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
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

def check_one(username):
    status = check_via_syndication(username)
    detail = "Syndication"
    if status in ["BLOCKED", "UNKNOWN", "ERROR"]:
        status = check_via_html(username)
        detail = "HTML fallback"
        if status == "LOGIN_WALL":
            status = "UNKNOWN"
    return {"username": username, "status": status, "detail": detail}

# ---------- API routes (ei gulo ke frontend call kore) ----------
@app.route("/", methods=["GET", "OPTIONS"])
def home():
    return jsonify({"ok": True, "service": "X Checker Backend", "endpoints": ["/check?username=<name>", "/check-batch (POST)"]})

@app.route("/check", methods=["GET", "OPTIONS"])
def check_single():
    username = (request.args.get("username") or "").strip().lstrip("@")
    if not username:
        return jsonify({"error": "username missing, use /check?username=Siamqllk"}), 400
    return jsonify(check_one(username))

@app.route("/check-batch", methods=["POST", "OPTIONS"])
def check_batch():
    data = request.get_json(silent=True) or {}
    usernames = data.get("usernames") or []
    usernames = [str(u).strip().lstrip("@") for u in usernames if str(u).strip()]
    if not usernames:
        return jsonify({"error": "usernames list missing, send {\"usernames\": [\"a\", \"b\"]}"}), 400
    delay = float(data.get("delay", 0.7))
    results = []
    for u in usernames:
        results.append(check_one(u))
        time.sleep(random.uniform(delay, delay + 0.5))
    summary = {k: sum(1 for r in results if r["status"] == k) for k in ["LIVE", "SUSPENDED", "NOT_FOUND", "UNKNOWN", "ERROR"]}
    return jsonify({"results": results, "summary": summary, "total": len(results)})

if __name__ == "__main__":
    # 0.0.0.0 dile eki WiFi / network er onno device thekeo call kora jay
    # threaded=True: ekadhik check ek sathe asleo block hobe na
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
