"""
Telegram Group Poster - Backend (userbot)
===========================================
Runs a Telethon MTProto userbot behind a small Flask API that the
website talks to. The website sends the login details, the message
and the list of groups; this server does the posting.

INSTALL (Termux / any Python 3.9+):
    pip install telethon flask

RUN (from this folder):
    python backend.py        # listens on 0.0.0.0:5004

GET API ID / API HASH (free, your own app):
    https://my.telegram.org  ->  API development tools  ->  create an app
    (api_id is a number, api_hash is a string)

LOGIN:
    The website asks for api_id, api_hash and your phone number
    (+8801XXXXXXXXX). Telegram sends an OTP code to your Telegram
    app; enter it on the website (plus your 2FA password if you have
    one). Up to 5 accounts can be logged in at once. Each login
    session is saved under sessions/<phone>.session, so you do NOT
    need an OTP again after a restart.

HOW POSTING WORKS:
    - You write one message and paste group @usernames (or t.me
      links / invite links), one per line.
    - At every scheduled time (Asia/Dhaka) the message is posted to
      the groups one by one, with `delay_seconds` between posts,
      round-robin across your logged-in accounts. The cycle repeats
      every day at the same times.
    - "Post now" runs one cycle immediately.
    - If Telegram answers with a FloodWait, the poster waits exactly
      that many seconds (FloodWaitError.seconds) and then continues
      automatically on its own.
    - Groups that cannot be reached (bad username, private group,
      not a member) are logged as failed and the cycle keeps going.

WARNING:
    This logs in with YOUR OWN Telegram accounts. Posting the same
    message to lots of groups quickly can get an account limited or
    banned by Telegram. Keep the delay generous (30 seconds or more)
    and use your own accounts only.
    Never share your OTP code or 2FA password with anyone. This
    backend never writes OTP codes, passwords or session strings
    to its logs or responses.
"""

import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

from flask import Flask, jsonify, request
from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    SessionPasswordNeededError,
    UserAlreadyParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.messages import ImportChatInviteRequest

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.8 fallback
    from backports.zoneinfo import ZoneInfo  # type: ignore

# ---------------------------------------------------------------- config
PORT = 5004
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
MAX_ACCOUNTS = 5
MIN_DELAY = 5
DEFAULT_DELAY = 30
DEFAULT_TIMES = ["01:00", "03:00", "06:00", "10:00", "15:00", "19:00",
                 "21:00"]
TZ = ZoneInfo("Asia/Dhaka")
LOG_KEEP = 200

app = Flask(__name__)

# ---------------------------------------------------------------- state
# Telethon must live on ONE asyncio loop, in ONE thread. Flask runs in
# other threads, so every Telethon call goes through run_coro().
loop = asyncio.new_event_loop()
_state_lock = threading.Lock()
_accounts = {}   # phone -> {"client", "label", "api_id", "api_hash",
#                  "user": {"id","first_name","username","phone"}}
_pending = {}    # phone -> {"client", "phone_code_hash", "api_id",
#                  "api_hash", "label"}
_config = {      # last started schedule / post-now config
    "message": "",
    "targets": [],       # list of (kind, value, raw)
    "delay": DEFAULT_DELAY,
    "times": list(DEFAULT_TIMES),
    "account_phones": [],  # [] = all logged-in accounts, round-robin
}
_sched = {
    "enabled": False,
    "stop": False,
    "cycle_running": False,
    "current": "",
    "sent": 0,
    "failed": 0,
    "total": 0,
    "next_slot": "",
    "log": [],
}
_sched_event = threading.Event()


def _now_str():
    return datetime.now(TZ).strftime("%H:%M:%S")


def _log(msg):
    with _state_lock:
        _sched["log"].append("[%s] %s" % (_now_str(), msg))
        del _sched["log"][:-LOG_KEEP]


def _set_sched(**kw):
    with _state_lock:
        _sched.update(kw)


