#!/usr/bin/env python3
"""
Adda - a small Messenger-style chat + stories backend.
Flask + SQLite, everything in one file.

Run in Termux:
    pip install flask
    python backend.py

Server: http://127.0.0.1:5005
Database (adda.db) and uploaded files (uploads/) live next to this script.
On PythonAnywhere the WSGI file imports `app`; init_db() runs at import.
"""

import base64
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from functools import wraps

from flask import Flask, g, jsonify, request, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "adda.db")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
PORT = 5005

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,20}$")
UPLOAD_NAME_RE = re.compile(r"^[a-f0-9]{32}(\.[a-z0-9]{1,10})?$")
MAX_DISPLAY_NAME = 50
MAX_BIO = 200
MAX_MESSAGE = 2000
MIN_PASSWORD = 6
MAX_PASSWORD = 128
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB (pictures and message files)
MAX_STORY_VIDEO_BYTES = 100 * 1024 * 1024  # 100 MB (story videos only)
# Allow a little multipart overhead above the largest file cap; the exact
# per-kind file size is checked again in save_upload().
app.config["MAX_CONTENT_LENGTH"] = MAX_STORY_VIDEO_BYTES + 1024 * 1024

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp"}
VIDEO_EXTENSIONS = {"mp4", "webm", "mov", "m4v", "3gp"}
# Explicit types so story videos stream with a video content type on every
# platform (mimetypes calls .3gp audio/3gpp, for example).
VIDEO_MIMETYPES = {
    "mp4": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "m4v": "video/mp4",
    "3gp": "video/3gpp",
}
BLOCKED_EXTENSIONS = {
    "exe", "bat", "sh", "py", "js", "html", "htm", "php", "apk",
    "msi", "com", "scr", "jar",
}

# ---------------------------------------------------------------- CORS
ALLOWED_ORIGINS = {
    "https://ammonarul-islam.github.io",
}


def _origin_allowed(origin):
    if not origin:
        return False
    if origin in ALLOWED_ORIGINS:
        return True
    return bool(re.match(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$", origin))


@app.before_request
def handle_options():
    if request.method == "OPTIONS":
        return ("", 204)
    return None


@app.after_request
def add_cors_headers(resp):
    origin = request.headers.get("Origin", "")
    if _origin_allowed(origin):
        resp.headers["Access-Control-Allow-Origin"] = origin
    else:
        # Bearer tokens are used, not cookies, so allowing other origins
        # to read responses does not risk session theft.
        resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


# ---------------------------------------------------------------- database
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _add_column_if_missing(db, table, column, declaration):
    cols = [r[1] for r in db.execute("PRAGMA table_info(%s)" % table).fetchall()]
    if column not in cols:
        db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, declaration))


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row  # cleanup_stories() reads rows by name
    db.executescript(
        """
        DROP TABLE IF EXISTS comments;
        DROP TABLE IF EXISTS likes;
        DROP TABLE IF EXISTS posts;
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            bio TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS friendships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requester_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            addressee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            status TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
            created_at INTEGER NOT NULL,
            UNIQUE (requester_id, addressee_id)
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            receiver_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            body TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            image_name TEXT NOT NULL,
            media_type TEXT NOT NULL DEFAULT 'image',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS story_reactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            story_id INTEGER NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reaction TEXT NOT NULL CHECK (reaction IN ('like', 'love', 'haha', 'sad')),
            created_at INTEGER NOT NULL,
            UNIQUE (story_id, user_id)
        );
        """
    )
    # Backward-compatible additions for databases created by the old version.
    _add_column_if_missing(db, "messages", "attachment_name", "TEXT")
    _add_column_if_missing(db, "messages", "attachment_original", "TEXT")
    _add_column_if_missing(db, "messages", "attachment_size", "INTEGER")
    _add_column_if_missing(db, "messages", "attachment_type", "TEXT")
    _add_column_if_missing(db, "messages", "delivered_at", "INTEGER")
    _add_column_if_missing(db, "messages", "seen_at", "INTEGER")
    _add_column_if_missing(db, "users", "avatar_name", "TEXT")
    # Stories used to be pictures only; existing rows are images.
    _add_column_if_missing(
        db, "stories", "media_type", "TEXT NOT NULL DEFAULT 'image'"
    )
    db.commit()
    cleanup_stories(db)  # expired stories (row + file) go at startup too
    db.close()


# ---------------------------------------------------------------- helpers
def now():
    return int(time.time())


def err(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def avatar_url_of(row):
    try:
        name = row["avatar_name"]
    except (IndexError, KeyError):
        name = None
    return ("/uploads/" + name) if name else None


def public_user(row):
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "bio": row["bio"],
        "avatar_url": avatar_url_of(row),
        "created_at": row["created_at"],
    }


def json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def clean_text(value, max_len, required=True):
    if not isinstance(value, str):
        return None if required else ""
    value = value.strip()
    if len(value) > max_len or (required and not value):
        return None
    return value


def current_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    if not token:
        return None
    return get_db().execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token = ?",
        (token,),
    ).fetchone()


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return err("You are not logged in. Please log in again.", 401)
        g.user = user
        return view(*args, **kwargs)

    return wrapper


def make_session(user_id):
    token = secrets.token_urlsafe(32)
    db = get_db()
    db.execute(
        "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
        (token, user_id, now()),
    )
    db.commit()
    return token


def are_friends(db, a, b):
    if a == b:
        return True
    row = db.execute(
        "SELECT 1 FROM friendships WHERE status = 'accepted' AND "
        "((requester_id = ? AND addressee_id = ?) OR "
        " (requester_id = ? AND addressee_id = ?))",
        (a, b, b, a),
    ).fetchone()
    return row is not None


def friendship_state(db, me, other):
    """'self' | 'friends' | 'sent' | 'received' | 'none'"""
    if me == other:
        return "self"
    row = db.execute(
        "SELECT * FROM friendships WHERE "
        "(requester_id = ? AND addressee_id = ?) OR "
        "(requester_id = ? AND addressee_id = ?)",
        (me, other, other, me),
    ).fetchone()
    if row is None:
        return "none"
    if row["status"] == "accepted":
        return "friends"
    return "sent" if row["requester_id"] == me else "received"


