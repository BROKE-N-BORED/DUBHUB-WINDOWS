"""Polymarket, for real: the CURRENT official CLOB SDK.

The Dec 17 research finding stands: the original ``py-clob-client``
was archived and stopped working after CLOB V2. The live successor
is ``py-clob-client-v2`` (import name ``py_clob_client_v2``); the
newer unified ``py-sdk`` is the other official option. This adapter
prefers ``py_clob_client_v2`` and falls back to ``py-sdk``'s CLOB
surface if present. If NEITHER imports, the client reports
unavailable with the exact reason and the Polymarket lane stays
paper in real mode -- a real path is never faked.

The SDK is imported lazily and built through an injectable factory
(``sdk_factory``), which is the seam the test suite uses: order
construction is proven against a fake SDK object, with no network
and no wallet.

Auth model (Polymarket CLOB): an EOA private key signs; API
credentials (key/secret/passphrase) are derived from it via the
SDK's create_or_derive_api_creds; orders are signed EIP-712 by the
SDK itself. The wallet key lives only in the DPAPI vault; this
module receives it in memory from ``realexec`` and never writes it
anywhere.
"""
import json

from .venue_common import VenueError, VenueUnavailable, call

HOST = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"
CHAIN_ID = 137  # Polygon mainnet
VENUE = "polymarket"


def _default_sdk_factory(private_key_hex, funder=None):
    """Build the real SDK client. Raises VenueUnavailable with the
    exact reason when no live official SDK is importable."""
    try:
        from py_clob_client_v2.client import ClobClient
        from py_clob_client_v2.clob_types import ApiCreds  # noqa: F401
    except ImportError:
        try:
            from py_sdk import Polymarket  # noqa: F401
            raise VenueUnavailable(
                "py-sdk is present but this build's adapter targets "
                "py-clob-client-v2; the Polymarket lane stays paper "
                "until the adapter is verified against py-sdk.")
        except ImportError:
            raise VenueUnavailable(
                "The official Polymarket SDK (py-clob-client-v2) is "
                "not installed in this build; the Polymarket lane "
                "stays paper in real mode. The archived "
                "py-clob-client is NOT used -- it no longer works "
                "after CLOB V2.")
    kwargs = {"host": HOST, "chain_id": CHAIN_ID,
              "key": private_key_hex}
    if funder:
        kwargs["funder"] = funder
        kwargs["signature_type"] = 1  # email/Magic proxy wallet
    client = ClobClient(**kwargs)
    try:
        creds = client.create_or_derive_api_creds()
        client.set_api_creds(creds)
    except Exception as exc:
        raise VenueError(VENUE, 0,
                         "Polymarket API credential derivation "
                         "failed: %s" % type(exc).__name__)
    return client


class PolymarketClient:
    def __init__(self, private_key_hex, funder=None, transport=None,
                 sdk_factory=None):
        self._key = private_key_hex
        self._funder = funder
        self.transport = transport
        self._factory = sdk_factory or _default_sdk_factory
        self._sdk = None

    def available(self):
        """(True, '') when the official SDK builds, else
        (False, reason). Builds once and caches."""
        try:
            self._client()
            return True, ""
        except (VenueUnavailable, VenueError) as exc:
            return False, str(exc)

    def _client(self):
        if self._sdk is None:
            self._sdk = self._factory(self._key, self._funder)
        return self._sdk

    # -- read side -----------------------------------------------------

    def balances(self):
        """USDC collateral balance from the venue, in dollars."""
        client = self._client()
        try:
            from py_clob_client_v2.clob_types import (
                BalanceAllowanceParams, AssetType)
            params = BalanceAllowanceParams(
                asset_type=AssetType.COLLATERAL)
            out = client.get_balance_allowance(params)
        except ImportError:
            out = client.get_balance_allowance()
        raw = (out or {}).get("balance")
        return {"USDC": (float(raw) / 1e6) if raw is not None else 0.0}

    def book(self, token_id):
        """Fresh executable book from the public CLOB endpoint --
        the same source the paper lane reads."""
        out = call(self.transport, VENUE, "GET",
                   "%s/book?token_id=%s" % (HOST, token_id))
        asks = out.get("asks") or []
        bids = out.get("bids") or []
        best_ask = min((float(a["price"]) for a in asks), default=None)
        best_bid = max((float(b["price"]) for b in bids), default=None)
        return {"ask": best_ask, "bid": best_bid}

    # -- order side ------------------------------------------------------

    def place_limit(self, token_id, side, price, size, client_ref=None):
        """side: 'BUY'/'SELL'; price 0..1; size in shares. GTC limit
        order, signed and posted by the official SDK."""
        client = self._client()
        try:
            from py_clob_client_v2.clob_types import OrderArgs, OrderType
            from py_clob_client_v2.order_builder.constants import (
                BUY, SELL)
            args = OrderArgs(token_id=token_id, price=float(price),
                             size=float(size),
                             side=BUY if side.upper() == "BUY" else SELL)
            signed = client.create_order(args)
            out = client.post_order(signed, OrderType.GTC)
        except ImportError:
            # Injected/fake SDKs in tests expose the same two calls
            # with plain values; support that surface too.
            signed = client.create_order({
                "token_id": token_id, "price": float(price),
                "size": float(size), "side": side.upper()})
            out = client.post_order(signed, "GTC")
        if isinstance(out, dict) and out.get("success") is False:
            raise VenueError(VENUE, 200,
                             out.get("errorMsg") or out.get("error")
                             or "order rejected")
        order_id = (out.get("orderID") or out.get("order_id")
                    or out.get("id")) if isinstance(out, dict) else None
        status = (out.get("status") if isinstance(out, dict) else None) \
            or "live"
        return {"venue_order_id": order_id,
                "status": str(status).lower()}

    def cancel_order(self, order_id):
        client = self._client()
        try:
            client.cancel_order(order_id)
        except TypeError:
            from py_clob_client_v2.clob_types import OrderPayload
            client.cancel_order(OrderPayload(orderID=order_id))
        return {"venue_order_id": order_id, "status": "canceled"}

    def order_status(self, order_id):
        client = self._client()
        out = client.get_order(order_id)
        status = (out or {}).get("status") or "unknown"
        filled = (out or {}).get("size_matched")
        return {"venue_order_id": order_id,
                "status": str(status).lower(),
                "filled": float(filled) if filled is not None else 0.0}
