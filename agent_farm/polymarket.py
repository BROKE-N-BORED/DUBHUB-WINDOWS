"""Polymarket public-data lane for DUBHUB. Paper money only.

This module reads Polymarket's public market data, saves what it saw,
and runs one honest paper strategy: crypto threshold markets (a
coin dipping to / reaching a price, or closing above / below one)
judged against a no-drift lognormal model fed by the coin lane's own
saved spot and 60 closed daily bars. Clean is never a buy. A trade
needs a fresh spot, a verified per-market fee, a tight real book,
at least 4 cents of edge after fees, a model probability inside
12-88% (the tails are where a lognormal lies), and edge that stays
above zero with volatility moved 20% either way, and an end
inside the final 12-24 hours: no multi-day binary hold by
default, and no market banned either, because every daily or
weekly market is judged again when it reaches that window.
Money comes from
the one main fake allowance through independent Risk and the one
shared risk allocator (risk.py), evidence-sized (unproven 75%), as a
dynamic_picks row in the polymarket book -- never a second balance,
never double-counted, one open trade a coin. The fill is the next
cycle's real order book, rejudged from scratch: if the edge is gone
at the fill book, nothing fills. Planned exits are automatic
(settlement, or a full sale into a 97c-or-better bid); kill stays
emergency/manual only. No account, no key, no wallet, and no code
path that places a real order. Same-market Yes+No is not an
arbitrage here: the two asks sum to one dollar plus the spread, and
a neg-risk group is never traded from a partial page.

Official sources checked 2026-12-16:

* Gamma list markets (updated 2026-12-16 on the page):
  https://docs.polymarket.com/api-reference/markets/list-markets
  GET https://gamma-api.polymarket.com/markets -- a bare JSON array.
  outcomes, outcomePrices and clobTokenIds are JSON lists stored as
  strings; newer markets can also carry positionIds and a version.
  Each market carries bestBid, bestAsk, spread, liquidity, volume,
  volume24hr, endDate, acceptingOrders, enableOrderBook,
  feesEnabled and feeSchedule (exponent, rate, takerOnly, rebateRate).
* CLOB order book:
  https://docs.polymarket.com/api-reference/market-data/get-order-book
  GET https://clob.polymarket.com/book?token_id=... -- bids, asks,
  min_order_size, tick_size, neg_risk, last_trade_price, timestamp.
* Market details (identifiers, status, fees, tick size):
  https://docs.polymarket.com/market-data/market-details#trading-fees
* Rate limits (IP-based, sliding windows; over-limit requests are
  throttled/queued rather than immediately rejected):
  https://docs.polymarket.com/api-reference/rate-limits
  Gamma general 4,000/10s, /markets 300/10s, /events 500/10s,
  /public-search 350/10s; CLOB general 9,000/10s, /book 1,500/10s,
  /books 500/10s, /price 1,500/10s. DUBHUB runs far under all of
  these on purpose: one shared IP, a minute-based watcher, and the
  Kalshi 429 lesson all argue for slow and boring.
* Fees: https://docs.polymarket.com/trading/fees
  Makers are never charged; only takers pay, in USDC, symmetric
  around 50%, rounded to 5 decimals, smallest fee 0.00001 USDC.
  Published taker rates by category: 0.05 for BTC 5/15-minute
  up/down, sports, finance, tech, election politics, combos and
  other/general; 0.01 for other crypto, other politics, economics,
  culture, weather and mentions; geopolitics fee-free. The page's
  own 100-share table is exactly shares * rate * p * (1 - p)
  (100 at 50c and 0.05 is $1.25). Fees are configured per market,
  so this module reads each market's own feeSchedule and never
  guesses a category rate: a missing schedule, or an exponent this
  code has not verified, means the fee is unknown (None), and
  unknown fees mean no trade. These are Polymarket.com
  (global) numbers; Polymarket US is a separate exchange with its
  own schedule and is not read here.

Rate-limit behaviour, same house rules as Kalshi: every request is
counted in a persisted ledger before the network is touched, starts
are spaced and budgeted across processes sharing the database, and
nothing is ever retried inline. A 429 (or a 403 block) opens a timed
Polymarket-only pause -- 5, 15, 30, then 60 minutes, or longer if
Retry-After says so -- during which zero Polymarket requests are
made to either host. There is no route around a pause. When the
pause expires the next scheduled check simply runs again; only
you turning the lane off keeps it off. Kalshi, coins, records and
learning are never touched by a Polymarket pause.

Records: module-owned tables only (polymarket_*), a separate book
name, log tables with indexes and no UNIQUE index a poll could crash
on, in the shape the Records Keeper already cleans and counts. The
keeper's table lists live in records.py; adding polymarket_snapshots
there is an integration-slice choice, not done from here.
"""
from .timeutil import format_time as _local_time, local_datetime
import http.client
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from . import https_ctx
from .trading import PublicDataError, fnum, http_get_json, iso, parse_iso

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
LANE = "polymarket"
BOOK = "polymarket-paper"
# Far under the published limits above (tightest we touch is Gamma
# /markets at 300 requests / 10 seconds). One poll is one markets
# page plus a few books; a five-minute watcher spends about 48 an
# hour at the defaults, inside the 120 ceiling with room for a
# manual refresh. The caps exist so a bug or a second process can
# never turn a slow lane into a burst on a shared IP.
REQUEST_INTERVAL = 2.0
BUDGETS = ((60, 8), (600, 30), (3600, 120))
# One get() may make this many network attempts when the failure
# is a transient transport error (a reset, a timeout, a reply cut
# short). Every attempt is reserved, paced and ledgered like any
# other request, and a retry starts only when _reserve's own
# projection says it fits the check's deadline and budget -- when
# it does not, that refusal is the answer and ends the call. A
# 429 or 403 is never retried: it opens the timed pause at once.
# The count comes from XP's record (2026-12-24): 23 of 122
# discovery pages failed that day, nearly all resets and stalls
# on a machine sitting idle, and one failure ended the whole
# check; three attempts at that rate leave a page failing well
# under one time in a hundred.
GET_ATTEMPTS = 3
COOLDOWNS = (300, 900, 1800, 3600)   # 5, 15, 30, then 60 minutes
STREAK_RESET_SECONDS = 7200          # two clean hours clear a streak
POLL_SECONDS = 300
STALE_SECONDS = 900
CALL_SECONDS = 6.0        # pacing + reply, for deadline projection
DEFAULT_MARKET_LIMIT = 100   # one Gamma request returns up to
# this many markets, so the wider page costs no extra requests;
# book fetches stay capped by DEFAULT_BOOKS and the request budget
DEFAULT_BOOKS = 3
DEFAULT_MAX_REQUESTS = 6  # closed check/pages/books, a bounded cycle
# The timing fit (Joshua, 2026-12-19): the numbers above were set
# from guesses about a healthy connection, and on Joshua's PC the
# markets page alone takes 12-14 seconds, so a cycle planned
# around a 6-second call and one 100-market page kept dying on
# the page. The lane now times every request it already makes
# (polymarket_timings -- never an extra request; a 429 is a hard
# stop and extra traffic is how you earn one), records every
# cycle's start, finish and gap since the last completed check
# (polymarket_cycles), and a worker derives the working numbers
# from that record: the per-class call time the deadline
# projection uses, the pacing between request starts, the page
# size discovery is fetched in, and how many requests a cycle
# may plan inside the window it is actually offered. Every
# derived value is written to polymarket_timing_params with the
# measurements behind it and its before/after in
# polymarket_timing_fit, and re-derives as new timings land, so
# the fit follows the machine in both directions. CALL_SECONDS,
# REQUEST_INTERVAL, DEFAULT_MARKET_LIMIT and
# DEFAULT_MAX_REQUESTS stay as the priors -- the starting values
# until the record says otherwise. Derivation needs a real
# record first: at least TIMING_MIN_ROWS timed requests with at
# least TIMING_MIN_OK of them ok, inside the last week.
TIMING_MIN_ROWS = 30
TIMING_MIN_OK = 10
TIMING_MIN_PAGES = 5       # ok page rows before a page size moves
TIMING_WINDOW_SECONDS = 7 * 86400.0
TIMING_REDERIVE_ROWS = 50  # new timed requests between derivations
TIMING_REDERIVE_SECONDS = 86400.0
# Clean-market bars, each with its reason, all parameters a caller
# can change: a spread wider than 10 cents on a $1 share eats any
# plausible edge before fees, and under $1,000 of liquidity a book
# is too thin to learn fills from. Everything else clean is
# structural (open, binary, priced, order book on, ends in future).
MAX_SPREAD = 0.10
MIN_LIQUIDITY = 1000.0
BOOK_DEPTH = 50           # best levels a side, like the Kalshi books
FEE_SOURCE = "https://docs.polymarket.com/trading/fees"
# The one paper strategy, pre-declared here. 60 closed daily bars
# calibrated best of the estimators checked against the saved coin
# history on 2026-12-16 (30/60/90-day close vol, EWMA, Parkinson;
# 15-day touch Brier, BTC/ETH/SOL), and the 12-88% band plus the
# volatility-robustness check are there because that same check
# showed the lognormal tails understate real crypto moves.
# v2 is the final-12-24-hour entry window below. The registry row
# is immutable and records the horizon, so trading the new window
# under v1 would have kept the old parameters on file and mixed
# two horizons into one evidence record. Old v1 registry, signal
# and trade rows are untouched; open trades are managed by lane
# and their own saved plan, never by this name.
PAPER_VARIANT = "polymarket-crypto-threshold-gbm60-v3"  # open market, no entry window
FEE_VERSION = "polymarket-per-market-taker-2026-12-16"
EDGE_BAR = 0.04            # after the market's own taker fee
PROB_BAND = (0.12, 0.88)
VOL_ROBUST = 0.20          # edge must survive vol moved this much
TRADE_MAX_SPREAD = 0.05
# The strategy gates above (EDGE_BAR, PROB_BAND, VOL_ROBUST, the
# liquidity floors, one trade per coin) are PRIORS now: the edge
# analyst (edge.py) owns them and moves them from graded evidence.
# The constants stay as the starting values and the fallback when
# nothing has been learned yet. The old TRADE_MIN_LIQUIDITY
# constant (10000.0) was removed in the v2.4.2 merge: no live gate
# ever read it (the trade path enforces the scan floor) -- the
# value's only record is edge.py's registered prior
# (trade_liquidity), which the analyst names as registered but
# never moved, there being no gate for a record to grade. The
# registry row likewise keeps the priors, as the immutable
# declared starting point, while edge_params holds the live
# learned values.


def _learned(farm, param):
    from . import edge as _edge
    value = _edge.value_for(farm, "polymarket", "main", param)
    return value


def _edge_bar(farm):
    value = _learned(farm, "edge_bar")
    return EDGE_BAR if value is None else float(value)


def _prob_band(farm):
    lo = _learned(farm, "prob_band_lo")
    hi = _learned(farm, "prob_band_hi")
    return (PROB_BAND[0] if lo is None else float(lo),
            PROB_BAND[1] if hi is None else float(hi))


def _vol_robust(farm):
    value = _learned(farm, "vol_robust")
    return VOL_ROBUST if value is None else float(value)


def _scan_liquidity(farm):
    value = _learned(farm, "scan_liquidity")
    return MIN_LIQUIDITY if value is None else float(value)


def _max_open_per_coin(farm):
    value = _learned(farm, "max_open_per_coin")
    return 1 if value is None else int(value)