# ---------------------------------------------------------------- uploads
def _extension(filename):
    name = (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[1].strip().lower()


def save_upload(file_storage, images_only=False, story_media=False):
    """
    Validate and store an uploaded file.
    Returns (stored_name, original_name, size, kind) or an error response tuple
    via raising ValueError with a user-facing message.
    kind is 'image', 'video' (story videos only) or 'file'.
    Caps: pictures and message files 10 MB; story videos 100 MB.
    """
    if file_storage is None or not file_storage.filename:
        raise ValueError("No file was selected.")
    original = secure_filename(file_storage.filename) or "file"
    ext = _extension(file_storage.filename)
    if images_only and ext not in IMAGE_EXTENSIONS:
        raise ValueError("Please choose a picture (JPG, PNG, GIF or WebP).")
    if story_media and ext not in IMAGE_EXTENSIONS and ext not in VIDEO_EXTENSIONS:
        raise ValueError(
            "Please choose a picture (JPG, PNG, GIF or WebP) "
            "or a video (MP4, WebM, MOV, M4V or 3GP)."
        )
    if ext in BLOCKED_EXTENSIONS:
        raise ValueError("That file type is not allowed.")
    # Measure size without loading the whole file into memory.
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size == 0:
        raise ValueError("That file is empty.")
    if story_media and ext in VIDEO_EXTENSIONS:
        if size > MAX_STORY_VIDEO_BYTES:
            raise ValueError("Video is too large. The limit is 100 MB.")
    elif size > MAX_UPLOAD_BYTES:
        if story_media:
            raise ValueError("Picture is too large. The limit is 10 MB.")
        raise ValueError("File is too large. The limit is 10 MB.")
    stored = secrets.token_hex(16) + ("." + ext if ext else "")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    file_storage.save(os.path.join(UPLOAD_DIR, stored))
    if ext in IMAGE_EXTENSIONS:
        kind = "image"
    elif story_media and ext in VIDEO_EXTENSIONS:
        kind = "video"
    else:
        kind = "file"
    return stored, original, size, kind


def remove_upload(stored_name):
    if stored_name and UPLOAD_NAME_RE.match(stored_name):
        try:
            os.remove(os.path.join(UPLOAD_DIR, stored_name))
        except OSError:
            pass


@app.get("/uploads/<name>")
def serve_upload(name):
    # Stored names are random hex; anything else (including traversal
    # attempts) is rejected before touching the filesystem.
    if not UPLOAD_NAME_RE.match(name):
        return err("File not found.", 404)
    path = os.path.join(UPLOAD_DIR, name)
    if not os.path.isfile(path):
        return err("File not found.", 404)
    download = request.args.get("download") == "1"
    original = secure_filename(request.args.get("name") or "") or name
    # send_from_directory (werkzeug) answers Range requests with 206, so
    # story videos can stream/seek instead of downloading whole.
    mimetype = (
        VIDEO_MIMETYPES.get(_extension(name))
        or mimetypes.guess_type(name)[0]
        or "application/octet-stream"
    )
    return send_from_directory(
        UPLOAD_DIR,
        name,
        mimetype=mimetype,
        as_attachment=download,
        download_name=original if download else None,
        max_age=86400,
    )


# ---------------------------------------------------------------- login rate limit
_login_fails = {}  # username(lower) -> (fail_count, locked_until)
_login_lock = threading.Lock()
MAX_FAILS = 5
LOCK_SECONDS = 60


def login_locked(username):
    with _login_lock:
        _count, until = _login_fails.get(username.lower(), (0, 0))
        return time.time() < until


def login_failed(username):
    with _login_lock:
        key = username.lower()
        count, _until = _login_fails.get(key, (0, 0))
        count += 1
        until = time.time() + LOCK_SECONDS if count >= MAX_FAILS else 0
        _login_fails[key] = (count, until)


def login_succeeded(username):
    with _login_lock:
        _login_fails.pop(username.lower(), None)


# ---------------------------------------------------------------- auth
@app.get("/")
def index():
    return jsonify({"ok": True, "app": "Adda", "status": "running"})


# PWA icons, embedded because the GitHub push tooling only handles text.
ICON_192_B64 = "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"
ICON_512_B64 = "iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAYAAAD0eNT6AAAf60lEQVR4nO3dabBf5X0f8O/VviMhQAgEWpHEXjseu8T7HgoxwWxmkTTTvu2r9k07nU5mOpPp9FUnfdFXmb6rDdjY8ZIhaeKWJE5iO516N4tZhEFgG2IMttiEpL64vonAWu5yzv8553k+nxmPbWx0f5z7v/f3Pb/zPM+ZypeOh0HyjQFqMVW6AH7TEm2mGFceaMWZft8JCAUsKV1AIzR7gFM72e9IoaBnAkA/NHyAhXnr71GBoGMCQDc0fIB+CQQdEwDmT9MHKOfE38HCwDwIAHOj6QMMjzAwDwLAmWn6AOMhDMySbYCn5soAjNvM73FB4CRMAN5M0weoj6nASQgA0zR+gDaYCvxa6wFA4wdoU/NBoNUAoPEDkDQcBFoLABo/ACfTXBBoJQBo/ADMRjNBoIVtgPX/EwLQteOpPATUPAHQ+AFYiKqnATUGAI0fgC5VGQQWlS6gY5o/AH2pqsfUMgGo6psCwGBVMw2oYQKg+QMwaaPvPWMPAKP/BgAwWqPuQWPdBjjOqgGozWgfCYxxAqD5AzA0o+tNYwsAo7vAADRjVD1qLLsARnVRAWjWaB4JjGECoPkDMDaD711DDwCDv4AAcAqD7mFDDgCDvnAAMAuD7WVD3QY4zKoAYO4G+WbBIU4ANH8AajO43ja0ADC4CwQAHRlUjxtSABjUhQGAHgym1w0lAAzmggBAzwbR84YQAAZxIQBggor3vtIBoPgFAIBCivbAktsANX8AWldsi2CpCYDmDwDTivTEEgFA8weAN5t4b5x0AND8AeDkJtojJxkANH8AOL2J9cpJBQDNHwBmZyI9s/Q2QACggElsA3T3DwBz0/v2wL4nAJo/AMxPrz20zwCg+QPAwvTWS60BAIAG9RUA3P0DQDd66al9BADNHwC61Xlv7ToAaP4A0I9Oe2zJtwECAIV0OQEQJQCgX5312q4CgOYPAJPRSc+1DRAAGtRFAHD3DwCTteDeawIAAA1aaABw9w8AZSyoBy9kG6DmDwBlzfutgR4BAECD5hsA3P0DwDDMqyebAABAg+YTANz9A8CwzLk3mwAAQIPmGgDc/QPAMM2pR3sbIAA0aC4TAFEBAIZt1r3aGgAAaNBsA4C7fwAYh1n1bBMAAGiQAAAADZpNADD+B4BxOWPvtg0QABp0pgmAeAAA43TaHm4NAAA0SAAAgAadLgAY/wPAuJ2yl5sAAECDBAAAaNCpAoDxPwDU4aQ93TkAANAgjwAAoEEnCwBmAgBQl9/o7SYAANAgAQAAGiQAAECD3hoAPP8HgDq9qcfbBggADfIIAAAaJAAAQINODAAeBgBA3f6x15sAAECDBAAAaJAAAAANsg0QABo0MwEQAwCgDccTjwAAoEkCAAA0SAAAgAYJAADQIAEAABpkGyAANMgEAAAatCjOAACA1hw3AQCABgkAANAgAQAAGiQAAECDbAMEgAaZAABAgwQAAGiQAAAADRIAAKBBAgAANEgAAIAG2QYIAA0yAQCABgkAANAgAQAAGiQAAECDBAAAaJAAAAANsg0QABpkAgAADRIAAKBBAgAANEgAAIAGCQAA0CABAAAaZBsgADTIBAAAGiQAAECDBAAAaJAAAAANEgAAoEECAAA0yDZAAGiQCQAANEgAAIAGCQAA0CABAAAaJAAAQIMEAABokG2AANCgJaULgBZ9+/eSq88uXUV5h15OLr4nOeZGBCbOIwCYsKvO1vxnXLgq+fAFpauANgkAMGEHdpWuYFhcDyhDAIAJWjyV3LGzdBXDcuPWZO3S0lVAewQAmKCPX5icv7J0FcOyakly87bSVUB7BACYoAOXlK5gmFwXmDwBACZk/bLkExeXrmKY3nd+sm1N6SqgLc4BgAm5bXuyYnHpKoZpKsn+Xcl/+lbpSqAdJgAwIfutdj+tfa4PTJQAABOwa13y25tKVzFsu9Yl73aNYGIEAJgAi9xmx3WCyREAoGdTSe4y3p6VW62TgIkRAKBn799shftsnbUsuWFr6SqgDQIA9MxYe25cL5gM2wChR065m7uPXZicvyL5ySulK4G6mQBAjz65LVnjnPs5WTyV3GnNBPROAIAeGWfPj+sG/RMAoCdbVicf8q77ebny7ORtG0tXAXUTAKAn+3Yli6ZKVzFe+00BoFcCAPRknwa2IHfsTJb4DQW98eMFPXjnucml60tXMW7nrUyu3VK6CqiXbYDQA4vYunHgkuTLT5auAupkAgAdW7YouW1H6SrqcP3FyYblpauAOgkA0LHrL042rihdRR2WL04+tbN0FVAnAQA6dmB36Qrq4nEK9EMAgA6dsyK59qLSVdTlXecle84qXQXURwCADt2xK1nqp6pz+01VoHN+VUGHjKv7se8ShypB12wDhI5cviF5+zmlq6jTRauTD25OvnqodCVQDxMA6IjFf/1yNDB0SwCADiyeSu7UoHp10w6vVoYuCQDQgY9uSS5YVbqKuq1ekty0vXQVUA8BADpg/D8ZrjN0RwCABVq3LLlha+kq2vCBC5KL15SuAuogAMAC3bojWbmkdBVtmIrXLENXbAOEBTKWnqz9u5M/+H+lq4DxMwGABdixLnnP+aWraMvus5J/vql0FTB+AgAsgCNqyzB1gYUTAGCePI8u57ad068KBuZPAIB5eu/m6UcATN6G5ckn7LyABREAYJ6M/8ty/WFhBACYh5VLklt2lK6ibb9zUbJpZekqYLxsA4R5uHHb9AFAlLNkUXLHruS/frd0JTBOJgAwD1ahD8OBPaUrgPESAGCOLlidfHhL6SpIkqs3JldtLF0FjJMAAHN01yXTr/9lGEwBYH4EAJgjq8+H5U6BDOZFAIA5+K1zk8vPLl0FJ9q0Mvn4RaWrgPERAGAOjJuHyfcF5s42QJilpYuS23eVroKTuWFbsn5Z8ovXSlcC42ECALN03dbknBWlq+jO0YrC//LF0+8HAGZPAIBZ2l/ZmPm/fKt0Bd2q7fsDfRMAYBY2rpieANTi1aPTAeDbz5eupDu/fX5yyVmlq4DxEABgFm7flSyr6Kfl/h8nL72e3PNo6Uq6ZQoAs1fRrzToz4G9pSvo1t0/+vW/VxYA9u1OHAkAsyMAwBlcuiF5x7mlq+jO4SPJV56c/s8Hf5l846dl6+nS1rXJ+y8oXQWMg22AcAa17TH/0sHk5SP/9N/veTR516Zi5XTuwJ7kgUOlq4DhMwGA01g0ldxV2dG/M+P/Gfc+mqruA27emaxaUroKGD4BAE7jw1uSC1eXrqI7v3gt+dMfv/mvHTqcfO3ZMvX0Yc3S5JM7SlcBwycAwGnUNv7/whPJ68d+86+/dSowdrUt2oQ+CABwCmuXJjdWdid5qkb/ucfqOhnwQxcmW9aUrgKGTQCAU7hlV13Pkp97Jfnq0yf/3372SvJ/Klo4t2hqeksgcGoCAJxCbYfKnOku36FA0BbbAOEktq1N3lfZfvK7f5TTLve/79Hkv79v+q2HNdi7IXnneck3KzrnALpUyY86dGv/3rpOlDt0OPnrZ07//3nhteR/PTWZeibFYkA4NQEATmJfZePj2e71v6ey3QCf2pUsW1y6ChgmAQDe4t2bk12VvVVuttv8/vjx6TcF1uLsFcn1Fb3FEbokAMBb1DY2fvyl2T8H/+WR5P4n+61n0mr7fkJXBAA4wYrFya27SlfRrbmO9Ws7FOjarcm5K0tXAcMjAMAJbtiRnLWsdBXdmmtD/8rB6TcG1mLpouT2S0pXAcNjGyCcoLajfx98Ifnu83P7e14+knz5YPKpiprmgb3Jf/tO6SpgWEwA4NfOX5V87OLSVXTr7kfm9/fVthvg7ecmV2wsXQUMiwAAv3bXnmRxTZv/M//n+fc/mbz4ere1lOZkQHgzAQB+bX9lq8W/9VzyyC/m9/e+dnR6S2BNagx4sBACACR527nJlZWNiBe6mr+2xwCbVycfvah0FTAcAgCkvr3ix7PwBv7nTyX/8Gon5QzGgUtLVwDDIQDQvCWLktsre3Xs13+SPPnLhf0ZbxxLPv9YN/UMxQ3bk3WVbfOE+RIAaN61W5PzKjsopqvDfGo7FGjlkvoOeoL5cg4Azatt/H/sePLZM7z6d7YeeDr5ycvTWyRrcWBv8kc/KF0FlGcCQNM2LE+u31a6im795aHk2cPd/FnHjiefe7SbP2so3nNBsqOylz3BfAgANO1Tu5Pllb0utuux/XwPExqy2rZ8wnwIADSttvH/G8eS+zq+Y//bZ5OnftXtn1na/r2JIwFonQBAs3avT951fukqutXH1r3jSe6tbDHg9nXJey8sXQWUJQDQrBr3hPc1rq/tUKDEYwAQAGjSoqlkX2UN4NUej+/9+58mj73Yz59dyi27prcFQqtsA6RJH9ySXLSmdBXduv9g8tJr/f359/4o+ffv6O/Pn7R1y5IbdySffrh0JVCGCQBNMv4f3p9fQo2fA5gtAYDmrFmafHJn6Sq6dfhI8pUn+v0a330+efDn/X6NSfvIRckFq0tXAWUIADTnpl3J6qWlq+jWl55IXn6j/69T22LARVPJXZWtBYHZEgBoTo1j30mN5z0GgHoIADTl4rXJB7aUrqJbv3gt+dMnJ/O1Hn4h+c7zk/lak3LZ2clvnVe6Cpg8AYCm7KvwBLgvPJa8fnRyX88UAOpgGyBNqfHwl3seSSdv/pv113s4+c+/PbmvNwm3707+7V8lR46VrgQmxwSAZlyzOdm9oXQV3XruleSrT032az7xUvLNn0z2a/btnJXJddtLVwGTJQDQjP0Vjnnve3T6BUCTVttugKTOzwecjgBAE5YvTm7bXbqK7t1d6BS7ex6Z6FOHibhuW7JxRekqYHIEAJrwiR3JhuWlq+jWM4eTv36mzNc+9Kvka4fKfO2+LFuc3L6ndBUwOQIATahxlfe9jyTHCt6G1/gYoMbPCZyKAED1zluVfHxr6Sq6V3o73md/lByt7DnAOzYll55dugqYDNsAqd6de5IllUXdJ15KvvFs2Rp+djh54OnkwxeVraNrBy5N/t3XSlcB/avs1yL8phrHuvcM5BW2pRYh9umuvdPvCIDaCQBU7apzkqvPLV1F90qP/2d8/tH6Ds+5cE19Uw04GQGAqh24rHQF3Xvo58l3nitdxbSfv5r8+YTeQzBJNX5u4K0EAKq1eCq5s8Kjf4dy9z/jnoHV04UbdyVrl5WuAvolAFCt39mWbFpVuoruDe25+x8/lrz6RukqurVqSXLLJaWrgH4JAFSrxqNdv/3c9Ct5h+Sl15P7D5auons1fn7gRLYBUqX1y6dP/6vN3Q9nkGfw3vPI9Ni8Ju/bkmxflzzxYulKoB8mAFTptj3JiiWlq+jeULb/vdWXH0sOHyldRbemkuwzBaBiAgBVqnEV99efTQ6+VLqKk3v5jeQrj5euonseA1AzAYDq7FqfXLO5dBXdG9riv7caen3zsXN98u4LSlcB/RAAqE6Nd//Hjk+//GfI7j84vSCwNjV+niARAKhMrc9t/+pQ8uzh0lWc3mtHkz9+tHQV3bt1d53rSUAAoCrv35JsXVe6iu6NZbxe46FAZy1PbthZugronm2AVKXGce0bx5L7Hskgt/+91Z8fTP7h1WTjitKVdOvApck9D5WuArplAkA1Vi1Jbt5duoru/cWPk+dfKV3F7Bw5lnz+R6Wr6N7HtiWbV5euArolAFCNm3Yna5aWrqJ7d4/sznOoZxUsxOKp5M4K15bQNgGAauyvcPz/2tHkCyNbWPfAU8lPXy5dRfdq/HzRNgGAKmxZm3yowne43//E+LbWHT2efK7CxYBXnpO87bzSVUB3BACqsO/SZNFU6Sq6N5bV/2811rrPpMZFprRLAKAKNY5nDx+ZPmN/jP7mUPL0L0tX0b3b9yZL/NakErYBMnrvPD/Ze3bpKrr35ceSl0f6gp3jmT658N/8VulKunXequTabeMNZnAiWZbRO3B56Qr6MfYx+th2L8xWrZ832iMAMGrLFief2lu6iu69+Fryp0+UrmJh/v4nyeMvlq6ie7+7Izm7soOOaJMAwKhdX+kv4y88Or0FcOxqPD1v2eLktj2lq4CFEwAYtVrHsbWMz2s8FCip93NHWwQARuvclcm120tX0b3nX0m++uPSVXTjO88lD/28dBXde9fmZE+FC09piwDAaN1xabK0wk/w5x6ZfgFQLWqdAtS49ZS22AbIaNX6C/juhzKKN//N1t0PJr9/TekqurfvsuQ/fi05VtH3irZUeP9EC644J3n7ptJVdO+ZXyV//XTpKrr10M+T7z5XuoruXbQ2+WCFx0/TDgGAUap1Eda9D9d5R1nLosa3OnBF6Qpg/gQARmfxVHJnzeP/CtX6z/XJS+p8BTVtEAAYnY9uSzavLl1F9554MfnGs6Wr6McTL04fDFSb1UuTm3aXrgLmRwBgdGod/9d4aM6Jap0C1Pp5pH4CAKOybllyw67SVfSj1gY5496Hq9rc8I8+cHFy8brSVcDc2QbIqNy6J1m5pHQV3Xvo58l3fla6in49/VLyN08n79lSupJuTSXZd2nyB18vXQnMjQkAo1LruPXuB0tXMBnVHgpkNwAjJAAwGjvW13f3OKP28f+Mzz6cHK1w6rh7Q3LNBaWrgLmpcJhKrfZXevefJA/9q9IVsFD7L0/+7pnSVcDsmQAwClOZPnoVhuq2vcnyxaWrgNkTABiF926ZfgQAQ7VhRfKJSneoUCcBgFFw5Cpj4HPKmNgGyOCtXJLcvKd0FXBmH9+WbFqV/PRw6UrgzEwAGLwbd08fAARDt2RRcselpauA2REAGDxjVcbE55WxEAAYtAvWJB/ZWroKmL2rz5v+FwydAMCg3XV5smiqdBUwNzWfWUE9BAAGzS9SxujOy6bXA8CQ+YgyWO84P7n8nNJVwNxtWp18fHvpKuD0bANksNz9M2b7L0/+5NHSVcCpmQAwSEsXJbc7+pcRu+GSZP3y0lXAqQkADNJ1O5NzVpauAuZv+eLkNmcCMGACAIN04MrSFcDCOROAIRMAGJyNK5N/saN0FbBw11yYXLKhdBVwcgIAg3P7pckyr1WlEvtNARgoAYDBMf6nJvuuSJxlxRAJAAzKpRun9/9DLbauS95/cekq4Dc5B4BBsWiKGh24InngydJVwJuZADAYi6amz/6H2ty8J1m9tHQV8GYCAIPxkW3JhWtLVwHdW7Ms+eSe0lXAmwkADIbV0tTM55uhEQAYhLXLkht3l64C+vOhrckWEy4GRABgEG7Zm6zyjJSKLZqa3hIIQyEAMAj2/tMCjwEYEtsAKW7bWcl7LypdBfRv78bknZuTbz5TuhIwAWAA9l/ppDTaYdrFUAgAFGcsSks+5V0XDIQAQFHv3pLs9LY0GnL2yuT6XaWrAAGAwoxDaZHPPUMgAFDMiiXJrZeWrgIm79qdybmrSldB6wQAivm93clZy0tXAZO3dFFyh/deUJhtgBRj8R8t239F8offLF0FLTMBoIjzVycf21G6Cijn7ecnV5xbugpaJgBQxF1XJItt/qdxB64qXQEtEwAoYr9V0JA7LxeEKUcAYOLetim58rzSVUB5m9ckH91eugpaJQAwccae8E/8PFCKAMBELbH9Cd7EdlhKsQ2Qibp2R70HoDz3cnLBHyZvHCtdSZ2+cltyXYVH6K5YktyyN/mjb5euhNaYADBRNY877/2h5t+nT3+/dAX9qfnnguESAJiYDSuS6y8pXUV/Pv2D0hXU7YuPJC8fKV1FP95zUbJjfekqaI0AwMTcfnmyvNLXoB58Mfnbp0tXUbfDR5Iv/6h0Ff3ZbwrAhAkATEzNe/8/4+5/Imq+zvuvTBwJwCQJAEzEno3Juy4sXUV/an4+PST3P5b84tXSVfRj+/rkvReXroKWCABMRM2LnL77s+T7z5Wuog2vH00+/3DpKvpT888Jw2MbIL1bNDV99n+tPv39xM/R5Hzm+8m/vLp0Ff24eW/yr+9PXnmjdCW0wASA3n1wW3LRutJV9ON46n4uPUT/+2Dyk1+VrqIf65YnN+4tXQWtEADoXc1jzb95Kvnxi6WraMux48m9D5auoj81/7wwLAIAvVqzLPlkxXc0Fv+V8ZmKr/tHticXrC1dBS0QAOjVTXuT1UtLV9GPN44ln634TnTIvn4oeeIXpavoR+1rZhgOAYBe1TzO/LPHk+dfLl1Fu+6ueO3FgUoXOTIsAgC9ufis5APbSlfRH+P/smpefHnZOck7NpeugtrZBkhv9l1R78lmLx9JvvhQbP8r6Hs/TX7wXHL5uaUr6cf+q5L/+0zpKqiZCQC9qfls8y8+PH02PWXVvBjw9suTpX5D0yMfL3pxzZZk98bSVfTH+H8Yan4McM6q5LqK355JeQIAvah5EdM/vJL82WOlqyBJHn8h+cah0lX0p+afI8oTAOjc8sXJrZeVrqI/n3swOXKsdBXMqPkxwHWXJBtXlq6CWgkAdO4Te5INK0pX0Z//+b3SFXCie384fTpgjZYuSm53JgA9EQDoXM17/596Kfnaj0tXwYme/VXywJOlq+iPxwD0xTZAOnXe6uTjO0tX0Z/PfD857mdmcD7zveRD20pX0Y93bJ4+F+CHXjlNx0wA6NSdVyZLKv5Ufdr4f5DuezB5/WjpKvpT85Zayqn4VzUl1Dyu/OFzyXd+WroKTuaFV+vemXHXVdPvCIAuCQB05qpNydWbSlfRH3v/h63m6cyFa5OP7ChdBbURAOhMzXf/Sd0NpgZfeqTu0xk9BqBrAgCdWDw1/fy/Vn/3dL2vn63Fy0eSLz1cuor+3Lg3WbusdBXURACgE7+zK9m0unQV/XH3Pw41Hwq0amlyS8UHbDF5tgHSiZrH/0ePJ/f+IN78NwJ/9uj0gsBaD6I6cHXyP75VugpqYQLAgq1fkfzu7tJV9OcvHk9+drh0FczG60eT+35Yuor+vHdrsn196SqohQDAgt12ebJiSekq+mP8Py41PwaYSrKv4mkbkyUAsGAH/lnpCvrzyhvJFx4sXQVz8cDB6eOBa7VfAKAjAgALcsnZyTVbSlfRny8/nPzy9dJVMBfHjif3VDwF2LkhefdFpaugBgIAC1L73Yjx/zjV/BggqXvqxuQIAMxb7c8jX3g1uf/R0lUwH988lDz2Qukq+nNr5etumAzbAJm3D2xPtp5Vuor+3PfD5PU3SlfBfN39veQ/vK90Ff04a3nye3uSuyufdNAvEwDmzfifIav9MUDtP3/0TwBgXlYtTW6u+FSyQy8lf3mwdBUsxA9+lnyv4rc3fmxnsnlt6SoYMwGAebnpsmRNxeeS3/OD6dXkjFvNU4DFi+p+/wb9m8rvH/drDgAaYwIAAA0SAACgQbYBAkCDTAAAoEECAAA0SAAAgAYJAADQIAEAABokAABAgwQAAGiQcwAAoEEmAADQIAEAABokAABAgwQAAGiQAAAADRIAAKBBtgECQINMAACgQQIAADRIAACABgkAANAgAQAAGiQAAECDbAMEgAaZAABAgwQAAGiQAAAADRIAAKBBAgAANEgAAIAG2QYIAA0yAQCABgkAANAgAQAAGiQAAECDBAAAaJAAAAANsg0QABpkAgAADRIAAKBBAgAANEgAAIAGCQAA0CABAAAaZBsgADTIBAAAGiQAAECDBAAAaJAAAAANWpRkqnQRAMBETZkAAECDbAMEgAaZAABAgwQAAGiQAAAADRIAAKBBAgAANGgmADgLAADaMJXYBggATfIIAAAaJAAAQIMEAABo0IkBwEJAAKjbP/Z6EwAAaJAAAAANsg0QABr01gmAdQAAUKc39XiPAACgQQIAADRIAACABp0sAFgHAAB1+Y3ebgIAAA2yDRAAGnSqCYDHAABQh5P2dI8AAKBBAgAANOh0AcBjAAAYt1P2chMAAGiQAAAADTpTAPAYAADG6bQ93DkAANCg2TwCMAUAgHE5Y++2BgAAGiQAAECDZhsAPAYAgHGYVc82AQCABs0lAJgCAMCwzbpX2wYIAA2a6yMAUwAAGKY59WhrAACgQfMJAKYAADAsc+7NJgAA0KD5BgBTAAAYhnn1ZBMAAGjQQrYBTiU2EQJAQfOeyC90AuBRAACUsaAe7BEAADSoiwBgCgAAk7Xg3msCAAAN6ioAmAIAwGR00nO7nAAIAQDQr856rbcBAkCDul4DYAoAAP3otMf2sQhQCACAbnXeW/vaBSAEAEA3eumptgECQIP6DACmAACwML310r4nAEIAAMxPrz10EtsAvTUQAOam9xtoawAAoEGTCgAeBQDA7EykZ05yAiAEAMDpTaxXTvoRgBAAACc30R5ZYg2AEAAAbzbx3lhqEaAQAADTivTEkm8DtD0QgNYVuyEuvQ3QJACAVhXtgaUDQCIEANCe4r1vCAEgGcCFAIAJGUTPG0oASAZyQQCgR4PpdUMKAMmALgwAdGxQPW5oASAZ2AUCgA4MrreV3AZ4OrYIAlCLwTX/ZJgTgBmDvGAAMAeD7WVDDgDJgC8cAJzBoHvY0ANAMvALCAAnMfjetaR0AbM0cyGtCwBgyAbf+GeMYQJwotFcWACaM6oeNbYAkIzsAgPQhNH1pqFuAzwTjwQAGILRNf4ZY5wAnGi0Fx6A0Rt1Dxp7AEhG/g0AYJRG33vGsgvgTDwSAGASRt/4Z9QwAThRNd8YAAanqh5TywTgRKYBAHSpqsY/o8YAMEMQAGAhqmz8M8a6DXAuvFkQgLmquvkndU8ATmQaAMBsVN/4Z7QSAGYIAgCcTDONf0ZrAWCGIABA0mDjn9FqAJghCAC0qdnGP6P1ADBDEABoQ/ONf4YA8GYnfjCEAYA6aPon0cI2wPkyFQAYN43/NEwAzsxUAGA8NP1ZEgDmRhgAGB5Nfx4EgPkTBgDK0fQXSADoxls/iAIBQLc0/I4JAP0QCAAWRsPvmQAwGSf7IAsFANM0+wIEgHLO9IEXEIBaaPAD9P8BzuCp/dRX3jQAAAAASUVORK5CYII="


@app.get("/icon-192.png")
def icon_192():
    return app.response_class(base64.b64decode(ICON_192_B64), mimetype="image/png")


@app.get("/icon-512.png")
def icon_512():
    return app.response_class(base64.b64decode(ICON_512_B64), mimetype="image/png")


@app.post("/api/signup")
def signup():
    data = json_body()
    display_name = clean_text(data.get("display_name"), MAX_DISPLAY_NAME)
    username = data.get("username")
    password = data.get("password")

    if display_name is None:
        return err("Enter your name (up to 50 characters).")
    if not isinstance(username, str) or not USERNAME_RE.match(username.strip()):
        return err("Username must be 3-20 characters: letters, numbers and _ only.")
    username = username.strip()
    if not isinstance(password, str) or not (MIN_PASSWORD <= len(password) <= MAX_PASSWORD):
        return err("Password must be at least 6 characters.")

    db = get_db()
    exists = db.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if exists:
        return err("That username is already taken. Try another one.", 409)

    cur = db.execute(
        "INSERT INTO users (username, display_name, password_hash, bio, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (username, display_name, generate_password_hash(password), now()),
    )
    db.commit()
    user = db.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    token = make_session(user["id"])
    return jsonify({"ok": True, "token": token, "user": public_user(user)}), 201


@app.post("/api/login")
def login():
    data = json_body()
    username = data.get("username")
    password = data.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        return err("Enter both username and password.")
    username = username.strip()

    if login_locked(username):
        return err("Too many wrong passwords. Try again in 1 minute.", 429)

    db = get_db()
    user = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if user is None or not check_password_hash(user["password_hash"], password):
        login_failed(username)
        return err("Wrong username or password.", 401)

    login_succeeded(username)
    token = make_session(user["id"])
    return jsonify({"ok": True, "token": token, "user": public_user(user)})


@app.post("/api/logout")
@login_required
def logout():
    auth = request.headers.get("Authorization", "")
    token = auth[len("Bearer "):].strip()
    db = get_db()
    db.execute("DELETE FROM sessions WHERE token = ?", (token,))
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/me")
@login_required
def me():
    return jsonify({"ok": True, "user": public_user(g.user)})


@app.patch("/api/me")
@login_required
def update_me():
    data = json_body()
    display_name = clean_text(data.get("display_name"), MAX_DISPLAY_NAME)
    bio = data.get("bio", "")
    if display_name is None:
        return err("Enter your name (up to 50 characters).")
    if not isinstance(bio, str) or len(bio.strip()) > MAX_BIO:
        return err("Bio can be up to 200 characters.")
    db = get_db()
    db.execute(
        "UPDATE users SET display_name = ?, bio = ? WHERE id = ?",
        (display_name, bio.strip(), g.user["id"]),
    )
    db.commit()
    user = db.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    return jsonify({"ok": True, "user": public_user(user)})


@app.post("/api/me/avatar")
@login_required
def set_avatar():
    image = (
        request.files.get("image")
        or request.files.get("avatar")
        or request.files.get("file")
    )
    if image is None or not image.filename:
        return err("Choose a picture for your profile photo.")
    try:
        stored, _original, _size, _kind = save_upload(image, images_only=True)
    except ValueError as exc:
        return err(str(exc))
    db = get_db()
    old = g.user["avatar_name"]
    try:
        db.execute(
            "UPDATE users SET avatar_name = ? WHERE id = ?", (stored, g.user["id"])
        )
        db.commit()
    except Exception:
        remove_upload(stored)
        raise
    if old and old != stored:
        remove_upload(old)  # replaced profile photo file goes away
    user = db.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    return jsonify({"ok": True, "user": public_user(user)})


# ---------------------------------------------------------------- friends
@app.get("/api/users/search")
@login_required
def search_users():
    q = (request.args.get("q") or "").strip()
    if len(q) < 1:
        return jsonify({"ok": True, "users": []})
    db = get_db()
    like = "%" + q.replace("%", "").replace("_", "") + "%"
    rows = db.execute(
        "SELECT * FROM users WHERE id != ? AND "
        "(username LIKE ? OR display_name LIKE ?) "
        "ORDER BY display_name LIMIT 30",
        (g.user["id"], like, like),
    ).fetchall()
    users = []
    for r in rows:
        u = public_user(r)
        u["friendship"] = friendship_state(db, g.user["id"], r["id"])
        users.append(u)
    return jsonify({"ok": True, "users": users})


def _friends_rows(db, me_id):
    return db.execute(
        "SELECT u.* FROM friendships f JOIN users u ON u.id = "
        "CASE WHEN f.requester_id = ? THEN f.addressee_id ELSE f.requester_id END "
        "WHERE f.status = 'accepted' AND (f.requester_id = ? OR f.addressee_id = ?) "
        "ORDER BY u.display_name",
        (me_id, me_id, me_id),
    ).fetchall()


@app.get("/api/friends")
@login_required
def list_friends():
    db = get_db()
    rows = _friends_rows(db, g.user["id"])
    return jsonify({"ok": True, "friends": [public_user(r) for r in rows]})


@app.get("/api/friend-requests")
@login_required
def list_requests():
    db = get_db()
    rows = db.execute(
        "SELECT f.id AS request_id, f.created_at, u.* FROM friendships f "
        "JOIN users u ON u.id = f.requester_id "
        "WHERE f.addressee_id = ? AND f.status = 'pending' "
        "ORDER BY f.created_at DESC",
        (g.user["id"],),
    ).fetchall()
    requests_list = []
    for r in rows:
        u = public_user(r)
        u["request_id"] = r["request_id"]
        requests_list.append(u)
    return jsonify({"ok": True, "requests": requests_list})


@app.post("/api/friend-requests")
@login_required
def send_request():
    data = json_body()
    username = data.get("username")
    if not isinstance(username, str) or not username.strip():
        return err("Enter the username of the person you want to add.")
    db = get_db()
    other = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
        (username.strip(),),
    ).fetchone()
    if other is None:
        return err("No user with that username.", 404)
    me_id = g.user["id"]
    if other["id"] == me_id:
        return err("You cannot send a friend request to yourself.")

    state = friendship_state(db, me_id, other["id"])
    if state == "friends":
        return err("You are already friends.", 409)
    if state == "sent":
        return err("Request already sent.", 409)
    if state == "received":
        db.execute(
            "UPDATE friendships SET status = 'accepted' "
            "WHERE requester_id = ? AND addressee_id = ?",
            (other["id"], me_id),
        )
        db.commit()
        return jsonify({"ok": True, "friendship": "friends"})

    db.execute(
        "INSERT INTO friendships (requester_id, addressee_id, status, created_at) "
        "VALUES (?, ?, 'pending', ?)",
        (me_id, other["id"], now()),
    )
    db.commit()
    return jsonify({"ok": True, "friendship": "sent"}), 201


