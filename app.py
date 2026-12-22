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

import webhook
from fetch import FetchError, fetch_text

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "pages.db"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
# Set COOKIE_SECURE=0 only for local testing over plain http.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") != "0"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365 * 5  # 5 years
# Enrolment codes: defaults, and the limits accepted by the API.
OTP_TTL = 10 * 60          # seconds a code is valid
OTP_TTL_RANGE = (60, 7 * 24 * 60 * 60)   # 1 minute to 7 days
OTP_MAX_ATTEMPTS = 5       # wrong guesses before the code is cancelled
OTP_MAX_ATTEMPTS_RANGE = (1, 20)
WEBHOOK_INTERVAL = 60      # at most one phone change event per page in this many seconds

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
    otp_attempts INTEGER NOT NULL DEFAULT 0,
    webhook_url  TEXT,
    webhook_last INTEGER,
    otp_max_attempts INTEGER NOT NULL DEFAULT 5
);
"""

# Columns added after the first release; added to existing databases on start.
MIGRATIONS = {
    "otp_hash": "ALTER TABLE pages ADD COLUMN otp_hash TEXT",
    "otp_expires": "ALTER TABLE pages ADD COLUMN otp_expires INTEGER",
    "otp_attempts": "ALTER TABLE pages ADD COLUMN otp_attempts INTEGER NOT NULL DEFAULT 0",
    "webhook_url": "ALTER TABLE pages ADD COLUMN webhook_url TEXT",
    "webhook_last": "ALTER TABLE pages ADD COLUMN webhook_last INTEGER",
    "otp_max_attempts": "ALTER TABLE pages ADD COLUMN otp_max_attempts INTEGER NOT NULL DEFAULT 5",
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


def create_page(title: str, body: str, webhook_url: str | None = None) -> str:
    """Create a page and return its unguessable token."""
    token = secrets.token_urlsafe(16)
    with closing(connect()) as conn:
        conn.execute(
            "INSERT INTO pages (token, title, body, created_at, webhook_url) VALUES (?, ?, ?, ?, ?)",
            (token, title, body, now(), webhook_url),
        )
    return token


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def otp_hash(token: str, code: str) -> str:
    return hashlib.sha256(f"{token}:{code}".encode()).hexdigest()


def issue_otp(token: str, ttl: int, max_attempts: int) -> str:
    """Create a new one-time enrolment code for a page, replacing any previous one."""
    code = f"{secrets.randbelow(10**6):06d}"
    db().execute(
        "UPDATE pages SET otp_hash = ?, otp_expires = ?, otp_attempts = 0, otp_max_attempts = ? "
        "WHERE token = ?",
        (otp_hash(token, code), int(time.time()) + ttl, max_attempts, token),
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


def send_event(page, event: str, **details):
    """Send an event to the page's webhook, if it has one."""
    if not page["webhook_url"]:
        return
    webhook.send(page["webhook_url"], {
        "id": secrets.token_hex(16),
        "event": event,
        "occurred_at": now(),
        "token": page["token"],
        "link": page_link(page["token"]),
        "title": page["title"],
        "user_agent": request.headers.get("User-Agent", "")[:500],
        **details,
    })


@app.route("/p/<token>")
def view_page(token):
    page, error = load_page_for_phone(token)
    if error:
        return error

    # Already claimed: only the owning device may see it.
    if page["device_hash"]:
        if is_owner(page):
            send_event(page, "page_opened", first_open=False)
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

    send_event(page, "page_opened", first_open=True)
    resp = make_response(render_template("page.html", page=page, first_open=True))
    return bind_device(resp, token, secret)


def notify_phone_change(page):
    """Tell the page's webhook that a refused phone asks to become the authorized one."""
    if not page["webhook_url"]:
        return
    ts = int(time.time())
    if page["otp_hash"] and (page["otp_expires"] or 0) >= ts:
        return  # a code was already issued: the visitor is here to type it
    cur = db().execute(
        "UPDATE pages SET webhook_last = ? "
        "WHERE token = ? AND (webhook_last IS NULL OR webhook_last <= ?)",
        (ts, page["token"], ts - WEBHOOK_INTERVAL),
    )
    if cur.rowcount != 1:
        return  # an event was sent a moment ago
    send_event(page, "phone_change_requested")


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
        notify_phone_change(page)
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
            "WHERE token = ? AND otp_attempts >= otp_max_attempts", (token,))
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


