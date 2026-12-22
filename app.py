"""
LimitedTickets - a generator of single-device, smartphone-only web pages.

Each generated page:
  * can only be opened from a smartphone (tablets and desktops are refused);
  * becomes bound to the FIRST smartphone that opens it. Every later visit
    must come from that same phone (same browser), or it is refused.

How the device binding works
----------------------------
On the first smartphone visit the server creates a random 256-bit secret,
stores its SHA-256 hash in the database and sends the secret to the phone in
an HttpOnly cookie scoped to that page's path. The claim is done with an
atomic UPDATE ... WHERE device_hash IS NULL, so two phones opening the link
at the same instant cannot both win. Later visits must present the cookie;
its hash is compared in constant time.
"""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

from flask import (
    Flask, abort, g, make_response, redirect, render_template, request, url_for,
)

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "pages.db"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
# Set COOKIE_SECURE=0 only for local testing over plain http.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") != "0"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365 * 5  # 5 years
OTP_TTL = 10 * 60          # an enrolment code is valid for 10 minutes
OTP_MAX_ATTEMPTS = 5       # wrong guesses before the code is cancelled

app = Flask(__name__)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    token        TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    body         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    device_hash  TEXT,
    claimed_at   TEXT,
    claimed_ua   TEXT,
    otp_hash     TEXT,
    otp_expires  INTEGER,
    otp_attempts INTEGER NOT NULL DEFAULT 0
);
"""

# Columns added after the first release; added to existing databases on start.
MIGRATIONS = {
    "otp_hash": "ALTER TABLE pages ADD COLUMN otp_hash TEXT",
    "otp_expires": "ALTER TABLE pages ADD COLUMN otp_expires INTEGER",
    "otp_attempts": "ALTER TABLE pages ADD COLUMN otp_attempts INTEGER NOT NULL DEFAULT 0",
}


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(connect()) as conn:
        conn.executescript(SCHEMA)
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(pages)")}
        for column, ddl in MIGRATIONS.items():
            if column not in existing:
                conn.execute(ddl)


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_page(title: str, body: str) -> str:
    """Create a page and return its unguessable token."""
    token = secrets.token_urlsafe(16)
    with closing(connect()) as conn:
        conn.execute(
            "INSERT INTO pages (token, title, body, created_at) VALUES (?, ?, ?, ?)",
            (token, title, body, now()),
        )
    return token


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def otp_hash(token: str, code: str) -> str:
    return hashlib.sha256(f"{token}:{code}".encode()).hexdigest()


def issue_otp(token: str) -> str:
    """Create a new one-time enrolment code for a page, replacing any previous one."""
    code = f"{secrets.randbelow(10**6):06d}"
    db().execute(
        "UPDATE pages SET otp_hash = ?, otp_expires = ?, otp_attempts = 0 WHERE token = ?",
        (otp_hash(token, code), int(time.time()) + OTP_TTL, token),
    )
    return code


# --------------------------------------------------------------------------
# Smartphone detection
# --------------------------------------------------------------------------
# Phones: iPhone/iPod, Android *with* "Mobile" (Android tablets omit it),
# Windows Phone, and the generic "Mobi" token most mobile browsers send.
PHONE_RE = re.compile(r"iPhone|iPod|Android.+Mobile|Windows Phone|IEMobile|Mobi", re.I)
# Tablets and things that are not phones even if they say "Mobi".
NOT_PHONE_RE = re.compile(r"iPad|Tablet|Kindle|Silk|PlayBook|Nexus (7|9|10)", re.I)
BOT_RE = re.compile(r"bot|crawler|spider|preview|facebookexternalhit|WhatsApp|Slackbot|TelegramBot", re.I)


def is_smartphone(ua: str) -> bool:
    if not ua or BOT_RE.search(ua) or NOT_PHONE_RE.search(ua):
        return False
    return bool(PHONE_RE.search(ua))


def is_link_preview(ua: str) -> bool:
    return bool(ua and BOT_RE.search(ua))


# --------------------------------------------------------------------------
# Public routes
# --------------------------------------------------------------------------
@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, private"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def denied(reason: str, status: int = 403, enrol_token: str | None = None):
    return make_response(
        render_template("denied.html", reason=reason, enrol_token=enrol_token), status
    )


def bind_device(resp, token: str, secret: str):
    resp.set_cookie(
        f"dev_{token}",
        secret,
        max_age=COOKIE_MAX_AGE,
        path=f"/p/{token}",
        secure=COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )
    return resp


def load_page_for_phone(token):
    """Common checks: returns (page, None) or (None, error_response)."""
    ua = request.headers.get("User-Agent", "")
    if is_link_preview(ua):
        return None, denied("Open this link on your smartphone.")
    page = db().execute("SELECT * FROM pages WHERE token = ?", (token,)).fetchone()
    if page is None:
        abort(404)
    if not is_smartphone(ua):
        return None, denied("This page can only be opened on a smartphone.")
    return page, None


def is_owner(page) -> bool:
    presented = request.cookies.get(f"dev_{page['token']}", "")
    return bool(
        page["device_hash"]
        and presented
        and hmac.compare_digest(hash_secret(presented), page["device_hash"])
    )


ALREADY_CLAIMED = "This page has already been opened on another device."


@app.route("/p/<token>")
def view_page(token):
    page, error = load_page_for_phone(token)
    if error:
        return error

    # Already claimed: only the owning device may see it.
    if page["device_hash"]:
        if is_owner(page):
            return render_template("page.html", page=page)
        return denied(ALREADY_CLAIMED, enrol_token=token)

    # Not yet claimed: try to claim it atomically for this phone.
    ua = request.headers.get("User-Agent", "")
    secret = secrets.token_urlsafe(32)
    cur = db().execute(
        "UPDATE pages SET device_hash = ?, claimed_at = ?, claimed_ua = ? "
        "WHERE token = ? AND device_hash IS NULL",
        (hash_secret(secret), now(), ua[:500], token),
    )
    if cur.rowcount != 1:
        # Another phone won the race a moment ago.
        return denied(ALREADY_CLAIMED, enrol_token=token)

    resp = make_response(render_template("page.html", page=page, first_open=True))
    return bind_device(resp, token, secret)


@app.route("/p/<token>/enrol", methods=["GET", "POST"])
def enrol(token):
    """A refused phone enters an OTP to become the page's only authorized phone."""
    page, error = load_page_for_phone(token)
    if error:
        return error
    if not page["device_hash"]:
        return redirect(url_for("view_page", token=token))  # unclaimed: just open it
    if is_owner(page):
        return redirect(url_for("view_page", token=token))

    if request.method == "GET":
        return render_template("enrol.html", token=token)

    code = request.form.get("otp", "").strip()
    if not page["otp_hash"] or (page["otp_expires"] or 0) < time.time():
        return render_template("enrol.html", token=token,
                               error="No valid code for this page. Ask for a new one."), 403

    if not hmac.compare_digest(otp_hash(token, code), page["otp_hash"]):
        # Count the failure; cancel the code once too many wrong guesses were made.
        db().execute(
            "UPDATE pages SET otp_attempts = otp_attempts + 1 WHERE token = ?", (token,))
        db().execute(
            "UPDATE pages SET otp_hash = NULL, otp_expires = NULL "
            "WHERE token = ? AND otp_attempts >= ?", (token, OTP_MAX_ATTEMPTS))
        return render_template("enrol.html", token=token, error="Wrong code."), 403

    # Correct code: replace the authorized phone. The WHERE clause makes the code
    # single-use even if two phones submit it at the same moment.
    secret = secrets.token_urlsafe(32)
    cur = db().execute(
        "UPDATE pages SET device_hash = ?, claimed_at = ?, claimed_ua = ?, "
        "otp_hash = NULL, otp_expires = NULL, otp_attempts = 0 "
        "WHERE token = ? AND otp_hash = ?",
        (hash_secret(secret), now(), request.headers.get("User-Agent", "")[:500],
         token, page["otp_hash"]),
    )
    if cur.rowcount != 1:
        return render_template("enrol.html", token=token,
                               error="This code has already been used."), 403

    resp = redirect(url_for("view_page", token=token))
    return bind_device(resp, token, secret)