@app.post("/api/friend-requests/<int:request_id>/accept")
@login_required
def accept_request(request_id):
    db = get_db()
    cur = db.execute(
        "UPDATE friendships SET status = 'accepted' "
        "WHERE id = ? AND addressee_id = ? AND status = 'pending'",
        (request_id, g.user["id"]),
    )
    db.commit()
    if cur.rowcount == 0:
        return err("Request not found.", 404)
    return jsonify({"ok": True, "friendship": "friends"})


@app.post("/api/friend-requests/<int:request_id>/decline")
@login_required
def decline_request(request_id):
    db = get_db()
    cur = db.execute(
        "DELETE FROM friendships "
        "WHERE id = ? AND addressee_id = ? AND status = 'pending'",
        (request_id, g.user["id"]),
    )
    db.commit()
    if cur.rowcount == 0:
        return err("Request not found.", 404)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- profile
@app.get("/api/users/<username>")
@login_required
def user_profile(username):
    db = get_db()
    other = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if other is None:
        return err("No user with that username.", 404)
    profile = public_user(other)
    profile["friendship"] = friendship_state(db, g.user["id"], other["id"])
    return jsonify({"ok": True, "profile": profile})


# ---------------------------------------------------------------- messages
def message_dict(row, me_id):
    attachment = None
    if row["attachment_name"]:
        attachment = {
            "type": row["attachment_type"] or "file",
            "url": "/uploads/" + row["attachment_name"],
            "name": row["attachment_original"] or "file",
            "size": row["attachment_size"],
        }
    return {
        "id": row["id"],
        "body": row["body"],
        "created_at": row["created_at"],
        "mine": row["sender_id"] == me_id,
        "attachment": attachment,
        "delivered_at": row["delivered_at"],
        "seen_at": row["seen_at"],
    }


