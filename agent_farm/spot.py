"""your crypto spot and arbitrage lanes. Paper only, public data.

Built from his Crypto Trading Bot Master Specification: a scanner finds
suitable coins instead of assuming one is good, a supervisor names the
market state (cash is a valid position), limited campaigns carry their
own money, goal, drawdown, time and invalidation, the full cost stack
must clear, buy-back needs a fee-aware price after a fresh scan, part
of each win is swept to an untouched vault, and true arbitrage keeps
separate money and records. Formulas are the spec's own tested
reference (calculations.py), not re-invented here.

Invariants in this build: spot only, no account, no key, no order code
of any kind, no raw market orders (limit levels, or a marketable limit
inside the typed slippage bound), no martingale (equal lots, a cash
reserve), strategies propose and the risk check disposes, unknown or
stale data means stop, and every decision lands in the same
hash-chained audit under its own book. Live is disabled with its
reason shown; the four validation gates are visible, never asserted.
"""
import inspect
import json
import math
import statistics
import threading
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone

from . import calculations as calc
from .control import (coin_variant_id, entries_held, hold_reason,
                      paper_capital_verdict)
from .money import chosen_vault_pct, unified_money
from .fees import fee_fraction, get_preset
from .trading import STOP_TEXT, PublicDataError, fnum, http_get_json, iso

# The scanner's prices are Coinbase, so execution is charged
# Coinbase's own published starting tier (fees.py, accessed
# 2026-12-15): taker for a buy now / stop, maker for a resting
# limit. The typed fee setting never credits a cheaper tier that
# has not been verified.
EXECUTION_FEES = get_preset("coinbase-advanced-intro", "coinbase")


def execution_fees():
    return {"preset": EXECUTION_FEES["version"],
            "taker": fee_fraction(EXECUTION_FEES, "taker"),
            "maker": fee_fraction(EXECUTION_FEES, "maker")}


def _family_stand_down(farm, product, strategy):
    """The campaign family's measured word on this coin
    (family_evidence.py): the stand-down verdict when the
    newest family evidence for the coin's exact variant is
    proven negative, else None.  Read-only -- the evidence
    enters the record on the history/records pass, never
    from the opening path -- and a failure to read it is no
    evidence, never an invented stand-down."""
    try:
        from . import family_evidence
        verdict = family_evidence.family_verdict(
            farm, product, strategy)
    except Exception:
        return None
    return verdict if verdict and verdict.get("stood_down") \
        else None

SPOT_BOOK = "spot-paper"
ARB_BOOK = "arbitrage-paper"
COINBASE = "https://api.exchange.coinbase.com"
KRAKEN = "https://api.kraken.com/0/public"
BINANCEUS = "https://api.binance.us/api/v3"
BITSTAMP = "https://www.bitstamp.net/api/v2"
# Liquid USD spot pairs both public feeds carry. The scanner judges
# each one every pass; being listed here earns a coin nothing.
COINS = [("BTC", "XBTUSD"), ("ETH", "ETHUSD"), ("SOL", "SOLUSD"),
         ("XRP", "XRPUSD"), ("DOGE", "XDGUSD"), ("ADA", "ADAUSD"),
         ("AVAX", "AVAXUSD"), ("LINK", "LINKUSD"), ("LTC", "LTCUSD"),
         ("BCH", "BCHUSD")]
HOUR = 3600
MIN_CANDLES = 120         # 5 days of hourly candles, a hard gate
GRID_LOTS = 4             # at most four equal lots, plus a cash reserve
GRID_MIN_LOTS = 2         # one resting level is not a grid
MIN_LOT_MONEY = 10.0      # the engine's minimum notional for one buy
# Continuous coins. A scan every five minutes keeps it inside the
# ten-minute freshness gate above; open paper campaigns meet a real
# ticker once a minute. Faster candles rotate three coins at a time
# and each timeframe has its own due time, so a five-minute scan
# never refetches every coin at every speed.
CONTINUOUS_SCAN_SECONDS = 300
CONTINUOUS_UPDATE_SECONDS = 60
# Freshness and dedupe are stated in cycles of the lane's own
# scan cadence, not as independent numbers somebody set: a scan
# stays fresh for exactly two scan cycles (the cycle that made
# it plus one missed cycle), and an unchanged refused candidate
# rests twelve cycles -- its dedupe key already re-opens the
# moment any measured input moves, so the rest only ever
# applies to a literally identical refusal.
FRESH_SECONDS = 2 * CONTINUOUS_SCAN_SECONDS
CANDIDATE_COOLDOWN_SECONDS = 12 * CONTINUOUS_SCAN_SECONDS
SPOT_PAUSE_SECONDS = (900, 1800, 3600)   # escalating, then capped
TIMEFRAMES = {60: "1 minute", 300: "5 minutes", 900: "15 minutes",
              3600: "1 hour"}
TIMEFRAME_REFRESH = {60: 300, 300: 600, 900: 900, 3600: 1800}
TIMEFRAME_COINS_PER_SCAN = 3
TIMEFRAME_CANDLES = 200
TIMEFRAME_MOVE_CANDLES = 24   # typical move is measured over this many
# The recording minute's real deadline reaches this lane now.
# Faster-candle fetches are the part that can eat it (nine paced
# calls after the scan), so no fetch starts unless its projected
# finish still leaves judging its reserve; what was not fetched
# stays due, rotation unmoved, and the scan in hand is judged.
# A fetch hanging to the HTTP timeout can still eat the reserve
# -- the deadline is why only one such fetch can -- and then the
# saved scan is judged next minute instead of being lost.
JUDGE_RESERVE_SECONDS = 15.0
TIMEFRAME_FETCH_SECONDS = 4.0
RETRY_MIN_SECONDS = 10.0     # a saved scan judges only with this left
# Automated price gaps. Two coins a call, every place below, so the
# ten coins rotate through in five ordinary minutes and one call is
# at most eight paced public books -- never the whole ten-coin
# manual sweep inside a recording minute. No book fetch starts
# unless its projected finish still leaves the reserve for judging
# and writing what is already in hand.
ARB_COINS_PER_CYCLE = 2
ARB_BOOK_LEVELS = 25
ARB_FETCH_SECONDS = 4.0
ARB_CYCLE_RESERVE_SECONDS = 2.0
ARB_MIN_NOTIONAL = MIN_LOT_MONEY  # this engine's $10 minimum a leg
# USD books only, in every place. Binance.US is asked for its USD
# pair, never its USDT pair dressed up as dollars -- a stablecoin
# is not a dollar, and that difference would manufacture gaps. A
# coin a place does not carry in USD is that place's plain error
# for that coin; the other places still judge it. Bitstamp is
# practical public depth at a real USD book, so it is in -- but
# fees.py records no new positions from 2027-02-01, so it drops
# out by itself that day instead of earning paper evidence on a
# venue that can no longer be used. Every leg is a taker (both
# legs cross the spread now) at its own venue's published starting
# tier from fees.py; the typed fee setting never touches this lane
# and no cheaper unverified tier is credited.
ARB_BITSTAMP_UNTIL = datetime(2027, 2, 1,
                              tzinfo=timezone.utc).timestamp()


def _arb_venue(name, key, preset_id):
    preset = get_preset(preset_id, key)
    return {"name": name, "key": key,
            "taker": fee_fraction(preset, "taker"),
            "fee_preset": preset["version"]}


ARB_VENUES = (
    _arb_venue("Coinbase", "coinbase", "coinbase-advanced-intro"),
    _arb_venue("Kraken", "kraken", "kraken-pro-tier1"),
    _arb_venue("Binance.US", "binanceus", "binanceus-advanced-tier1"),
    _arb_venue("Bitstamp", "bitstamp", "bitstamp-standard-under10k"))
ARB_VENUE_BY_NAME = {v["name"]: v for v in ARB_VENUES}

# The numbers you types. Nothing is filled in for him, and the loss
# policy is a separate explicit choice with nothing pre-picked.
SPOT_FIELDS = {
    "paper_money": ("Fake spot money ($)", "example 1000"),
    "campaign_money": ("Money per campaign ($)", "example 250"),
    "goal_pct": ("Profit goal (%)", "example 3"),
    "drawdown_pct": ("Drawdown limit (%)", "example 6"),
    "days": ("Campaign days", "example 7"),
    "vault_pct": ("Win swept to vault (%)", "example 25"),
    "fee_pct": ("Fee each side (%)", "example 0.6"),
    "slippage_pct": ("Slippage allowance (%)", "example 0.1"),
    "margin_pct": ("Safety margin (%)", "example 0.2"),
    "max_spacing_pct": ("Widest grid spacing (%)", "example 6"),
    "arb_money": ("Fake arbitrage money ($)", "example 500"),
}
LOSS_POLICIES = ("HOLD_FOR_PROFIT", "CUT_LOSSES")
GATES = (
    "Gate 1 backtest: no-lookahead test on real history, reviewed by you.",
    "Gate 2 paper: your declared time and campaign count on live prices, "
    "nothing unreconciled.",
    "Gate 3 read-only and shadow: real account, trade-only key, no orders.",
    "Gate 4 tiny live: an amount you can afford to lose entirely. "
    "Arbitrage has its own Gate 4.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS spot_candles(
 product TEXT, ts REAL, low REAL, high REAL, open REAL, close REAL,
 volume REAL, PRIMARY KEY(product, ts));