def _sched_snapshot():
    with _state_lock:
        snap = dict(_sched)
        snap["log"] = list(_sched["log"])
    with _state_lock:
        snap["accounts"] = [
            {"phone": ph, "label": acc["label"],
             "username": acc["user"].get("username", ""),
             "first_name": acc["user"].get("first_name", "")}
            for ph, acc in _accounts.items()
        ]
        snap["config"] = {
            "delay": _config["delay"],
            "times": list(_config["times"]),
            "groups": len(_config["targets"]),
            "account_phones": list(_config["account_phones"]),
        }
    return snap


def run_coro(coro, timeout=180):
    """Run a coroutine on the Telethon loop thread and wait for it."""
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


def _loop_thread():
    asyncio.set_event_loop(loop)
    loop.run_forever()


threading.Thread(target=_loop_thread, daemon=True).start()


# ---------------------------------------------------------------- cors
@app.before_request
def _cors_preflight():
    if request.method == "OPTIONS":
        resp = jsonify({"ok": True})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "*"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        return resp, 204


@app.after_request
def _cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Private-Network"] = "true"
    return resp


# ---------------------------------------------------------------- helpers
def _sanitize_phone(phone):
    return re.sub(r"[^0-9]", "", phone or "")


def _session_path(phone):
    return os.path.join(SESSIONS_DIR, _sanitize_phone(phone) + ".session")


def _save_accounts_file():
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    data = {}
    for ph, acc in _accounts.items():
        data[ph] = {"label": acc["label"], "api_id": acc["api_id"],
                    "api_hash": acc["api_hash"],
                    "username": acc["user"].get("username", ""),
                    "first_name": acc["user"].get("first_name", "")}
    tmp = ACCOUNTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ACCOUNTS_FILE)


def _load_accounts_file():
    if not os.path.exists(ACCOUNTS_FILE):
        return {}
    try:
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _clean_target(raw):
    """Normalise one line from the website into a post target.

    Returns ("invite", hash, raw) for invite links,
    ("username", name, raw) for usernames/links, or
    ("invalid", raw, raw) for lines that cannot be a group.
    """
    t = (raw or "").strip()
    if not t:
        return None
    low = t.lower()
    if "joinchat/" in low:
        return ("invite", t.split("joinchat/")[-1].strip("/"), raw)
    if "/+" in t:
        return ("invite", t.split("/+")[-1].strip("/"), raw)
    # Strip scheme and known Telegram domains, incl. the /s/ preview path.
    t = re.sub(r"^https?://", "", t, flags=re.I)
    t = re.sub(r"^www\.", "", t, flags=re.I)
    low = t.lower()
    for dom in ("telegram.me/", "t.me/"):
        if low.startswith(dom):
            t = t[len(dom):]
            low = t.lower()
            break
    if low.startswith("s/"):
        t = t[2:]
    t = t.split("?")[0].split("/")[0].lstrip("@")
    if not t or len(t) < 5 or not re.fullmatch(r"[A-Za-z0-9_]+", t):
        return ("invalid", t, raw)
    return ("username", t, raw)


def _parse_targets(raw):
    """Split pasted text into targets. Returns (targets, invalid_count)."""
    if isinstance(raw, str):
        lines = [ln.strip() for ln in raw.splitlines()]
    elif isinstance(raw, list):
        lines = [str(x).strip() for x in raw]
    else:
        lines = []
    targets, invalid = [], 0
    for ln in lines:
        t = _clean_target(ln)
        if t is None:
            continue
        if t[0] == "invalid":
            invalid += 1
        targets.append(t)
    return targets, invalid


def _parse_delay(value):
    """Validate the delay between posts. Returns (delay, error).

    Any integer >= MIN_DELAY is accepted as-is; nothing is silently
    clamped. Default DEFAULT_DELAY when the value is missing.
    """
    if value is None or value == "":
        return DEFAULT_DELAY, None
    try:
        delay = int(value)
    except (TypeError, ValueError):
        return None, "Delay must be a whole number of seconds."
    if delay < MIN_DELAY:
        return None, ("Delay must be at least %d seconds "
                      "(short delays risk FloodWait / account limits)."
                      % MIN_DELAY)
    return delay, None