def _mark_delivered(db, me_id):
    db.execute(
        "UPDATE messages SET delivered_at = ? "
        "WHERE receiver_id = ? AND delivered_at IS NULL",
        (now(), me_id),
    )


@app.get("/api/conversations")
@login_required
def conversations():
    """Friend list with last message, unread count; marks incoming delivered."""
    db = get_db()
    me_id = g.user["id"]
    _mark_delivered(db, me_id)
    db.commit()
    result = []
    for f in _friends_rows(db, me_id):
        last = db.execute(
            "SELECT * FROM messages WHERE "
            "(sender_id = ? AND receiver_id = ?) OR "
            "(sender_id = ? AND receiver_id = ?) "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (me_id, f["id"], f["id"], me_id),
        ).fetchone()
        unread = db.execute(
            "SELECT COUNT(*) AS c FROM messages "
            "WHERE sender_id = ? AND receiver_id = ? AND seen_at IS NULL",
            (f["id"], me_id),
        ).fetchone()["c"]
        entry = public_user(f)
        entry["unread_count"] = unread
        entry["last_message"] = (
            {
                "body": last["body"],
                "created_at": last["created_at"],
                "mine": last["sender_id"] == me_id,
                "attachment_type": last["attachment_type"],
                "delivered_at": last["delivered_at"],
                "seen_at": last["seen_at"],
            }
            if last
            else None
        )
        result.append(entry)
    result.sort(
        key=lambda e: e["last_message"]["created_at"] if e["last_message"] else 0,
        reverse=True,
    )
    return jsonify({"ok": True, "conversations": result})



