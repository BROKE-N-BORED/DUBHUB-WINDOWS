"""The coin venues, for real: official authenticated spot APIs.

Signing is each venue's own documented scheme:

* Kraken -- API-Sign = base64(HMAC-SHA512(path + SHA256(nonce +
  postdata), base64(secret))). Spot only; ``validate`` supported.
* Binance.US -- HMAC-SHA256 hex of the query string, header
  ``X-MBX-APIKEY``. The setup check reads the key's own API
  restrictions and REFUSES a key with withdrawals enabled.
* Bitstamp -- v2 HMAC-SHA256 over the auth string, method, host,
  path, content type, nonce, timestamp and payload.
* Gemini -- base64 JSON payload, HMAC-SHA384 signature headers.
* Coinbase Advanced Trade -- short-lived ES256 JWT per request
  (the ``cryptography`` library, imported lazily like Kalshi's).
  The setup check reads the key's permissions and REFUSES a key
  that can transfer funds.

Every order is a limit order with our client order id where the
venue takes one (Kraken ``userref``, Binance ``newClientOrderId``,
Coinbase ``client_order_id``, Gemini ``client_order_id``); Bitstamp
takes none, and that is named where it matters (a retry there is
guarded by the real ledger's own sending-record instead). No
leverage, no margin, no futures, no shorting anywhere in this file:
spot buys and sells only, per the master spec.
"""
import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import uuid

from .venue_common import VenueError, VenueUnavailable, call


def _hmac(key, msg, digest):
    return hmac.new(key, msg, digest).digest()


# -- Kraken -------------------------------------------------------------------

class KrakenClient:
    BASE = "https://api.kraken.com"
    VENUE = "kraken"

    def __init__(self, key, secret_b64, transport=None, clock=None):
        self.key = str(key)
        try:
            self._secret = base64.b64decode(secret_b64)
        except Exception:
            raise VenueError(self.VENUE, 0,
                             "the saved Kraken secret is not the "
                             "base64 secret Kraken issued")
        self.transport = transport
        self._clock = clock or time.time

    @staticmethod
    def sign(path, postdata, nonce, secret_bytes):
        digest = hashlib.sha256(
            (str(nonce) + postdata).encode()).digest()
        mac = _hmac(secret_bytes, path.encode() + digest,
                    hashlib.sha512)
        return base64.b64encode(mac).decode()

    def _private(self, name, params=None, validate=False):
        path = "/0/private/%s" % name
        nonce = str(int(self._clock() * 1000))
        data = {"nonce": nonce}
        data.update(params or {})
        if validate:
            data["validate"] = "true"
        postdata = urllib.parse.urlencode(data)
        headers = {"API-Key": self.key,
                   "API-Sign": self.sign(path, postdata, nonce,
                                         self._secret),
                   "Content-Type": "application/x-www-form-urlencoded"}
        out = call(self.transport, self.VENUE, "POST", self.BASE + path,
                   headers, postdata.encode())
        if out.get("error"):
            raise VenueError(self.VENUE, 200, "; ".join(out["error"]))
        return out.get("result") or {}

    def balances(self):
        raw = self._private("Balance")
        return {k: float(v) for k, v in raw.items()}

    def place_limit(self, pair, side, volume, price, client_ref,
                    validate=False):
        params = {"pair": pair, "type": side, "ordertype": "limit",
                  "volume": str(volume), "price": str(price)}
        if client_ref is not None:
            params["userref"] = int(client_ref)
        out = self._private("AddOrder", params, validate=validate)
        txid = (out.get("txid") or [None])[0]
        return {"venue_order_id": txid,
                "status": "validate_only" if validate else "open"}

    def cancel_order(self, order_id):
        out = self._private("CancelOrder", {"txid": order_id})
        return {"venue_order_id": order_id,
                "status": "canceled" if out.get("count") else "open"}

    def order_status(self, order_id):
        out = self._private("QueryOrders", {"txid": order_id})
        row = out.get(order_id) or {}
        return {"venue_order_id": order_id,
                "status": row.get("status") or "unknown",
                "filled": float(row.get("vol_exec") or 0)}

    def book(self, pair):
        url = "%s/0/public/Depth?pair=%s&count=1" % (self.BASE, pair)
        out = call(self.transport, self.VENUE, "GET", url)
        result = (out.get("result") or {})
        book = next(iter(result.values()), {}) if result else {}
        asks = book.get("asks") or []
        bids = book.get("bids") or []
        return {"ask": float(asks[0][0]) if asks else None,
                "bid": float(bids[0][0]) if bids else None}