def _parse_times(value):
    """Validate a list of HH:MM schedule times. Returns (times, error)."""
    if value is None:
        return list(DEFAULT_TIMES), None
    if not isinstance(value, list) or not value:
        return None, "Give at least one schedule time."
    times = set()
    for v in value:
        s = str(v).strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s):
            return None, "Bad time: %s (use HH:MM, 24-hour)." % s
        times.add(s)
    return sorted(times), None


def _next_slot(times, now=None):
    """Next scheduled slot as an aware Asia/Dhaka datetime.

    Slots later today win; otherwise the first slot tomorrow. A slot
    exactly at `now` counts as due (returns now's slot).
    """
    now = now or datetime.now(TZ)
    today = now.date()
    for s in sorted(times):
        hh, mm = int(s[:2]), int(s[3:5])
        cand = datetime(today.year, today.month, today.day, hh, mm,
                        tzinfo=TZ)
        if cand >= now.replace(second=0, microsecond=0):
            return cand
    first = sorted(times)[0]
    hh, mm = int(first[:2]), int(first[3:5])
    nxt = today + timedelta(days=1)
    return datetime(nxt.year, nxt.month, nxt.day, hh, mm, tzinfo=TZ)


def _pick_account(phones, idx):
    """Round-robin pick from the usable account phones."""
    return phones[idx % len(phones)]


async def _sleep_interruptible(seconds):
    """Sleep in 1s chunks so Stop works during long waits."""
    end = time.time() + max(0, seconds)
    while time.time() < end:
        with _state_lock:
            if _sched["stop"]:
                return False
        await asyncio.sleep(1)
    return True


async def _resolve_entity(client, target):
    """Turn a parsed target into a Telethon entity for posting."""
    kind, value, _raw = target
    if kind == "username":
        return await client.get_entity(value)
    # Invite link: resolve it; join first if not a member yet.
    try:
        return await client.get_entity("https://t.me/+" + value)
    except Exception:
        pass
    result = await client(ImportChatInviteRequest(value))
    if getattr(result, "chats", None):
        return result.chats[0]
    raise ValueError("Could not open this invite link.")


async def _post_one(client, target):
    """Post the message to one target. Returns (ok, note).

    FloodWaits are waited out inside here (up to 3 times per group).
    """
    kind, value, raw = target
    label = "%s (%s)" % (value, kind)
    for _attempt in range(3):
        try:
            entity = await _resolve_entity(client, target)
            await client.send_message(entity, _config["message"])
            return True, "Posted to %s" % label
        except FloodWaitError as e:
            _set_sched(waiting=True)
            _log("Flood wait: %d seconds before continuing..." % e.seconds)
            ok = await _sleep_interruptible(e.seconds)
            _set_sched(waiting=False)
            if not ok:
                return False, "Stopped during flood wait: %s" % label
        except UserAlreadyParticipantError:
            try:
                entity = await client.get_entity(
                    "https://t.me/+" + value)
                await client.send_message(entity, _config["message"])
                return True, "Posted to %s" % label
            except Exception as e2:  # noqa: BLE001
                return False, "%s: %s" % (label, str(e2)[:100])
        except (UsernameNotOccupiedError, UsernameInvalidError):
            return False, "No such group: %s" % label
        except (InviteHashInvalidError, InviteHashExpiredError):
            return False, "Bad or expired invite: %s" % label
        except ChannelPrivateError:
            return False, "Private group / not a member: %s" % label
        except Exception as e:  # noqa: BLE001 - keep the cycle going
            return False, "%s: %s" % (label, str(e)[:100])
    return False, "Flood wait too many times: %s" % label