@app.get("/api/badges")
@login_required
def badges():
    """Unread-message and pending-request counts for the tab badges."""
    db = get_db()
    me_id = g.user["id"]
    _mark_delivered(db, me_id)
    db.commit()
    unread = db.execute(
        "SELECT COUNT(*) AS c FROM messages "
        "WHERE receiver_id = ? AND seen_at IS NULL",
        (me_id,),
    ).fetchone()["c"]
    requests_count = db.execute(
        "SELECT COUNT(*) AS c FROM friendships "
        "WHERE addressee_id = ? AND status = 'pending'",
        (me_id,),
    ).fetchone()["c"]
    return jsonify(
        {"ok": True, "unread": unread, "friend_requests": requests_count}
    )


def _friend_or_error(db, username, me_id):
    other = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if other is None:
        return None, err("No user with that username.", 404)
    if not are_friends(db, me_id, other["id"]) or other["id"] == me_id:
        return None, err("You can only message your friends.", 403)
    return other, None


@app.get("/api/messages/<username>")
@login_required
def list_messages(username):
    db = get_db()
    me_id = g.user["id"]
    other, error = _friend_or_error(db, username, me_id)
    if error:
        return error
    # Opening the thread: their messages to me are delivered and seen.
    ts = now()
    db.execute(
        "UPDATE messages SET delivered_at = COALESCE(delivered_at, ?), seen_at = ? "
        "WHERE sender_id = ? AND receiver_id = ? AND seen_at IS NULL",
        (ts, ts, other["id"], me_id),
    )
    db.commit()
    after = request.args.get("after", type=int) or 0
    rows = db.execute(
        "SELECT * FROM messages WHERE id > ? AND "
        "((sender_id = ? AND receiver_id = ?) OR "
        " (sender_id = ? AND receiver_id = ?)) "
        "ORDER BY created_at ASC, id ASC LIMIT 200",
        (after, me_id, other["id"], other["id"], me_id),
    ).fetchall()
    return jsonify(
        {
            "ok": True,
            "with": public_user(other),
            "messages": [message_dict(r, me_id) for r in rows],
        }
    )