# -- Binance.US -----------------------------------------------------------------

class BinanceUSClient:
    BASE = "https://api.binance.us"
    VENUE = "binanceus"

    def __init__(self, key, secret, transport=None, clock=None):
        self.key = str(key)
        self._secret = str(secret).encode()
        self.transport = transport
        self._clock = clock or time.time

    @staticmethod
    def sign(query, secret_bytes):
        return hmac.new(secret_bytes, query.encode(),
                        hashlib.sha256).hexdigest()

    def _signed(self, method, path, params=None):
        data = dict(params or {})
        data["timestamp"] = int(self._clock() * 1000)
        query = urllib.parse.urlencode(data)
        url = "%s%s?%s&signature=%s" % (
            self.BASE, path, query, self.sign(query, self._secret))
        return call(self.transport, self.VENUE, method, url,
                    {"X-MBX-APIKEY": self.key})

    def permissions(self):
        """The key's own restrictions, from the venue. Withdrawals
        enabled = the setup refuses this key."""
        out = self._signed("GET", "/sapi/v1/account/apiRestrictions")
        return {"can_withdraw": bool(out.get("enableWithdrawals")),
                "ip_restricted": bool(out.get("ipRestrict")),
                "raw": {k: out.get(k) for k in
                        ("enableWithdrawals", "enableInternalTransfer",
                         "ipRestrict", "enableSpotAndMarginTrading")}}

    def balances(self):
        out = self._signed("GET", "/api/v3/account")
        return {b["asset"]: float(b["free"])
                for b in out.get("balances") or []
                if float(b.get("free") or 0) > 0}

    def place_limit(self, symbol, side, quantity, price, client_id):
        out = self._signed("POST", "/api/v3/order", {
            "symbol": symbol, "side": side.upper(), "type": "LIMIT",
            "timeInForce": "GTC", "quantity": str(quantity),
            "price": str(price), "newClientOrderId": client_id})
        return {"venue_order_id": str(out.get("orderId")),
                "status": (out.get("status") or "NEW").lower()}

    def cancel_order(self, symbol, order_id):
        out = self._signed("DELETE", "/api/v3/order", {
            "symbol": symbol, "orderId": order_id})
        return {"venue_order_id": str(order_id),
                "status": (out.get("status") or "canceled").lower()}

    def order_status(self, symbol, order_id):
        out = self._signed("GET", "/api/v3/order", {
            "symbol": symbol, "orderId": order_id})
        return {"venue_order_id": str(order_id),
                "status": (out.get("status") or "unknown").lower(),
                "filled": float(out.get("executedQty") or 0)}

    def book(self, symbol):
        url = "%s/api/v3/ticker/bookTicker?symbol=%s" % (self.BASE,
                                                         symbol)
        out = call(self.transport, self.VENUE, "GET", url)
        return {"ask": float(out["askPrice"]) if out.get("askPrice")
                else None,
                "bid": float(out["bidPrice"]) if out.get("bidPrice")
                else None}


# -- Bitstamp ---------------------------------------------------------------------