async def _post_cycle():
    """One full pass over the group list. Runs on the Telethon loop."""
    with _state_lock:
        phones = list(_config["account_phones"]) or list(_accounts.keys())
        targets = list(_config["targets"])
        delay = _config["delay"]
    live = []
    for ph in phones:
        acc = _accounts.get(ph)
        if acc is not None:
            live.append((ph, acc))
    if not live:
        _log("No logged-in account to post with.")
        _set_sched(cycle_running=False, current="")
        return
    _set_sched(cycle_running=True, total=len(targets), sent=0, failed=0,
               current="")
    _log("Cycle started: %d groups, %d account(s), %ds delay."
         % (len(targets), len(live), delay))
    sent = failed = 0
    for i, target in enumerate(targets):
        with _state_lock:
            if _sched["stop"]:
                break
        ph, acc = live[i % len(live)]
        _set_sched(current="%s via %s"
                   % (target[1], acc["label"] or ph))
        if target[0] == "invalid":
            failed += 1
            _log("Failed (bad group line): %s" % target[2])
            _set_sched(failed=failed)
            continue
        try:
            ok, note = await _post_one(acc["client"], target)
        except Exception as e:  # noqa: BLE001
            ok, note = False, "Error: %s" % str(e)[:100]
        _log("%s [%s]" % (note, acc["label"] or ph))
        if ok:
            sent += 1
        else:
            failed += 1
        _set_sched(sent=sent, failed=failed)
        if i + 1 >= len(targets):
            break
        with _state_lock:
            stopped = _sched["stop"]
        if stopped:
            break
        if not await _sleep_interruptible(delay):
            break
    with _state_lock:
        was_stopped = _sched["stop"]
    _set_sched(cycle_running=False, current="")
    if was_stopped:
        _log("Cycle stopped by user.")
    else:
        _log("Cycle finished: %d sent, %d failed." % (sent, failed))


def _scheduler_thread():
    """Wait for each scheduled time, then run a posting cycle."""
    while True:
        _sched_event.wait(1)
        with _state_lock:
            enabled = _sched["enabled"]
            stop = _sched["stop"]
        if not enabled:
            continue
        if stop:
            _set_sched(enabled=False, stop=False)
            _log("Scheduler stopped.")
            continue
        nxt = _next_slot(_config["times"])
        _set_sched(next_slot=nxt.strftime("%Y-%m-%d %H:%M"))
        # Sleep until the slot, in 1s chunks, watching for stop.
        while True:
            with _state_lock:
                if _sched["stop"] or not _sched["enabled"]:
                    break
            if datetime.now(TZ) >= nxt:
                break
            time.sleep(1)
        with _state_lock:
            go = _sched["enabled"] and not _sched["stop"]
        if not go:
            continue
        _log("Scheduled time reached (%s), starting cycle."
             % nxt.strftime("%H:%M"))
        try:
            run_coro(_post_cycle(), timeout=6 * 3600)
        except Exception as e:  # noqa: BLE001
            _log("Cycle error: %s" % str(e)[:120])
            _set_sched(cycle_running=False, current="")
        # Avoid re-running the same slot: wait until the minute passes.
        while datetime.now(TZ) < nxt + timedelta(minutes=1):
            time.sleep(1)


threading.Thread(target=_scheduler_thread, daemon=True).start()


# ---------------------------------------------------------------- login
async def _make_client(api_id, api_hash):
    client = TelegramClient(StringSession(), api_id, api_hash, loop=loop)
    await client.connect()
    return client


async def _restore_sessions():
    saved = _load_accounts_file()
    if not saved:
        return
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    for phone, info in saved.items():
        path = _session_path(phone)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                session_str = f.read().strip()
            if not session_str:
                continue
            client = TelegramClient(StringSession(session_str),
                                    int(info["api_id"]), info["api_hash"],
                                    loop=loop)
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                continue
            me = await client.get_me()
            _accounts[phone] = {
                "client": client, "label": info.get("label") or phone,
                "api_id": int(info["api_id"]),
                "api_hash": info["api_hash"],
                "user": {"id": me.id, "first_name": me.first_name or "",
                         "username": me.username or "",
                         "phone": me.phone or phone}}
            _log("Session restored: %s (@%s)"
                 % (info.get("label") or phone, me.username or "?"))
        except Exception as e:  # noqa: BLE001 - bad saved session, relogin
            _log("Saved session for %s not usable (%s), login needed."
                 % (phone, str(e)[:60]))


