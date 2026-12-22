"""Send events to a page's webhook_url, in the background."""

import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from fetch import FetchError, PublicHTTPHandler, PublicHTTPSHandler

TIMEOUT = 5                  # seconds
RETRY_DELAYS = (0, 5, 30)    # seconds to wait before each attempt
MAX_URL_LENGTH = 2000

log = logging.getLogger(__name__)

# Public addresses only, and redirects count as failures (they would drop the POST data).
opener = urllib.request.OpenerDirector()
for handler in (PublicHTTPHandler, PublicHTTPSHandler,
                urllib.request.HTTPDefaultErrorHandler, urllib.request.HTTPErrorProcessor):
    opener.add_handler(handler())


def is_valid_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError when the port is not a number
    except ValueError:
        return False
    return (parts.scheme in ("http", "https") and bool(parts.hostname)
            and len(url) <= MAX_URL_LENGTH and url.isascii() and url.isprintable()
            and " " not in url)


def deliver(url: str, event: dict) -> bool:
    data = json.dumps(event).encode()
    reason = ""
    for delay in RETRY_DELAYS:
        time.sleep(delay)
        try:
            req = urllib.request.Request(url, data=data, method="POST", headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (compatible; webhook/1.0)",
            })
            with opener.open(req, timeout=TIMEOUT):
                return True
        except urllib.error.HTTPError as exc:
            exc.close()
            reason = f"HTTP {exc.code}"
        except FetchError as exc:
            reason = str(exc)
            break  # not a public address: retrying will not help
        except (OSError, http.client.HTTPException, ValueError) as exc:
            reason = type(exc).__name__
    # The URL is not logged: it may contain a secret.
    log.warning("Webhook event %s was not delivered: %s", event["id"], reason)
    return False


def send(url: str, event: dict) -> None:
    """Deliver without making the visitor wait."""
    threading.Thread(target=deliver, args=(url, event), daemon=True).start()
