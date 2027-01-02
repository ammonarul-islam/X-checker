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
import os
import hmac
import time
import random
import re
import json
from datetime import date, datetime, timezone
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

# ---------- Auto-update from GitHub ----------
# Every minute the backend checks GitHub for a newer backend.py.
# If one is found it saves it over itself and restarts, so updates
# arrive without any manual download in Termux.
import hashlib, sys, threading
_UPDATE_URL = ("https://raw.githubusercontent.com/ammonarul-islam/"
               "X-checker/main/backend/backend.py")
def _auto_update_loop():
    while True:
        time.sleep(60)
        try:
            r = requests.get(_UPDATE_URL, timeout=20)
            if r.status_code != 200 or len(r.content) < 5000:
                continue
            me = os.path.abspath(__file__)
            with open(me, "rb") as f:
                current = f.read()
            if hashlib.sha256(r.content).hexdigest() == hashlib.sha256(current).hexdigest():
                continue
            if b"Auto-update from GitHub" not in r.content:
                continue  # never replace with a file without this updater
            with open(me, "wb") as f:
                f.write(r.content)
            print("Backend updated from GitHub, restarting...")
            time.sleep(2)  # let the old socket close before rebinding
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception:
            pass
threading.Thread(target=_auto_update_loop, daemon=True).start()


# One shared session: connections to X are reused instead of reopened
# for every username, which makes bulk checking much faster.
SESSION = requests.Session()
_adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
SESSION.mount("https://", _adapter)
SESSION.mount("http://", _adapter)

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



# ---------- PIN gate ----------
# Optional shared PIN so only people the owner gives the PIN to can run
# checks through this backend (important when it is exposed through a
# public tunnel). Set it WITHOUT putting it in this file or in git:
#   - create pin.txt next to backend.py containing only the PIN, or
#   - run with the environment variable: XCHECK_PIN=1234 python backend.py
# If no PIN is set, the backend stays open (old behaviour).
def _load_pin():
    pin = (os.environ.get("XCHECK_PIN") or "").strip()
    if pin:
        return pin
    for cand in (os.path.join(os.path.dirname(os.path.abspath(__file__)), "pin.txt"),
                 os.path.join(os.getcwd(), "pin.txt")):
        try:
            with open(cand, "r", encoding="utf-8") as f:
                pin = f.read().strip()
            if pin:
                return pin
        except OSError:
            pass
    return ""


@app.before_request
def pin_gate():
    if request.method == "OPTIONS":
        return None
    if request.path not in ("/check", "/check-batch"):
        return None
    pin = _load_pin()
    if not pin:
        return None
    given = (request.args.get("pin") or request.headers.get("X-Check-Pin") or "").strip()
    if not hmac.compare_digest(given, pin):
        return _cors_response(jsonify({"error": "pin required"})), 401
    return None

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

# ---------- Account creation date ("Joined") ----------
# X profiles show only "Joined March 2020" (month + year) in public, but
# the underlying user data carries a full created_at timestamp, e.g.
# "Sun Mar 01 10:00:00 +0000 2020". When it is available we return the
# full date (weekday + day + month + year); when only the rendered
# "Joined <Month> <Year>" text is available we return that month/year.
# The weekday is always computed from the parsed date, never copied from
# the raw string's weekday abbreviation (which may be wrong). A missing
# or unparseable date never changes the status verdict — it is just null.
_MONTH_NUM = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_NAMES = ["January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December"]
_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_TW_CREATED_RE = re.compile(r"^[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+\d{1,2}:\d{2}:\d{2}\s+[+-]\d{4}\s+(\d{4})$")
_JOINED_TEXT_RE = re.compile(r"Joined\s+(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{4})", re.IGNORECASE)


