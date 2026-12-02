"""
Telegram Group Auto Joiner - Backend (userbot)
================================================
Runs a Telethon MTProto userbot behind a small Flask API that the
website talks to. The website sends the login details and the list of
groups; this server does the joining.

INSTALL (Termux / any Python 3.9+):
    pip install telethon flask

RUN:
    python bot5.py           # listens on 0.0.0.0:5001

GET API ID / API HASH:
    https://my.telegram.org  ->  API development tools  ->  create an app
    (api_id is a number, api_hash is a string)

LOGIN:
    The website asks for api_id, api_hash and your phone number
    (+8801XXXXXXXXX). Telegram sends an OTP code to your Telegram app;
    enter it on the website (plus your 2FA password if you have one).
    The login session is saved to session.txt, so you do NOT need an
    OTP again after a restart.

HOW JOINING WORKS:
    - You paste group @usernames (or t.me/joinchat invite links) on
      the website, one per line.
    - The bot joins them one by one.
    - After every `batch_size` joins (default 4) it pauses
      `batch_pause` seconds (default 60).
    - If Telegram answers with a FloodWait, the bot waits exactly
      that many seconds (FloodWaitError.seconds) and then continues
      automatically on its own.
    - Groups you already joined are skipped, bad usernames are
      logged as failed, and the job keeps going with the rest.

WARNING:
    This logs in with YOUR OWN Telegram account. Joining lots of
    groups quickly can get your account limited or banned by
    Telegram. Use your own account only, keep the batches small
    and the pauses generous.
"""

import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime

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
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

# ---------------------------------------------------------------- config
PORT = 5001
SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "session.txt")

app = Flask(__name__)

# ---------------------------------------------------------------- state
# Telethon must live on ONE asyncio loop, in ONE thread. Flask runs in
# other threads, so every Telethon call goes through run_coro().
loop = asyncio.new_event_loop()
_holder = {"client": None, "api_id": None, "api_hash": None, "phone": None,
           "phone_code_hash": None}
_job_lock = threading.Lock()
_job = {
    "running": False,
    "total": 0,
    "done": 0,
    "joined": 0,
    "failed": 0,
    "skipped": 0,
    "current": "",
    "waiting": False,
    "wait_seconds": 0,
    "wait_until": 0,
    "stop": False,
    "log": [],
}
_user = {"logged_in": False, "id": None, "first_name": "", "username": "",
         "phone": ""}


def _now():
    return datetime.now().strftime("%H:%M:%S")


def _log(msg):
    with _job_lock:
        _job["log"].append("[%s] %s" % (_now(), msg))
        del _job["log"][:-200]


def _set_job(**kw):
    with _job_lock:
        _job.update(kw)


def _job_snapshot():
    with _job_lock:
        return dict(_job, log=list(_job["log"]))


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
def _clean_target(raw):
    """Normalise one pasted line into a join target, whatever its format.

    Accepts: username, @username, t.me/username, https://t.me/username,
    https://telegram.me/username, www.t.me/username, t.me/s/username,
    t.me/joinchat/<hash>, t.me/+<hash> (with or without https://, www.,
    trailing slash, ?query or #fragment), any letter case.

    Returns ("invite", hash), ("username", name),
    ("invalid", reason) or None for a blank line.
    """
    original = (raw or "").strip()
    if not original:
        return None
    t = original.strip()

    # Invite links first: the hash sits after joinchat/ or /+ .
    m = re.search(r"joinchat/([^/?#\s]+)", t, re.IGNORECASE)
    if m:
        return ("invite", m.group(1))
    m = re.search(r"/\+([^/?#\s]+)", t)
    if m:
        return ("invite", m.group(1))
    if re.match(r"^\+[A-Za-z0-9_-]{10,}$", t):
        return ("invite", t[1:])

    # Strip URL scheme, www. and @, then known Telegram domains.
    t = re.sub(r"^https?://", "", t, flags=re.IGNORECASE)
    t = re.sub(r"^www\.", "", t, flags=re.IGNORECASE)
    t = t.lstrip("@").strip()
    low = t.lower()
    for domain in ("t.me/", "telegram.me/"):
        if low.startswith(domain):
            t = t[len(domain):]
            low = t.lower()
            break

    # Public preview links look like t.me/s/<username> — drop the "s".
    if low.startswith("s/"):
        t = t[2:]
        low = t.lower()

    # Private channel message links (t.me/c/...) have no username to join.
    if low.startswith("c/"):
        return ("invalid",
                "Private channel link, no username to join: %s" % original)

    # Whatever is left must be one bare username.
    name = t.split("/")[0].split("?")[0].split("#")[0].strip()
    if not name:
        return ("invalid", "Empty username: %s" % original)
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]{4,31}$", name):
        return ("invalid", "Not a valid username: %s" % original)
    return ("username", name)


async def _sleep_interruptible(seconds):
    """Sleep in 1s chunks so the Stop button works during long waits."""
    end = time.time() + max(0, seconds)
    while time.time() < end:
        with _job_lock:
            if _job["stop"]:
                return False
        await asyncio.sleep(1)
    return True