CREATE TABLE IF NOT EXISTS spot_scans(
 id INTEGER PRIMARY KEY, ts REAL, product TEXT, state TEXT,
 passed INTEGER, price REAL, bid REAL, ask REAL, spread_pct REAL,
 volume_usd REAL, atr_pct REAL, spacing_pct REAL, grid_ok INTEGER,
 score REAL, reasons TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS spot_campaigns(
 id INTEGER PRIMARY KEY, book TEXT, product TEXT, strategy TEXT,
 state TEXT, loss_policy TEXT, start_money REAL, cash REAL, vault REAL,
 realized REAL, fees REAL, hwm REAL, started REAL, ends REAL,
 params TEXT, lots TEXT, last_price REAL, last_ts REAL,
 close_reason TEXT);
CREATE TABLE IF NOT EXISTS spot_fills(
 id INTEGER PRIMARY KEY, campaign_id INTEGER, ts REAL, side TEXT,
 price REAL, quantity REAL, fee REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS arb_scans(
 id INTEGER PRIMARY KEY, ts REAL, book TEXT, product TEXT,
 direction TEXT, quantity REAL, buy_vwap REAL, sell_vwap REAL,
 net REAL, executable INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS arb_trades(
 id INTEGER PRIMARY KEY, ts REAL, book TEXT, scan_id INTEGER UNIQUE,
 product TEXT, direction TEXT, buy_venue TEXT, sell_venue TEXT,
 quantity REAL, buy_vwap REAL, sell_vwap REAL, buy_fee REAL,
 sell_fee REAL, buy_cost REAL, sell_proceeds REAL, net REAL,
 net_after_fees REAL, slippage_allowance REAL, safety_margin REAL,
 vault_sweep REAL, state TEXT, grade TEXT, reason TEXT, detail TEXT,
 idempotency_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS arb_legs(
 id INTEGER PRIMARY KEY, trade_id INTEGER, ts REAL, venue TEXT,
 side TEXT, product TEXT, price REAL, quantity REAL, fee REAL,
 amount REAL, fee_preset TEXT, reason TEXT,
 UNIQUE(trade_id, side));
CREATE TABLE IF NOT EXISTS spot_candles_tf(
 product TEXT, granularity INTEGER, ts REAL, low REAL, high REAL,
 open REAL, close REAL, volume REAL,
 PRIMARY KEY(product, granularity, ts));
CREATE TABLE IF NOT EXISTS spot_orderbooks(
 id INTEGER PRIMARY KEY, ts REAL, venue TEXT, product TEXT,
 bids_json TEXT, asks_json TEXT);
CREATE INDEX IF NOT EXISTS spot_orderbooks_latest
 ON spot_orderbooks(product, venue, ts DESC);
CREATE TABLE IF NOT EXISTS spot_timeframes(
 ts REAL, product TEXT, granularity INTEGER, label TEXT,
 volatility_pct REAL, move_pct REAL, candles INTEGER,
 fees_clear INTEGER, reason TEXT,
 PRIMARY KEY(product, granularity, ts));
"""


class PacedGetter:
    """Ordinary paced public use, and a 429 stops that provider cold.

    One request start every 0.6 seconds across providers. If a provider
    answers 429 it is not retried, not slowed-and-continued: that host
    is stopped for the rest of this run and the reason is said plainly.
    """

    def __init__(self, getter=http_get_json, interval=0.6,
                 sleeper=time.sleep, clock=time.monotonic):
        self.getter, self.interval = getter, interval
        self.sleeper, self.clock = sleeper, clock
        self._next, self._lock = 0.0, threading.Lock()
        self.stopped, self.requests = set(), {}

    def __call__(self, url):
        host = urllib.parse.urlparse(url).netloc
        with self._lock:
            if host in self.stopped:
                raise PublicDataError(
                    "%s asked us to slow down (429) earlier this run, so "
                    "it stays stopped. Saved data is untouched; try "
                    "again later." % host)
            now = self.clock()
            if self._next > now:
                self.sleeper(self._next - now)
            self._next = max(now, self._next) + self.interval
            self.requests[host] = self.requests.get(host, 0) + 1
            try:
                return self.getter(url)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self.stopped.add(host)
                    raise PublicDataError(
                        "%s asked us to slow down (429), so this run "
                        "stopped asking it at once. Everything saved "
                        "stays saved." % host) from e
                raise


# ----------------------------------------------------------------------
# Market state: filtered HMM probabilities plus plain trend checks.
# Data available at that moment only; nothing smoothed, no hindsight.
# ----------------------------------------------------------------------

def _ou(closes):
    """Measured mean reversion, or None. A random walk disqualifies."""
    if len(closes) < 60:
        return None
    centre = calc.ema([math.log(c) for c in closes], 50)
    x = [math.log(c) - m for c, m in zip(closes, centre)][30:]
    a, b = x[:-1], x[1:]
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    var = sum((v - ma) ** 2 for v in a)
    if var <= 0:
        return None
    phi = sum((u - ma) * (v - mb) for u, v in zip(a, b)) / var
    intercept = mb - phi * ma
    resid = [v - (intercept + phi * u) for u, v in zip(a, b)]
    sd = statistics.pstdev(resid)
    if sd <= 0:
        return None
    try:
        p = calc.ou_from_ar1(phi, intercept, sd)
    except ValueError:
        return None
    return {"phi": phi, "half_life_hours": p.half_life,
            "z": calc.ou_zscore(x[-1], p)}


def classify(candles):
    """RANGE / UPTREND / DOWNTREND / UNCLEAR from closed candles only.

    A three-state HMM is filtered forward over hourly log returns
    (fixed, volatility-scaled emissions -- not fitted, and said so),
    then plain EMA trend, volatility and CUSUM checks must agree.
    Disagreement, low confidence or a CUSUM alarm is UNCLEAR. The
    candidate must also hold on the two candles before this one, so
    the state does not flip on one candle.
    """
    if len(candles) < MIN_CANDLES:
        return {"state": "UNCLEAR", "why": "not enough history",
                "probs": {}, "atr": None, "atr_pct": None}
    closes = [c["close"] for c in candles]
    price = closes[-1]
    atr = calc.atr([(c["high"], c["low"], c["close"]) for c in candles], 14)
    ema20, ema50 = calc.ema(closes, 20), calc.ema(closes, 50)
    returns = [calc.log_return(a, b) for a, b in zip(closes, closes[1:])]
    sd = statistics.pstdev(returns[-168:]) or 1e-9
    means = (-0.4 * sd, 0.0, 0.4 * sd)          # down, range, up
    trans = [[0.97, 0.02, 0.01], [0.015, 0.97, 0.015], [0.01, 0.02, 0.97]]
    probs, history = [1 / 3] * 3, []
    for r in returns[-168:]:
        like = [math.exp(-0.5 * ((r - m) / sd) ** 2) for m in means]
        try:
            probs = calc.hmm_forward_step(probs, trans, like)
        except ValueError:
            return {"state": "UNCLEAR", "why": "model does not fit",
                    "probs": {}, "atr": atr, "atr_pct": atr / price * 100}
        history.append(list(probs))
    # CUSUM: last day against the conditions before it, never re-fitted.
    ref, alarm = returns[-192:-24] or returns[:-24], False
    if len(ref) >= 24 and statistics.pstdev(ref) > 0:
        st = calc.CusumState(0.0, 0.0, False)
        for r in returns[-24:]:
            st = calc.cusum_step(st, r, statistics.fmean(ref),
                                 statistics.pstdev(ref), 0.5, 6.0)
        alarm = st.alarm
    slope = (ema20[-1] - ema20[-25]) / price if len(ema20) > 25 else 0.0
    gap = (ema20[-1] - ema50[-1]) / price

    def candidate(p, g, s):
        if p[2] >= 0.5 and g > 0 and s > 0:
            return "UPTREND"
        if p[0] >= 0.5 and g < 0 and s < 0:
            return "DOWNTREND"
        if p[1] == max(p) and abs(g) < 2.5 * atr / price:
            return "RANGE"
        return "UNCLEAR"

    state = candidate(probs, gap, slope)
    why = ("filtered chances down %.0f%% range %.0f%% up %.0f%%, "
           "EMA gap %+.2f%%, day slope %+.2f%%"
           % (probs[0] * 100, probs[1] * 100, probs[2] * 100,
              gap * 100, slope * 100))
    if state != "UNCLEAR" and len(history) >= 3:
        held = [candidate(p, gap, slope) for p in history[-3:]]
        if held.count(state) < 2:
            state, why = "UNCLEAR", why + "; not confirmed yet"
    if alarm and state == "RANGE":
        state, why = "UNCLEAR", why + "; CUSUM change alarm"
    return {"state": state, "why": why, "atr": atr,
            "atr_pct": atr / price * 100, "ema20": ema20[-1],
            "ema50": ema50[-1], "swing_high": max(c["high"]
                                                  for c in candles[-48:]),
            "probs": {"down": probs[0], "range": probs[1], "up": probs[2]},
            "ou": _ou(closes), "cusum_alarm": alarm,
            "candles": len(candles)}


# ----------------------------------------------------------------------
# One campaign engine for live paper and backtest replay, so the test
# exercises the real decision path, not a second copy of it.
# ----------------------------------------------------------------------

def campaign_shape(strategy, atr_pct, money=None):
    """How much of a campaign can work, in how many lots, and the
    smallest campaign this engine can honestly run.

    One place owns this, so the sizing role and the campaign it
    opens can never disagree. Only the volatility-target share of
    the capital is deployed (a wilder coin keeps more in cash);
    a grid splits that into equal lots, at most GRID_LOTS and
    never a lot under the engine's $10 minimum buy, and a trend
    pullback is one lot. So the viable minimum is derived, not a
    flat number: at least two grid levels (or the one trend lot)
    at $10 each, divided by the deployed share. Fees create no
    dollar minimum of their own here -- they are a percent, with
    no fixed fee -- and the old flat $50 was wrong both ways: too
    much for a calm coin, and at real volatility a $50 grid's
    four lots were each under $10, so it could never have bought
    anything at all. A smaller viable campaign simply runs fewer
    equal levels, never smaller-than-minimum lots.
    """
    daily_vol = max((atr_pct or 0.0) / 100 * math.sqrt(24), 1e-6)
    # Audit + you 18:43: the old 3.5% vol target deployed ~56%
    # of a tiny campaign in $10 lots and called the rest reserve.
    # A sized campaign is already risk-sized by the allocator, so
    # most of it must be able to work: 90% in calm conditions,
    # easing with volatility to a 50% floor, fee-aware levels and
    # the drawdown plan unchanged. Reserve is shown, not hidden.
    grid = strategy == "CYCLE_GRID"
    # The allocator already risk-sized a single position; a second
    # volatility reserve would park approved money. Grid shape is
    # kept only for historical/backtest records, never live paper.
    fraction = (max(0.50, min(0.90, 0.050 / daily_vol)) if grid
                else 1.0)
    least = GRID_MIN_LOTS if grid else 1
    minimum = math.ceil(least * MIN_LOT_MONEY / fraction * 100) / 100.0
    lots = None
    if money is not None:
        # Half the deployable money buys NOW (see make_campaign);
        # the rest is adds below, each still at the $10 minimum.
        lots = (min(GRID_LOTS, max(1, int(
            money * fraction / (2 * MIN_LOT_MONEY) + 1e-9) + 1))
            if grid else 1)
    return {"deploy_fraction": fraction, "viable_minimum": minimum,
            "min_lots": least, "max_lots": GRID_LOTS if grid else 1,
            "lots": lots, "min_lot_money": MIN_LOT_MONEY}


def make_campaign(product, strategy, cfg, scan, started):
    """Dynamic per-coin settings, inside the typed limits, fixed at open."""
    fee = cfg["fee_pct"] / 100
    maker = (cfg.get("maker_fee_pct")
             if cfg.get("maker_fee_pct") is not None
             else cfg["fee_pct"]) / 100
    hurdle = float(calc.cost_hurdle(fee, fee, cfg["margin_pct"] / 100,  # taker+taker: exits pay taker
                                    cfg["slippage_pct"] / 100))
    price, atr = scan["price"], scan["detail"]["atr"]
    shape = campaign_shape(strategy, scan["atr_pct"],
                           cfg["campaign_money"])
    deploy = cfg["campaign_money"] * shape["deploy_fraction"]
    c = {"product": product, "strategy": strategy, "state": "ACTIVE",
         "loss_policy": cfg["loss_policy"],
         "start_money": cfg["campaign_money"], "cash": cfg["campaign_money"],
         "vault": 0.0, "realized": 0.0, "fees": 0.0,
         "hwm": cfg["campaign_money"], "started": started,
         "ends": started + cfg["days"] * 86400, "close_reason": "",
         "last_price": price, "last_ts": started,
         "params": {"fee": fee, "fee_maker": maker,
                    "fee_preset": cfg.get("fee_preset"),
                    "hurdle": hurdle, "atr": atr,
                    "deploy": deploy, "cfg": dict(cfg), "shape": shape,
                    "state_at_open": scan["state"]},
         "lots": []}
    if strategy == "CYCLE_GRID":
        spacing = calc.grid_spacing(hurdle, scan["atr_pct"] / 100, 1.5,
                                    hurdle, cfg["max_spacing_pct"] / 100)
        c["params"]["spacing"] = spacing
        # you, 2026-12-16: an approved pick BUYS. Half the
        # deployable money is the initial position at the real ask
        # (filled in start_campaign the same cycle); the rest is
        # adds at geometric levels below, never a substitute for
        # the initial buy. A grid with no inventory waiting for a
        # dip is dead adverse selection, not a trade.
        ask = scan.get("ask") or price
        n = shape["lots"]
        money = [deploy] if n == 1 else (
            [deploy / 2] + [deploy / 2 / (n - 1)] * (n - 1))
        c["lots"] = [{"level": ask * (1 - spacing) ** i,
                      "money": money[i], "qty": 0.0,
                      "cost": 0.0, "sold_ts": None, "sold_price": None}
                     for i in range(n)]
    else:
        d = scan["detail"]
        entry_offset = cfg.get("entry_atr_offset")
        entry_offset = 0.5 if entry_offset is None \
            else float(entry_offset)   # PRIOR 0.5 ATR when unlearned
        c["params"].update(
            entry_limit=min(d["ema20"] + entry_offset * atr,
                            d["swing_high"] - entry_offset * atr),
            invalidation=d["ema50"] - atr, peak=None, trail=None,
            partial_done=False, entered=False)
        c["lots"] = [{"level": c["params"]["entry_limit"], "money": deploy,
                      "qty": 0.0, "cost": 0.0, "sold_ts": None,
                      "sold_price": None}]
    return c


def _buy(c, lot, ts, price, reason, fills, fee_rate=None):
    if fee_rate is None:
        fee_rate = (c.get("params") or {}).get("fee", 0)
    money = min(lot["money"], c["cash"])
    if money < MIN_LOT_MONEY:           # minimum notional, after sizing
        return False
    qty = float(calc.buy_quantity_from_budget(money, price, fee_rate))
    cost = float(calc.buy_cost(price, qty, fee_rate))
    lot.update(qty=qty, cost=cost)
    c["cash"] -= cost
    c["fees"] += cost - price * qty
    fills.append({"ts": ts, "side": "buy", "price": price, "quantity": qty,
                  "fee": cost - price * qty, "reason": reason})
    return True


def _sell(c, lot, ts, price, reason, fills, fraction=1.0,
          fee_rate=None):
    if fee_rate is None:
        fee_rate = (c.get("params") or {}).get("fee", 0)
    cfg = c["params"]["cfg"]
    qty = lot["qty"] * fraction
    if qty <= 0:
        return False
    proceeds = float(calc.sell_proceeds(price, qty, fee_rate))
    cost = lot["cost"] * fraction
    profit = proceeds - cost
    sweep = float(calc.profit_sweep(profit, (cfg.get("vault_pct") or 0) / 100))
    c["cash"] += proceeds - sweep
    c["vault"] += sweep                 # untouched from here on
    c["realized"] += profit
    c["fees"] += price * qty - proceeds
    lot["qty"] -= qty
    lot["cost"] -= cost
    if lot["qty"] <= 1e-12:
        lot.update(qty=0.0, cost=0.0, sold_ts=ts, sold_price=price)
    fills.append({"ts": ts, "side": "sell", "price": price,
                  "quantity": qty, "fee": price * qty - proceeds,
                  "reason": reason + ("; $%.2f to vault" % sweep
                                      if sweep else "")})
    return True


def campaign_equity(c, bid):
    held = [(l["qty"], bid, (c.get("params") or {}).get("fee", 0))
            for l in c["lots"] if l["qty"] > 0]
    return float(calc.equity(c["cash"], held)) if held else c["cash"]


def advance(c, ts, low, high, close, scan_ts=None, regime_valid=True,
            allow_buys=True, allow_kill=True, blocked=None,
            candle=False):
    """One tick. low/high are what really traded (a candle), or the
    live ask/bid. Sells of held lots go first, stops before profits,
    and a lot bought this tick is never sold this tick.

    Emergency Stop, the entries hold and an unproven variant all
    pass allow_buys=False: open lots stay watched, nothing is
    added. SELL is routine plan execution, never a kill: a grid
    target, part-profit sale, stop, regime-invalid or time exit
    sells automatically in paper. ``allow_kill``/``blocked`` are
    kept only so old callers do not break; kill permission can
    never block a planned sell. STOP/KILL is manual/emergency only. A backtest candle never uses its close to decide a fill
    earlier in that candle, and its trailing stop is the one known
    when the candle opened, not one raised by that candle's high.
    """
    fills = []
    if c["state"] == "CLOSED":
        return fills
    p, cfg = c["params"], c["params"]["cfg"]
    fee, hold = p["fee"], c["loss_policy"] == "HOLD_FOR_PROFIT"
    maker = p.get("fee_maker", fee)
    active = c["state"] == "ACTIVE" and allow_buys

    def blocked_exit(reason):
        if blocked is not None and reason not in blocked:
            blocked.append(reason)
        c["state"] = "SUSPENDED"
        c["close_reason"] = (reason + "; waiting for you, "
                             "adding paused, nothing sold")
    if c["strategy"] == "CYCLE_GRID":
        for lot in c["lots"]:
            if lot["qty"] > 0:
                target = max(
                    lot["level"] * (1 + p["spacing"]),
                    float(calc.target_price_net_fraction(
                        lot["cost"], lot["qty"], maker,
                        cfg["margin_pct"] / 100)))
                if high >= target:
                    price = target if candle else high
                    _sell(c, lot, ts, price,
                          "grid target, fees cleared; proof: %s "
                          "$%.6f reached $%.6f" % (
                              "candle high" if candle else "observed bid",
                              high, target), fills, fee_rate=maker)
        if active:
            held = sum(l["qty"] for l in c["lots"])
            # A candle's close was not known when its limit levels
            # could fill; the price before the candle was.
            reference = c["last_price"] if candle else close
            skew = calc.inventory_skew_fraction(
                held * reference, max(p["deploy"], 1e-9),
                p["spacing"] / 2)
            for lot in c["lots"]:
                if lot["qty"] > 0:
                    continue
                level = lot["level"] * (1 + skew)
                if lot["sold_ts"] is not None:
                    # Buy-back: fee-aware below the actual sale, and
                    # only after a fresh scanner pass. Money sitting
                    # there is never a reason.
                    if not scan_ts or scan_ts <= lot["sold_ts"]:
                        continue
                    level = min(level, float(calc.rebuy_ceiling(
                        lot["sold_price"], p["hurdle"])))
                if low <= level:
                    price = level if candle else low
                    _buy(c, lot, ts, price,
                         "grid limit level; proof: %s $%.6f reached "
                         "$%.6f, filled at the %s price" % (
                             "candle low" if candle else "observed ask",
                             low, level,
                             "level inside the candle" if candle
                             else "observed"), fills, fee_rate=maker)
    elif c["strategy"] == "SINGLE_POSITION":
        pass  # no adds; goal/drawdown/time/regime boundary below sells
    else:                               # TREND_PULLBACK
        lot = c["lots"][0]
        if lot["qty"] > 0:
            if candle:
                # Only the peak known before this candle may set
                # the stop this candle can hit. Its high raises
                # the trail for the next candle, never this one.
                if p.get("peak"):
                    p["trail"] = calc.trailing_stop_update(
                        p["trail"], p["peak"], p["atr"], 2.5)
            else:
                p["peak"] = max(p["peak"] or high, high)
                p["trail"] = calc.trailing_stop_update(
                    p["trail"], p["peak"], p["atr"], 2.5)
            break_even = float(calc.break_even_price(lot["cost"],
                                                     lot["qty"], fee))
            if p["trail"] is not None and low <= p["trail"] and (
                    not hold or p["trail"] >= break_even):
                price = max(p["trail"] * (1 - cfg["slippage_pct"] / 100), low)
                if not hold or price >= break_even:
                    _sell(c, lot, ts, price, "ratchet ATR trailing exit",
                          fills)
                    c["state"], c["close_reason"] = "CLOSED", "trailing exit"
            elif not p["partial_done"]:
                target = float(calc.target_price_net_fraction(
                    lot["cost"], lot["qty"], fee, 2 * p["hurdle"]))
                if high >= target:
                    _sell(c, lot, ts, target, "partial profit, half",
                          fills, fraction=0.5)
                    p["partial_done"] = True
            if candle and c["state"] != "CLOSED" and lot["qty"] > 0:
                p["peak"] = max(p["peak"] or high, high)
                p["trail"] = calc.trailing_stop_update(
                    p["trail"], p["peak"], p["atr"], 2.5)
        elif active and not p["entered"]:
            # A resting limit in a candle fills when price reaches
            # it. The candle close cannot be read first to decide
            # that the trend was still up earlier in the hour.
            if low <= p["entry_limit"] and (
                    candle or close >= p["invalidation"]):
                if _buy(c, lot, ts,
                        p["entry_limit"] if candle else low,
                        "pullback limit, trend still up; proof: %s "
                        "$%.6f reached $%.6f" % (
                            "candle low" if candle else "observed ask",
                            low, p["entry_limit"]), fills):
                    p.update(entered=True, peak=close)
    c["last_price"], c["last_ts"] = close, ts
    if c["state"] == "CLOSED":
        return fills
    value = campaign_equity(c, close)
    c["hwm"] = max(c["hwm"], value)
    boundary = calc.campaign_boundary_check(
        start_equity=c["start_money"], current_equity=value,
        high_water_mark=c["hwm"], profit_goal_fraction=cfg["goal_pct"] / 100,
        max_drawdown_fraction=cfg["drawdown_pct"] / 100,
        max_high_water_drawdown_fraction=cfg["drawdown_pct"] / 100,
        started_ms=int(c["started"] * 1000), now_ms=int(ts * 1000),
        max_duration_ms=int(cfg["days"] * 86400000),
        regime_valid=regime_valid)
    if boundary:
        held = any(l["qty"] > 0 for l in c["lots"])
        # Detection is identical under both policies; the action differs.
        if boundary == "PROFIT_GOAL" or not held or not hold:
            price = close * (1 - cfg["slippage_pct"] / 100)
            for lot in c["lots"]:
                if lot["qty"] > 0 and not (
                        hold and price < float(calc.break_even_price(
                            lot["cost"], lot["qty"], fee))):
                    _sell(c, lot, ts, price,
                          "campaign close: " + boundary, fills)
            if any(l["qty"] > 0 for l in c["lots"]):
                c["state"] = "SUSPENDED"
                c["close_reason"] = boundary + "; holding, no sale below break-even"
            else:
                c["state"], c["close_reason"] = "CLOSED", boundary
        else:
            c["state"] = "SUSPENDED"
            c["close_reason"] = (boundary + "; additions stopped, "
                                 "unrealised loss stands until price recovers")
    elif c["state"] == "SUSPENDED" and not any(l["qty"] > 0
                                               for l in c["lots"]):
        c["state"] = "CLOSED"
        c["close_reason"] = (c["close_reason"] or "suspended") + "; now flat"
    return fills


class SpotLanes:
    def __init__(self, farm, getter=None):
        self.farm = farm
        self.get = getter or PacedGetter()
        self._monotonic = time.monotonic
        with farm.lock:
            farm.db.executescript(SCHEMA)
            farm.db.commit()

    def audit(self, kind, reason, payload=None, book=SPOT_BOOK):
        return self.farm.trading.audit(kind, reason, payload, book=book)

    def is_stopped(self):
        return (self.farm.get_setting("farm_stopped") == "1"
                or self.farm.get_setting("trading_stopped") == "1")

    def _raise_if_stopped(self, work="That work"):
        if self.is_stopped():
            raise ValueError(
                STOP_TEXT + " %s waits until you resume; open "
                "campaigns are still checked." % work)

    @staticmethod
    def _campaign_permission(c):
        return {"trade": "coins-campaign:%s" % c.get("id"),
                "lane": "coins",
                "kind": "coins-" + str(c.get("strategy") or "").lower(),
                "label": "%s coin campaign" % c.get("product")}

    def kill_campaign(self, campaign_id, now=None, by_joshua=False,
                      price=None):
        """your own Kill button, and nothing else.

        The button must say so explicitly. Held lots sell at the
        current real bid less the campaign's own slippage
        allowance, fees counted; an empty campaign simply closes.
        This works under Emergency Stop, because stopping new work
        must never trap a trade you wants out of."""
        now = time.time() if now is None else now
        if not by_joshua:
            return {"ok": False,
                    "reason": "Only your Kill button can close "
                              "this campaign. Nothing was sold."}
        c = next((r for r in self.campaigns()
                  if r["id"] == int(campaign_id)), None)
        if not c:
            return {"ok": False, "reason": "That campaign is not "
                                           "in the record."}
        if c["state"] == "CLOSED":
            return {"ok": False, "reason": "That campaign is "
                                           "already closed.",
                    "campaign": c}
        fills = []
        if any(l["qty"] > 0 for l in c["lots"]):
            bid = price
            if bid is None:
                tick = self.ticker(c["product"].split("-")[0])
                bid = fnum(tick.get("bid"))
            if not bid or bid <= 0:
                return {"ok": False,
                        "reason": "No real buyer price came back, "
                                  "so nothing was sold or guessed."}
            sell = bid * (1 - c["params"]["cfg"]["slippage_pct"] / 100)
            for lot in c["lots"]:
                if lot["qty"] > 0:
                    _sell(c, lot, now, sell,
                          "closed by your button", fills)
            c["last_price"] = bid
        c["state"] = "CLOSED"
        c["close_reason"] = "Closed by your button"
        c["last_ts"] = now
        self._store(c)
        for f in fills:
            self.farm.ex(
                "INSERT INTO spot_fills(campaign_id,ts,side,price,"
                "quantity,fee,reason) VALUES(?,?,?,?,?,?,?)",
                (c["id"], f["ts"], f["side"], f["price"], f["quantity"],
                 f["fee"], f["reason"]))
        why = ("%s campaign closed by your button: $%.2f realised "
               "after $%.4f fees, $%.2f in its vault. Fake money only."
               % (c["product"], c["realized"], c["fees"], c["vault"]))
        self.audit("spot-campaign-kill", why, {"id": c["id"]})
        trading = self.farm.trading
        if hasattr(trading, "resolve_exit_approvals"):
            trading.resolve_exit_approvals(
                "coins-campaign:%s" % c["id"], why)
        return {"ok": True, "reason": why, "campaign": c,
                "fills": fills}

    def _unified(self):
        """The one allowance (money.py), or None before a test is
        started. Coins and price gaps spend this same cash."""
        with self.farm.lock:
            return unified_money(self.farm.db)

    # -- your numbers -------------------------------------------------
    def settings(self):
        out = {k: fnum(self.farm.get_setting("spot_" + k, ""))
               for k in SPOT_FIELDS}
        out["loss_policy"] = self.farm.get_setting("spot_loss_policy", "")
        out["vault_pct"] = chosen_vault_pct(self.farm, "coins")
        return out

    def save_settings(self, values):
        for key, value in values.items():
            if key not in SPOT_FIELDS:
                continue
            text = str(value).strip()
            if not text:
                self.farm.set_setting("spot_" + key, "")
                continue
            n = float(text)
            label = SPOT_FIELDS[key][0]
            if key in ("paper_money", "campaign_money", "arb_money",
                       "days", "max_spacing_pct", "drawdown_pct") and n <= 0:
                raise ValueError(label + " must be above zero.")
            if key in ("goal_pct", "fee_pct", "slippage_pct",
                       "margin_pct") and n < 0:
                raise ValueError(label + " cannot be below zero.")
            if key == "vault_pct" and not 0 <= n <= 100:
                raise ValueError("Vault percent must be from 0 to 100.")
            if key in ("fee_pct", "drawdown_pct") and n >= 100:
                raise ValueError(label + " must be under 100.")
            self.farm.set_setting("spot_" + key, text)
        self.audit("spot-settings", "you typed spot paper numbers.",
                   {k: v for k, v in self.settings().items() if v not in
                    (None, "")})
        return self.settings()

    def pick_loss_policy(self, policy):
        if policy not in LOSS_POLICIES:
            raise ValueError("Pick hold for profit or cut losses.")
        self.farm.set_setting("spot_loss_policy", policy)
        self.audit("spot-loss-policy", "Loss policy chosen: " + policy)
        return policy

    def fee_assumption(self):
        fees = execution_fees()
        return {"fee_pct_each_way": fees["taker"] * 100,
                "maker_pct": fees["maker"] * 100,
                "preset": fees["preset"], "verified": True,
                "text": "Coinbase published starting tier (%s): "
                        "%.2f%% taker for a buy now or a stop, %.2f%% "
                        "maker for a resting limit. No cheaper tier "
                        "is credited before the volume exists."
                        % (fees["preset"], fees["taker"] * 100,
                           fees["maker"] * 100)}
    def missing(self, arb=False):
        s = self.settings()
        # No typed fee here: each place charges its own published
        # taker fee (fees.py). Slippage and margin are your.
        if self._unified() is not None:
            # One allowance: no separate coin/price-gap/campaign
            # cash exists to type. Only lane numbers remain.
            keys = (["margin_pct", "slippage_pct"] if arb else
                    [k for k in SPOT_FIELDS if k not in
                     ("arb_money", "paper_money", "campaign_money", "vault_pct")])
        else:
            keys = (["arb_money", "margin_pct", "slippage_pct"] if arb
                    else [k for k in SPOT_FIELDS if k not in ("arb_money","vault_pct")])
        out = [SPOT_FIELDS[k][0] for k in keys if s[k] is None]
        if not arb and s["loss_policy"] not in LOSS_POLICIES:
            out.append("hold for profit or cut losses")
        if not arb and s["campaign_money"] and s["paper_money"] and \
                s["campaign_money"] > s["paper_money"]:
            out.append("campaign money no bigger than the spot money")
        return out

    # -- public data --------------------------------------------------------
    def _save_candles(self, product, rows):
        with self.farm.lock:
            self.farm.db.executemany(
                "INSERT OR REPLACE INTO spot_candles VALUES(?,?,?,?,?,?,?)",
                [(product, r[0], r[1], r[2], r[3], r[4], r[5])
                 for r in rows if len(r) >= 6])
            self.farm.db.commit()

    def candles(self, product, until=None):
        q = "SELECT * FROM spot_candles WHERE product=?"
        args = [product]
        if until is not None:
            q += " AND ts<=?"; args.append(until)
        return self.farm.q(q + " ORDER BY ts", args)

    def fetch_candles(self, coin, days=13, now=None):
        """Hourly closed candles, paged 300 at a time, paced."""
        self._raise_if_stopped("Coin history downloads")
        now = time.time() if now is None else now
        end = int(now // HOUR * HOUR)
        start, got = end - int(days * 86400), 0
        while start < end:
            self._raise_if_stopped("Coin history downloads")
            chunk_end = min(end, start + 300 * HOUR)
            url = ("%s/products/%s-USD/candles?granularity=3600&start=%s"
                   "&end=%s" % (COINBASE, coin, iso(start), iso(chunk_end)))
            rows = self.get(url)
            rows = [r for r in rows if r[0] + HOUR <= now]
            self._save_candles(coin + "-USD", rows)
            got += len(rows)
            start = chunk_end
        return got

    def _hourly_candles_fresh(self, product, now):
        """Already holding the newest closed hourly candle, with
        nearly the whole twelve days a scan would ask for?

        Closed hourly candles only change once an hour, so five
        of every six scans were re-downloading twelve days for
        ten coins to get bytes already saved -- ten paced requests
        and ten commits for nothing, inside a one-minute check.
        Anything short of that (no candle ending at the current
        hour, or real holes in the twelve days) is stale and the
        scan fetches exactly as it always did."""
        current = int(now // HOUR * HOUR)
        row = self.farm.one(
            "SELECT MAX(ts) ts, COUNT(*) c FROM spot_candles "
            "WHERE product=? AND ts>=?",
            (product, current - 12 * 86400))
        return bool(row and row["ts"] is not None
                    and row["ts"] >= current - HOUR and row["c"] >= 270)

    def ticker(self, coin):
        return self.get("%s/products/%s-USD/ticker" % (COINBASE, coin))

    # -- scanner -------------------------------------------------------------
    def _judge(self, coin, tick, candles, cfg, now):
        d = classify(candles)
        bid, ask = fnum(tick.get("bid")), fnum(tick.get("ask"))
        price = fnum(tick.get("price")) or bid
        reasons = []
        if not bid or not ask or ask < bid:
            reasons.append("bad or missing book")
            bid = ask = price or 0
        spread = calc.spread_bps(bid, ask) / 100 if bid else 99
        volume_usd = (fnum(tick.get("volume")) or 0) * (price or 0)
        if len(candles) < MIN_CANDLES:
            reasons.append("not enough history")
        if candles and now - (candles[-1]["ts"] + HOUR) > 2 * HOUR:
            reasons.append("stale candles")
        # The scan gates are learned values owned by the edge
        # analyst (edge.py); the literals they replace are priors.
        from . import edge as _edge
        gates = _edge.params_for(self.farm, "coins", "spot",
                                 create=False)
        if volume_usd < gates["scan_min_volume"]:
            reasons.append("thin 24h volume")
        if spread > gates["scan_max_spread_pct"]:
            reasons.append("wide spread")
        atr_pct = d["atr_pct"] or 0
        if not gates["scan_atr_lo_pct"] <= atr_pct \
                <= gates["scan_atr_hi_pct"]:
            reasons.append("volatility outside band")
        spacing, grid_ok = None, False
        if cfg.get("fee_pct") is None or cfg.get("max_spacing_pct") is None \
                or cfg.get("margin_pct") is None \
                or cfg.get("slippage_pct") is None:
            reasons.append("type your numbers to judge costs")
        else:
            fee = execution_fees()["taker"]
            hurdle = float(calc.cost_hurdle(
                fee, fee, cfg["margin_pct"] / 100,
                cfg["slippage_pct"] / 100))
            if not calc.cycle_is_feasible(
                    atr_pct / 100 * math.sqrt(24), fee, fee,
                    cfg["margin_pct"] / 100, cfg["slippage_pct"] / 100,
                    spread / 100):
                reasons.append("typical move does not clear fees, spread, "
                               "slippage and margin")
            try:
                spacing = calc.grid_spacing(
                    hurdle, atr_pct / 100, 1.5, hurdle,
                    cfg["max_spacing_pct"] / 100) * 100
            except ValueError:
                reasons.append("cost hurdle wider than your widest spacing")
            ou = d.get("ou")
            grid_ok = bool(ou and ou["half_life_hours"] <= 72)
            if d["state"] == "RANGE" and not grid_ok:
                reasons.append("range, but mean reversion not measured")
        if d["state"] in ("DOWNTREND", "UNCLEAR"):
            reasons.append(d["state"].lower() + ": cash")
        score = calc.weighted_score(
            {"volume": min(1.0, volume_usd / 50_000_000),
             "spread": max(0.0, 1 - spread / 0.5),
             "movement": min(1.0, atr_pct / 0.6)},
            {"volume": 1, "spread": 1, "movement": 1})
        return {"ts": now, "product": coin + "-USD", "state": d["state"],
                "passed": 0 if reasons else 1, "price": price, "bid": bid,
                "ask": ask, "spread_pct": spread, "volume_usd": volume_usd,
                "atr_pct": atr_pct, "spacing_pct": spacing,
                "grid_ok": 1 if grid_ok else 0, "score": score,
                "reasons": "; ".join(reasons) or "passes", "detail": d}

    def scan(self, now=None, progress=None):
        now = time.time() if now is None else now
        if self.is_stopped():
            why = (STOP_TEXT + " The coin scan did not run and no "
                   "requests were made.")
            return {"rows": [], "errors": [why], "ts": now,
                    "stopped": True, "reason": why}
        cfg, rows, errors = self.settings(), [], []
        for i, (coin, _pair) in enumerate(COINS):
            self._raise_if_stopped("The coin scan")
            if progress:
                progress("Scanning %s (%d of %d), public prices, paced."
                         % (coin, i + 1, len(COINS)), i, len(COINS))
            try:
                if not self._hourly_candles_fresh(coin + "-USD", now):
                    self.fetch_candles(coin, days=12, now=now)
                row = self._judge(coin, self.ticker(coin),
                                  self.candles(coin + "-USD")[-336:],
                                  cfg, now)
            except PublicDataError:
                raise
            except urllib.error.HTTPError as e:
                if e.code == 429:       # never swallowed coin by coin
                    raise PublicDataError(
                        "The coin prices asked us to slow down (429), "
                        "so asking stopped at once. Everything saved "
                        "stays saved.", rate_limited=True) from e
                errors.append("%s: %s" % (coin, e))
                continue
            except Exception as e:      # unknown means stop, for that coin
                errors.append("%s: %s" % (coin, e))
                continue
            self.farm.ex(
                "INSERT INTO spot_scans(ts,product,state,passed,price,bid,"
                "ask,spread_pct,volume_usd,atr_pct,spacing_pct,grid_ok,"
                "score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["ts"], row["product"], row["state"], row["passed"],
                 row["price"], row["bid"], row["ask"], row["spread_pct"],
                 row["volume_usd"], row["atr_pct"], row["spacing_pct"],
                 row["grid_ok"], row["score"], row["reasons"],
                 json.dumps(row["detail"], default=str)))
            rows.append(row)
        rows.sort(key=lambda r: (not r["passed"], -r["score"]))
        passed = [r["product"] for r in rows if r["passed"]]
        self.audit("spot-scan",
                   "Scanned %d coins: %s." % (len(rows),
                   ", ".join(passed) + " pass" if passed
                   else "nothing qualifies, stay in cash"),
                   {"errors": errors})
        return {"rows": rows, "errors": errors, "ts": now}

    def latest_scans(self):
        last = self.farm.one("SELECT MAX(ts) ts FROM spot_scans")
        if not last or last["ts"] is None:
            return []
        rows = self.farm.q("SELECT * FROM spot_scans WHERE ts=? "
                           "ORDER BY passed DESC, score DESC", (last["ts"],))
        for r in rows:
            r["detail"] = json.loads(r["detail"] or "{}")
        return rows

    # -- campaigns -----------------------------------------------------------
    def campaigns(self):
        rows = self.farm.q("SELECT * FROM spot_campaigns WHERE book=? "
                           "ORDER BY id DESC", (SPOT_BOOK,))
        for r in rows:
            r["params"], r["lots"] = json.loads(r["params"]), json.loads(r["lots"])
            (r["params"].get("cfg") or {})["vault_pct"] = chosen_vault_pct(self.farm, "coins")
        return rows

    def _store(self, c):
        vals = (SPOT_BOOK, c["product"], c["strategy"], c["state"],
                c["loss_policy"], c["start_money"], c["cash"], c["vault"],
                c["realized"], c["fees"], c["hwm"], c["started"], c["ends"],
                json.dumps(c["params"]), json.dumps(c["lots"]),
                c["last_price"], c["last_ts"], c["close_reason"])
        if c.get("id"):
            self.farm.ex(
                "UPDATE spot_campaigns SET book=?,product=?,strategy=?,"
                "state=?,loss_policy=?,start_money=?,cash=?,vault=?,"
                "realized=?,fees=?,hwm=?,started=?,ends=?,params=?,lots=?,"
                "last_price=?,last_ts=?,close_reason=? WHERE id=?",
                vals + (c["id"],))
            return c["id"]
        c["id"] = self.farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "loss_policy,start_money,cash,vault,realized,fees,hwm,started,"
            "ends,params,lots,last_price,last_ts,close_reason) "
            "VALUES(%s)" % ",".join("?" * 18), vals)
        return c["id"]

    def balance(self):
        cfg, rows = self.settings(), self.campaigns()
        open_rows = [r for r in rows if r["state"] != "CLOSED"]
        closed = [r for r in rows if r["state"] == "CLOSED"]
        vault = sum(r["vault"] for r in rows)
        m = self._unified()
        if m is not None:
            # The same cash every lane spends; an open Kalshi pick
            # or price-gap pair already ties its share up here.
            available = round(max(0.0, m["cash"]), 6)
        else:
            available = None if cfg["paper_money"] is None else round(
                cfg["paper_money"]
                - sum(r["start_money"] for r in open_rows)
                + sum(r["cash"] - r["start_money"] for r in closed), 6)
        return {"available": available, "vault": round(vault, 6),
                "open": len(open_rows),
                "realized": round(sum(r["realized"] for r in rows), 6),
                "fees": round(sum(r["fees"] for r in rows), 6)}

    def start_campaign(self, product, now=None, money=None,
                       plan_numbers=None, strategy_variant_id=None,
                       expected_strategy=None):
        """Strategy proposes; this risk check disposes, in words."""
        now = time.time() if now is None else now
        def refuse(why):
            self.audit("spot-refused", why, {"product": product})
            return {"ok": False, "reason": why}
        if self.is_stopped():
            return refuse("New trades are stopped. " + STOP_TEXT)
        if entries_held(self.farm):
            return refuse(hold_reason(self.farm))
        missing = self.missing()
        if missing:
            return refuse("Still needed: " + ", ".join(missing) + ".")
        scan = next((r for r in self.latest_scans()
                     if r["product"] == product), None)
        if not scan:
            return refuse("No scan for %s yet. Press Scan Coins." % product)
        if now - scan["ts"] > FRESH_SECONDS:
            return refuse("That scan is stale. Press Scan Coins again; "
                          "unknown means stop.")
        if not scan["passed"]:
            return refuse("Risk refuses %s: %s." % (product, scan["reasons"]))
        if any(r["product"] == product and r["state"] != "CLOSED"
               for r in self.campaigns()):
            return refuse("%s already has an open campaign." % product)
        fees = execution_fees()
        cfg = dict(self.settings(), fee_pct=fees["taker"] * 100,
                   maker_fee_pct=fees["maker"] * 100,
                   fee_preset=fees["preset"])
        if money is not None:   # Sizing role dollars, not a fixed pot
            cfg = dict(cfg, campaign_money=float(money))
        elif not cfg.get("campaign_money"):
            # One allowance, no typed campaign pot: a direct start
            # is bounded by the shown per-trade cap and free cash.
            limits = self.farm.trading.picks.effective_limits()
            # Direct start still this coin only: account worth moved
            # by its scanner score, volatility and spread; free cash
            # is checked immediately below.
            score = max(0.0, min(1.0, float(scan.get("score") or 0.0)))
            atr = max(0.0, float(scan.get("atr_pct") or 0.0))
            cfg = dict(cfg, campaign_money=round(
                float(limits.get("account_worth") or limits.get("allowance") or 0.0)
                * score ** 3 / (1.0 + atr / 4.0), 2))
        typed = dict(cfg)       # your limits, before any plan
        supplied = {k: float(v) for k, v in (plan_numbers or {}).items()
                    if v is not None and k in ("goal_pct",
                                               "drawdown_pct", "days")}
        cfg.update(supplied)
        available = self.balance()["available"] or 0
        if money is not None:
            # This pick's pending reservation becomes the campaign;
            # counting both would double-spend the same dollars.
            try:
                row = self.farm.one("SELECT dollars FROM dynamic_picks WHERE lane='coins' AND symbol=? AND state='pending' AND external_id IS NULL ORDER BY id DESC LIMIT 1", (product,))
                available += float((row or {}).get("dollars") or 0)
            except Exception:
                pass
        if available + 1e-9 < cfg["campaign_money"]:
            return refuse("Not enough fake spot money free; the vault is "
                          "never spent.")
        if scan["state"] != "UPTREND":
            return refuse(
                "Refused: %s is %s, and the only scanner signal "
                "that state had was the proven-negative dip grid "
                "(lost 57.3%% hourly and 91.2%% daily even at zero "
                "costs). No grid, no relabel, no parked money; "
                "daily breakout/SMA lanes judge their own signals."
                % (product, scan["state"]))
        strategy = "TREND_PULLBACK"
        if expected_strategy and expected_strategy != strategy:
            return refuse("Refused: the judged variant is %s "
                          "but this hourly scan would run %s; the "
                          "tested thing is not the trading thing, so "
                          "no paper capital goes in."
                          % (expected_strategy, strategy))
        variant = strategy_variant_id or coin_variant_id(
            product, strategy)
        qualified, proof_why, _proof = paper_capital_verdict(
            self.farm, variant, "coins")
        if not qualified:
            # A proven-negative verdict on this campaign
            # family names its evidence: where the family's
            # own record stands the variant down, the refusal
            # of record is the evidence's plain words (the
            # measured expectancy and trade count), not the
            # gate's shorthand.
            if _proof.get("evidence_class") == "proven_negative":
                fam = _family_stand_down(self.farm, product,
                                         strategy)
                if fam:
                    return refuse(fam["plain"])
            return refuse(proof_why)
        shape = campaign_shape(strategy, scan["atr_pct"])
        if cfg["campaign_money"] < shape["viable_minimum"]:
            return refuse(
                "$%.2f cannot run this %s campaign: only %.0f%% of it "
                "can be deployed at this volatility, and %d lot%s at "
                "the $%.0f minimum buy need $%.2f. Nothing was opened "
                "that could never have bought."
                % (cfg["campaign_money"], product,
                   shape["deploy_fraction"] * 100, shape["min_lots"],
                   "" if shape["min_lots"] == 1 else "s",
                   shape["min_lot_money"], shape["viable_minimum"]))
        # Fresh recheck on this cycle's real Coinbase book, then
        # BUY NOW. Approved never means parked below market with
        # $0 in (you, 2026-12-16): if the fresh book fails, the
        # pick is refused and the money stays free.
        ask, bid = scan.get("ask"), scan.get("bid")
        if not ask or not bid or ask < bid:
            return refuse("No real Coinbase ask/bid for %s on the "
                          "fresh scan, so nothing was bought."
                          % product)
        spread = scan.get("spread_pct") or 0.0
        costs = float(calc.cost_hurdle(
            fees["taker"], fees["maker"], cfg["margin_pct"] / 100,
            cfg["slippage_pct"] / 100)) * 100 + spread
        # One clock for every NEW campaign, whoever called. A
        # complete picks plan already matched its signal's
        # timeframe and stands as judged. A direct caller (the
        # Coins page button) has only this hourly scan, so it gets
        # the picks horizon for an hourly signal -- 16 hours, goal
        # and stop from the measured move, typed numbers only ever
        # shortening or lowering them -- never the typed days as a
        # long hold, and never a dip grid (refused above). The
        # import is local: picks reads this module lazily too, so
        # neither loads the other first. Campaigns already open
        # and the backtest keep the plan they were opened under;
        # nothing here touches them. The trail needs no second
        # clock on this path: it is already 2.5 of this scan's own
        # hourly ATR, inside the goal/drawdown/time boundary.
        from .picks import COIN_SETUP_MOVE_SHARE, coin_horizon_plan
        from . import edge as _edge
        learned = _edge.params_for(self.farm, "coins", "spot",
                                   create=False)
        horizon = None
        if len(supplied) < 3 or cfg["days"] <= 0:
            horizon = coin_horizon_plan(
                HOUR, scan.get("atr_pct"), costs / 100.0,
                atr_seconds=HOUR,
                max_seconds=typed["days"] * 86400,
                setup_share=learned["setup_move_share"],
                stop_atr=learned["stop_atr"])
            if not horizon:
                return refuse(
                    "Refused: %s has no measured hourly move, so no "
                    "time limit, goal or stop is invented for it. "
                    "No position, money free." % product)
            cfg.update(
                goal_pct=min(round(horizon["goal_pct"], 2),
                             typed["goal_pct"]),
                drawdown_pct=min(round(horizon["drawdown_pct"], 2),
                                 typed["drawdown_pct"]),
                days=horizon["days"])
        # The fresh recheck measures the setup move over THIS
        # campaign's own limit, the same 75%-of-ATR share picks
        # gated on -- never a full day's ATR borrowed to make a
        # four- or sixteen-hour hold look like it clears fees.
        limit = cfg["days"] * 86400
        move = (horizon["setup_move_pct"] if horizon else
                learned["setup_move_share"] * (scan.get("atr_pct") or 0.0)
                * math.sqrt(limit / HOUR))
        # The regime consumer (coin_regime.py): the spot-history
        # regime packets, read at last by the lane they were
        # measured for. Where this coin's regime fit never beat
        # its own base rate out-of-sample and the matching
        # cell's measured forward return is negative, that
        # measured headwind joins the costs the move must clear
        # -- the counter direction only; a proven or neutral
        # cell changes nothing here, and no reading at all
        # (too few candles, no packets) judges exactly as
        # before. The reading rides the campaign's record.
        regime = None
        try:
            from . import coin_regime as _coin_regime
            regime = _coin_regime.campaign_regime_check(
                self.farm, product, self.candles(product),
                limit / 3600.0, costs)
        except Exception:
            regime = None
        extra_demand = (regime or {}).get("extra_demand_pct") or 0.0
        # The campaign family's own measured record, consulted
        # here at the fresh recheck (family_evidence.py): while
        # the newest family evidence for this coin's variant is
        # proven negative -- the Test A engine record today --
        # the family stands down and the refusal names the
        # evidence.  It lifts only when a newer record in the
        # same series turns positive; no setting, toggle or
        # timer is read here, and the lane's scans, regime
        # readings and records keep running either way.
        fam = _family_stand_down(self.farm, product, strategy)
        if fam:
            return refuse(fam["plain"])
        if spread > learned["scan_max_spread_pct"] \
                or move - costs - extra_demand <= 0:
            return refuse(
                "Fresh recheck refused %s: %.3f%% setup move over "
                "its own %.1f-hour limit against %.3f%% verified "
                "Coinbase fees (%.2f%% taker, %.2f%% maker), %.3f%% "
                "spread, slippage and margin plus the safety bar. "
                "No longer hold is borrowed. No position, money "
                "free."
                % (product, move, limit / 3600.0, costs,
                   fees["taker"] * 100, fees["maker"] * 100, spread)
                + ((" " + regime["plain"] + " The regime record "
                    "adds %.3f%% of measured headwind to what the "
                    "move had to clear." % extra_demand)
                   if regime and extra_demand > 0 else ""))
        cfg["entry_atr_offset"] = learned["entry_atr_offset"]
        c = make_campaign(product, strategy, cfg, scan, now)
        c["params"]["strategy_variant_id"] = variant
        if regime:
            c["params"]["regime_evidence"] = regime
        if horizon:
            c["params"]["horizon_plan"] = horizon
        if strategy != "CYCLE_GRID" and ask > c["params"]["entry_limit"]:
            return refuse(
                "%s trend is real but the ask $%.4f is above its "
                "pullback entry $%.4f, so it is not approved now "
                "and no $0 position was parked waiting. It is "
                "judged again on fresh scans."
                % (product, ask, c["params"]["entry_limit"]))
        fills = []
        price = ask * (1 + cfg["slippage_pct"] / 100)
        if not _buy(c, c["lots"][0], now, price,
                    "initial position bought now at the real Coinbase "
                    "ask $%.6f plus %.2f%% slippage, %.2f%% taker fee "
                    "(%s)" % (ask, cfg["slippage_pct"],
                              fees["taker"] * 100, fees["preset"]),
                    fills):
            return refuse("The initial %s buy could not fund the "
                          "minimum lot, so nothing opened." % product)
        if strategy != "CYCLE_GRID":
            c["params"].update(entered=True, peak=bid)
        c["last_price"] = bid
        self._store(c)
        for f in fills:
            self.farm.ex("INSERT INTO spot_fills(campaign_id,ts,side,"
                         "price,quantity,fee,reason) VALUES(?,?,?,?,?,?,?)",
                         (c["id"], f["ts"], f["side"], f["price"],
                          f["quantity"], f["fee"], f["reason"]))
        bought = fills[0]["price"] * fills[0]["quantity"] \
            + fills[0]["fee"]
        why = ("%s campaign on %s: $%.2f of its own money, BOUGHT "
               "$%.2f now at $%.6f (fee $%.2f), %.2f%% goal, %.2f%% "
               "drawdown, %g days, %s. %s"
               % (strategy, product, cfg["campaign_money"], bought,
                  fills[0]["price"], fills[0]["fee"], cfg["goal_pct"],
                  cfg["drawdown_pct"], cfg["days"], cfg["loss_policy"],
                  "Pullback entry was met; one position, no "
                  "averaging down; planned sells are automatic."))
        self.audit("spot-campaign-open", why,
                   {"id": c["id"], "bought": round(bought, 2),
                    "fill": fills[0]})
        return {"ok": True, "reason": why, "campaign": c,
                "bought": bought, "fill": fills[0]}

    def convert_grid_positions(self, now=None):
        """Cancel unfilled grid lots on real filled positions.

        Fills, quantity, cost and fees are untouched. Cash and
        starting money drop by the same released amount, so final
        P&L arithmetic is unchanged and no money is counted twice.
        The held coins become one position under the original
        goal/drawdown/time/regime percentages; no adds ever.
        """
        now = time.time() if now is None else now
        if entries_held(self.farm):
            return []  # hold leaves open trades untouched
        out = []
        for c in self.campaigns():
            if c["strategy"] != "CYCLE_GRID" or c["state"] == "CLOSED":
                continue
            held = [l for l in c["lots"] if l.get("qty")]
            if not held:
                continue  # $0 reservations are released by picks
            released = max(0.0, c["cash"])
            qty = sum(l["qty"] for l in held)
            cost = sum(l.get("cost") or 0.0 for l in held)
            cancelled = [dict(l) for l in c["lots"] if not l.get("qty")]
            c["params"]["converted_from"] = {
                "strategy": "CYCLE_GRID", "ts": now,
                "cancelled_lots": cancelled,
                "released_cash": round(released, 6),
                "original_start_money": c["start_money"],
                "why": "proven-negative dip grid; real fill kept, "
                       "unfilled lots and reserve released"}
            c["strategy"] = "SINGLE_POSITION"
            c["lots"] = [{"level": cost / qty if qty else 0.0,
                          "money": cost, "qty": qty, "cost": cost,
                          "sold_ts": None, "sold_price": None}]
            c["cash"] -= released; c["start_money"] -= released
            c["hwm"] = max(c["start_money"], (c.get("hwm") or 0) - released)
            c["params"]["deploy"] = cost
            if isinstance(c["params"].get("shape"), dict):
                c["params"]["shape"].update(deploy_fraction=1.0, lots=1,
                                            min_lots=1, max_lots=1)
            self._store(c)
            why = ("Converted %s to one held position: $%.2f really "
                   "bought (fees inside) kept exactly, %d unfilled "
                   "grid lot(s) cancelled, $%.2f unspent reservation "
                   "released. No adds; original goal/drawdown/time/"
                   "regime planned sell stays automatic."
                   % (c["product"], cost, len(cancelled), released))
            self.audit("spot-grid-converted", why, {"id": c["id"]})
            try:
                rows = self.farm.q(
                    "SELECT * FROM dynamic_picks WHERE lane='coins' "
                    "AND external_id=? AND state IN ('pending','open')",
                    (c["id"],))
            except Exception:
                rows = []
            for r in rows:
                try: n = json.loads(r.get("numbers") or "{}")
                except Exception: n = {}
                n.update(deploy_fraction=1.0, min_lots=1, max_lots=1,
                         converted_from="CYCLE_GRID",
                         released_cash=round(released, 6))
                self.farm.ex(
                    "UPDATE dynamic_picks SET dollars=?,numbers=?,reason=? "
                    "WHERE id=?", (round(c["start_money"], 6),
                                   json.dumps(n, default=str), why, r["id"]))
            out.append({"campaign": c["id"], "product": c["product"],
                        "bought": round(cost, 6),
                        "released": round(released, 6), "reason": why})
        return out

    def _save_spot_book(self, now, venue, product, book):
        self.farm.ex(
            "INSERT INTO spot_orderbooks(ts,venue,product,bids_json,"
            "asks_json) VALUES(?,?,?,?,?)",
            (now, venue, product, json.dumps(book["bids"]),
             json.dumps(book["asks"])))

    def update_campaign_plan(self, campaign_id, goal_pct=None,
                             drawdown_pct=None, days=None, now=None):
        """Whitelisted active-campaign plan edit the engine reads."""
        now = time.time() if now is None else now
        c = next((r for r in self.campaigns() if r["id"] == int(campaign_id)), None)
        if not c or str(c.get("state") or "").upper() == "CLOSED":
            return {"ok": False, "text": "That coin trade is not open, so nothing changed."}
        cfg = dict((c.get("params") or {}).get("cfg") or {})
        changed = {}
        for k, v, lo, hi in (("goal_pct", goal_pct, 0.2, 100),
                             ("drawdown_pct", drawdown_pct, 0.2, 90)):
            if v is not None:
                v = float(v)
                if not lo <= v <= hi:
                    return {"ok": False, "text": "That coin plan number is outside the safe range; nothing changed."}
                cfg[k] = changed[k] = v
        if days is not None:
            days = float(days)
            if not 0.25 <= days <= 365:
                return {"ok": False, "text": "That time limit is outside the safe range; nothing changed."}
            c["ends"] = now + days * 86400; changed["days"] = days
            cfg["days"] = days
        if not changed:
            return {"ok": False, "text": "No plan change was chosen."}
        c["params"]["cfg"] = cfg; c["params"]["changed_by_you"] = True
        self._store(c)
        self.audit("spot-plan-changed",
                   "%s coin plan changed by you: %s. Planned sells stay automatic."
                   % (c.get("product"), changed), {"id": c["id"], "changed": changed})
        return {"ok": True, "cfg": cfg, "changed": changed,
                "text": "Coin plan changed. The next check reads these numbers; planned sells stay automatic."}

    def update_paper(self, now=None):
        now = time.time() if now is None else now
        self.convert_grid_positions(now)
        scans = {r["product"]: r for r in self.latest_scans()}
        notes = []
        for c in self.campaigns():
            if c["state"] == "CLOSED":
                continue
            coin = c["product"].split("-")[0]
            tick = self.ticker(coin)
            bid, ask = fnum(tick.get("bid")), fnum(tick.get("ask"))
            if not bid or not ask or ask < bid:
                notes.append("%s: bad book, stopped, nothing guessed"
                             % c["product"])
                continue
            if any(float(l.get("qty") or 0) > 0 for l in c["lots"]):
                # Held money gets the real Coinbase depth on the
                # check it already makes.  A failed book is said
                # plainly and valuation stays unknown; the planned
                # sell monitor is not silently disabled.
                try:
                    book = self._arb_parse_book(
                        "Coinbase", self.get(
                            "%s/products/%s/book?level=2"
                            % (COINBASE, c["product"])))
                    self._save_spot_book(now, "Coinbase",
                                         c["product"], book)
                except Exception as e:
                    notes.append("%s: orderbook not saved (%s); "
                                 "sell-now value stays unknown"
                                 % (c["product"], e))
            scan = scans.get(c["product"])
            fresh = scan and now - scan["ts"] <= FRESH_SECONDS
            regime_valid = True
            if fresh:
                regime_valid = scan["state"] == c["params"]["state_at_open"]
            # Open campaigns are watched under Emergency Stop too,
            # with adding off. Their planned sells still execute;
            # emergency/manual kill permission is a different thing.
            trading = self.farm.trading
            # A campaign that saved no variant was opened before
            # the horizon change, so it keeps the old name too.
            variant = (c.get("params") or {}).get(
                "strategy_variant_id") or coin_variant_id(
                    c["product"], c["strategy"], version="v1")
            proven = paper_capital_verdict(
                self.farm, variant, "coins")[0]
            fills = advance(
                c, now, ask, bid, bid,
                scan_ts=scan["ts"] if fresh and scan["passed"] else None,
                regime_valid=regime_valid,
                # One truth: stop, hold, bench/proven-negative means
                # no lot-add, buy-back or pullback entry. Watching,
                # planned sells and records continue.
                allow_buys=(not self.is_stopped()
                            and not entries_held(self.farm) and proven),
                )
            self._store(c)
            qty = sum(float(l.get("qty") or 0) for l in c["lots"])
            cost = sum(float(l.get("qty") or 0) *
                       float(l.get("price") or 0) for l in c["lots"])
            self.farm.ex(
                "UPDATE dynamic_picks SET filled=?,remaining=?,"
                "avg_price=?,fill_ts=COALESCE(fill_ts,?) "
                "WHERE lane='coins' AND external_id=? AND "
                "(external_kind IS NULL OR external_kind='' OR "
                "external_kind='spot_campaign')",
                (qty, qty, cost / qty if qty else None,
                 c.get("started") or now, c["id"]))
            if c["state"] == "CLOSED" and hasattr(
                    trading, "resolve_exit_approvals"):
                trading.resolve_exit_approvals(
                    "coins-campaign:%s" % c["id"], c["close_reason"])
            for f in fills:
                self.farm.ex("INSERT INTO spot_fills(campaign_id,ts,side,"
                             "price,quantity,fee,reason) VALUES(?,?,?,?,?,?,?)",
                             (c["id"], f["ts"], f["side"], f["price"],
                              f["quantity"], f["fee"], f["reason"]))
                self.audit("spot-fill", "%s %s %.8f at $%.4f: %s"
                           % (c["product"], f["side"], f["quantity"],
                              f["price"], f["reason"]), {"id": c["id"]})
                from .alerts import record_engine_alert
                record_engine_alert(
                    self.farm, "fill",
                    "spot:%s:%s:%s" % (c["id"], f["ts"], f["side"]),
                    "%s %s at $%.4f: %s" % (c["product"], f["side"],
                                             f["price"], f["reason"]),
                    {"campaign": c["id"], "fee": f["fee"]}, now)
            notes.append("%s $%.4f, %s, %d fill(s)%s"
                         % (c["product"], bid, c["state"], len(fills),
                            "; " + c["close_reason"] if c["close_reason"]
                            else ""))
        return notes or ["No open spot campaigns. Cash is a valid position."]

    # -- continuous coins -----------------------------------------------------
    # Off and blank in the shipped app: spot_continuous must be turned
    # on and every typed number plus the loss rule must exist before
    # one public request is made. Paper only, like everything here.
    def _setting_number(self, key):
        return fnum(self.farm.get_setting(key, "")) or 0.0

    def _heartbeat(self, now, note, ok=True):
        fn = getattr(self.farm.trading, "heartbeat", None)
        if not callable(fn):
            return
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        values = {"lane": "coins", "name": "coins", "key": "coins",
                  "now": now, "ts": now, "at": now, "note": note,
                  "message": note, "reason": note, "detail": note,
                  "ok": ok, "success": ok,
                  "status": "ok" if ok else "paused",
                  "state": "ok" if ok else "paused"}
        kwargs = {k: v for k, v in values.items() if k in params}
        if "counts" in params:
            kwargs["counts"] = self.continuous_status(now)
        try:
            fn(**kwargs) if kwargs else fn("coins", now, note)
        except Exception:
            pass        # a status note never stops the paper lane

    def _save_candles_tf(self, product, granularity, rows):
        with self.farm.lock:
            self.farm.db.executemany(
                "INSERT OR REPLACE INTO spot_candles_tf "
                "VALUES(?,?,?,?,?,?,?,?)",
                [(product, int(granularity), r[0], r[1], r[2], r[3],
                  r[4], r[5]) for r in rows if len(r) >= 6])
            self.farm.db.commit()

    def candles_tf(self, product, granularity, limit=None):
        rows = self.farm.q(
            "SELECT * FROM spot_candles_tf WHERE product=? "
            "AND granularity=? ORDER BY ts", (product, int(granularity)))
        return rows[-limit:] if limit else rows

    def fetch_candles_tf(self, coin, granularity, now=None,
                         limit=TIMEFRAME_CANDLES):
        """About 200 real closed candles at one speed, one paced call."""
        self._raise_if_stopped("Coin history downloads")
        granularity = int(granularity)
        if granularity not in TIMEFRAMES:
            raise ValueError("Coin candle speed must be 1, 5, 15 or "
                             "60 minutes.")
        now = time.time() if now is None else now
        coin = str(coin).split("-")[0]
        limit = max(1, min(300, int(limit)))
        end = int(now // granularity * granularity)
        start = end - limit * granularity
        url = ("%s/products/%s-USD/candles?granularity=%d&start=%s&end=%s"
               % (COINBASE, coin, granularity, iso(start), iso(end)))
        rows = [r for r in self.get(url)
                if len(r) >= 6 and r[0] + granularity <= now]
        self._save_candles_tf(coin + "-USD", granularity, rows)
        if granularity == HOUR:
            self._save_candles(coin + "-USD", rows)
        return len(rows)

    @staticmethod
    def _cost_hurdle_pct(cfg, spread_pct=0.0):
        if any(cfg.get(k) is None for k in
               ("fee_pct", "margin_pct", "slippage_pct")):
            return None
        fee = execution_fees()["taker"]  # same fee the trade gate pays
        return (float(calc.cost_hurdle(fee, fee, cfg["margin_pct"] / 100,
                                       cfg["slippage_pct"] / 100)) * 100
                + (spread_pct or 0.0))

    def _record_timeframe(self, product, granularity, now, cfg,
                          spread_pct=0.0):
        granularity = int(granularity)
        label = TIMEFRAMES[granularity]
        candles = self.candles_tf(product, granularity,
                                  TIMEFRAME_CANDLES)
        closes = [c["close"] for c in candles if c["close"]]
        volatility = 0.0
        if len(candles) >= 15 and closes:
            volatility = calc.atr(
                [(c["high"], c["low"], c["close"]) for c in candles],
                14) / closes[-1] * 100
        n = TIMEFRAME_MOVE_CANDLES
        move = (statistics.median(
            abs(closes[i] / closes[i - n] - 1) * 100
            for i in range(n, len(closes)))
            if len(closes) > n else 0.0)
        hurdle = self._cost_hurdle_pct(cfg, spread_pct)
        clear = bool(hurdle is not None and len(closes) > n
                     and move >= hurdle)
        if len(closes) <= n:
            reason = ("%s: only %d real candles saved, not enough to "
                      "judge a typical move." % (label, len(candles)))
        elif hurdle is None:
            reason = ("%s: typical move %.2f%% over %d candles; type "
                      "your numbers to judge fees."
                      % (label, move, n))
        else:
            reason = ("%s: typical move %.2f%% over %d candles %s "
                      "%.2f%% in both fees, spread, slippage and margin."
                      % (label, move, n,
                         "clears" if clear else "does not clear", hurdle))
        row = {"ts": now, "product": product,
               "granularity": granularity, "label": label,
               "volatility_pct": round(volatility, 6),
               "move_pct": round(move, 6), "candles": len(candles),
               "fees_clear": 1 if clear else 0, "reason": reason}
        self.farm.ex(
            "INSERT OR REPLACE INTO spot_timeframes(ts,product,"
            "granularity,label,volatility_pct,move_pct,candles,"
            "fees_clear,reason) VALUES(?,?,?,?,?,?,?,?,?)",
            tuple(row[k] for k in ("ts", "product", "granularity",
                                   "label", "volatility_pct", "move_pct",
                                   "candles", "fees_clear", "reason")))
        return row

    def _timeframe_due(self, product, granularity, now):
        row = self.farm.one(
            "SELECT MAX(ts) ts FROM spot_timeframes WHERE product=? "
            "AND granularity=?", (product, int(granularity)))
        return not row or row["ts"] is None or \
            now - row["ts"] >= TIMEFRAME_REFRESH[int(granularity)]

    def _latest_timeframes(self, product, now):
        out = {}
        for r in self.farm.q(
                "SELECT * FROM spot_timeframes WHERE product=? "
                "ORDER BY ts DESC", (product,)):
            if r["granularity"] not in out and now - r["ts"] <= 3600:
                out[r["granularity"]] = r
        return [out[g] for g in sorted(out)]

    def _timeframe_accuracy(self):
        """Settled coin picks by speed, only where the saved record
        actually names one. Missing tables or labels mean no claim."""
        try:
            rows = self.farm.q(
                "SELECT * FROM dynamic_picks WHERE lane='coins' "
                "AND state='settled' AND pnl IS NOT NULL")
        except Exception:
            return {}
        out = {}
        for r in rows:
            try:
                numbers = json.loads(r.get("numbers") or "{}")
            except Exception:
                numbers = {}
            label = (numbers.get("timeframe")
                      or numbers.get("timeframe_label")
                      or r.get("timeframe"))
            label = {"1m": "1 minute", "5m": "5 minutes",
                     "15m": "15 minutes", "60m": "1 hour",
                     "1h": "1 hour"}.get(label, label)
            if label not in TIMEFRAMES.values():
                label = next((x for x in TIMEFRAMES.values()
                              if x in str(r.get("rule") or "")), None)
            if label:
                wins, total = out.get(label, (0, 0))
                out[label] = (wins + (1 if (r["pnl"] or 0) > 0 else 0),
                              total + 1)
        return out

    def choose_timeframe(self, rows, cfg=None):
        """Best measured speed, never merely the fastest.

        A speed must first clear both fees, spread, slippage and
        margin with its real typical 24-candle move. Survivors are
        judged on move left after costs per hour, candle evidence,
        volatility, traded volume and settled accuracy at that speed
        where such a record exists. No survivor claims no fast speed.
        """
        cfg = self.settings() if cfg is None else cfg
        rows = [dict(r) for r in rows or []]
        if not rows:
            reason = ("1 hour: no faster real candles saved yet, so "
                      "nothing faster is claimed.")
            return {"granularity": 3600, "label": "1 hour",
                    "timeframe": "1 hour", "fees_clear": 0,
                    "reason": reason, "timeframe_reason": reason}
        accuracy, eligible = self._timeframe_accuracy(), []
        for r in rows:
            g = int(r["granularity"])
            r["label"] = r.get("label") or TIMEFRAMES.get(g, str(g))
            hurdle = self._cost_hurdle_pct(cfg, r.get("spread_pct") or 0)
            move = r.get("move_pct") or 0.0
            # Same test as the trade: 75% of ATR over its 16-bar
            # horizon must pay execution costs. Old code used a
            # 24-candle median and cheaper typed fee, chose 15m,
            # then the gate refused it every time.
            setup = 0.75 * (r.get("volatility_pct") or 0.0) * 4.0
            clear = bool(hurdle is not None and setup > hurdle)
            r["setup_move_pct"] = setup
            if not clear or move <= 0 \
                    or (r.get("candles") or 0) <= TIMEFRAME_MOVE_CANDLES:
                continue
            hours = TIMEFRAME_MOVE_CANDLES * g / 3600.0
            net = max(setup - hurdle, 0.0) if hurdle is not None \
                else move / 4.0
            evidence = 0.5 + 0.5 * min(1.0, (r.get("candles") or 0)
                                       / TIMEFRAME_CANDLES)
            volume = r.get("volume_usd")
            volume_factor = (0.7 + 0.3 * min(1.0, volume / 50_000_000)
                             if volume else 1.0)
            wins, total = accuracy.get(r["label"], (0, 0))
            accuracy_factor = (0.6 + 0.8 * wins / total
                               if total >= 5 else 1.0)
            score = (net / hours * evidence * volume_factor
                     * accuracy_factor
                     * (1.0 if (r.get("volatility_pct") or 0) > 0
                        else 0.5))
            target = (TIMEFRAME_MOVE_CANDLES * g * (hurdle / move) ** 2
                      if hurdle else TIMEFRAME_MOVE_CANDLES * g)
            eligible.append((score, g, r, hurdle, target, wins, total))
        if not eligible:
            r = max(rows, key=lambda x: int(x["granularity"]))
            reason = ("%s: no speed's typical real move clears both "
                      "fees, spread, slippage and margin, so no faster "
                      "speed is claimed; the hourly scanner and safety "
                      "checks still decide." % r["label"])
            return dict(r, timeframe=r["label"],
                        reading_reason=r.get("reason"), reason=reason,
                        timeframe_reason=reason)
        _score, _g, r, hurdle, target, wins, total = max(
            eligible, key=lambda x: (x[0], x[1]))
        when = ("%.0f minutes" % (target / 60) if target < 7200
                else "%.1f hours" % (target / 3600))
        record = ("%d of %d settled coin picks at this speed made money"
                  % (wins, total) if total >= 5 else
                  "no settled record at this speed yet")
        reason = ("%s: typical move %.2f%% over %d real candles clears "
                  "%.2f%% in both fees, spread, slippage and margin; "
                  "about %s to a move that size at the measured pace, "
                  "%s." % (r["label"], r["move_pct"],
                           TIMEFRAME_MOVE_CANDLES, hurdle or 0.0, when,
                           record))
        return dict(r, timeframe=r["label"],
                    reading_reason=r.get("reason"), reason=reason,
                    timeframe_reason=reason,
                    time_to_target_seconds=round(target))

    def _sync_hourly_timeframe(self, row, now, cfg):
        product = row["product"]
        self._save_candles_tf(
            product, HOUR,
            [[c["ts"], c["low"], c["high"], c["open"], c["close"],
              c["volume"]]
             for c in self.candles(product)[-TIMEFRAME_CANDLES:]])
        return self._record_timeframe(product, HOUR, now, cfg,
                                      row.get("spread_pct") or 0)

    def _scout_timeframes(self, scan_rows, now, cfg, deadline=None):
        """Rotating faster candles, bounded by the minute.

        With a deadline, no fetch starts unless its projected
        finish leaves judging JUDGE_RESERVE_SECONDS inside it.
        Yielding keeps the rotation where it was, so the coins
        not reached lead the next scan and the readings already
        saved are skipped by their own due times -- nothing is
        refetched and nothing is lost, judging just goes first."""
        readings, by = [], {r["product"]: r for r in scan_rows}
        for row in scan_rows:       # hourly is already paid for
            if self._timeframe_due(row["product"], HOUR, now):
                readings.append(self._sync_hourly_timeframe(row, now, cfg))
        index = int(self._setting_number("spot_tf_rotation")) % len(COINS)
        selected = [COINS[(index + i) % len(COINS)][0]
                    for i in range(TIMEFRAME_COINS_PER_SCAN)]
        yielded = False
        for coin in selected:
            row = by.get(coin + "-USD")
            if not row or yielded:
                continue
            for granularity in (60, 300, 900):
                if not self._timeframe_due(row["product"], granularity,
                                           now):
                    continue
                if deadline is not None and self._monotonic() \
                        + TIMEFRAME_FETCH_SECONDS \
                        > deadline - JUDGE_RESERVE_SECONDS:
                    yielded = True
                    break
                self.fetch_candles_tf(coin, granularity, now=now)
                readings.append(self._record_timeframe(
                    row["product"], granularity, now, cfg,
                    row.get("spread_pct") or 0))
        if not yielded:
            self.farm.set_setting("spot_tf_rotation",
                                  str((index + TIMEFRAME_COINS_PER_SCAN)
                                      % len(COINS)))
        return readings

    def _judge_scan(self, rows, scan_ts, now, cfg, result,
                    deadline=None):
        """One complete scan through the pick chain, or a saved retry.

        Judging is atomic in picks.py: a timeout rolls the whole
        batch back. The scan itself is already saved row by row,
        so a timeout here saves only its time -- next minute the
        same saved rows are judged with their real age on them
        (inside the same ten-minute freshness gate every pick
        already carries), with no new scan requests, no duplicate
        scan rows and no burst. A fresh scan, a judged scan or a
        scan gone stale clears it, so it can never loop."""
        picks = getattr(self.farm.trading, "picks", None)
        if entries_held(self.farm):
            # The scan above is saved; judging new picks is an
            # entry path and waits until the hold lifts.
            self.farm.set_setting("spot_scan_judge_retry", "")
            result["reason"] = hold_reason(self.farm)
            return True
        if picks is None or not getattr(picks, "enabled",
                                        lambda: False)():
            return False
        if deadline is not None and self._monotonic() >= deadline:
            candidates = None       # no time even to line them up
        else:
            candidates, cooldowns = self._candidates(rows, now, cfg)
            result["candidates"] = candidates
            if not candidates:
                self.farm.set_setting("spot_scan_judge_retry", "")
                log = getattr(self, "_last_candidate_log", {})
                result["scan_pick_log"] = log
                result["reason"] = (
                    "Scanned %d coins and judged no new pick: %s. "
                    "Logged, not silent." % (len(rows), log.get(
                        "text", "nothing qualified")))
                self.audit("spot-scan-no-picks", result["reason"], log)
                return True
        try:
            if candidates is None:
                raise TimeoutError("the minute was already spent")
            result["picks"] = picks.coin_candidates(
                candidates, now=now, start=True, deadline=deadline)
        except TimeoutError:
            self.farm.set_setting("spot_scan_judge_retry",
                                  repr(float(scan_ts)))
            result["judge_retry"] = True
            result["reason"] = (
                "Checked %d coins, but this minute ran out before "
                "they could be judged whole, so no half-judged pick "
                "was saved. The saved scan is judged next minute "
                "with its real age on it; no prices are asked for "
                "again." % len(rows))
            return False
        self.farm.set_setting("spot_scan_judge_retry", "")
        working = self._open_coin_symbols()
        for r in candidates:
            if r["product"] not in working:
                cooldowns[self._cooldown_key(r)] = now
        self.farm.set_setting("spot_candidate_cooldowns",
                              json.dumps(cooldowns))
        return True

    def _retry_saved_scan(self, now, cfg, result, deadline=None):
        """Judge a scan a spent minute left saved, if it is still fresh.

        Local work only: no request of any kind. It waits for a
        minute with real room in it rather than timing out again,
        and a scan past the freshness gate is dropped plainly --
        the next due scan asks for current prices."""
        scan_ts = self._setting_number("spot_scan_judge_retry")
        if not scan_ts:
            return False
        rows = self.farm.q("SELECT * FROM spot_scans WHERE ts=? "
                           "ORDER BY passed DESC, score DESC",
                           (scan_ts,))
        if now - scan_ts > FRESH_SECONDS or len(rows) != len(COINS):
            self.farm.set_setting("spot_scan_judge_retry", "")
            return False
        if deadline is not None and self._monotonic() \
                > deadline - RETRY_MIN_SECONDS:
            return False            # still saved, a lighter minute
        for r in rows:
            try:
                r["detail"] = json.loads(r["detail"] or "{}")
            except Exception:
                r["detail"] = {}
        result["rows"] = rows
        if not self._judge_scan(rows, scan_ts, now, cfg, result,
                                deadline):
            return bool(result.get("judge_retry"))
        result["retried_scan"] = True
        result["reason"] = (
            "Judged the saved coin scan from %d seconds ago, with "
            "its real age on every pick. No prices were asked for "
            "again." % round(now - scan_ts))
        return True

    def backfill_timeframes(self, now=None, coins=None):
        """Explicit history only: existing hourly download, then
        about 200 real candles at 1, 5 and 15 minutes, all paced."""
        now = time.time() if now is None else now
        if self.is_stopped():
            return {"paused": False, "stopped": True, "candles": 0,
                    "reason": STOP_TEXT + " Coin history downloads "
                    "wait until you resume."}
        if now < self._setting_number("spot_paused_until"):
            return {"paused": True,
                    "paused_until": self._setting_number("spot_paused_until"),
                    "candles": 0}
        cfg, total = self.settings(), 0
        try:
            for coin in coins or [c for c, _p in COINS]:
                coin = str(coin).split("-")[0]
                total += self.fetch_candles(coin, now=now)
                scan = next((r for r in self.latest_scans()
                             if r["product"] == coin + "-USD"), {})
                self._sync_hourly_timeframe(
                    dict(scan, product=coin + "-USD"), now, cfg)
                for granularity in (60, 300, 900):
                    total += self.fetch_candles_tf(coin, granularity,
                                                   now=now)
                    self._record_timeframe(coin + "-USD", granularity,
                                           now, cfg,
                                           scan.get("spread_pct") or 0)
        except PublicDataError:
            self._pause_spot(now)
            raise
        return {"paused": False, "candles": total}

    def _pause_spot(self, now):
        level = int(self._setting_number("spot_pause_level"))
        seconds = SPOT_PAUSE_SECONDS[min(level,
                                         len(SPOT_PAUSE_SECONDS) - 1)]
        until = now + seconds
        self.farm.set_setting("spot_paused_until", repr(float(until)))
        self.farm.set_setting("spot_pause_level", str(level + 1))
        self.audit("spot-paused",
                   "Coin prices asked us to slow down, so no coin "
                   "requests are made for %d minutes. Everything saved "
                   "stays saved and it resumes by itself."
                   % (seconds // 60), {"paused_until": until})
        return until

    def _open_coin_symbols(self):
        symbols = {c["product"] for c in self.campaigns()
                   if c["state"] != "CLOSED"}
        try:
            symbols.update(r["symbol"] for r in self.farm.q(
                "SELECT symbol FROM dynamic_picks WHERE lane='coins' "
                "AND state IN ('open','pending')"))
        except Exception:
            pass
        return symbols

    @staticmethod
    def _cooldown_key(row):
        # The measured inputs a judgement turns on, not just the
        # verdict word. "BTC|RANGE|passes" alone suppressed a
        # qualifying coin for a full hour however far its spread,
        # spacing or volatility had moved -- a spread narrowing
        # enough to turn the cost clearance positive was invisible
        # until the hour ran out. An unchanged refusal still is
        # not re-judged every five minutes; a changed one is.
        def rounded(key, places):
            value = row.get(key)
            return "" if value is None else "%.*f" % (places, value)
        return "|".join(
            [str(row.get(k) or "")
             for k in ("product", "state", "reasons", "grid_ok")]
            + [rounded("spacing_pct", 3), rounded("atr_pct", 3),
               rounded("spread_pct", 2)])

    def _cooldowns(self, now):
        try:
            saved = json.loads(self.farm.get_setting(
                "spot_candidate_cooldowns", "") or "{}")
        except Exception:
            saved = {}
        return {k: float(v) for k, v in saved.items()
                if isinstance(v, (int, float))
                and now - float(v) < CANDIDATE_COOLDOWN_SECONDS}

    def _candidates(self, rows, now, cfg):
        """Every pass plus the best three skips to learn from, minus
        coins already working and the same refusal inside an hour."""
        # A $0 approved campaign is a defect, not a position:
        # release it first so this same fresh scan rejudges it.
        picks = getattr(self.farm.trading, "picks", None)
        if picks is not None:
            try:
                picks.release_unfilled_coins(now)
            except Exception:
                pass
        open_symbols, cooldowns = self._open_coin_symbols(), \
            self._cooldowns(now)
        available = [r for r in rows if r["product"] not in open_symbols]
        passed = [r for r in available if r["passed"]]
        skipped = sorted((r for r in available if not r["passed"]),
                         key=lambda r: -r["score"])[:3]
        out, cooled = [], []
        for r in passed + skipped:
            if self._cooldown_key(r) in cooldowns:
                cooled.append(r["product"]); continue
            readings = self._latest_timeframes(r["product"], now)
            for reading in readings:
                reading["spread_pct"] = r.get("spread_pct") or 0
                reading["volume_usd"] = r.get("volume_usd")
            chosen = self.choose_timeframe(readings, cfg)
            out.append(dict(
                r, timeframe=chosen["label"],
                timeframe_label=chosen["label"],
                timeframe_granularity=chosen["granularity"],
                timeframe_seconds=chosen["granularity"],
                timeframe_reason=chosen["reason"],
                timeframe_fees_clear=chosen.get("fees_clear") or 0))
        self._last_candidate_log = {
            "scanned": len(rows), "open": sorted(open_symbols),
            "cooldown": cooled,
            "passed": [r["product"] for r in passed],
            "judged": [r["product"] for r in out],
            "text": "%d already open, %d in cooldown (%s), %d "
                    "passed the scanner, %d judged"
                    % (len(open_symbols), len(cooled),
                       ", ".join(cooled) or "none", len(passed),
                       len(out))}
        return out, cooldowns

    def _sync_coin_picks(self, now):
        picks = getattr(self.farm.trading, "picks", None)
        sync = getattr(picks, "sync_coin_picks", None)
        if callable(sync):
            params = inspect.signature(sync).parameters
            sync(now) if params else sync()

    def _continuous_stopped(self, now, result):
        """Emergency Stop: open coin campaigns each minute, nothing
        else. No scan, candles, candidates or new campaign, even
        if continuous coins were off; a trade already in is not
        abandoned. A saved 429 pause still makes zero requests."""
        result["stopped"] = True
        open_rows = [c for c in self.campaigns()
                     if c["state"] != "CLOSED"]
        if now < result["paused_until"]:
            result.update(
                paused=True,
                reason=STOP_TEXT + " Coin prices also asked us to "
                "slow down, so no requests are being made.")
            self._heartbeat(now, result["reason"], ok=False)
            return result
        if result["paused_until"]:
            self.farm.set_setting("spot_paused_until", "")
            result["paused_until"] = 0.0
            stopped = getattr(self.get, "stopped", None)
            if stopped is not None:
                stopped.clear()
        if not open_rows:
            result["reason"] = (STOP_TEXT + " No coin campaign is "
                                "open, so no requests were made.")
            result["counts"] = self.continuous_status(now)
            self._heartbeat(now, result["reason"], ok=False)
            return result
        if now - self._setting_number(
                "spot_continuous_last_update") \
                < CONTINUOUS_UPDATE_SECONDS:
            result["reason"] = (STOP_TEXT + " The open campaigns "
                                "were checked under a minute ago.")
            result["counts"] = self.continuous_status(now)
            return result
        try:
            result["notes"] = self.update_paper(now)
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            result["paused_until"] = self._pause_spot(now)
            result.update(paused=True, reason=STOP_TEXT + " Coin "
                          "prices asked us to slow down (429).")
            self._heartbeat(now, result["reason"], ok=False)
            return result
        except PublicDataError as e:
            result["paused_until"] = self._pause_spot(now)
            result.update(paused=True, reason=str(e))
            self._heartbeat(now, result["reason"], ok=False)
            return result
        result.update(updated=True, ran=True)
        self.farm.set_setting("spot_continuous_last_update",
                              repr(float(now)))
        self.farm.set_setting("spot_pause_level", "0")
        self._sync_coin_picks(now)
        result["reason"] = (STOP_TEXT + " %d open coin campaign(s) "
                            "checked; no scan or new pick ran."
                            % len(open_rows))
        result["counts"] = self.continuous_status(now)
        self._heartbeat(now, result["reason"],
                        ok=bool(result["scanned"] or result["updated"]))
        return result

    def continuous_poll(self, now=None, allow_scan=True,
                        deadline=None):
        """One paced paper check: open campaigns each minute, a full
        scan each five minutes, rotating faster candles, then the
        same pick chain. A 429 pause is saved, makes zero requests,
        escalates on a repeat, and resumes by itself when it ends.

        allow_scan=False is the recording minute's time budget
        saying the heavy work is already spent: open campaigns are
        still checked, but a due full scan waits for the next
        minute with its due time untouched -- neither the saved
        scan time nor a scan row is written for it, so it cannot
        be lost, only moved one minute. deadline is that minute's
        real monotonic end: timeframe fetches yield to leave
        judging room inside it, judging itself is bounded by it,
        and a scan judging could not reach is saved and judged
        next minute, never lost and never re-asked for."""
        now = time.time() if now is None else now
        result = {"ran": False, "scanned": False, "updated": False,
                  "paused": False, "scan_deferred": False,
                  "paused_until": self._setting_number("spot_paused_until"),
                  "rows": [], "picks": [], "notes": [], "timeframes": [],
                  "candidates": [], "errors": [], "reason": "",
                  "judge_retry": False, "retried_scan": False}
        if self.is_stopped():
            return self._continuous_stopped(now, result)
        if self.farm.get_setting("spot_continuous") != "1":
            result["reason"] = "Continuous coins are off."
            return result
        missing = self.missing()
        if missing:
            result["reason"] = "Still needed: " + ", ".join(missing) + "."
            return result
        if now < result["paused_until"]:
            result.update(paused=True,
                          reason="Coin prices asked us to slow down; "
                                 "no requests are being made.")
            self._heartbeat(now, result["reason"], ok=False)
            return result
        if result["paused_until"]:
            self.farm.set_setting("spot_paused_until", "")
            result["paused_until"] = 0.0
            stopped = getattr(self.get, "stopped", None)
            if stopped is not None:
                stopped.clear()     # the saved pause, not forever
        cfg = self.settings()
        try:
            if any(c["state"] != "CLOSED" for c in self.campaigns()) and \
                    now != self._setting_number(
                        "spot_continuous_last_update"):
                result["notes"] = self.update_paper(now)
                result["updated"] = True
                self.farm.set_setting("spot_continuous_last_update",
                                      repr(float(now)))
                self._sync_coin_picks(now)
            saved = self.farm.one("SELECT MAX(ts) ts FROM spot_scans")
            last_scan = max(self._setting_number(
                                "spot_continuous_last_scan"),
                            (saved or {}).get("ts") or 0.0)
            if now - last_scan >= CONTINUOUS_SCAN_SECONDS \
                    and allow_scan:
                # A fresh scan supersedes any saved one.
                self.farm.set_setting("spot_scan_judge_retry", "")
                scan = self.scan(now=now)
                self.farm.set_setting("spot_continuous_last_scan",
                                      repr(float(now)))
                result.update(scanned=True, rows=scan["rows"],
                              errors=scan["errors"])
                result["timeframes"] = self._scout_timeframes(
                    scan["rows"], now, cfg, deadline=deadline)
                if len(scan["rows"]) != len(COINS) or scan["errors"]:
                    result["reason"] = (
                        "Only %d of %d coins could be checked, so no "
                        "new pick was judged from a partial scan."
                        % (len(scan["rows"]), len(COINS)))
                else:
                    self._judge_scan(scan["rows"], now, now, cfg,
                                     result, deadline)
            else:
                if now - last_scan >= CONTINUOUS_SCAN_SECONDS:
                    result["scan_deferred"] = True
                # Local only, so a minute too heavy to scan may
                # still judge what a spent minute saved, while it
                # has the room judging really needs.
                self._retry_saved_scan(now, cfg, result, deadline)
        except urllib.error.HTTPError as e:
            if e.code != 429:
                result.update(ran=True,
                              reason="Coin prices could not be read: %s"
                                     % e)
                self._heartbeat(now, result["reason"], ok=False)
                return result
            result["paused_until"] = self._pause_spot(now)
            result.update(paused=True,
                          reason="Coin prices asked us to slow down "
                                 "(429); no requests until it resumes "
                                 "by itself.")
            self._heartbeat(now, result["reason"], ok=False)
            return result
        except PublicDataError as e:
            result["paused_until"] = self._pause_spot(now)
            result.update(paused=True, reason=str(e))
            self._heartbeat(now, result["reason"], ok=False)
            return result
        if result["updated"] or result["rows"]:
            self.farm.set_setting("spot_pause_level", "0")
        result["ran"] = bool(result["updated"] or result["scanned"]
                             or result["retried_scan"]
                             or result["judge_retry"])
        if not result["reason"]:
            result["reason"] = (
                "Checked %d coins with fake money." % len(result["rows"])
                if result["scanned"] else
                ("Open fake coin campaigns checked. " if result["updated"]
                 else "") + "The full coin scan is due, but this "
                "minute's market checks already used the time, so the "
                "scan waits for the next minute instead of being cut "
                "off half done. Its due time was not used up."
                if result["scan_deferred"] else
                "Open fake coin campaigns checked."
                if result["updated"] else
                "Coins are on; the next paced check is not due yet.")
        result["counts"] = self.continuous_status(now)
        self._heartbeat(now, result["reason"], ok=True)
        return result

    def continuous_status(self, now=None):
        now = time.time() if now is None else now

        def count(sql, args=()):
            row = self.farm.one(sql, args)
            return int((row or {}).get("c") or 0)

        since = now - 3600
        # Real candle ages: a 22-minute-old 1-minute candle is not
        # "fast ready" however new its reading row is.
        candle_ages, by_speed = {}, {}
        for g, label in TIMEFRAMES.items():
            ages = {}
            for r in self.farm.q(
                    "SELECT product, MAX(ts) ts FROM spot_candles_tf "
                    "WHERE granularity=? GROUP BY product", (g,)):
                if r["ts"] is not None:
                    ages[r["product"]] = round(now - (r["ts"] + g), 1)
            candle_ages[label] = ages
            by_speed[label] = sum(age <= max(180.0, 2.0 * g)
                                  for age in ages.values())
        candles = {label: count(
            "SELECT COUNT(*) c FROM spot_candles_tf WHERE granularity=?",
            (g,)) for g, label in TIMEFRAMES.items()}
        paused_until = self._setting_number("spot_paused_until")
        coins = count("SELECT COUNT(DISTINCT product) c FROM spot_scans "
                      "WHERE ts>?", (since,))
        return {"enabled": self.farm.get_setting("spot_continuous") == "1",
                "ready": not self.missing(), "missing": self.missing(),
                "paused": now < paused_until,
                "paused_until": paused_until,
                "last_scan": self._setting_number(
                    "spot_continuous_last_scan"),
                "last_update": self._setting_number(
                    "spot_continuous_last_update"),
                "coins_watched": coins, "coins": coins,
                "fast": len({p for label in ("1 minute", "5 minutes")
                             for p, age in candle_ages[label].items()
                             if age <= 600}),
                "candle_ages_seconds": candle_ages,
                "fifteen_minute": by_speed["15 minutes"],
                "longer": coins, "hourly": by_speed["1 hour"],
                "timeframes": by_speed,
                "candles_by_timeframe": candles,
                "candles_tf": sum(candles.values()),
                "readings": count("SELECT COUNT(*) c FROM spot_timeframes"),
                "open_campaigns": sum(
                    c["state"] != "CLOSED" for c in self.campaigns()),
                "stopped": self.is_stopped(),
                "rotation": int(self._setting_number("spot_tf_rotation"))}

    # -- backtest ---------------------------------------------------------------
    def backtest(self, days=30, now=None, progress=None, download=True):
        """Real hourly history, decisions on closed candles only.

        Every day each coin is judged on the candles before that day;
        a qualifying coin runs one campaign through the candles after
        it, limit fills inside those candles, fees, spread allowance
        in the hurdle, slippage on closes, daily fresh-scan and regime
        rechecks. Campaigns never overlap on a coin. Each campaign
        reuses the typed campaign money, so totals are campaign
        results added up, not one portfolio, and a coin still holding
        at the end is reported stuck, never quietly sold at a profit.
        """
        now = time.time() if now is None else now
        if download:
            self._raise_if_stopped(
                "Downloading coin history for a test")
        missing = self.missing()
        if missing:
            raise ValueError("Still needed: " + ", ".join(missing) + ".")
        cfg = self.settings()
        results, candle_count = [], 0
        for i, (coin, _pair) in enumerate(COINS):
            if progress:
                progress("Testing %s on real hourly history (%d of %d)."
                         % (coin, i + 1, len(COINS)), i, len(COINS))
            if download:
                self.fetch_candles(coin, days=days + 14, now=now)
            rows = [r for r in self.candles(coin + "-USD")
                    if r["ts"] >= now - (days + 14) * 86400]
            candle_count += len(rows)
            idx = max(MIN_CANDLES + 48, len(rows) - days * 24)
            while idx < len(rows) - 1:
                past, at = rows[:idx], rows[idx]["ts"]
                tick = {"bid": past[-1]["close"], "ask": past[-1]["close"],
                        "price": past[-1]["close"],
                        "volume": sum(r["volume"] for r in past[-24:])}
                scan = self._judge(coin, tick, past[-336:], cfg, at)
                # Backtest spread is unknown, not zero: the hurdle
                # already carries fees, slippage and margin, and the
                # report says spread could not be measured.
                if not scan["passed"]:
                    idx += 24
                    continue
                strategy = ("CYCLE_GRID" if scan["state"] == "RANGE"
                            else "TREND_PULLBACK")
                c = make_campaign(coin + "-USD", strategy, cfg, scan, at)
                j, scan_ts, fills = idx, at, 0
                while j < len(rows) and c["state"] != "CLOSED":
                    r = rows[j]
                    regime_valid = True
                    if (j - idx) % 24 == 0 and j > idx:
                        d = classify(rows[:j][-336:])
                        regime_valid = d["state"] == scan["state"]
                        if regime_valid:
                            scan_ts = r["ts"]
                    fills += len(advance(
                        c, r["ts"] + HOUR, r["low"], r["high"], r["close"],
                        scan_ts=scan_ts, regime_valid=regime_valid,
                        candle=True))
                    j += 1
                    if c["state"] == "SUSPENDED" and \
                            r["ts"] > c["ends"] + 14 * 86400:
                        break
                held = sum(l["qty"] for l in c["lots"])
                results.append({
                    "product": c["product"], "strategy": strategy,
                    "state": c["state"], "started": at,
                    "realized": round(c["realized"], 4),
                    "vault": round(c["vault"], 4),
                    "fees": round(c["fees"], 4), "fills": fills,
                    "equity": round(campaign_equity(c, c["last_price"]), 4),
                    "start_money": c["start_money"],
                    "stuck": bool(held), "reason": c["close_reason"]})
                idx = max(j, idx + 24)
        closed = [r for r in results if r["state"] == "CLOSED"]
        summary = {
            "days": days, "candles": candle_count,
            "campaigns": len(results), "closed": len(closed),
            "stuck": sum(r["stuck"] for r in results),
            "fills": sum(r["fills"] for r in results),
            "realized": round(sum(r["realized"] for r in results), 2),
            "fees": round(sum(r["fees"] for r in results), 2),
            "vault": round(sum(r["vault"] for r in results), 2),
            "equity_change": round(sum(r["equity"] + r["vault"]
                                       - cfg["campaign_money"]
                                       for r in results), 2),
            "results": results}
        summary["text"] = (
            "%d coins, %d real hourly candles, %d campaigns (%d closed, "
            "%d still holding), %d fills. Campaign results added up: "
            "%s realised, $%.2f fees, $%.2f to vault, %s marked "
            "change including coins still held. Hourly candles cannot "
            "show the real spread or the order inside an hour, so this "
            "is a test, not proof of an edge and not a promise."
            % (len(COINS), candle_count, len(results), len(closed),
               summary["stuck"], summary["fills"],
               "-$%.2f" % abs(summary["realized"])
               if summary["realized"] < 0 else "$%.2f" % summary["realized"],
               summary["fees"], summary["vault"],
               "-$%.2f" % abs(summary["equity_change"])
               if summary["equity_change"] < 0
               else "$%.2f" % summary["equity_change"]))
        self.farm.set_setting("spot_last_backtest",
                              json.dumps(summary, default=str))
        self.audit("spot-backtest", summary["text"],
                   {k: summary[k] for k in summary if k != "results"})
        return summary

    def last_backtest(self):
        text = self.farm.get_setting("spot_last_backtest", "")
        return json.loads(text) if text else None

    # -- true arbitrage, separate money and records ----------------------------
    def arbitrage_balance(self):
        """The price-gap fake money, from its own trade record only.

        The typed arbitrage money is the whole pot, not a pot a
        side: half of it is the cash and half is the coin, both
        assumed already in place before any gap is spotted,
        because a transfer after spotting one never arrives in
        time (build pack 02 section 13). So one cycle can work at
        most half the pot, realized fake results move the pot,
        and a vault sweep leaves the working money for good.
        Spot money is never touched here, in either direction.
        """
        starting = self.settings()["arb_money"]
        rows = self.farm.q("SELECT * FROM arb_trades WHERE book=?",
                           (ARB_BOOK,))
        realized = sum(r["net"] or 0.0 for r in rows)
        vault = sum(r["vault_sweep"] or 0.0 for r in rows)
        # An open Kalshi Yes+No pair: its full cost is out of the
        # working money until settlement (net stays 0, worth holds
        # it at cost), so the same cash is never spent twice.
        open_cost = sum(r["buy_cost"] or 0.0 for r in rows
                        if r["state"] == "OPEN")
        m = self._unified()
        if m is not None:
            # Same cash as every lane. Room is free cash inside the
            # shown exposure cap; a coin gap works at most half the
            # room (cash half + coin half, already in place), a
            # Yes+No pair may use the room up to the per-trade cap.
            limits = self.farm.trading.picks.effective_limits()
            room = max(0.0, m["cash"])
            return {"starting": m["started"],
                    "realized": round(realized, 6),
                    "vault": round(vault, 6),
                    "working": round(room, 6),
                    "worth": m["worth"],
                    "budget": round(room / 2, 6),
                    "cash_room": round(room, 6),
                    "per_trade": None,
                    "trades": len(rows),
                    "open_cost": round(open_cost, 6),
                    "fees": round(sum((r["buy_fee"] or 0.0)
                                      + (r["sell_fee"] or 0.0)
                                      for r in rows), 6)}
        working = (None if starting is None
                   else starting + realized - vault - open_cost)
        return {"starting": starting, "realized": round(realized, 6),
                "vault": round(vault, 6),
                "working": None if working is None else round(working, 6),
                "worth": (None if starting is None
                          else round(starting + realized, 6)),
                "budget": (None if working is None
                           else round(working / 2, 6)),
                "trades": len(rows), "open_cost": round(open_cost, 6),
                "fees": round(sum((r["buy_fee"] or 0.0)
                                  + (r["sell_fee"] or 0.0)
                                  for r in rows), 6)}

    @staticmethod
    def _arb_money_text(value):
        return ("-$%.2f" % abs(value) if value < 0 else "$%.2f" % value)

    @staticmethod
    def _arb_url(name, coin, pair):
        if name == "Coinbase":
            return "%s/products/%s-USD/book?level=2" % (COINBASE, coin)
        if name == "Kraken":
            return "%s/Depth?pair=%s&count=25" % (KRAKEN, pair)
        if name == "Binance.US":
            return "%s/depth?symbol=%sUSD&limit=20" % (BINANCEUS, coin)
        return "%s/order_book/%susd/" % (BITSTAMP, coin.lower())

    @staticmethod
    def _arb_parse_book(name, payload):
        """One real USD book, best first, or a plain error.

        Nothing is re-sorted: a book out of order, crossed, empty
        or unreadable is bad data for that place, said so, never
        quietly repaired into a gap."""
        if not isinstance(payload, dict):
            raise PublicDataError("no book came back")
        if name == "Kraken":
            if payload.get("error"):
                raise PublicDataError("said: %s" % payload["error"])
            result = payload.get("result") or {}
            if not result:
                raise PublicDataError("no book came back")
            payload = next(iter(result.values()))
        if payload.get("bids") is None or payload.get("asks") is None:
            said = (payload.get("msg") or payload.get("message")
                    or payload.get("reason") or payload.get("status")
                    or "no USD book for this coin")
            raise PublicDataError("said: %s" % said)
        book = {}
        for side in ("bids", "asks"):
            try:
                levels = [(float(a), float(b))
                          for a, b, *_ in payload[side][:ARB_BOOK_LEVELS]]
            except (TypeError, ValueError) as e:
                raise PublicDataError("book could not be read") from e
            book[side] = [(p, q) for p, q in levels if p > 0 and q > 0]
        if not book["bids"] or not book["asks"]:
            raise PublicDataError("empty USD book")
        if ([p for p, _q in book["asks"]]
                != sorted(p for p, _q in book["asks"])
                or [p for p, _q in book["bids"]]
                != sorted((p for p, _q in book["bids"]), reverse=True)):
            raise PublicDataError("book came back out of order")
        if book["asks"][0][0] < book["bids"][0][0]:
            raise PublicDataError("crossed book, bad data")
        return book

    def _arb_books(self, coin, pair, now, errors, stopped_venues,
                   stats, deadline=None):
        """Every place's book for one coin, each place on its own.

        One place failing -- no USD pair, a bad book, a 429 --
        is recorded plainly and kills nothing else. A 429 place
        is not asked again this cycle (the paced getter also
        stops its host for the run); there is no retry of any
        fetch here. With a deadline, no fetch starts unless its
        projected finish leaves the reserve; the coin then comes
        back unfinished rather than judged on half its places."""
        books = {}
        for venue in ARB_VENUES:
            name = venue["name"]
            if name in stopped_venues:
                continue
            if name == "Bitstamp" and now >= ARB_BITSTAMP_UNTIL:
                if not stats.get("bitstamp_said"):
                    stats["bitstamp_said"] = True
                    errors.append(
                        "Bitstamp skipped: no new positions from "
                        "2027-02-01, so it earns no paper evidence.")
                continue
            if deadline is not None and self._monotonic() \
                    + ARB_FETCH_SECONDS \
                    > deadline - ARB_CYCLE_RESERVE_SECONDS:
                return books, False
            stats["attempts"] += 1
            try:
                books[name] = self._arb_parse_book(
                    name, self.get(self._arb_url(name, coin, pair)))
                # The same real book is the coin valuation source.
                # No extra provider request, and no best-bid mark
                # can be invented later from a ticker.
                self._save_spot_book(now, name, coin + "-USD",
                                     books[name])
            except Exception as e:
                errors.append("%s %s: %s" % (coin, name, e))
                if (getattr(e, "code", None) == 429
                        or getattr(e, "rate_limited", False)
                        or "429" in str(e)):
                    stopped_venues.add(name)
        return books, True

    def _arb_price(self, coin, buy, sell, asks, bids, qty, cash,
                   venues, cfg, now):
        """One quantity, re-walked at its final size, every cost out.

        The spread is inherent (the buy pays the ask book, the
        sell gets the bid book) and walking the depth is the real
        depth slippage; on top of that your slippage allowance
        is charged against both legs in dollars, and his safety
        margin is that percent of this trade's buy cost -- not of
        the whole pot, which would kill a small real gap for a
        reason that has nothing to do with the trade. ``net`` is
        the exact dollars after both venues' taker fees at the
        walked prices; a gap is executable only when that net is
        strictly over slippage plus margin (02 section 13.2)."""
        for _try in range(4):
            if qty <= 0:
                return None
            bw = calc.walk_book(asks, qty)
            sw = calc.walk_book(bids, qty)
            if bw.unfilled or sw.unfilled or bw.vwap is None \
                    or sw.vwap is None:
                return None
            buy_vwap, sell_vwap = float(bw.vwap), float(sw.vwap)
            buy_cost = float(calc.buy_cost(buy_vwap, qty, buy["taker"]))
            if buy_cost <= cash + 1e-9:
                break
            qty *= cash / buy_cost   # depth costs more than the top
        else:
            return None
        if (qty * buy_vwap < ARB_MIN_NOTIONAL
                or qty * sell_vwap < ARB_MIN_NOTIONAL):
            return None              # $10 minimum a leg, after sizing
        proceeds = float(calc.sell_proceeds(sell_vwap, qty,
                                            sell["taker"]))
        slippage = cfg["slippage_pct"] / 100 * (buy_cost + proceeds)
        margin = cfg["margin_pct"] / 100 * buy_cost
        ev = calc.direct_arbitrage(buy_vwap, sell_vwap, qty,
                                   buy["taker"], sell["taker"],
                                   slippage + margin)
        net = float(ev.net_profit)
        return {"ts": now, "product": coin + "-USD",
                "direction": "buy %s, sell %s" % (buy["name"],
                                                  sell["name"]),
                "buy_venue": buy["name"], "sell_venue": sell["name"],
                "quantity": qty, "buy_vwap": buy_vwap,
                "sell_vwap": sell_vwap, "net": net,
                "net_after_slippage": net - slippage,
                "net_pct": net / buy_cost * 100 if buy_cost else 0.0,
                "buy_cost": buy_cost, "sell_proceeds": proceeds,
                "buy_fee": buy_cost - qty * buy_vwap,
                "sell_fee": qty * sell_vwap - proceeds,
                "buy_fee_rate": buy["taker"],
                "sell_fee_rate": sell["taker"],
                "buy_fee_preset": buy["fee_preset"],
                "sell_fee_preset": sell["fee_preset"],
                "slippage_allowance": slippage,
                "safety_margin": margin,
                "executable": 1 if ev.executable else 0,
                "venues_checked": venues,
                "reason": ("clears both venue fees, $%.4f slippage "
                           "allowance and $%.4f safety margin on real "
                           "depth; paper only, cash and coin assumed "
                           "already in place, one-leg risk named, not "
                           "simulated away" % (slippage, margin)
                           if ev.executable else
                           "does not clear both venue fees plus $%.4f "
                           "slippage allowance and $%.4f safety margin"
                           % (slippage, margin))}

    def _arb_direction(self, coin, buy, sell, books, budget, cfg, now):
        """The best honest size one direction really offers.

        Quantity is limited by both books' fetched depth, the cash
        half (slippage included, so the fill cannot overspend it)
        and the coin half already sitting in the sell place (02
        section 13.1). Every book-level size inside that is priced,
        because the largest size walking into thin depth can erase
        a gap a smaller size really clears; a clearing size wins
        by net dollars after slippage, and when nothing clears the
        full working size is the one recorded, so the saved net is
        comparable minute to minute instead of a tiny trade's."""
        asks = books[buy["name"]]["asks"]
        bids = books[sell["name"]]["bids"]
        cash = budget / (1 + cfg["slippage_pct"] / 100)
        max_qty = float(calc.depth_limited_quantity(
            sum(q for _p, q in asks), sum(q for _p, q in bids),
            cash, asks[0][0], buy["taker"], budget / asks[0][0],
            budget / asks[0][0]))
        if max_qty <= 0:
            return None
        quantities = {max_qty}
        for levels in (asks, bids):
            total = 0.0
            for _p, q in levels:
                total += q
                if 0 < total < max_qty:
                    quantities.add(total)
        venues = [v["name"] for v in ARB_VENUES if v["name"] in books]
        rows = [r for r in (self._arb_price(
            coin, buy, sell, asks, bids, qty, cash, venues, cfg, now)
            for qty in sorted(quantities)) if r]
        if not rows:
            return None
        clearing = [r for r in rows if r["executable"]]
        return (max(clearing, key=lambda r: r["net_after_slippage"])
                if clearing else max(rows, key=lambda r: r["quantity"]))

    def _arb_best(self, coin, books, budget, cfg, now):
        """Every direction between the places that answered.

        A clearing gap wins by net dollars; when none clears, the
        closest real gap wins by net percent, so a thin book's
        tiny dollar loss never poses as the best gap."""
        rows = []
        for buy in ARB_VENUES:
            for sell in ARB_VENUES:
                if (buy["name"] == sell["name"]
                        or buy["name"] not in books
                        or sell["name"] not in books):
                    continue
                row = self._arb_direction(coin, buy, sell, books,
                                          budget, cfg, now)
                if row:
                    rows.append(row)
        if not rows:
            return None
        clearing = [r for r in rows if r["executable"]]
        return (max(clearing, key=lambda r: r["net_after_slippage"])
                if clearing
                else max(rows, key=lambda r: (r["net_pct"], r["net"])))

    def _record_arb_scan(self, row):
        """One saved row a coin a check time; a repeated check at
        the same time reuses its row instead of duplicating it."""
        old = self.farm.one(
            "SELECT id FROM arb_scans WHERE ts=? AND book=? AND product=?",
            (row["ts"], ARB_BOOK, row["product"]))
        if old:
            row["scan_id"] = old["id"]
            return row
        row["scan_id"] = self.farm.ex(
            "INSERT INTO arb_scans(ts,book,product,direction,quantity,"
            "buy_vwap,sell_vwap,net,executable,reason) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (row["ts"], ARB_BOOK, row["product"], row["direction"],
             row["quantity"], row["buy_vwap"], row["sell_vwap"],
             row["net"], row["executable"], row["reason"]))
        return row

    def _arb_trade(self, row, now, cfg):
        """Both paper legs at once, or nothing, exactly once.

        The legs fill at the walked prices moved against the trade
        by your slippage allowance (the same way a spot buy
        now and a planned sell are charged), each at its own
        venue's taker fee, so the realized net is exactly the two
        legs' dollars -- the scan's net after fees less the
        slippage allowance that was already counted. Cash and coin
        are assumed already in place in both places; no transfer
        is invented and one-leg risk is named in the record. The
        scan and an idempotency key are both unique, so the same
        check can never trade twice. A typed vault percent sweeps
        that share of the realized win out of the working money."""
        if self.farm.one("SELECT id FROM arb_trades WHERE scan_id=?",
                         (row["scan_id"],)):
            return None
        slip = cfg["slippage_pct"] / 100
        qty = row["quantity"]
        buy_price = row["buy_vwap"] * (1 + slip)
        sell_price = row["sell_vwap"] * (1 - slip)
        buy_cost = float(calc.buy_cost(buy_price, qty,
                                       row["buy_fee_rate"]))
        proceeds = float(calc.sell_proceeds(sell_price, qty,
                                            row["sell_fee_rate"]))
        net = proceeds - buy_cost
        vault = (float(calc.profit_sweep(net, cfg["vault_pct"] / 100))
                 if cfg.get("vault_pct") is not None else 0.0)
        key = "|".join((repr(float(row["ts"])), row["product"],
                        row["direction"], "%.10f" % qty,
                        repr(row["buy_vwap"]), repr(row["sell_vwap"])))
        if self.farm.one("SELECT id FROM arb_trades "
                         "WHERE idempotency_key=?", (key,)):
            return None
        reason = ("Both fake legs at once on real depth, cash and coin "
                  "assumed already in place in both places; no "
                  "transfer, one-leg risk named, not simulated away. "
                  "%s after both venue fees and the slippage allowance."
                  % self._arb_money_text(net))
        detail = {"assumption": "pre-positioned cash and coin, half "
                  "the separate pot each; no transfer",
                  "walked_buy_vwap": row["buy_vwap"],
                  "walked_sell_vwap": row["sell_vwap"],
                  "buy_fill_price": buy_price,
                  "sell_fill_price": sell_price,
                  "buy_fee_rate": row["buy_fee_rate"],
                  "sell_fee_rate": row["sell_fee_rate"],
                  "buy_fee_preset": row["buy_fee_preset"],
                  "sell_fee_preset": row["sell_fee_preset"],
                  "venues_checked": row.get("venues_checked"),
                  "minimum_notional_each_leg": ARB_MIN_NOTIONAL}
        legs = [{"ts": now, "venue": row["buy_venue"], "side": "buy",
                 "product": row["product"], "price": buy_price,
                 "quantity": qty, "fee": buy_cost - qty * buy_price,
                 "amount": buy_cost,
                 "fee_preset": row["buy_fee_preset"],
                 "reason": "fake buy leg, cash already in place"},
                {"ts": now, "venue": row["sell_venue"], "side": "sell",
                 "product": row["product"], "price": sell_price,
                 "quantity": qty,
                 "fee": qty * sell_price - proceeds,
                 "amount": proceeds,
                 "fee_preset": row["sell_fee_preset"],
                 "reason": "fake sell leg, coin already in place"}]
        trade = {"ts": now, "book": ARB_BOOK, "scan_id": row["scan_id"],
                 "product": row["product"],
                 "direction": row["direction"],
                 "buy_venue": row["buy_venue"],
                 "sell_venue": row["sell_venue"], "quantity": qty,
                 "buy_vwap": buy_price, "sell_vwap": sell_price,
                 "buy_fee": legs[0]["fee"], "sell_fee": legs[1]["fee"],
                 "buy_cost": buy_cost, "sell_proceeds": proceeds,
                 "net": net, "net_after_fees": row["net"],
                 "slippage_allowance": row["slippage_allowance"],
                 "safety_margin": row["safety_margin"],
                 "vault_sweep": vault, "state": "COMPLETED",
                 "grade": ("win" if net > 0 else
                           "loss" if net < 0 else "flat"),
                 "reason": reason, "legs": legs}
        with self.farm.lock:
            if self.farm.db.execute(
                    "SELECT id FROM arb_trades WHERE scan_id=?",
                    (row["scan_id"],)).fetchone():
                return None
            cur = self.farm.db.execute(
                "INSERT INTO arb_trades(ts,book,scan_id,product,direction,"
                "buy_venue,sell_venue,quantity,buy_vwap,sell_vwap,buy_fee,"
                "sell_fee,buy_cost,sell_proceeds,net,net_after_fees,"
                "slippage_allowance,safety_margin,vault_sweep,state,grade,"
                "reason,detail,idempotency_key) VALUES(%s)"
                % ",".join("?" * 24),
                (now, ARB_BOOK, row["scan_id"], row["product"],
                 row["direction"], row["buy_venue"], row["sell_venue"],
                 qty, buy_price, sell_price, legs[0]["fee"],
                 legs[1]["fee"], buy_cost, proceeds, net, row["net"],
                 row["slippage_allowance"], row["safety_margin"], vault,
                 "COMPLETED", trade["grade"], reason,
                 json.dumps(detail), key))
            trade["id"] = cur.lastrowid
            self.farm.db.executemany(
                "INSERT INTO arb_legs(trade_id,ts,venue,side,product,"
                "price,quantity,fee,amount,fee_preset,reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [(trade["id"], l["ts"], l["venue"], l["side"],
                  l["product"], l["price"], l["quantity"], l["fee"],
                  l["amount"], l["fee_preset"], l["reason"])
                 for l in legs])
            self.farm.db.commit()
        from .records import sync_arb_record
        with self.farm.lock:
            sync_arb_record(self.farm.db, trade["id"], now); self.farm.db.commit()
        self.audit("arbitrage-trade",
                   "%s %s: %s realized fake money after both venue "
                   "fees and slippage%s. Separate price-gap money."
                   % (row["product"], row["direction"],
                      self._arb_money_text(net),
                      ", $%.2f swept to its vault" % vault if vault
                      else ""),
                   {k: v for k, v in trade.items() if k != "legs"},
                   book=ARB_BOOK)
        return trade

    def _arb_learned(self, cfg, budget, now):
        """Records Keepers before the next gap: finished gap records
        shrink this scan's money and raise its margin; no record,
        no invented correction. Slippage stays an execution-cost
        allowance charged to fills, not a size cap."""
        try:
            from .learning import record_evidence
            learned = record_evidence(self.farm, {"lane": "price_gaps"}, now)
        except Exception:
            return cfg, budget
        cfg = dict(cfg, margin_pct=float(cfg.get("margin_pct") or 0)
                   + 100 * learned["extra_edge"],
                   learning_trail=learned.get("trail"))
        return cfg, float(budget or 0) * learned["factor"]

    def arbitrage_scan(self, now=None, progress=None):
        """your manual check: all ten coins, every place.

        Executable depth, each place's own taker fee, slippage and
        a strict margin, through the same code the automated cycle
        runs. Detection only, as the page says: nothing is bought
        here, and one place failing no longer kills the check."""
        now = time.time() if now is None else now
        self._raise_if_stopped("The arbitrage scan")
        missing = self.missing(arb=True)
        if missing:
            raise ValueError("Still needed: " + ", ".join(missing) + ".")
        cfg = self.settings()
        budget = self.arbitrage_balance()["budget"] or 0.0
        cfg, budget = self._arb_learned(cfg, budget, now)
        rows, errors, stopped_venues = [], [], set()
        stats = {"attempts": 0}
        for i, (coin, pair) in enumerate(COINS):
            self._raise_if_stopped("The arbitrage scan")
            if progress:
                progress("Checking the books for %s (%d of %d)."
                         % (coin, i + 1, len(COINS)), i, len(COINS))
            books, _done = self._arb_books(coin, pair, now, errors,
                                           stopped_venues, stats)
            if len(books) < 2 or budget < ARB_MIN_NOTIONAL:
                continue
            row = self._arb_best(coin, books, budget, cfg, now)
            if row:
                rows.append(self._record_arb_scan(row))
        found = [r for r in rows if r["executable"]]
        self.audit("arbitrage-scan",
                   "Checked %d coins across the places that answered: "
                   "%d clear both venue fees, slippage and margin. "
                   "Separate fake money, no legs placed."
                   % (len(rows), len(found)),
                   {"errors": errors, "requests": stats["attempts"]},
                   book=ARB_BOOK)
        return rows

    def arbitrage_cycle(self, now=None, deadline=None):
        """One automated price-gap check, built for a recording minute.

        Every call checks the next ARB_COINS_PER_CYCLE coins in a
        saved rotation (all ten in five calls), real USD books in
        every place that answers, and saves a row a coin judged --
        including the best real gap's exact net after fees when
        nothing clears, which is the ordinary result and is said
        plainly, never dressed up as activity. ``deadline`` is the
        minute's real monotonic end, the same clock
        continuous_poll takes: no fetch starts that would obviously
        blow it, an unfinished coin leads the next call, and a
        place that fails or asks us to slow down is recorded and
        left alone, never retried and never allowed to kill the
        other places. Emergency Stop means no scan and no trade.

        A gap that truly clears both venue taker fees, the slippage
        allowance and the safety margin, strictly, takes both fake
        legs at once from the separate price-gap money (see
        arbitrage_balance for the pre-positioned halves). Clearing
        coins are worked best first against what is left of this
        cycle's working money, re-priced at that size on the books
        already fetched, so the same dollars are never spent twice
        in one cycle; no gap is forced and a check trades at most
        once. The return is heartbeat-ready: checked, best, trades,
        errors, requests, counts and one plain text line."""
        now = time.time() if now is None else now
        rotation = int(self._setting_number("spot_arb_rotation")) \
            % len(COINS)

        def finish(text, **kw):
            out = {"ran": False, "stopped": False, "ts": now,
                    "checked": 0, "attempted": 0, "coins": [],
                    "rows": [], "best": None, "trades": [],
                    "skipped": [], "errors": [], "requests": 0,
                    "rotation": rotation, "text": text,
                    "reason": text, "detail": text,
                    "balance": self.arbitrage_balance()}
            out.update(kw)
            out["counts"] = {"checked": out["checked"],
                             "trades": len(out["trades"]),
                             "errors": len(out["errors"]),
                             "requests": out["requests"],
                             "clearing": sum(r["executable"]
                                             for r in out["rows"])}
            return out

        if self.is_stopped():
            return finish(STOP_TEXT + " Price gaps did not run and "
                          "no requests were made.", stopped=True)
        missing = self.missing(arb=True)
        if missing:
            return finish("Price gaps did not run. Still needed: "
                          + ", ".join(missing) + ".")
        cfg = self.settings()
        budget = self.arbitrage_balance()["budget"] or 0.0
        cfg, budget = self._arb_learned(cfg, budget, now)
        if budget < ARB_MIN_NOTIONAL:
            return finish(
                "Price gaps did not run: the separate fake money "
                "leaves %s to work with, under the $%.0f minimum a "
                "leg. No requests were made."
                % (self._arb_money_text(budget), ARB_MIN_NOTIONAL))
        selected = [COINS[(rotation + i) % len(COINS)]
                    for i in range(ARB_COINS_PER_CYCLE)]
        errors, rows, books_by, stopped_venues = [], [], {}, set()
        stats = {"attempts": 0}
        before = (sum(self.get.requests.values())
                  if isinstance(getattr(self.get, "requests", None), dict)
                  else None)
        completed, deadline_hit, stopped = 0, False, False
        for coin, pair in selected:
            if self.is_stopped():
                stopped = True
                break
            books, done = self._arb_books(coin, pair, now, errors,
                                          stopped_venues, stats,
                                          deadline=deadline)
            if not done:
                deadline_hit = True
                break
            completed += 1
            if len(books) < 2:
                errors.append("%s: fewer than two places answered, so "
                              "no gap could be judged" % coin)
                continue
            row = self._arb_best(coin, books, budget, cfg, now)
            if not row:
                errors.append("%s: no size met the $%.0f minimum a leg "
                              "on the books that answered"
                              % (coin, ARB_MIN_NOTIONAL))
                continue
            rows.append(self._record_arb_scan(row))
            books_by[row["product"]] = books
        if completed:
            rotation = (rotation + completed) % len(COINS)
            self.farm.set_setting("spot_arb_rotation", str(rotation))
        trades, skipped = [], []
        if rows and not stopped and not self.is_stopped():
            remaining = budget
            slip = cfg["slippage_pct"] / 100
            for row in sorted((r for r in rows if r["executable"]),
                              key=lambda r: -r["net_after_slippage"]):
                if self.farm.one("SELECT id FROM arb_trades "
                                 "WHERE scan_id=?", (row["scan_id"],)):
                    skipped.append("%s: that check already traded, so "
                                   "it was not traded again"
                                   % row["product"])
                    continue
                if remaining < ARB_MIN_NOTIONAL:
                    skipped.append("%s: this cycle's price-gap money "
                                   "is already working, so the same "
                                   "dollars were not spent twice"
                                   % row["product"])
                    continue
                trade_row = row
                if row["buy_cost"] * (1 + slip) > remaining + 1e-9:
                    trade_row = self._arb_direction(
                        row["product"].split("-")[0],
                        ARB_VENUE_BY_NAME[row["buy_venue"]],
                        ARB_VENUE_BY_NAME[row["sell_venue"]],
                        books_by[row["product"]], remaining, cfg, now)
                    if not trade_row or not trade_row["executable"]:
                        skipped.append(
                            "%s: at the money left this cycle the gap "
                            "no longer clears fees, slippage and "
                            "margin, so nothing was forced"
                            % row["product"])
                        continue
                    trade_row["scan_id"] = row["scan_id"]
                trade = self._arb_trade(trade_row, now, cfg)
                if trade:
                    trades.append(trade)
                    remaining -= trade["buy_cost"]
        elif rows and (stopped or self.is_stopped()):
            stopped = True
        clearing = [r for r in rows if r["executable"]]
        best = (max(clearing, key=lambda r: r["net_after_slippage"])
                if clearing else
                max(rows, key=lambda r: (r["net_pct"], r["net"]))
                if rows else None)
        requests = (sum(self.get.requests.values()) - before
                    if before is not None else stats["attempts"])
        if stopped:
            text = (STOP_TEXT + " Price gaps stopped with %d coin(s) "
                    "checked; no fake trade was placed." % len(rows))
        elif not rows and deadline_hit:
            text = ("Price gaps: this minute had no room to finish a "
                    "coin, so nothing was judged on half its places "
                    "and the same coin leads next time.")
        elif not rows:
            text = ("Price gaps: no coin could be judged this check. "
                    + ("; ".join(errors) if errors else ""))
        else:
            text = ("Price gaps: checked %d coin(s) (%s). Best real "
                    "gap %s, %s: %s after both venue fees on $%.2f "
                    "(%+.3f%%), against $%.2f slippage allowance and "
                    "$%.2f safety margin. %s"
                    % (len(rows),
                       ", ".join(r["product"] for r in rows),
                       best["product"], best["direction"],
                       self._arb_money_text(best["net"]),
                       best["buy_cost"], best["net_pct"],
                       best["slippage_allowance"],
                       best["safety_margin"],
                       ("%d fake trade(s) placed, %s realized after "
                        "fees and slippage."
                        % (len(trades), self._arb_money_text(
                            sum(t["net"] for t in trades)))
                        if trades else
                        "Nothing cleared, so no fake trade was forced."
                        if not clearing else
                        "No fake trade was placed: "
                        + "; ".join(skipped) + ".")))
            if deadline_hit:
                text += (" The minute ran out before the next coin, "
                         "so it leads next time.")
            if errors:
                text += " " + "; ".join(errors) + "."
        if stats["attempts"]:
            self.audit("arbitrage-cycle", text,
                       {"checked": len(rows), "errors": errors,
                        "skipped": skipped, "requests": requests,
                        "trades": [t["id"] for t in trades],
                        "best": ({k: best[k] for k in
                                  ("product", "direction", "net",
                                   "net_pct", "executable", "scan_id")}
                                 if best else None)},
                       book=ARB_BOOK)
        return finish(text, ran=bool(stats["attempts"]),
                      stopped=stopped, checked=len(rows),
                      attempted=completed,
                      coins=[r["product"] for r in rows], rows=rows,
                      best=best, trades=trades, skipped=skipped,
                      errors=errors, requests=requests,
                      rotation=rotation,
                      balance=self.arbitrage_balance())

    def latest_arbitrage(self):
        # This lane's coins only. The same table also saves the
        # local Kalshi Yes+No scan at the same minute, and a
        # one-pair Kalshi net beside a coin pot's net would pose
        # as the best coin gap for no reason but its size.
        coins = [c + "-USD" for c, _pair in COINS]
        marks = ",".join("?" * len(coins))
        last = self.farm.one(
            "SELECT MAX(ts) ts FROM arb_scans WHERE product IN (%s)"
            % marks, coins)
        if not last or last["ts"] is None:
            return []
        return self.farm.q(
            "SELECT * FROM arb_scans WHERE ts=? AND product IN (%s) "
            "ORDER BY executable DESC, net DESC" % marks,
            [last["ts"]] + coins)

    def status_text(self):
        scans, b, arb = self.latest_scans(), self.balance(), \
            self.latest_arbitrage()
        gap = self.arbitrage_balance()
        return ("Spot paper: %s. %d coins in the last scan, %d pass; "
                "%d open campaigns, $%.2f realised, $%.2f fees, $%.2f "
                "untouched vault. Price gaps run by themselves every "
                "minute, %d coins at a time in rotation, on separate "
                "fake money: %d coins in the last check, %d clear both "
                "fees, slippage and margin, %d fake trades finished "
                "(%s realised). Live is disabled until the four gates "
                "are earned."
                % ("no numbers typed yet" if b["available"] is None
                   else "$%.2f free" % b["available"], len(scans),
                   sum(r["passed"] for r in scans), b["open"],
                   b["realized"], b["fees"], b["vault"],
                   ARB_COINS_PER_CYCLE, len(arb),
                   sum(r["executable"] for r in arb), gap["trades"],
                   self._arb_money_text(gap["realized"])))