async def _send_code(api_id, api_hash, phone, label):
    if phone in _accounts:
        acc = _accounts[phone]
        return {"ok": True, "already_logged_in": True,
                "user": dict(acc["user"]), "label": acc["label"]}
    if phone in _pending:
        try:
            await _pending[phone]["client"].disconnect()
        except Exception:
            pass
        del _pending[phone]
    client = await _make_client(api_id, api_hash)
    sent = await client.send_code_request(phone)
    _pending[phone] = {"client": client,
                       "phone_code_hash": sent.phone_code_hash,
                       "api_id": api_id, "api_hash": api_hash,
                       "label": label or phone}
    return {"ok": True, "already_logged_in": False,
            "phone_code_hash": sent.phone_code_hash}


async def _verify_code(phone, code, password, phone_code_hash):
    pend = _pending.get(phone)
    if pend is None:
        return {"ok": False, "error": "Send the login code first."}
    client = pend["client"]
    pch = phone_code_hash or pend["phone_code_hash"]
    try:
        await client.sign_in(phone, code, phone_code_hash=pch)
    except SessionPasswordNeededError:
        if not password:
            return {"ok": False, "need_password": True,
                    "error": "2FA password needed."}
        await client.sign_in(password=password)
    me = await client.get_me()
    session_str = client.session.save()
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    with open(_session_path(phone), "w", encoding="utf-8") as f:
        f.write(session_str)
    _accounts[phone] = {
        "client": client, "label": pend["label"],
        "api_id": pend["api_id"], "api_hash": pend["api_hash"],
        "user": {"id": me.id, "first_name": me.first_name or "",
                 "username": me.username or "", "phone": me.phone or phone}}
    del _pending[phone]
    _save_accounts_file()
    acc = _accounts[phone]
    return {"ok": True, "label": acc["label"], "user": dict(acc["user"])}


async def _logout(phone):
    acc = _accounts.pop(phone, None)
    if acc is None:
        return {"ok": False, "error": "That account is not logged in."}
    try:
        await acc["client"].disconnect()
    except Exception:
        pass
    try:
        os.remove(_session_path(phone))
    except OSError:
        pass
    _save_accounts_file()
    return {"ok": True}


# ---------------------------------------------------------------- routes
@app.route("/", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "Telegram Group Poster",
                    "accounts": len(_accounts),
                    "max_accounts": MAX_ACCOUNTS})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(force=True, silent=True) or {}
    try:
        api_id = int(data.get("api_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False,
                        "error": "api_id must be a number."}), 400
    api_hash = (data.get("api_hash") or "").strip()
    phone = (data.get("phone") or "").strip()
    label = (data.get("label") or "").strip()
    if not api_id or not api_hash or not phone:
        return jsonify({"ok": False,
                        "error": "api_id, api_hash and phone are required."}), 400
    if phone not in _accounts and len(_accounts) >= MAX_ACCOUNTS:
        return jsonify({"ok": False,
                        "error": "Maximum %d accounts. Logout one first."
                        % MAX_ACCOUNTS}), 400
    try:
        return jsonify(run_coro(_send_code(api_id, api_hash, phone, label),
                                timeout=120))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:200]}), 400


@app.route("/api/verify", methods=["POST"])
def api_verify():
    data = request.get_json(force=True, silent=True) or {}
    phone = (data.get("phone") or "").strip()
    code = (data.get("code") or "").strip()
    password = (data.get("password") or "").strip()
    phone_code_hash = (data.get("phone_code_hash") or "").strip()
    if not phone:
        return jsonify({"ok": False, "error": "Phone number missing."}), 400
    if not code and not password:
        return jsonify({"ok": False, "error": "Enter the login code."}), 400
    try:
        result = run_coro(_verify_code(phone, code, password,
                                       phone_code_hash), timeout=120)
        return jsonify(result)
    except SessionPasswordNeededError:
        return jsonify({"ok": False, "need_password": True,
                        "error": "2FA password needed."})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:200]}), 400


