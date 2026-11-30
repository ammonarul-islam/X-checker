# X Checker — Backend only (Flask API)
# Original logic kept: Syndication API first, then HTML check on x.com
# No frontend code, no hardcoded username list, no print() UI.
# Install: pip install flask requests
# Run: python backend.py  -> http://localhost:5000
import time
import random
import json
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

# Frontend (file:// or another port) theke call korar jonno CORS allow
@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp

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
@app.route("/", methods=["GET"])
def home():
    return jsonify({"ok": True, "service": "X Checker Backend", "endpoints": ["/check?username=<name>", "/check-batch (POST)"]})

@app.route("/check", methods=["GET"])
def check_single():
    username = (request.args.get("username") or "").strip().lstrip("@")
    if not username:
        return jsonify({"error": "username missing, use /check?username=Siamqllk"}), 400
    return jsonify(check_one(username))

@app.route("/check-batch", methods=["POST"])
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
    app.run(host="0.0.0.0", port=5000, debug=False)
