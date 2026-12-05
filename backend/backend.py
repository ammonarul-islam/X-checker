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
import base64
import hashlib
import hmac
import struct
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

# ---------- X login check (Login check mode) ----------
# Checks an account by actually logging into it with its own password,
# using X's own web login flow (onboarding task.json) with the standard
# web bearer token and a guest token — the same flow x.com/i/flow/login
# uses in a browser.
#
# SAFETY: a password is NEVER logged, NEVER returned in any response and
# NEVER stored. It lives only in a local variable inside one call, and
# every log/detail string below is a fixed generic message.
#
# Categories returned:
#   LIVE           - login succeeded (auth_token cookie / LoginSuccess)
#   SUSPENDED      - X says the account is suspended
#   NOT_FOUND      - X could not find the account
#   WRONG_PASSWORD - the password was rejected
#   LOCKED         - X wants a challenge: 2FA, email/phone code, captcha
#   UNKNOWN        - rate-limited, blocked, or an unexpected response
#   ERROR          - network failure
#
# 2FA: if X asks for a two-factor code (LoginTwoFactorAuthChallenge) and
# the account has a TOTP secret (the 2FA key), the backend generates the
# 6-digit code from that secret and submits it, so 2FA accounts can log
# in too. The 2FA key follows the same hard rules as a password: it is
# NEVER logged, NEVER returned in any response and NEVER stored.
#
# Logins are processed SEQUENTIALLY with a ~2s gap between accounts
# (see check_login_batch). Parallel logins from one IP get accounts
# locked, so the batch endpoint never runs them concurrently.

X_WEB_BEARER = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
GUEST_ACTIVATE_URL = "https://api.x.com/1.1/guest/activate.json"
ONBOARDING_URL = "https://api.x.com/1.1/onboarding/task.json"
LOGIN_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
LOGIN_FLOW_URL = "https://x.com/i/flow/login"

# Browser-like headers for the first, best-effort visit to the login page
# (see _seed_login_session). A real browser sends these on a document
# navigation; sending them makes the visit look like a normal page load
# rather than an API call.
LOGIN_SEED_HEADERS = {
    "User-Agent": LOGIN_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": '"Google Chrome";v="122", "Chromium";v="122", "Not-A.Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "Upgrade-Insecure-Requests": "1",
}

# Subtask versions used by the web login flow. These are the versions the
# web client declares; without them X rejects the flow.
LOGIN_SUBTASK_VERSIONS = {
    "action_list": 2, "alert_dialog": 1, "app_download_cta": 1,
    "check_logged_in_account": 1, "choices_selection": 3,
    "contacts_live_sync_permission_prompt": 0, "cta": 7,
    "email_verification": 2, "end_flow": 1, "enter_date": 1,
    "enter_email": 2, "enter_password": 5, "enter_phone": 2,
    "enter_recaptcha": 1, "enter_text": 5, "enter_username": 2,
    "generic_urt": 3, "in_app_notification": 1,
    "interest_picker": 3, "js_instrumentation": 1,
    "menu_dialog": 1, "notifications_permission_prompt": 2,
    "open_account": 2, "open_link": 1, "phone_verification": 4,
    "privacy_options": 1, "security_key": 3, "select_avatar": 4,
    "select_banner": 2, "topic_selector": 2, "unified_card": 1,
    "upload_media": 1, "user_recommendations_list": 4,
    "user_recommendations_urt": 1, "username_suggestions": 1,
    "web_modal": 1, "welcome": 1,
}

# Subtasks that mean X is asking the user to prove who they are instead
# of letting the login through.
CHALLENGE_SUBTASKS = {
    "LoginTwoFactorAuthChallenge",  # 2FA code
    "LoginAcid",                    # email verification code
    "LoginEnterPhone",              # phone verification
    "LoginEnterDate",               # date of birth check
    "LoginSecurityKey",             # security key
    "LoginEnterRecaptcha",          # captcha
}


def parse_account_line(line):
    """Parse one pasted login line into (username, password, totp_key).

    Accepts 'username:password', 'username password', and
    'username:password:2FAKEY' (the 2FA part is optional). Splits on the
    FIRST ':' or whitespace for the username; the 2FA key, when present,
    is the LAST ':'-separated (or whitespace-separated) part and must look
    like a TOTP secret (base32, at least 16 characters) — otherwise the
    whole remainder is the password, so ':' and spaces inside a password
    are kept. Returns ("", "", "") for a blank or unparsable line. The
    password and 2FA key are returned only so the caller can use them for
    this one login — callers must never log, return or store them.
    """
    if line is None:
        return ("", "", "")
    text = str(line).strip()
    if not text:
        return ("", "", "")
    sep = -1
    for i, ch in enumerate(text):
        if ch == ":" or ch.isspace():
            sep = i
            break
    if sep == -1:
        return (text.lstrip("@"), "", "")
    username = text[:sep].strip().lstrip("@")
    rest = text[sep + 1:].strip().lstrip(":").strip()
    if not rest:
        return (username, "", "")
    password, totp = _split_password_totp(rest)
    return (username, password, totp)


