"""Shared pieces for the real venue clients: one HTTP transport and
one error shape.

Every client takes an injectable ``transport`` with the signature
``transport(method, url, headers, body_bytes) -> (status, obj)`` --
that seam is what the whole real-money test suite runs on, so order
construction and signing are proven without a network, a funded
account, or a single real request.

Errors carry the venue's status and a short body excerpt. They
never carry a header, a signature, or a secret: request headers are
built inside the clients and are never put into an exception, and
``realexec`` additionally scrubs any known secret value out of any
text before it can reach a log or a screen.
"""
import json
import urllib.error
import urllib.request

from . import https_ctx


class VenueError(RuntimeError):
    def __init__(self, venue, status, detail):
        self.venue = venue
        self.status = status
        super().__init__("%s: HTTP %s: %s"
                         % (venue, status, str(detail)[:300]))


class VenueUnavailable(RuntimeError):
    """This venue cannot be wired in this build (missing official
    SDK, missing crypto library) -- the lane stays paper there, and
    this reason is what gets shown, never a fake real path."""


def default_transport(method, url, headers, body, timeout=20):
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=dict(headers or {}))
    try:
        with https_ctx.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, _parse(raw)
    except urllib.error.HTTPError as e:
        return e.code, _parse(e.read())
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise VenueError("network", 0, type(e).__name__)


def _parse(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw[:300].decode("utf-8", "replace")}


def call(transport, venue, method, url, headers=None, body=None):
    """One call through the transport; non-2xx becomes VenueError."""
    status, obj = (transport or default_transport)(
        method, url, headers or {}, body)
    if not (200 <= int(status) < 300):
        detail = obj
        if isinstance(obj, dict):
            detail = (obj.get("error") or obj.get("message")
                      or obj.get("raw") or obj)
        raise VenueError(venue, status, detail)
    return obj