def _parse_created_at(raw):
    """Parse a created_at value to a datetime.date, or None.
    Accepts the Twitter format ("Sun Mar 01 10:00:00 +0000 2020") and
    ISO strings ("2020-03-01T10:00:00Z", "2020-03-01"). Never raises."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    m = _TW_CREATED_RE.match(s)
    if m:
        try:
            mon = _MONTH_NUM.get(m.group(1).lower())
            if not mon:
                return None
            return date(int(m.group(3)), mon, int(m.group(2)))
        except ValueError:
            return None
    # ISO 8601 (fromisoformat handles "+00:00"; "Z" needs normalising).
    try:
        iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        return datetime.fromisoformat(iso).date()
    except ValueError:
        return None


def _format_joined(d):
    """date -> (iso, display) with the weekday computed from the date."""
    iso = d.isoformat()
    display = "%s, %d %s %d" % (_WEEKDAY_NAMES[d.weekday()], d.day, _MONTH_NAMES[d.month - 1], d.year)
    return iso, display


def _joined_from_created_at(raw):
    """created_at value -> {"joined", "joined_display", "joined_partial"} or None."""
    d = _parse_created_at(raw)
    if d is None:
        return None
    iso, display = _format_joined(d)
    return {"joined": iso, "joined_display": display, "joined_partial": False}


def _ms_to_date(ms):
    """Epoch milliseconds (UTC) -> date, or None. Rejects values that
    are not plausible millisecond timestamps (e.g. a seconds value)."""
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return None
    if not (10 ** 11 <= ms <= 10 ** 14):
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date()
    except (ValueError, OverflowError, OSError):
        return None


def _screen_name_near(text, pos, username, window=250):
    """Is this username's screen_name within `window` chars after `pos`?
    The embedded page JSON is backslash-escaped, so backslashes are
    stripped before comparing. Used to make sure a timestamp belongs
    to the profile owner and not to one of their tweets."""
    if not username:
        return False
    seg = text[pos:pos + window].replace("\\", "").lower()
    return ('"screen_name":"%s"' % username.lower()) in seg


def _joined_from_page_text(text, username=""):
    """Best-effort date from a block of page text/HTML. Exact timestamps
    anchored to the profile owner's screen_name come first (a tweet's
    timestamp must never be mistaken for the account's creation date);
    the rendered "Joined <Month> <Year>" text is the month/year fallback."""
    if not text:
        return None
    # x.com SSR page (Twitterbot UA) embeds createdAtMs:<epoch ms> in the
    # profile object — exact creation date.
    m = re.search(r'createdAtMs\s*:\s*(\d+)', text)
    if m:
        d = _ms_to_date(m.group(1))
        if d:
            iso, display = _format_joined(d)
            return {"joined": iso, "joined_display": display, "joined_partial": False}
    for m in re.finditer(r'created_at_ms\\?"\s*:\s*(\d+)', text):
        if _screen_name_near(text, m.end(), username):
            d = _ms_to_date(m.group(1))
            if d:
                iso, display = _format_joined(d)
                return {"joined": iso, "joined_display": display, "joined_partial": False}
    for m in re.finditer(r'"created_at"\s*:\s*"([^"]+)"', text):
        if _screen_name_near(text, m.end(), username):
            j = _joined_from_created_at(m.group(1))
            if j:
                return j
    m = _JOINED_TEXT_RE.search(text)
    if m:
        mon = _MONTH_NUM.get(m.group(1).lower()[:3])
        if mon:
            return {"joined": None,
                    "joined_display": "%s %s" % (_MONTH_NAMES[mon - 1], m.group(2)),
                    "joined_partial": True}
    return None


def _joined_from_user_obj(user_obj, body="", username=""):
    """Pull created_at out of a syndication user object (created_at string
    or created_at_ms), or failing that from the raw payload text."""
    if isinstance(user_obj, dict):
        j = _joined_from_created_at(user_obj.get("created_at"))
        if j:
            return j
        if user_obj.get("created_at_ms") is not None:
            d = _ms_to_date(user_obj.get("created_at_ms"))
            if d:
                iso, display = _format_joined(d)
                return {"joined": iso, "joined_display": display, "joined_partial": False}
    if body:
        return _joined_from_page_text(body, username)
    return None


def check_via_syndication(username):
    """Returns (status, joined) — joined is {"joined", "joined_display",
    "joined_partial"} or None. The date never affects the status."""
    try:
        url = f"{SYNDICATION_URL.format(username=username)}?t={int(time.time())}"
        r = SESSION.get(url, headers=HEADERS, timeout=10)
        if r.status_code == 429:
            return "BLOCKED", None
        if r.status_code == 200:
            body = r.text
            try:
                data = json.loads(body)
                props = data.get("props", {}) or {}
                page_props = props.get("pageProps", {}) or {}
                timeline = page_props.get("timeline", {}) or {}
                entries = timeline.get("entries", []) or []
                user_obj = page_props.get("user") or timeline.get("user") or data.get("user")
                joined = _joined_from_user_obj(user_obj, body, username)
                if user_obj and isinstance(user_obj, dict):
                    return "LIVE", joined
                if entries:
                    return "LIVE", joined
                if page_props.get("notFound") or data.get("notFound"):
                    return "NOT_FOUND", None
                if page_props.get("suspended") or data.get("suspended"):
                    return "SUSPENDED", None
            except json.JSONDecodeError:
                pass
            page_lower = body.lower()
            if any(p in page_lower for p in SUSPENDED_PATTERNS):
                return "SUSPENDED", None
            if any(p in page_lower for p in NOT_FOUND_PATTERNS):
                return "NOT_FOUND", None
        return "UNKNOWN", None
    except Exception:
        return "ERROR", None

def check_via_html(username):
    """Returns (status, joined) — joined from the page's created_at or
    its rendered "Joined <Month> <Year>" text (partial)."""
    try:
        url = f"https://x.com/{username}"
        # Twitterbot UA gets the server-rendered profile page (og:title,
        # profileStatus, createdAtMs). A normal browser UA now gets an
        # empty JS shell with none of those, so every check was UNKNOWN
        # after X started rate-limiting the Syndication endpoint (2026-12-19).
        r = SESSION.get(url, headers={"User-Agent": "Twitterbot/1.0",
                                      "Accept-Language": "en-US,en;q=0.9"},
                        timeout=10, allow_redirects=True)
        raw = r.text or ""
        page = raw.lower()
        joined = _joined_from_page_text(raw, username)
        if 'profilestatus:"suspended"' in page.replace(" ", ""):
            return "SUSPENDED", None
        # Suspended accounts return 200 with profileStatus:"Unavailable"
        # and no profile data (verified 2026-12-20 with @ElonJet).
        # NOT_FOUND returns 404 instead, so Unavailable+200 = SUSPENDED.
        if r.status_code == 200 and 'profilestatus:"unavailable"' in page.replace(" ", ""):
            return "SUSPENDED", None
        if any(p in page for p in SUSPENDED_PATTERNS):
            return "SUSPENDED", joined
        if any(p in page for p in NOT_FOUND_PATTERNS):
            return "NOT_FOUND", joined
        if r.status_code == 404:
            return "NOT_FOUND", joined
        if 'property="og:title"' in page or "property='og:title'" in page:
            if f"@{username.lower()}" in page or f"({username.lower()})" in page:
                return "LIVE", joined
        if "log in to x" in page or "sign in to x" in page:
            return "LOGIN_WALL", None
        return "UNKNOWN", joined
    except Exception:
        return "ERROR", None

def check_one(username):
    status, joined = check_via_syndication(username)
    detail = "Syndication"
    if status in ["BLOCKED", "UNKNOWN", "ERROR"]:
        status, joined_html = check_via_html(username)
        detail = "HTML fallback"
        if joined is None:
            joined = joined_html
        if status == "LOGIN_WALL":
            status = "UNKNOWN"
    out = {"username": username, "status": status, "detail": detail,
           "joined": joined.get("joined") if joined else None,
           "joined_display": joined.get("joined_display") if joined else None,
           "joined_partial": bool(joined.get("joined_partial")) if joined else False}
    return out

# ---------- API routes (ei gulo ke frontend call kore) ----------
@app.route("/", methods=["GET", "OPTIONS"])
def home():
    return jsonify({"ok": True, "service": "X Checker Backend", "pin_required": bool(_load_pin()), "endpoints": ["/check?username=<name>", "/check-batch (POST)"]})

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

# ---------- Instagram live check ----------
def check_instagram(username):
    """Instagram live check via check.fb.tools (the checker the user
    verified against), falling back to direct Instagram requests.
    valid -> LIVE, invalid -> SUSPENDED, noexist -> NOT_FOUND."""
    for _attempt in range(3):
     try:
        r = SESSION.post("https://check.fb.tools/api/check/instagram",
                         json={"inputData": [username], "userLang": "en"},
                         headers={"User-Agent": "Mozilla/5.0",
                                  "Referer": "https://check.fb.tools/instagram"},
                         timeout=60)
        if r.status_code == 200:
            data = (r.json().get("data") or [])
            if data:
                name = ((data[0].get("status") or {}).get("name") or "")
                mapping = {"valid": "LIVE", "invalid": "SUSPENDED",
                           "noexist": "NOT_FOUND", "error": "UNKNOWN"}
                if name in mapping and name != "error":
                    return {"username": username, "status": mapping[name]}
     except Exception:
        pass
     time.sleep(1.5)
    return _check_instagram_direct(username)

def _check_instagram_direct(username):

    """Public profile existence check, no login. LIVE / NOT_FOUND / UNKNOWN.
    NOT_FOUND is only returned when Instagram clearly says the user does
    not exist; blocks/rate-limits return UNKNOWN, never NOT_FOUND."""
    ua = ("Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0.6099.43 Mobile Safari/537.36")
    headers = {"User-Agent": ua, "x-ig-app-id": "936619743392459",
               "x-requested-with": "XMLHttpRequest",
               "Referer": "https://www.instagram.com/%s/" % username,
               "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    # Method 1: web_profile_info
    try:
        r = SESSION.get("https://www.instagram.com/api/v1/users/web_profile_info/",
                        params={"username": username}, headers=headers, timeout=15)
        if r.status_code == 200:
            user = (r.json().get("data") or {}).get("user")
            if user:
                return {"username": username, "status": "LIVE",
                        "full_name": user.get("full_name") or "",
                        "followers": ((user.get("edge_followed_by") or {}).get("count"))}
        elif r.status_code == 404:
            # Only trust 404 if the body is the real "user not found" JSON,
            # not an HTML block page.
            try:
                body = r.json()
                if body.get("message") or body.get("status") == "fail":
                    return {"username": username, "status": "NOT_FOUND"}
            except Exception:
                pass
    except Exception:
        pass
    # Method 2: topsearch — exact username match means the account exists
    try:
        r = SESSION.get("https://www.instagram.com/web/search/topsearch/",
                        params={"query": username}, headers=headers, timeout=15)
        if r.status_code == 200:
            for item in (r.json().get("users") or []):
                u = item.get("user") or {}
                if (u.get("username") or "").lower() == username.lower():
                    return {"username": username, "status": "LIVE",
                            "full_name": u.get("full_name") or ""}
    except Exception:
        pass
    # Method 3: profile page HTML
    try:
        r = SESSION.get("https://www.instagram.com/%s/" % username,
                        headers={"User-Agent": ua}, timeout=15)
        if r.status_code == 200:
            text = r.text.lower()
            if ('"username":"%s"' % username.lower()) in text or "edge_followed_by" in text:
                return {"username": username, "status": "LIVE"}
            if "page not found" in text or "sorry, this page" in text:
                return {"username": username, "status": "NOT_FOUND"}
    except Exception:
        pass
    return {"username": username, "status": "UNKNOWN"}

@app.route("/ig-check", methods=["GET", "OPTIONS"])
def ig_check_single():
    username = (request.args.get("username") or "").strip().lstrip("@")
    if not username:
        return jsonify({"error": "username missing, use /ig-check?username=name"}), 400
    return jsonify(check_instagram(username))


@app.route("/ig-debug", methods=["GET", "OPTIONS"])
def ig_debug():
    """Show exactly what check.fb.tools answers from this phone."""
    try:
        r = SESSION.post("https://check.fb.tools/api/check/instagram",
                         json={"inputData": ["instagram"], "userLang": "en"},
                         headers={"User-Agent": "Mozilla/5.0",
                                  "Referer": "https://check.fb.tools/instagram"},
                         timeout=60)
        return jsonify({"http": r.status_code, "body": r.text[:500]})
    except Exception as e:
        return jsonify({"error": str(e)})

@app.route("/ig-batch", methods=["POST", "OPTIONS"])
def ig_batch():
    """Send the whole list to check.fb.tools in one go, like their own
    page does, and return every result at once."""
    data = request.get_json(silent=True) or {}
    usernames = [str(u).strip().lstrip("@") for u in (data.get("usernames") or [])
                 if str(u).strip()]
    mapping = {"valid": "LIVE", "invalid": "SUSPENDED",
               "noexist": "NOT_FOUND", "error": "UNKNOWN"}
    out = {}
    for i in range(0, len(usernames), 500):
        chunk = usernames[i:i + 500]
        for _attempt in range(3):
            try:
                r = SESSION.post("https://check.fb.tools/api/check/instagram",
                                 json={"inputData": chunk, "userLang": "en"},
                                 headers={"User-Agent": "Mozilla/5.0",
                                          "Referer": "https://check.fb.tools/instagram"},
                                 timeout=300)
                if r.status_code == 200:
                    for item in (r.json().get("data") or []):
                        name = ((item.get("status") or {}).get("name") or "")
                        acct = (item.get("account") or "").lower()
                        if acct and name in mapping:
                            out[acct] = mapping[name]
                    break
            except Exception:
                pass
            time.sleep(2)
    return jsonify({"results": out})

def _fbtools_check(tool, usernames):
    mapping = {"valid": "LIVE", "invalid": "SUSPENDED",
               "noexist": "NOT_FOUND", "error": "UNKNOWN"}
    out = {}
    for i in range(0, len(usernames), 500):
        chunk = usernames[i:i + 500]
        for _attempt in range(3):
            try:
                r = SESSION.post("https://check.fb.tools/api/check/" + tool,
                                 json={"inputData": chunk, "userLang": "en"},
                                 headers={"User-Agent": "Mozilla/5.0",
                                          "Referer": "https://check.fb.tools/" + tool},
                                 timeout=300)
                if r.status_code == 200:
                    for item in (r.json().get("data") or []):
                        name = ((item.get("status") or {}).get("name") or "")
                        acct = (item.get("account") or "").lower()
                        if acct and name in mapping:
                            out[acct] = mapping[name]
                    break
            except Exception:
                pass
            time.sleep(2)
    return out

@app.route("/fb-check", methods=["GET", "OPTIONS"])
def fb_check_single():
    username = (request.args.get("username") or "").strip().lstrip("@")
    if not username:
        return jsonify({"error": "username missing"}), 400
    res = _fbtools_check("facebook", [username])
    return jsonify({"username": username,
                    "status": res.get(username.lower(), "UNKNOWN")})

@app.route("/fb-batch", methods=["POST", "OPTIONS"])
def fb_batch():
    data = request.get_json(silent=True) or {}
    usernames = [str(u).strip().lstrip("@") for u in (data.get("usernames") or [])
                 if str(u).strip()]
    return jsonify({"results": _fbtools_check("facebook", usernames)})

# ---------- Snapchat ----------
def check_snapchat(username):
    """Snapchat add-page: 200 = account ache (LIVE), 404 = nai."""
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
    for _attempt in range(2):
        try:
            r = SESSION.get("https://www.snapchat.com/add/" + username,
                            headers={"User-Agent": ua}, timeout=15)
            if r.status_code == 200:
                return {"username": username, "status": "LIVE"}
            if r.status_code == 404:
                return {"username": username, "status": "NOT_FOUND"}
        except Exception:
            pass
        time.sleep(1)
    return {"username": username, "status": "UNKNOWN"}

@app.route("/snap-check", methods=["GET", "OPTIONS"])
def snap_check_single():
    username = (request.args.get("username") or "").strip().lstrip("@")
    if not username:
        return jsonify({"error": "username missing"}), 400
    return jsonify(check_snapchat(username))

@app.route("/snap-batch", methods=["POST", "OPTIONS"])
def snap_batch():
    from concurrent.futures import ThreadPoolExecutor
    data = request.get_json(silent=True) or {}
    usernames = [str(u).strip().lstrip("@") for u in (data.get("usernames") or [])
                 if str(u).strip()]
    out = {}
    if usernames:
        with ThreadPoolExecutor(max_workers=10) as ex:
            for res in ex.map(check_snapchat, usernames):
                out[res["username"].lower()] = res["status"]
    return jsonify({"results": out})

if __name__ == "__main__":
    # 0.0.0.0 dile eki WiFi / network er onno device thekeo call kora jay
    # threaded=True: ekadhik check ek sathe asleo block hobe na
    print("PIN gate:", "ON" if _load_pin() else "OFF (open to anyone)")
    for _try in range(15):
        try:
            app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
            break
        except OSError:
            time.sleep(2)  # port still closing after an auto-update restart