async def _join_one(target):
    """Join one target. Returns (status, message).

    status: joined | skipped | failed
    FloodWaits are waited out inside here (up to 5 times per target).
    """
    kind, value = target
    if kind == "invalid":
        # _clean_target could not read this line as a username or link.
        return ("failed", value)
    for attempt in range(5):
        try:
            client = _holder["client"]
            if kind == "invite":
                await client(ImportChatInviteRequest(value))
            else:
                await client(JoinChannelRequest(value))
            return ("joined", "Joined %s" % value)
        except FloodWaitError as e:
            _set_job(waiting=True, wait_seconds=e.seconds,
                     wait_until=time.time() + e.seconds)
            _log("Flood wait: %d seconds before continuing..." % e.seconds)
            ok = await _sleep_interruptible(e.seconds)
            _set_job(waiting=False, wait_seconds=0, wait_until=0)
            if not ok:
                return ("failed", "Stopped during flood wait")
        except UserAlreadyParticipantError:
            return ("skipped", "Already a member: %s" % value)
        except (UsernameNotOccupiedError, UsernameInvalidError):
            return ("failed", "No such group/user: %s" % value)
        except (InviteHashInvalidError, InviteHashExpiredError):
            return ("failed", "Bad or expired invite link: %s" % value)
        except ChannelPrivateError:
            return ("failed", "Private group, cannot join: %s" % value)
        except Exception as e:  # noqa: BLE001 - keep the job going
            return ("failed", "%s: %s" % (value, str(e)[:120]))
    return ("failed", "Flood wait too many times: %s" % value)


async def _join_worker(targets, batch_size, delay, batch_pause):
    _set_job(running=True, total=len(targets), done=0, joined=0, failed=0,
             skipped=0, current="", waiting=False, wait_seconds=0,
             wait_until=0, stop=False)
    _log("Starting: %d groups, batch of %d" % (len(targets), batch_size))
    for i, target in enumerate(targets):
        with _job_lock:
            if _job["stop"]:
                break
        _set_job(current="%s (%s)" % (target[1], target[0]))
        status, msg = await _join_one(target)
        _log(msg)
        with _job_lock:
            _job["done"] += 1
            if status == "joined":
                _job["joined"] += 1
            elif status == "skipped":
                _job["skipped"] += 1
            else:
                _job["failed"] += 1
        with _job_lock:
            stopped = _job["stop"]
        if stopped or i + 1 >= len(targets):
            break
        # Pause between joins; a longer pause after every full batch.
        if (i + 1) % batch_size == 0:
            if batch_pause > 0:
                _log("Batch of %d done, waiting %d seconds..."
                     % (batch_size, batch_pause))
                if not await _sleep_interruptible(batch_pause):
                    break
        elif delay > 0:
            if not await _sleep_interruptible(delay):
                break
    with _job_lock:
        was_stopped = _job["stop"]
    _set_job(running=False, current="")
    if was_stopped:
        _log("Stopped by user.")
    else:
        _log("Finished: %d joined, %d skipped, %d failed."
             % (_job["joined"], _job["skipped"], _job["failed"]))


async def _make_client(api_id, api_hash):
    client = TelegramClient(StringSession(), api_id, api_hash, loop=loop)
    await client.connect()
    return client


async def _restore_session():
    """On startup, reuse session.txt if it exists."""
    if not os.path.exists(SESSION_FILE):
        return
    try:
        with open(SESSION_FILE, "r", encoding="utf-8") as f:
            session_str = f.read().strip()
        if not session_str:
            return
        client = TelegramClient(StringSession(session_str), 0, "x", loop=loop)
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            _holder["client"] = client
            _user.update(logged_in=True, id=me.id,
                         first_name=me.first_name or "",
                         username=me.username or "",
                         phone=me.phone or "")
            _log("Session restored, logged in as %s"
                 % (me.username or me.first_name))
        else:
            await client.disconnect()
    except Exception as e:  # noqa: BLE001 - no saved session, login fresh
        _log("Saved session not usable (%s), login needed." % str(e)[:80])


async def _send_code(api_id, api_hash, phone):
    if _holder["client"] is not None:
        try:
            if await _holder["client"].is_user_authorized():
                me = await _holder["client"].get_me()
                _user.update(logged_in=True, id=me.id,
                             first_name=me.first_name or "",
                             username=me.username or "",
                             phone=me.phone or "")
                return {"ok": True, "already_logged_in": True,
                        "user": dict(_user)}
        except Exception:
            pass
        try:
            await _holder["client"].disconnect()
        except Exception:
            pass
        _holder["client"] = None
    client = await _make_client(api_id, api_hash)
    sent = await client.send_code_request(phone)
    _holder.update(client=client, api_id=api_id, api_hash=api_hash,
                   phone=phone, phone_code_hash=sent.phone_code_hash)
    return {"ok": True, "already_logged_in": False}


