"""Fetch the text of a public web address, to be used as a page body."""

import http.client
import ipaddress
import re
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser

MAX_BYTES = 1_000_000
SOCKET_TIMEOUT = 5     # seconds to connect, or to wait for more data
TOTAL_TIMEOUT = 15     # seconds to download the content
TEXT_TYPES = {"application/json", "application/xml", "application/xhtml+xml"}


class FetchError(Exception):
    """The content could not be copied; the message is safe to show."""


# --------------------------------------------------------------------------
# Connections: public addresses only
# --------------------------------------------------------------------------
def is_public(address: str) -> bool:
    return ipaddress.ip_address(address.split("%")[0]).is_global


def check_peer(conn):
    # Checked on the live connection, before the request is sent, so neither
    # redirects nor DNS tricks can reach the server's internal network.
    if not is_public(conn.sock.getpeername()[0]):
        conn.close()
        raise FetchError("the URL must be a public address")


class PublicHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        check_peer(self)


class PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        check_peer(self)


class PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(PublicHTTPConnection, req)


class PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PublicHTTPSConnection, req)


# Only these handlers: no file://, no ftp://, no proxy.
opener = urllib.request.OpenerDirector()
for handler in (PublicHTTPHandler, PublicHTTPSHandler, urllib.request.UnknownHandler,
                urllib.request.HTTPRedirectHandler, urllib.request.HTTPDefaultErrorHandler,
                urllib.request.HTTPErrorProcessor):
    opener.add_handler(handler())


# --------------------------------------------------------------------------
# HTML to plain text
# --------------------------------------------------------------------------
class TextExtractor(HTMLParser):
    SKIP = {"script", "style", "title", "template", "noscript"}
    BLOCK = {"address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
             "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li",
             "main", "nav", "ol", "p", "pre", "section", "table", "tr", "ul"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skipping = max(0, self.skipping - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    parser = TextExtractor()
    parser.feed(html)
    parser.close()
    lines = (re.sub(r"[ \xa0]+", " ", line).strip() for line in "".join(parser.parts).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# --------------------------------------------------------------------------
def decode(data: bytes, charset: str | None) -> str:
    for encoding in (charset, "utf-8"):
        try:
            if encoding:
                return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            pass
    return data.decode("cp1252", errors="replace")


def fetch_text(url: str) -> str:
    """Return the text found at url, or raise FetchError."""
    if not re.match(r"https?://", url, re.I):
        raise FetchError("body_url must start with http:// or https://")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; fetch/1.0)"})
        with opener.open(req, timeout=SOCKET_TIMEOUT) as resp:
            kind = resp.headers.get_content_type()
            if not (kind.startswith("text/") or kind in TEXT_TYPES):
                raise FetchError(f"body_url is not text (it is {kind})")
            data = b""
            deadline = time.monotonic() + TOTAL_TIMEOUT
            while chunk := resp.read1(65536):
                data += chunk
                if len(data) > MAX_BYTES:
                    raise FetchError("body_url content is larger than 1 MB")
                if time.monotonic() > deadline:
                    raise FetchError("body_url took too long to download")
            charset = resp.headers.get_content_charset()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise FetchError(f"body_url answered with HTTP {exc.code}") from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise FetchError("body_url could not be reached") from exc

    text = decode(data, charset).replace("\x00", "")
    if kind in ("text/html", "application/xhtml+xml"):
        text = html_to_text(text)
    text = text.strip()
    if not text:
        raise FetchError("body_url contains no text")
    return text
