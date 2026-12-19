"""A small read-only client for one public market-data feed.

Paper-research data only: this module fetches a public all-markets
snapshot, parses it into plain observations, and hands those to
the cross-platform scan (complete_set.py). There is no account,
no key, no login and no order path of any kind here -- reading
public prices is all it does.

Fee honesty: this feed's trading fee has not been verified
against a published schedule in this codebase, so every
observation it produces carries fee_known=False. By construction
that makes its markets watch-only in the cross-platform scan --
they can teach us where prices disagree, but no paper trade is
ever planned on a fee nobody verified.

Pacing discipline matches the other public clients: every fetch
goes through ONE injected getter (the shared paced JSON getter
when it can be imported, a plain urllib getter otherwise), one
request per call, never retried inline, and a caller may pass a
deadline timestamp -- a call that cannot start before its
deadline does not start at all.
"""
import json
import time
import urllib.request
from datetime import datetime, timezone

from . import https_ctx

ALL_URL = "https://www.predictit.org/api/marketdata/all/"
PLATFORM = "predictit"


def _urllib_get_json(url, timeout=15):
    """Fallback getter with the same shape as the shared one."""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Agent-Farm/1.3 (read-only public data)",
        "Accept": "application/json"})
    with https_ctx.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _default_getter():
    try:
        from .trading import http_get_json
        return http_get_json
    except Exception:
        return _urllib_get_json


def _fnum(value):
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _parse_ts(value):
    """The feed stamps snapshots like 2026-...Z; 'NA' end dates
    and anything unparseable come back None, never a guess."""
    if not value or str(value).strip().upper() == "NA":
        return None
    try:
        from .trading import parse_iso
        return parse_iso(str(value))
    except Exception:
        pass
    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_contract(raw):
    """One raw contract -> the plain shape this lane passes on.

    Field names verified against the live reply on 2026-12-18:
    a contract carries lastTradePrice, bestBuyYesCost (what a
    Yes costs to buy -- the Yes ask), bestSellYesCost (what a
    Yes sale gets -- the Yes bid) and the same pair for No,
    plus lastClosePrice. The plain names below keep the buy/sell
    direction impossible to mix up downstream.
    """
    if not isinstance(raw, dict):
        return None
    return {
        "contract_id": str(raw.get("id") or ""),
        "name": str(raw.get("name") or ""),
        "short_name": str(raw.get("shortName") or ""),
        "status": str(raw.get("status") or ""),
        "last_price": _fnum(raw.get("lastTradePrice")),
        "best_buy_yes": _fnum(raw.get("bestBuyYesCost")),
        "best_sell_yes": _fnum(raw.get("bestSellYesCost")),
        "best_buy_no": _fnum(raw.get("bestBuyNoCost")),
        "best_sell_no": _fnum(raw.get("bestSellNoCost")),
        "last_close_price": _fnum(raw.get("lastClosePrice")),
        "end_ts": _parse_ts(raw.get("dateEnd")),
    }


def parse_markets(data):
    """The all-markets reply -> plain market dicts.

    Shape: {platform, market_key, name, contracts: [...]} with
    the snapshot timestamp kept beside them. Markets with no id
    or no readable contracts are dropped, never repaired.
    """
    out = []
    for raw in (data or {}).get("markets") or []:
        if not isinstance(raw, dict) or raw.get("id") is None:
            continue
        contracts = [c for c in
                     (parse_contract(c) for c in raw.get("contracts")
                      or []) if c]
        if not contracts:
            continue
        out.append({
            "platform": PLATFORM,
            "market_key": str(raw.get("id")),
            "name": str(raw.get("name") or ""),
            "short_name": str(raw.get("shortName") or ""),
            "status": str(raw.get("status") or ""),
            "ts": _parse_ts(raw.get("timeStamp")),
            "contracts": contracts,
        })
    return out


def observation(market, contract, asset=None, threshold=None,
                settle_ts=None, source_class=None):
    """One contract -> a cross_platform_scan observation.

    Buy costs become asks and sell costs become bids (that is
    what those feed fields mean). fee_known is always False --
    see the module docstring. Asset, threshold, settlement time
    and settlement source are NOT guessed from a market's name:
    they stay None unless a caller who actually verified them
    passes them in, and an observation with unproven fields can
    never pass the equivalence gate.
    """
    return {
        "platform": PLATFORM,
        "market_key": "%s:%s" % (market.get("market_key"),
                                 contract.get("contract_id")),
        "asset": asset,
        "threshold": threshold,
        "settle_ts": settle_ts if settle_ts is not None
        else contract.get("end_ts"),
        "source_class": source_class,
        "question": market.get("name"),
        "contract_name": contract.get("name"),
        "yes_ask": contract.get("best_buy_yes"),
        "no_ask": contract.get("best_buy_no"),
        "yes_bid": contract.get("best_sell_yes"),
        "no_bid": contract.get("best_sell_no"),
        "fee_known": False,
        "ts": market.get("ts"),
    }


def observations(data, **annotate):
    """Every contract in a raw reply as a scan observation."""
    out = []
    for market in parse_markets(data):
        for contract in market["contracts"]:
            out.append(observation(market, contract, **annotate))
    return out


class PredictItClient:
    """One paced, read-only fetch of the public snapshot.

    The getter is injected so tests (and the app's own paced
    getter) share it; ``deadline_ts`` is a wall-clock timestamp
    after which no new request may start, matching how the
    other lanes bound a check.
    """

    def __init__(self, getter=None, clock=time.time):
        self.getter = getter if getter is not None \
            else _default_getter()
        self.clock = clock

    def fetch_all(self, deadline_ts=None):
        """Parsed markets from one GET, or a plain refusal.

        Raises TimeoutError before touching the network when the
        caller's deadline has already passed; whatever the getter
        itself raises propagates unchanged (no inline retry).
        """
        if deadline_ts is not None and self.clock() > deadline_ts:
            raise TimeoutError(
                "No time left in this check for the public "
                "snapshot; nothing was requested.")
        return parse_markets(self.getter(ALL_URL))

    def fetch_observations(self, deadline_ts=None, **annotate):
        """One GET -> scan-ready observations (watch-only)."""
        markets = self.fetch_all(deadline_ts=deadline_ts)
        out = []
        for market in markets:
            for contract in market["contracts"]:
                out.append(observation(market, contract, **annotate))
        return out


def fetch_all(getter=None, deadline_ts=None):
    """Module-level convenience: one GET, parsed markets."""
    return PredictItClient(getter=getter).fetch_all(
        deadline_ts=deadline_ts)