async def _verify_code(phone, code, password):
    client = _holder["client"]
    if client is None:
        return {"ok": False, "error": "Send the OTP code first."}
    try:
        await client.sign_in(phone, code,
                             phone_code_hash=_holder["phone_code_hash"])
    except SessionPasswordNeededError:
        if not password:
            return {"ok": False, "need_password": True,
                    "error": "2FA password needed."}
        await client.sign_in(password=password)
    me = await client.get_me()
    session_str = client.session.save()
    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        f.write(session_str)
    _user.update(logged_in=True, id=me.id, first_name=me.first_name or "",
                 username=me.username or "", phone=me.phone or "")
    return {"ok": True, "user": dict(_user)}


async def _get_me():
    client = _holder["client"]
    if client is None:
        return {"logged_in": False}
    try:
        if not await client.is_user_authorized():
            return {"logged_in": False}
        me = await client.get_me()
        _user.update(logged_in=True, id=me.id,
                     first_name=me.first_name or "",
                     username=me.username or "", phone=me.phone or "")
        return {"logged_in": True, "user": dict(_user)}
    except Exception as e:  # noqa: BLE001
        return {"logged_in": False, "error": str(e)[:120]}


# ---------------------------------------------------------------- routes
@app.route("/", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "Telegram Auto Joiner",
                    "logged_in": _user["logged_in"]})


@app.route("/api/me", methods=["GET"])
def me():
    try:
        return jsonify(run_coro(_get_me()))
    except Exception as e:  # noqa: BLE001
        return jsonify({"logged_in": False, "error": str(e)[:120]})


@app.route("/api/send-code", methods=["POST"])
def send_code():
    data = request.get_json(force=True, silent=True) or {}
    try:
        api_id = int(data.get("api_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "api_id must be a number."}), 400
    api_hash = (data.get("api_hash") or "").strip()
    phone = (data.get("phone") or "").strip()
    if not api_id or not api_hash or not phone:
        return jsonify({"ok": False,
                        "error": "api_id, api_hash and phone are required."}), 400
    try:
        return jsonify(run_coro(_send_code(api_id, api_hash, phone),
                                timeout=120))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:200]}), 400


@app.route("/api/verify-code", methods=["POST"])
def verify_code():
    data = request.get_json(force=True, silent=True) or {}
    phone = (data.get("phone") or "").strip() or _holder["phone"] or ""
    code = (data.get("code") or "").strip()
    password = (data.get("password") or "").strip()
    if not code and not password:
        return jsonify({"ok": False, "error": "Enter the OTP code."}), 400
    try:
        result = run_coro(_verify_code(phone, code, password), timeout=120)
        return jsonify(result)
    except SessionPasswordNeededError:
        return jsonify({"ok": False, "need_password": True,
                        "error": "2FA password needed."})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:200]}), 400


@app.route("/api/start", methods=["POST"])
def start():
    data = request.get_json(force=True, silent=True) or {}
    raw = data.get("usernames", "")
    if isinstance(raw, str):
        lines = [ln.strip() for ln in raw.splitlines()]
    elif isinstance(raw, list):
        lines = [str(x).strip() for x in raw]
    else:
        lines = []
    targets = []
    for ln in lines:
        t = _clean_target(ln)
        if t is not None:
            targets.append(t)
    if not targets:
        return jsonify({"ok": False,
                        "error": "Give at least one group username or link."}), 400
    if _holder["client"] is None or not _user["logged_in"]:
        return jsonify({"ok": False,
                        "error": "Login first (send OTP and verify)."}), 400
    with _job_lock:
        if _job["running"]:
            return jsonify({"ok": False,
                            "error": "A job is already running."}), 400
    try:
        batch_size = max(1, int(data.get("batch_size") or 4))
    except (TypeError, ValueError):
        batch_size = 4
    try:
        delay = max(0, int(data.get("delay") or 5))
    except (TypeError, ValueError):
        delay = 5
    try:
        batch_pause = max(0, int(data.get("batch_pause") or 60))
    except (TypeError, ValueError):
        batch_pause = 60
    with _job_lock:
        _job["log"] = []
        _job["stop"] = False
    loop.call_soon_threadsafe(
        lambda: asyncio.ensure_future(
            _join_worker(targets, batch_size, delay, batch_pause), loop=loop))
    return jsonify({"ok": True, "total": len(targets),
                    "batch_size": batch_size})


@app.route("/api/status", methods=["GET"])
def status():
    snap = _job_snapshot()
    snap["logged_in"] = _user["logged_in"]
    snap["user"] = dict(_user)
    return jsonify(snap)


@app.route("/api/stop", methods=["POST"])
def stop():
    _set_job(stop=True)
    _log("Stop requested, finishing the current step...")
    return jsonify({"ok": True})


# ---------------------------------------------------------------- main
if __name__ == "__main__":
    loop.call_soon_threadsafe(
        lambda: asyncio.ensure_future(_restore_session(), loop=loop))
    print("Telegram Auto Joiner backend on http://127.0.0.1:%d" % PORT, flush=True)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