class BitstampClient:
    BASE = "https://www.bitstamp.net"
    VENUE = "bitstamp"

    def __init__(self, key, secret, transport=None, clock=None):
        self.key = str(key)
        self._secret = str(secret).encode()
        self.transport = transport
        self._clock = clock or time.time

    def _call(self, method, path, params=None):
        nonce = str(uuid.uuid4())
        ts = str(int(self._clock() * 1000))
        payload = urllib.parse.urlencode(params or {})
        message = ("BITSTAMP %s" % self.key + method
                   + "www.bitstamp.net" + path
                   + ("application/x-www-form-urlencoded"
                      if payload else "")
                   + nonce + ts + "v2" + payload)
        signature = hmac.new(self._secret, message.encode(),
                             hashlib.sha256).hexdigest()
        headers = {"X-Auth": "BITSTAMP %s" % self.key,
                   "X-Auth-Nonce": nonce, "X-Auth-Timestamp": ts,
                   "X-Auth-Version": "v2",
                   "X-Auth-Signature": signature,
                   "Content-Type": "application/x-www-form-urlencoded"}
        return call(self.transport, self.VENUE, method,
                    self.BASE + path, headers,
                    payload.encode() if payload else None)

    def balances(self):
        rows = self._call("POST", "/api/v2/account_balances/")
        out = {}
        for row in rows if isinstance(rows, list) else []:
            out[row.get("currency")] = float(row.get("available") or 0)
        return out

    def place_limit(self, pair, side, amount, price, client_ref=None):
        # Bitstamp takes no client order id; the real ledger's
        # sending-record is the retry guard for this venue.
        verb = "buy" if side == "buy" else "sell"
        out = self._call("POST", "/api/v2/%s/%s/" % (verb, pair),
                         {"amount": str(amount), "price": str(price)})
        return {"venue_order_id": str(out.get("id")),
                "status": "open"}

    def cancel_order(self, order_id):
        out = self._call("POST", "/api/v2/cancel_order/",
                         {"id": order_id})
        return {"venue_order_id": str(order_id),
                "status": "canceled" if out.get("id") else "open"}

    def order_status(self, order_id):
        out = self._call("POST", "/api/v2/order_status/",
                         {"id": order_id})
        return {"venue_order_id": str(order_id),
                "status": (out.get("status") or "unknown").lower(),
                "filled": float(out.get("amount_remaining") or 0)}

    def book(self, pair):
        out = call(self.transport, self.VENUE, "GET",
                   "%s/api/v2/order_book/%s/" % (self.BASE, pair))
        asks = out.get("asks") or []
        bids = out.get("bids") or []
        return {"ask": float(asks[0][0]) if asks else None,
                "bid": float(bids[0][0]) if bids else None}


# -- Gemini ------------------------------------------------------------------------

class GeminiClient:
    BASE = "https://api.gemini.com"
    VENUE = "gemini"

    def __init__(self, key, secret, transport=None, clock=None):
        self.key = str(key)
        self._secret = str(secret).encode()
        self.transport = transport
        self._clock = clock or time.time
        self._nonce = int(self._clock() * 1000)

    def _call(self, path, params=None):
        self._nonce += 1
        payload = {"request": path, "nonce": self._nonce}
        payload.update(params or {})
        encoded = base64.b64encode(json.dumps(payload).encode())
        signature = hmac.new(self._secret, encoded,
                             hashlib.sha384).hexdigest()
        headers = {"X-GEMINI-APIKEY": self.key,
                   "X-GEMINI-PAYLOAD": encoded.decode(),
                   "X-GEMINI-SIGNATURE": signature,
                   "Content-Type": "text/plain"}
        out = call(self.transport, self.VENUE, "POST",
                   self.BASE + path, headers, b"")
        if isinstance(out, dict) and out.get("result") == "error":
            raise VenueError(self.VENUE, 200, out.get("message"))
        return out

    def balances(self):
        rows = self._call("/v1/balances")
        return {r["currency"]: float(r["available"])
                for r in rows if isinstance(rows, list)}

    def place_limit(self, symbol, side, amount, price, client_id):
        out = self._call("/v1/order/new", {
            "symbol": symbol, "amount": str(amount),
            "price": str(price), "side": side, "type": "exchange limit",
            "client_order_id": client_id})
        return {"venue_order_id": str(out.get("order_id")),
                "status": "open" if out.get("is_live") else "unknown"}

    def cancel_order(self, order_id):
        out = self._call("/v1/order/cancel", {"order_id": order_id})
        return {"venue_order_id": str(order_id),
                "status": "canceled" if out.get("is_cancelled")
                else "open"}

    def order_status(self, order_id):
        out = self._call("/v1/order/status", {"order_id": order_id})
        status = ("filled" if out.get("executed_amount") and
                  not out.get("is_live") else
                  "open" if out.get("is_live") else "unknown")
        return {"venue_order_id": str(order_id), "status": status,
                "filled": float(out.get("executed_amount") or 0)}

    def book(self, symbol):
        out = call(self.transport, self.VENUE, "GET",
                   "%s/v1/book/%s" % (self.BASE, symbol))
        asks = out.get("asks") or []
        bids = out.get("bids") or []
        return {"ask": float(asks[0]["price"]) if asks else None,
                "bid": float(bids[0]["price"]) if bids else None}


# -- Coinbase Advanced Trade ---------------------------------------------------------

