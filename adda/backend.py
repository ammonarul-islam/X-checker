#!/usr/bin/env python3
"""
আড্ডা (Adda) — ছোট সোশ্যাল ওয়েবসাইটের ব্যাকএন্ড।
Flask + SQLite, এক ফাইলেই সব।

Termux-এ চালানো:
    pip install flask
    python backend.py

সার্ভার চলবে http://127.0.0.1:5005 -এ। ডাটাবেস ফাইল (adda.db)
এই স্ক্রিপ্টের পাশেই তৈরি হবে।
"""

import os
import re
import secrets
import sqlite3
import threading
import time
from functools import wraps

from flask import Flask, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "adda.db")
PORT = 5005

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,20}$")
MAX_DISPLAY_NAME = 50
MAX_BIO = 200
MAX_POST = 2000
MAX_COMMENT = 1000
MAX_MESSAGE = 2000
MIN_PASSWORD = 6
MAX_PASSWORD = 128

# ---------------------------------------------------------------- CORS
# GitHub Pages আর localhost থেকে আসা রিকোয়েস্ট অনুমোদিত।
ALLOWED_ORIGINS = {
    "https://ammonarul-islam.github.io",
}


def _origin_allowed(origin):
    if not origin:
        return False
    if origin in ALLOWED_ORIGINS:
        return True
    # localhost / 127.0.0.1 যেকোনো পোর্টে (লোকাল টেস্টের জন্য)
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
        # Bearer টোকেন ব্যবহার হয়, কুকি নয় — তাই অন্য অরিজিনেও
        # পড়ার অনুমতি দিলে সেশন চুরির ঝুঁকি নেই।
        resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


