"""Real execution: THE choke point. This is the only module in the
app that imports a venue client, and every real order passes through
:func:`place_real_order`, which checks, in order:

1. Windows build (real mode does not exist anywhere else);
2. the real halt is not on (for opening orders -- planned exits keep
   their Emergency-Stop semantics: they manage an existing position
   and are never blocked by the paper stop; the real halt DOES stop
   them, because stop-all-real also cancels open orders);
3. the lane is enabled and its first-order typed confirmation is
   done (``realmode.check_order_allowed``);
4. keys for that venue exist in the DPAPI vault;
5. the venue key passes its permission check where the venue exposes
   one (Binance.US withdrawals, Coinbase transfers) -- a key that
   can move money off the venue is refused;
6. a FRESH quote is pulled from the venue at order time and checked
   against the plan's own bounds (never trust a caller's price --
   the stale-price rule);
7. the order is recorded in the real ledger as 'sending' BEFORE the
   venue is called, under a client order id the venue treats as
   idempotent, so a crash or a retry can never become two orders;
8. the venue's answer is recorded with its order id.

Any failure after the venue call whose outcome is not known marks
the order 'unknown' AND halts that lane until the person reviews it
-- unknown state stops the lane, per the master spec. Every error
text leaving this module is scrubbed of every secret value in the
vault first: keys and signatures never reach a log or a screen.
"""
import json
import time
import uuid

from . import keyvault, platform_layer, realmode
from .real_ledger import RealLedger
from .venue_common import VenueError, VenueUnavailable

# lane -> venues that lane may execute on
LANE_VENUES = {
    "kalshi": ("kalshi",),
    "polymarket": ("polymarket",),
    "coins": ("kraken", "binanceus", "bitstamp", "gemini", "coinbase"),
}

# public ids shown for each vault entry (never the secret)
VENUE_KEY_HELP = {
    "kalshi": "Kalshi API key id + the RSA private key (PEM) for it. "
              "Kalshi API keys cannot withdraw at all.",
    "polymarket": "The wallet private key used for Polymarket. "
                  "Trading only happens through the CLOB; keep "
                  "withdrawals to the wallet itself, outside this app.",
    "kraken": "A Kraken API key with 'Query funds' + 'Create & "
              "modify orders' only -- NOT 'Withdraw funds'.",
    "binanceus": "A Binance.US API key with spot trading only. "
                 "Withdrawals must be OFF -- the app checks and "
                 "refuses a key that has them on.",
    "bitstamp": "A Bitstamp API key with trading permissions only, "
                "no withdrawal permission.",
    "gemini": "A Gemini API key with the Trader role only (Trader "
              "keys cannot withdraw).",
    "coinbase": "A Coinbase CDP key with View + Trade only, no "
                "Transfer -- the app checks and refuses a key that "
                "can transfer.",
}


def redact(text, data_dir):
    """Scrub every stored secret (and its common encodings) out of a
    string before it can be logged or shown."""
    out = str(text)
    try:
        secrets = keyvault.secret_values(data_dir)
    except Exception:
        secrets = []
    import base64 as _b64
    for secret in secrets:
        if isinstance(secret, bytes):
            forms = (secret.decode("utf-8", "ignore"),
                     _b64.b64encode(secret).decode("ascii", "ignore"))
        else:
            forms = (str(secret),)
        for form in forms:
            if form and len(form) >= 8:
                out = out.replace(form, "***")
    return out


def _client_for(data_dir, venue, transport=None, sdk_factory=None):
    """Build the venue client from the vault. Raises with a plain
    reason when the key is missing or the venue cannot be wired."""
    got = keyvault.get(data_dir, venue)
    if got is None:
        raise realmode.RealModeError(
            "No %s key is saved on this PC yet. Add it in Settings "
            "-> Real money first." % venue)
    public, secret = got
    if venue == "kalshi":
        from .venue_kalshi import KalshiClient
        return KalshiClient(public, secret, transport=transport)
    if venue == "polymarket":
        meta = keyvault.public_meta(data_dir, venue) or {}
        funder = (meta.get("extra_public") or {}).get("funder")
        from .venue_polymarket import PolymarketClient
        return PolymarketClient(secret.decode("utf-8", "replace"),
                                funder=funder, transport=transport,
                                sdk_factory=sdk_factory)
    from . import venue_coins
    cls = {"kraken": venue_coins.KrakenClient,
           "binanceus": venue_coins.BinanceUSClient,
           "bitstamp": venue_coins.BitstampClient,
           "gemini": venue_coins.GeminiClient,
           "coinbase": venue_coins.CoinbaseClient}[venue]
    return cls(public, secret, transport=transport)