@app.errorhandler(FetchError)
def fetch_failed(exc):
    return {"error": str(exc)}, 422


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
            "webhook_url": p["webhook_url"],
        }
        for p in pages
    ]}


@app.route("/api/pages", methods=["POST"])
def api_create():
    require_admin()
    title = request.form.get("title", "").strip()
    body = request.form.get("body", "").strip()
    body_url = request.form.get("body_url", "").strip()
    if body and body_url:
        return {"error": "send body or body_url, not both"}, 400
    if not title or not (body or body_url):
        return {"error": "title and body (or body_url) are required"}, 400
    try:
        count = int(request.form.get("count", 1))
    except ValueError:
        count = 0
    if not 1 <= count <= 500:
        return {"error": "count must be a number from 1 to 500"}, 400
    webhook_url = request.form.get("webhook_url", "").strip() or None
    if webhook_url and not webhook.is_valid_url(webhook_url):
        return {"error": "webhook_url must be a valid http:// or https:// address"}, 400
    if body_url:
        body = fetch_text(body_url)
    tokens = [create_page(title, body, webhook_url) for _ in range(count)]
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


def int_field(name: str, default: int, limits: tuple[int, int]) -> int | None:
    """Read a whole number from the form; None if it is invalid or out of limits."""
    try:
        value = int(request.form.get(name, default))
    except ValueError:
        return None
    return value if limits[0] <= value <= limits[1] else None


@app.route("/api/pages/<token>/otp", methods=["POST"])
def api_otp(token):
    """Create an enrolment code for a page, e.g. when its phone was lost."""
    require_admin()
    ttl = int_field("expires_in", OTP_TTL, OTP_TTL_RANGE)
    if ttl is None:
        return {"error": "expires_in must be a number of seconds from %d to %d" % OTP_TTL_RANGE}, 400
    max_attempts = int_field("max_attempts", OTP_MAX_ATTEMPTS, OTP_MAX_ATTEMPTS_RANGE)
    if max_attempts is None:
        return {"error": "max_attempts must be a number from %d to %d" % OTP_MAX_ATTEMPTS_RANGE}, 400
    page = db().execute("SELECT device_hash FROM pages WHERE token = ?", (token,)).fetchone()
    if page is None:
        return {"error": "page not found"}, 404
    if not page["device_hash"]:
        return {"error": "page is not locked to a phone; just open its link"}, 409
    return {"token": token, "code": issue_otp(token, ttl, max_attempts),
            "expires_in": ttl, "max_attempts": max_attempts}


@app.route("/api/pages/<token>", methods=["PATCH"])
def api_update(token):
    """Change a page's title and/or body. The link and the phone lock are kept."""
    require_admin()
    title = request.form.get("title")
    body = request.form.get("body")
    body_url = request.form.get("body_url")
    if body is not None and body_url is not None:
        return {"error": "send body or body_url, not both"}, 400
    if title is None and body is None and body_url is None:
        return {"error": "send title, body or body_url"}, 400
    title = title.strip() if title is not None else None
    body = body.strip() if body is not None else None
    if title == "" or body == "":
        return {"error": "title and body cannot be empty"}, 400
    if body_url is not None:
        if db().execute("SELECT 1 FROM pages WHERE token = ?", (token,)).fetchone() is None:
            return {"error": "page not found"}, 404
        body = fetch_text(body_url.strip())
    # COALESCE keeps the current value of a field that was not sent.
    cur = db().execute(
        "UPDATE pages SET title = COALESCE(?, title), body = COALESCE(?, body) WHERE token = ?",
        (title, body, token),
    )
    if cur.rowcount == 0:
        return {"error": "page not found"}, 404
    page = db().execute("SELECT title, body FROM pages WHERE token = ?", (token,)).fetchone()
    if page is None:  # deleted in the meantime
        return {"error": "page not found"}, 404
    return {"token": token, "link": page_link(token), "title": page["title"], "body": page["body"]}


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