# ---------------------------------------------------------------- ডাটাবেস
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


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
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
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            body TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS likes (
            post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            PRIMARY KEY (post_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            body TEXT NOT NULL,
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
        """
    )
    db.commit()
    db.close()


# ---------------------------------------------------------------- সাহায্যকারী
def now():
    return int(time.time())


def err(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def public_user(row):
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "bio": row["bio"],
        "created_at": row["created_at"],
    }


def json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def clean_text(value, max_len):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > max_len:
        return None
    return value


def current_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    if not token:
        return None
    row = get_db().execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token = ?",
        (token,),
    ).fetchone()
    return row


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return err("লগইন করা নেই। আবার লগইন করো।", 401)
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


def post_dict(db, row, me_id):
    like_count = db.execute(
        "SELECT COUNT(*) AS c FROM likes WHERE post_id = ?", (row["id"],)
    ).fetchone()["c"]
    liked = db.execute(
        "SELECT 1 FROM likes WHERE post_id = ? AND user_id = ?",
        (row["id"], me_id),
    ).fetchone() is not None
    comment_count = db.execute(
        "SELECT COUNT(*) AS c FROM comments WHERE post_id = ?", (row["id"],)
    ).fetchone()["c"]
    return {
        "id": row["id"],
        "body": row["body"],
        "created_at": row["created_at"],
        "author": {
            "id": row["author_id"],
            "username": row["author_username"],
            "display_name": row["author_name"],
        },
        "like_count": like_count,
        "liked_by_me": liked,
        "comment_count": comment_count,
    }


POST_SELECT = (
    "SELECT p.id, p.body, p.created_at, p.user_id AS author_id, "
    "u.username AS author_username, u.display_name AS author_name "
    "FROM posts p JOIN users u ON u.id = p.user_id "
)


# ---------------------------------------------------------------- লগইন রেট লিমিট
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


# ---------------------------------------------------------------- অথ (সাইনআপ/লগইন)
@app.get("/")
def index():
    return jsonify({"ok": True, "app": "আড্ডা", "status": "running"})


@app.post("/api/signup")
def signup():
    data = json_body()
    display_name = clean_text(data.get("display_name"), MAX_DISPLAY_NAME)
    username = data.get("username")
    password = data.get("password")

    if display_name is None:
        return err("নাম দাও (সর্বোচ্চ ৫০ অক্ষর)।")
    if not isinstance(username, str) or not USERNAME_RE.match(username.strip()):
        return err("ইউজারনেম ৩–২০ অক্ষরের হতে হবে — শুধু ইংরেজি অক্ষর, সংখ্যা আর _ চলবে।")
    username = username.strip()
    if not isinstance(password, str) or not (MIN_PASSWORD <= len(password) <= MAX_PASSWORD):
        return err("পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে।")

    db = get_db()
    exists = db.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if exists:
        return err("এই ইউজারনেমটা আগেই নেওয়া হয়েছে। অন্য একটা দাও।", 409)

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
        return err("ইউজারনেম আর পাসওয়ার্ড দুটোই দাও।")
    username = username.strip()

    if login_locked(username):
        return err("অনেকবার ভুল পাসওয়ার্ড দেওয়া হয়েছে। ১ মিনিট পরে আবার চেষ্টা করো।", 429)

    db = get_db()
    user = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if user is None or not check_password_hash(user["password_hash"], password):
        login_failed(username)
        return err("ইউজারনেম বা পাসওয়ার্ড ভুল।", 401)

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
        return err("নাম দাও (সর্বোচ্চ ৫০ অক্ষর)।")
    if not isinstance(bio, str) or len(bio.strip()) > MAX_BIO:
        return err("বায়ো সর্বোচ্চ ২০০ অক্ষরের হতে পারে।")
    db = get_db()
    db.execute(
        "UPDATE users SET display_name = ?, bio = ? WHERE id = ?",
        (display_name, bio.strip(), g.user["id"]),
    )
    db.commit()
    user = db.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    return jsonify({"ok": True, "user": public_user(user)})


# ---------------------------------------------------------------- পোস্ট ও ফিড
@app.get("/api/feed")
@login_required
def feed():
    db = get_db()
    me_id = g.user["id"]
    rows = db.execute(
        POST_SELECT
        + "WHERE p.user_id = ? OR p.user_id IN ("
        "  SELECT addressee_id FROM friendships "
        "  WHERE requester_id = ? AND status = 'accepted' "
        "  UNION "
        "  SELECT requester_id FROM friendships "
        "  WHERE addressee_id = ? AND status = 'accepted'"
        ") ORDER BY p.created_at DESC, p.id DESC LIMIT 100",
        (me_id, me_id, me_id),
    ).fetchall()
    return jsonify({"ok": True, "posts": [post_dict(db, r, me_id) for r in rows]})


@app.post("/api/posts")
@login_required
def create_post():
    body = clean_text(json_body().get("body"), MAX_POST)
    if body is None:
        return err("পোস্টে কিছু লিখো (সর্বোচ্চ ২০০০ অক্ষর)।")
    db = get_db()
    cur = db.execute(
        "INSERT INTO posts (user_id, body, created_at) VALUES (?, ?, ?)",
        (g.user["id"], body, now()),
    )
    db.commit()
    row = db.execute(POST_SELECT + "WHERE p.id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({"ok": True, "post": post_dict(db, row, g.user["id"])}), 201


def visible_post(db, post_id, me_id):
    """পোস্টটা নিজের বা বন্ধুর হলে রো ফেরত দাও, নাহলে None।"""
    row = db.execute(POST_SELECT + "WHERE p.id = ?", (post_id,)).fetchone()
    if row is None:
        return None
    if not are_friends(db, me_id, row["author_id"]):
        return None
    return row


@app.post("/api/posts/<int:post_id>/like")
@login_required
def toggle_like(post_id):
    db = get_db()
    me_id = g.user["id"]
    if visible_post(db, post_id, me_id) is None:
        return err("পোস্টটা পাওয়া যায়নি।", 404)
    existing = db.execute(
        "SELECT 1 FROM likes WHERE post_id = ? AND user_id = ?", (post_id, me_id)
    ).fetchone()
    if existing:
        db.execute(
            "DELETE FROM likes WHERE post_id = ? AND user_id = ?", (post_id, me_id)
        )
        liked = False
    else:
        db.execute(
            "INSERT INTO likes (post_id, user_id) VALUES (?, ?)", (post_id, me_id)
        )
        liked = True
    db.commit()
    count = db.execute(
        "SELECT COUNT(*) AS c FROM likes WHERE post_id = ?", (post_id,)
    ).fetchone()["c"]
    return jsonify({"ok": True, "liked_by_me": liked, "like_count": count})


@app.get("/api/posts/<int:post_id>/comments")
@login_required
def list_comments(post_id):
    db = get_db()
    if visible_post(db, post_id, g.user["id"]) is None:
        return err("পোস্টটা পাওয়া যায়নি।", 404)
    rows = db.execute(
        "SELECT c.id, c.body, c.created_at, u.id AS author_id, "
        "u.username AS author_username, u.display_name AS author_name "
        "FROM comments c JOIN users u ON u.id = c.user_id "
        "WHERE c.post_id = ? ORDER BY c.created_at ASC, c.id ASC",
        (post_id,),
    ).fetchall()
    comments = [
        {
            "id": r["id"],
            "body": r["body"],
            "created_at": r["created_at"],
            "author": {
                "id": r["author_id"],
                "username": r["author_username"],
                "display_name": r["author_name"],
            },
        }
        for r in rows
    ]
    return jsonify({"ok": True, "comments": comments})


@app.post("/api/posts/<int:post_id>/comments")
@login_required
def add_comment(post_id):
    body = clean_text(json_body().get("body"), MAX_COMMENT)
    if body is None:
        return err("কমেন্টে কিছু লিখো (সর্বোচ্চ ১০০০ অক্ষর)।")
    db = get_db()
    if visible_post(db, post_id, g.user["id"]) is None:
        return err("পোস্টটা পাওয়া যায়নি।", 404)
    cur = db.execute(
        "INSERT INTO comments (post_id, user_id, body, created_at) VALUES (?, ?, ?, ?)",
        (post_id, g.user["id"], body, now()),
    )
    db.commit()
    return jsonify({"ok": True, "comment_id": cur.lastrowid}), 201


# ---------------------------------------------------------------- বন্ধু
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


@app.get("/api/friends")
@login_required
def list_friends():
    db = get_db()
    me_id = g.user["id"]
    rows = db.execute(
        "SELECT u.* FROM friendships f JOIN users u ON u.id = "
        "CASE WHEN f.requester_id = ? THEN f.addressee_id ELSE f.requester_id END "
        "WHERE f.status = 'accepted' AND (f.requester_id = ? OR f.addressee_id = ?) "
        "ORDER BY u.display_name",
        (me_id, me_id, me_id),
    ).fetchall()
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
        return err("কার কাছে রিকোয়েস্ট পাঠাবে, তার ইউজারনেম দাও।")
    db = get_db()
    other = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
        (username.strip(),),
    ).fetchone()
    if other is None:
        return err("এই ইউজারনেমে কেউ নেই।", 404)
    me_id = g.user["id"]
    if other["id"] == me_id:
        return err("নিজেকে বন্ধু রিকোয়েস্ট পাঠানো যাবে না।")

    state = friendship_state(db, me_id, other["id"])
    if state == "friends":
        return err("তোমরা আগেই বন্ধু।", 409)
    if state == "sent":
        return err("রিকোয়েস্ট আগেই পাঠানো হয়েছে।", 409)
    if state == "received":
        # উল্টো দিক থেকে রিকোয়েস্ট এসে আছে — গ্রহণ করে নাও।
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
        return err("রিকোয়েস্টটা পাওয়া যায়নি।", 404)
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
        return err("রিকোয়েস্টটা পাওয়া যায়নি।", 404)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- প্রোফাইল
@app.get("/api/users/<username>")
@login_required
def user_profile(username):
    db = get_db()
    other = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if other is None:
        return err("এই ইউজারনেমে কেউ নেই।", 404)
    me_id = g.user["id"]
    state = friendship_state(db, me_id, other["id"])
    posts = []
    if state in ("self", "friends"):
        rows = db.execute(
            POST_SELECT
            + "WHERE p.user_id = ? ORDER BY p.created_at DESC, p.id DESC LIMIT 100",
            (other["id"],),
        ).fetchall()
        posts = [post_dict(db, r, me_id) for r in rows]
    profile = public_user(other)
    profile["friendship"] = state
    return jsonify({"ok": True, "profile": profile, "posts": posts})


# ---------------------------------------------------------------- মেসেজ
@app.get("/api/conversations")
@login_required
def conversations():
    """বন্ধুদের তালিকা + প্রত্যেকের সাথে শেষ মেসেজ।"""
    db = get_db()
    me_id = g.user["id"]
    friends = db.execute(
        "SELECT u.* FROM friendships f JOIN users u ON u.id = "
        "CASE WHEN f.requester_id = ? THEN f.addressee_id ELSE f.requester_id END "
        "WHERE f.status = 'accepted' AND (f.requester_id = ? OR f.addressee_id = ?) "
        "ORDER BY u.display_name",
        (me_id, me_id, me_id),
    ).fetchall()
    result = []
    for f in friends:
        last = db.execute(
            "SELECT body, created_at, sender_id FROM messages WHERE "
            "(sender_id = ? AND receiver_id = ?) OR "
            "(sender_id = ? AND receiver_id = ?) "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (me_id, f["id"], f["id"], me_id),
        ).fetchone()
        entry = public_user(f)
        entry["last_message"] = (
            {
                "body": last["body"],
                "created_at": last["created_at"],
                "mine": last["sender_id"] == me_id,
            }
            if last
            else None
        )
        result.append(entry)
    # যাদের সাথে সম্প্রতি কথা হয়েছে তারা উপরে
    result.sort(
        key=lambda e: e["last_message"]["created_at"] if e["last_message"] else 0,
        reverse=True,
    )
    return jsonify({"ok": True, "conversations": result})


def _friend_or_error(db, username, me_id):
    other = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if other is None:
        return None, err("এই ইউজারনেমে কেউ নেই।", 404)
    if not are_friends(db, me_id, other["id"]) or other["id"] == me_id:
        return None, err("শুধু বন্ধুদের মেসেজ পাঠানো যাবে।", 403)
    return other, None


@app.get("/api/messages/<username>")
@login_required
def list_messages(username):
    db = get_db()
    me_id = g.user["id"]
    other, error = _friend_or_error(db, username, me_id)
    if error:
        return error
    after = request.args.get("after", type=int) or 0
    rows = db.execute(
        "SELECT * FROM messages WHERE id > ? AND "
        "((sender_id = ? AND receiver_id = ?) OR "
        " (sender_id = ? AND receiver_id = ?)) "
        "ORDER BY created_at ASC, id ASC LIMIT 200",
        (after, me_id, other["id"], other["id"], me_id),
    ).fetchall()
    messages = [
        {
            "id": r["id"],
            "body": r["body"],
            "created_at": r["created_at"],
            "mine": r["sender_id"] == me_id,
        }
        for r in rows
    ]
    return jsonify(
        {"ok": True, "with": public_user(other), "messages": messages}
    )


@app.post("/api/messages/<username>")
@login_required
def send_message(username):
    body = clean_text(json_body().get("body"), MAX_MESSAGE)
    if body is None:
        return err("মেসেজে কিছু লিখো (সর্বোচ্চ ২০০০ অক্ষর)।")
    db = get_db()
    me_id = g.user["id"]
    other, error = _friend_or_error(db, username, me_id)
    if error:
        return error
    cur = db.execute(
        "INSERT INTO messages (sender_id, receiver_id, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (me_id, other["id"], body, now()),
    )
    db.commit()
    return (
        jsonify(
            {
                "ok": True,
                "message": {
                    "id": cur.lastrowid,
                    "body": body,
                    "created_at": now(),
                    "mine": True,
                },
            }
        ),
        201,
    )


@app.errorhandler(404)
def not_found(_e):
    return err("পাওয়া যায়নি।", 404)


@app.errorhandler(405)
def method_not_allowed(_e):
    return err("এই পদ্ধতিতে হবে না।", 405)


init_db()  # WSGI (PythonAnywhere) import-এর সময়ও টেবিল তৈরি হবে

if __name__ == "__main__":
    print("আড্ডা সার্ভার চলছে: http://127.0.0.1:%d" % PORT)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