def check_key_permissions(data_dir, venue, transport=None):
    """Where the venue exposes the key's capabilities, verify it
    cannot move money off the venue. Returns (ok, message)."""
    if venue not in ("binanceus", "coinbase"):
        return True, ("This venue does not expose key permissions "
                      "through its API; the setup instructions "
                      "require a trade-only key.")
    client = _client_for(data_dir, venue, transport=transport)
    perms = client.permissions()
    if venue == "binanceus" and perms.get("can_withdraw"):
        return False, ("REFUSED: this Binance.US key has "
                       "withdrawals ENABLED. Create a trade-only "
                       "key (spot trading on, withdrawals off) and "
                       "save that instead.")
    if venue == "coinbase" and perms.get("can_transfer"):
        return False, ("REFUSED: this Coinbase key can TRANSFER "
                       "funds. Create a View + Trade key with no "
                       "transfer permission and save that instead.")
    if venue == "coinbase" and not perms.get("can_trade"):
        return False, ("This Coinbase key cannot trade. Give the "
                       "key the Trade permission (never Transfer).")
    return True, "Key permissions checked: no withdrawal capability."


def _fresh_quote(client, lane, intent):
    """Pull the venue's own current book for this order. Returns the
    executable price for the order's side, or None when the venue
    gives no book (the order's own limit price is then the bound)."""
    if lane == "kalshi":
        book = client.book(intent["symbol"])
        side = intent.get("contract_side", "yes")
        key = "%s_%s" % (side, "ask" if intent["action"] == "buy"
                         else "bid")
        return book.get(key)
    if lane == "polymarket":
        book = client.book(intent["symbol"])
        return book.get("ask" if intent["side"] == "BUY" else "bid")
    book = client.book(intent["symbol"])
    return book.get("ask" if intent["side"] == "buy" else "bid")


def _bounds_ok(lane, intent, fresh):
    """The plan's own price bounds against the fresh venue quote.
    Prices: cents for Kalshi, dollars elsewhere."""
    plan = intent.get("plan") or {}
    if fresh is None:
        return True, ""
    if lane == "kalshi":
        is_buy = intent["action"] == "buy"
        limit = intent["price"]
    else:
        is_buy = intent["side"].upper() == "BUY"
        limit = intent["price"]
    if is_buy:
        cap = plan.get("max_price", limit)
        if fresh > cap:
            return False, ("fresh venue price %s is above the "
                           "plan's max %s" % (fresh, cap))
    else:
        floor = plan.get("min_price", limit)
        if fresh < floor:
            return False, ("fresh venue price %s is below the "
                           "plan's min %s" % (fresh, floor))
    return True, ""


def _submit(client, lane, venue, intent, client_order_id):
    if lane == "kalshi":
        return client.create_order(
            intent["symbol"], intent.get("contract_side", "yes"),
            intent["action"], intent["qty"], intent["price"],
            client_order_id)
    if lane == "polymarket":
        return client.place_limit(
            intent["symbol"], intent["side"], intent["price"],
            intent["qty"], client_order_id)
    ref = None
    if venue == "kraken":
        # userref must be a 32-bit integer; derive it deterministically
        # from the client order id so a retry carries the same ref.
        import hashlib
        ref = int(hashlib.sha256(
            client_order_id.encode()).hexdigest()[:8], 16) % (2 ** 31)
    return client.place_limit(
        intent["symbol"], intent["side"], intent["qty"],
        intent["price"], client_order_id if venue != "kraken" else ref)