@app.route("/api/accounts", methods=["GET"])
def api_accounts():
    with _state_lock:
        out = [{"phone": ph, "label": acc["label"],
                "username": acc["user"].get("username", ""),
                "first_name": acc["user"].get("first_name", "")}
               for ph, acc in _accounts.items()]
    return jsonify({"ok": True, "accounts": out,
                    "max_accounts": MAX_ACCOUNTS})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    data = request.get_json(force=True, silent=True) or {}
    phone = (data.get("phone") or "").strip()
    if not phone:
        return jsonify({"ok": False, "error": "Phone number missing."}), 400
    try:
        return jsonify(run_coro(_logout(phone), timeout=60))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:200]}), 400


def _read_post_config(data):
    """Validate a start/post-now payload. Returns (cfg, error)."""
    message = (data.get("message") or "").strip()
    if not message:
        return None, "Write the message to post."
    targets, _invalid = _parse_targets(data.get("groups", ""))
    valid = [t for t in targets if t[0] != "invalid"]
    if not valid:
        return None, "Give at least one group username or link."
    delay, err = _parse_delay(data.get("delay_seconds"))
    if err:
        return None, err
    times, err = _parse_times(data.get("schedule_times"))
    if err:
        return None, err
    phones = data.get("account_phones") or []
    if phones:
        unknown = [p for p in phones if p not in _accounts]
        if unknown:
            return None, "Not logged in: %s" % ", ".join(unknown)
    return {"message": message, "targets": targets, "delay": delay,
            "times": times, "account_phones": list(phones)}, None


@app.route("/api/start", methods=["POST"])
def api_start():
    data = request.get_json(force=True, silent=True) or {}
    if not _accounts:
        return jsonify({"ok": False,
                        "error": "Login at least one account first."}), 400
    cfg, err = _read_post_config(data)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    with _state_lock:
        if _sched["enabled"]:
            return jsonify({"ok": False,
                            "error": "The schedule is already running."}), 400
        _config.update(cfg)
        _sched["stop"] = False
        _sched["enabled"] = True
        _sched["sent"] = 0
        _sched["failed"] = 0
    nxt = _next_slot(_config["times"])
    _set_sched(next_slot=nxt.strftime("%Y-%m-%d %H:%M"))
    _log("Schedule started: %d groups, %ds delay, times %s."
         % (len(cfg["targets"]), cfg["delay"], ", ".join(cfg["times"])))
    return jsonify({"ok": True,
                    "groups": len(cfg["targets"]),
                    "next_slot": nxt.strftime("%Y-%m-%d %H:%M"),
                    "times": cfg["times"], "delay": cfg["delay"]})


@app.route("/api/post-now", methods=["POST"])
def api_post_now():
    data = request.get_json(force=True, silent=True) or {}
    if not _accounts:
        return jsonify({"ok": False,
                        "error": "Login at least one account first."}), 400
    with _state_lock:
        if _sched["cycle_running"]:
            return jsonify({"ok": False,
                            "error": "A posting cycle is already running."}), 400
    # A fresh message/groups in the request replaces the stored config;
    # otherwise reuse the last started config.
    if (data.get("message") or "").strip() or data.get("groups"):
        cfg, err = _read_post_config(data)
        if err:
            return jsonify({"ok": False, "error": err}), 400
        with _state_lock:
            _config.update(cfg)
    elif not _config["targets"]:
        return jsonify({"ok": False,
                        "error": "Nothing to post yet - start a schedule "
                                 "first or send message + groups."}), 400
    with _state_lock:
        _sched["stop"] = False
    loop.call_soon_threadsafe(
        lambda: asyncio.ensure_future(_post_cycle(), loop=loop))
    return jsonify({"ok": True, "groups": len(_config["targets"])})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    _set_sched(stop=True, enabled=False)
    _log("Stop requested, finishing the current step...")
    return jsonify({"ok": True})


@app.route("/api/status", methods=["GET"])
def api_status():
    return jsonify(_sched_snapshot())


# ---------------------------------------------------------------- main
if __name__ == "__main__":
    loop.call_soon_threadsafe(
        lambda: asyncio.ensure_future(_restore_sessions(), loop=loop))
    print("Telegram Group Poster backend on http://127.0.0.1:%d" % PORT,
          flush=True)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