@app.post("/api/messages/<username>")
@login_required
def send_message(username):
    db = get_db()
    me_id = g.user["id"]
    other, error = _friend_or_error(db, username, me_id)
    if error:
        return error

    upload = request.files.get("file") or request.files.get("image")
    if request.files:
        raw_body = request.form.get("body", "")
    else:
        raw_body = json_body().get("body", "")
    body = clean_text(raw_body, MAX_MESSAGE, required=False)
    if body is None:
        return err("Message is too long (up to 2000 characters).")

    stored = original = size = kind = None
    if upload is not None and upload.filename:
        try:
            stored, original, size, kind = save_upload(upload, images_only=False)
        except ValueError as exc:
            return err(str(exc))
    elif not body:
        return err("Write a message or attach a picture or file.")

    try:
        cur = db.execute(
            "INSERT INTO messages (sender_id, receiver_id, body, created_at, "
            "attachment_name, attachment_original, attachment_size, attachment_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (me_id, other["id"], body, now(), stored, original, size, kind),
        )
        db.commit()
    except Exception:
        remove_upload(stored)
        raise
    row = db.execute(
        "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return jsonify({"ok": True, "message": message_dict(row, me_id)}), 201


# ---------------------------------------------------------------- stories
# Stories (pictures up to 10 MB, videos up to 100 MB) live for 24 hours,
# then the row AND the media file are deleted so the small server disk
# never fills up. Cleanup is lazy (no cron): it runs at startup and on
# every story fetch/create.
STORY_TTL = 24 * 60 * 60
STORY_REACTIONS = ("like", "love", "haha", "sad")


def cleanup_stories(db):
    cutoff = now() - STORY_TTL
    rows = db.execute(
        "SELECT image_name FROM stories WHERE created_at <= ?", (cutoff,)
    ).fetchall()
    if not rows:
        return
    # Explicitly remove reactions too; this also works on connections
    # where SQLite foreign-key enforcement has not been enabled.
    db.execute(
        "DELETE FROM story_reactions WHERE story_id IN "
        "(SELECT id FROM stories WHERE created_at <= ?)",
        (cutoff,),
    )
    db.execute("DELETE FROM stories WHERE created_at <= ?", (cutoff,))
    db.commit()
    for r in rows:
        remove_upload(r["image_name"])


def _empty_reaction_counts():
    return {reaction: 0 for reaction in STORY_REACTIONS}


def _story_reaction_counts(db, story_id):
    counts = _empty_reaction_counts()
    rows = db.execute(
        "SELECT reaction, COUNT(*) AS c FROM story_reactions "
        "WHERE story_id = ? GROUP BY reaction",
        (story_id,),
    ).fetchall()
    for r in rows:
        if r["reaction"] in counts:
            counts[r["reaction"]] = r["c"]
    return counts


@app.post("/api/stories")
@login_required
def create_story():
    db = get_db()
    cleanup_stories(db)
    # One story per user per day (Asia/Dhaka calendar day, UTC+6).
    dhaka_midnight = ((now() + 6 * 3600) // 86400) * 86400 - 6 * 3600
    posted_today = db.execute(
        "SELECT COUNT(*) AS c FROM stories "
        "WHERE user_id = ? AND created_at >= ?",
        (g.user["id"], dhaka_midnight),
    ).fetchone()["c"]
    if posted_today >= 1:
        return err("You can post one story per day. Try again tomorrow.")
    media = (
        request.files.get("file")
        or request.files.get("image")
        or request.files.get("media")
        or request.files.get("video")
    )
    if media is None or not media.filename:
        return err("Choose a picture or a video for your story.")
    try:
        stored, _original, _size, kind = save_upload(media, story_media=True)
    except ValueError as exc:
        return err(str(exc))
    try:
        cur = db.execute(
            "INSERT INTO stories (user_id, image_name, media_type, created_at) "
            "VALUES (?, ?, ?, ?)",
            (g.user["id"], stored, kind, now()),
        )
        db.commit()
    except Exception:
        remove_upload(stored)
        raise
    row = db.execute(
        "SELECT * FROM stories WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return jsonify(
        {
            "ok": True,
            "story": {
                "id": row["id"],
                "image_url": "/uploads/" + row["image_name"],
                "media_url": "/uploads/" + row["image_name"],
                "media_type": row["media_type"],
                "created_at": row["created_at"],
                "my_reaction": None,
                "reactions": _empty_reaction_counts(),
                "reacted_by": [],
            },
        }
    ), 201


@app.get("/api/stories")
@login_required
def list_stories():
    """Own + friends' unexpired stories, grouped by user (me first)."""
    db = get_db()
    cleanup_stories(db)
    me_id = g.user["id"]
    cutoff = now() - STORY_TTL
    rows = db.execute(
        "SELECT s.id AS story_id, s.image_name, s.media_type, "
        "s.created_at AS story_created_at, "
        "u.id AS uid, u.username, u.display_name, u.bio, "
        "u.created_at AS user_created_at, u.avatar_name "
        "FROM stories s JOIN users u ON u.id = s.user_id "
        "WHERE s.created_at > ? AND (s.user_id = ? OR s.user_id IN ("
        "  SELECT addressee_id FROM friendships "
        "  WHERE requester_id = ? AND status = 'accepted' "
        "  UNION "
        "  SELECT requester_id FROM friendships "
        "  WHERE addressee_id = ? AND status = 'accepted'"
        ")) ORDER BY s.created_at ASC, s.id ASC",
        (cutoff, me_id, me_id, me_id),
    ).fetchall()
    # Reaction summary for exactly the stories being returned. The detailed
    # reacted-by list is only exposed on the owner's own stories below.
    reaction_data = {}
    if rows:
        story_ids = [r["story_id"] for r in rows]
        placeholders = ",".join("?" for _ in story_ids)
        reaction_rows = db.execute(
            "SELECT sr.story_id, sr.user_id, sr.reaction, "
            "u.username, u.display_name, u.avatar_name "
            "FROM story_reactions sr JOIN users u ON u.id = sr.user_id "
            "WHERE sr.story_id IN (%s) "
            "ORDER BY sr.created_at ASC, sr.id ASC" % placeholders,
            story_ids,
        ).fetchall()
        for rr in reaction_rows:
            data = reaction_data.setdefault(
                rr["story_id"],
                {
                    "my_reaction": None,
                    "reactions": _empty_reaction_counts(),
                    "reacted_by": [],
                },
            )
            if rr["reaction"] in data["reactions"]:
                data["reactions"][rr["reaction"]] += 1
            if rr["user_id"] == me_id:
                data["my_reaction"] = rr["reaction"]
            data["reacted_by"].append(
                {
                    "display_name": rr["display_name"],
                    "username": rr["username"],
                    "avatar_url": avatar_url_of(rr),
                    "reaction": rr["reaction"],
                }
            )
    groups = {}
    order = []
    for r in rows:
        uid = r["uid"]
        if uid not in groups:
            groups[uid] = {
                "user": {
                    "id": uid,
                    "username": r["username"],
                    "display_name": r["display_name"],
                    "bio": r["bio"],
                    "avatar_url": avatar_url_of(r),
                    "created_at": r["user_created_at"],
                },
                "stories": [],
            }
            order.append(uid)
        reactions = reaction_data.get(
            r["story_id"],
            {
                "my_reaction": None,
                "reactions": _empty_reaction_counts(),
                "reacted_by": [],
            },
        )
        story = {
            "id": r["story_id"],
            "image_url": "/uploads/" + r["image_name"],
            "media_url": "/uploads/" + r["image_name"],
            "media_type": r["media_type"] or "image",
            "created_at": r["story_created_at"],
            "my_reaction": reactions["my_reaction"],
            "reactions": reactions["reactions"],
        }
        if uid == me_id:
            story["reacted_by"] = reactions["reacted_by"]
        groups[uid]["stories"].append(story)
    result = [groups[uid] for uid in order]
    result.sort(
        key=lambda grp: (
            grp["user"]["id"] == me_id,
            grp["stories"][-1]["created_at"],
        ),
        reverse=True,
    )
    return jsonify({"ok": True, "groups": result})


@app.post("/api/stories/<int:story_id>/react")
@login_required
def react_to_story(story_id):
    """Toggle/change the caller's Like/Love/Haha/Sad reaction to a story."""
    reaction = json_body().get("reaction")
    if reaction not in STORY_REACTIONS:
        return err("Choose a valid reaction.")
    db = get_db()
    cleanup_stories(db)
    story = db.execute(
        "SELECT * FROM stories WHERE id = ? AND created_at > ?",
        (story_id, now() - STORY_TTL),
    ).fetchone()
    if story is None:
        return err("Story not found.", 404)
    me_id = g.user["id"]
    if story["user_id"] == me_id:
        return err("You cannot react to your own story.", 403)
    if not are_friends(db, me_id, story["user_id"]):
        return err("You can only react to your friends' stories.", 403)

    existing = db.execute(
        "SELECT reaction FROM story_reactions "
        "WHERE story_id = ? AND user_id = ?",
        (story_id, me_id),
    ).fetchone()
    if existing is not None and existing["reaction"] == reaction:
        db.execute(
            "DELETE FROM story_reactions WHERE story_id = ? AND user_id = ?",
            (story_id, me_id),
        )
        current = None
    elif existing is not None:
        db.execute(
            "UPDATE story_reactions SET reaction = ?, created_at = ? "
            "WHERE story_id = ? AND user_id = ?",
            (reaction, now(), story_id, me_id),
        )
        current = reaction
    else:
        db.execute(
            "INSERT INTO story_reactions "
            "(story_id, user_id, reaction, created_at) VALUES (?, ?, ?, ?)",
            (story_id, me_id, reaction, now()),
        )
        current = reaction
    db.commit()
    return jsonify(
        {
            "ok": True,
            "story_id": story_id,
            "my_reaction": current,
            "reactions": _story_reaction_counts(db, story_id),
        }
    )


# ---------------------------------------------------------------- errors
@app.errorhandler(404)
def not_found(_e):
    return err("Not found.", 404)


@app.errorhandler(405)
def method_not_allowed(_e):
    return err("Method not allowed.", 405)


@app.errorhandler(413)
def too_large(_e):
    return err(
        "File is too large. Pictures and files are limited to 10 MB, "
        "story videos to 100 MB.",
        413,
    )


init_db()  # also create tables/uploads when imported by WSGI (PythonAnywhere)

if __name__ == "__main__":
    print("Adda server running: http://127.0.0.1:%d" % PORT)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