def place_real_order(data_dir, intent, transport=None,
                     sdk_factory=None):
    """Place ONE real order through every gate. ``intent`` keys:
    lane, venue, symbol, side/action, qty, price, dollars, pick_ref,
    plan. Returns the real-ledger order row. Raises RealModeError /
    NeedsConfirmation / VenueError with secret-free text."""
    if not platform_layer.IS_WINDOWS:
        raise realmode.RealModeError(
            "Real orders exist only in the Windows build.")
    lane = str(intent.get("lane") or "").lower()
    venue = str(intent.get("venue") or "").lower()
    kind = intent.get("kind", "open")
    if venue not in LANE_VENUES.get(lane, ()):
        raise realmode.RealModeError(
            "Venue %s is not part of the %s lane." % (venue, lane))
    state = realmode.mode_state(data_dir)
    if kind != "exit":
        realmode.check_order_allowed(data_dir, lane)
    else:
        # Planned exit: the lane must be on (its position is real),
        # but a first-order confirmation is not re-demanded for
        # managing a position the person already approved opening.
        if not state["lanes"].get(lane, {}).get("enabled"):
            raise realmode.RealModeError(
                "Real money is not on for %s." % lane)
    client = _client_for(data_dir, venue, transport=transport,
                         sdk_factory=sdk_factory)
    ok, msg = check_key_permissions(data_dir, venue,
                                    transport=transport)
    if not ok:
        raise realmode.RealModeError(redact(msg, data_dir))
    fresh = _fresh_quote(client, lane, intent)
    ok, why = _bounds_ok(lane, intent, fresh)
    if not ok:
        led = RealLedger(data_dir)
        try:
            led.event("order_refused_stale",
                      "Refused a real %s order: %s." % (lane, why),
                      lane=lane)
        finally:
            led.close()
        raise realmode.RealModeError(
            "Refused: %s. No order was sent." % why)
    client_order_id = intent.get("client_order_id") or (
        "dubhub-%s" % uuid.uuid4().hex)
    led = RealLedger(data_dir)
    try:
        existing = led.order_by_client_id(client_order_id)
        if existing:
            return existing  # idempotent retry: same order, not two
        row = {"ts": time.time(), "lane": lane, "venue": venue,
               "symbol": intent["symbol"],
               "side": intent.get("side") or intent.get("action"),
               "qty": intent["qty"], "price": intent["price"],
               "dollars": intent.get("dollars"),
               "client_order_id": client_order_id,
               "status": "sending", "pick_ref": intent.get("pick_ref"),
               "plan": intent.get("plan") or {}}
        led.record_order(row)
        try:
            result = _submit(client, lane, venue, intent,
                             client_order_id)
        except Exception as exc:
            led.update_order(client_order_id, status="unknown")
            led.event("order_unknown",
                      "A real %s order's outcome is unknown (%s); "
                      "the lane is halted until it is reviewed."
                      % (lane, type(exc).__name__), lane=lane)
            realmode.set_halt(data_dir, True,
                              "unknown order outcome on %s" % lane)
            raise realmode.RealModeError(redact(
                "The venue call for a real %s order failed in a way "
                "whose outcome is unknown (%s). The order is "
                "recorded as 'unknown', real money is halted, and "
                "nothing will be retried until it is reviewed."
                % (lane, exc), data_dir))
        led.update_order(
            client_order_id,
            venue_order_id=result.get("venue_order_id"),
            status=_map_status(result.get("status")))
        led.event("order_sent",
                  "Real %s order sent to %s: %s %s x%s @ %s (venue "
                  "id %s)." % (lane, venue, row["side"],
                               intent["symbol"], intent["qty"],
                               intent["price"],
                               result.get("venue_order_id")),
                  lane=lane)
        return led.order_by_client_id(client_order_id)
    finally:
        led.close()


def _map_status(status):
    s = str(status or "open").lower()
    if s in ("filled", "closed", "matched", "executed"):
        return "filled"
    if s in ("canceled", "cancelled", "expired"):
        return "canceled"
    if s in ("open", "resting", "live", "new", "pending"):
        return "open"
    return s


def cancel_real_order(data_dir, client_order_id, transport=None,
                      sdk_factory=None):
    led = RealLedger(data_dir)
    try:
        row = led.order_by_client_id(client_order_id)
    finally:
        led.close()
    if not row or not row.get("venue_order_id"):
        raise realmode.RealModeError(
            "No venue order id is recorded for that order.")
    client = _client_for(data_dir, row["venue"], transport=transport,
                         sdk_factory=sdk_factory)
    if row["lane"] == "coins" and row["venue"] == "binanceus":
        result = client.cancel_order(row["symbol"],
                                     row["venue_order_id"])
    elif row["lane"] == "coins":
        result = client.cancel_order(row["venue_order_id"])
    else:
        result = client.cancel_order(row["venue_order_id"])
    led = RealLedger(data_dir)
    try:
        led.update_order(client_order_id,
                         status=_map_status(result.get("status")))
        led.event("order_canceled",
                  "Real order %s canceled on %s."
                  % (row["venue_order_id"], row["venue"]),
                  lane=row["lane"])
        return led.order_by_client_id(client_order_id)
    finally:
        led.close()


def stop_all_real(data_dir, transport=None, sdk_factory=None):
    """The real-money stop: halt everything, then cancel every open
    real order the venues let us cancel. Positions themselves are
    never dumped -- same rule as the paper Emergency Stop."""
    realmode.set_halt(data_dir, True, "stop all real lanes")
    led = RealLedger(data_dir)
    try:
        open_rows = led.open_orders()
    finally:
        led.close()
    canceled, failed = [], []
    for row in open_rows:
        if not row.get("venue_order_id"):
            continue
        try:
            cancel_real_order(data_dir, row["client_order_id"],
                              transport=transport,
                              sdk_factory=sdk_factory)
            canceled.append(row["client_order_id"])
        except Exception as exc:
            failed.append({"client_order_id": row["client_order_id"],
                           "error": redact(str(exc), data_dir)})
    led = RealLedger(data_dir)
    try:
        led.event("stop_all_real",
                  "Stop-all-real: halt set; %d open order(s) "
                  "canceled, %d could not be canceled."
                  % (len(canceled), len(failed)))
    finally:
        led.close()
    return {"halted": True, "canceled": canceled, "failed": failed}