def _looks_like_totp_secret(s):
    """True if s looks like a TOTP secret: base32 chars, >= 16 long."""
    if not s:
        return False
    t = "".join(str(s).split()).upper()
    if len(t) < 16:
        return False
    return all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in t)


def _split_password_totp(rest):
    """Split 'password[:2FAKEY]' into (password, totp_key)."""
    if ":" in rest:
        pw, _, last = rest.rpartition(":")
        if _looks_like_totp_secret(last):
            return (pw.strip(), "".join(last.split()).upper())
        return (rest, "")
    parts = rest.split()
    if len(parts) > 1 and _looks_like_totp_secret(parts[-1]):
        return (" ".join(parts[:-1]), "".join(parts[-1].split()).upper())
    return (rest, "")


def generate_totp(secret, when=None, digits=6, period=30):
    """Generate a TOTP code (RFC 6238, SHA1) from a base32 secret.

    Returns a zero-padded string of `digits` digits, or None if the
    secret is not valid base32. Standard library only, so no new
    dependency is needed in Termux. `when` is a Unix timestamp (default:
    now) — it exists so tests can pin the time.
    """
    if not secret:
        return None
    try:
        key = base64.b32decode("".join(str(secret).split()).upper())
    except Exception:
        return None
    counter = int((time.time() if when is None else when) // period)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _login_headers(guest_token=None, csrf=None):
    headers = {
        "Authorization": "Bearer " + X_WEB_BEARER,
        "User-Agent": LOGIN_UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://x.com/i/flow/login",
        "Origin": "https://x.com",
        "x-twitter-client-language": "en",
        "sec-ch-ua": '"Google Chrome";v="122", "Chromium";v="122", "Not-A.Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
    }
    if guest_token:
        headers["x-guest-token"] = guest_token
    if csrf:
        headers["x-csrf-token"] = csrf
    return headers


def _seed_login_session(session):
    """Best-effort visit to the login page before guest activation.

    A real browser loads https://x.com/i/flow/login first, and that visit
    is what sets the session's ct0 / guest_id cookies — the ct0 cookie is
    then sent back as the x-csrf-token header on the API calls (see
    _onboarding_task). Without this visit the jar is empty and the API
    calls go out without a CSRF token, which X can treat as a bot.

    Best-effort only: any failure (exception, non-200, Cloudflare block)
    is swallowed and the login continues to guest activation as before.
    The response body and cookies are never logged or returned.
    """
    try:
        session.get(LOGIN_FLOW_URL, headers=LOGIN_SEED_HEADERS, timeout=15)
    except Exception:
        pass


def _get_guest_token(session):
    """Activate a guest token for the login flow. Returns the token or None."""
    try:
        r = session.post(
            GUEST_ACTIVATE_URL,
            headers=_login_headers(),
            timeout=15,
        )
        if r.status_code == 429:
            return "RATE_LIMITED"
        if r.status_code != 200:
            return None
        data = r.json()
        token = data.get("guest_token") if isinstance(data, dict) else None
        return token or None
    except Exception:
        return None


def _onboarding_task(session, guest_token, flow_token, subtask_inputs):
    """One step of the login flow. Returns (status_code, parsed_json_or_None)."""
    payload = {
        "flow_name": "login",
        "input_flow_data": {
            "flow_context": {
                "debug_overrides": {},
                "start_location": {"location": "manual_link"},
            },
            "subtask_versions": LOGIN_SUBTASK_VERSIONS,
            "subtask_inputs": subtask_inputs,
        },
    }
    if flow_token:
        payload["flow_token"] = flow_token
    csrf = session.cookies.get("ct0")
    try:
        r = session.post(
            ONBOARDING_URL,
            headers=_login_headers(guest_token, csrf),
            json=payload,
            timeout=15,
        )
        if r.status_code == 429:
            return (429, None)
        try:
            return (r.status_code, r.json())
        except Exception:
            return (r.status_code, None)
    except Exception:
        return (0, None)


def _subtask_ids(data):
    ids = []
    if not isinstance(data, dict):
        return ids
    for sub in data.get("subtasks") or []:
        if isinstance(sub, dict) and sub.get("subtask_id"):
            ids.append(sub["subtask_id"])
    return ids


def _error_texts(data):
    """Every error/message string X put in a flow response, lowercased."""
    texts = []
    if not isinstance(data, dict):
        return texts
    for err in data.get("errors") or []:
        if isinstance(err, dict) and err.get("message"):
            texts.append(str(err["message"]).lower())
    for sub in data.get("subtasks") or []:
        if not isinstance(sub, dict):
            continue
        for key in ("error", "message"):
            val = sub.get(key)
            if isinstance(val, str) and val:
                texts.append(val.lower())
        # error text can sit inside enter_password / enter_text payloads
        for part in ("enter_password", "enter_text"):
            inner = sub.get(part)
            if isinstance(inner, dict):
                for v in inner.values():
                    if isinstance(v, str) and v:
                        texts.append(v.lower())
    return texts


def classify_login_response(data, cookies=None):
    """Map one onboarding task.json response to a login status.

    `cookies` is the session's cookie jar after the call (a login that
    succeeded sets an auth_token cookie). Returns (status, detail) with a
    fixed generic detail — never anything from the request.
    """
    # Definitive success: X set a logged-in session cookie, or the flow
    # reached its success subtask.
    if cookies is not None:
        try:
            if cookies.get("auth_token"):
                return ("LIVE", "Login succeeded")
        except Exception:
            pass
    ids = _subtask_ids(data)
    if "LoginSuccess" in ids:
        return ("LIVE", "Login succeeded")
    if "check_logged_in_account" in ids and not data:
        return ("LIVE", "Login succeeded")

    texts = _error_texts(data)
    blob = " ".join(texts)
    if "suspend" in blob:
        return ("SUSPENDED", "Account suspended")
    if "could not find" in blob or "couldn't find" in blob or "couldnt find" in blob:
        return ("NOT_FOUND", "Account not found")
    if "wrong password" in blob or "incorrect password" in blob or "password you entered" in blob:
        return ("WRONG_PASSWORD", "Wrong password")
    if any(s in ids for s in CHALLENGE_SUBTASKS):
        return ("LOCKED", "Verification required")
    if any(w in blob for w in ("verification code", "two-factor", "two factor",
                               "confirm your identity", "verify your identity",
                               "unusual login", "locked", "verify it's you",
                               "enter the code", "security code")):
        return ("LOCKED", "Verification required")
    if "rate limit" in blob or "too many" in blob:
        return ("UNKNOWN", "Rate limited")
    # Back at the identifier step with no usable next step, or an empty /
    # unreadable response: the flow did not get anywhere.
    return ("UNKNOWN", "Unexpected response")


def check_login_one(username, password, totp=""):
    """Log into one X account and report what happened.

    The password and 2FA key are used only inside this call and are never
    logged, returned or stored. `totp` is the account's TOTP secret (the
    2FA key): if X asks for a two-factor code and a key was given, the
    6-digit code is generated from it and submitted.
    """
    username = (username or "").strip().lstrip("@")
    if not username or not password:
        return {"username": username, "status": "ERROR", "detail": "Missing username or password"}
    session = requests.Session()
    # Best-effort: let the session jar pick up real ct0 / guest_id cookies
    # from the login page first. A failure here never aborts the login.
    _seed_login_session(session)
    guest = _get_guest_token(session)
    if guest == "RATE_LIMITED":
        return {"username": username, "status": "UNKNOWN", "detail": "Rate limited"}
    if not guest:
        return {"username": username, "status": "UNKNOWN", "detail": "Could not start login"}

    # Step 1: enter the identifier (username).
    code, data = _onboarding_task(session, guest, None, [{
        "subtask_id": "LoginEnterUserIdentifierSSO",
        "settings": {
            "enable_signup_sso": True,
            "enable_signin_sso": True,
            "enable_account_duplication_sso": True,
        },
        "enter_text": {
            "hint_text": None,
            "link": "forgot_password",
            "text": username,
        },
    }])
    if code == 0:
        return {"username": username, "status": "ERROR", "detail": "Network error"}
    if code == 429:
        return {"username": username, "status": "UNKNOWN", "detail": "Rate limited"}
    if code == 403:
        # X's front door (Cloudflare bot check) refused the login flow from
        # this network. The same request from the phone's mobile connection
        # may go through; from a datacenter IP it is blocked.
        return {"username": username, "status": "UNKNOWN", "detail": "Blocked by X"}
    if data is None:
        return {"username": username, "status": "UNKNOWN", "detail": "Unexpected response"}
    # A dead end at the identifier step (suspended / not found) is already
    # a final answer — no password step follows.
    status, detail = classify_login_response(data, session.cookies)
    if status in ("SUSPENDED", "NOT_FOUND", "LOCKED", "LIVE"):
        return {"username": username, "status": status, "detail": detail}
    ids = _subtask_ids(data)
    if "LoginEnterPassword" not in ids:
        # No password prompt: whatever X said, it is not a wrong-password
        # case — report the classification (usually UNKNOWN).
        return {"username": username, "status": status, "detail": detail}
    flow_token = data.get("flow_token")

    # Step 2: enter the password.
    code, data = _onboarding_task(session, guest, flow_token, [{
        "subtask_id": "LoginEnterPassword",
        "enter_password": {"password": password},
    }])
    if code == 0:
        return {"username": username, "status": "ERROR", "detail": "Network error"}
    if code == 429:
        return {"username": username, "status": "UNKNOWN", "detail": "Rate limited"}
    if code == 403:
        return {"username": username, "status": "UNKNOWN", "detail": "Blocked by X"}
    if data is None:
        return {"username": username, "status": "UNKNOWN", "detail": "Unexpected response"}
    status, detail = classify_login_response(data, session.cookies)
    if status != "LOCKED" or "LoginTwoFactorAuthChallenge" not in _subtask_ids(data):
        return {"username": username, "status": status, "detail": detail}

    # Step 3: X wants a two-factor code. Without a 2FA key there is nothing
    # to submit, so the account stays LOCKED. With a key, generate the
    # current 6-digit TOTP code and submit it once.
    if not totp:
        return {"username": username, "status": "LOCKED", "detail": "Verification required"}
    code_2fa = generate_totp(totp)
    if not code_2fa:
        return {"username": username, "status": "LOCKED", "detail": "Invalid 2FA key"}
    code, data = _onboarding_task(session, guest, data.get("flow_token"), [{
        "subtask_id": "LoginTwoFactorAuthChallenge",
        "enter_text": {"text": code_2fa},
    }])
    if code == 0:
        return {"username": username, "status": "ERROR", "detail": "Network error"}
    if code == 429:
        return {"username": username, "status": "UNKNOWN", "detail": "Rate limited"}
    if code == 403:
        return {"username": username, "status": "UNKNOWN", "detail": "Blocked by X"}
    if data is None:
        return {"username": username, "status": "UNKNOWN", "detail": "Unexpected response"}
    status, detail = classify_login_response(data, session.cookies)
    if status == "LOCKED":
        blob = " ".join(_error_texts(data))
        if "code" in blob and ("incorrect" in blob or "wrong" in blob or "invalid" in blob):
            detail = "Wrong 2FA code"
    return {"username": username, "status": status, "detail": detail}


def check_login_batch(accounts):
    """Check a list of accounts SEQUENTIALLY, ~2s apart.

    Never parallel: many logins at once from one IP get accounts locked.
    Each item is {"username": ..., "password": ..., "totp": ...} (a plain
    "username:password[:2FAKEY]" string is also accepted). Passwords and
    2FA keys are used only inside check_login_one and never appear in the
    results.
    """
    results = []
    for item in accounts:
        if isinstance(item, dict):
            username = item.get("username") or ""
            password = item.get("password") or ""
            totp = item.get("totp") or item.get("2fa") or ""
        else:
            username, password, totp = parse_account_line(item)
        results.append(check_login_one(username, password, totp))
        time.sleep(2)
    return results


def login_summary(results):
    keys = ["LIVE", "SUSPENDED", "NOT_FOUND", "WRONG_PASSWORD", "LOCKED", "UNKNOWN", "ERROR"]
    return {k: sum(1 for r in results if r["status"] == k) for k in keys}

# ---------- API routes (ei gulo ke frontend call kore) ----------
@app.route("/", methods=["GET", "OPTIONS"])
def home():
    return jsonify({"ok": True, "service": "X Checker Backend", "endpoints": ["/check?username=<name>", "/check-batch (POST)", "/check-login (POST)", "/check-login-batch (POST)"]})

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

# ---------- Login check routes ----------
# Passwords and 2FA keys are accepted only in the request body, used only
# inside check_login_one, and never appear in any response, log or file.
@app.route("/check-login", methods=["POST", "OPTIONS"])
def check_login_single():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip().lstrip("@")
    password = data.get("password") or ""
    totp = data.get("totp") or data.get("2fa") or ""
    if not username or not password:
        return jsonify({"error": "username and password required, send {\"username\": \"...\", \"password\": \"...\"}"}), 400
    return jsonify(check_login_one(username, password, totp))

@app.route("/check-login-batch", methods=["POST", "OPTIONS"])
def check_login_batch_route():
    data = request.get_json(silent=True) or {}
    accounts = data.get("accounts") or []
    if not accounts:
        return jsonify({"error": "accounts list missing, send {\"accounts\": [{\"username\": \"...\", \"password\": \"...\"}]}"}), 400
    if len(accounts) > 200:
        return jsonify({"error": "at most 200 accounts per batch"}), 400
    results = check_login_batch(accounts)
    return jsonify({"results": results, "summary": login_summary(results), "total": len(results)})

if __name__ == "__main__":
    # 0.0.0.0 dile eki WiFi / network er onno device thekeo call kora jay
    # threaded=True: ekadhik check ek sathe asleo block hobe na
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