# you, 2026-12-16: a binary ending days later is not his
# design, and the fix must not break the lane. New directional
# paper only enters in the final 12-24 hours. The 24-hour end
# is the hold limit; the 12-hour floor is kept because this
# model is daily bars and a spot that may be 15 minutes old,
# so no intraday accuracy is invented for the last hours.
# Every daily or weekly threshold market passes through the
# window and is judged again then on a fresh book -- waiting,
# not banning. An open trade keeps its 97c planned sale and
# settlement exactly as opened. There is no exact price-gap
# or arbitrage trade in this lane to exempt (see the module
# docstring: Yes+No asks sum to a dollar plus the spread).
HORIZON_DAYS = (0.5, 1.0)
SPOT_MAX_AGE = 900.0       # coin scans run every five minutes
VOL_BARS = 60
EARLY_SELL_BID = 0.97      # planned sale: lock it, skip resolution risk
CLOSED_SHADOW_SECONDS = 3600.0
ASSETS = {"bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH",
          "eth": "ETH", "solana": "SOL", "sol": "SOL", "xrp": "XRP",
          "dogecoin": "DOGE", "doge": "DOGE", "cardano": "ADA",
          "ada": "ADA", "litecoin": "LTC", "ltc": "LTC",
          "chainlink": "LINK", "link": "LINK"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS polymarket_state(
 id INTEGER PRIMARY KEY CHECK(id=1), paused_until REAL DEFAULT 0,
 streak INTEGER DEFAULT 0, last_429 REAL DEFAULT 0,
 last_check REAL, last_ok REAL, status TEXT DEFAULT '',
 detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS polymarket_requests(
 id INTEGER PRIMARY KEY, ts REAL, host TEXT, path TEXT,
 outcome TEXT DEFAULT 'attempted', detail TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS polymarket_requests_ts
 ON polymarket_requests(ts);
CREATE TABLE IF NOT EXISTS polymarket_markets(
 market_id TEXT PRIMARY KEY, condition_id TEXT, slug TEXT,
 question TEXT, category TEXT, event_slug TEXT, event_title TEXT,
 version TEXT, outcomes_json TEXT, token_ids_json TEXT,
 end_ts REAL, active INTEGER, closed INTEGER,
 accepting_orders INTEGER, enable_order_book INTEGER,
 neg_risk INTEGER, tick_size REAL, min_order_size REAL,
 fees_enabled INTEGER, fee_rate REAL, fee_exponent REAL,
 fee_taker_only INTEGER, fee_rebate_rate REAL,
 first_seen REAL, last_seen REAL);
CREATE INDEX IF NOT EXISTS polymarket_markets_end
 ON polymarket_markets(end_ts);
CREATE TABLE IF NOT EXISTS polymarket_snapshots(
 id INTEGER PRIMARY KEY, ts REAL, market_id TEXT,
 price_0 REAL, price_1 REAL, best_bid REAL, best_ask REAL,
 spread REAL, liquidity REAL, volume REAL, volume24hr REAL,
 last_trade_price REAL, clean INTEGER, score REAL,
 skip_reasons_json TEXT, source TEXT DEFAULT 'gamma');
CREATE INDEX IF NOT EXISTS polymarket_snap_market
 ON polymarket_snapshots(market_id, ts);
CREATE INDEX IF NOT EXISTS polymarket_snap_ts
 ON polymarket_snapshots(ts);
CREATE TABLE IF NOT EXISTS polymarket_orderbooks(
 id INTEGER PRIMARY KEY, ts REAL, market_id TEXT, token_id TEXT,
 outcome TEXT, book_ts REAL, bids_json TEXT, asks_json TEXT,
 best_bid REAL, best_ask REAL, tick_size REAL, min_order_size REAL,
 neg_risk INTEGER, last_trade_price REAL, hash TEXT);
CREATE INDEX IF NOT EXISTS polymarket_book_market
 ON polymarket_orderbooks(market_id, ts);
CREATE TABLE IF NOT EXISTS polymarket_shadow(
 id INTEGER PRIMARY KEY, market_id TEXT, day_ts REAL, ts REAL,
 variant_id TEXT, state TEXT DEFAULT 'watching',
 price_0 REAL, best_bid REAL, best_ask REAL, spread REAL,
 fee_rate REAL, reason TEXT, outcome REAL, brier REAL,
 graded_ts REAL, UNIQUE(market_id, day_ts));
CREATE TABLE IF NOT EXISTS polymarket_meta(
 key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS polymarket_signals(
 id INTEGER PRIMARY KEY, ts REAL, market_id TEXT, variant_id TEXT,
 state TEXT, side TEXT, outcome TEXT, token_id TEXT, question TEXT,
 asset TEXT, kind TEXT, strike REAL, end_ts REAL, spot REAL,
 spot_ts REAL, vol_daily REAL, model_prob REAL, decision_price REAL,
 edge REAL, fee_rate REAL, fee_exponent REAL, book_id INTEGER,
 numbers TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS polymarket_signals_market
 ON polymarket_signals(market_id, ts);
CREATE TABLE IF NOT EXISTS polymarket_candidates(
 market_id TEXT PRIMARY KEY, ts REAL, question TEXT, side TEXT,
 model_prob REAL, ask REAL, edge REAL, verdict TEXT, reason TEXT,
 numbers TEXT);
"""

# The timing record: kept out of SCHEMA above and ensured on
# every startup, because SCHEMA only runs on a fresh database --
# a database that already has its polymarket tables would never
# grow these. CREATE IF NOT EXISTS makes the ensure free to run.
TIMING_SCHEMA = """
CREATE TABLE IF NOT EXISTS polymarket_timings(
 id INTEGER PRIMARY KEY, ledger_id INTEGER, ts REAL, host TEXT,
 path_class TEXT, bytes INTEGER, duration_s REAL, ttfb_s REAL,
 body_s REAL, items INTEGER, outcome TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS polymarket_timings_ts
 ON polymarket_timings(ts);
CREATE TABLE IF NOT EXISTS polymarket_cycles(
 id INTEGER PRIMARY KEY, started_ts REAL, finished_ts REAL,
 kind TEXT DEFAULT 'full', ok INTEGER DEFAULT 0, status TEXT,
 requests INTEGER DEFAULT 0, window_s REAL, gap_s REAL);
CREATE INDEX IF NOT EXISTS polymarket_cycles_started
 ON polymarket_cycles(started_ts);
CREATE TABLE IF NOT EXISTS polymarket_timing_params(
 param TEXT PRIMARY KEY, value REAL, updated_ts REAL,
 samples INTEGER DEFAULT 0, evidence TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS polymarket_timing_fit(
 id INTEGER PRIMARY KEY, ts REAL, param TEXT, before REAL,
 after REAL, samples INTEGER DEFAULT 0, evidence TEXT DEFAULT '');
"""


# Aggregate indexes (v2.4.7, audit §2.6): the candidate-history
# table had NO index at all, so the edge analyst's collector
# (ORDER BY ts over the whole table) and every grouped refusal
# count ran a full scan plus a temp B-tree -- proven with EXPLAIN
# QUERY PLAN on the 2026-12-18 database copy (23,682 rows there;
# the live table is far larger). Ensured on every startup like
# the timing schema, because SCHEMA only runs on a fresh
# database; the table itself is created lazily, so each statement
# runs only when the table exists.
INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS polymarket_candidate_history_ts
 ON polymarket_candidate_history(ts);
CREATE INDEX IF NOT EXISTS polymarket_candidate_history_market
 ON polymarket_candidate_history(market_id, ts);
"""


def _ensure_index_schema(farm):
    have = farm.db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name='polymarket_candidate_history'").fetchone()[0]
    if not have:
        return
    for statement in INDEX_SCHEMA.split(";"):
        if statement.strip():
            farm.db.execute(statement)


def _ensure_timing_schema(farm):
    for statement in TIMING_SCHEMA.split(";"):
        if statement.strip():
            farm.db.execute(statement)

# The one shadow record this slice writes: the market's own price on
# a clean market, once a day, graded against the real result if the
# market is later seen closed and decided. That is calibration
# evidence (does the price mean what it says?), not a strategy, not
# a pick and not an entry. A future strategy must beat this baseline
# out of sample before the proof gate even looks at it.
SHADOW_VARIANT = "polymarket-market-price-baseline-v1"


def ensure_schema(farm):
    with farm.lock:
        have = farm.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name LIKE 'polymarket_%'").fetchone()[0]
        was = farm.db.in_transaction
        if have < 9:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    farm.db.execute(statement)
        _ensure_timing_schema(farm)
        _ensure_index_schema(farm)
        farm.db.execute(
            "INSERT OR IGNORE INTO polymarket_state(id) VALUES(1)")
        if not was:
            farm.db.commit()


def _json_list(value):
    """Gamma stores lists as JSON strings; newer fields are real
    lists. Either way out comes a list, or [] for anything else."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            out = json.loads(value)
        except ValueError:
            return []
        return out if isinstance(out, list) else []
    return []


def _bool(value):
    return None if value is None else (1 if value else 0)


def taker_fee(shares, price, rate, exponent=1.0):
    """Official taker fee in dollars, or None when honestly unknown.

    shares * rate * p * (1 - p), rounded to 5 decimals, under
    0.00001 rounds to zero (docs.polymarket.com/trading/fees, whose
    100-share table this reproduces exactly). A missing rate is
    unknown, never zero; an exponent other than 1 is a schedule
    this code has not verified against the official table, so it
    is unknown too rather than guessed.
    """
    shares, price, rate = fnum(shares), fnum(price), fnum(rate)
    if shares is None or price is None or rate is None:
        return None
    if exponent is not None and fnum(exponent) != 1.0:
        return None
    if not 0.0 <= price <= 1.0 or shares < 0 or rate < 0:
        return None
    fee = round(shares * rate * price * (1.0 - price), 5)
    return fee if fee >= 0.00001 else 0.0


def parse_market(m):
    """One Gamma market -> the flat row this lane saves and ranks.

    Pure, so tests and the scanner share it. Prices stay price_0 /
    price_1 because outcomes are not always Yes/No (a sports market
    names the teams); the tab summary adds yes/no aliases beside
    the real outcome names.
    """
    if not isinstance(m, dict):
        return None
    market_id = str(m.get("id") or "").strip()
    if not market_id:
        return None
    outcomes = [str(x) for x in _json_list(m.get("outcomes"))]
    prices = [fnum(x) for x in _json_list(m.get("outcomePrices"))]
    version = str(m.get("version") or "")
    clob = [str(x) for x in _json_list(m.get("clobTokenIds")) if x]
    position = [str(x) for x in _json_list(m.get("positionIds")) if x]
    # Official market-details: select the trading identifier by
    # market version. A V2 market's position IDs win; anything else
    # keeps its CLOB token IDs, with the other list as the fallback
    # so a market carrying only one kind is still readable.
    if "v2" in version.lower() or version.strip() == "2":
        tokens = position or clob
    else:
        tokens = clob or position
    events = m.get("events") if isinstance(m.get("events"), list) else []
    event = events[0] if events and isinstance(events[0], dict) else {}
    schedule = m.get("feeSchedule") \
        if isinstance(m.get("feeSchedule"), dict) else {}
    fees_enabled = _bool(m.get("feesEnabled"))
    rate = fnum(schedule.get("rate"))
    if fees_enabled == 0:
        rate = 0.0        # fee-free is a stated fact, not a guess
    bid, ask = fnum(m.get("bestBid")), fnum(m.get("bestAsk"))
    spread = fnum(m.get("spread"))
    if spread is None and bid is not None and ask is not None:
        spread = ask - bid
    return {
        "market_id": market_id,
        "condition_id": str(m.get("conditionId") or ""),
        "slug": str(m.get("slug") or ""),
        "question": str(m.get("question") or ""),
        "category": str(m.get("category") or event.get("category")
                        or ""),
        "event_slug": str(event.get("slug") or ""),
        "event_title": str(event.get("title") or ""),
        "version": version,
        "outcomes": outcomes, "token_ids": tokens,
        "end_ts": parse_iso(m.get("endDate") or m.get("endDateIso")),
        "active": _bool(m.get("active")),
        "closed": _bool(m.get("closed")),
        "accepting_orders": _bool(m.get("acceptingOrders")),
        "enable_order_book": _bool(m.get("enableOrderBook")),
        "neg_risk": _bool(m.get("negRisk", event.get("negRisk"))),
        "tick_size": fnum(m.get("orderPriceMinTickSize")),
        "min_order_size": fnum(m.get("orderMinSize")),
        "fees_enabled": fees_enabled, "fee_rate": rate,
        "fee_exponent": fnum(schedule.get("exponent")),
        "fee_taker_only": _bool(schedule.get("takerOnly")),
        "fee_rebate_rate": fnum(schedule.get("rebateRate")),
        "price_0": prices[0] if len(prices) > 0 else None,
        "price_1": prices[1] if len(prices) > 1 else None,
        "best_bid": bid, "best_ask": ask, "spread": spread,
        "liquidity": fnum(m.get("liquidityNum", m.get("liquidity"))),
        "volume": fnum(m.get("volumeNum", m.get("volume"))),
        "volume24hr": fnum(m.get("volume24hr")),
        "last_trade_price": fnum(m.get("lastTradePrice")),
    }


def judge_market(row, now, max_spread=MAX_SPREAD,
                 min_liquidity=MIN_LIQUIDITY):
    """(clean, score, skip reasons) for one parsed market.

    The score only orders clean markets for watching: tight spread
    first, then real liquidity and 24-hour volume, on log scales so
    one giant market cannot bury every tight book. It is not an
    edge, a probability or a recommendation, and the tab must not
    present it as one.
    """
    reasons = []
    if row.get("closed"):
        reasons.append("closed")
    if row.get("active") == 0:
        reasons.append("not active")
    if row.get("accepting_orders") == 0:
        reasons.append("not accepting orders")
    if row.get("enable_order_book") == 0:
        reasons.append("no order book")
    if len(row.get("outcomes") or []) != 2:
        reasons.append("not a two-outcome market")
    if len(row.get("token_ids") or []) != 2:
        reasons.append("missing outcome token IDs")
    p0, p1 = row.get("price_0"), row.get("price_1")
    if p0 is None or p1 is None or not (0 <= p0 <= 1 and 0 <= p1 <= 1):
        reasons.append("missing or impossible prices")
    if row.get("end_ts") is None:
        reasons.append("no end time")
    elif row["end_ts"] <= now:
        reasons.append("end time already passed")
    bid, ask, spread = (row.get("best_bid"), row.get("best_ask"),
                        row.get("spread"))
    if bid is None or ask is None:
        reasons.append("no best bid/ask")
    elif ask < bid:
        reasons.append("crossed book (ask below bid)")
    if spread is None:
        if bid is not None and ask is not None:
            reasons.append("no spread")
    # Spread/liquidity rank watching; real ask, depth, fees and
    # minimum order judge a trade, no fixed bans.
    if row.get("fee_rate") is None:
        reasons.append("fee schedule unknown")
    elif taker_fee(100, 0.5, row["fee_rate"],
                   row.get("fee_exponent")) is None:
        reasons.append("fee schedule not verified (exponent %s)"
                       % row.get("fee_exponent"))
    score = None
    if not reasons:
        score = round(
            -100.0 * (spread or 0.0)
            + math.log10(1.0 + (row.get("liquidity") or 0.0))
            + 0.5 * math.log10(1.0 + (row.get("volume24hr") or 0.0)), 6)
    return (not reasons), score, reasons


def scan_markets(rows, now, **bars):
    """Rank parsed markets: clean best-first, skipped with reasons."""
    clean, skipped = [], []
    for row in rows or []:
        if not row:
            continue
        ok, score, reasons = judge_market(row, now, **bars)
        judged = dict(row, clean=ok, score=score, skip_reasons=reasons)
        (clean if ok else skipped).append(judged)
    clean.sort(key=lambda r: (-(r["score"] or 0.0),
                              r.get("end_ts") or 0.0, r["market_id"]))
    skipped.sort(key=lambda r: r["market_id"])
    return clean, skipped


def parse_orderbook(data, depth=BOOK_DEPTH):
    """One CLOB /book reply -> sorted levels and the best prices.

    Levels are re-sorted here rather than trusted: bids high to
    low, asks low to high, impossible levels dropped, best `depth`
    a side kept. The book timestamp may be seconds or milliseconds;
    either way out comes epoch seconds.
    """
    if not isinstance(data, dict):
        return None

    def levels(name, reverse):
        out = []
        for level in data.get(name) or []:
            if not isinstance(level, dict):
                continue
            price, size = fnum(level.get("price")), fnum(level.get("size"))
            if price is not None and size is not None \
                    and 0 <= price <= 1 and size > 0:
                out.append([price, size])
        out.sort(key=lambda x: x[0], reverse=reverse)
        return out[:max(0, int(depth))]

    bids, asks = levels("bids", True), levels("asks", False)
    ts = fnum(data.get("timestamp"))
    if ts and ts > 10_000_000_000:      # milliseconds, not seconds
        ts /= 1000.0
    return {
        "condition_id": str(data.get("market") or ""),
        "token_id": str(data.get("asset_id") or ""),
        "book_ts": ts, "bids": bids, "asks": asks,
        "best_bid": bids[0][0] if bids else None,
        "best_ask": asks[0][0] if asks else None,
        "tick_size": fnum(data.get("tick_size")),
        "min_order_size": fnum(data.get("min_order_size")),
        "neg_risk": _bool(data.get("neg_risk")),
        "last_trade_price": fnum(data.get("last_trade_price")),
        "hash": str(data.get("hash") or ""),
    }


# -- the crypto threshold model (pure) -----------------------------------
_AMOUNT = (r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
           r"(k|m|thousand|million)?\b")
_PATTERNS = (
    ("above", r"\b(?:close |be |finish )?above " + _AMOUNT + r" on\b"),
    ("below", r"\b(?:close |be |finish )?below " + _AMOUNT + r" on\b"),
    ("touch_down", r"\b(?:dip|fall|drop|sink)(?:s|ped)? (?:to|below) "
     + _AMOUNT),
    ("touch_up", r"\b(?:reach(?:es)?|rise|climb|rally) (?:to |above )?"
     + _AMOUNT),
    ("touch", r"\b(?:hit|touch)(?:s|es)? " + _AMOUNT),
)
_NOT_PRICE = ("dominance", "market cap", "volume", "etf", "treasury",
              "all-time", "all time", "inflation", "%")


def parse_crypto_market(question):
    """(asset, kind, strike) for a coin threshold question, or None.

    Deliberately narrow: only wordings whose meaning is exact --
    dipping to / reaching / hitting a price before the end (a touch),
    or being above / below one on a named day (terminal). Anything
    else (up or down today, dominance, market cap, a tweet count)
    is not modelled and never traded.
    """
    text = str(question or "")
    low = text.lower()
    if any(w in low for w in _NOT_PRICE):
        return None
    asset = None
    for name in sorted(ASSETS, key=len, reverse=True):
        if re.search(r"\b%s\b" % name, low):
            asset = ASSETS[name]
            break
    if not asset:
        return None
    for kind, pattern in _PATTERNS:
        m = re.search(pattern, low)
        if not m:
            continue
        strike = float(m.group(1).replace(",", ""))
        unit = m.group(2) or ""
        strike *= {"k": 1e3, "thousand": 1e3,
                   "m": 1e6, "million": 1e6}.get(unit, 1.0)
        if strike > 0:
            return {"asset": asset, "kind": kind, "strike": strike}
    return None


def horizon_reason(days):
    """Only a closed/unknown market is a time refusal (Joshua,
    2026-12-17). Fresh spot/book, fees, robustness and Risk judge."""
    return None if days and days > 0 else "market is closed or its end is unknown"


def _cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def model_probability(kind, spot, strike, vol_daily, days):
    """No-drift lognormal probability the Yes side happens.

    Spot is a martingale (log drift -sigma^2/2, no trend claimed).
    Touch uses the reflection-principle barrier formula; above /
    below on a day is the terminal distribution. None for anything
    the numbers cannot honestly price.
    """
    if not spot or not strike or not vol_daily or not days \
            or min(spot, strike, vol_daily, days) <= 0:
        return None
    b = math.log(strike / spot)
    mu = -0.5 * vol_daily ** 2
    sd = vol_daily * math.sqrt(days)
    if kind in ("above", "below"):
        above = _cdf((mu * days - b) / sd)
        return above if kind == "above" else 1.0 - above
    if b == 0:
        return 1.0
    weight = math.exp(2.0 * mu * b / vol_daily ** 2)
    if b < 0:      # a barrier underneath
        return max(0.0, min(1.0, _cdf((b - mu * days) / sd)
                            + weight * _cdf((b + mu * days) / sd)))
    return max(0.0, min(1.0, _cdf((-b + mu * days) / sd)
                        + weight * _cdf((-b - mu * days) / sd)))


class TimedJsonGetter:
    """The lane's default getter: the same single request
    trading.http_get_json makes, with the stopwatch left on.

    It exists so the timing record can carry the reply's size
    and the split between waiting for the first byte and
    reading the body -- the split that shows a stall (a page
    that arrives 96% and then hangs reads as a long body time
    on a healthy first byte). It makes no request http_get_json
    would not make, and adds none. last_timing is reset at the
    start of every call and filled only when a reply actually
    arrives, so a failed request records no size.
    """

    def __init__(self):
        self.last_timing = None

    def __call__(self, url, timeout=15):
        self.last_timing = None
        req = urllib.request.Request(url, headers={
            "User-Agent": "Agent-Farm/1.3 (read-only public data)",
            "Accept": "application/json"})
        started = time.monotonic()
        # The timeout is the request's WHOLE budget, not just a
        # socket inactivity bound (v2.4.2 merge, on the live XP
        # evidence): urlopen's timeout alone lets a slow-drip
        # body hold read() for minutes -- the page that arrived
        # 96% and then hung -- because every drip restarts the
        # inactivity clock. The body is therefore read in chunks
        # against a hard end time, and a reply that has not
        # finished inside its budget is cut: the request fails
        # as a network error and the check ends on time instead
        # of the lane's last success freezing for hours behind
        # one stalled page.
        end = started + max(0.1, float(timeout))
        with https_ctx.urlopen(
                req, timeout=min(float(timeout), 15.0)) as r:
            ttfb = time.monotonic() - started
            chunks = []
            while True:
                if time.monotonic() >= end:
                    raise TimeoutError(
                        "Polymarket reply did not finish inside "
                        "%.1f seconds; the read was cut so the "
                        "check can end on time."
                        % float(timeout))
                chunk = r.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            body = b"".join(chunks)
            body_s = time.monotonic() - started - ttfb
        self.last_timing = {"bytes": len(body), "ttfb_s": ttfb,
                            "body_s": body_s}
        return json.loads(body.decode("utf-8"))


TIMED_GETTER = TimedJsonGetter()

_GAMMA_HOST = urllib.parse.urlparse(GAMMA_BASE).netloc
_CLOB_HOST = urllib.parse.urlparse(CLOB_BASE).netloc


def _path_class(url):
    """What kind of request a URL is, for the timing record."""
    parts = urllib.parse.urlparse(url)
    if parts.netloc == _CLOB_HOST and parts.path.startswith("/book"):
        return "book"
    if parts.netloc == _GAMMA_HOST:
        if parts.path.startswith("/tags"):
            return "tag"
        if parts.path.startswith("/markets"):
            return "markets_by_id" if "id=" in parts.query \
                else "markets_page"
    return "other"


def _percentile(values, pct):
    ordered = sorted(values)
    if not ordered:
        return None
    idx = int(math.ceil(pct / 100.0 * len(ordered))) - 1
    return ordered[max(0, min(idx, len(ordered) - 1))]


def _median(values):
    return _percentile(values, 50)


def timing_params(farm):
    """The derived timing values currently in force, by name."""
    ensure_schema(farm)
    return {r["param"]: float(r["value"]) for r in farm.q(
        "SELECT param,value FROM polymarket_timing_params")}


def _records_busy_share(farm, since, until):
    """The share of the span the records crew's storage passes
    spent working this same database, from the keeper's own
    audit rows (each storage pass records its measured seconds).
    On the slow-disk machines this lane runs on, that work is
    what shrinks the window a check is really offered: the
    venue's timings alone would plan for a window the machine
    cannot give (XP stall evidence, v2.4.2 merge). No audit
    record, no derate -- the share is measured or it is zero."""
    span = float(until) - float(since)
    if span <= 0:
        return 0.0
    try:
        rows = farm.q(
            "SELECT detail FROM records_audit "
            "WHERE kind='storage_pass' AND ts>=? AND ts<=?",
            (float(since), float(until)))
    except Exception:
        return 0.0
    busy = 0.0
    for row in rows or []:
        try:
            detail = json.loads((row or {}).get("detail") or "{}")
            busy += float(detail.get("seconds") or 0.0)
        except Exception:
            continue
    return min(1.0, busy / span)


def derive_timing_fit(farm, now=None):
    """Set the lane's working numbers from its own timing record.

    The worker Joshua asked for (2026-12-19): match the timing,
    measure the gap, get an actual number, and fix the program
    with it. Everything below is computed from polymarket_timings
    and polymarket_cycles -- the traffic the lane already made
    and the windows it was actually offered -- and every value
    that moves is written with its before/after and the
    measurements behind it. Nothing here makes a request.

    Derived, once the record is big enough to mean anything:
    call_seconds (per request class and overall) is the 95th
    percentile of measured ok durations, so the deadline
    projection plans for the call this machine really makes,
    not a guessed 6 seconds. interval_seconds is the median ok
    duration, bounded to [0.5, 5.0] so pacing can neither burst
    nor stall: a slow machine's requests are already far apart,
    a fast machine's starts space by one typical reply.
    pace_unit_seconds is what one more planned request costs a
    cycle: the longer of the pacing interval and the median
    request duration (starts are spaced by the interval, and a
    request blocks for its own duration, so the two overlap --
    they never add).
    page_limit shrinks the discovery page when a full page's
    measured cost (at the lane's real throughput: bytes per
    market over bytes per second) overruns a quarter of the
    window cycles are typically offered -- sized so a page
    fits that share, so one stalled page can no longer be the
    whole check. When a full page already fits, no limit is
    set and discovery stays one page, as before.
    """
    now = time.time() if now is None else now
    ensure_schema(farm)
    current = timing_params(farm)
    rows = farm.q(
        "SELECT * FROM polymarket_timings WHERE ts>=? ORDER BY ts",
        (now - TIMING_WINDOW_SECONDS,))
    if len(rows) < TIMING_MIN_ROWS:
        return current
    ok = [r for r in rows if r.get("outcome") == "ok"
          and r.get("duration_s")]
    if len(ok) < TIMING_MIN_OK:
        return current
    durations = [float(r["duration_s"]) for r in ok]
    p50 = _percentile(durations, 50)
    p95 = _percentile(durations, 95)
    fit = {"call_seconds": p95, "p50_seconds": p50,
           "p95_seconds": p95,
           "interval_seconds": min(5.0, max(0.5, p50))}
    classes = {}
    for cls in ("markets_page", "markets_by_id", "tag", "book",
                "other"):
        ds = [float(r["duration_s"]) for r in ok
              if r.get("path_class") == cls]
        if len(ds) >= 3:
            classes[cls] = _percentile(ds, 95)
            fit["call_seconds_" + cls] = classes[cls]
    # One more planned request costs a cycle the time until the
    # NEXT request can start: the longer of the pacing interval
    # and a typical (median) request's own duration, because the
    # getter blocks for the duration and pacing only ever waits
    # out the remainder. The old unit added the interval (itself
    # the median duration) to the non-page 95th percentile, so
    # one slow class (the by-id lookup) priced EVERY request at
    # ~27 s and a 42 s window planned exactly one request -- the
    # closed-market check spent it and discovery never ran, for
    # twelve hours straight on XP (2026-12-20). Worst cases are
    # still guarded where they belong: _reserve refuses to START
    # a call whose own class's 95th-percentile projection misses
    # the deadline, and the getter's timeout ends any started
    # call inside the window.
    fit["pace_unit_seconds"] = max(fit["interval_seconds"], p50)
    pages = [r for r in ok if r.get("path_class") == "markets_page"
             and r.get("bytes") and r.get("items")]
    windows = [float(r["window_s"]) for r in farm.q(
        "SELECT window_s FROM polymarket_cycles WHERE window_s "
        "IS NOT NULL ORDER BY id DESC LIMIT 50")]
    window_median = _median(windows) if windows else None
    records_busy_share = _records_busy_share(
        farm, now - TIMING_WINDOW_SECONDS, now)
    window_effective = None
    if window_median is not None:
        candidate = window_median * (1.0 - records_busy_share)
        window_effective = candidate if candidate > 0 else window_median
    if len(pages) >= TIMING_MIN_PAGES and windows:
        throughput = _median([float(r["bytes"])
                              / float(r["duration_s"]) for r in pages])
        per_market = _median([float(r["bytes"])
                              / float(r["items"]) for r in pages])
        target = 0.25 * window_effective
        if throughput and per_market:
            full_page = DEFAULT_MARKET_LIMIT * per_market \
                / throughput
            fit["page_target_seconds"] = target
            fit["records_busy_share"] = records_busy_share
            fit["window_effective_seconds"] = window_effective
            fit["page_throughput_bps"] = throughput
            fit["page_bytes_per_market"] = per_market
            fit["page_full_seconds"] = full_page
            if full_page > target:
                limit = int(round(target * throughput
                                  / per_market))
                fit["page_limit"] = float(min(
                    DEFAULT_MARKET_LIMIT, max(10, limit)))
            elif "page_limit" in current:
                # A limit was in force and a full page fits
                # again on this machine: record the way back.
                fit["page_limit"] = float(DEFAULT_MARKET_LIMIT)
    evidence = json.dumps({
        "rows": len(rows), "ok": len(ok), "p50": p50, "p95": p95,
        "class_p95": classes, "fit": fit,
        "page_rows": len(pages), "cycle_windows": len(windows),
        "window_median": window_median,
        "records_busy_share": records_busy_share,
        "window_effective": window_effective})
    for param, value in sorted(fit.items()):
        before = current.get(param)
        if before is not None and abs(before - value) < 1e-9:
            continue
        farm.ex(
            "INSERT INTO polymarket_timing_params(param,value,"
            "updated_ts,samples,evidence) VALUES(?,?,?,?,?) "
            "ON CONFLICT(param) DO UPDATE SET value=excluded.value,"
            "updated_ts=excluded.updated_ts,"
            "samples=excluded.samples,evidence=excluded.evidence",
            (param, float(value), now, len(rows), evidence))
        farm.ex(
            "INSERT INTO polymarket_timing_fit(ts,param,before,"
            "after,samples,evidence) VALUES(?,?,?,?,?,?)",
            (now, param, before, float(value), len(rows), evidence))
    return timing_params(farm)


class PolymarketClient:
    """Every Polymarket request goes through here, and only here.

    Its own client rather than trading.RateLimitedGetter, for three
    concrete reasons: that getter pauses a non-Kalshi host flatly
    with no escalation, keeps no request budget for it, and treats
    Gamma and CLOB as strangers -- a 429 from one would leave the
    other still asking. Here both hosts share one persisted ledger,
    one budget and one timed Polymarket-only pause.
    """

    def __init__(self, farm, getter=TIMED_GETTER, clock=time.time,
                 sleeper=time.sleep, interval=REQUEST_INTERVAL,
                 budgets=BUDGETS):
        self.farm, self.getter = farm, getter
        self.clock, self.sleeper = clock, sleeper
        self.interval, self.budgets = float(interval), tuple(budgets)
        # Whether the getter takes a timeout (the timed default
        # getter does; plain test getters take the URL only).
        # Decided once, here, so get() never has to guess -- and
        # never retries a request to find out.
        try:
            import inspect
            self._getter_timeout = "timeout" in \
                inspect.signature(getter).parameters
        except (TypeError, ValueError):
            self._getter_timeout = False
        self._lock = threading.Lock()
        # The timing fit the lane derived from this machine's own
        # record (derive_timing_fit); empty until the lane sets
        # it, and every reader falls back to the priors above.
        self.timing_fit = {}
        ensure_schema(farm)

    def _pacing(self):
        """Seconds between request starts: the derived fit when
        the lane has one, else this client's interval prior."""
        value = self.timing_fit.get("interval_seconds")
        return self.interval if value is None else float(value)

    def _call_seconds(self, url):
        """Projected seconds one call to this URL costs, for the
        deadline projection in _reserve: the derived per-class
        95th percentile when the record has one, then the derived
        overall, then the CALL_SECONDS prior."""
        cls = _path_class(url)
        value = self.timing_fit.get("call_seconds_" + cls)
        if value is None:
            value = self.timing_fit.get("call_seconds")
        return CALL_SECONDS if value is None else float(value)

    def state(self):
        return self.farm.one(
            "SELECT * FROM polymarket_state WHERE id=1") or {}

    def paused_until(self):
        return float(self.state().get("paused_until") or 0.0)

    def pause_text(self, until=None):
        until = self.paused_until() if until is None else until
        when = _local_time(until, with_zone=True)
        return ("Polymarket asked us to slow down, so Polymarket is "
                "paused until %s. No Polymarket requests are being "
                "made. Kalshi, coins, records and learning keep "
                "running, everything saved stays saved, and "
                "Polymarket resumes by itself then." % when)

    def budget_room(self, now=None):
        """Requests the persisted ledger proves may start now."""
        now = self.clock() if now is None else now
        if now < self.paused_until():
            return 0
        stamps = [r["ts"] for r in self.farm.q(
            "SELECT ts FROM polymarket_requests WHERE ts>?",
            (now - max(w for w, _c in self.budgets),))]
        return max(0, min(
            cap - len([t for t in stamps if now - window < t <= now])
            for window, cap in self.budgets))

    def _reserve(self, url, deadline_ts):
        """Count one request before the network, or refuse plainly.

        Runs under BEGIN IMMEDIATE so two processes sharing the
        database cannot both spend the same room or the same
        two-second slot. Returns (ledger id, start time).
        """
        farm, now = self.farm, self.clock()
        with farm.lock:
            if not farm.db.in_transaction:
                farm.db.execute("BEGIN IMMEDIATE")
            try:
                state = dict(farm.db.execute(
                    "SELECT * FROM polymarket_state WHERE id=1")
                    .fetchone())
                paused = float(state.get("paused_until") or 0.0)
                if now < paused:
                    raise PublicDataError(
                        self.pause_text(paused), rate_limited=True,
                        resume_ts=paused)
                stamps = sorted(r[0] for r in farm.db.execute(
                    "SELECT ts FROM polymarket_requests WHERE ts>?",
                    (now - max(w for w, _c in self.budgets),)))
                start = max(now, stamps[-1] + self._pacing()
                            if stamps else now)
                wait = 0.0
                for window, cap in self.budgets:
                    used = [t for t in stamps
                            if start - window < t <= start]
                    if len(used) >= cap:
                        wait = max(wait, used[len(used) - cap]
                                   + window - start)
                if wait:
                    raise PublicDataError(
                        "Polymarket's own request budget is spent for "
                        "now, so this check waits instead of asking "
                        "again. Kalshi, coins and records keep "
                        "running.", budget=True,
                        resume_ts=start + wait)
                if deadline_ts is not None \
                        and start + self._call_seconds(url) \
                        > deadline_ts:
                    raise PublicDataError(
                        "No time left in this check for another "
                        "Polymarket request; what was saved stays "
                        "saved and the rest is next check's work.",
                        budget=True, resume_ts=deadline_ts)
                parts = urllib.parse.urlparse(url)
                cur = farm.db.execute(
                    "INSERT INTO polymarket_requests(ts,host,path) "
                    "VALUES(?,?,?)",
                    (start, parts.netloc,
                     (parts.path + ("?" + parts.query
                                    if parts.query else ""))[:500]))
                farm.db.commit()
                return cur.lastrowid, start
            except BaseException:
                if farm.db.in_transaction:
                    farm.db.rollback()
                raise

    def _outcome(self, ledger_id, outcome, detail=""):
        self.farm.ex("UPDATE polymarket_requests SET outcome=?,"
                     "detail=? WHERE id=?",
                     (outcome, str(detail or "")[:500], ledger_id))

    @staticmethod
    def _retry_after(headers, now):
        raw = (headers or {}).get("Retry-After")
        if raw in (None, ""):
            return 0.0
        seconds = fnum(raw)
        if seconds is not None:
            if seconds > 1_000_000_000:   # an epoch, not a span
                return max(0.0, seconds - now)
            return max(0.0, seconds)
        try:                              # an HTTP date
            when = parsedate_to_datetime(str(raw))
        except (TypeError, ValueError):
            return 0.0
        if when is None:
            return 0.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, when.timestamp() - now)

    def _open_pause(self, code, headers, now):
        state = self.state()
        streak = int(state.get("streak") or 0)
        last = float(state.get("last_429") or 0.0)
        if last and now - last >= STREAK_RESET_SECONDS:
            streak = 0
        streak += 1
        base = COOLDOWNS[min(streak - 1, len(COOLDOWNS) - 1)]
        until = now + max(base, self._retry_after(headers, now))
        self.farm.ex(
            "UPDATE polymarket_state SET paused_until=?,streak=?,"
            "last_429=?,status='paused',detail=? WHERE id=1",
            (until, streak, now,
             "HTTP %d; timed pause, no inline retry, no route around"
             % code))
        return until

    def _record_timing(self, ledger_id, url, start, duration,
                       outcome, out):
        """One row of the timing record for a request that was
        already made -- never a request of its own, and a failed
        write never loses the request it measured."""
        try:
            meta = getattr(self.getter, "last_timing", None) or {}
            parts = urllib.parse.urlparse(url)
            self.farm.ex(
                "INSERT INTO polymarket_timings(ledger_id,ts,host,"
                "path_class,bytes,duration_s,ttfb_s,body_s,items,"
                "outcome) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ledger_id, start, parts.netloc, _path_class(url),
                 meta.get("bytes"), round(float(duration), 4),
                 meta.get("ttfb_s"), meta.get("body_s"),
                 len(out) if isinstance(out, list) else None,
                 outcome))
        except Exception:
            pass

    def get(self, url, deadline_ts=None):
        """One paced, ledgered GET, with a bounded retry for a
        transient transport failure: at most GET_ATTEMPTS
        attempts, each reserved, paced and ledgered like any
        other request, and each started only when the reserve
        projection says it fits this check's deadline and budget
        (a refusal ends the call, as any refusal does). A 429 or
        403 is never retried -- it opens the timed pause at
        once -- and neither is the budget's own refusal."""
        attempts = 0
        while True:
            attempts += 1
            try:
                return self._get_once(url, deadline_ts)
            except PublicDataError as e:
                if e.rate_limited or e.budget \
                        or attempts >= GET_ATTEMPTS:
                    raise

    def _get_once(self, url, deadline_ts=None):
        """One paced, ledgered GET attempt. The retry rule lives
        in get() above; this is a single attempt, never retried
        here."""
        with self._lock:
            ledger_id, start = self._reserve(url, deadline_ts)
            delay = start - self.clock()
            if delay > 0:
                self.sleeper(delay)
            began = time.monotonic()
            out, outcome = None, "error"
            try:
                if self._getter_timeout and deadline_ts is not None:
                    # The request's whole budget is the time this
                    # check actually has left (v2.4.2 merge): the
                    # projection in _reserve decided the call fits,
                    # and the getter now enforces that the call
                    # ENDS inside the window too -- one stalled
                    # reply can no longer eat the whole cycle and
                    # freeze the lane's last success for hours.
                    out = self.getter(
                        url, timeout=max(
                            1.0, float(deadline_ts) - self.clock()))
                else:
                    out = self.getter(url)
            except urllib.error.HTTPError as e:
                outcome = "http_%d" % e.code
                # Diagnosability (v2.4.7, audit §2.3): a non-429/403
                # error used to be logged as a bare status code, so
                # the 2026-12-20 HTTP 422 loop could not be diagnosed
                # from DUBHUB's own logs at all. Record the endpoint,
                # the status and a bounded snippet of the venue's
                # own response body -- on the ledger row (via
                # _outcome) and on the exception itself, so the
                # cycle text that reaches the journal carries it.
                snippet = ""
                try:
                    raw_body = e.read()
                    if raw_body:
                        snippet = raw_body.decode(
                            "utf-8", "replace")[:300]
                except Exception:
                    snippet = ""
                detail = ("HTTP %d from %s%s"
                          % (e.code,
                             urllib.parse.urlparse(url).netloc,
                             urllib.parse.urlparse(url).path))
                if snippet:
                    detail += ": " + " ".join(snippet.split())
                e.dubhub_http_detail = detail[:500]
                self._outcome(ledger_id, outcome,
                              e.dubhub_http_detail)
                if e.code not in (429, 403):
                    raise
                # 429 is a rate limit; 403 here is a block. Both get
                # the same timed stop -- never a retry, never another
                # host or route around it.
                until = self._open_pause(e.code, e.headers,
                                         self.clock())
                raise PublicDataError(self.pause_text(until),
                                      rate_limited=True,
                                      resume_ts=until) from e
            except (urllib.error.URLError, TimeoutError, OSError,
                    ValueError, http.client.HTTPException) as e:
                # HTTPException is IncompleteRead's family: a
                # reply cut short mid-body. It is a transient
                # transport failure like the others -- before
                # this it escaped get() raw to the cycle, which
                # recorded it as an unshaped problem (XP,
                # 2026-12-24).
                self._outcome(ledger_id, "error", e)
                raise PublicDataError(
                    "Polymarket could not be reached (%s). The "
                    "next scheduled check tries again inside the "
                    "same budget." % e) from e
            else:
                outcome = "ok"
                self._outcome(ledger_id, "ok")
                state = self.state()
                if state.get("last_429") and self.clock() \
                        - float(state["last_429"]) \
                        >= STREAK_RESET_SECONDS:
                    self.farm.ex(
                        "UPDATE polymarket_state SET streak=0,"
                        "paused_until=0,last_429=0 WHERE id=1")
                return out
            finally:
                self._record_timing(ledger_id, url, start,
                                    time.monotonic() - began,
                                    outcome, out)

    def markets(self, limit=DEFAULT_MARKET_LIMIT, deadline_ts=None,
                tag_id=None, offset=0):
        """Active, open markets, most 24-hour volume first.

        tag_id is Gamma's own documented filter (the crypto tag,
        resolved once through /tags/slug/crypto and cached), so the
        paper lane sees coin markets instead of only the top-50
        sports page. offset is Gamma's own pagination; since
        v2.4.6 discovery pages through markets_keyset below, and
        this plain call remains only for the single crypto-tag
        page, which is always fetched at offset 0 and never
        paginates.
        """
        params = {"active": "true", "closed": "false",
                  "limit": max(1, int(limit)), "order": "volume24hr",
                  "ascending": "false"}
        if offset:
            params["offset"] = max(0, int(offset))
        if tag_id:
            params["tag_id"] = int(tag_id)
        out = self.get(GAMMA_BASE + "/markets?"
                       + urllib.parse.urlencode(params), deadline_ts)
        return out if isinstance(out, list) else []

    def markets_keyset(self, limit=DEFAULT_MARKET_LIMIT,
                       deadline_ts=None, cursor=None):
        """One keyset page of active, open markets, most 24-hour
        volume first, from Gamma's /markets/keyset endpoint.

        Gamma's plain /markets refuses offset paging past a
        window: offset=2100 answered HTTP 422 ("offset too large,
        use /markets/keyset for deeper pagination") -- the error
        itself names this endpoint. The lane's recorded offset
        climbed to exactly 2100 on XP (2026-12-20) and every
        check's first page failed on it forever. Keyset has no
        such wall. The response shape (verified live 2026-12-20)
        is {"markets": [...], "next_cursor": "..."}; the NEXT
        page is requested with that value as the after_cursor
        parameter (a next_cursor request parameter is silently
        ignored and returns the first page again). The list is
        over when a page comes back short or carries no cursor.
        A stale cursor is a validation error at this boundary
        (HTTP 422, "invalid cursor"), exactly the class the lane's
        resumed-page recovery resets from. Returns (markets,
        next_cursor or None).
        """
        params = {"active": "true", "closed": "false",
                  "limit": max(1, int(limit)), "order": "volume24hr",
                  "ascending": "false"}
        if cursor:
            params["after_cursor"] = str(cursor)
        out = self.get(GAMMA_BASE + "/markets/keyset?"
                       + urllib.parse.urlencode(params), deadline_ts)
        if isinstance(out, list):      # defensive: bare-list shape
            return out, None
        if not isinstance(out, dict):
            return [], None
        markets = out.get("markets")
        if not isinstance(markets, list):
            markets = []
        nxt = out.get("next_cursor")
        return markets, (str(nxt) if nxt else None)

    def tag_by_slug(self, slug, deadline_ts=None):
        out = self.get(GAMMA_BASE + "/tags/slug/"
                       + urllib.parse.quote(str(slug)), deadline_ts)
        return out if isinstance(out, dict) else {}

    def markets_by_id(self, ids, deadline_ts=None):
        """Known markets back, open or closed (documented
        closed=any with an id filter, at most 100 ids). This is
        how a watched or traded market ever gets graded: the open
        pages alone can never show a result."""
        ids = [str(i) for i in ids][:100]
        query = urllib.parse.urlencode(
            [("id", i) for i in ids]
            + [("closed", "any"), ("limit", len(ids))])
        out = self.get(GAMMA_BASE + "/markets?" + query, deadline_ts)
        return out if isinstance(out, list) else []

    def orderbook(self, token_id, deadline_ts=None):
        query = urllib.parse.urlencode({"token_id": str(token_id)})
        return self.get(CLOB_BASE + "/book?" + query, deadline_ts)


class PolymarketLane:
    """The lane the tab and the watcher call. Paper money only.

    farm is the real Farm (db, lock, q/one/ex, get_setting); tests
    hand it a small stand-in with the same shape. getter/clock/
    sleeper are injectable so every test runs offline.
    """

    def __init__(self, farm, getter=TIMED_GETTER, clock=time.time,
                 sleeper=time.sleep, client=None):
        self.farm, self.clock = farm, clock
        ensure_schema(farm)
        self.client = client or PolymarketClient(
            farm, getter=getter, clock=clock, sleeper=sleeper)
        self._gov_cache = (0.0, None)

    def _governor(self, now):
        """This lane's sizing-governor verdict, cached for two
        minutes: evaluating it walks the graded record, and a
        poll cycle judges many candidates against the same
        verdict.  A governor failure never blocks the lane on
        its own -- it returns None and sizing falls back to the
        unproven floor fraction, stated on the pick."""
        ts, verdict = self._gov_cache
        if verdict is not None and now - ts < 120:
            return verdict
        try:
            from . import governor
            verdict = governor.evaluate(self.farm, "polymarket", now)
        except Exception:
            verdict = None
        self._gov_cache = (now, verdict)
        return verdict

    # -- saving ---------------------------------------------------------
    def _save_page(self, judged, now, source='gamma'):
        """A whole markets page in one commit, snapshots included."""
        farm = self.farm
        with farm.lock:
            try:
                for r in judged:
                    farm.db.execute(
                        "INSERT INTO polymarket_markets(market_id,"
                        "condition_id,slug,question,category,event_slug,"
                        "event_title,version,outcomes_json,token_ids_json,"
                        "end_ts,active,closed,accepting_orders,"
                        "enable_order_book,neg_risk,tick_size,"
                        "min_order_size,fees_enabled,fee_rate,"
                        "fee_exponent,fee_taker_only,fee_rebate_rate,"
                        "first_seen,last_seen) VALUES(%s) "
                        "ON CONFLICT(market_id) DO UPDATE SET %s"
                        % (",".join("?" * 25), ",".join(
                            "%s=excluded.%s" % (c, c) for c in (
                                "condition_id", "slug", "question",
                                "category", "event_slug", "event_title",
                                "version", "outcomes_json",
                                "token_ids_json", "end_ts", "active",
                                "closed", "accepting_orders",
                                "enable_order_book", "neg_risk",
                                "tick_size", "min_order_size",
                                "fees_enabled", "fee_rate", "fee_exponent",
                                "fee_taker_only", "fee_rebate_rate",
                                "last_seen"))),
                        (r["market_id"], r["condition_id"], r["slug"],
                         r["question"], r["category"], r["event_slug"],
                         r["event_title"], r["version"],
                         json.dumps(r["outcomes"]),
                         json.dumps(r["token_ids"]), r["end_ts"],
                         r["active"], r["closed"], r["accepting_orders"],
                         r["enable_order_book"], r["neg_risk"],
                         r["tick_size"], r["min_order_size"],
                         r["fees_enabled"], r["fee_rate"],
                         r["fee_exponent"], r["fee_taker_only"],
                         r["fee_rebate_rate"], now, now))
                    farm.db.execute(
                        "INSERT INTO polymarket_snapshots(ts,market_id,"
                        "price_0,price_1,best_bid,best_ask,spread,"
                        "liquidity,volume,volume24hr,last_trade_price,"
                        "clean,score,skip_reasons_json,source) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (now, r["market_id"], r["price_0"], r["price_1"],
                         r["best_bid"], r["best_ask"], r["spread"],
                         r["liquidity"], r["volume"], r["volume24hr"],
                         r["last_trade_price"], 1 if r["clean"] else 0,
                         r["score"], json.dumps(r["skip_reasons"]),
                         source))
                    if r["clean"]:
                        farm.db.execute(
                            "INSERT OR IGNORE INTO polymarket_shadow("
                            "market_id,day_ts,ts,variant_id,price_0,"
                            "best_bid,best_ask,spread,fee_rate,reason) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (r["market_id"],
                             math.floor(now / 86400.0) * 86400.0, now,
                             SHADOW_VARIANT, r["price_0"], r["best_bid"],
                             r["best_ask"], r["spread"], r["fee_rate"],
                             "Clean market watched in shadow; the "
                             "market's own price; calibration "
                             "evidence, not a trade."))
                farm.db.commit()
            except BaseException:
                if farm.db.in_transaction:
                    farm.db.rollback()
                raise

    def _save_book(self, row, book, now, index=0):
        return self.farm.ex(
            "INSERT INTO polymarket_orderbooks(ts,market_id,token_id,"
            "outcome,book_ts,bids_json,asks_json,best_bid,best_ask,"
            "tick_size,min_order_size,neg_risk,last_trade_price,hash) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, row["market_id"],
             book["token_id"] or row["token_ids"][index],
             row["outcomes"][index] if row["outcomes"] else "",
             book["book_ts"], json.dumps(book["bids"]),
             json.dumps(book["asks"]), book["best_bid"],
             book["best_ask"], book["tick_size"],
             book["min_order_size"], book["neg_risk"],
             book["last_trade_price"], book["hash"]))

    def _heartbeat(self, status, detail, counts, now, ok,
                   advance=True):
        self.farm.ex(
            "UPDATE polymarket_state SET last_check="
            "CASE WHEN ? THEN ? ELSE last_check END,"
            "last_ok=CASE WHEN ? THEN ? ELSE last_ok END,status=?,"
            "detail=? WHERE id=1",
            (1 if advance else 0, now, 1 if ok else 0, now, status,
             str(detail or "")[:500]))
        trading = getattr(self.farm, "trading", None)
        if trading is not None and hasattr(trading, "heartbeat"):
            try:
                trading.heartbeat(LANE, status, detail, counts,
                                  now=now, ok=ok)
            except Exception:
                pass      # a heartbeat must never lose the poll

    def _stopped(self):
        get = getattr(self.farm, "get_setting", None)
        return bool(get) and (get("farm_stopped") == "1"
                              or get("trading_stopped") == "1"
                              or get("polymarket_off") == "1")

    # -- the timing fit ---------------------------------------------------
    def _refresh_timing_fit(self, now):
        """Derive the working numbers from the timing record when
        the record has grown enough to mean something new, and
        hand the fit to the client. Local bookkeeping only -- it
        never makes a request, and a failure here never loses a
        poll: the priors simply stay in force."""
        try:
            total = self.farm.one(
                "SELECT COUNT(*) AS n FROM polymarket_timings")
            total = int((total or {}).get("n") or 0)
            fit_ts = float(self._meta("timing_fit_ts") or 0.0)
            fit_rows = int(float(self._meta("timing_fit_rows")
                                 or 0))
            due = total >= TIMING_MIN_ROWS and (
                not fit_ts
                or total - fit_rows >= TIMING_REDERIVE_ROWS
                or (total > fit_rows
                    and now - fit_ts >= TIMING_REDERIVE_SECONDS))
            if due:
                derive_timing_fit(self.farm, now)
                self._meta("timing_fit_ts", now)
                self._meta("timing_fit_rows", total)
            self.client.timing_fit = timing_params(self.farm)
        except Exception:
            pass
        return self.client.timing_fit

    def _derived_request_cap(self, now, deadline_ts, caller_max,
                             floor=2):
        """How many requests this cycle may plan: the caller's
        bound, lowered to what the window it was actually
        offered can hold at the measured pace (one planned
        request costs pace_unit_seconds). No fit yet -- or no
        pace in the fit -- and the caller's bound stands."""
        unit = self.client.timing_fit.get("pace_unit_seconds")
        if not unit:
            return caller_max
        window = (deadline_ts - now) if deadline_ts else POLL_SECONDS
        if window <= 0:
            return caller_max
        # The floor is the cycle's own core arithmetic, not a
        # governing value: a full check is a closed-market lookup
        # plus the discovery page plus one book for every open
        # or pending position (the caller passes that count), and
        # a cap below it lets whichever step runs first starve
        # the rest outright (XP, 2026-12-20: cap 1, the lookup
        # spent it and no scan ran for twelve hours; cap 2 after
        # the first fix, the lookup and the page spent it and the
        # open positions' books starved instead). The floor only
        # lets the core calls be ATTEMPTED -- _reserve still
        # refuses any whose own projected finish misses the
        # deadline, and the persisted venue budget still bounds
        # every request that actually starts.
        floor = max(2, int(floor))
        return max(min(floor, int(caller_max)),
                   min(int(caller_max), int(window // float(unit))))

    def _page_size(self, market_limit):
        """The discovery page size: the derived fit when there is
        one, else the caller's limit as one page, as before."""
        fit = self.client.timing_fit.get("page_limit")
        if fit is None:
            return int(market_limit)
        return max(1, min(int(market_limit), int(fit)))

    # -- the bounded check ----------------------------------------------
    def due(self, now=None):
        now = self.clock() if now is None else now
        state = self.client.state()
        if now < float(state.get("paused_until") or 0.0):
            return False
        last = state.get("last_check")
        return last is None or now - float(last) >= POLL_SECONDS

    def poll_cycle(self, now=None, deadline_ts=None, _record=True,
                   **kwargs):
        """One bounded check, with the cycle itself on record.

        Every run lands in polymarket_cycles: when it started,
        when it finished, the window it was offered, whether it
        completed, and the gap since the last completed check --
        the gap is the number the timing fit reads, and the one
        that stayed invisible while this lane starved. Recording
        never loses the poll: a failed write is swallowed and
        the result stands.
        """
        now = self.clock() if now is None else now
        gap = None
        if _record:
            try:
                prev = self.farm.one(
                    "SELECT finished_ts FROM polymarket_cycles "
                    "WHERE ok=1 ORDER BY id DESC LIMIT 1")
                last_ok = (prev or {}).get("finished_ts")
                if last_ok is None:
                    last_ok = self.client.state().get("last_ok")
                if last_ok:
                    gap = now - float(last_ok)
            except Exception:
                gap = None
        result = None
        try:
            result = self._poll_cycle(
                now=now, deadline_ts=deadline_ts, **kwargs)
            return result
        finally:
            if _record:
                try:
                    self.farm.ex(
                        "INSERT INTO polymarket_cycles(started_ts,"
                        "finished_ts,kind,ok,status,requests,"
                        "window_s,gap_s) VALUES(?,?,?,?,?,?,?,?)",
                        (now, self.clock(),
                         "care" if kwargs.get("care_only")
                         else "full",
                         1 if (result or {}).get("ok") else 0,
                         (result or {}).get("status") or "",
                         int((result or {}).get("requests") or 0),
                         (deadline_ts - now) if deadline_ts
                         else None, gap))
                except Exception:
                    pass

    def _poll_cycle(self, now=None, deadline_ts=None,
                    max_requests=DEFAULT_MAX_REQUESTS,
                    market_limit=DEFAULT_MARKET_LIMIT,
                    book_count=DEFAULT_BOOKS, care_only=False,
                    **bars):
        """One bounded check: settle, fill, discover, judge, trade.

        At most max_requests network requests, in this order:
        one closed-market lookup for traded/watched markets (the
        open pages can never show a result), the general discovery
        page (the check's core -- fetched before position books so
        they can never starve it, 2026-12-20), open-position and
        pending fill books, the crypto-tag page when paper is on,
        then real books for passing candidates before watch-list
        books. None started unless its projected finish is inside
        deadline_ts, none at all while paused or stopped, nothing
        retried inline, and a rate limit mid-cycle ends the network
        work at once with what was saved kept. Paper only.
        """
        now = self.clock() if now is None else now
        paper = {"created": [], "filled": [], "settled": [],
                 "skipped": [], "candidates": 0, "best": None,
                 "closed_checked": 0, "on": self._paper_enabled()}
        result = {"lane": LANE, "ok": False, "requests": 0,
                  "markets": 0, "clean": 0, "skipped": 0, "books": 0,
                  "graded": 0, "status": "", "text": "", "paper": paper,
                  "paused_until": self.client.paused_until() or None,
                  "checked_ts": now}
        if self._stopped() and not care_only:
            if self._paper_rows(("open",)):
                return self.poll_cycle(
                    now=now, deadline_ts=deadline_ts, _record=False,
                    max_requests=max_requests,
                    market_limit=market_limit, book_count=book_count,
                    care_only=True, **bars)
            paper["settled"] = self._settle_local(now) \
                if self._picks() else []
            result.update(status="stopped", text=(
                "Polymarket is off or Emergency Stop is on. No "
                "trade is open, so no check ran and no new fake "
                "money went in."))
            return result
        if now < self.client.paused_until():
            result.update(status="paused",
                          text=self.client.pause_text())
            return result
        if int(max_requests) < 1:
            result.update(status="budget", text=(
                "This check was given no Polymarket requests, so "
                "none were made."))
            return result
        before = self._request_count()
        self._refresh_timing_fit(now)
        # The cycle's core work list, counted from the book
        # itself: the closed lookup, the discovery page, and one
        # real book per open or pending position. The derived
        # cap may plan MORE than this, never less (see
        # _derived_request_cap).
        core_floor = 2 + len(self._paper_rows(("open",))) \
            + len(self._paper_rows(("pending",)))
        max_requests = self._derived_request_cap(
            now, deadline_ts, max_requests,
            floor=2 if care_only else core_floor)
        stopped = [""]      # a rate limit, or the core page failing
        no_more = [False]   # this check's request room is spent
        fail = ["", ""]     # how the last refused/failed call went
        http_detail = [""]  # endpoint/status/body of the last HTTP
        # error, carried from the client (v2.4.7, audit §2.3)
        notes = []          # partial trouble, not a dead lane
        cache = {}

        def remaining():
            return int(max_requests) - (self._request_count() - before)

        def fetch(call, core=False):
            """One request, with failure kinds kept apart (2026-12-19).

            A rate limit stops the whole check and the cycle is not
            ok: the provider said stop, and the timed pause stands.
            A budget or deadline refusal is this check's own
            scheduling, not a lane failure: it ends network work for
            this check and is noted, but work already saved still
            counts as a completed check. A network error on a
            non-core request (the closed-market lookup, a position
            book, a tail book) skips that item and is noted; only
            the core discovery page failing fails the check. Before
            this split, any one of these poisoned the whole cycle,
            so on a slow connection the lane did its core work for
            hours while its last-success time never moved.
            """
            if stopped[0] or no_more[0] or remaining() < 1:
                if not fail[0] and not stopped[0]:
                    fail[0] = "budget"
                    fail[1] = ("This check's Polymarket request room "
                               "ran out; the rest is next check's "
                               "work.")
                return None, False
            try:
                return call(), True
            except PublicDataError as e:
                if e.rate_limited:
                    stopped[0] = str(e)
                    result["status"] = "paused"
                    fail[0], fail[1] = "paused", str(e)
                elif e.budget:
                    no_more[0] = True
                    fail[0], fail[1] = "budget", str(e)
                    notes.append(str(e))
                elif core:
                    stopped[0] = str(e)
                    result["status"] = "error"
                    fail[0], fail[1] = "error", str(e)
                else:
                    fail[0], fail[1] = "error", str(e)
                    notes.append(str(e))
            except urllib.error.HTTPError as e:
                http_detail[0] = (getattr(e, "dubhub_http_detail", "")
                                  or "HTTP %d" % e.code)
                return ("http", e.code), False
            return None, False

        try:
            from . import polymarket_pairs
            polymarket_pairs.settle(self.farm, now)
        except Exception:
            pass    # pair settlement never loses the poll
        if self._picks():
            paper["settled"] += self._settle_local(now)
        # Closed markets back: traded ones every check (a touch can
        # resolve early), watched shadow ones hourly, one request.
        rows_open = self._paper_rows()
        ids = []
        for pick in rows_open:
            signal = self.farm.one(
                "SELECT market_id FROM polymarket_signals WHERE id=?",
                (pick["external_id"],))
            if signal:
                ids.append(signal["market_id"])
        last_closed = float(self._meta("last_closed_check") or 0.0)
        if ids or now - last_closed >= CLOSED_SHADOW_SECONDS:
            watched = [r["market_id"] for r in self.farm.q(
                "SELECT DISTINCT s.market_id FROM polymarket_shadow s "
                "JOIN polymarket_markets m "
                "ON m.market_id=s.market_id WHERE s.state='watching' "
                "AND (m.closed=0 OR m.closed IS NULL) "
                "AND m.end_ts IS NOT NULL AND m.end_ts<? LIMIT 100",
                (now,))]
            ids = list(dict.fromkeys(ids + watched))[:100]
        # A full check owes discovery one request after this
        # lookup, so the lookup only runs with at least two left;
        # a care-only check is the lookup's own job and may spend
        # its last one. (Before this, with a derived cap of one,
        # this lookup spent the whole check and the market scan
        # never ran -- XP, 2026-12-20.)
        if ids and remaining() >= (1 if care_only else 2):
            page, ok = fetch(lambda: self.client.markets_by_id(
                ids, deadline_ts))
            if ok and isinstance(page, list):
                judged = []
                for m in page:
                    r = parse_market(m)
                    if r:
                        clean, score, reasons = judge_market(
                            r, now, **bars)
                        judged.append(dict(r, clean=clean, score=score,
                                           skip_reasons=reasons))
                self._save_page(judged, now, source="closed-check")
                paper["closed_checked"] = len(ids)
                self._meta("last_closed_check", now)
                if self._picks():
                    paper["settled"] += self._settle_local(now)
        # Discovery's first page is fetched BEFORE the position
        # books below (2026-12-20 fix): the scan is this check's
        # core work, and fetching it after the closed lookup and
        # the open-position books let those spend the whole
        # request room first -- on XP the scan then never ran at
        # all for twelve hours, so no fresh analysis existed and
        # the open trades could not be managed against current
        # markets. The page is one request; the books still get
        # everything after it in the same check, and a page
        # failure is held (not returned) until the books have had
        # their turn, then reported exactly as before.
        page = None
        page_ok = False
        page_size = self._page_size(market_limit)
        next_cursor = None
        # Persistent discovery position (audit 2026-12-20, carried
        # into v2.4.4 from the v246 audit build; moved from offset
        # to keyset in v2.4.6): the scan RESUMES from the cursor
        # recorded by the last check instead of restarting at the
        # top of the list. Before the resume existed, every check
        # re-fetched the same first pages; on a slow connection
        # the derived request room ran out at the same place every
        # cycle, so markets past the first pages were never
        # scanned at all -- hours of "busy" cycles on XP that
        # judged the same head of the list forever. The position
        # was an offset then, and Gamma's offset wall deadlocked
        # it: the recorded offset climbed to exactly 2100, where
        # /markets answers HTTP 422, and the wrap only fired on an
        # empty SUCCESSFUL page, never on an error, so every check
        # failed on its first page forever (XP, 2026-12-20). The
        # cursor is this lane's own recorded position, not a bar:
        # it advances by exactly what a check collected and wraps
        # to the top when a short page or a missing cursor proves
        # the list ended.
        start_cursor = self._meta("discovery_cursor") or None
        # One-time migration: retire the offset position the
        # pre-keyset lane recorded -- the first keyset check
        # starts at the top. No other meta is touched, and a
        # leftover row would be harmless anyway.
        try:
            self.farm.ex("DELETE FROM polymarket_meta "
                         "WHERE key='discovery_offset'")
        except Exception:
            pass

        def unpack(raw, ok):
            """A keyset fetch result -> (markets, next cursor), or
            (None, None) when the fetch produced no page."""
            if ok and isinstance(raw, tuple) and len(raw) == 2 \
                    and isinstance(raw[0], list):
                return raw[0], raw[1]
            return None, None

        if not care_only:
            raw, page_ok = fetch(lambda: self.client.markets_keyset(
                page_size, deadline_ts, cursor=start_cursor))
            page, next_cursor = unpack(raw, page_ok)
            if page is None:
                page = raw
            retry_top = False
            if start_cursor:
                if isinstance(page, list) and not page:
                    # The recorded position is past the end of the
                    # list (it shrank, or the last check ended
                    # exactly on the boundary): wrap to the top and
                    # fetch that page as this check's core page
                    # instead of judging nothing.
                    retry_top = True
                elif isinstance(raw, tuple) and len(raw) == 2 \
                        and raw[0] == "http" \
                        and isinstance(raw[1], int) \
                        and 400 <= raw[1] < 500 \
                        and raw[1] not in (429, 403):
                    # The venue rejected the resumed position
                    # itself -- HTTP 422 is Gamma's answer to a
                    # stale cursor ("invalid cursor"), and it was
                    # the offset wall's answer too. A recorded
                    # position can never deadlock the lane again:
                    # drop it and fetch the top page in this same
                    # check. A 429 never reaches this branch (the
                    # client turns it into the timed pause, which
                    # stands), and network errors keep the behaviour
                    # they already had.
                    retry_top = True
            if retry_top:
                start_cursor = None
                raw, page_ok = fetch(
                    lambda: self.client.markets_keyset(
                        page_size, deadline_ts, cursor=None))
                page, next_cursor = unpack(raw, page_ok)
                if page is None:
                    page = raw
        # Money already in: every open
        # trade gets its real book on this check when the existing
        # request budget allows, whether or not discovery happens
        # to list it and whatever its price is.  That one book is
        # both the executable valuation and the planned-sale test.
        # (No discovery reserve is held back here any more: the
        # page was already fetched above, which is exactly why it
        # moved ahead of these books.)
        booked = set()
        for pick in self._paper_rows(("open",)):
            if remaining() < 1 or stopped[0]:
                break
            signal = self.farm.one(
                "SELECT * FROM polymarket_signals WHERE id=?",
                (pick["external_id"],))
            if not signal:
                continue
            raw, ok = fetch(lambda: self.client.orderbook(
                signal["token_id"], deadline_ts))
            book = parse_orderbook(raw) if ok else None
            if book:
                self._save_book(
                    {"market_id": signal["market_id"],
                     "token_ids": [signal["token_id"]],
                     "outcomes": [signal["outcome"]]}, book,
                    self.clock())
                booked.add(signal["market_id"])
                result["books"] += 1
                sold = self._monitor_open(pick, book, now)
                if sold:
                    paper["settled"].append(sold)
        # Any legacy pending pick gets its fill attempt on a real book
        # at the first opportunity, rejudged. The hold or
        # Emergency Stop cancels before any request is spent.
        from .control import entries_held
        for pick in self._paper_rows(("pending",)):
            if entries_held(self.farm) \
                    or self.farm.trading.is_stopped():
                self._no_fill(pick, "Cancelled before any fill: "
                              "entries are held or Emergency Stop is "
                              "on. No fake money went in.", now)
                continue
            if remaining() < 1 or stopped[0]:
                break       # discovery was already fetched above
            signal = self.farm.one(
                "SELECT * FROM polymarket_signals WHERE id=?",
                (pick["external_id"],))
            if not signal:
                continue
            raw, ok = fetch(lambda: self.client.orderbook(
                signal["token_id"], deadline_ts))
            book = parse_orderbook(raw) if ok else None
            if book:
                self._save_book(
                    {"market_id": signal["market_id"],
                     "token_ids": [signal["token_id"]],
                     "outcomes": [signal["outcome"]]}, book,
                    self.clock())
                filled = self._fill_pending(pick, book, now, cache)
                if filled:
                    paper["filled"].append(filled)
        if care_only:
            result["requests"] = self._request_count() - before
            result["ok"] = not stopped[0]
            # A busy Kalshi minute is not "stopped" (VM, 2026-12-17):
            # say so plainly and stay due, so discovery runs at the
            # next minute that is not busy instead of sleeping five.
            really_stopped = self._stopped()
            result["status"] = result["status"] or (
                "stopped" if really_stopped else "ok")
            result["text"] = (
                "Open Polymarket trades were checked and planned "
                "sells stayed automatic. " + (
                    "Emergency Stop or the lane switch is on, so "
                    "no new trade was looked for."
                    if really_stopped else
                    "A Kalshi trade had this minute, so new-market "
                    "discovery yields and stays due.")
                + ((" " + (stopped[0] or " ".join(notes)))
                   if stopped[0] or notes else ""))
            self._heartbeat(result["status"], result["text"],
                            {"books": result["books"],
                             "requests": result["requests"]},
                            now, ok=result["ok"],
                            advance=really_stopped)
            return result
        if not page_ok or not isinstance(page, list):
            result["requests"] = self._request_count() - before
            if not result["status"]:
                if isinstance(page, tuple):
                    result["status"] = "error"
                    stopped[0] = (
                        "Polymarket answered HTTP %s. No retry was "
                        "made; the next scheduled check tries again."
                        % page[1])
                    if http_detail[0]:
                        # The venue's own words, so this failure is
                        # diagnosable from the journal alone.
                        stopped[0] += " Venue said: " + http_detail[0]
                        result["http_detail"] = http_detail[0]
                elif fail[0] == "budget" or no_more[0]:
                    result["status"] = "budget"
                    stopped[0] = fail[1] if fail[0] == "budget" else (
                        "This check's Polymarket request room ran "
                        "out before the market page; the rest is "
                        "next check's work.")
                else:
                    result["status"] = "error"
                    stopped[0] = fail[1] or (
                        "Polymarket did not answer; the next "
                        "scheduled check tries again.")
            result.update(text=stopped[0],
                          paused_until=self.client.paused_until()
                          or None)
            self._heartbeat(result["status"], stopped[0], {}, now,
                            ok=False)
            return result
        pages = [page]
        # The rest of the discovery breadth, in pages of the
        # derived size, following the keyset cursor: the first
        # page is the check's core (its failure failed the check
        # above); later pages are not -- a refusal or error on
        # one is noted by fetch and the pages already saved still
        # count, so a slow connection costs breadth, not the
        # whole check.
        collected = len(page)
        while collected < int(market_limit) \
                and len(page) >= page_size and next_cursor \
                and not stopped[0]:
            raw, ok = fetch(lambda: self.client.markets_keyset(
                page_size, deadline_ts, cursor=next_cursor))
            nxt, following = unpack(raw, ok)
            if nxt is None or not nxt:
                break
            pages.append(nxt)
            collected += len(nxt)
            page = nxt
            next_cursor = following
        # Record where discovery stopped, whatever stopped it --
        # budget, deadline, a short page, or the caller's limit --
        # so the next check picks up there. A short final page, or
        # a page with no cursor after it, means the list ended:
        # the next check starts at the top (an empty stored
        # cursor reads back as no cursor at all).
        try:
            self._meta("discovery_cursor",
                       "" if len(page) < page_size or not next_cursor
                       else next_cursor)
        except Exception:
            pass    # a lost position write never loses the check
        if paper["on"] and remaining() >= 2 and not stopped[0]:
            tag = self._meta("crypto_tag_id")
            if not tag:
                found, ok = fetch(lambda: self.client.tag_by_slug(
                    "crypto", deadline_ts))
                if ok and isinstance(found, dict) and found.get("id"):
                    tag = str(found["id"])
                    self._meta("crypto_tag_id", tag)
            if tag and remaining() >= 1:
                crypto, ok = fetch(lambda: self.client.markets(
                    page_size, deadline_ts, tag_id=tag))
                if ok and isinstance(crypto, list):
                    pages.append(crypto)
        merged = {}
        for one_page in pages:
            for m in one_page:
                r = parse_market(m)
                if r:
                    merged[r["market_id"]] = r
        clean, skipped = scan_markets(list(merged.values()), now,
                                      **bars)
        self._save_page(clean + skipped, now)
        result.update(markets=len(merged), clean=len(clean),
                      skipped=len(skipped))
        busy = set()
        counts = {}
        for pick in self._paper_rows():
            signal = self.farm.one(
                "SELECT asset FROM polymarket_signals WHERE id=?",
                (pick["external_id"],))
            if signal:
                counts[signal["asset"]] = \
                    counts.get(signal["asset"], 0) + 1
        open_limit = _max_open_per_coin(self.farm)
        busy = {asset for asset, n in counts.items() if n >= open_limit}
        cands = [c for c in (self._evaluate(r, now, cache, busy)
                             for r in clean + skipped) if c]
        self._save_candidates(cands, now)
        paper["candidates"] = len(cands)
        ranked = sorted(
            [c for c in cands if c.get("edge") is not None],
            key=lambda c: (c["verdict"] == "candidate",
                           _prob_band(self.farm)[0]
                           <= (c["model_prob"] or 0)
                           <= _prob_band(self.farm)[1],
                           c["edge"]), reverse=True)
        if ranked:
            paper["best"] = {k: ranked[0].get(k) for k in (
                "market_id", "question", "side", "model_prob", "ask",
                "edge", "robust_edge", "verdict", "reason", "asset",
                "strike", "days")}
        intents, decision_books = [], {}
        if paper["on"] and not entries_held(self.farm):
            self._register_variant(now)
            seen_assets = set()
            for cand in [c for c in ranked
                         if c["verdict"] == "candidate"]:
                if cand["asset"] in seen_assets or remaining() < 1 \
                        or stopped[0] or len(intents) >= 2:
                    continue
                seen_assets.add(cand["asset"])
                index = 0 if cand["side"] == "yes" else 1
                row = cand["row"]
                raw, ok = fetch(lambda: self.client.orderbook(
                    row["token_ids"][index], deadline_ts))
                book = parse_orderbook(raw) if ok else None
                if not book:
                    continue
                book_id = self._save_book(row, book, self.clock(),
                                          index=index)
                booked.add(cand["market_id"])
                result["books"] += 1
                intent, detail = self._intent(cand, book, book_id, now)
                if intent:
                    intents.append(intent)
                    decision_books[intent["signal_id"]] = book
                else:
                    self.farm.ex(
                        "UPDATE polymarket_candidates SET "
                        "verdict='refused',reason=? WHERE market_id=?",
                        (detail, cand["market_id"]))
                    paper["skipped"].append(detail)
                    if paper["best"] and paper["best"]["market_id"] \
                            == cand["market_id"]:
                        paper["best"].update(verdict="refused",
                                             reason=detail)
            created, skipped_why = self._create_paper(intents, now)
            paper["created"], paper["skipped"] = (
                created, paper["skipped"] + skipped_why)
            # you, 2026-12-16: approved means a real fill attempt
            # NOW, on the fresh CLOB book already in hand, every
            # gate rejudged. Partial depth fills partially and the
            # reservation shrinks to the money actually in; edge or
            # depth gone is an honest no-fill, never a parked $0.
            for made in created:
                pick = self.farm.one(
                    "SELECT * FROM dynamic_picks WHERE id=?",
                    (made["pick_id"],))
                book = decision_books.get(
                    (pick or {}).get("external_id"))
                if not pick or not book:
                    continue
                filled = self._fill_pending(pick, book, now, cache)
                if filled:
                    paper["filled"].append(filled)
                    made["filled"] = filled
                else:
                    row = self.farm.one(
                        "SELECT reason FROM dynamic_picks WHERE id=?",
                        (made["pick_id"],))
                    made["no_fill"] = (row or {}).get("reason")
                    paper["skipped"].append(made["no_fill"])
        for row in clean:
            if result["books"] >= int(book_count) or remaining() < 1 \
                    or stopped[0]:
                break
            if row["market_id"] in booked:
                continue
            raw, ok = fetch(lambda: self.client.orderbook(
                row["token_ids"][0], deadline_ts))
            book = parse_orderbook(raw) if ok else None
            if book:
                self._save_book(row, book, self.clock())
                result["books"] += 1
        # Complete sets on one market: both outcome books, this
        # market's own fee schedule, both legs together in paper
        # or neither (polymarket_pairs). The Yes book must
        # already be saved and fresh (the open-position and
        # watch-list fetches save them); only the No book is
        # fetched here, inside the same book budget, at most two
        # markets a cycle -- so this step can never turn the
        # lane's bounded check into a burst.
        result["complete_sets"] = []
        try:
            from . import polymarket_pairs
            checked_pairs = 0
            for row in clean:
                if checked_pairs >= 2 or stopped[0] \
                        or remaining() < 1 \
                        or result["books"] >= int(book_count):
                    break
                tokens = row.get("token_ids") or []
                if len(tokens) < 2:
                    continue
                yes_row = self.farm.one(
                    "SELECT * FROM polymarket_orderbooks WHERE "
                    "market_id=? AND token_id=? ORDER BY id DESC "
                    "LIMIT 1", (row["market_id"], tokens[0]))
                if yes_row is None or now - float(
                        yes_row.get("ts") or 0) > 600:
                    continue    # no fresh saved Yes book: skip
                raw, ok = fetch(lambda: self.client.orderbook(
                    tokens[1], deadline_ts))
                book1 = parse_orderbook(raw) if ok else None
                if not book1:
                    continue
                self._save_book(row, book1, self.clock(), index=1)
                result["books"] += 1
                no_row = self.farm.one(
                    "SELECT * FROM polymarket_orderbooks WHERE "
                    "id=(SELECT MAX(id) FROM "
                    "polymarket_orderbooks WHERE market_id=? "
                    "AND token_id=?)",
                    (row["market_id"], tokens[1]))
                trade, why = polymarket_pairs.execute(
                    self.farm, row, yes_row, no_row, now)
                result["complete_sets"].append(
                    {"market_id": row["market_id"],
                     "trade": bool(trade), "reason": why})
                checked_pairs += 1
        except Exception as e:
            result["complete_sets_error"] = "%s: %s" % (
                type(e).__name__, e)
        result["graded"] = self.grade_shadow(now=now)["graded"]
        result["requests"] = self._request_count() - before
        result["paused_until"] = self.client.paused_until() or None
        result["ok"] = not result["status"] and not stopped[0]
        result["notes"] = notes
        if not result["status"]:
            result["status"] = "ok"
        if paper["created"] or paper["filled"]:
            money = ("Paper: %d new, %d filled, %d settled."
                     % (len(paper["created"]), len(paper["filled"]),
                        len(paper["settled"])))
        elif not paper["on"]:
            money = "Paper picks are off, so this was recording only."
        elif paper["best"]:
            money = ("Paper on, no trade: best was %s %s, model "
                     "%.1f%%, ask %.1fc, edge %.1fc -- %s."
                     % (str(paper["best"]["side"]).title(),
                        paper["best"]["question"],
                        (paper["best"]["model_prob"] or 0) * 100,
                        (paper["best"]["ask"] or 0) * 100,
                        (paper["best"]["edge"] or 0) * 100,
                        paper["best"]["reason"]))
        else:
            money = ("Paper on, no trade: no crypto threshold market "
                     "could be modelled this check.")
        result["text"] = (
            "Polymarket: %d markets saved, %d clean, %d skipped "
            "with reasons, %d order books, %d requests. %s%s"
            % (result["markets"], result["clean"], result["skipped"],
               result["books"], result["requests"], money,
               (" " + (stopped[0] or " ".join(notes)))
               if stopped[0] or notes else ""))
        self._heartbeat(result["status"], result["text"],
                        {k: result[k] for k in (
                            "markets", "clean", "skipped", "books",
                            "requests")},
                        now, ok=result["ok"])
        return result

    def _request_count(self):
        row = self.farm.one(
            "SELECT COUNT(*) AS n FROM polymarket_requests")
        return int((row or {}).get("n") or 0)

    # -- shadow grading ---------------------------------------------------
    def grade_shadow(self, now=None):
        """Grade watched prices against real results, locally only.

        A market counts as decided only when it was later seen
        closed with decisive prices (one outcome at 99c or more).
        Anything else stays watching; no result is ever guessed.
        The poll fetches traded and watched markets back by id
        (closed=any), so this finally has real results to read.
        """
        now = self.clock() if now is None else now
        graded = 0
        rows = self.farm.q(
            "SELECT s.id,s.price_0,p.price_0 AS final_0,"
            "p.price_1 AS final_1 FROM polymarket_shadow s "
            "JOIN polymarket_markets m ON m.market_id=s.market_id "
            "JOIN polymarket_snapshots p ON p.market_id=s.market_id "
            "WHERE s.state='watching' AND m.closed=1 AND p.id=("
            "SELECT MAX(id) FROM polymarket_snapshots "
            "WHERE market_id=s.market_id)")
        for r in rows:
            f0, f1 = r["final_0"], r["final_1"]
            if f0 is None or f1 is None:
                continue
            if f0 >= 0.99 and f1 <= 0.01:
                outcome = 1.0
            elif f0 <= 0.01 and f1 >= 0.99:
                outcome = 0.0
            else:
                continue
            self.farm.ex(
                "UPDATE polymarket_shadow SET state='graded',"
                "outcome=?,brier=?,graded_ts=? WHERE id=?",
                (outcome, (float(r["price_0"]) - outcome) ** 2,
                 now, r["id"]))
            graded += 1
        return {"graded": graded}

    # -- paper money ------------------------------------------------------
    # One allowance, separate book: dynamic_picks is the only money
    # table, lane='polymarket' is this book, external_id links the
    # polymarket_signals row (paper-money/CONTRACT.md).
    def _table(self, name):
        return bool(self.farm.one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name=?", (name,)))

    def _picks(self):
        trading = getattr(self.farm, "trading", None)
        return getattr(trading, "picks", None) \
            if self._table("dynamic_picks") else None

    def _paper_enabled(self):
        picks = self._picks()
        try:
            return bool(picks and picks.enabled())
        except Exception:
            return False

    def _meta(self, key, value=None):
        if value is None:
            row = self.farm.one("SELECT value FROM polymarket_meta "
                                "WHERE key=?", (key,))
            return (row or {}).get("value")
        self.farm.ex("INSERT OR REPLACE INTO polymarket_meta "
                     "VALUES(?,?)", (key, str(value)))

    def _paper_rows(self, states=("pending", "open")):
        if not self._picks():
            return []
        return self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='polymarket' "
            "AND state IN (%s) ORDER BY id"
            % ",".join("?" * len(states)), states)

    def _coin_data(self, asset, now, cache):
        """Saved spot and 60-bar daily vol, or the plain reason not.

        Local tables only -- the coin lane's scans and the shadow
        lanes' closed daily bars. No request is made for a model.
        """
        if asset in cache:
            return cache[asset]
        out = (None, "no saved %s spot or daily bars" % asset)
        if self._table("spot_scans") \
                and self._table("shadow_daily_candles"):
            spot = self.farm.one(
                "SELECT ts,price FROM spot_scans WHERE product=? "
                "ORDER BY ts DESC LIMIT 1", (asset + "-USD",))
            bars = self.farm.q(
                "SELECT ts,close FROM shadow_daily_candles "
                "WHERE symbol=? ORDER BY ts DESC LIMIT ?",
                (asset, VOL_BARS + 1))[::-1]
            if spot and spot["price"] and len(bars) >= 41:
                age = now - float(spot["ts"])
                closes = [float(b["close"]) for b in bars
                          if b["close"]]
                rets = [math.log(closes[i] / closes[i - 1])
                        for i in range(1, len(closes))]
                if age > SPOT_MAX_AGE:
                    out = (None, "%s spot is %.0f minutes old"
                           % (asset, age / 60.0))
                elif now - float(bars[-1]["ts"]) > 4 * 86400:
                    out = (None, "%s daily bars are stale" % asset)
                elif len(rets) >= 40:
                    mean = sum(rets) / len(rets)
                    vol = math.sqrt(sum((r - mean) ** 2 for r in rets)
                                    / (len(rets) - 1))
                    if vol > 0:
                        out = ({"spot": float(spot["price"]),
                                "spot_ts": float(spot["ts"]),
                                "vol_daily": vol,
                                "vol_bars": len(rets)}, "")
        cache[asset] = out
        return out

    @staticmethod
    def _edge(prob, ask, fee_rate):
        return prob - ask - (fee_rate or 0.0) * ask * (1.0 - ask)

    def _evaluate(self, row, now, cache, busy_assets):
        """One crypto threshold market judged, numbers either way.

        Preliminary asks come from the Gamma page (Yes ask, and No
        ask is one dollar less the Yes bid); a passing candidate is
        rejudged on the real CLOB book before any intent, and again
        at the fill book. None means not a modelable question.
        """
        parsed = parse_crypto_market(row.get("question"))
        if not parsed:
            return None
        # The learned gates, owned by the edge analyst (edge.py);
        # the module constants are only their priors.
        bar = _edge_bar(self.farm)
        band = _prob_band(self.farm)
        vol_robust = _vol_robust(self.farm)
        reasons = []
        if not row.get("clean"):
            reasons += list(row.get("skip_reasons") or ["not clean"])
        if [str(x).lower() for x in row.get("outcomes") or []] \
                != ["yes", "no"]:
            reasons.append("outcomes are not Yes/No")
        days = ((row.get("end_ts") or now) - now) / 86400.0
        if horizon_reason(days):
            reasons.append(horizon_reason(days))
        coin, why = self._coin_data(parsed["asset"], now, cache)
        cand = dict(parsed, market_id=row["market_id"],
                    question=row.get("question") or "", days=days,
                    row=row, side=None, model_prob=None, ask=None,
                    edge=None, coin=coin)
        if not coin:
            reasons.append(why)
            cand.update(verdict="refused", reason="; ".join(reasons))
            return cand
        spot, strike = coin["spot"], parsed["strike"]
        if not 0.2 * spot <= strike <= 5.0 * spot:
            reasons.append("strike is not a plausible %s price"
                           % parsed["asset"])
        if parsed["kind"] == "touch_down" and strike >= spot:
            reasons.append("already at or through the dip price")
        if parsed["kind"] == "touch_up" and strike <= spot:
            reasons.append("already at or through the reach price")
        if parsed["asset"] in busy_assets:
            reasons.append("%s already has Polymarket paper money "
                           "working (one trade a coin)"
                           % parsed["asset"])
        yes = model_probability(parsed["kind"], spot, strike,
                                coin["vol_daily"], max(days, 0.01))
        bid, ask = row.get("best_bid"), row.get("best_ask")
        sides = []
        if yes is not None and ask is not None:
            sides.append(("yes", yes, ask))
        if yes is not None and bid is not None:
            sides.append(("no", 1.0 - yes, round(1.0 - bid, 6)))
        if not sides:
            reasons.append("no model probability or no quote")
            cand.update(verdict="refused", reason="; ".join(reasons))
            return cand
        side, prob, price = max(
            sides, key=lambda x: self._edge(x[1], x[2],
                                            row.get("fee_rate")))
        edge = self._edge(prob, price, row.get("fee_rate"))
        robust = []
        for factor in (1.0 - vol_robust, 1.0 + vol_robust):
            moved = model_probability(
                parsed["kind"], spot, strike,
                coin["vol_daily"] * factor, max(days, 0.01))
            robust.append(moved if side == "yes" else 1.0 - moved)
        robust_edge = self._edge(min(robust), price,
                                 row.get("fee_rate"))
        if not band[0] <= prob <= band[1]:
            reasons.append("model %.1f%% is outside the %.0f-%.0f%% "
                           "band where the model is trusted"
                           % ((prob * 100, band[0] * 100,
                               band[1] * 100)))
        if edge < bar:
            reasons.append("edge %.1fc after fees is under the %.0fc "
                           "bar" % (edge * 100, bar * 100))
        if robust_edge <= 0:
            reasons.append("edge dies with volatility moved %.0f%% "
                           "(%.1fc)" % (vol_robust * 100,
                                        robust_edge * 100))
        cand.update(side=side, model_prob=prob, ask=price, edge=edge,
                    robust_edge=robust_edge, yes_prob=yes,
                    verdict="refused" if reasons else "candidate",
                    reason="; ".join(reasons) or (
                        "model %.1f%% against a %.1fc ask, %.1fc of "
                        "edge after fees" % (prob * 100, price * 100,
                                             edge * 100)))
        return cand

    def _save_candidates(self, cands, now):
        """Only the latest check's candidates: the tab's truth, not
        another growing log. Trades and signals keep their history."""
        with self.farm.lock:
            self.farm.db.execute(
                "CREATE TABLE IF NOT EXISTS "
                "polymarket_candidate_history(market_id TEXT,ts REAL,"
                "question TEXT,side TEXT,model_prob REAL,ask REAL,"
                "edge REAL,verdict TEXT,reason TEXT,numbers TEXT)")
            self.farm.db.execute("DELETE FROM polymarket_candidates")
            for c in cands:
                numbers = {k: c.get(k) for k in (
                    "asset", "kind", "strike", "days", "robust_edge",
                    "yes_prob")}
                numbers.update(c.get("coin") or {})
                numbers.update(
                    liquidity=c["row"].get("liquidity"),
                    spread=c["row"].get("spread"),
                    fee_rate=c["row"].get("fee_rate"),
                    end_ts=c["row"].get("end_ts"))
                self.farm.db.execute(
                    "INSERT OR REPLACE INTO polymarket_candidates "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (c["market_id"], now, c["question"], c.get("side"),
                     c.get("model_prob"), c.get("ask"), c.get("edge"),
                     c["verdict"], c["reason"],
                     json.dumps(numbers, default=str)))
                self.farm.db.execute(
                    "INSERT INTO polymarket_candidate_history "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (c["market_id"], now, c["question"], c.get("side"),
                     c.get("model_prob"), c.get("ask"), c.get("edge"),
                     c["verdict"], c["reason"],
                     json.dumps(numbers, default=str)))
            self.farm.db.commit()

    def execute_market(self, market_id, now=None):
        """The lane execution step for ONE picker take
        (architecture.py, Joshua's D1 ruling 2026-12-20): this
        market alone, re-judged end to end on its real CLOB book
        through the same _evaluate / _intent / _create_paper /
        _fill_pending path poll_cycle runs for its own
        candidates -- no shortcut around any gate, fee or bar.
        Returns {"outcome", "reason", "pick_id"}: "executed" (a
        paper pick was created through the normal path and its
        fill attempted on this book), "refused" (the lane's own
        gates said no; the reason is the lane's) or "closed"
        (the market is gone, so there is nothing to judge)."""
        now = self.clock() if now is None else now
        from .control import entries_held, hold_reason
        if self._stopped():
            return {"outcome": "refused", "pick_id": None,
                    "reason": "the Polymarket lane is stopped or "
                              "switched off, so it took nothing"}
        if entries_held(self.farm):
            return {"outcome": "refused", "pick_id": None,
                    "reason": hold_reason(self.farm)}
        if not self._paper_enabled():
            return {"outcome": "refused", "pick_id": None,
                    "reason": "dynamic paper picks are off, so "
                              "the Polymarket lane executed "
                              "nothing"}
        found = self.client.markets_by_id([market_id])
        rows = [r for r in (parse_market(m) for m in found or [])
                if r and r["market_id"] == str(market_id)]
        if not rows:
            return {"outcome": "closed", "pick_id": None,
                    "reason": "the venue no longer returns "
                              "market %s; it is gone, so there "
                              "is nothing to re-judge" % market_id}
        clean, skipped = scan_markets(rows, now)
        row = (clean + skipped)[0]
        # The judged market goes on the lane's saved page, as
        # in poll_cycle: the pick's own crew reads the market's
        # latest snapshot (open, active, clean) from there.
        self._save_page([row], now)
        counts = {}
        for pick in self._paper_rows():
            signal = self.farm.one(
                "SELECT asset FROM polymarket_signals WHERE "
                "id=?", (pick["external_id"],))
            if signal:
                counts[signal["asset"]] = \
                    counts.get(signal["asset"], 0) + 1
        open_limit = _max_open_per_coin(self.farm)
        busy = {asset for asset, n in counts.items()
                if n >= open_limit}
        cache = {}
        cand = self._evaluate(row, now, cache, busy)
        if cand is None:
            return {"outcome": "refused", "pick_id": None,
                    "reason": "the Polymarket lane's model "
                              "prices crypto threshold markets "
                              "only; market %s is not one, so "
                              "the lane cannot take it"
                              % market_id}
        if cand.get("verdict") != "candidate":
            return {"outcome": "refused", "pick_id": None,
                    "reason": cand.get("reason") or (
                        "the Polymarket lane refused market %s "
                        "on its current numbers" % market_id)}
        index = 0 if cand["side"] == "yes" else 1
        raw_book = self.client.orderbook(row["token_ids"][index])
        book = parse_orderbook(raw_book) if raw_book else None
        if not book:
            return {"outcome": "refused", "pick_id": None,
                    "reason": "no real order book came back "
                              "for market %s, so nothing was "
                              "taken" % market_id}
        book_id = self._save_book(row, book, self.clock(),
                                  index=index)
        # This check's candidate goes on the lane's record
        # before any intent, exactly as in poll_cycle: the
        # pick's own crew reads the candidate verdict from
        # there, and the tab shows the latest check's truth.
        self._save_candidates([cand], now)
        self._register_variant(now)
        intent, detail = self._intent(cand, book, book_id, now)
        if not intent:
            return {"outcome": "refused", "pick_id": None,
                    "reason": detail}
        created, skipped_why = self._create_paper([intent], now)
        if not created:
            return {"outcome": "refused", "pick_id": None,
                    "reason": skipped_why[0] if skipped_why else
                    "capital allocation gave this take $0"}
        pick_id = created[0]["pick_id"]
        pick = self.farm.one(
            "SELECT * FROM dynamic_picks WHERE id=?", (pick_id,))
        fill_note = ""
        if pick:
            try:
                self._fill_pending(pick, book, now, cache)
            except Exception as e:
                fill_note = (" Its fill attempt on that book "
                             "failed and is recorded: %s: %s."
                             % (type(e).__name__, e))
                try:
                    from .architecture import record_process_event
                    record_process_event(
                        self.farm, "polymarket_lane.execute_market",
                        "error",
                        "The Polymarket lane's fill attempt for "
                        "pick %d (picker take on market %s) "
                        "failed: %s: %s. The pick stands in the "
                        "lane's record; the failure is recorded "
                        "here, not swallowed."
                        % (pick_id, market_id,
                           type(e).__name__, e),
                        platform="polymarket",
                        market_key=str(market_id),
                        payload={"pick_id": pick_id,
                                 "error_type": type(e).__name__,
                                 "error": str(e)}, now=now)
                except Exception:
                    pass
        return {"outcome": "executed", "pick_id": pick_id,
                "reason": "The Polymarket lane re-judged market "
                          "%s on its real book and took it "
                          "through its normal paper path: pick "
                          "%d created and its fill attempted on "
                          "that book.%s"
                          % (market_id, pick_id, fill_note)}

    def _register_variant(self, now):
        from .control import ensure_schema as control_schema
        from .control import register_variant
        control_schema(self.farm)
        if self.farm.one("SELECT variant_id FROM strategy_registry "
                         "WHERE variant_id=?", (PAPER_VARIANT,)):
            return
        import hashlib
        from pathlib import Path
        register_variant(
            self.farm, PAPER_VARIANT, LANE,
            hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            {"model": "no-drift lognormal, reflection barrier or "
                      "terminal, 60 closed daily bars",
             "edge_after_fee_gte": EDGE_BAR, "prob_band": PROB_BAND,
             "vol_robust": VOL_ROBUST, "horizon_days": HORIZON_DAYS,
             "sizing": "half Kelly of allowance, best-ask depth, "
                       "evidence factor in Risk",
             "fill": "same-cycle real book, same gates rejudged",
             "exit": "settlement, or full sale at a 97c+ bid",
             "one_trade_per_coin": True},
            "crypto threshold markets", "crypto-threshold",
            "five-minute poll; approved picks attempt a fill now",
            FEE_VERSION, "saved coin scans and daily bars",
            now=now, status="shadow")

    def _intent(self, cand, book, book_id, now):
        """A passing candidate on its real book -> (intent, signal
        id), or (None, plain refusal with the book's numbers)."""
        row, coin = cand["row"], cand["coin"]
        asks = book.get("asks") or []
        if not asks:
            return None, "the real book has nobody selling"
        ask, depth = asks[0]
        # Band calibration: the graded record in this chance's own
        # probability band corrects the model probability itself
        # before edge, sizing and expectancy are figured -- learning
        # is not only a bar or a size any more.  No graded record
        # leaves the raw number standing, and says so on the pick.
        try:
            # The Polymarket ANALYZER team applies the history
            # crew's band correction; the picker never reads
            # learning directly (architecture.py).
            from .architecture import AnalyzerTeam
            band = AnalyzerTeam(self.farm, "polymarket", ensure=False).calibrate(
                cand["model_prob"], price=ask, side=cand["side"],
                now=now)
        except Exception:
            band = None
        prob_used = (band or {}).get("prob") or cand["model_prob"]
        edge = self._edge(prob_used, ask, row["fee_rate"])
        spread = (ask - book["best_bid"]
                  if book.get("best_bid") is not None else None)
        # The packet worker's proven counter for this cell
        # (packet_learning.py, riding on the band record): a
        # counter proven on held-out packet record demands its
        # measured shortfall on top of the lane's bar.  A
        # stand-down counter already pulled the chance to the
        # price in band calibration, so its edge fails any bar;
        # either way the refusal below names the counter.
        counter = (band or {}).get("packet_counter") or {}
        bar = _edge_bar(self.farm)
        if counter.get("kind") == "extra_demand" \
                and counter.get("extra_demand"):
            bar += float(counter["extra_demand"])
        if edge < bar:
            why = ("on the real book: model %.1f%%, ask %.1fc, "
                   "edge %.1fc after fees%s -- no trade"
                   % (cand["model_prob"] * 100, ask * 100,
                      edge * 100,
                      ", spread %.1fc" % (spread * 100)
                      if (spread or 0) > TRADE_MAX_SPREAD
                      else ""))
            if (band or {}).get("steering", {}).get("verdict") \
                    == "pulled":
                # The record says why the gap was not trusted:
                # steering pulled the chance to the price, so
                # there was no edge to take (accuracy.py).
                why += " " + (band.get("plain") or "")
            if counter:
                why += " Packet counter: " \
                    + (counter.get("plain") or "")
            return None, why
        # Sizing comes from the sizing worker (sizing.py), the
        # one authority for binary pick sizes: it sizes this
        # pick from the GBM family's own measured record -- its
        # settled per-dollar returns, shrunk by that record's
        # own sample size and spread -- against THIS platform's
        # cash, never the unified allowance.  That is the
        # governor principle (allocation.py's voice): the worker
        # that measured the record decides the size, and no
        # fraction, multiplier or fixed factor of anyone else's
        # invention is stacked on top.  A family whose measured
        # record earns no size stands down here, with the
        # worker's numbers as the refusal.  The governor's
        # blocked verdict below stays exactly as it was: it is
        # a protection (cooldown / lockout), not a size.  The
        # packet counter's size_factor no longer multiplies
        # anything -- packet evidence reaches size through the
        # family record its grading helped build, and its
        # extra_demand on the edge bar above still applies.
        gov = self._governor(now)
        if gov and gov.get("blocked"):
            return None, ("the sizing governor has this lane "
                          "paused -- %s" % (gov.get("reason") or
                                             "protection"))
        fee_per_unit = taker_fee(1, ask, row["fee_rate"],
                                 row.get("fee_exponent"))
        if fee_per_unit is None:
            return None, "fee schedule unknown, so no trade"
        from . import money as _money
        platform_cash = _money.cash_available(self.farm.db,
                                              "polymarket")
        if platform_cash is None:
            return None, ("the Polymarket platform account is "
                          "not started, so no trade")
        minimum = int(math.ceil(book.get("min_order_size")
                                or row.get("min_order_size") or 1))
        from . import sizing as _sizing
        sized = _sizing.size_for(
            self.farm, lane=LANE, family=PAPER_VARIANT,
            prob=prob_used, price=ask, fee_per_unit=fee_per_unit,
            platform_cash=platform_cash, min_qty=minimum, now=now)
        if not sized.get("sized"):
            return None, (sized.get("reason")
                          or "the sizing worker stood this family "
                          "down on its measured record")
        qty = int(min(depth, int(sized.get("qty") or 0)))
        if qty < minimum:
            return None, ("the real book's depth cuts the sized "
                          "%d shares to %d, under the %d share "
                          "minimum" % (int(sized.get("qty") or 0),
                                       qty, minimum))
        fee = taker_fee(qty, ask, row["fee_rate"],
                        row.get("fee_exponent"))
        if fee is None:
            return None, "fee schedule unknown, so no trade"
        index = 0 if cand["side"] == "yes" else 1
        numbers = {k: cand.get(k) for k in (
            "asset", "kind", "strike", "days", "robust_edge",
            "yes_prob")}
        numbers.update(coin, book_ask=ask, book_depth=depth,
                       book_spread=spread,
                       shares=qty, fee=fee, min_order_size=minimum,
                       band_calibration=band,
                       model_prob_used=prob_used,
                       sizing=sized)
        signal_id = self.farm.ex(
            "INSERT INTO polymarket_signals(ts,market_id,variant_id,"
            "state,side,outcome,token_id,question,asset,kind,strike,"
            "end_ts,spot,spot_ts,vol_daily,model_prob,decision_price,"
            "edge,fee_rate,fee_exponent,book_id,numbers,reason) "
            "VALUES(%s)" % ",".join("?" * 23),
            (now, cand["market_id"], PAPER_VARIANT, "pending_fill",
             cand["side"], row["outcomes"][index],
             row["token_ids"][index], cand["question"],
             cand["asset"], cand["kind"], cand["strike"],
             row.get("end_ts"), coin["spot"], coin["spot_ts"],
             coin["vol_daily"], cand["model_prob"], ask, edge,
             row["fee_rate"], row.get("fee_exponent"), book_id,
             json.dumps(numbers, default=str), cand["reason"]))
        from . import risk as capital
        capacity = round(qty * ask + fee, 6)
        return capital.make_intent(
            intent_key="polymarket:%s:%s" % (PAPER_VARIANT, signal_id),
            variant_id=PAPER_VARIANT, lane=LANE,
            symbol=cand["market_id"], side=cand["side"], price=ask,
            fee_schedule_version=FEE_VERSION,
            capacity_dollars=capacity,
            expectancy_dollars=round(qty * (prob_used - ask)
                                     - fee, 6),
            expectancy_source="crypto threshold model edge, band-"
                              "calibrated from the graded record, "
                              "unproven",
            uncertainty_dollars=None,
            holding_days=max(cand["days"], 0.01),
            data_ts=coin["spot_ts"],
            max_data_age_seconds=SPOT_MAX_AGE,
            correlation_group="polymarket-%s" % cand["asset"].lower(),
            signal_ts=now, signal_id=signal_id,
            max_loss_dollars=capacity, loss_policy="full_stake",
            quantity=qty, fee_rate=row["fee_rate"],
            fee_exponent=row.get("fee_exponent"), edge=edge,
            base_edge_bar=_edge_bar(self.farm), model_prob=prob_used,
            claimed_fee_dollars=fee, fee_kind="taker",
            source="polymarket-clob-book", sizing=sized,
            invalidation="the market resolves; sized by the "
            "family's measured record, there is no stop on a "
            "binary",
            exit_plan="settlement automatically, or a full sale into "
            "a 97c-or-better real bid; planned sells never need "
            "approval"), signal_id

    def _polymarket_crew(self, signal, intent, alloc, dollars, now):
        """The per-pick core crew, doing its jobs before any money
        is reserved -- the same real crew contract the Kalshi fix
        uses (shadow._kalshi_crew), judged on this lane's own saved
        data: the Gamma market and its clean snapshot, the real
        CLOB book behind the signal, the saved coin spot and daily
        bars the model ran on, the market's own fee schedule, Risk's
        verdict and the actual cash room. Paper money is the only
        fake part. Returns (passed checks, refusal or None); the
        checks written on the pick are these exact results, never
        labels added after the fact."""
        picks = self._picks()
        try:
            saved = json.loads(signal.get("numbers") or "{}")
        except ValueError:
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        prob = fnum(signal.get("model_prob"))
        ask = fnum(signal.get("decision_price"))
        edge = fnum(signal.get("edge"))
        end_ts = fnum(signal.get("end_ts"))
        spot_ts = fnum(signal.get("spot_ts"))
        days = (end_ts - now) / 86400.0 if end_ts is not None else None
        fee = taker_fee(intent.get("quantity"), ask,
                        signal.get("fee_rate"),
                        signal.get("fee_exponent")) \
            if intent.get("quantity") and ask else None
        market = self.farm.one(
            "SELECT * FROM polymarket_markets WHERE market_id=?",
            (signal.get("market_id"),))
        snap = self.farm.one(
            "SELECT clean,spread,liquidity FROM polymarket_snapshots "
            "WHERE market_id=? ORDER BY id DESC LIMIT 1",
            (signal.get("market_id"),))
        cand = self.farm.one(
            "SELECT verdict FROM polymarket_candidates "
            "WHERE market_id=?", (signal.get("market_id"),))
        book = self.farm.one(
            "SELECT ts,best_bid,best_ask FROM polymarket_orderbooks "
            "WHERE id=?", (signal.get("book_id"),)) \
            if signal.get("book_id") else None
        room = (alloc.get("numbers") or {}).get("room") or {}
        risk_numbers = {}
        if alloc.get("intent_id"):
            try:
                row = self.farm.one(
                    "SELECT numbers FROM risk_decisions "
                    "WHERE intent_id=? ORDER BY ts DESC",
                    (alloc["intent_id"],))
                risk_numbers = json.loads(row["numbers"] or "{}") \
                    if row else {}
            except Exception:
                risk_numbers = {}
        bar = (alloc.get("numbers") or {}).get("judged_edge_bar")
        bar = _edge_bar(self.farm) if bar is None else float(bar)
        band = _prob_band(self.farm)
        limits = picks.effective_limits()
        spot_age = None if spot_ts is None else now - spot_ts
        signal_age = now - float(signal.get("ts") or now)
        busy_rows = self.farm.q(
            "SELECT p.id FROM dynamic_picks p "
            "JOIN polymarket_signals s ON s.id=p.external_id "
            "WHERE p.lane='polymarket' AND p.state IN ('pending',"
            "'open') AND s.asset=?", (signal.get("asset"),))
        busy = (busy_rows[0] if len(busy_rows)
                >= _max_open_per_coin(self.farm) else None)
        from .control import entries_held
        checks = [
            ("Coordinator",
             not self.farm.trading.is_stopped()
             and not entries_held(self.farm)
             and picks.enabled(),
             "Pick opened under the one allowance; every role "
             "below must pass before money is reserved.",
             "New trades are stopped, held, or dynamic picks "
             "are off.",
             {"allowance": limits.get("allowance"),
              "bounds_mode": limits.get("bounds_mode")}),
            ("Eyes/Data",
             bool(signal.get("book_id")) and book is not None
             and saved.get("spot") is not None
             and saved.get("book_ask") is not None
             and bool(signal.get("token_id")),
             "Gamma market, the real CLOB book behind this signal, "
             "saved coin spot and closed daily bars in hand.",
             "Incomplete saved data; unknown means stop.",
             {"book_id": signal.get("book_id"),
              "spot": saved.get("spot"),
              "book_ask": saved.get("book_ask"),
              "book_depth": saved.get("book_depth"),
              "token_saved": bool(signal.get("token_id"))}),
            ("Data Check",
             spot_age is not None and -60 <= spot_age <= SPOT_MAX_AGE
             and -60 <= signal_age <= 900
             and book is not None
             and -60 <= now - float(book.get("ts") or now)
             <= SPOT_MAX_AGE,
             "Spot, signal and real book are fresh for this lane "
             "(spot under %.0f minutes old)." % (SPOT_MAX_AGE / 60.0),
             "Spot, signal or book is too old to judge.",
             {"spot_age_seconds": spot_age,
              "signal_age_seconds": signal_age,
              "book_ts": book.get("ts") if book else None,
              "spot_ts": spot_ts}),
            ("Scanner",
             bool(cand and cand.get("verdict") == "candidate")
             and signal.get("variant_id") == PAPER_VARIANT,
             "This check's scanner judged this market a candidate "
             "and the registered variant wrote the signal.",
             "No candidate verdict from this check backs this "
             "pick.",
             {"variant_id": signal.get("variant_id"),
              "candidate_verdict": cand.get("verdict")
              if cand else None,
              "signal_id": signal.get("id")}),
            ("Market State",
             bool(market) and not market.get("closed")
             and market.get("active") != 0
             and market.get("accepting_orders") != 0
             and bool(snap and snap.get("clean"))
             and end_ts is not None and end_ts > now,
             "Market open, active, accepting orders, and its "
             "latest snapshot is clean.",
             "Market is closed, inactive, not accepting orders, "
             "or not clean.",
             {"market_id": signal.get("market_id"),
              "closed": market.get("closed") if market else None,
              "clean": snap.get("clean") if snap else None,
              "end_ts": end_ts}),
            ("Timeframe",
             days is not None and horizon_reason(days) is None,
             "Crypto-threshold timeframe: %.2f day(s) left, judged "
             "again on a fresh book at the fill." % (days or 0),
             "Market is closed or its end is unknown.",
             {"timeframe": "crypto-threshold", "days_left": days,
              "end_ts": end_ts}),
            ("Analyst/Fair Value",
             prob is not None and band[0] <= prob <= band[1]
             and saved.get("spot") is not None
             and signal.get("strike") is not None
             and fnum(signal.get("vol_daily")) is not None,
             "Lognormal model chance %.1f%% from the saved spot, "
             "strike and 60 closed daily bars, inside the "
             "%.0f-%.0f%% band where the model is trusted."
             % ((prob or 0) * 100, band[0] * 100,
                band[1] * 100),
             "No model chance, or it sits outside the trusted "
             "band; nothing guessed.",
             {"model_prob": prob, "price": ask,
              "spot": saved.get("spot"),
              "strike": signal.get("strike"),
              "vol_daily": signal.get("vol_daily"),
              "vol_bars": saved.get("vol_bars")}),
            ("Timing/Opportunity",
             end_ts is not None and end_ts > now
             and spot_age is not None and spot_age <= SPOT_MAX_AGE,
             "Judged this check with %.2f day(s) left and a fresh "
             "spot; the fill book is rejudged from scratch."
             % (days or 0),
             "No time left, or the spot is too old to act on.",
             {"days_left": days, "end_ts": end_ts,
              "spot_age_seconds": spot_age}),
            ("Strategy",
             edge is not None and edge >= bar
             and fnum(saved.get("robust_edge")) is not None
             and float(saved["robust_edge"]) > 0,
             "Edge after the market's own fee %.2f cents clears "
             "the %.2f-cent bar and survives volatility moved "
             "%.0f%% either way (%.2f cents)."
             % ((edge or 0) * 100, bar * 100,
                _vol_robust(self.farm) * 100,
                float(saved.get("robust_edge") or 0) * 100),
             "Edge after fees is under the bar, or dies with "
             "volatility moved.",
             {"edge": edge, "min_edge": bar,
              "robust_edge": saved.get("robust_edge")}),
            ("Fees/Liquidity",
             fee is not None
             and fnum(saved.get("book_depth")) is not None
             and float(saved["book_depth"]) >= float(
                 saved.get("min_order_size") or 1)
             and snap is not None
             and fnum(snap.get("liquidity")) is not None
             and float(snap["liquidity"]) >= _scan_liquidity(self.farm)
             and fnum(saved.get("book_spread")) is not None
             and float(saved["book_spread"]) <= MAX_SPREAD,
             "The market's own taker fee is verified ($%.4f at "
             "capacity), real best-ask depth %s shares, liquidity "
             "$%s, book spread %.1fc."
             % (fee or 0, saved.get("book_depth"),
                snap.get("liquidity") if snap else None,
                float(saved.get("book_spread") or 0) * 100),
             "Fee schedule unknown or unverified, no real depth, "
             "thin liquidity, or a wide book.",
             {"fee_at_capacity": fee,
              "fee_rate": signal.get("fee_rate"),
              "book_depth": saved.get("book_depth"),
              "book_spread": saved.get("book_spread"),
              "liquidity": snap.get("liquidity") if snap else None,
              "min_order_size": saved.get("min_order_size")}),
            ("Accuracy/History",
             alloc.get("risk_ok") is not False,
             "Evidence verdict read by Risk: %s; learning and "
             "proof size this pick, a benched or proven-negative "
             "band gets $0." % (risk_numbers.get("evidence_class")
                                or "unproven"),
             "Risk refused the evidence behind this pick.",
             {"evidence_class": risk_numbers.get("evidence_class"),
              "proof": risk_numbers.get("proof"),
              "learning": risk_numbers.get("learning")}),
            ("Portfolio",
             busy is None
             and all(dollars <= float(room[k]) + 1e-6
                     for k in ("cash", "shared_bet_context")
                     if room.get(k) is not None),
             "Actual cash and money already working allow "
             "$%.2f; this coin has no other Polymarket paper "
             "money working (one trade a coin)." % dollars,
             "No actual cash for this size, or this coin already "
             "has Polymarket paper money working.",
             {"room": room, "dollars": dollars,
              "group": intent.get("correlation_group"),
              "busy_pick_id": busy.get("id") if busy else None}),
            ("Risk",
             alloc.get("risk_ok") is not False and dollars > 0
             and (room.get("own_capacity") is None
                  or dollars <= float(room["own_capacity"]) + 1e-6),
             "Independent Risk passed it at full stake; this "
             "trade gets its own loss, pause and profit plan.",
             "Independent Risk refused this pick or its size.",
             {"risk_ok": alloc.get("risk_ok"),
              "risk_reasons": alloc.get("risk_reasons"),
              "max_loss_dollars": dollars,
              "caps": risk_numbers.get("caps")}),
        ]
        passed = []
        for role, ok, yes, no, numbers in checks:
            if not ok:
                return passed, "%s refused: %s" % (role, no)
            passed.append((role, yes, numbers))
        return passed, None

    def _monitor_open(self, pick, book, now):
        """The open-trade monitor for one Polymarket pick, on the
        real book this check fetched: the planned sale runs first
        (automatic, in _early_sell); otherwise an Exit Manager HOLD
        is written with the book's own numbers and the trade's
        monitor state is refreshed. This is current monitoring of
        a live trade, recorded at the time it happens."""
        sold = self._early_sell(pick, book, now)
        if sold:
            try:
                from .architecture import PickTeam
                PickTeam(self.farm, pick).record(
                    "exit", "This pick's own team: the planned sale "
                    "ran on the real book this check.", {}, now)
            except Exception:
                pass
            return sold
        try:
            plan = json.loads(pick.get("plan") or "{}")
        except ValueError:
            plan = {}
        shares = float(pick.get("remaining")
                       or pick.get("filled") or 0.0)
        numbers = {"best_bid": book.get("best_bid"),
                   "best_ask": book.get("best_ask"),
                   "book_ts": book.get("book_ts"),
                   "early_sell_bid": plan.get("early_sell_bid")
                   or EARLY_SELL_BID,
                   "shares": shares,
                   "end_ts": None}
        signal = self.farm.one(
            "SELECT end_ts FROM polymarket_signals WHERE id=?",
            (pick["external_id"],))
        if signal:
            numbers["end_ts"] = signal.get("end_ts")
        self.farm.ex(
            "UPDATE dynamic_picks SET monitor_state='HOLD' "
            "WHERE id=? AND state='open'", (pick["id"],))
        self._picks()._role(
            pick["id"], "Exit Manager", "hold",
            "Watched this check on the real book: best bid %s, "
            "planned sale needs %.2fc or better for every share, "
            "otherwise settlement under its own plan. Planned "
            "sells stay automatic."
            % (("%.1fc" % (book["best_bid"] * 100))
               if book.get("best_bid") is not None else "missing",
               float(numbers["early_sell_bid"]) * 100),
            numbers, now)
        self._picks()._keeper_sync(pick["id"], now)
        try:
            from .architecture import PickTeam
            PickTeam(self.farm, pick).record(
                "hold", "This pick's own team watched it on the "
                "real book this check: still good under its own "
                "plan, planned sale not yet met.", numbers, now)
        except Exception:
            pass
        return None

    def _create_paper(self, intents, now):
        from .control import entries_held
        picks = self._picks()
        if not intents or entries_held(self.farm) \
                or self.farm.trading.is_stopped() \
                or not picks.enabled():
            for i in intents:
                self.farm.ex("UPDATE polymarket_signals SET "
                             "state='refused' WHERE id=?",
                             (i["signal_id"],))
            return [], ["entries held, stopped, or dynamic paper "
                        "picks off"] if intents else []
        from . import risk as capital
        out = capital.allocate(self.farm, intents, now=now,
                               cycle_key="polymarket-%s" % now)
        by_key = {a["intent_key"]: a for a in out["allocations"]}
        created, skipped = [], []
        for intent in intents:
            alloc = by_key.get(intent["intent_key"]) or {}
            dollars = float(alloc.get("dollars") or 0.0)
            signal = self.farm.one(
                "SELECT * FROM polymarket_signals WHERE id=?",
                (intent["signal_id"],))
            if not dollars or not signal:
                self.farm.ex("UPDATE polymarket_signals SET "
                             "state='refused',reason=? WHERE id=?",
                             (alloc.get("reason") or "$0",
                              intent["signal_id"]))
                skipped.append(alloc.get("reason") or "$0")
                continue
            if self.farm.one("SELECT id FROM dynamic_picks WHERE "
                             "lane='polymarket' AND external_id=?",
                             (signal["id"],)):
                continue
            # The real per-pick core crew judges BEFORE any money
            # is reserved: a refusal creates no pick, releases the
            # allocation and refuses the signal in plain words.
            crew, refusal = self._polymarket_crew(
                signal, intent, alloc, dollars, now)
            if refusal:
                if alloc.get("intent_id"):
                    try:
                        self.farm.ex(
                            "UPDATE capital_allocations SET dollars=0,"
                            "reason=? WHERE intent_id=? AND cycle_key=?",
                            ("$0: " + refusal, alloc["intent_id"],
                             out.get("cycle_key")))
                    except Exception:
                        pass
                self.farm.ex("UPDATE polymarket_signals SET "
                             "state='refused',reason=? WHERE id=?",
                             (refusal, signal["id"]))
                skipped.append(refusal)
                continue
            numbers = {"strategy_variant_id": PAPER_VARIANT,
                       "polymarket_signal_id": signal["id"],
                       "market_id": signal["market_id"],
                       "question": signal["question"],
                       "asset": signal["asset"],
                       "kind": signal["kind"],
                       "strike": signal["strike"],
                       "end_ts": signal["end_ts"],
                       "source": "polymarket-clob-book",
                       "fee_schedule_version": FEE_VERSION,
                       "timeframe": "crypto-threshold",
                       "vol": signal["vol_daily"],
                       "allocation": alloc.get("reason"),
                       "judged_edge_bar": (alloc.get("numbers") or {}).get("judged_edge_bar"),
                       "evidence": (alloc.get("numbers") or {})
                       .get("room", {}).get("evidence"),
                       "learning": (alloc.get("numbers") or {}).get("learning"),
                       "learning_trail": (((alloc.get("numbers") or {}).get("learning") or {}).get("all_data") or {}).get("learning_trail"),
                       "band_calibration": (json.loads(
                           signal["numbers"] or "{}")
                           .get("band_calibration")),
                       "signal": json.loads(signal["numbers"]
                                            or "{}")}
            plan = {"loss_plan": intent["invalidation"],
                    "exit_plan": intent["exit_plan"],
                    "dollars": round(dollars, 2),
                    "stop_loss_dollars": round(dollars, 2),
                    "profit_dollars": round(
                        float(intent.get("quantity") or 0)
                        * (1.0 - float(signal["decision_price"]))
                        * dollars / float(
                            intent["capacity_dollars"]), 2)
                    if intent.get("capacity_dollars") else 0.0,
                    "exit_seconds_left": round(
                        float(signal["end_ts"]) - now, 1)
                    if signal.get("end_ts") else None,
                    "max_loss_dollars": round(dollars, 2),
                    "early_sell_bid": round(min(0.99, max(signal["decision_price"] + 0.03, signal["model_prob"] + (1-signal["model_prob"]) * (0.35 + 0.3 * float(((numbers.get("learning") or {}).get("all_data_size_factor") or 1.0))))), 4),
                    "own_settings": {"size_dollars": dollars, "bar": numbers.get("judged_edge_bar"), "price": signal["decision_price"], "fee_rate": signal["fee_rate"], "learning_trail": numbers.get("learning_trail"), "why": alloc.get("reason")},
                    "settings_source": "this market only: model, real book, own fee, time, learning records, actual cash and competing picks",
                    "planned_sells_automatic": True}
            why = ("Paper money in, evidence-sized: $%.2f from the "
                   "main fake allowance on %s -- %s. Model %.1f%% "
                   "against a %.1fc real ask, %.1fc of edge after "
                   "the market's own fee. A fill is attempted now "
                   "on that real book, rejudged; planned exit is "
                   "automatic, "
                   "kill is emergency/manual only."
                   % (dollars, signal["side"].title(),
                      signal["question"], signal["model_prob"] * 100,
                      signal["decision_price"] * 100,
                      signal["edge"] * 100))
            pid = self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,"
                "side,group_key,state,price,model_prob,"
                "calibrated_prob,edge,dollars,max_loss,expected,"
                "reason,numbers,external_id,plan,monitor_state) "
                "VALUES(%s)" % ",".join("?" * 19),
                (now, LANE, signal["market_id"], PAPER_VARIANT,
                 signal["side"], intent["correlation_group"],
                 "pending", signal["decision_price"],
                 signal["model_prob"],
                 (json.loads(signal["numbers"] or "{}")
                  .get("band_calibration") or {}).get("prob"),
                 signal["edge"], round(dollars, 6),
                 round(dollars, 6),
                 round(intent["expectancy_dollars"] * dollars
                       / intent["capacity_dollars"], 6),
                 why, json.dumps(numbers, default=str),
                 signal["id"], json.dumps(plan), "HOLD"))
            from .records import (assign_trade_keeper,
                                  sync_trade_record)
            assign_trade_keeper(self.farm.db, pid, now)
            # The crew's own passed checks, in ROLES order, then
            # the remaining core crew exactly as the Kalshi path
            # writes them: Sizing, the Exit Manager's plan, Paper
            # Execution waiting for the real fill book, and Grader
            # / Memory not reached until the trade finishes.
            for role, text, role_numbers in crew:
                picks._role(pid, role, "pass", text,
                            role_numbers, now)
            picks._role(pid, "Sizing/Allocator", "pass",
                        alloc.get("reason") or why,
                        {"dollars": dollars, "allocation": alloc},
                        now)
            picks._role(pid, "Exit Manager", "pass",
                        "Own exit plan set before entry, checked "
                        "again every check while the trade is in: "
                        + intent["exit_plan"], plan, now)
            picks._role(pid, "Paper Execution", "wait",
                        "Queued paper money only. It can only fill "
                        "now on the real book already in hand, "
                        "rejudged from scratch; never an instant "
                        "invented fill.",
                        {"decision_price": signal["decision_price"],
                         "signal_id": signal["id"]}, now)
            for role in ("Grader", "Memory/Dreaming"):
                picks._role(pid, role, "not_reached",
                            "Not reached yet: the trade is not "
                            "finished, so grading and memory come "
                            "when it is.",
                            {"dollars": dollars,
                             "price": signal["decision_price"]}, now)
            sync_trade_record(self.farm.db, pid, now)
            created.append({"pick_id": pid,
                            "market_id": signal["market_id"],
                            "question": signal["question"],
                            "side": signal["side"],
                            "dollars": round(dollars, 2),
                            "model_prob": signal["model_prob"],
                            "ask": signal["decision_price"],
                            "edge": signal["edge"]})
        return created, skipped

    def _no_fill(self, pick, why, now, numbers=None):
        self.farm.ex("UPDATE dynamic_picks SET state='no_fill',"
                     "remaining=0,reason=? WHERE id=?",
                     (why, pick["id"]))
        self.farm.ex("UPDATE polymarket_signals SET state='no_fill',"
                     "reason=? WHERE id=?", (why, pick["external_id"]))
        self._picks()._role(pick["id"], "Paper Execution", "refuse",
                            why, numbers or {}, now)

    def _fill_pending(self, pick, book, now, cache):
        """A real book, same gates from scratch. The model is run
        again on the fresh spot, never the decision probability,
        and every ask level taken must still clear the edge bar
        after the market's own exact taker fee and survive
        volatility moved VOL_ROBUST, inside the probability band,
        the trade spread and the model horizon. Same-cycle fills
        passed these seconds ago; a pending pick that lingered
        (a crash, a starved request budget) is where they bite --
        it used to skip the horizon, spread and robustness gates.
        Edge gone, stale spot, thin depth or a closed market fills
        nothing; partial depth fills partially."""
        signal = self.farm.one(
            "SELECT * FROM polymarket_signals WHERE id=?",
            (pick["external_id"],))
        if not signal:
            return None
        coin, why = self._coin_data(signal["asset"], now, cache)
        days = ((signal["end_ts"] or now) - now) / 86400.0
        if not coin:
            self._no_fill(pick, "No fill: %s. No fake money went in."
                          % (why or "no fresh coin data"), now)
            return None
        if horizon_reason(days):
            self._no_fill(
                pick, "No fill: %s, so a stale decision never "
                "buys anyway. No fake money went in."
                % horizon_reason(days), now, {"days": days})
            return None

        def chance(vol):
            yes = model_probability(signal["kind"], coin["spot"],
                                    signal["strike"], vol, days)
            return None if yes is None else (
                yes if signal["side"] == "yes" else 1.0 - yes)
        prob = chance(coin["vol_daily"])
        vol_robust = _vol_robust(self.farm)
        moved = [chance(coin["vol_daily"] * factor)
                 for factor in (1.0 - vol_robust, 1.0 + vol_robust)]
        if prob is None or None in moved:
            self._no_fill(pick, "No fill: the model cannot price "
                          "this market at the fill book. No fake "
                          "money went in.", now, {"days": days})
            return None
        robust = min(moved)
        asks = book.get("asks") or []
        spread = (asks[0][0] - book["best_bid"]
                  if asks and book.get("best_bid") is not None
                  else None)
        dollars = float(pick["dollars"] or 0.0)
        _saved = json.loads(pick.get("numbers") or "{}")
        bar = _saved.get("judged_edge_bar")
        bar = _edge_bar(self.farm) if bar is None else float(bar)
        band = _prob_band(self.farm)
        qty = 0; spent = fees = 0.0; levels = []
        for ask, depth in asks:
            if self._edge(prob, ask, signal["fee_rate"]) < bar \
                    or self._edge(robust, ask,
                                  signal["fee_rate"]) <= 0 \
                    or not band[0] <= prob <= band[1]:
                break
            share = ask + (signal["fee_rate"] or 0.0) * ask * (1 - ask)
            take = int(min(depth, (dollars - spent) / share)) \
                if share else 0
            while take and spent + take * ask + (taker_fee(
                    take, ask, signal["fee_rate"],
                    signal["fee_exponent"]) or 0.0) > dollars + 1e-9:
                take -= 1
            if take <= 0:
                continue
            fee = taker_fee(take, ask, signal["fee_rate"],
                            signal["fee_exponent"])
            if fee is None or prob - ask - fee / take < bar:
                break   # unknown fee, or exact rounding ate the bar
            qty += take; spent += take * ask + fee; fees += fee
            levels.append([ask, take, fee])
        minimum = int(math.ceil(book.get("min_order_size") or 1))
        best = asks[0][0] if asks else None
        if qty < minimum:
            self._no_fill(
                pick, "No fill: at the fill book the model said "
                "%.1f%% and the best ask was %s%s, so the %.0fc "
                "edge bar, the volatility-robustness check or "
                "real depth was gone. No fake money went in -- a "
                "stale decision never buys anyway."
                % (prob * 100,
                   "missing" if best is None else "%.1fc" % (best * 100),
                   "" if best is None else
                   " (edge %.1fc after fees, %.1fc with volatility "
                   "moved %.0f%%)"
                   % (self._edge(prob, best, signal["fee_rate"]) * 100,
                      self._edge(robust, best,
                                 signal["fee_rate"]) * 100,
                      vol_robust * 100),
                   bar * 100), now,
                {"days": days, "model_prob_at_fill": prob,
                 "robust_prob_at_fill": robust, "best_ask": best,
                 "spread": spread, "shares_that_fit": qty})
            return None
        # No arbitrary dollar floor (ev.py); the rejudged edge
        # after the market's own fee already decided.
        avg = sum(a * n for a, n, _f in levels) / qty
        self.farm.ex(
            "UPDATE dynamic_picks SET state='open',dollars=?,"
            "contracts=?,filled=?,remaining=?,avg_price=?,fee=?,"
            "fill_ts=?,max_loss=? WHERE id=?",
            (round(spent, 6), qty, qty, qty, round(avg, 6),
             round(fees, 6), now, round(spent, 6), pick["id"]))
        self.farm.ex("UPDATE polymarket_signals SET state='open' "
                     "WHERE id=?", (signal["id"],))
        self._picks()._role(
            pick["id"], "Paper Execution", "pass",
            "Filled now on the real book, rejudged: %d shares at "
            "%.1fc average, $%.2f fake money in, fee $%.4f, model "
            "%.1f%% at the fill." % (qty, avg * 100, spent, fees,
                                     prob * 100),
            {"levels": levels, "model_prob_at_fill": prob}, now)
        return {"pick_id": pick["id"], "shares": qty,
                "avg_price": round(avg, 6),
                "dollars": round(spent, 2), "fee": round(fees, 6)}

    def _settle_local(self, now):
        """Closed and decided markets settle; nothing is guessed."""
        done = []
        for pick in self._paper_rows():
            signal = self.farm.one(
                "SELECT * FROM polymarket_signals WHERE id=?",
                (pick["external_id"],))
            if not signal:
                continue
            market = self.farm.one(
                "SELECT closed FROM polymarket_markets "
                "WHERE market_id=?", (signal["market_id"],))
            snap = self.farm.one(
                "SELECT price_0,price_1 FROM polymarket_snapshots "
                "WHERE market_id=? ORDER BY id DESC LIMIT 1",
                (signal["market_id"],))
            if not market or not market["closed"] or not snap \
                    or snap["price_0"] is None:
                continue
            if snap["price_0"] >= 0.99:
                winner = "yes"
            elif snap["price_0"] <= 0.01:
                winner = "no"
            else:
                continue    # closed but not decided: wait
            if pick["state"] == "pending":
                self._no_fill(pick, "No fill: the market closed "
                              "before the fill book. No fake money "
                              "went in.", now)
                continue
            filled = float(pick["filled"] or 0.0)
            shares = filled if pick.get("remaining") is None else float(pick["remaining"])
            cost = (filled * float(pick["avg_price"] or 0) + float(pick["fee"] or 0)) * shares / filled if filled else 0
            pnl = round((pick.get("pnl") or 0) + (shares if winner == pick["side"] else 0.0) - cost, 6)
            self.farm.ex("UPDATE polymarket_signals SET "
                         "state='settled' WHERE id=?", (signal["id"],))
            pick["pnl"] = pnl
            self._picks()._finish(
                pick, now,
                "Planned exit, automatic: %s resolved %s; %s "
                "finished $%.2f after fees on $%.2f fake money. No "
                "approval was needed for a planned sell."
                % (signal["question"], winner.title(),
                   pick["side"].title(), pnl,
                   float(pick["dollars"] or 0.0)))
            done.append({"pick_id": pick["id"], "pnl": pnl,
                         "winner": winner})
        return done

    def _early_sell(self, pick, book, now):
        """The planned 97c sale, full depth only, fees in.

        No model-inversion stop is added here on purpose: the
        stake was already sized as the full loss, a binary stop
        in the Kalshi record was blown through before its first
        check, and selling a 12-24 hour hold back through the
        spread and a second taker fee on a daily-bar model is
        an unproven churn, not a proven exit. The planned
        exits stay this 97c sale and settlement, for new and
        already-open trades alike."""
        signal = self.farm.one(
            "SELECT * FROM polymarket_signals WHERE id=?",
            (pick["external_id"],))
        shares = float(pick["remaining"] or pick["filled"] or 0.0)
        sold = proceeds = fees = 0.0; levels = []
        try: _plan = json.loads(pick.get("plan") or "{}")
        except Exception: _plan = {}
        sell_bid = float(_plan.get("early_sell_bid") or EARLY_SELL_BID)
        for bid, depth in book.get("bids") or []:
            if bid < sell_bid or sold >= shares:
                break
            take = min(shares - sold, float(int(depth)))
            fee = taker_fee(take, bid, signal["fee_rate"],
                            signal["fee_exponent"]) if signal else None
            if take <= 0 or fee is None:
                break
            sold += take; proceeds += take * bid - fee; fees += fee
            levels.append([bid, take, fee])
        if not shares or sold < shares:
            return None     # part depth holds to settlement instead
        filled = float(pick["filled"] or shares)
        cost = (filled * float(pick["avg_price"] or 0) + float(pick["fee"] or 0)) * shares / filled
        pnl = round((pick.get("pnl") or 0) + proceeds - cost, 6)
        self.farm.ex("UPDATE dynamic_picks SET exit_fee=?,"
                     "exit_proceeds=? WHERE id=?",
                     (round((pick.get("exit_fee") or 0) + fees, 6),
                      round((pick.get("exit_proceeds") or 0) + proceeds, 6), pick["id"]))
        self.farm.ex("UPDATE polymarket_signals SET state='settled' "
                     "WHERE id=?", (signal["id"],))
        pick["pnl"] = pnl
        self._picks()._finish(
            pick, now,
            "Planned sell, automatic: real buyers bid %.0fc or "
            "better for every share, so it locked $%.2f after fees "
            "instead of carrying resolution risk. No approval was "
            "needed for a planned sell."
            % (sell_bid * 100, pnl))
        return {"pick_id": pick["id"], "pnl": pnl, "levels": levels}


    # -- what the tab reads -----------------------------------------------
    def _latest(self, query="", category=None, clean_only=False,
                limit=50, current_only=True):
        # Current means the last page actually saved (one poll
        # stamps its whole page with one time), so a tab never
        # presents months of dead markets as watched now. History
        # stays in the tables and in counts; current_only=False
        # reads it on purpose.
        newest = self.farm.one(
            "SELECT MAX(ts) AS ts FROM polymarket_snapshots "
            "WHERE source='gamma'") or {}
        rows = self.farm.q(
            "SELECT m.*,s.ts AS snapshot_ts,s.price_0,s.price_1,"
            "s.best_bid,s.best_ask,s.spread,s.liquidity,s.volume,"
            "s.volume24hr,s.last_trade_price,s.clean,s.score,"
            "s.skip_reasons_json FROM polymarket_markets m "
            "JOIN polymarket_snapshots s ON s.market_id=m.market_id "
            "WHERE s.id=(SELECT MAX(id) FROM polymarket_snapshots "
            "WHERE market_id=m.market_id AND source='gamma')"
            + (" AND s.ts=?" if current_only
               and newest.get("ts") is not None else ""),
            (newest["ts"],) if current_only
            and newest.get("ts") is not None else ())
        needle = str(query or "").strip().lower()
        out = []
        for r in rows:
            if clean_only and not r["clean"]:
                continue
            if category and (r["category"] or "").lower() \
                    != str(category).lower():
                continue
            if needle and needle not in " ".join(str(r.get(k) or "")
                                                 for k in (
                    "question", "slug", "category", "event_title",
                    "event_slug")).lower():
                continue
            out.append(self._tab_row(r))
        out.sort(key=lambda r: (not r["clean"], -(r["score"] or 0.0),
                                r["end_ts"] or 0.0, r["market_id"]))
        return out[:max(0, int(limit))]

    @staticmethod
    def _tab_row(r):
        outcomes = _json_list(r.get("outcomes_json"))
        return {
            "market_id": r["market_id"],
            "condition_id": r.get("condition_id") or "",
            "question": r.get("question") or "",
            "slug": r.get("slug") or "",
            "category": r.get("category") or "",
            "event_title": r.get("event_title") or "",
            "outcomes": outcomes,
            "price_0": r.get("price_0"), "price_1": r.get("price_1"),
            "yes_price": r.get("price_0"), "no_price": r.get("price_1"),
            "best_bid": r.get("best_bid"), "best_ask": r.get("best_ask"),
            "spread": r.get("spread"), "liquidity": r.get("liquidity"),
            "volume": r.get("volume"), "volume24hr": r.get("volume24hr"),
            "last_trade_price": r.get("last_trade_price"),
            "end_ts": r.get("end_ts"), "end_iso": iso(r.get("end_ts")),
            "fee_rate": r.get("fee_rate"),
            "fee_100_at_50c": taker_fee(100, 0.5, r.get("fee_rate"),
                                        r.get("fee_exponent")),
            "clean": bool(r.get("clean")), "score": r.get("score"),
            "skip_reasons": _json_list(r.get("skip_reasons_json")),
            "snapshot_ts": r.get("snapshot_ts"),
            "closed": bool(r.get("closed")),
        }

    def search_markets(self, query="", category=None, clean_only=False,
                       limit=50, current_only=True):
        """Local search over saved markets. No network, ever."""
        return self._latest(query, category, clean_only, limit,
                            current_only=current_only)

    def status(self, now=None, query="", limit=10):
        """Everything a Polymarket tab needs, in one plain dict.

        No network. Paper money, open trades and the best
        candidate (or why none) come from the saved rows; the
        watch list under them is still just a watch list.
        """
        now = self.clock() if now is None else now
        state = self.client.state()
        paused = float(state.get("paused_until") or 0.0)
        last_ok, last_check = state.get("last_ok"), state.get("last_check")
        age = None if last_ok is None else max(0.0, now - float(last_ok))
        stale = age is None or age > STALE_SECONDS
        counts = self.farm.one(
            "SELECT (SELECT COUNT(*) FROM polymarket_markets) markets,"
            "(SELECT COUNT(*) FROM polymarket_snapshots) snapshots,"
            "(SELECT COUNT(*) FROM polymarket_orderbooks) books,"
            "(SELECT COUNT(*) FROM polymarket_shadow) shadow,"
            "(SELECT COUNT(*) FROM polymarket_shadow "
            "WHERE state='graded') graded,"
            "(SELECT COUNT(*) FROM polymarket_requests) requests") or {}
        latest = self._latest(query, limit=500)
        clean = [r for r in latest if r["clean"]]
        skipped = [r for r in latest if not r["clean"]]
        open_trades = []
        for pick in self._paper_rows():
            signal = self.farm.one(
                "SELECT question,asset,end_ts FROM polymarket_signals "
                "WHERE id=?", (pick["external_id"],)) or {}
            open_trades.append({
                "pick_id": pick["id"], "state": pick["state"],
                "side": pick["side"], "dollars": pick["dollars"],
                "shares": pick.get("filled"),
                "avg_price": pick.get("avg_price"),
                "price": pick.get("price"),
                "model_prob": pick.get("model_prob"),
                "question": signal.get("question") or pick["symbol"],
                "asset": signal.get("asset"),
                "end_ts": signal.get("end_ts")})
        cands = self.farm.q("SELECT * FROM polymarket_candidates")
        for c in cands:
            c["numbers"] = json.loads(c["numbers"] or "{}")
        ranked = sorted(
            [c for c in cands if c.get("edge") is not None],
            key=lambda c: (c["verdict"] == "candidate",
                           _prob_band(self.farm)[0]
                           <= (c["model_prob"] or 0)
                           <= _prob_band(self.farm)[1],
                           c["edge"]), reverse=True)
        best = ranked[0] if ranked else None
        paper_on = self._paper_enabled()
        capital = round(sum(t["dollars"] or 0.0
                            for t in open_trades), 6)
        if now < paused:
            running, text = False, self.client.pause_text(paused)
        elif self._stopped():
            running, text = False, ("Polymarket is off or Emergency "
                                    "Stop is on. Everything saved "
                                    "stays saved.")
        elif last_ok is None:
            running, text = False, ("Polymarket has not checked yet. "
                                    "The first check saves public "
                                    "markets and judges the coin "
                                    "thresholds for paper money.")
        else:
            running = not stale
            if open_trades:
                money = ("%d paper trade(s) working, $%.2f of the "
                         "main fake allowance." % (len(open_trades),
                                                   capital))
            elif not paper_on:
                money = "Paper picks are off; recording only."
            elif best:
                money = ("Paper on, no trade right now: best was %s "
                         "%s, model %.1f%%, ask %.1fc, edge %.1fc -- "
                         "%s. It buys by itself when one passes."
                         % (str(best["side"]).title(), best["question"],
                            (best["model_prob"] or 0) * 100,
                            (best["ask"] or 0) * 100,
                            (best["edge"] or 0) * 100, best["reason"]))
            else:
                money = ("Paper on; no crypto threshold market could "
                         "be modelled in the last check.")
            text = ("Polymarket is %s: %d markets watched, %d clean, "
                    "%d skipped with reasons. %s The list below is a "
                    "watch list, not a pick."
                    % ("stale" if stale else "running", len(latest),
                       len(clean), len(skipped), money))
        return {
            "lane": LANE, "book": BOOK, "running": running,
            "stale": stale, "paused_until": paused or None,
            "last_check": last_check, "last_ok": last_ok,
            "age_seconds": age, "status": state.get("status") or "",
            "detail": state.get("detail") or "", "text": text,
            "markets_watched": len(latest), "clean": len(clean),
            "skipped_count": len(skipped),
            "best_markets": clean[:max(0, int(limit))],
            "skipped": [{"market_id": r["market_id"],
                         "question": r["question"],
                         "reasons": r["skip_reasons"]}
                        for r in skipped[:max(0, int(limit))]],
            "counts": counts, "budget_room": self.client.budget_room(now),
            "shadow_variant": SHADOW_VARIANT,
            "paper_on": paper_on, "open_trades": open_trades,
            "best_candidate": best, "candidates": ranked[:10],
            "entries": len(open_trades), "paper_capital": capital,
        }

    # Tab code in this app asks lanes for a summary by either name.
    summary = status