def real_balances(data_dir, transport=None, sdk_factory=None):
    """Real balances pulled from the venues themselves -- never the
    paper ledger, never the real ledger's own arithmetic."""
    out = {}
    for venue in keyvault.venues_saved(data_dir):
        try:
            client = _client_for(data_dir, venue, transport=transport,
                                 sdk_factory=sdk_factory)
            out[venue] = client.balances()
        except Exception as exc:
            out[venue] = {"error": redact(str(exc), data_dir)}
    return out


def real_cycle(data_dir, transport=None, sdk_factory=None):
    """The watcher's real pass, Windows + real mode only: refresh
    open real orders from the venues and run planned exits from the
    plans stored with each filled order. On Linux, in paper mode, or
    with no keys saved, this returns immediately and does nothing --
    it is safe for the shared watcher to call it every cycle."""
    if not platform_layer.IS_WINDOWS:
        return None
    if not realmode.any_real(data_dir):
        return None
    led = RealLedger(data_dir)
    try:
        open_rows = [r for r in led.open_orders()
                     if r.get("venue_order_id")]
        filled = [r for r in led.orders(status="filled", limit=100)]
    finally:
        led.close()
    summary = {"refreshed": 0, "exits_sent": 0}
    clients = {}

    def client(venue):
        if venue not in clients:
            clients[venue] = _client_for(
                data_dir, venue, transport=transport,
                sdk_factory=sdk_factory)
        return clients[venue]

    for row in open_rows:
        try:
            c = client(row["venue"])
            if row["lane"] == "coins" and row["venue"] == "binanceus":
                st = c.order_status(row["symbol"],
                                    row["venue_order_id"])
            else:
                st = c.order_status(row["venue_order_id"])
            led = RealLedger(data_dir)
            try:
                led.update_order(row["client_order_id"],
                                 status=_map_status(st.get("status")))
            finally:
                led.close()
            summary["refreshed"] += 1
        except Exception:
            continue  # a venue hiccup never stops the watcher
    state = realmode.mode_state(data_dir)
    if state["halted"]:
        return summary
    for row in filled:
        plan = {}
        try:
            plan = json.loads(row.get("plan_json") or "{}")
        except Exception:
            plan = {}
        exit_spec = plan.get("exit") or {}
        if not exit_spec:
            continue
        lane = row["lane"]
        if not state["lanes"].get(lane, {}).get("enabled"):
            continue
        try:
            c = client(row["venue"])
            fresh = _fresh_quote(c, lane, {
                "symbol": row["symbol"],
                "side": "SELL" if lane == "polymarket" else "sell",
                "action": "sell",
                "contract_side": plan.get("contract_side", "yes")})
        except Exception:
            continue
        due = False
        if exit_spec.get("take_profit_price") is not None and \
                fresh is not None and \
                fresh >= exit_spec["take_profit_price"]:
            due = True
        if exit_spec.get("stop_price") is not None and \
                fresh is not None and fresh <= exit_spec["stop_price"]:
            due = True
        if exit_spec.get("exit_by_ts") and \
                time.time() >= float(exit_spec["exit_by_ts"]):
            due = True
        if not due or fresh is None:
            continue
        intent = {"lane": lane, "venue": row["venue"],
                  "symbol": row["symbol"], "kind": "exit",
                  "pick_ref": row.get("pick_ref"),
                  "plan": {"min_price": fresh},
                  "client_order_id": "dubhub-exit-%s"
                                     % uuid.uuid4().hex}
        if lane == "kalshi":
            intent.update({"action": "sell",
                           "contract_side":
                               plan.get("contract_side", "yes"),
                           "qty": row["qty"], "price": int(fresh),
                           "dollars": None})
        elif lane == "polymarket":
            intent.update({"side": "SELL", "qty": row["qty"],
                           "price": float(fresh), "dollars": None})
        else:
            intent.update({"side": "sell", "qty": row["qty"],
                           "price": float(fresh), "dollars": None})
        try:
            place_real_order(data_dir, intent, transport=transport,
                             sdk_factory=sdk_factory)
            summary["exits_sent"] += 1
        except Exception:
            continue
    return summary
