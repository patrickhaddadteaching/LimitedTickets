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

    # Update a page: send title, body or both. The link and the phone lock do not change.
    TOKEN=token-from-the-list
    curl -s -H "$AUTH" -X PATCH "$BASE/api/pages/$TOKEN" \
      --data-urlencode "title=Concert ticket" \
      --data-urlencode "body=Row 5, seat 20"

    # Copy the body from another URL: send body_url instead of body, when creating or updating
    curl -s -H "$AUTH" -X PATCH "$BASE/api/pages/$TOKEN" \
      --data-urlencode "body_url=https://example.com/"

    # Per page: unlock, get an enrol code, delete
    curl -s -H "$AUTH" -X POST "$BASE/api/pages/$TOKEN/unlock"
    curl -s -H "$AUTH" -X POST "$BASE/api/pages/$TOKEN/otp"
    curl -s -H "$AUTH" -X DELETE "$BASE/api/pages/$TOKEN"

About `body_url`:
- The text is copied once. If the source changes later, send `body_url` again to refresh the page.
- Web pages are converted to plain text: no images, links or formatting. Text that the source page
  builds with JavaScript is not seen.
- The address must be public, need no login, and return text of at most 1 MB. Otherwise the call
  returns an error (422) and nothing is created or changed.

### Webhook events
Add `webhook_url` when creating a page to be told what happens to it:

    curl -s -H "$AUTH" "$BASE/api/pages" \
      --data-urlencode "title=Concert ticket" \
      --data-urlencode "body=Row 3, seat 12" \
      --data-urlencode "webhook_url=https://your-server.example/hook"

| `event` | Sent when |
|---|---|
| `page_opened` | The authorized phone opens or reloads the page, every time. `first_open` is `true` when this opening locked the page to the phone. |
| `phone_change_requested` | A refused phone opens **Enrol this phone**. |

Each event is a JSON `POST`. Example of `page_opened`:

    {
      "id": "5f0c...",
      "event": "page_opened",
      "occurred_at": "2026-12-23T10:15:00+00:00",
      "token": "the-page-token",
      "link": "https://your-host/p/the-page-token",
      "title": "Concert ticket",
      "user_agent": "the browser of the phone",
      "first_open": true
    }

Example of `phone_change_requested`:

    {
      "id": "a91b...",
      "event": "phone_change_requested",
      "occurred_at": "2026-12-23T18:42:00+00:00",
      "token": "the-page-token",
      "link": "https://your-host/p/the-page-token",
      "title": "Concert ticket",
      "user_agent": "the browser of the phone asking for access"
    }

`first_open` is only present in `page_opened`. Check `event` before acting: both types go to the same address.

- **Openings:** a refused phone does not send `page_opened`. After a phone change, the new phone's
  openings have `first_open` set to `false`; after an `unlock`, the next opening is a first one again.
- **Phone changes:** to accept, call `POST /api/pages/<token>/otp` and give the code to the ticket holder.
  Check who is asking first: anyone who has the link can make a request. At most one of these events is
  sent per page per minute, and none while a valid code is waiting to be used.
- **Delivery:** answer with a 2xx status within 5 seconds. Otherwise the event is retried after 5, then
  30 seconds, and then dropped. A retry has the same `id`. Events can arrive out of order: use
  `occurred_at`. Redirects are not followed.
- **Address:** it must be public, so `localhost` does not work. Events are not signed: put a secret in
  the URL (`?key=...`) and check it on your side.

In production, serve over HTTPS and leave `COOKIE_SECURE` unset (the device cookie is HTTPS-only).

## Install on Render
Render deploys from a Git repo and reads its settings from `render.yaml`: a web service, a 1 GB disk
for the database, and a generated `ADMIN_TOKEN`. The disk requires a paid plan.

1. **Recommended:** add this under `envVars` in `render.yaml`, so the API returns `https://` links:

        - key: FORWARDED_ALLOW_IPS
          value: "*"

2. Create an empty **private** repo on GitHub, then push the project from its folder:

        echo ".claude/settings.local.json" >> .gitignore
        git init -b main
        git add .
        git status        # pages.db and Myvenv/ should NOT be listed
        git commit -m "Initial commit"
        git remote add origin https://github.com/<you>/<repo>.git
        git push -u origin main

3. In the [Render dashboard](https://dashboard.render.com), choose **New → Blueprint**, connect GitHub,
   select the repo and apply. Wait until the `limited-tickets` service shows **Live**.
4. Check that `https://<your-service>.onrender.com/healthz` returns `ok`.
5. Copy `ADMIN_TOKEN` from the service's **Environment** tab, then create a test page with the
   [Admin API](#admin-api), using `https://<your-service>.onrender.com` as `BASE`.
   The first phone to open the link locks the page.

After that:
- Each push to `main` redeploys automatically, with a short downtime because of the disk.
- Pages are kept on the disk across redeploys. Your local `pages.db` is not copied to Render.
- To use `generate.py` in production, run it from the service's **Shell** tab with `--base-url`.
- If a deploy fails, check the service's **Logs** tab.

### Where ADMIN_TOKEN is defined
Render generates it. `render.yaml` declares it, without containing the value:

    - key: ADMIN_TOKEN
      generateValue: true

Render creates a random value when the Blueprint is first applied, and stores it as an environment
variable on the service. `app.py` reads it at startup. It stays the same across redeploys.

- **See it:** Render dashboard → `limited-tickets` service → **Environment** → reveal or copy `ADMIN_TOKEN`.
- **Change it:** edit the value there and save with a redeploy. The old token stops working once the
  new version is live. Pages and phone locks are not affected.
- Never put the real value in `render.yaml` or this README: both are pushed to GitHub.
  `change-me` is only for running locally.

## Moving a page to another phone
A phone that is refused because the page is locked to another phone sees an **Enrol this phone**
link. It asks for a 6-digit one-time code; the right code makes this phone the only authorized one,
and the previous phone loses access. Only the
organiser can create the code, with the admin API: `POST /api/pages/<token>/otp`.

A code works once, and creating a new code replaces the previous one. Two optional fields set its limits:

| Field | Meaning | Default | Allowed |
|---|---|---|---|
| `expires_in` | How long the code is valid, in seconds | 600 (10 minutes) | 60 to 604800 (7 days) |
| `max_attempts` | Wrong tries before the code is cancelled | 5 | 1 to 20 |

For example, a code valid for 1 hour and cancelled after 3 wrong tries:

    curl -s -H "$AUTH" -X POST "$BASE/api/pages/$TOKEN/otp" \
      --data-urlencode "expires_in=3600" \
      --data-urlencode "max_attempts=3"

## Limits
- The lock is a cookie on the phone's browser. Clearing site data, private mode, or switching
  browsers on the same phone counts as a new device and is refused. Use the API's `unlock` call to free it.
- Phone detection relies on the User-Agent plus a touch/screen-size check in the browser.
  A determined user can fake both; this stops casual sharing, not a skilled attacker.
