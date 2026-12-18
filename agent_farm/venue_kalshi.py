"""Kalshi, for real: the official authenticated API with RSA-PSS
signing, exactly as Kalshi's docs specify.

* Base: ``https://external-api.kalshi.com/trade-api/v2``
* Every private call is signed: the message is
  ``<timestamp_ms><METHOD><path>`` and the signature is RSA-PSS
  (SHA-256, MGF1-SHA256, salt length = digest length), base64 --
  headers ``KALSHI-ACCESS-KEY`` / ``KALSHI-ACCESS-TIMESTAMP`` /
  ``KALSHI-ACCESS-SIGNATURE``.
* Orders carry our ``client_order_id`` so a retry is the same order,
  never a second one.
* Kalshi's API has no withdrawal endpoint at all -- withdrawals
  exist only in Kalshi's own web product, never through an API key.
  That is stated in the setup flow, and this client simply has no
  function that could move money off the venue.

The ``cryptography`` library is imported lazily, inside the signing
function: the Linux build does not carry it and never needs it, and
a Windows build missing it gets a clear VenueUnavailable instead of
an import crash.
"""
import base64
import json
import time

from .venue_common import VenueError, VenueUnavailable, call

BASE = "https://external-api.kalshi.com/trade-api/v2"
VENUE = "kalshi"


def _load_key(pem_bytes):
    try:
        from cryptography.hazmat.primitives.serialization import \
            load_pem_private_key
    except ImportError:
        raise VenueUnavailable(
            "Kalshi signing needs the 'cryptography' library, which "
            "is not in this build; the Kalshi lane stays paper.")
    try:
        return load_pem_private_key(pem_bytes, password=None)
    except Exception:
        raise VenueError(VENUE, 0,
                         "the saved Kalshi private key does not load "
                         "(it must be the PEM private key for the "
                         "API key id)")


def sign(private_key, timestamp_ms, method, path):
    """The Kalshi signature for one request. Kept separate so the
    test suite can verify it against the key's own public half."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    message = ("%d%s%s" % (timestamp_ms, method.upper(), path)
               ).encode("utf-8")
    signature = private_key.sign(
        message, padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256())
    return base64.b64encode(signature).decode()


class KalshiClient:
    def __init__(self, key_id, private_key_pem, transport=None,
                 clock=None):
        self.key_id = str(key_id)
        self._key = _load_key(private_key_pem)
        self.transport = transport
        self._clock = clock or time.time

    def _headers(self, method, path):
        ts = int(self._clock() * 1000)
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": str(ts),
            "KALSHI-ACCESS-SIGNATURE": sign(self._key, ts, method, path),
            "Content-Type": "application/json",
        }

    def _call(self, method, path, body=None):
        raw = json.dumps(body).encode() if body is not None else None
        return call(self.transport, VENUE, method, BASE + path,
                    self._headers(method, path), raw)

    # -- read side ---------------------------------------------------------

    def balance(self):
        """Real balance from the venue, in dollars."""
        out = self._call("GET", "/portfolio/balance")
        return {"balance_dollars": (out.get("balance") or 0) / 100.0,
                "portfolio_value_dollars":
                    (out.get("portfolio_value") or 0) / 100.0,
                "raw_cents": out.get("balance")}

    def book(self, ticker):
        out = self._call("GET", "/markets/%s/orderbook" % ticker)
        book = out.get("orderbook") or {}

        def best(rows, idx):
            vals = [r[idx] for r in (rows or [])
                    if isinstance(r, (list, tuple)) and len(r) > idx]
            return max(vals) if vals else None

        yes_bids = best(book.get("yes"), 0)
        no_bids = best(book.get("no"), 0)
        # A Yes ask is 100 minus the best No bid, in cents.
        return {"yes_bid": yes_bids,
                "yes_ask": (100 - no_bids) if no_bids is not None else None,
                "no_bid": no_bids,
                "no_ask": (100 - yes_bids) if yes_bids is not None else None}

    def open_orders(self):
        out = self._call("GET", "/portfolio/orders?status=resting")
        return out.get("orders") or []

    def get_order(self, order_id):
        out = self._call("GET", "/portfolio/orders/%s" % order_id)
        return out.get("order") or out

    # -- order side ----------------------------------------------------------

    def create_order(self, ticker, side, action, count, price_cents,
                     client_order_id):
        """side: 'yes'/'no'; action: 'buy'/'sell'; price in cents for
        the side being traded. Limit orders only -- this app never
        sends a raw market order (master spec)."""
        body = {"ticker": ticker, "client_order_id": client_order_id,
                "side": side, "action": action,
                "count": int(count), "type": "limit"}
        if side == "yes":
            body["yes_price"] = int(price_cents)
        else:
            body["no_price"] = int(price_cents)
        out = self._call("POST", "/portfolio/orders", body)
        order = out.get("order") or out
        return {"venue_order_id": order.get("order_id"),
                "status": order.get("status") or "resting",
                "raw_status": order.get("status")}

    def cancel_order(self, order_id):
        out = self._call("DELETE", "/portfolio/orders/%s" % order_id)
        order = out.get("order") or out
        return {"venue_order_id": order_id,
                "status": order.get("status") or "canceled"}