class CoinbaseClient:
    BASE = "https://api.coinbase.com"
    VENUE = "coinbase"

    def __init__(self, key_name, private_key_pem, transport=None,
                 clock=None):
        self.key_name = str(key_name)
        self._pem = private_key_pem
        self.transport = transport
        self._clock = clock or time.time

    def _jwt(self, method, path):
        try:
            import jwt as _jwt  # PyJWT, bundled with the SDK set
        except ImportError:
            _jwt = None
        if _jwt is not None:
            now = int(self._clock())
            token = _jwt.encode(
                {"sub": self.key_name, "iss": "cdp", "nbf": now,
                 "exp": now + 120,
                 "uri": "%s %s%s" % (method.upper(), "api.coinbase.com",
                                     path)},
                self._pem, algorithm="ES256",
                headers={"kid": self.key_name,
                         "nonce": uuid.uuid4().hex})
            return token if isinstance(token, str) else token.decode()
        try:
            from cryptography.hazmat.primitives.serialization import \
                load_pem_private_key
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric.utils import \
                decode_dss_signature
        except ImportError:
            raise VenueUnavailable(
                "Coinbase signing needs PyJWT or the 'cryptography' "
                "library; neither is in this build, so the Coinbase "
                "lane stays paper.")
        import base64 as _b64

        def b64u(raw):
            return _b64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        now = int(self._clock())
        header = {"alg": "ES256", "kid": self.key_name,
                  "nonce": uuid.uuid4().hex, "typ": "JWT"}
        claims = {"sub": self.key_name, "iss": "cdp", "nbf": now,
                  "exp": now + 120,
                  "uri": "%s %s%s" % (method.upper(),
                                      "api.coinbase.com", path)}
        signing_input = "%s.%s" % (
            b64u(json.dumps(header).encode()),
            b64u(json.dumps(claims).encode()))
        key = load_pem_private_key(self._pem, password=None)
        der = key.sign(signing_input.encode(),
                       ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return "%s.%s" % (signing_input, b64u(raw))

    def _call(self, method, path, body=None):
        token = self._jwt(method, path)
        raw = json.dumps(body).encode() if body is not None else None
        return call(self.transport, self.VENUE, method,
                    self.BASE + path,
                    {"Authorization": "Bearer %s" % token,
                     "Content-Type": "application/json"}, raw)

    def permissions(self):
        """The key's own permissions from Coinbase. A key that can
        transfer is refused at setup."""
        out = self._call("GET", "/api/v3/brokerage/key_permissions")
        return {"can_view": bool(out.get("can_view")),
                "can_trade": bool(out.get("can_trade")),
                "can_transfer": bool(out.get("can_transfer"))}

    def balances(self):
        out = self._call("GET", "/api/v3/brokerage/accounts?limit=250")
        result = {}
        for acct in out.get("accounts") or []:
            bal = acct.get("available_balance") or {}
            result[acct.get("currency")] = float(bal.get("value") or 0)
        return result

    def place_limit(self, product_id, side, base_size, limit_price,
                    client_order_id):
        out = self._call("POST", "/api/v3/brokerage/orders", {
            "client_order_id": client_order_id,
            "product_id": product_id, "side": side.upper(),
            "order_configuration": {"limit_limit_gtc": {
                "base_size": str(base_size),
                "limit_price": str(limit_price)}}})
        result = (out.get("success_response") or {})
        if not out.get("success"):
            raise VenueError(self.VENUE, 200,
                             out.get("error_response") or out)
        return {"venue_order_id": result.get("order_id"),
                "status": "open"}

    def cancel_order(self, order_id):
        out = self._call(
            "POST", "/api/v3/brokerage/orders/batch_cancel",
            {"order_ids": [order_id]})
        results = out.get("results") or [{}]
        return {"venue_order_id": order_id,
                "status": "canceled" if results[0].get("success")
                else "open"}

    def order_status(self, order_id):
        out = self._call(
            "GET", "/api/v3/brokerage/orders/historical/%s" % order_id)
        order = out.get("order") or {}
        return {"venue_order_id": order_id,
                "status": (order.get("status") or "unknown").lower(),
                "filled": float(order.get("filled_size") or 0)}

    def book(self, product_id):
        out = call(self.transport, self.VENUE, "GET",
                   "%s/api/v3/brokerage/products/%s"
                   % (self.BASE, product_id))
        return {"ask": float(out["best_ask"]) if out.get("best_ask")
                else None,
                "bid": float(out["best_bid"]) if out.get("best_bid")
                else None}