@app.route("/")
def index():
    return denied("Nothing to see here.", 404)


@app.route("/healthz")
def healthz():
    return "ok"


# --------------------------------------------------------------------------
# Admin API (JSON) - send the header "Authorization: Bearer <ADMIN_TOKEN>"
# --------------------------------------------------------------------------
def require_admin():
    if not ADMIN_TOKEN:
        abort(503, "ADMIN_TOKEN is not configured")
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.strip().encode(), ADMIN_TOKEN.encode()):
        abort(401)


def page_link(token: str) -> str:
    return url_for("view_page", token=token, _external=True)


@app.route("/api/pages", methods=["GET"])
def api_list():
    require_admin()
    pages = db().execute("SELECT * FROM pages ORDER BY created_at DESC").fetchall()
    return {"pages": [
        {
            "token": p["token"],
            "link": page_link(p["token"]),
            "title": p["title"],
            "created_at": p["created_at"],
            "claimed": p["device_hash"] is not None,
            "claimed_at": p["claimed_at"],
            "claimed_ua": p["claimed_ua"],
        }
        for p in pages
    ]}


@app.route("/api/pages", methods=["POST"])
def api_create():
    require_admin()
    title = request.form.get("title", "").strip()
    body = request.form.get("body", "").strip()
    if not title or not body:
        return {"error": "title and body are required"}, 400
    try:
        count = int(request.form.get("count", 1))
    except ValueError:
        count = 0
    if not 1 <= count <= 500:
        return {"error": "count must be a number from 1 to 500"}, 400
    tokens = [create_page(title, body) for _ in range(count)]
    return {"pages": [{"token": t, "link": page_link(t)} for t in tokens]}, 201


@app.route("/api/pages/<token>/unlock", methods=["POST"])
def api_unlock(token):
    """Unbind a page so it can be claimed again (e.g. user lost their phone)."""
    require_admin()
    cur = db().execute(
        "UPDATE pages SET device_hash = NULL, claimed_at = NULL, claimed_ua = NULL, "
        "otp_hash = NULL, otp_expires = NULL, otp_attempts = 0 WHERE token = ?",
        (token,),
    )
    if cur.rowcount == 0:
        return {"error": "page not found"}, 404
    return {"token": token, "claimed": False}


@app.route("/api/pages/<token>/otp", methods=["POST"])
def api_otp(token):
    """Create an enrolment code for a page, e.g. when its phone was lost."""
    require_admin()
    page = db().execute("SELECT device_hash FROM pages WHERE token = ?", (token,)).fetchone()
    if page is None:
        return {"error": "page not found"}, 404
    if not page["device_hash"]:
        return {"error": "page is not locked to a phone; just open its link"}, 409
    return {"token": token, "code": issue_otp(token), "expires_in": OTP_TTL}


@app.route("/api/pages/<token>", methods=["DELETE"])
def api_delete(token):
    require_admin()
    cur = db().execute("DELETE FROM pages WHERE token = ?", (token,))
    if cur.rowcount == 0:
        return {"error": "page not found"}, 404
    return {"token": token, "deleted": True}


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
