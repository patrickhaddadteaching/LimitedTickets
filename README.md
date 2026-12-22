# LimitedTickets

Generates web pages that open only on a smartphone, and only on the first phone that opens them.

Requires Python 3.13.11 (pinned in `.python-version`).

## Run locally
    python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt
    ADMIN_TOKEN=change-me COOKIE_SECURE=0 .venv/bin/python app.py

- Admin API: see below
- CLI: `.venv/bin/python generate.py "Title" "Content" --count 10 --base-url https://your-host`

## Admin API
There is no admin web page. Every call needs your `ADMIN_TOKEN` in the `Authorization` header
and returns JSON. In production, replace `BASE` with your HTTPS address.

    BASE=http://localhost:5000
    AUTH="Authorization: Bearer change-me"

    # Create pages (count is optional, 1-500; each page locks to its own phone)
    curl -s -H "$AUTH" "$BASE/api/pages" \
      --data-urlencode "title=Concert ticket" \
      --data-urlencode "body=Row 3, seat 12" \
      --data-urlencode "count=1"

    # List pages, with their tokens and status
    curl -s -H "$AUTH" "$BASE/api/pages"

    # Per page: unlock, get an enrol code, delete
    TOKEN=token-from-the-list
    curl -s -H "$AUTH" -X POST "$BASE/api/pages/$TOKEN/unlock"
    curl -s -H "$AUTH" -X POST "$BASE/api/pages/$TOKEN/otp"
    curl -s -H "$AUTH" -X DELETE "$BASE/api/pages/$TOKEN"

In production, serve over HTTPS and leave `COOKIE_SECURE` unset (the device cookie is HTTPS-only).

## Moving a page to another phone
A phone that is refused because the page is locked to another phone sees an **Enrol this phone**
link. It asks for a 6-digit one-time code; the right code makes this phone the only authorized one,
and the previous phone loses access. Only the
organiser can create the code, with the admin API: `POST /api/pages/<token>/otp`.

A code is valid for 10 minutes, works once, and is cancelled after 5 wrong tries.
Creating a new code replaces the previous one.

## Limits
- The lock is a cookie on the phone's browser. Clearing site data, private mode, or switching
  browsers on the same phone counts as a new device and is refused. Use the API's `unlock` call to free it.
- Phone detection relies on the User-Agent plus a touch/screen-size check in the browser.
  A determined user can fake both; this stops casual sharing, not a skilled attacker.
