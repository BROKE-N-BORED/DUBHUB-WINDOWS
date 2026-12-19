"""The trading base inside the hive. First slice, paper only.

Eyes record public 15-minute BTC windows and three public BTC feeds,
and download real settled history with 1-minute in-window prices at
a paced rate, resumable, so a fresh user can test a setup on day one
(adapted from your own recorder, self-contained here). A strategy
drone only proposes, the Risk drone can refuse anything, paper
execution writes local rows, and the Grader settles them against what
really happened, fees counted. Memory is files; Dreaming is an offline
deterministic report that only proposes.

There is no account, no API key and no code path that places a real
order. Public read-only data and paper money only. The Kalshi paper
book never mixes with production or template money.
"""
from .timeutil import (format_time as _local_time, local_date,
                      local_datetime, parse_saved_time, saved_stamp)
from .platform_layer import lock_handle, unlock_handle
import bisect
import contextlib
import hashlib
import inspect
import json
import math
import random
import re
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .control import (entries_held, hold_reason, kalshi_variant_id,
                      paper_capital_verdict)
from . import https_ctx

KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"
# Directional BTC series scouted only after the public Crypto
# catalog itself lists it. Other assets are catalogued, not priced
# with BTC feeds or traded on a guess.
LONGER_SERIES = "KXBTCD"
FAST_SERIES = "KXBTC5M"
SCOUT_SERIES_SECONDS = 86400
SCOUT_MARKETS_SECONDS = 300
SCOUT_SETTLED_SECONDS = 600
FAST_MARKETS_SECONDS = 120
# One recording check must finish well inside its minute (the
# scheduled hook kills it at 60 seconds). Main plus fast always
# run; at most ONE heavy lane joins them, and only while there is
# plainly time for it. A heavy lane put off keeps its due time
# untouched, so the next minute -- main only, or main plus fast --
# is the one that runs it. Live evidence: normal checks 7-15
# seconds, checks where the longer scout and the coin scan stacked
# died at 60.09 seconds half-judged, with no longer heartbeat.
SCOUT_BUDGET_SECONDS = 21    # longer scout starts only under this
COIN_SCAN_BUDGET_SECONDS = 30  # full coin scan starts only under this
# The real end of the recording minute for coin judging, on the
# cycle's own monotonic clock: the same second 54 picks.py leaves
# room to commit and report by, passed through instead of guessed
# from the wall clock. The coin lane bounds its timeframe fetches
# to leave judging room inside it.
COIN_JUDGE_DEADLINE_SECONDS = 54
# v1.8: money already waiting or working is checked every minute,
# not at its lane's broad pace. Live shape: a 1-hour pick pending
# at $2.80 whose fill recheck could wait about six minutes for the
# longer scout. One recording minute now runs main, then a priority
# recheck of every pending/open Kalshi market the main book did not
# just cover (one by-name quote call a series, one real book a
# market, pending first, fill/monitor/grade only), then broad fast
# and longer scouting with what time is left. All of it through the
# one serialized 2-second getter and its 429 pause.
#
# The minute is budgeted out loud, because the hook kills at about
# 60 seconds and a Kalshi call is up to 2 seconds of pacing plus
# the reply plus local judging: no new Kalshi call is started
# unless its projected finish is inside KALSHI_DEADLINE_SECONDS,
# leaving the tail for grading and the cheap coin updates. A call
# that hangs to the 15-second HTTP timeout can still eat that tail
# -- the deadline is why only one such call can. Many markets do
# not break the minute: priority books are capped and rotated by
# last checked (urgent closes first), so the tail is next minute's
# head, and broad lanes yield with their due times untouched. A
# broad lane long overdue may start later than usual, with fewer
# books, so priority work can never starve it forever.
KALSHI_DEADLINE_SECONDS = 38   # projected finish, from cycle start
# 38, not the old 45: arbitrage is part of every recording cycle,
# not whatever is left after heavy optional Kalshi/coin work. It
# gets the slot to second 48 (hard 52 if Kalshi hung), coins keep
# their second-54 judging deadline, and the tail commits/reports.
ARBITRAGE_DEADLINE_SECONDS = 48
ARBITRAGE_HARD_DEADLINE_SECONDS = 52
KALSHI_CALL_SECONDS = 6        # 5s spacing + reply, quote/settled
KALSHI_BOOK_SECONDS = 7        # 5s spacing + book + local judging
PRIORITY_MAX_BOOKS = 8         # a minute; the rest rotate to the next
SCOUT_BOOKS_PER_CYCLE = 3      # longer candidates a due scout
SCOUT_CANDIDATE_COOLDOWN = 600  # a refused longer ticker rests 10 min
FAST_BUDGET_SECONDS = 27       # broad fast page starts only under this
BROAD_OVERDUE_SECONDS = 300    # past due this long, a lane may start late
SCOUT_OVERDUE_BUDGET = 26
FAST_OVERDUE_BUDGET = 30
# Once a pick is pending or open its market is priority-checked
# every minute, so its timing is judged at that pace, with 30
# seconds of drift for a crowded minute (urgent closes go first,
# and a pick rotated a whole minute is rechecked fresh and
# cancelled if it is then too late). Never the broad scout's
# 359-second cadence, and never so much drift that a 5-minute
# market could not enter at all.
PRIORITY_CADENCE = {
    "poll_cadence_seconds": 60.0, "poll_drift_seconds": 30.0,
    "poll_cadence_source": "minute priority recheck of pending and "
                           "open markets"}
# Bump when backtest math changes: setup evidence is saved across
# processes, keyed to the history record and the setup numbers.
EVIDENCE_CACHE_VERSION = 2
# Emergency Stop and kill permission are different things, on
# purpose. The stop blocks every new entry and new trading work at
# once, but a trade already in stays watched under its own plan; it
# is never dumped just because the stop was pressed. SELL is the
# trade's own planned exit and always executes in paper. Kill
# permission below is only your manual/emergency-stop choice
# for important trades; it never blocks a planned sell.
EXIT_PERMISSIONS = ("auto", "ask")
EXIT_PERMISSION_LABELS = {"auto": "Auto-kill OK", "ask": "Ask me first"}
EXIT_PERMISSION_SCOPES = ("trade", "type", "lane")
STOP_TEXT = ("Emergency Stop is on. No new trades, scans or trading "
             "work will start. Trades already in stay watched under "
             "their own plans and are not dumped.")
FAST_SETTLED_SECONDS = 300
SCOUT_SERIES_RETRY_SECONDS = 3600
# Price gaps check every recording minute, so six minutes with no
# coin judged is stale -- the same room the 5-minute lane gets for
# one hung minute, never a manual lane that is fresh forever.
LANE_STALE_SECONDS = {"kalshi-5m": 360, "kalshi-15m": 180,
                      "kalshi-longer": 900, "coins": 900, "gaps": 360}
FEED_URLS = {
    "Coinbase": "https://api.exchange.coinbase.com/products/BTC-USD/ticker",
    "Kraken": "https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
    "Bitstamp": "https://www.bitstamp.net/api/v2/ticker/btcusd/",
}
POLL_SECONDS = 60
BOOK = "kalshi-15m-paper"
# Public data is paced by the app itself. Kalshi does not publish its
# unauthenticated limit and charges public calls to the IP budget
# first, so Kalshi gets its own much slower lane: at most one request
# start every 5 seconds across processes, one live check a minute,
# and a persisted pause after any 429. Other public feeds keep the
# old spacing.
REQUEST_INTERVAL = 0.55
KALSHI_HOST = "external-api.kalshi.com"
KALSHI_INTERVAL = 5.0
KALSHI_COOLDOWNS = (300, 900, 1800, 3600)  # 5, 15, 30, then 60 minutes
KALSHI_JITTER = 60
# One hard budget for every Kalshi network attempt in DUBHUB --
# main, pending/open, 5-minute, longer, settled, history, manual
# downloads and swarm jobs, across lanes and processes sharing the
# app data. Kalshi's official rate-limit page (checked 2026-12-16)
# says unauthenticated public calls have separate limits whose
# number is unpublished, and to back off on 429; the authenticated
# Basic token numbers therefore do NOT apply to us and are not
# claimed here. Past 429s came from stacked bursts of up to about
# 26 calls a cycle at 2-second spacing on a shared IP.
#
# The old self-imposed 170/hour could not run the design: main
# alone is 2/minute = 120/hour, leaving 50/hour for priority, 5m,
# longer and history combined, so 5m/longer starved by arithmetic,
# not by Kalshi. Spacing stays a serialized 5 seconds (no burst);
# only the rolling caps move to what the schedules actually need:
#
#   lane        reserve 45s/10m/1h    cap 45s/10m/1h   schedule
#   essential       2 / 20 / 120        3 / 22 / 126   markets+book
#                                                        every minute
#   priority        2 / 20 / 120        4 / 24 / 144   one open or
#                     pending market's quote+book every minute, plus
#                     capped rotation/settled/sub-minute surplus
#   fast (5m)       2 / 10 /  60        3 / 14 /  76   one open page
#                     + at most one book every 2 min; settled only
#                     for a tracked unresolved market, 5-min pace
#   longer          1 /  8 /  48        5 / 13 /  60   one page + up
#                     to 3 books every 5 min (the page is the 45s
#                     reserve, books are in the 10m one); tracked
#                     settled and the daily catalog ride surplus
#   history         0 /  2 /  12        2 /  4 /  16   history only;
#   surplus         0 /  0 /   0        2 /  4 /  16   download,
#                     manual download, anything untagged
#   reserves sum    7 / 58 / 348
#   total           9 / 74 / 420  (7/minute average; 5s spacing
#                     alone would allow 12, the old burst was ~26)
#
# A reserve is enforced, not just named: a request is allowed only
# if, in every window, total-after-it plus every OTHER lane's still
# unmet reserve fits the total cap, and its own lane cap holds.
# So history (reserve zero, tiny cap, and deferred outright while
# a broad lane is due or due next minute) can spend only true
# surplus and can never eat 5m/longer/priority/main room; priority
# rotation likewise cannot eat the broad lanes' reserves. Caps sum
# slightly over the total on purpose -- the reserve rule, not lane
# order, decides who may use the surplus. A 429 still opens the
# persisted timed Kalshi-only pause below: zero requests in it,
# auto-resume when it ends.
# 45 seconds, not 60: a minute poll's calls must not still be
# sitting in the next poll's window. The 10-minute and hour caps
# are the real ceilings.
KALSHI_BUDGETS = ((45, 9), (600, 74), (3600, 420))
KALSHI_LANE_RESERVES = {
    "essential": ((45, 2), (600, 20), (3600, 120)),
    "priority": ((45, 2), (600, 20), (3600, 120)),
    "fast": ((45, 2), (600, 10), (3600, 60)),
    "longer": ((45, 1), (600, 8), (3600, 48)),
    "history": ((45, 0), (600, 2), (3600, 12)),
    "surplus": ((45, 0), (600, 0), (3600, 0)),
}
KALSHI_LANE_BUDGETS = {
    "essential": ((45, 3), (600, 22), (3600, 126)),
    "priority": ((45, 4), (600, 24), (3600, 144)),
    "fast": ((45, 3), (600, 14), (3600, 76)),
    "longer": ((45, 5), (600, 13), (3600, 60)),
    "history": ((45, 2), (600, 4), (3600, 16)),
    "surplus": ((45, 2), (600, 4), (3600, 16)),
}
# Compatibility names for callers/reports that read them: non-main
# is the total minus main's reserve; background is the surplus pool
# history/download/untagged work shares.
KALSHI_NONMAIN_BUDGETS = ((45, 7), (600, 54), (3600, 300))
KALSHI_BACKGROUND_BUDGETS = KALSHI_LANE_BUDGETS["surplus"]
KALSHI_STREAK_RESET_SECONDS = 7200
MIN_POLL_GAP = 50
SETTLED_RECHECK_SECONDS = 300
# Best 50 bid levels a side on every live check: real quantities for
# paper fills without saving the whole book every minute on 8 GB.
ORDERBOOK_DEPTH = 50
BOOK_STALE_SECONDS = 90
# Data plane (slice 3). The caps above do not move. An open book is
# due 20 seconds after the last book actually recorded for it, but
# due is not permission: the persisted ledger must show room, and
# at most two books ride one sub-minute check. Main recording keeps
# its essential reserve; automated history is background and yields
# whenever a Kalshi trade is pending or open. No websocket: no
# terms/pacing for one are in this code, so none was invented.
OPEN_CHECK_SECONDS = 20.0
OPEN_CHECK_MAX_BOOKS = 2
HISTORY_15M_SEGMENT_SECONDS = 86400
HISTORY_15M_PAGE_LIMIT = 200
HISTORY_15M_BATCH_WINDOWS = 20
HISTORY_15M_REQUESTS_PER_SLICE = 2
HISTORY_SLICE_INTERVAL_SECONDS = 600
PROVIDER_429_PAUSE_SECONDS = 300
COMPARE_TIMINGS = (12, 10, 7, 5, 3)
COMPARE_EDGES_PCT = (0, 2, 5, 8)

# Named paper setups. Nothing is pre-picked: these are clear choices
# with their numbers shown, and the evidence beside them in the app
# is computed from the history on this computer, never hardcoded.
# The min_edge_pct / entry_minutes_left in each preset are PRIORS:
# once a setup is live, the edge analyst (edge.py) owns those two
# values and moves them from graded evidence; picking a setup by
# hand re-seeds them and the analyst adopts the new values.
SETUPS = [
    {"name": "Careful Learner",
     "blurb": "Only trades when the price looks clearly better "
              "than fair, in small size.",
     "paper_money": 100, "contracts": 5, "min_edge_pct": 5,
     "vault_pct": 50, "entry_minutes_left": 7},
    {"name": "Balanced Tester",
     "blurb": "Decides earlier and accepts a smaller advantage, "
              "so it trades more and pays more fees.",
     "paper_money": 100, "contracts": 10, "min_edge_pct": 3,
     "vault_pct": 25, "entry_minutes_left": 10},
    {"name": "Picky Late",
     "blurb": "Waits until 3 minutes left and demands the biggest "
              "advantage, so it trades rarely while prices move fast.",
     "paper_money": 100, "contracts": 5, "min_edge_pct": 8,
     "vault_pct": 50, "entry_minutes_left": 3},
    {"name": "Active Small",
     "blurb": "Decides early and accepts a small advantage, so it "
              "makes the most trades and pays the most fees.",
     "paper_money": 100, "contracts": 5, "min_edge_pct": 1.5,
     "vault_pct": 25, "entry_minutes_left": 12},
]

# The paper numbers. Nothing is filled in until a named setup is
# picked with one click, or the numbers are typed by hand.
SETTING_FIELDS = {
    "paper_money": "paper starting money in dollars",
    "contracts": "contracts per paper entry",
    "min_edge_pct": "smallest edge after fees, in percent",
    "daily_loss": "daily paper loss limit in dollars",
    "vault_pct": "percent of each paper win swept to the vault",
    "entry_minutes_left": "minutes left in the window when the rule decides",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS kalshi_windows(
 ticker TEXT PRIMARY KEY, event_ticker TEXT, open_ts REAL, close_ts REAL,
 target REAL, status TEXT, result TEXT, expiration_value REAL,
 settlement_ts REAL, volume REAL, source TEXT);
CREATE TABLE IF NOT EXISTS kalshi_snapshots(
 id INTEGER PRIMARY KEY, ticker TEXT, ts REAL, standin REAL,
 coinbase REAL, kraken REAL, bitstamp REAL, feeds_json TEXT,
 yes_bid REAL, yes_ask REAL, no_bid REAL, no_ask REAL, last_price REAL,
 seconds_left REAL, source TEXT DEFAULT 'live');
CREATE INDEX IF NOT EXISTS kalshi_snap_ticker ON kalshi_snapshots(ticker, ts);
CREATE INDEX IF NOT EXISTS kalshi_snap_ts ON kalshi_snapshots(ts);
CREATE TABLE IF NOT EXISTS kalshi_paper(
 id INTEGER PRIMARY KEY, book TEXT, ticker TEXT, side TEXT, contracts REAL,
 entry_ts REAL, entry_price REAL, entry_fee REAL, model_prob REAL,
 edge REAL, reason TEXT, exit_ts REAL, exit_price REAL, exit_fee REAL,
 pnl REAL, vault REAL DEFAULT 0, state TEXT);
CREATE TABLE IF NOT EXISTS kalshi_orderbooks(
 id INTEGER PRIMARY KEY, ticker TEXT, receipt_ts REAL, depth INTEGER,
 yes_bids_json TEXT, no_bids_json TEXT);
CREATE INDEX IF NOT EXISTS kalshi_book_ticker
 ON kalshi_orderbooks(ticker, receipt_ts);
CREATE TABLE IF NOT EXISTS kalshi_paper_orders(
 id INTEGER PRIMARY KEY, book TEXT, ticker TEXT, side TEXT,
 requested REAL, decision_ts REAL, decision_ask REAL, model_prob REAL,
 edge REAL, min_edge REAL, reason TEXT, state TEXT, execution_ts REAL,
 orderbook_id INTEGER, filled REAL DEFAULT 0, avg_price REAL,
 worst_price REAL, fee REAL DEFAULT 0, levels_json TEXT,
 outcome_reason TEXT, trade_id INTEGER);
CREATE TABLE IF NOT EXISTS trading_audit(
 id INTEGER PRIMARY KEY, ts REAL, book TEXT, kind TEXT, reason TEXT,
 payload TEXT, prev_hash TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS trading_memory_versions(
 id INTEGER PRIMARY KEY, path TEXT, version INTEGER, hash TEXT,
 author TEXT, created REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS scout_series(
 ticker TEXT PRIMARY KEY, title TEXT, category TEXT, frequency TEXT,
 asset TEXT, last_seen REAL, raw_json TEXT);
CREATE TABLE IF NOT EXISTS scout_markets(
 ticker TEXT PRIMARY KEY, series TEXT, asset TEXT, event_ticker TEXT,
 open_ts REAL, close_ts REAL, target REAL, strike_type TEXT,
 cap_strike REAL, rules_primary TEXT, rules_secondary TEXT,
 status TEXT, result TEXT, expiration_value REAL, settlement_ts REAL,
 volume REAL, last_seen REAL, raw_json TEXT);
CREATE INDEX IF NOT EXISTS scout_markets_close
 ON scout_markets(series, close_ts);
CREATE TABLE IF NOT EXISTS scout_snapshots(
 id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, yes_bid REAL,
 yes_ask REAL, no_bid REAL, no_ask REAL, yes_bid_size REAL,
 yes_ask_size REAL, no_bid_size REAL, no_ask_size REAL,
 last_price REAL, volume REAL, spread REAL, spot REAL, source TEXT);
CREATE INDEX IF NOT EXISTS scout_snap_ticker
 ON scout_snapshots(ticker, ts);
CREATE TABLE IF NOT EXISTS lane_heartbeat(
 lane TEXT PRIMARY KEY, last_check REAL, last_ok REAL, status TEXT,
 detail TEXT, counts_json TEXT);
CREATE TABLE IF NOT EXISTS trade_exit_permissions(
 scope TEXT, key TEXT, permission TEXT, updated REAL,
 PRIMARY KEY(scope, key));
CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, kind TEXT,
 detail TEXT, payload TEXT DEFAULT '', status TEXT DEFAULT 'waiting',
 result TEXT DEFAULT '', created TEXT);
CREATE TABLE IF NOT EXISTS data_gap_ledger(
 id INTEGER PRIMARY KEY, ts REAL, lane TEXT, expected_ts REAL,
 got_ts REAL, expected TEXT DEFAULT '', got TEXT DEFAULT '',
 reason TEXT, detail TEXT DEFAULT '', dedupe_key TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS data_gap_lane_ts ON data_gap_ledger(lane, ts);
CREATE TABLE IF NOT EXISTS provider_request_ledger(
 id INTEGER PRIMARY KEY, ts REAL, host TEXT, lane TEXT, path TEXT,
 outcome TEXT DEFAULT 'attempted', detail TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS provider_request_host_ts
 ON provider_request_ledger(host, ts);
CREATE TABLE IF NOT EXISTS provider_pauses(
 host TEXT PRIMARY KEY, paused_until REAL, streak INTEGER DEFAULT 0,
 updated REAL, detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS provider_cache(
 cache_key TEXT PRIMARY KEY, host TEXT, url TEXT, fetched_ts REAL,
 expires_ts REAL, payload_json TEXT);
CREATE TABLE IF NOT EXISTS kalshi_history_15m_state(
 id INTEGER PRIMARY KEY CHECK(id=1), covered_start REAL,
 covered_end REAL, segment_start REAL, segment_end REAL,
 cursor TEXT DEFAULT '', updated REAL, detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS kalshi_history_15m_windows(
 ticker TEXT PRIMARY KEY, state TEXT, attempts INTEGER DEFAULT 0,
 snapshots INTEGER DEFAULT 0, updated REAL, detail TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS kalshi_history_15m_state_idx
 ON kalshi_history_15m_windows(state, ticker);
"""


def parse_iso(text):
    if not text:
        return None
    # Provider clocks are UTC; a field that forgets its Z must
    # not be read as this PC's wall time.
    return parse_saved_time(text, naive="utc")


def iso(ts):
    return "" if ts is None else datetime.fromtimestamp(
        ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fnum(value):
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def http_get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Agent-Farm/1.3 (read-only public data)",
        "Accept": "application/json"})
    with https_ctx.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class PublicDataError(Exception):
    """A public feed problem in plain words, with the fix attached."""

    def __init__(self, text, rate_limited=False, resume_ts=None,
                 budget=False):
        super().__init__(text)
        self.rate_limited = rate_limited
        self.resume_ts = resume_ts
        self.budget = budget


class RateLimitedGetter:
    """Every public market request goes through here.

    Kalshi has one persisted, cross-process budget: request starts
    are serialized under a file lock, spaced five seconds apart,
    and counted before the network is touched in rolling minute,
    ten-minute and hour windows. Retries would count too, so
    Kalshi gets none. Background lanes cannot spend the reserve
    kept for the main and pending/open checks; a manual download
    waits for background room instead of bursting. Identical
    recent replies are cached in this process (books and open
    pages briefly, settled and candles longer), on top of the
    database caches the lanes already keep.

    A 429 is never retried inline. It opens a persisted circuit
    breaker: 5, 15, 30, then 60 minutes, plus jitter, or longer
    if the headers say so. One success after a pause does NOT
    erase the streak -- that was the 2026-12-15 loop, where the
    first good call reset it and the next 429 bought only another
    five minutes. The streak clears only after two clean hours.
    While paused, Kalshi calls raise locally with no network
    request at all. Coins use their own getter and budget and are
    never touched by any of this.
    """

    def __init__(self, getter=http_get_json, min_interval=REQUEST_INTERVAL,
                 sleeper=time.sleep, clock=time.monotonic, max_retries=8,
                 on_wait=None, wall_clock=time.time, jitter=None,
                 state_path=None):
        self.getter, self.min_interval = getter, min_interval
        self.sleeper, self.clock = sleeper, clock
        self.max_retries, self.on_wait = max_retries, on_wait
        self.wall_clock = wall_clock
        self.jitter = jitter or (lambda: random.uniform(0, KALSHI_JITTER))
        self._next = {}
        self._lock = threading.Lock()
        self._local = threading.local()
        self.state_path = Path(state_path) if state_path else None
        self.kalshi_paused_until = 0.0
        self.kalshi_429_streak = 0
        self._last_429 = 0.0
        self._kalshi_requests = []
        self._cache = {}
        self.on_kalshi_state = None
        self.data_store = None
        self._provider_pauses = {}
        self.stats = {"requests": {}, "waits": 0, "waited_seconds": 0.0,
                      "rate_limited": 0, "budget_denied": 0,
                      "cache_hits": 0}

    @contextlib.contextmanager
    def kalshi_lane(self, lane):
        """essential (main), priority (pending/open), fast (5m),
        longer (longer scout), history, download (a button press
        that may wait for surplus room) or background. History,
        download and background share the zero-reserve surplus
        pool. Default is background, so a new call site can never
        quietly claim a reserve."""
        old = getattr(self._local, "lane", "background")
        self._local.lane = lane if lane in (
            "essential", "priority", "fast", "longer", "history",
            "background", "download") else "background"
        try:
            yield
        finally:
            self._local.lane = old

    def bind_data_store(self, store):
        """DB-backed cache/ledger/pauses (TradingHive). Optional so
        the getter still works standalone, with memory-only pauses."""
        self.data_store = store

    def _store(self, name, *args):
        fn = getattr(self.data_store, name, None)
        if fn is None:
            return None
        try:
            return fn(*args)
        except Exception:
            return None   # bookkeeping never invents a network retry

    def bind_kalshi_state(self, path):
        if self.state_path is None:
            self.state_path = Path(path)
        self.refresh_kalshi_state()

    def set_kalshi_pause(self, until, streak=0):
        self.kalshi_paused_until = float(until or 0)
        self.kalshi_429_streak = int(streak or 0)
        if self.kalshi_429_streak and self.kalshi_paused_until:
            base = KALSHI_COOLDOWNS[min(self.kalshi_429_streak - 1,
                                        len(KALSHI_COOLDOWNS) - 1)]
            self._last_429 = self.kalshi_paused_until - base

    def _state_changed(self):
        if self.on_kalshi_state:
            self.on_kalshi_state(self.kalshi_paused_until,
                                 self.kalshi_429_streak)

    @contextlib.contextmanager
    def _state_lock(self):
        if not self.state_path:
            yield; return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(str(self.state_path) + ".lock", "a+", encoding="utf-8")
        try:
            lock_handle(handle)
            yield
        finally:
            unlock_handle(handle); handle.close()

    def _load_state(self):
        if not self.state_path or not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8") or "{}")
        except Exception:
            return
        self._kalshi_requests = []
        for r in d.get("requests", []):
            if isinstance(r, (int, float)):
                self._kalshi_requests.append([float(r), "background"])
            elif (isinstance(r, list) and len(r) == 2
                  and isinstance(r[0], (int, float))):
                self._kalshi_requests.append([float(r[0]), str(r[1])])
        # The longer pause wins: the file, or the saved database
        # pause this process was seeded with.
        if float(d.get("paused_until") or 0) >= self.kalshi_paused_until:
            self.kalshi_paused_until = float(d.get("paused_until") or 0)
            self.kalshi_429_streak = int(d.get("streak") or 0)
            self._last_429 = float(d.get("last_429") or 0)

    def _save_state(self):
        if not self.state_path:
            return
        tmp = Path(str(self.state_path) + ".tmp")
        tmp.write_text(json.dumps({
            "requests": self._kalshi_requests[-400:],
            "paused_until": self.kalshi_paused_until,
            "streak": self.kalshi_429_streak,
            "last_429": self._last_429}), encoding="utf-8")
        tmp.replace(self.state_path)

    def refresh_kalshi_state(self):
        with self._state_lock():
            self._load_state()

    def kalshi_pause_text(self):
        when = _local_time(self.kalshi_paused_until, with_zone=True)
        return ("Kalshi asked us to slow down (429), so Kalshi is "
                "paused until %s. No Kalshi requests are being made. "
                "Coins, records and learning keep running. "
                "Everything saved stays saved, pending fake orders stay "
                "pending, and Kalshi resumes by itself then. "
                "Only you turning Kalshi off keeps it off." % when)

    def _paused_error(self):
        return PublicDataError(self.kalshi_pause_text(), rate_limited=True,
                               resume_ts=self.kalshi_paused_until)

    @staticmethod
    def _lane_pool(lane):
        return lane if lane in KALSHI_LANE_BUDGETS else "surplus"

    @classmethod
    def _budget_allowed(cls, now, lane, requests):
        """May this lane start one request at ``now``? Total cap,
        its own cap, and every other lane's unmet reserve must all
        fit in every rolling window (see the arithmetic above
        KALSHI_BUDGETS). Legacy ledger labels (background) count
        as surplus, so an upgrade can never hand old scout/history
        calls a reserve they were not tagged with."""
        pool = cls._lane_pool(lane)
        for window, total in KALSHI_BUDGETS:
            used = [cls._lane_pool(l) for t, l in requests
                    if t > now - window]
            cap = dict(KALSHI_LANE_BUDGETS[pool])[window]
            if len(used) >= total or used.count(pool) >= cap:
                return False
            unmet = sum(
                max(0, dict(KALSHI_LANE_RESERVES[other])[window]
                    - used.count(other))
                for other in KALSHI_LANE_RESERVES if other != pool)
            if len(used) + 1 + unmet > total:
                return False
        return True

    def _budget_wait(self, now, lane):
        self._kalshi_requests = [r for r in self._kalshi_requests
                                 if r[0] > now - 3600]
        if self._budget_allowed(now, lane, self._kalshi_requests):
            return 0.0
        # The answer can only change when a counted request leaves
        # a window, so test those exact moments, nearest first.
        moments = sorted({t + window
                          for t, _l in self._kalshi_requests
                          for window, _c in KALSHI_BUDGETS
                          if t + window > now})
        for at in moments:
            if self._budget_allowed(at, lane, self._kalshi_requests):
                return at - now
        return max((at - now for at in moments), default=3600.0)

    def kalshi_budget_room(self, lane="background"):
        """Requests the persisted ledger proves this lane may start
        now (0 while 429-paused), reserves included: simulated one
        start at a time, because each start changes the unmet
        reserves. The getter still re-checks under its lock before
        every network attempt."""
        with self._state_lock():
            self._load_state()
            now = self.wall_clock()
            if now < self.kalshi_paused_until:
                return 0
            self._kalshi_requests = [r for r in self._kalshi_requests
                                     if r[0] > now - 3600]
            trial = list(self._kalshi_requests)
            room = 0
            while self._budget_allowed(now, lane, trial):
                trial.append([now, lane]); room += 1
            return room

    def kalshi_budget_available(self, lane="background"):
        with self._state_lock():
            self._load_state()
            now = self.wall_clock()
            return (now >= self.kalshi_paused_until
                    and not self._budget_wait(now, lane))

    @staticmethod
    def _cache_ttl(url):
        if "/orderbook" in url or "status=open" in url:
            return 0    # a cached book must never be stamped fresh
        if "candlesticks" in url:
            return 86400
        if "/series?" in url:
            return 3600
        if "status=settled" in url:
            return 120   # never outlast the settled recheck
        return 20

    def _throttle(self, host):
        now = self.clock()
        start = max(now, self._next.get(host, 0.0))
        if start > now:
            self.sleeper(start - now)
        self._next[host] = start + self.min_interval

    def _wait(self, seconds, why):
        seconds = max(0.0, float(seconds))
        self.stats["waits"] += 1
        self.stats["waited_seconds"] += seconds
        if self.on_wait:
            self.on_wait("%s Waiting %.0f seconds, then carrying on. "
                         "Everything downloaded so far is saved."
                         % (why, seconds))
        self.sleeper(seconds)

    def _kalshi_call(self, url):
        lane = getattr(self._local, "lane", "background")
        while True:
            with self._state_lock():
                self._load_state()
                now = self.wall_clock()
                if now < self.kalshi_paused_until:
                    raise self._paused_error()
                ttl = self._cache_ttl(url)
                hit = self._cache.get(url)
                if ttl and hit and now - hit[0] < ttl:
                    self.stats["cache_hits"] += 1
                    return json.loads(json.dumps(hit[1]))
                if ttl >= 120:   # candles/series/settled only, in DB
                    saved = self._store("_provider_cache_get", url, now)
                    if saved is not None:
                        self.stats["cache_hits"] += 1
                        return saved
                wait = self._budget_wait(now, lane)
                if wait and lane != "download":
                    self.stats["budget_denied"] += 1
                    raise PublicDataError(
                        "Kalshi's shared request budget is spent for "
                        "now, so this check waits instead of asking "
                        "again. Coins and records keep running.",
                        budget=True, resume_ts=now + wait)
                if not wait:
                    last = max((t for t, _l in self._kalshi_requests), default=0.0)
                    start = max(now, last + KALSHI_INTERVAL
                                if last else now)
                    if start > now:
                        self.sleeper(start - now)
                    self._kalshi_requests.append([start, lane])
                    self._save_state()   # counted before the network
                    self.stats["requests"][KALSHI_HOST] = \
                        self.stats["requests"].get(KALSHI_HOST, 0) + 1
                    ledger_id = self._store("_provider_request",
                                            KALSHI_HOST, start, lane, url)
                    try:
                        out = self.getter(url)
                    except urllib.error.HTTPError as e:
                        self._store("_provider_request_outcome", ledger_id,
                                    "http_%d" % e.code, str(e))
                        if e.code != 429:
                            raise
                        self.stats["rate_limited"] += 1
                        at = self.wall_clock()
                        if self._last_429 and at - self._last_429 \
                                >= KALSHI_STREAK_RESET_SECONDS:
                            self.kalshi_429_streak = 0
                        self.kalshi_429_streak += 1
                        self._last_429 = at
                        headers = e.headers or {}
                        asked = max(
                            fnum(headers.get("Retry-After")) or 0,
                            fnum(headers.get("X-RateLimit-Reset")) or 0)
                        if asked > 1_000_000_000:   # an epoch, not a span
                            asked = max(0.0, asked - at)
                        base = KALSHI_COOLDOWNS[min(
                            self.kalshi_429_streak - 1,
                            len(KALSHI_COOLDOWNS) - 1)]
                        self.kalshi_paused_until = (
                            at + max(base, asked)
                            + max(0.0, min(KALSHI_JITTER, self.jitter())))
                        self._save_state(); self._state_changed()
                        raise self._paused_error() from e
                    except (urllib.error.URLError, TimeoutError,
                            OSError) as e:
                        self._store("_provider_request_outcome", ledger_id,
                                    "error", str(e))
                        raise PublicDataError(
                            "Kalshi could not be reached (%s). No retry "
                            "was made; the next scheduled check tries "
                            "again inside the same budget." % e) from e
                    if self._last_429 and self.wall_clock() \
                            - self._last_429 \
                            >= KALSHI_STREAK_RESET_SECONDS:
                        self.kalshi_429_streak = 0
                        self.kalshi_paused_until = 0.0
                        self._last_429 = 0.0
                        self._save_state(); self._state_changed()
                    self._store("_provider_request_outcome", ledger_id,
                                "ok", "")
                    if ttl:
                        self._cache[url] = (start, out)
                    if ttl >= 120:
                        self._store("_provider_cache_put", url, start,
                                    ttl, out)
                    return out
            # A manual download waits outside the lock, so the
            # minute checks are never held up behind it.
            self._wait(wait + 0.1,
                       "Kalshi's shared request budget is spent.")

    def __call__(self, url):
        host = urllib.parse.urlparse(url).netloc
        if host == KALSHI_HOST:
            with self._lock:
                return self._kalshi_call(url)
        # Every other provider this getter owns (the three BTC feeds
        # and Coinbase closes): paced, ledgered before the network,
        # and never retried inline. A 429 hard-stops only that host,
        # persisted in the DB when bound, for at least five minutes
        # or as long as its header asked. The next scheduled check
        # is the retry for a 5xx/network error; a download resumes
        # where it left off because finished work was saved first.
        with self._lock:
            now = self.wall_clock()
            paused = max(self._provider_pauses.get(host, 0.0),
                         self._store("_provider_paused_until", host) or 0.0)
            if now < paused:
                raise PublicDataError(
                    "%s asked us to slow down (429), so no requests "
                    "are being made to it until its pause ends. Other "
                    "providers keep running." % host,
                    rate_limited=True, resume_ts=paused)
            self._throttle(host)
            at = self.wall_clock()
            self.stats["requests"][host] = \
                self.stats["requests"].get(host, 0) + 1
            ledger_id = self._store(
                "_provider_request", host, at,
                getattr(self._local, "lane", "background"), url)
            try:
                out = self.getter(url)
            except urllib.error.HTTPError as e:
                self._store("_provider_request_outcome", ledger_id,
                            "http_%d" % e.code, str(e))
                if e.code != 429:
                    raise
                self.stats["rate_limited"] += 1
                asked = fnum(e.headers.get("Retry-After")) \
                    if e.headers else None
                if asked and asked > 1_000_000_000:
                    asked = max(0.0, asked - at)
                until = at + max(PROVIDER_429_PAUSE_SECONDS, asked or 0)
                self._provider_pauses[host] = until
                self._store("_provider_pause", host, until, at,
                            "429; no inline retry")
                raise PublicDataError(
                    "%s asked us to slow down (429), so it is stopped "
                    "at once with no retry. Everything downloaded so "
                    "far is saved and it resumes where it left off "
                    "after the pause. Other providers keep running."
                    % host, rate_limited=True, resume_ts=until) from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                self._store("_provider_request_outcome", ledger_id,
                            "error", str(e))
                raise PublicDataError(
                    "The public feed could not be reached (%s). No "
                    "retry was made; the next scheduled check tries "
                    "again. Everything downloaded so far is saved."
                    % e) from e
            self._store("_provider_request_outcome", ledger_id, "ok", "")
            return out

@dataclass
class FeedReading:
    name: str
    price: float = None
    source_ts: float = None
    fetched_ts: float = None
    error: str = ""

    @property
    def ok(self):
        return self.price is not None and not self.error

    def age(self, now=None):
        now = time.time() if now is None else now
        ref = self.source_ts or self.fetched_ts
        return None if ref is None else max(0.0, now - ref)


def parse_feed(name, data, fetched_ts):
    if name == "Coinbase":
        return FeedReading(name, fnum(data.get("price")),
                           parse_iso(data.get("time")), fetched_ts)
    if name == "Kraken":
        if data.get("error"):
            return FeedReading(name, error=str(data["error"]), fetched_ts=fetched_ts)
        pair = (data.get("result") or {}).get("XXBTZUSD") or {}
        c = pair.get("c") or [None]
        # Kraken's public ticker carries no timestamp; fetch time is
        # the honest freshness reference.
        return FeedReading(name, fnum(c[0]), None, fetched_ts)
    if name == "Bitstamp":
        return FeedReading(name, fnum(data.get("last")),
                           fnum(data.get("timestamp")), fetched_ts)
    raise ValueError("unknown feed " + name)


def fetch_feeds(getter=http_get_json, now=None):
    now = time.time() if now is None else now
    out = []
    for name, url in FEED_URLS.items():
        try:
            reading = parse_feed(name, getter(url), now)
            if reading.price is None and not reading.error:
                reading.error = "no price in the reply"
        except Exception as e:  # one feed down must never stop the rest
            reading = FeedReading(name, fetched_ts=now,
                                  error="%s: %s" % (type(e).__name__, e))
        out.append(reading)
    return out


class PublicMarkets:
    """Public, read-only endpoints. No credentials exist to pass.

    One paced getter is shared by live, order book, settled pages,
    candle history and BTC closes, so every Kalshi call in this
    process shares the same slow lane and the same 429 pause.
    """

    def __init__(self, getter=None):
        self.getter = RateLimitedGetter() if getter is None else getter

    def series_crypto(self):
        """The public Crypto catalog, through the same paced getter.
        This, not a ticker written in code, is what proves a series
        is really listed before the scout spends calls on it."""
        return self.getter(KALSHI_BASE + "/series?" + urllib.parse.urlencode(
            {"category": "Crypto"}))

    def markets_series(self, series, status="open", limit=1000,
                       cursor="", tickers=None, min_close_ts=None,
                       max_close_ts=None, min_settled_ts=None,
                       max_settled_ts=None):
        q = {"series_ticker": series, "limit": limit}
        if status:
            q["status"] = status
        if cursor:
            q["cursor"] = cursor
        if tickers:
            q["tickers"] = ",".join(tickers) if isinstance(
                tickers, (list, tuple)) else str(tickers)
        for name, value in (("min_close_ts", min_close_ts),
                            ("max_close_ts", max_close_ts),
                            ("min_settled_ts", min_settled_ts),
                            ("max_settled_ts", max_settled_ts)):
            if value is not None:
                q[name] = int(value)
        return self.getter(KALSHI_BASE + "/markets?" + urllib.parse.urlencode(q))

    def markets_event(self, event_ticker):
        """Every market in one event. Kalshi's docs: /markets
        filtered only by event_ticker is not paged, so a strike
        ladder can never arrive truncated the way a settled page
        of a whole series can."""
        return self.getter(KALSHI_BASE + "/markets?"
                           + urllib.parse.urlencode(
                               {"event_ticker": event_ticker}))

    def markets(self, status, limit=100, cursor="", min_close_ts=None):
        return self.markets_series(SERIES, status, limit=limit,
                                   cursor=cursor,
                                   min_close_ts=min_close_ts)

    def open_market(self, now=None):
        now = time.time() if now is None else now
        rows = self.markets("open", limit=10).get("markets") or []
        live = [m for m in rows if (parse_iso(m.get("close_time")) or 0) > now]
        live.sort(key=lambda m: parse_iso(m.get("close_time")) or 0)
        # Rollover can briefly list only the window that just ended.
        # No live window, no snapshot; the next poll picks it up.
        return live[0] if live else None

    def orderbook(self, ticker, depth=ORDERBOOK_DEPTH):
        """Current public book: real Yes and No bid levels with the
        contract quantity at each price. Current only; the feed does
        not serve past books, so history never invents depth."""
        return self.getter(
            KALSHI_BASE + "/markets/%s/orderbook?depth=%d"
            % (urllib.parse.quote(ticker, safe=""), int(depth)))

    def settled_pages(self, limit=200, max_windows=None, min_close_ts=None):
        """Settled windows, newest first, paced by the shared getter.
        Only as many pages as the amount asked for needs."""
        cursor, seen = "", 0
        while True:
            want = limit if max_windows is None else min(limit, max_windows - seen)
            if want <= 0:
                return
            data = self.markets("settled", limit=want, cursor=cursor,
                                min_close_ts=min_close_ts)
            rows = data.get("markets") or []
            older = False
            if min_close_ts is not None:
                kept = []
                for m in rows:
                    close = parse_iso(m.get("close_time"))
                    if close is not None and close < min_close_ts:
                        older = True
                    else:
                        kept.append(m)
                rows = kept
            if max_windows is not None:
                rows = rows[:max_windows - seen]
            seen += len(rows)
            yield rows
            cursor = data.get("cursor") or ""
            if older or not cursor or not rows:
                return
            if max_windows is not None and seen >= max_windows:
                return

    def candlesticks(self, ticker, open_ts, close_ts, series=SERIES):
        """Real 1-minute prices for one settled market, any series.

        The live endpoint first; old markets move behind a historical
        cutoff, so an empty or missing live answer falls back to the
        historical endpoint. Both endpoints reject a span over 5,000
        one-minute periods, so a longer market is asked for in
        chunks under that cap. Returns (candles, where they came
        from); the historical shape names its closes "close", the
        live one "close_dollars", and candle_close() reads both.
        """
        out, where, at = [], "none", int(open_ts)
        while at < int(close_ts):
            end = min(at + 4500 * 60, int(close_ts))
            q = urllib.parse.urlencode(
                {"start_ts": at, "end_ts": end, "period_interval": 1})
            paths = ("/series/%s/markets/%s/candlesticks?"
                     % (urllib.parse.quote(str(series), safe=""),
                        urllib.parse.quote(str(ticker), safe="")),
                     "/historical/markets/%s/candlesticks?"
                     % urllib.parse.quote(str(ticker), safe=""))
            for i, path in enumerate(paths):
                try:
                    data = self.getter(KALSHI_BASE + path + q)
                except urllib.error.HTTPError as e:
                    if e.code == 404 and i == 0:
                        continue
                    raise
                candles = (data or {}).get("candlesticks") or []
                if candles:
                    out += candles
                    where = "historical" if i else (
                        where if where == "historical" else "live")
                    break
            at = end
        return out, where

    def candlesticks_batch(self, windows, start_ts=None, end_ts=None):
        """Many windows in one request, the polite way.

        The feed allows 100 tickers but at most 10,000 candle periods
        a request, counting the whole time span for every ticker, so
        the caller keeps batches near 20 contiguous 15-minute
        windows. A week of history is then dozens of requests, not
        hundreds. Windows missing from the answer fall back to the
        one-window and historical endpoints.
        """
        q = urllib.parse.urlencode({
            "market_tickers": ",".join(w["ticker"] for w in windows),
            "start_ts": int(min(w["open_ts"] for w in windows)
                            if start_ts is None else start_ts),
            "end_ts": int(max(w["close_ts"] for w in windows)
                          if end_ts is None else end_ts),
            "period_interval": 1})
        data = self.getter(KALSHI_BASE + "/markets/candlesticks?" + q)
        return {m.get("market_ticker"): m.get("candlesticks") or []
                for m in (data or {}).get("markets") or []}

    def coinbase_closes(self, start_ts, end_ts, progress=None):
        """BTC 1-minute closes, keyed by the minute they close.

        The feed stamps each candle with the minute it starts, so a
        candle stamped T closed at T+60. That is the close that lines
        up with a window price stamped at its end. Chunks stay well
        inside the feed's per-request candle cap.
        """
        closes, at = {}, int(start_ts)
        while at < int(end_ts):
            chunk_end = min(at + 240 * 60, int(end_ts))
            q = urllib.parse.urlencode(
                {"granularity": 60, "start": iso(at), "end": iso(chunk_end)})
            rows = self.getter(
                "https://api.exchange.coinbase.com/products/BTC-USD/"
                "candles?" + q)
            for row in rows or []:
                # [start, low, high, open, close, volume]
                if len(row) >= 5 and fnum(row[4]):
                    closes[int(row[0]) + 60] = float(row[4])
            at = chunk_end
            if progress:
                progress(len(closes))
        return closes


KalshiPublic = PublicMarkets

def candle_close(candle, name):
    """One candle close, either endpoint's spelling. Live and batch
    candles carry close_dollars; the archived historical endpoint
    carries plain close (official docs, checked 2026-12-15)."""
    block = (candle or {}).get(name) or {}
    value = fnum(block.get("close_dollars"))
    return fnum(block.get("close")) if value is None else value


def market_row(m, source):
    return {
        "ticker": m.get("ticker"), "event_ticker": m.get("event_ticker"),
        "open_ts": parse_iso(m.get("open_time")),
        "close_ts": parse_iso(m.get("close_time")),
        "target": fnum(m.get("floor_strike")), "status": m.get("status") or "",
        "result": m.get("result") or "",
        "expiration_value": fnum(m.get("expiration_value")),
        "settlement_ts": parse_iso(m.get("settlement_ts")),
        "volume": fnum(m.get("volume_fp")), "source": source,
    }


def _limited_json(row, limit=6000):
    """Keep the public fields that explain a market without letting
    an unbounded catalog reply bloat an 8 GB computer."""
    clean = {}
    for k, v in (row or {}).items():
        clean[k] = v[:1200] if isinstance(v, str) else v
    text = json.dumps(clean, default=str, separators=(",", ":"))
    if len(text) <= limit:
        return text
    keep = ("ticker", "series_ticker", "event_ticker", "title",
            "category", "frequency", "open_time", "close_time",
            "floor_strike", "cap_strike", "strike_type", "status",
            "result", "volume_fp", "rules_primary", "rules_secondary")
    return json.dumps({k: clean.get(k) for k in keep if k in clean},
                      default=str, separators=(",", ":"))[:limit]


def _asset_of(ticker, title=""):
    text = ("%s %s" % (ticker or "", title or "")).upper()
    for asset, words in (("BTC", ("BTC", "BITCOIN")),
                         ("ETH", ("ETH", "ETHEREUM")),
                         ("SOL", ("SOL", "SOLANA")),
                         ("XRP", ("XRP",)), ("DOGE", ("DOGE",))):
        if any(w in text for w in words):
            return asset
    return ""


def _quote(m, name):
    """Dollars first; a plain field over 1 is cents. Missing stays
    missing, never a made-up price."""
    value = fnum(m.get(name + "_dollars"))
    if value is None:
        value = fnum(m.get(name))
        if value is not None and value > 1:
            value /= 100.0
    return value


def _size(m, name):
    for key in (name + "_size_fp", name + "_size", name + "_qty_fp",
                name + "_qty"):
        if fnum(m.get(key)) is not None:
            return fnum(m.get(key))
    return None


def scout_quote(m):
    q = {k: _quote(m, k) for k in ("yes_bid", "yes_ask", "no_bid",
                                   "no_ask", "last_price")}
    q.update({k + "_size": _size(m, k)
              for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")})
    q["volume"] = fnum(m.get("volume_fp"))
    if q["volume"] is None:
        q["volume"] = fnum(m.get("volume"))
    q["spread"] = (round(q["yes_ask"] - q["yes_bid"], 6)
                   if q["yes_ask"] is not None
                   and q["yes_bid"] is not None else None)
    return q


def timeframe_label(seconds):
    if not seconds or seconds <= 0:
        return "unknown length"
    if seconds < 3600:
        return "%g minutes" % round(seconds / 60.0, 1)
    if seconds < 172800:
        return "%g hours" % round(seconds / 3600.0, 1)
    return "%g days" % round(seconds / 86400.0, 1)


def taker_fee(contracts, price, multiplier=1.0):
    """Verified Kalshi fee schedule, effective July 7, 2026:
    round up(0.07 x C x P x (1-P)), where round up means fee plus
    position cost is rounded up to a centicent ($0.0001). The live
    series record showed quadratic, multiplier 1. Paper math; real
    account balance rounding can differ by a cent."""
    if contracts <= 0 or price is None or not (0 < price < 1):
        return 0.0
    cost = contracts * price
    raw = multiplier * 0.07 * contracts * price * (1 - price)
    total = math.ceil((cost + raw) * 10000 - 1e-9) / 10000.0
    return round(total - cost, 6)


def parse_orderbook(data):
    """Verified public shape (2026-12-14): orderbook_fp with
    yes_dollars / no_dollars, each [price, quantity] string pairs.
    Bad levels are dropped, never repaired or invented."""
    book = (data or {}).get("orderbook_fp") or {}
    out = {}
    for side in ("yes", "no"):
        levels = []
        for row in book.get(side + "_dollars") or []:
            if len(row) < 2:
                continue
            price, qty = fnum(row[0]), fnum(row[1])
            if price is not None and qty and 0 < price < 1 and qty > 0:
                levels.append([round(price, 4), qty])
        out[side] = sorted(levels)
    return out


def book_asks(book, side):
    """Asks for one side from the other side's real bids: a No bid
    at p is a Yes ask at 1-p, same quantity, and the reverse.
    Cheapest ask first."""
    opposite = book.get("no" if side == "yes" else "yes") or []
    return [[round(1 - p, 4), q] for p, q in reversed(opposite)
            if 0 < 1 - p < 1 and q > 0]


def walk_book(asks, requested, passes, available=None,
              queue_haircut=0.0, whole_contracts=False):
    """Immediate-or-cancel fake buy against recorded levels.

    Only levels whose price still passes are taken, only the
    quantity really there, and only what the paper money covers.
    The published taker fee is applied to each level separately
    and summed, so its centicent rounding is never hidden by
    averaging first. The remainder is cancelled, not chased.
    ``queue_haircut`` (the dynamic lane passes one) assumes part of
    the displayed depth is gone or ahead of us by the time a paper
    order could land, and ``whole_contracts`` floors to real whole
    tickets -- a 29.3773-contract fill at full best-ask depth was
    not a fill anyone could have had.
    """
    levels, filled, cost, fee = [], 0.0, 0.0, 0.0
    money = None if available is None else max(0.0, float(available))
    for price, qty in asks:
        if filled >= requested - 1e-12:
            break
        if not passes(price):
            break  # asks rise; nothing later can pass a price bar
        shown = float(qty) * (1.0 - max(0.0, min(0.9, queue_haircut)))
        take = min(shown, requested - filled)
        if money is not None:
            each = price + 0.07 * price * (1 - price)
            take = min(take, money / each if each else 0.0)
            while take > 1e-9 and take * price + taker_fee(take, price) > money + 1e-9:
                take = max(0.0, take - 0.0001)
        if whole_contracts:
            take = float(int(take + 1e-9))
        if take <= 1e-9:
            continue
        level_fee = taker_fee(take, price)
        levels.append({"price": price, "contracts": round(take, 6),
                       "fee": level_fee})
        filled += take; cost += take * price; fee += level_fee
        if money is not None:
            money -= take * price + level_fee
    return {"filled": round(filled, 6), "levels": levels,
            "avg_price": round(cost / filled, 6) if filled else None,
            "worst_price": levels[-1]["price"] if levels else None,
            "fee": round(fee, 6)}


def clean_btc_snapshots(snapshots, prefer="live"):
    """One honest BTC price series out of live and historical rows.

    Live rows are the median of three feeds at whatever second the
    minute poll landed on; historical rows are one feed's close on
    the minute boundary. Interleaving both over the same stretch
    invented a tiny step every few seconds between two slightly
    different prices for the same moment, and scaling that step by
    its few seconds badly inflated volatility. Scout rows are the
    same BTC price copied onto another market, so they never join.

    The preferred source wins where it exists -- live for the live
    model, regular historical closes for a backtest -- and the
    other only fills a real gap, when no preferred price is within
    90 seconds of it. A downloaded day and a recorded day still
    make one series and no moment is counted twice. Exact
    duplicate times keep one row.
    """
    by_source = {"live": {}, "historical": {}}
    for s in snapshots or []:
        source = s.get("source") or "live"
        if source not in by_source or not s.get("standin") \
                or s.get("ts") is None or s["standin"] <= 0:
            continue
        by_source[source][float(s["ts"])] = s
    primary_name = prefer if prefer in by_source else "live"
    other_name = "historical" if primary_name == "live" else "live"
    primary = [by_source[primary_name][t]
               for t in sorted(by_source[primary_name])]
    times = [float(s["ts"]) for s in primary]
    kept = list(primary)
    for ts in sorted(by_source[other_name]):
        i = bisect.bisect_left(times, ts)
        near = [times[j] for j in (i - 1, i) if 0 <= j < len(times)]
        if not near or min(abs(ts - t) for t in near) > 90:
            kept.append(by_source[other_name][ts])
    return sorted(kept, key=lambda s: s["ts"])


def realized_vol(snapshots, minimum_returns=10):
    """Measured from recorded snapshots only; gaps over 5 minutes
    are dropped, never bridged. The series is cleaned first, so a
    caller handing over every source at once cannot double-count
    one moment or let a scout copy move the number."""
    rows = clean_btc_snapshots(snapshots)
    scaled = []
    for a, b in zip(rows, rows[1:]):
        dt = b["ts"] - a["ts"]
        if 0 < dt <= 300:
            scaled.append(math.log(b["standin"] / a["standin"]) / math.sqrt(dt))
    if len(scaled) < minimum_returns:
        return None, len(scaled)
    return statistics.pstdev(scaled), len(scaled)


def time_left_bucket(seconds_left):
    """Plain time-left bands for calibration. A chance with two
    minutes left is never pooled with a chance a day out."""
    if seconds_left is None or seconds_left < 0:
        return "unknown"
    for limit, label in ((120, "under 2 minutes"),
                         (300, "2 to 5 minutes"),
                         (600, "5 to 10 minutes"),
                         (900, "10 to 15 minutes"),
                         (3600, "15 to 60 minutes"),
                         (86400, "1 to 24 hours")):
        if seconds_left <= limit:
            return label
    return "over a day"


def fair_probability(standin, target, seconds_left, vol,
                     settlement_average=True):
    """z = ln(stand-in/target) / (volatility x sqrt(effective
    seconds)); fair chance of Up is the normal curve up to z. No
    drift. Settlement is a 60-second average of the official
    index, not one spot print: T seconds out (T >= 60) the
    variance of that average is sigma^2(T-40), not sigma^2T
    (2026-12-15 Kalshi report; ignoring it made model sigma 1.75x
    the market's at T-2m and manufactured cheap longshots). The
    5-second floor is the report script's, for moments inside the
    averaging window itself, where this closed form is only a
    bound. settlement_average=False exists solely to reproduce
    the old, wrong single-print number in comparisons. The
    stand-in is still not the official index."""
    if not standin or not target or not vol or not seconds_left or seconds_left <= 0:
        return None
    effective = (max(float(seconds_left) - 40.0, 5.0)
                 if settlement_average else float(seconds_left))
    z = math.log(standin / target) / (vol * math.sqrt(effective))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


@dataclass
class PollResult:
    ts: float
    readings: list = field(default_factory=list)
    standin: float = None
    market: dict = None
    snapshot: dict = None
    settled_seen: int = 0
    graded: int = 0
    errors: list = field(default_factory=list)
    paper: dict = None
    orderbook: dict = None
    executions: list = field(default_factory=list)
    skipped: str = ""
    scout: dict = None
    fast: dict = None
    coins: dict = None
    priority: dict = None
    shadow: dict = None
    arbitrage: dict = None

    @property
    def ok(self):
        return self.market is not None and self.standin is not None


class TradingHive:
    def __init__(self, farm, client=None, feed_getter=None):
        self.farm = farm
        self.client = client or KalshiPublic()
        # Default BTC feeds ride the same paced, ledgered, 429-hard-
        # stop getter as Kalshi/Coinbase closes -- they used to call
        # http_get_json directly. An explicit fake still wins.
        shared = getattr(self.client, "getter", None)
        self.feed_getter = feed_getter or (
            shared if isinstance(shared, RateLimitedGetter)
            else http_get_json)
        with farm.lock:
            # A reader or the other process finishing a write is a
            # short wait, not a lost poll. The recording lock below
            # is what stops two recording polls overlapping at all.
            farm.db.execute("PRAGMA busy_timeout=15000")
            farm.db.executescript(SCHEMA)
            # Farms made before history existed gain the source column:
            # everything already recorded live stays marked live.
            cols = [r[1] for r in farm.db.execute(
                "PRAGMA table_info(kalshi_snapshots)")]
            if "source" not in cols:
                farm.db.execute(
                    "ALTER TABLE kalshi_snapshots ADD COLUMN source "
                    "TEXT DEFAULT 'live'")
            farm.db.execute(
                "UPDATE kalshi_snapshots SET source='live' "
                "WHERE source IS NULL OR source=''")
            farm.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS kalshi_snap_historical "
                "ON kalshi_snapshots(ticker, ts) WHERE source='historical'")
            farm.db.commit()
        self._evidence_cache = None
        self._monotonic = time.monotonic
        self._wall = time.time
        self._poll_lock = threading.Lock()
        getter = getattr(self.client, "getter", None)
        if isinstance(getter, RateLimitedGetter):
            getter.set_kalshi_pause(
                fnum(farm.get_setting("trading_kalshi_paused_until", "")) or 0,
                fnum(farm.get_setting("trading_kalshi_429_streak", "")) or 0)
            getter.on_kalshi_state = self._save_kalshi_state
            getter.bind_kalshi_state(
                Path(farm.data_dir) / "kalshi-rate-state.json")
            getter.bind_data_store(self)
        self.memory = Path(farm.data_dir) / "memory"
        self._ensure_memory()
        from .picks import PickChain
        self.picks = PickChain(self)
        from .history import KalshiHistory
        self.history = KalshiHistory(self)

    # -- fast and longer downloaded history (history.py) ----------------
    # A bounded background/button slice, never part of the minute
    # poll: the poll only reads the calibration chances a slice
    # already precomputed.
    def _kalshi_lane(self, lane):
        getter = getattr(self.client, "getter", None)
        if isinstance(getter, RateLimitedGetter):
            return getter.kalshi_lane(lane)
        return contextlib.nullcontext()

    def _broad_due_soon(self, now, within=60):
        """Is 5m (when listed) or longer due now or next minute?
        Read-only: only the lanes themselves move their due times."""
        longer = fnum(self.farm.get_setting(
            "trading_scout_markets_ts", "")) or 0
        if not longer or now + within - longer >= SCOUT_MARKETS_SECONDS:
            return True
        if self.farm.one("SELECT ticker FROM scout_series "
                         "WHERE ticker=?", (FAST_SERIES,)):
            fast = fnum(self.farm.get_setting(
                "trading_fast_markets_ts", "")) or 0
            if not fast or now + within - fast >= FAST_MARKETS_SECONDS:
                return True
        return False

    def history_backfill_slice(self, **kw):
        with self._kalshi_lane("history"):
            return self.history.backfill_slice(**kw)

    def history_due_slice(self, now=None, max_kalshi_requests=6,
                          budget_seconds=20, **kw):
        """The automated between-polls slice, one shared allowance.

        At most every ten minutes: 15m history first (at most two
        Kalshi requests), then the existing fast/longer slice with
        only the requests and seconds left. Total never exceeds
        ``max_kalshi_requests`` (clamped to the surplus pool's
        4/10 minutes) and the getter ledger is the hard ceiling
        either way: history has zero reserve and may spend only
        true surplus. Pending/open Kalshi trades, or a broad 5m/
        longer lane due now or next minute while recording is on,
        yield nothing to history: zero requests, due time kept.
        An explicit series_list keeps the old fast/longer-only
        behaviour, still in the surplus pool."""
        if kw.get("series_list"):
            with self._kalshi_lane("history"):
                return self.history.due_slice(
                    now=now, max_kalshi_requests=max_kalshi_requests,
                    budget_seconds=budget_seconds, **kw)
        now = time.time() if now is None else now
        last = fnum(self.farm.get_setting(
            "trading_history_slice_ts", "")) or 0
        if 0 <= now - last < HISTORY_SLICE_INTERVAL_SECONDS:
            return {"kalshi_requests": 0, "skipped": True,
                    "detail": "History finished under ten minutes "
                              "ago, so no requests were made."}
        attempt = fnum(self.farm.get_setting(
            "trading_history_attempt_ts", "")) or 0
        if 0 <= now - attempt < 60:
            return {"kalshi_requests": 0, "skipped": True,
                    "detail": "History just tried; it tries again "
                              "in about a minute."}
        # History has its own bounded reserve (2 per 10 minutes,
        # 12 an hour) and the trading lanes keep theirs, so it no
        # longer yields to every broad lane due next minute -- that
        # deferral plus a zero reserve left your PC at 0
        # history candles. Open money still goes first below.
        if self._busy_kalshi():
            fifteen = self.history_15m_slice(now=now, max_kalshi_requests=0,
                                             budget_seconds=0)
            return {"kalshi_requests": 0, "skipped": True,
                    "history_15m": fifteen, "detail": fifteen["detail"]}
        started = self._monotonic()
        total = min(4, max(0, int(max_kalshi_requests)))
        fifteen = self.history_15m_slice(
            now=now, max_kalshi_requests=max(
                1, total // 2) if total else 0,
            budget_seconds=budget_seconds)
        remaining = total - fifteen["kalshi_requests"]
        seconds = float(budget_seconds) - (self._monotonic() - started)
        other = None
        if remaining > 0 and seconds > 0 and not (
                fifteen["paused"] or fifteen["budget"]
                or fifteen["error"] or self.is_stopped()):
            with self._kalshi_lane("history"):
                other = self.history.backfill_slice(
                    now=now, max_kalshi_requests=remaining,
                    budget_seconds=seconds, **kw)
        if other is None:
            if fifteen["kalshi_requests"] or fifteen["up_to_date"]:
                self.farm.set_setting("trading_history_slice_ts",
                                      repr(float(now)))
            other = {"kalshi_requests": 0, "detail": "", "error": "",
                     "paused": fifteen["paused"]}
        out = dict(other)
        out["kalshi_requests"] = (fifteen["kalshi_requests"]
                                  + other.get("kalshi_requests", 0))
        out["history_15m"] = fifteen
        out["detail"] = " ".join(x for x in (
            fifteen["detail"], other.get("detail")) if x)
        return out

    def history_status(self):
        return self.history.status()

    # -- data plane record: DB cache, provider ledger, gaps --------------
    def _provider_cache_get(self, url, now):
        key = hashlib.sha256(url.encode()).hexdigest()
        row = self.farm.one(
            "SELECT * FROM provider_cache WHERE cache_key=?", (key,))
        if not row or now >= row["expires_ts"]:
            return None
        return json.loads(row["payload_json"])

    def _provider_cache_put(self, url, fetched_ts, ttl, payload):
        self.farm.ex(
            "INSERT OR REPLACE INTO provider_cache(cache_key,host,url,"
            "fetched_ts,expires_ts,payload_json) VALUES(?,?,?,?,?,?)",
            (hashlib.sha256(url.encode()).hexdigest(),
             urllib.parse.urlparse(url).netloc, url, fetched_ts,
             fetched_ts + ttl, json.dumps(payload)))
        # Bounded housekeeping: expired rows only, never live data.
        self.farm.ex("DELETE FROM provider_cache WHERE expires_ts<?",
                     (fetched_ts - 86400,))

    def _provider_request(self, host, ts, lane, url):
        parsed = urllib.parse.urlparse(url)
        return self.farm.ex(
            "INSERT INTO provider_request_ledger(ts,host,lane,path) "
            "VALUES(?,?,?,?)",
            (ts, host, lane, parsed.path + (
                "?" + parsed.query if parsed.query else "")))

    def _provider_request_outcome(self, ledger_id, outcome, detail):
        if ledger_id:
            self.farm.ex(
                "UPDATE provider_request_ledger SET outcome=?,detail=? "
                "WHERE id=?", (outcome, str(detail or "")[:500], ledger_id))

    def _provider_paused_until(self, host):
        row = self.farm.one(
            "SELECT paused_until FROM provider_pauses WHERE host=?",
            (host,))
        return float(row["paused_until"] or 0) if row else 0.0

    def _provider_pause(self, host, until, now, detail):
        old = self.farm.one(
            "SELECT streak FROM provider_pauses WHERE host=?", (host,))
        self.farm.ex(
            "INSERT OR REPLACE INTO provider_pauses(host,paused_until,"
            "streak,updated,detail) VALUES(?,?,?,?,?)",
            (host, until, int((old or {}).get("streak") or 0) + 1,
             now, detail))

    def record_data_gap(self, lane, reason, now=None, expected_ts=None,
                        got_ts=None, expected="", got="", detail="",
                        dedupe=None):
        """One honest gap row. Dedupe is by the moment that was
        expected, so a starved lane fills the ledger once a due
        moment, not once a retry loop."""
        now = time.time() if now is None else now
        key = dedupe or "%s|%s|%s|%s" % (
            lane, reason, expected_ts if expected_ts is not None else now,
            expected)
        self.farm.ex(
            "INSERT OR IGNORE INTO data_gap_ledger(ts,lane,expected_ts,"
            "got_ts,expected,got,reason,detail,dedupe_key) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (now, lane, expected_ts, got_ts, str(expected or ""),
             str(got or ""), reason, str(detail or "")[:1000], key))
        return key

    def data_freshness(self, now=None):
        now = time.time() if now is None else now
        return {"lanes": self.lane_status(now),
                "gaps": self.farm.q(
                    "SELECT * FROM data_gap_ledger ORDER BY id DESC "
                    "LIMIT 50"),
                "providers": self.farm.q(
                    "SELECT host,lane,COUNT(*) requests,MAX(ts) last_ts "
                    "FROM provider_request_ledger WHERE ts>? "
                    "GROUP BY host,lane ORDER BY host,lane", (now - 3600,)),
                "pauses": self.farm.q("SELECT * FROM provider_pauses")}

    # -- Kalshi pause ------------------------------------------------------
    def _save_kalshi_state(self, until, streak):
        self.farm.set_setting("trading_kalshi_paused_until", repr(float(until)))
        self.farm.set_setting("trading_kalshi_429_streak", str(int(streak)))

    def rate_limit_state(self, now=None):
        now = time.time() if now is None else now
        getter = getattr(self.client, "getter", None)
        if isinstance(getter, RateLimitedGetter):
            getter.refresh_kalshi_state()
        until = (getter.kalshi_paused_until
                 if isinstance(getter, RateLimitedGetter) else
                 fnum(self.farm.get_setting(
                     "trading_kalshi_paused_until", "")) or 0)
        streak = (getter.kalshi_429_streak
                  if isinstance(getter, RateLimitedGetter) else
                  int(fnum(self.farm.get_setting(
                      "trading_kalshi_429_streak", "")) or 0))
        paused = now < until
        text = ""
        if paused:
            when = _local_time(until, with_zone=True)
            text = ("Kalshi asked us to slow down (429), so recording "
                    "is paused until %s. No Kalshi requests are being "
                    "made. Everything saved stays saved, pending fake "
                    "orders stay pending, and recording resumes by "
                    "itself then. Only you turning recording off "
                    "keeps it off." % when)
        return {"paused": paused, "resume_ts": until or None,
                "streak": streak, "text": text}

    # -- Emergency Stop and kill permission -------------------------------
    # The stop is not a dump button. New entries, scans, downloads,
    # campaigns and arbitrage stop at once and pending fake entries
    # are cancelled, while trades already in keep their prices,
    # books and own plans. A plan that says sell sells by itself.
    # Ask-me-first/admin selection governs manual/emergency killing
    # only, never routine profit, stop, regime or time exits.
    def _table_exists(self, name):
        return self.farm.one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name=?", (name,)) is not None

    def is_stopped(self):
        """Either saved flag is the stop, so the older stop button
        (trading_stopped) and Emergency Stop (farm_stopped) can
        never disagree about whether new work may start."""
        return (self.farm.get_setting("farm_stopped") == "1"
                or self.farm.get_setting("trading_stopped") == "1")

    def _open_kalshi_tickers(self):
        tickers = {r["ticker"] for r in self.farm.q(
            "SELECT DISTINCT ticker FROM kalshi_paper WHERE state='open'")}
        if self._table_exists("dynamic_picks"):
            tickers.update(r["symbol"] for r in self.farm.q(
                "SELECT DISTINCT symbol FROM dynamic_picks "
                "WHERE lane='kalshi' AND state='open'"))
        return sorted(t for t in tickers if t)

    def _open_coin_campaigns(self):
        if not self._table_exists("spot_campaigns"):
            return []
        return self.farm.q(
            "SELECT id,product,strategy,state FROM spot_campaigns "
            "WHERE state!='CLOSED' ORDER BY id")

    def open_trades(self):
        """What the stop must keep watching, by stable name."""
        kalshi = self._open_kalshi_tickers()
        coins = self._open_coin_campaigns()
        picks = []
        if self._table_exists("dynamic_picks"):
            picks = self.farm.q(
                "SELECT id,lane,symbol,rule,side,state,external_id "
                "FROM dynamic_picks WHERE state='open' ORDER BY id")
        # Lane counts come from the actual rows: Polymarket open
        # picks are Polymarket, never Kalshi (2026-12-16 live
        # discrepancy), and a stop must keep watching them too.
        poly = [r for r in picks if r["lane"] == "polymarket"]
        return {"kalshi_tickers": kalshi, "coin_campaigns": coins,
                "picks": picks, "polymarket_picks": poly,
                "kalshi": len(kalshi), "coins": len(coins),
                "polymarket": len(poly),
                "total": len(kalshi) + len(coins) + len(poly)}

    def _kalshi_series(self, ticker):
        row = self.farm.one(
            "SELECT series FROM scout_markets WHERE ticker=?", (ticker,))
        if row and row["series"]:
            return row["series"]
        for series in (FAST_SERIES, SERIES, LONGER_SERIES):
            if str(ticker or "").startswith(series):
                return series
        return SERIES

    def _cancel_pending_entries(self, now):
        """Pending is not a trade yet. Cancelling it is how the
        stop blocks a new entry decided a minute earlier, instead
        of letting a stale pick fill when the stop is lifted.
        Open rows are never touched here."""
        why = (STOP_TEXT + " This fake entry had not filled, so it "
               "was cancelled; no trade was closed.")
        orders = self.farm.q(
            "SELECT id FROM kalshi_paper_orders WHERE state='pending'")
        for r in orders:
            self.farm.ex(
                "UPDATE kalshi_paper_orders SET state='no_fill',"
                "execution_ts=?,outcome_reason=? WHERE id=?",
                (now, why, r["id"]))
        picks = []
        if self._table_exists("dynamic_picks"):
            picks = self.farm.q(
                "SELECT id,lane FROM dynamic_picks "
                "WHERE state='pending'")
            for r in picks:
                self.farm.ex(
                    "UPDATE dynamic_picks SET state=?,reason=? "
                    "WHERE id=?",
                    ("no_fill" if r["lane"] == "kalshi" else "refused",
                     why, r["id"]))
        return {"orders": len(orders), "picks": len(picks),
                "total": len(orders) + len(picks)}

    def stop_state(self, now=None):
        now = time.time() if now is None else now
        stopped = self.is_stopped()
        open_rows = self.open_trades()
        since = fnum(self.farm.get_setting("farm_stopped_ts", ""))
        if stopped:
            text = STOP_TEXT + (
                " %d Kalshi market(s) and %d coin campaign(s) are "
                "still being watched." % (open_rows["kalshi"],
                                          open_rows["coins"])
                if open_rows["total"] else
                " Nothing is open, so no market requests are needed.")
        else:
            text = ("Emergency Stop is off. New work may start only "
                    "where you already turned it on.")
        return {"stopped": stopped,
                "farm_stopped": self.farm.get_setting("farm_stopped") == "1",
                "trading_stopped":
                    self.farm.get_setting("trading_stopped") == "1",
                "since": since if stopped else None,
                "reason": self.farm.get_setting("farm_stopped_reason", "")
                if stopped else "",
                "open": open_rows, "monitoring": bool(
                    stopped and open_rows["total"]),
                "text": text, "now": now}

    def stop_all(self, now=None, reason=""):
        """Emergency Stop. Persistent, immediate, and not a dump.

        Both saved flags go on, the old edge rule goes off, and
        unfilled fake entries are cancelled. Recording and coin
        intent are left exactly as you set them: the polls
        themselves switch to watching open trades only, even if
        recording was off, until he resumes."""
        now = time.time() if now is None else now
        already = self.is_stopped()
        since = fnum(self.farm.get_setting("farm_stopped_ts", ""))
        self.farm.set_setting("farm_stopped", "1")
        self.farm.set_setting("trading_stopped", "1")
        self.farm.set_setting("trading_auto", "0")
        if not already or not since:
            self.farm.set_setting("farm_stopped_ts", repr(float(now)))
        if reason:
            self.farm.set_setting("farm_stopped_reason", str(reason))
        cancelled = self._cancel_pending_entries(now)
        state = self.stop_state(now)
        self.audit("emergency_stop", state["text"],
                   {"cancelled": cancelled, "reason": str(reason or ""),
                    "open": {k: state["open"][k]
                             for k in ("kalshi", "coins", "total")}},
                   ts=now)
        return dict(state, cancelled=cancelled)

    def resume_all(self, now=None):
        """Only the stop lifts. Nothing is switched on for you:
        recording, coins, dynamic picks and the edge rule stay
        however he left them, and cancelled entries stay cancelled."""
        now = time.time() if now is None else now
        self.farm.set_setting("farm_stopped", "0")
        self.farm.set_setting("trading_stopped", "0")
        self.farm.set_setting("farm_stopped_ts", "")
        self.farm.set_setting("farm_stopped_reason", "")
        state = self.stop_state(now)
        self.audit("emergency_resume", state["text"], {}, ts=now)
        return state

    @staticmethod
    def _permission_name(permission):
        text = str(permission or "").strip().lower().replace("-", " ")
        text = " ".join(text.replace("_", " ").split())
        return {"auto": "auto", "auto kill": "auto",
                "auto kill ok": "auto", "ask": "ask",
                "ask me first": "ask", "admin": "ask",
                "admin only": "ask"}.get(text)

    def set_exit_permission(self, scope, key, permission, now=None):
        """your choice for one trade, type or lane.

        Stable keys the lanes actually use: trade
        'kalshi-pick:12' / 'kalshi-paper:3' / 'coins-campaign:4',
        type 'kalshi-15m' / 'coins-cycle_grid', lane 'kalshi' /
        'coins'. An empty permission clears the choice back to
        unchosen, which still means Ask me first."""
        now = time.time() if now is None else now
        scope = str(scope or "").strip().lower()
        key = str(key or "").strip()
        if scope not in EXIT_PERMISSION_SCOPES or not key:
            raise ValueError("Pick one trade, type or lane first.")
        if permission in (None, "", "none", "unchosen"):
            self.farm.ex(
                "DELETE FROM trade_exit_permissions "
                "WHERE scope=? AND key=?", (scope, key))
            return {"scope": scope, "key": key, "permission": "ask",
                    "label": EXIT_PERMISSION_LABELS["ask"],
                    "selected": False, "auto": False,
                    "text": "No choice saved, so it is Ask me first."}
        name = self._permission_name(permission)
        if name is None:
            raise ValueError("Pick Auto-kill OK or Ask me first.")
        self.farm.ex(
            "INSERT OR REPLACE INTO trade_exit_permissions"
            "(scope,key,permission,updated) VALUES(?,?,?,?)",
            (scope, key, name, now))
        return {"scope": scope, "key": key, "permission": name,
                "label": EXIT_PERMISSION_LABELS[name],
                "selected": True, "auto": name == "auto",
                "text": "%s %s: %s." % (scope, key,
                                        EXIT_PERMISSION_LABELS[name])}

    def exit_permissions(self):
        return self.farm.q(
            "SELECT * FROM trade_exit_permissions "
            "ORDER BY scope, key")

    def exit_permission(self, trade=None, lane=None, kind=None,
                        trade_type=None):
        """Trade choice first, then type, then lane. No choice at
        any level is Ask me first, said as unchosen rather than
        dressed up as a selection you never made."""
        kind = kind or trade_type
        # The window groups Kalshi lengths as 15m-or-faster and
        # longer; an exact type choice still wins over its group.
        alias = None
        if str(kind or "").startswith("kalshi-"):
            alias = ("kalshi-15m" if kind in
                     ("kalshi-5m", "kalshi-15m") else "kalshi-longer")
        for scope, key in (("trade", trade), ("type", kind),
                           ("type", alias), ("lane", lane)):
            if not key:
                continue
            row = self.farm.one(
                "SELECT * FROM trade_exit_permissions "
                "WHERE scope=? AND key=?", (scope, str(key).strip()))
            if row and row["permission"] in EXIT_PERMISSIONS:
                name = row["permission"]
                return {"permission": name,
                        "label": EXIT_PERMISSION_LABELS[name],
                        "selected": True, "source": scope,
                        "key": row["key"], "auto": name == "auto",
                        "text": "%s, chosen for this %s."
                        % (EXIT_PERMISSION_LABELS[name], scope)}
        return {"permission": "ask",
                "label": EXIT_PERMISSION_LABELS["ask"],
                "selected": False, "source": None, "key": None,
                "auto": False,
                "text": "Ask me first. Nothing was preselected."}

    def may_auto_exit(self, trade=None, lane=None, kind=None,
                      trade_type=None):
        return self.exit_permission(trade, lane, kind, trade_type)["auto"]

    def request_exit_approval(self, trade, lane=None, kind=None,
                              reason="", label=None, now=None,
                              details=None, trade_type=None):
        """One waiting plain approval per trade, UPDATED in place.

        However many minutes its plan keeps saying exit there is one
        waiting row, but its reason, buyer price and seconds left are
        always the newest check's -- pick 311 flipped from "lost
        enough" to "made its planned profit" and you was still
        shown the stale first story at the one moment selling paid.
        Nothing is sold here, ever."""
        now = time.time() if now is None else now
        kind = kind or trade_type
        trade = str(trade or label or lane or "trade")
        name = label or trade
        details = details or {}
        buyer = details.get("best_buyer")
        seconds = details.get("seconds_left")
        market = ""
        if buyer is not None or seconds is not None or \
                "best_buyer" in details:
            market = (" Best buyer %s%s." % (
                "none right now -- nobody is buying, so it could not "
                "be sold this check" if buyer is None
                else "%.1f cents" % (buyer * 100),
                ", %.0f seconds left" % seconds
                if seconds is not None else ""))
        detail = ("Ask me first: %s. Its own plan says exit: %s%s "
                  "Nothing was sold and adding is paused. Only your "
                  "Kill button can close this fake trade."
                  % (name, reason or "the plan's exit rule was hit.",
                     market))
        for row in self.farm.q(
                "SELECT * FROM approvals WHERE kind='trade_exit' "
                "AND status='waiting' ORDER BY id"):
            try:
                payload = json.loads(row.get("payload") or "{}")
            except Exception:
                payload = {}
            if payload.get("trade") == trade:
                first = payload.get("first_requested_ts") or now
                changed = (payload.get("reason") != reason or
                           (payload.get("details") or {}).get(
                               "best_buyer") != buyer)
                payload.update(lane=lane, type=kind, reason=reason,
                               label=name, details=details,
                               first_requested_ts=first,
                               updated_ts=now,
                               updates=int(payload.get("updates") or 0)
                               + 1)
                self.farm.ex(
                    "UPDATE approvals SET detail=?,payload=? WHERE id=?",
                    (detail, json.dumps(payload, default=str),
                     row["id"]))
                if changed:
                    self.audit("exit_approval_updated", detail, payload,
                               ts=now)
                return {"approval_id": row["id"], "created": False,
                        "updated": True, "changed": changed,
                        "first_requested_ts": first, "text": detail}
        payload = {"trade": trade, "lane": lane, "type": kind,
                   "reason": reason, "label": name,
                   "details": details, "first_requested_ts": now,
                   "updated_ts": now, "updates": 0}
        approval_id = self.farm.ex(
            "INSERT INTO approvals(kind,detail,payload,created) "
            "VALUES('trade_exit',?,?,?)",
            (detail, json.dumps(payload, default=str),
             saved_stamp(now)))
        self.audit("exit_approval", detail, payload, ts=now)
        return {"approval_id": approval_id, "created": True,
                "updated": False, "changed": True,
                "first_requested_ts": now, "text": detail}

    def resolve_exit_approvals(self, trade, result="",
                               status="closed_without_approval"):
        """Close a waiting exit because the trade ended some other
        way. Settlement is NOT you approving anything, so the
        saved status never says "approved" unless a caller that is
        really his button passes its own honest status."""
        done = 0
        for row in self.farm.q(
                "SELECT * FROM approvals WHERE kind='trade_exit' "
                "AND status='waiting'"):
            try:
                payload = json.loads(row.get("payload") or "{}")
            except Exception:
                continue
            if payload.get("trade") == str(trade):
                self.farm.ex(
                    "UPDATE approvals SET status=?,result=? WHERE id=?",
                    (status, result, row["id"]))
                done += 1
        return done

    # -- pre-agreed no-answer fallback: default OFF, nothing picked --
    def set_exit_fallback(self, scope, key, choice=None,
                          no_answer_seconds=None, by_joshua=False,
                          now=None):
        """your own pre-agreed fallback, or nothing.

        Shipped and unchosen state is OFF: Ask me first means ask,
        forever, and no code here sells. Only an explicit call
        carrying ``by_joshua=True`` (his button, never a worker) may
        save "sell_if_no_answer" with the seconds HE picked; an
        empty choice clears it back to off."""
        if not by_joshua:
            return {"ok": False, "selected": False,
                    "text": "Only you can choose a no-answer "
                            "fallback. It stays off; nothing is sold."}
        scope, key = str(scope or "").lower(), str(key or "").strip()
        if scope not in EXIT_PERMISSION_SCOPES or not key:
            raise ValueError("Pick one trade, type or lane first.")
        setting = "exit_fallback:%s:%s" % (scope, key)
        if choice in (None, "", "none", "off", "unchosen"):
            self.farm.set_setting(setting, "")
            return self.exit_fallback(**{scope: key} if scope != "type"
                                      else {"kind": key})
        if choice != "sell_if_no_answer":
            raise ValueError("Fallback is off, or sell if I do not "
                             "answer in the seconds I pick.")
        seconds = float(no_answer_seconds or 0)
        if not 15 <= seconds <= 86400:
            raise ValueError("Pick how many seconds to wait for you, "
                             "15 to 86400.")
        self.farm.set_setting(setting, json.dumps(
            {"choice": choice, "no_answer_seconds": seconds,
             "chosen_ts": time.time() if now is None else now}))
        return {"ok": True, "selected": True, "choice": choice,
                "no_answer_seconds": seconds, "scope": scope,
                "key": key,
                "text": "Your choice: if you do not answer in %.0f "
                        "seconds, sell to the real buyers then. "
                        "Clear it any time and it is off again."
                        % seconds}

    def exit_fallback(self, trade=None, lane=None, kind=None):
        for scope, key in (("trade", trade), ("type", kind),
                           ("lane", lane)):
            if not key:
                continue
            try:
                saved = json.loads(self.farm.get_setting(
                    "exit_fallback:%s:%s" % (scope, key), "") or "{}")
            except Exception:
                saved = {}
            if saved.get("choice") == "sell_if_no_answer" and \
                    saved.get("no_answer_seconds"):
                return {"selected": True, "scope": scope, "key": key,
                        "choice": saved["choice"],
                        "no_answer_seconds":
                            float(saved["no_answer_seconds"]),
                        "text": "Your pre-agreed fallback: sell if "
                                "you do not answer in %.0f seconds."
                                % float(saved["no_answer_seconds"])}
        return {"selected": False, "choice": None,
                "no_answer_seconds": None,
                "text": "No fallback chosen. Ask me first means it "
                        "keeps asking and sells nothing."}

    def exit_decision(self, trade=None, lane=None, kind=None,
                      reason="", label=None, now=None, details=None,
                      request=True, trade_type=None):
        """The one hook every lane calls when a plan says SELL.

        A planned paper sell is routine execution: profit target,
        grid target, stop/loss, regime invalid or time. It always
        returns action 'exit', creates no approval, and is never
        gated by Ask-me-first/auto-kill selection. STOP/KILL is
        manual/emergency only and lives in kill_trade_by_joshua."""
        kind = kind or trade_type
        # The sell path reads NO permission record at all (sweep,
        # 2026-12-19): the old Ask-me-first/auto-kill table cannot
        # gate, delay or even describe a planned sell. The fields
        # below stay only so pick records keep their shape; their
        # values state the fact, not a permission that was read.
        return {"permission": "planned_sell", "label": "Planned sell",
                "selected": False, "source": "the trade's own plan",
                "key": None, "auto": True,
                "action": "exit", "approval_id": None,
                "approval_created": False, "approval_changed": False,
                "first_requested_ts": None, "fallback": None,
                "planned_sell": True,
                "text": "Planned sell: this trade's own plan says "
                        "sell, so it sells automatically in paper. "
                        "This is not a manual or emergency kill."}

    def kill_trade_by_joshua(self, trade, *, now=None,
                             by_joshua=False):
        """your confirmed Kill button for one stable trade key.

        Coins and the older paper book are closed here against a
        fresh real price/book. A dynamic Kalshi pick belongs to
        picks.py, so this delegates to its public kill hook when
        parent integration adds it and otherwise says plainly that
        nothing was killed. Workers must never call this."""
        if not by_joshua:
            return {"ok": False, "reason":
                    "Only your own Kill button can do that."}
        now = time.time() if now is None else now
        key = str(trade or "")
        try:
            prefix, raw = key.rsplit(":", 1); ident = int(raw)
        except (ValueError, TypeError):
            return {"ok": False, "reason": "That trade was not found."}
        if prefix == "coins-campaign":
            spot = getattr(self.farm, "spot", None)
            if spot is None:
                return {"ok": False,
                        "reason": "The coin lane is not ready."}
            return spot.kill_campaign(ident, now=now, by_joshua=True)
        if prefix in ("kalshi-pick", "coins-pick"):
            fn = getattr(getattr(self, "picks", None),
                         "kill_pick_by_joshua", None)
            if not callable(fn):
                return {"ok": False, "needs_integration": True,
                        "reason": "The dynamic pick kill hook is not "
                                  "connected yet, so nothing was "
                                  "killed. It stays watched."}
            return fn(ident, now=now, by_joshua=True)
        if prefix != "kalshi-paper":
            return {"ok": False, "reason": "That trade was not found."}
        r = self.farm.one("SELECT * FROM kalshi_paper WHERE id=? "
                          "AND state='open'", (ident,))
        if not r:
            return {"ok": False,
                    "reason": "That paper trade is not open."}
        book = self._record_orderbook(r["ticker"])
        left = float(r["contracts"] or 0)
        sold = proceeds = fees = 0.0
        for price, qty in sorted(book.get(r["side"]) or [],
                                 reverse=True):
            take = min(left - sold, float(qty))
            if take <= 0:
                continue
            fee = taker_fee(take, price)
            sold += take; proceeds += take * price - fee; fees += fee
            if sold >= left - 1e-9:
                break
        if not sold:
            return {"ok": False, "partial": False,
                    "reason": "Nobody was buying, so nothing could "
                              "be sold. It stays watched."}
        remaining = round(left - sold, 6)
        cost = (left * r["entry_price"] + (r["entry_fee"] or 0)) \
            * sold / left
        pnl = round((r["pnl"] or 0) + proceeds - cost, 6)
        avg = (proceeds + fees) / sold
        if remaining:
            self.farm.ex(
                "UPDATE kalshi_paper SET contracts=?,entry_fee=?,"
                "exit_ts=?,exit_price=?,exit_fee=?,pnl=? WHERE id=?",
                (remaining,
                 round((r["entry_fee"] or 0) * remaining / left, 6),
                 now, avg, round((r["exit_fee"] or 0) + fees, 6),
                 pnl, ident))
            text = ("Sold %g of %g fake tickets to real buyers. "
                    "%g are still in because nobody was buying "
                    "the rest; they stay watched."
                    % (sold, left, remaining))
        else:
            vault_pct = self.settings()["vault_pct"] or 0
            vault = round(pnl * vault_pct / 100.0, 6) if pnl > 0 else 0.0
            self.farm.ex(
                "UPDATE kalshi_paper SET state='settled',exit_ts=?,"
                "exit_price=?,exit_fee=?,pnl=?,vault=? WHERE id=?",
                (now, avg, round((r["exit_fee"] or 0) + fees, 6),
                 pnl, vault, ident))
            text = ("Killed by you: sold %g fake tickets to real "
                    "buyers for $%.2f after fees. Result $%.2f."
                    % (sold, proceeds, pnl))
            self.resolve_exit_approvals(key, text)
        self.audit("admin_kill", text,
                   {"trade": key, "sold": sold,
                    "remaining": remaining, "pnl": pnl}, ts=now)
        return {"ok": True, "partial": bool(remaining),
                "remaining": remaining, "pnl": pnl, "text": text,
                "reason": text}

    def _raise_if_stopped(self, work="That work"):
        if self.is_stopped():
            raise PublicDataError(
                STOP_TEXT + " %s stopped where it was; everything "
                "already saved stays saved." % work)

    def _settled_due(self, now):
        """Settled markets only when a saved window has closed and
        still has no result, and not more than every two minutes
        while settlement lags. History has its own button."""
        last = fnum(self.farm.get_setting(
            "trading_last_settled_check", "")) or 0
        if 0 <= now - last < SETTLED_RECHECK_SECONDS:
            return False
        # Recent only: the saved record had a day-old unresolved
        # window buying a settled call every two minutes forever.
        # Older holes are history's job, inside the same budget.
        return self.farm.one(
            "SELECT ticker FROM kalshi_windows WHERE close_ts<=? "
            "AND close_ts>? "
            "AND (result IS NULL OR result='') AND ticker NOT IN "
            "(SELECT ticker FROM scout_markets) LIMIT 1",
            (now, now - 21600)) is not None

    # -- record ----------------------------------------------------------
    def upsert_window(self, row, commit=True):
        if not row.get("ticker"):
            return False
        old = self.farm.one("SELECT * FROM kalshi_windows WHERE ticker=?",
                            (row["ticker"],))
        if old:
            merged = dict(old)
            for k, v in row.items():
                if v not in (None, ""):
                    merged[k] = v
            if old["source"] == "recorded":
                merged["source"] = "recorded"
            row = merged
        cols = ["ticker", "event_ticker", "open_ts", "close_ts", "target",
                "status", "result", "expiration_value", "settlement_ts",
                "volume", "source"]
        with self.farm.lock:
            self.farm.db.execute(
                "INSERT OR REPLACE INTO kalshi_windows(%s) VALUES(%s)"
                % (",".join(cols), ",".join("?" * len(cols))),
                [row.get(c) for c in cols])
            if commit:
                self.farm.db.commit()
        return True

    def windows(self, settled_only=False, limit=None, newest_first=True):
        q = "SELECT * FROM kalshi_windows"
        if settled_only:
            q += " WHERE result IN ('yes','no')"
        q += " ORDER BY close_ts " + ("DESC" if newest_first else "ASC")
        if limit:
            q += " LIMIT %d" % int(limit)
        return self.farm.q(q)

    def window(self, ticker):
        return self.farm.one("SELECT * FROM kalshi_windows WHERE ticker=?",
                             (ticker,))

    def snapshots(self, ticker=None, since=None, until=None, source=None):
        q, args = "SELECT * FROM kalshi_snapshots WHERE 1=1", []
        if ticker:
            q += " AND ticker=?"; args.append(ticker)
        if source:
            q += " AND source=?"; args.append(source)
        if since is not None:
            q += " AND ts>=?"; args.append(since)
        if until is not None:
            q += " AND ts<=?"; args.append(until)
        return self.farm.q(q + " ORDER BY ts", args)

    def latest_snapshot(self, source="live"):
        # Live by default, on purpose: a downloaded historical price
        # must never be shown or traded as if it were live.
        return self.farm.one(
            "SELECT * FROM kalshi_snapshots WHERE source=? "
            "ORDER BY ts DESC, id DESC LIMIT 1", (source,))

    def counts(self):
        one = lambda q: self.farm.one(q)["c"]
        return {
            "windows": one("SELECT COUNT(*) c FROM kalshi_windows"),
            "settled": one("SELECT COUNT(*) c FROM kalshi_windows "
                           "WHERE result IN ('yes','no')"),
            "snapshots": one("SELECT COUNT(*) c FROM kalshi_snapshots"),
            "recorded": one("SELECT COUNT(DISTINCT ticker) c "
                            "FROM kalshi_snapshots WHERE source='live'"),
            "live_snapshots": one("SELECT COUNT(*) c FROM kalshi_snapshots "
                                  "WHERE source='live'"),
            "historical_windows": one(
                "SELECT COUNT(DISTINCT ticker) c FROM kalshi_snapshots "
                "WHERE source='historical'"),
            "historical_snapshots": one(
                "SELECT COUNT(*) c FROM kalshi_snapshots "
                "WHERE source='historical'"),
            "paper": one("SELECT COUNT(*) c FROM kalshi_paper"),
            "orderbooks": one("SELECT COUNT(*) c FROM kalshi_orderbooks"),
            "scout_series": one("SELECT COUNT(*) c FROM scout_series"),
            "scout_markets": one("SELECT COUNT(*) c FROM scout_markets"),
            "scout_settled": one(
                "SELECT COUNT(*) c FROM scout_markets "
                "WHERE result IN ('yes','no')"),
            "scout_snapshots": one(
                "SELECT COUNT(*) c FROM scout_snapshots"),
        }

    def paper_trades(self):
        return self.farm.q("SELECT * FROM kalshi_paper WHERE book=? "
                           "ORDER BY entry_ts DESC, id DESC", (BOOK,))

    def paper_orders(self, state=None):
        q, args = "SELECT * FROM kalshi_paper_orders WHERE book=?", [BOOK]
        if state:
            q += " AND state=?"; args.append(state)
        return self.farm.q(q + " ORDER BY decision_ts, id", args)

    def orderbooks(self, ticker=None):
        rows = self.farm.q(
            "SELECT * FROM kalshi_orderbooks"
            + (" WHERE ticker=?" if ticker else "")
            + " ORDER BY receipt_ts, id", [ticker] if ticker else [])
        for r in rows:
            r["yes"] = json.loads(r["yes_bids_json"] or "[]")
            r["no"] = json.loads(r["no_bids_json"] or "[]")
        return rows

    def audit(self, kind, reason, payload=None, ts=None, book=BOOK):
        ts = time.time() if ts is None else ts
        prev = self.farm.one("SELECT hash FROM trading_audit "
                             "ORDER BY id DESC LIMIT 1")
        prev_hash = prev["hash"] if prev else ""
        body = json.dumps(payload or {}, sort_keys=True, default=str)
        digest = hashlib.sha256(
            ("%s|%s|%s|%s|%s|%s" % (prev_hash, ts, book, kind, reason, body)).encode()
        ).hexdigest()
        return self.farm.ex(
            "INSERT INTO trading_audit(ts,book,kind,reason,payload,"
            "prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
            (ts, book, kind, reason, body, prev_hash, digest))

    def audit_rows(self, limit=200):
        return self.farm.q("SELECT * FROM trading_audit ORDER BY id DESC "
                           "LIMIT %d" % int(limit))

    # -- your numbers --------------------------------------------------
    def settings(self):
        out = {}
        for key in SETTING_FIELDS:
            out[key] = fnum(self.farm.get_setting("trading_" + key, ""))
        return out

    def save_settings(self, values):
        saved = {}
        for key, value in values.items():
            if key not in SETTING_FIELDS:
                continue
            text = str(value).strip()
            if text == "":
                self.farm.set_setting("trading_" + key, "")
                continue
            number = float(text)  # plain ValueError is caught by the GUI
            if key in ("paper_money", "contracts", "daily_loss") and number <= 0:
                raise ValueError(SETTING_FIELDS[key] + " must be above zero.")
            if key == "vault_pct" and not (0 <= number <= 100):
                raise ValueError("Vault percent must be from 0 to 100.")
            if key == "min_edge_pct" and number < 0:
                raise ValueError("Smallest edge cannot be below zero.")
            if key == "entry_minutes_left" and (
                    number != int(number) or not 1 <= number <= 14):
                raise ValueError(
                    "Entry timing must be a whole number of minutes "
                    "left, from 1 to 14, because the saved prices are "
                    "one a minute. Example: 7 decides with 7 minutes "
                    "left in the window.")
            self.farm.set_setting("trading_" + key, text)
            saved[key] = number
        if saved:
            self.audit("settings", "you typed paper numbers: "
                       + ", ".join("%s=%s" % kv for kv in sorted(saved.items())),
                       saved)
        return self.settings()

    def missing(self, auto=False):
        s = self.settings()
        needed = ["paper_money", "contracts", "vault_pct"]  # daily loss optional
        if auto:
            needed += ["min_edge_pct", "entry_minutes_left"]
        return [SETTING_FIELDS[k] for k in needed if s[k] is None]

    def balance(self):
        s = self.settings()
        trades = self.paper_trades()
        settled = [t for t in trades if t["state"] != "open"]
        open_rows = [t for t in trades if t["state"] == "open"]
        pnl = sum(t["pnl"] or 0 for t in settled)
        vault = sum(t["vault"] or 0 for t in settled)
        committed = sum(t["contracts"] * t["entry_price"] + (t["entry_fee"] or 0)
                        for t in open_rows)
        starting = s["paper_money"]
        return {"starting": starting, "pnl": round(pnl, 6),
                "vault": round(vault, 6), "committed": round(committed, 6),
                "available": None if starting is None else
                round(starting + pnl - vault - committed, 6),
                "fees": round(sum((t["entry_fee"] or 0) + (t["exit_fee"] or 0)
                                  for t in trades), 6)}

    # -- real book, fake order ---------------------------------------------
    def _record_orderbook(self, ticker):
        data = self.client.orderbook(ticker)
        receipt = self._wall()  # when it arrived, not when the poll began
        book = parse_orderbook(data)
        book_id = self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,?,?,?)",
            (ticker, receipt, ORDERBOOK_DEPTH,
             json.dumps(book["yes"], separators=(",", ":")),
             json.dumps(book["no"], separators=(",", ":"))))
        return {"id": book_id, "ticker": ticker, "receipt_ts": receipt,
                "depth": ORDERBOOK_DEPTH, **book}

    def _finish_order(self, order, state, reason, ts, book=None,
                      fill=None, trade_id=None):
        fill = fill or {"filled": 0.0, "levels": [], "avg_price": None,
                        "worst_price": None, "fee": 0.0}
        self.farm.ex(
            "UPDATE kalshi_paper_orders SET state=?,execution_ts=?,"
            "orderbook_id=?,filled=?,avg_price=?,worst_price=?,fee=?,"
            "levels_json=?,outcome_reason=?,trade_id=? WHERE id=?",
            (state, ts, book["id"] if book else None, fill["filled"],
             fill["avg_price"], fill["worst_price"], fill["fee"],
             json.dumps(fill["levels"]), reason, trade_id, order["id"]))
        self.audit("paper_fill" if fill["filled"] else "paper_no_fill",
                   reason, {"order": order["id"], "trade": trade_id,
                            "filled": fill["filled"],
                            "levels": fill["levels"]}, ts=ts)
        self._transcript(reason)
        return {"ok": bool(fill["filled"]), "reason": reason,
                "order_id": order["id"], "trade_id": trade_id,
                "filled": fill["filled"], "state": state}

    def _execute_order(self, order, book, now):
        window = self.window(order["ticker"]) or {}
        ts = book["receipt_ts"] if book else now
        if self.is_stopped():
            return self._finish_order(
                order, "no_fill", "Paper order not filled: new paper "
                "trades are stopped by you. Emergency Stop cancels "
                "unfilled entries; trades already in stay watched.",
                ts, book)
        if entries_held(self.farm):
            return self._finish_order(
                order, "no_fill", "Paper order not filled. "
                + hold_reason(self.farm), ts, book)
        qualified, proof_why, _p = paper_capital_verdict(
            self.farm, kalshi_variant_id("BTC", "15m"), "kalshi", "15m")
        if not qualified:
            return self._finish_order(
                order, "no_fill", "Paper order not filled: "
                + proof_why, ts, book)
        if not window.get("close_ts") or window["close_ts"] <= ts:
            return self._finish_order(
                order, "no_fill", "Paper order not filled: the window "
                "was closed at the next check. Remainder cancelled.", ts, book)
        if book is None:
            return self._finish_order(
                order, "no_fill", "Paper order not filled: no order "
                "book arrived at the next check. Remainder cancelled.", ts)
        if now - book["receipt_ts"] > BOOK_STALE_SECONDS:
            return self._finish_order(
                order, "no_fill", "Paper order not filled: the order "
                "book was stale. Remainder cancelled.", ts, book)
        s = self.settings()
        day = local_datetime(ts).date()
        today = sum(t["pnl"] or 0 for t in self.paper_trades()
                    if t["state"] != "open" and t["exit_ts"]
                    and local_datetime(t["exit_ts"]).date() == day)
        if s["daily_loss"] is not None and today <= -s["daily_loss"]:
            return self._finish_order(
                order, "no_fill", "Paper order not filled: the daily "
                "paper loss limit was hit. Remainder cancelled.", ts, book)
        requested = float(order["requested"])
        if order["min_edge"] is not None and order["model_prob"] is not None:
            # The rule's own bar, judged at each real level. No chasing
            # past a price that no longer clears it after fees.
            passes = lambda p: (order["model_prob"] - p
                                - taker_fee(requested, p) / requested
                                >= order["min_edge"] - 1e-12)
        else:
            # Your button: the asking price you saw is the limit.
            passes = lambda p: p <= order["decision_ask"] + 1e-12
        asks = book_asks(book, order["side"])
        fill = walk_book(asks, requested, passes,
                         self.balance()["available"])
        if not fill["filled"]:
            why = ("the book had no %s contracts" % order["side"].title()
                   if not asks else
                   "no contracts were left at a price that still passed")
            return self._finish_order(
                order, "no_fill", "Paper order not filled: %s at the "
                "next check. Remainder cancelled." % why, ts, book, fill)
        trade_id = self.farm.ex(
            "INSERT INTO kalshi_paper(book,ticker,side,contracts,entry_ts,"
            "entry_price,entry_fee,model_prob,edge,reason,state) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,'open')",
            (BOOK, order["ticker"], order["side"], fill["filled"], ts,
             fill["avg_price"], fill["fee"], order["model_prob"],
             order["edge"], order["reason"]))
        partial = fill["filled"] < requested - 1e-9
        text = ("Paper %s %s: %g of %g contracts at %.2f cents average "
                "(worst %.2f), fee $%.4f, from the real order book at "
                "the next check.%s Local row only; no real order exists."
                % (order["side"].title(),
                   "partly filled" if partial else "filled",
                   fill["filled"], requested, fill["avg_price"] * 100,
                   fill["worst_price"] * 100, fill["fee"],
                   " The rest was not there at a price that still "
                   "passed, so it was cancelled." if partial else ""))
        return self._finish_order(
            order, "partial" if partial else "filled", text, ts, book,
            fill, trade_id)

    def _execute_pending(self, book, now, ticker=None):
        out = []
        for order in self.paper_orders(state="pending"):
            if book and order["ticker"] == book["ticker"]:
                if order["decision_ts"] < book["receipt_ts"]:
                    out.append(self._execute_order(order, book, now))
            elif ticker and order["ticker"] == ticker:
                out.append(self._execute_order(order, None, now))
            else:
                w = self.window(order["ticker"]) or {}
                if w.get("close_ts") and w["close_ts"] <= now:
                    out.append(self._execute_order(order, None, now))
        return out

    # -- one recording minute: budget, checked books, rotation ----------
    def _cycle(self, started=None):
        """What this minute has already spent and already checked.

        One dict rides main -> priority -> fast -> longer, so no
        market's book is fetched twice in a cycle, a 429 anywhere
        stops every later Kalshi call in it, and every lane reads
        the same clock. A lane called on its own gets a fresh one.
        """
        return {"started": self._monotonic() if started is None
                else started,
                "checked": set(), "paused": False, "priority_ran": False}

    def _elapsed(self, cycle):
        return self._monotonic() - cycle["started"]

    def _time_for(self, cycle, seconds):
        """May a Kalshi call of about this many seconds still start?
        Projected finish inside the deadline, or it waits for the
        next minute whole instead of being cut off half done."""
        return (not cycle["paused"]
                and self._elapsed(cycle) + seconds
                <= KALSHI_DEADLINE_SECONDS)

    def _broad_may_start(self, cycle, now, last, interval, normal,
                         overdue_budget, force=False):
        """A broad lane yields a crowded minute, but not forever:
        long past due it may start later, with the deadline still
        bounding its books, so priority work cannot starve it."""
        if force or cycle is None:
            return True
        if last and now - last >= interval + BROAD_OVERDUE_SECONDS:
            return not cycle["paused"]  # overdue lane always gets its page
        return not cycle["paused"] and self._elapsed(cycle) < normal

    def _exclude(self, cycle):
        """Books this cycle already fetched, plus -- once priority
        has run -- every busy market, which priority owns."""
        if not cycle:
            return set()
        out = set(cycle["checked"])
        if cycle["priority_ran"]:
            out |= set(self._busy_kalshi())
        return out

    def _checked_map(self, setting):
        try:
            out = json.loads(self.farm.get_setting(setting, "") or "{}")
        except Exception:
            out = {}
        return {k: float(v) for k, v in out.items()
                if isinstance(v, (int, float))} \
            if isinstance(out, dict) else {}

    def _save_checked_map(self, setting, stamps, now):
        # A day of rotation memory is plenty; dead tickers go.
        self.farm.set_setting(setting, json.dumps(
            {k: v for k, v in stamps.items() if now - v <= 86400}))

    def _spot_snapshot(self, now, fallback=None):
        """Fresh Bitcoin feeds right before priority or scout books.

        The main poll's spot can be half a minute old by the third
        scout book, and spot and book over 30 seconds apart are
        rightly refused as not one moment. Three public feed calls
        (never Kalshi, never its pause) buy a spot seconds from
        the books it will be judged with. Fewer than two feeds
        back means the caller's snapshot stands, never a guess.
        """
        at = max(now, self._wall())
        readings = fetch_feeds(self.feed_getter, now=at)
        prices = [r.price for r in readings if r.ok]
        if len(prices) < 2:
            return fallback
        by = {r.name: r for r in readings}
        return {"ts": at, "standin": statistics.median(prices),
                "coinbase": by["Coinbase"].price,
                "kraken": by["Kraken"].price,
                "bitstamp": by["Bitstamp"].price,
                "feeds_json": json.dumps([{
                    "name": r.name, "price": r.price,
                    "source_ts": r.source_ts,
                    "fetched_ts": r.fetched_ts, "error": r.error}
                    for r in readings])}

    def _spot_if_old(self, now, snap, seconds=15):
        """A long book queue refreshes spot rather than judging
        its tail against a Bitcoin price half a minute old."""
        if snap and self._wall() - (snap.get("ts") or now) <= seconds:
            return snap
        return self._spot_snapshot(now, snap)

    def _busy_kalshi(self):
        """Every pending/open Kalshi market, by ticker.

        Dynamic picks and the legacy paper orders and trades,
        merged: a market with anything pending is pending. Close
        time rides along where the record knows it, so an urgent
        close can go first without a request to learn it.
        """
        busy = {}

        def add(ticker, state, kind):
            if not ticker:
                return
            row = busy.setdefault(ticker, {
                "ticker": ticker, "state": state, "kinds": set()})
            if state == "pending":
                row["state"] = "pending"
            row["kinds"].add(kind)

        if self._table_exists("dynamic_picks"):
            for r in self.farm.q(
                    "SELECT symbol,state FROM dynamic_picks "
                    "WHERE lane='kalshi' "
                    "AND state IN ('pending','open')"):
                add(r["symbol"], r["state"], "pick")
        for r in self.farm.q("SELECT ticker FROM kalshi_paper_orders "
                             "WHERE state='pending'"):
            add(r["ticker"], "pending", "legacy order")
        for r in self.farm.q("SELECT ticker FROM kalshi_paper "
                             "WHERE state='open'"):
            add(r["ticker"], "open", "legacy trade")
        for ticker, row in busy.items():
            w = self.window(ticker) or {}
            scout = self.farm.one(
                "SELECT close_ts,series FROM scout_markets "
                "WHERE ticker=?", (ticker,)) or {}
            row["close_ts"] = w.get("close_ts") or scout.get("close_ts")
            row["series"] = scout.get("series") \
                or self._kalshi_series(ticker)
            row["kinds"] = sorted(row["kinds"])
        return busy

    # -- lane heartbeat: fresh, stale, or plainly missing ----------------
    def heartbeat(self, lane, status="ok", detail="", counts=None,
                  now=None, ok=None, **extra):
        now = time.time() if now is None else now
        if isinstance(status, dict):
            counts, status = status, "ok"
        if ok is None:
            ok = str(status).lower() in ("ok", "running", "fresh", "success")
        old = self.farm.one("SELECT * FROM lane_heartbeat WHERE lane=?",
                            (lane,))
        if counts is None:
            counts = extra or (json.loads(old["counts_json"] or "{}")
                               if old else {})
        if old and isinstance(counts, dict):
            # Cumulative counts survive whoever writes the row: a
            # recording poll used to wipe the watcher's cycle count.
            try:
                before = json.loads(old["counts_json"] or "{}")
            except Exception:
                before = {}
            for key in ("cycles", "polls", "gaps", "last_gap_seconds",
                        "cycle_seconds"):
                if key not in counts and key in before:
                    counts[key] = before[key]
        if isinstance(counts, dict):
            counts = dict(counts)
            counts.setdefault("actor", extra.get("actor") or "app")
            counts["attempted_ts"] = now
            counts["completed_ts"] = now if ok else counts.get("completed_ts")
            counts["failed_ts"] = None if ok else now
            counts["error"] = "" if ok else str(detail or status)
        last_ok = now if ok else (old["last_ok"] if old else None)
        self.farm.ex(
            "INSERT OR REPLACE INTO lane_heartbeat(lane,last_check,last_ok,"
            "status,detail,counts_json) VALUES(?,?,?,?,?,?)",
            (lane, now, last_ok, str(status), str(detail or ""),
             json.dumps(counts or {}, default=str)))
        if not ok and str(status).lower() not in ("stopped", "off"):
            # The ledger the audit found at 0 rows fills from the
            # lanes' own heartbeats: expected this check, got the
            # last good one (or nothing), reason named plainly.
            text = ("%s %s" % (status, detail or "")).lower()
            reason = ("429" if "429" in text or "paused" in text
                      else "budget" if "budget" in text
                      else "stale" if "stale" in text
                      else "time" if "deadline" in text or "minute" in text
                      and "gap" in str(status).lower() else "error")
            try:
                self.record_data_gap(
                    lane, reason, now=now, expected_ts=now,
                    got_ts=(old or {}).get("last_ok"),
                    expected="lane check", got=str(status),
                    detail=str(detail or ""))
            except Exception:
                pass   # a heartbeat must never lose the poll
        return {"lane": lane, "last_check": now, "last_ok": last_ok,
                "status": str(status), "detail": str(detail or ""),
                "counts": counts or {}}

    def lane_status(self, now=None):
        now = time.time() if now is None else now
        rows = {r["lane"]: r for r in self.farm.q(
            "SELECT * FROM lane_heartbeat")}
        out = []
        for lane in list(LANE_STALE_SECONDS) + sorted(
                set(rows) - set(LANE_STALE_SECONDS)):
            r = rows.get(lane) or {"lane": lane, "last_check": None,
                                   "last_ok": None,
                                   "status": "never checked",
                                   "detail": "No check saved yet.",
                                   "counts_json": "{}"}
            age = None if r["last_ok"] is None else max(0.0, now - r["last_ok"])
            out.append(dict(
                r, counts=json.loads(r.get("counts_json") or "{}"),
                age_seconds=age,
                stale=age is None or age > LANE_STALE_SECONDS.get(lane, 900)))
        return out

    # -- longer Kalshi BTC scout, paced and paper only ---------------------
    def _scout_lengths(self, now):
        rows = self.farm.q(
            "SELECT open_ts,close_ts FROM scout_markets WHERE close_ts>? "
            "AND open_ts IS NOT NULL", (now,))
        durations = [r["close_ts"] - r["open_ts"] for r in rows
                     if r["close_ts"] > r["open_ts"]]
        catalog = {r["ticker"] for r in self.farm.q(
            "SELECT ticker FROM scout_series")}
        fast_series = []
        for ticker in catalog:
            m = re.search(r"BTC(\d+)M$", ticker or "")
            if m and int(m.group(1)) < 15:
                fast_series.append(ticker)
        if SERIES in catalog:
            durations.append(900)
        return {
            "fast": sum(d < 840 for d in durations),
            "15m": sum(840 <= d <= 960 for d in durations),
            "longer": sum(d > 960 for d in durations),
            "labels": sorted({timeframe_label(d) for d in durations},
                             key=lambda x: (x.endswith("days"),
                                            x.endswith("hours"), x)),
            "fast_series": sorted(fast_series),
            "faster_btc": bool(fast_series
                               or any(d < 840 for d in durations))}

    def _store_scout_markets(self, markets, series, now, spot=None,
                             source="open"):
        """A whole scout page in one database commit.

        A page is up to a thousand markets, and committing the
        market and its snapshot one row at a time was measured at
        about 0.4 seconds a market on the live computer's disk --
        that alone could eat the recording minute several times
        over before any heartbeat. Same rows, one commit; rows
        already stored stay stored if a later row stops the page.
        """
        rows = []
        try:
            for m in markets:
                r = self._store_scout_market(m, series, now, spot,
                                             source=source, commit=False)
                if r:
                    rows.append(r)
        finally:
            with self.farm.lock:
                self.farm.db.commit()
        # The markets reply arrived just before this; its shown
        # quotes carry that time, never the poll's start, so a
        # lagging quote is recorded as what it is.
        for r in rows:
            r["quote_ts"] = max(now, self._wall())
        return rows

    def _store_scout_market(self, m, series, now, spot=None, source="open",
                            commit=True):
        if not m.get("ticker"):
            return None
        q = scout_quote(m)
        row = {
            "ticker": m["ticker"], "series": series, "asset": "BTC",
            "event_ticker": m.get("event_ticker"),
            "open_ts": parse_iso(m.get("open_time")),
            "close_ts": parse_iso(m.get("close_time")),
            "target": fnum(m.get("floor_strike")),
            "strike_type": m.get("strike_type") or "",
            "cap_strike": fnum(m.get("cap_strike")),
            "rules_primary": m.get("rules_primary") or "",
            "rules_secondary": m.get("rules_secondary") or "",
            "status": m.get("status") or "", "result": m.get("result") or "",
            "expiration_value": fnum(m.get("expiration_value")),
            "settlement_ts": parse_iso(m.get("settlement_ts")),
            "volume": q["volume"], "last_seen": now,
            "raw_json": _limited_json(m)}
        old = self.farm.one("SELECT * FROM scout_markets WHERE ticker=?",
                            (row["ticker"],))
        if old:  # a thin refresh never erases strike, rules or result
            row = {k: (v if v not in (None, "") else old.get(k))
                   for k, v in row.items()}
            row["last_seen"] = now
        cols = list(row)
        with self.farm.lock:
            self.farm.db.execute(
                "INSERT OR REPLACE INTO scout_markets(%s) VALUES(%s)"
                % (",".join(cols), ",".join("?" * len(cols))),
                [row[c] for c in cols])
            if source == "open":
                self.farm.db.execute(
                    "INSERT INTO scout_snapshots(ts,ticker,yes_bid,"
                    "yes_ask,no_bid,no_ask,yes_bid_size,yes_ask_size,"
                    "no_bid_size,no_ask_size,last_price,volume,spread,"
                    "spot,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (now, row["ticker"], q["yes_bid"], q["yes_ask"],
                     q["no_bid"], q["no_ask"], q["yes_bid_size"],
                     q["yes_ask_size"], q["no_bid_size"],
                     q["no_ask_size"], q["last_price"], q["volume"],
                     q["spread"], spot, source))
            if commit:
                self.farm.db.commit()
        return dict(row, quote=q)

    @staticmethod
    def _directional(r):
        kind = (r.get("strike_type") or "").lower()
        return (r.get("target") is not None and r.get("cap_strike") is None
                and (not kind or kind.startswith("greater")))

    def _waiting_scout_row(self, rows):
        try:
            picks = self.farm.q(
                "SELECT symbol,state FROM dynamic_picks "
                "WHERE state IN ('pending','open') ORDER BY "
                "CASE state WHEN 'pending' THEN 0 ELSE 1 END, id")
        except Exception:
            picks = []
        by = {r["ticker"]: r for r in rows}
        for p in picks:  # money already waiting/working comes first
            if p["symbol"] in by:
                return by[p["symbol"]]
        return None

    def _scout_candidates(self, rows, now, spot, exclude=(),
                          limit=SCOUT_BOOKS_PER_CYCLE):
        """Several longer candidates, bounded and rotating.

        No Kalshi candidate cooldown existed before v1.8 (the coin
        lane has one): the scout fetched one book, the same best
        ticker could be refused every five minutes, and every
        other length waited behind it. Now a due scout may check
        up to `limit` real books: clean directional markets ranked
        by soonest close, target closeness, quoted spread and
        volume, the best strike of each expiry first so several
        lengths are really looked at, then the rest by rank. A
        ticker book-checked inside the cooldown rests -- prices
        five minutes later are a new scout's other markets first,
        and it is eligible again ten minutes on, never spammed
        and never banned. Priority-checked and busy markets are
        excluded by the caller; a waiting pick only leads here
        when this lane was called on its own, with no priority
        recheck before it.
        """
        exclude = set(exclude or ())
        rows = [r for r in rows if self._directional(r)
                and (r.get("close_ts") or 0) > now
                and r["ticker"] not in exclude]
        waiting = self._waiting_scout_row(rows)
        picked = [waiting] if waiting else []
        if not spot or len(picked) >= limit:
            return picked[:limit]
        stamps = self._checked_map("trading_longer_checked")
        good = []
        for r in rows:
            q = r["quote"]
            if (r in picked
                    or now - stamps.get(r["ticker"], 0.0)
                    < SCOUT_CANDIDATE_COOLDOWN
                    or r["close_ts"] <= now + 600
                    or abs(r["target"] - spot) > spot * 0.15
                    or q["spread"] is None or not 0 <= q["spread"] <= 0.20
                    or not q["yes_ask"] or not 0 < q["yes_ask"] < 1
                    or not q["no_ask"] or not 0 < q["no_ask"] < 1):
                continue
            good.append(r)
        good.sort(key=lambda r: (
            r["close_ts"], abs(r["target"] - spot), r["quote"]["spread"],
            -(r.get("volume") or 0), r["ticker"]))
        seen_closes = {r["close_ts"] for r in picked}
        for r in good:            # best strike of each expiry first
            if len(picked) >= limit:
                break
            if r["close_ts"] not in seen_closes:
                picked.append(r); seen_closes.add(r["close_ts"])
        for r in good:            # then the rest, by rank
            if len(picked) >= limit:
                break
            if r not in picked:
                picked.append(r)
        return picked

    def _scout_candidate(self, rows, now, spot):
        rows = self._scout_candidates(rows, now, spot, limit=1)
        return rows[0] if rows else None

    def _fast_candidate(self, rows, now, spot, exclude=()):
        # A 5-minute market can never pass the longer scout's
        # "more than 10 minutes left" rule, so fast has its own:
        # a waiting or working pick first, then the current
        # up/down market. Directional stays honest -- a floor
        # target, no cap, strike_type greater* (greater_or_equal
        # included) or unstated. Wide or missing quotes do not
        # hide it here; its real book and the pick chain judge it.
        rows = [r for r in rows if self._directional(r)
                and (r.get("close_ts") or 0) > now
                and r["ticker"] not in set(exclude or ())]
        waiting = self._waiting_scout_row(rows)
        if waiting:
            return waiting
        current = [r for r in rows if r.get("open_ts") is None
                   or r["open_ts"] <= now]
        return min(current or rows, key=lambda r: (
            r["close_ts"],
            abs(r["target"] - spot) if spot else 0.0,
            r["quote"]["spread"] if r["quote"]["spread"] is not None
            else 9.0, -(r.get("volume") or 0)), default=None)

    def _monitor_kalshi_picks(self, snap, window, book, now,
                              timeframe=None):
        """Open picks only: their own plans and grading, never a
        pending fill and never a new candidate. The pick chain's
        exit itself must ask exit_decision() before selling, so
        Ask me first can never be closed by this monitoring."""
        out = {"monitored": [], "graded": 0, "skipped": 0,
               "candidate": None, "picks": []}
        monitor = getattr(self.picks, "monitor_one", None)
        if monitor and snap and window:
            # Each open pick's OWN team watches it (architecture
            # .PickTeam): one team per pick, one recorded check
            # per pick, run for that pick alone.
            from .architecture import PickTeam
            monitored = []
            for r in self.farm.q(
                    "SELECT * FROM dynamic_picks WHERE lane IN "
                    "('kalshi','shadow-kalshi') AND state='open' "
                    "AND symbol=?", (window["ticker"],)):
                try:
                    res = PickTeam(self.farm, r).watch_kalshi(
                        self.picks, snap, window, book, now,
                        timeframe=timeframe)
                    monitored.append((r["id"],
                                      res["decision"].upper()))
                except Exception:
                    monitored.append((r["id"], "PAUSE"))
            out["monitored"] = monitored
        for name, key in (("grade", "graded"),
                          ("grade_skipped", "skipped")):
            fn = getattr(self.picks, name, None)
            if fn:
                out[key] = fn(now)
        return out

    def _process_scout_candidate(self, candidate, series, label, now,
                                 snap, spot, out, monitor_only=False,
                                 new_candidate=True):
        """One real book for one scouted market, then the same pick
        chain as the 15-minute market. Shared by priority, fast and
        longer, so no lane judges by different rules. Monitor-only
        is Emergency Stop: the open trade's price, book and plan,
        with no pending fill and no new candidate. new_candidate
        False is the minute priority recheck: pending fills, open
        plans and grading, never a fresh pick. Timing is judged at
        the minute priority pace a pending or open market really
        gets, not its broad lane's cadence."""
        self.upsert_window({
            "ticker": candidate["ticker"],
            "event_ticker": candidate["event_ticker"],
            "open_ts": candidate["open_ts"],
            "close_ts": candidate["close_ts"],
            "target": candidate["target"],
            "status": candidate["status"],
            "result": candidate["result"],
            "expiration_value": candidate["expiration_value"],
            "settlement_ts": candidate["settlement_ts"],
            "volume": candidate["volume"], "source": "scout"})
        book = self._record_orderbook(candidate["ticker"])
        out["candidate"] = out["book_ticker"] = candidate["ticker"]
        q = candidate["quote"]
        # ts is the spot fetch, quote_ts the markets reply, and the
        # book carries its own receipt: three honest times.
        spot_ts = (snap or {}).get("ts") or now
        scout_snap = {
            "ticker": candidate["ticker"], "ts": spot_ts,
            "quote_ts": candidate.get("quote_ts") or now,
            "standin": spot,
            "coinbase": (snap or {}).get("coinbase"),
            "kraken": (snap or {}).get("kraken"),
            "bitstamp": (snap or {}).get("bitstamp"),
            "feeds_json": (snap or {}).get("feeds_json") or "[]",
            "yes_bid": q["yes_bid"], "yes_ask": q["yes_ask"],
            "no_bid": q["no_bid"], "no_ask": q["no_ask"],
            "last_price": q["last_price"],
            "seconds_left": candidate["close_ts"] - spot_ts,
            "source": "scout", "series": series, "timeframe": label,
            "spread": q["spread"], "volume": q["volume"]}
        window = dict(self.window(candidate["ticker"]) or {},
                      series=series, timeframe=label,
                      strike_type=candidate["strike_type"],
                      cap_strike=candidate["cap_strike"],
                      rules_primary=candidate["rules_primary"],
                      rules_secondary=candidate["rules_secondary"])
        out["snapshot"], out["window"], out["orderbook"] = (
            scout_snap, window, book)
        if monitor_only:
            out["picks"] = self._monitor_kalshi_picks(
                scout_snap, window, book, now, timeframe=label)
            out.setdefault("monitored", []).append(candidate["ticker"])
            return out
        process = getattr(self.picks, "process_kalshi", None)
        if process and (not new_candidate or self.picks.enabled()
                        or candidate["ticker"] in self._busy_kalshi()):
            out["picks"] = process(
                scout_snap, window, book, now, asset="BTC",
                timeframe=label, series=series,
                poll_cadence=PRIORITY_CADENCE,
                new_candidate=new_candidate)
        return out

    def _market_candidate(self, m, series, now):
        """A markets-reply row in scout shape, stored nowhere.

        The main 15-minute series must never land in scout_markets:
        the volatility record and the settled check both treat a
        scout ticker as another market's copy, and a priority
        recheck of a rolled 15-minute window would quietly blind
        both. Its window is upserted by the caller as usual.
        """
        row = market_row(m, "recorded")
        row.update(series=series, asset="BTC",
                   strike_type=m.get("strike_type") or "",
                   cap_strike=fnum(m.get("cap_strike")),
                   rules_primary=m.get("rules_primary") or "",
                   rules_secondary=m.get("rules_secondary") or "",
                   quote=scout_quote(m),
                   quote_ts=max(now, self._wall()))
        row["volume"] = row["quote"]["volume"]
        return row

    def _store_quote_rows(self, markets, series, now, spot,
                          source="open"):
        if series == SERIES:
            return [self._market_candidate(m, series, now)
                    for m in markets if m.get("ticker")]
        return self._store_scout_markets(markets, series, now, spot,
                                         source=source)

    def _priority_kalshi(self, now, snap, cycle, stopped=False):
        with self._kalshi_lane("priority"):
            return self.__priority_kalshi(now, snap, cycle, stopped)

    def __priority_kalshi(self, now, snap, cycle, stopped=False):
        """Every pending/open Kalshi market, this minute, first.

        The main 15-minute ticker the cycle already checked is
        excluded, and no book is fetched twice in a cycle. Pending
        before open, an urgent close before rotation, then last
        checked -- so a crowded minute's tail is the next minute's
        head, never starved. One by-name quote call a series, one
        real book a market, fresh spot right before the books, all
        through the serialized getter: a 429 stops this and every
        later Kalshi call in the cycle, and the saved pause and
        auto-resume are exactly the getter's own. Fill, monitor
        and grade only -- no new candidate is judged here, legacy
        pending orders meet their book too, and a market missing
        from the open reply gets one settled check by name a
        series so it can be graded, never invented. Emergency
        Stop runs the same design open-only, at minute pace, not
        lane pace; its pending entries were already cancelled.

        Many markets, said plainly: at most PRIORITY_MAX_BOOKS
        books and nothing started whose projected finish passes
        the minute's deadline. The rest are named deferred in the
        result and rotate first next minute.
        """
        out = {"ok": True, "skipped": "", "checked": [], "deferred": [],
               "missing": [], "settled": 0, "books": 0, "quotes": 0,
               "results": {}, "detail": "", "error": "",
               "stopped": bool(stopped)}
        cycle["priority_ran"] = True
        rows = [r for r in self._busy_kalshi().values()
                if r["ticker"] not in cycle["checked"]
                and not (stopped and r["state"] != "open")]
        if not rows:
            out["detail"] = ("No pending or open Kalshi market needed "
                             "a priority check this minute.")
            return out
        pause = self.rate_limit_state(now)
        if pause["paused"] or cycle["paused"]:
            cycle["paused"] = True
            out["ok"] = False
            out["skipped"] = out["detail"] = pause["text"] or (
                "Kalshi asked us to slow down (429) this minute, so "
                "no more Kalshi requests were made.")
            out["deferred"] = [r["ticker"] for r in rows]
            return out
        if not hasattr(self.client, "markets_series"):
            out["ok"] = False
            out["skipped"] = out["detail"] = (
                "This client cannot check pending markets by name.")
            out["deferred"] = [r["ticker"] for r in rows]
            return out
        stamps = self._checked_map("trading_priority_checked")

        def order(r):
            close = r.get("close_ts") or float("inf")
            urgent = close <= now + 900
            # Last-checked before close inside each urgency band:
            # first sight ties break by close, and a deferred
            # urgent market leads its band next minute instead of
            # being pushed behind earlier closes again.
            return (0 if r["state"] == "pending" else 1,
                    0 if urgent else 1,
                    stamps.get(r["ticker"], 0.0), close, r["ticker"])
        rows.sort(key=order)
        if self._time_for(cycle, KALSHI_CALL_SECONDS
                          + KALSHI_BOOK_SECONDS):
            snap = self._spot_snapshot(now, snap)
        spot = (snap or {}).get("standin")
        quotes, missing = {}, {}
        errors = []
        for r in rows:
            ticker, series = r["ticker"], r["series"]
            if cycle["paused"]:
                out["deferred"].append(ticker); continue
            if series not in quotes:
                if not self._time_for(cycle, KALSHI_CALL_SECONDS
                                      + KALSHI_BOOK_SECONDS):
                    out["deferred"].append(ticker); continue
                names = [x["ticker"] for x in rows
                         if x["series"] == series]
                try:
                    data = self.client.markets_series(
                        series, "open", limit=max(10, len(names)),
                        tickers=names)
                    out["quotes"] += 1
                    quotes[series] = {x["ticker"]: x for x in
                                      self._store_quote_rows(
                                          [m for m in
                                           data.get("markets") or []
                                           if m.get("ticker") in names],
                                          series, now, spot)}
                except Exception as e:
                    if getattr(e, "rate_limited", False):
                        cycle["paused"] = True
                    else:
                        quotes[series] = None
                    errors.append("%s quote: %s: %s"
                                  % (series, type(e).__name__, e))
                    out["deferred"].append(ticker); continue
            if quotes.get(series) is None:
                out["deferred"].append(ticker); continue
            candidate = quotes[series].get(ticker)
            if not candidate or (candidate.get("close_ts") or 0) <= now:
                # Closed or gone from the open reply: one settled
                # check by name below, no book for a dead market.
                missing.setdefault(series, []).append(ticker)
                cycle["checked"].add(ticker)
                stamps[ticker] = now
                continue
            if not spot or out["books"] >= PRIORITY_MAX_BOOKS \
                    or not self._time_for(cycle, KALSHI_BOOK_SECONDS):
                out["deferred"].append(ticker); continue
            label = ("5m" if series == FAST_SERIES else
                     "15m" if series == SERIES else
                     timeframe_label((candidate["close_ts"] or 0)
                                     - (candidate["open_ts"] or 0)))
            snap = self._spot_if_old(now, snap)
            spot = (snap or {}).get("standin") or spot
            per = {}
            try:
                self._process_scout_candidate(
                    candidate, series, label, now, snap, spot, per,
                    monitor_only=stopped, new_candidate=False)
            except Exception as e:
                if getattr(e, "rate_limited", False):
                    cycle["paused"] = True
                errors.append("%s book: %s: %s"
                              % (ticker, type(e).__name__, e))
                cycle["checked"].add(ticker)
                out["deferred"].append(ticker); continue
            out["books"] += 1
            cycle["checked"].add(ticker)
            stamps[ticker] = now
            out["checked"].append(ticker)
            out["results"][ticker] = per.get("picks")
            if not stopped and per.get("orderbook"):
                # A legacy pending order meets the same real book.
                self._execute_pending(
                    per["orderbook"],
                    max(now, per["orderbook"]["receipt_ts"]),
                    ticker=ticker)
        for series, names in missing.items():
            if not self._time_for(cycle, KALSHI_CALL_SECONDS):
                out["missing"] += names
                out["deferred"] += [t for t in names
                                    if t not in out["deferred"]]
                continue
            try:
                past = self.client.markets_series(
                    series, "settled", limit=max(10, len(names)),
                    tickers=names).get("markets") or []
            except Exception as e:
                if getattr(e, "rate_limited", False):
                    cycle["paused"] = True
                errors.append("%s settled: %s: %s"
                              % (series, type(e).__name__, e))
                out["missing"] += names; continue
            found = set()
            for x in self._store_quote_rows(
                    [m for m in past if m.get("ticker") in names],
                    series, now, spot, source="settled"):
                self.upsert_window({
                    "ticker": x["ticker"],
                    "event_ticker": x["event_ticker"],
                    "open_ts": x["open_ts"], "close_ts": x["close_ts"],
                    "target": x["target"], "status": x["status"],
                    "result": x["result"],
                    "expiration_value": x["expiration_value"],
                    "settlement_ts": x["settlement_ts"],
                    "volume": x["volume"], "source": "scout"})
                if x.get("result") in ("yes", "no"):
                    found.add(x["ticker"])
            out["settled"] += len(found)
            out["missing"] += [t for t in names if t not in found]
        self.grade(now=now)
        for name in ("grade", "grade_skipped"):
            if hasattr(self.picks, name):
                getattr(self.picks, name)(now)
        self._save_checked_map("trading_priority_checked", stamps, now)
        out["error"] = "; ".join(errors)
        out["ok"] = not errors
        out["detail"] = (
            "Priority check: %d pending or open market(s) checked "
            "with real books this minute%s%s%s. No new pick was "
            "judged here."
            % (out["books"],
               ", %d settled and graded" % out["settled"]
               if out["settled"] else "",
               ", %d not in Kalshi's reply yet and left exactly as "
               "they were" % len(out["missing"])
               if out["missing"] else "",
               ", %d put off to the next minute so this one finishes "
               "on time (they rotate first)" % len(out["deferred"])
               if out["deferred"] else ""))
        if errors:
            out["detail"] += " " + out["error"]
        return out

    def _scout_monitor_only(self, series, lane, now, main_snapshot,
                            out, force, setting, interval, label=None):
        """Emergency Stop in a scout lane: open tickers by name only.

        No catalog, no page of new markets, no candidate, and no
        lane pace: an open trade under the stop is checked when
        asked, exactly as the minute priority recheck checks it,
        and the broad lane's due time is never used up by watching
        a trade. One that has closed gets a settled check by name
        so it can be graded. No open trade means no request."""
        out["stopped"] = True
        tickers = [t for t in self._open_kalshi_tickers()
                   if self._kalshi_series(t) == series]
        if not tickers:
            out["skipped"] = out["detail"] = (
                STOP_TEXT + " No open trade in this lane, so no "
                "requests were made.")
            self.heartbeat(lane, "stopped", out["detail"], {},
                           now=now, ok=True)
            return out
        pause = self.rate_limit_state(now)
        if pause["paused"]:
            out["skipped"] = out["detail"] = pause["text"]
            self.heartbeat(lane, "paused", pause["text"], {},
                           now=now, ok=False)
            return out
        if not hasattr(self.client, "markets_series"):
            out["skipped"] = out["detail"] = (
                "This client cannot check the open market by name.")
            return out
        try:
            snap = main_snapshot
            if not snap:
                latest = self.latest_snapshot()
                snap = latest if latest and now - latest["ts"] <= 180 \
                    else None
            spot = (snap or {}).get("standin")
            data = self.client.markets_series(
                series, "open", limit=max(10, len(tickers)),
                tickers=tickers)
            rows = self._store_scout_markets(
                [m for m in data.get("markets") or []
                 if m.get("ticker") in tickers], series, now, spot)
            live = [r for r in rows if (r.get("close_ts") or 0) > now]
            out["markets"] = len(live)
            out["snapshots"] = len(rows)
            missing = [t for t in tickers
                       if t not in {r["ticker"] for r in live}]
            if missing:
                past = self.client.markets_series(
                    series, "settled", limit=max(10, len(missing)),
                    tickers=missing).get("markets") or []
                for r in self._store_scout_markets(
                        [m for m in past if m.get("ticker") in missing],
                        series, now, spot, source="settled"):
                    self.upsert_window({
                        "ticker": r["ticker"],
                        "event_ticker": r["event_ticker"],
                        "open_ts": r["open_ts"], "close_ts": r["close_ts"],
                        "target": r["target"], "status": r["status"],
                        "result": r["result"],
                        "expiration_value": r["expiration_value"],
                        "settlement_ts": r["settlement_ts"],
                        "volume": r["volume"], "source": "scout"})
                out["settled"] = len(past)
                self.grade(now=now)
                for name in ("grade", "grade_skipped"):
                    if hasattr(self.picks, name):
                        getattr(self.picks, name)(now)
            for row in live:
                self._process_scout_candidate(
                    row, series,
                    label or timeframe_label(
                        (row["close_ts"] or 0) - (row["open_ts"] or 0)),
                    now, snap, spot, out, monitor_only=True)
            out["detail"] = (
                STOP_TEXT + " %d open market(s) checked with their "
                "real books; no new pick was judged." % len(live))
            out["ok"] = True
            self.heartbeat(lane, "stopped", out["detail"],
                           {"markets": len(live),
                            "settled": out["settled"],
                            "stopped": True}, now=now, ok=True)
            return out
        except Exception as e:
            out["error"] = out["detail"] = (
                "Open-trade check stopped: %s: %s"
                % (type(e).__name__, e))
            self.heartbeat(lane, "error", out["detail"], {},
                           now=now, ok=False)
            return out

    def scout_fast_kalshi(self, now=None, main_snapshot=None,
                          force=False, cycle=None):
        lane = "priority" if self.is_stopped() else "fast"
        with self._kalshi_lane(lane):
            return self._scout_fast_kalshi(now, main_snapshot, force, cycle)

    def _scout_fast_kalshi(self, now=None, main_snapshot=None,
                          force=False, cycle=None):
        """The real 5-minute Bitcoin market, at most every two
        minutes, only when Kalshi's saved Crypto list lists it.

        Cost is one open-markets call (10 at most) plus at most
        one order book, for a waiting/working pick or the current
        up/down market, all through the shared paced getter and
        its 429 pause. A settled call is added only when a tracked
        5-minute market closed with no result yet, at most every
        five minutes, asking for those tickers by name; markets
        that were never judged never spend that call. Listed but
        none open is said plainly; no market is ever invented.
        """
        now = time.time() if now is None else now
        out = {"ok": False, "skipped": "", "series": FAST_SERIES,
               "markets": 0, "snapshots": 0, "settled": 0,
               "candidate": None, "book_ticker": None, "detail": "",
               "error": ""}
        if self.is_stopped():
            return self._scout_monitor_only(
                FAST_SERIES, "kalshi-5m", now, main_snapshot, out,
                force, "trading_fast_markets_ts",
                FAST_MARKETS_SECONDS, label="5m")
        listed = self.farm.one("SELECT * FROM scout_series "
                               "WHERE ticker=?", (FAST_SERIES,))
        if not listed:
            out["skipped"] = out["detail"] = (
                "Kalshi's saved Crypto list does not list the "
                "5-minute Bitcoin series, so nothing was guessed "
                "and no requests were made.")
            return out
        pause = self.rate_limit_state(now)
        if pause["paused"] or (cycle and cycle["paused"]):
            out["skipped"] = out["detail"] = pause["text"] or (
                "Kalshi asked us to slow down (429) this minute, so "
                "no more Kalshi requests were made.")
            self.heartbeat("kalshi-5m", "paused", out["detail"], {},
                           now=now, ok=False)
            return out
        if not hasattr(self.client, "markets_series"):
            out["skipped"] = "This client cannot scout 5-minute markets."
            return out
        last = fnum(self.farm.get_setting(
            "trading_fast_markets_ts", "")) or 0
        if not force and 0 <= now - last < FAST_MARKETS_SECONDS:
            out["skipped"] = ("5-minute Bitcoin was checked under two "
                              "minutes ago, so no requests were made.")
            return out
        if not self._broad_may_start(cycle, now, last,
                                     FAST_MARKETS_SECONDS,
                                     FAST_BUDGET_SECONDS,
                                     FAST_OVERDUE_BUDGET, force):
            out["deferred"] = True
            out["skipped"] = out["detail"] = (
                "5-minute Bitcoin is due, but pending and open "
                "markets came first and this minute is nearly spent, "
                "so the broad check waits for the next minute. Its "
                "due time was not used up and no requests were made "
                "for it.")
            return out
        cycle = cycle or self._cycle()
        self.farm.set_setting("trading_fast_markets_ts", repr(float(now)))
        try:
            snap = main_snapshot
            if not snap:
                latest = self.latest_snapshot()
                snap = latest if latest and now - latest["ts"] <= 180 \
                    else None
            spot = (snap or {}).get("standin")
            data = self.client.markets_series(FAST_SERIES, "open",
                                              limit=10)
            rows = self._store_scout_markets(
                data.get("markets") or [], FAST_SERIES, now, spot)
            open_rows = [r for r in rows
                         if (r.get("close_ts") or 0) > now]
            out["markets"] = len(open_rows)
            out["snapshots"] = len(rows)
            out["returned"] = len(rows)
            out["next_check_ts"] = now + FAST_MARKETS_SECONDS
            settled_attempt = fnum(self.farm.get_setting(
                "trading_fast_settled_ts", "")) or 0
            # Tracked means judged: a candidate market saved as a
            # window. The rest of the page closing is not a reason
            # to spend a settled call every five minutes forever.
            unresolved = [r["ticker"] for r in self.farm.q(
                "SELECT s.ticker FROM scout_markets s "
                "JOIN kalshi_windows w ON w.ticker=s.ticker "
                "WHERE s.series=? AND s.close_ts<=? "
                "AND (s.result IS NULL OR s.result='') "
                "ORDER BY s.close_ts DESC LIMIT 10", (FAST_SERIES, now))]
            if unresolved and (force or now - settled_attempt
                               >= FAST_SETTLED_SECONDS) \
                    and self._time_for(cycle, KALSHI_CALL_SECONDS
                                       + KALSHI_BOOK_SECONDS):
                self.farm.set_setting("trading_fast_settled_ts",
                                      repr(float(now)))
                past = self.client.markets_series(
                    FAST_SERIES, "settled", limit=10,
                    tickers=unresolved).get("markets") or []
                for r in self._store_scout_markets(
                        past, FAST_SERIES, now, spot, source="settled"):
                    if self.window(r["ticker"]):
                        self.upsert_window({
                            "ticker": r["ticker"],
                            "event_ticker": r["event_ticker"],
                            "open_ts": r["open_ts"],
                            "close_ts": r["close_ts"],
                            "target": r["target"], "status": r["status"],
                            "result": r["result"],
                            "expiration_value": r["expiration_value"],
                            "settlement_ts": r["settlement_ts"],
                            "volume": r["volume"], "source": "scout"})
                out["settled"] = len(past)
                if past:
                    self.grade(now=now)
                    for name in ("grade", "grade_skipped"):
                        if hasattr(self.picks, name):
                            getattr(self.picks, name)(now)
            candidate = self._fast_candidate(open_rows, now, spot,
                                             self._exclude(cycle))
            if candidate and not self._time_for(cycle,
                                                KALSHI_BOOK_SECONDS):
                out["deferred"] = True
                candidate = None
            if candidate:
                snap = self._spot_snapshot(now, snap)
                spot = (snap or {}).get("standin") or spot
                self._process_scout_candidate(
                    candidate, FAST_SERIES, "5m", now, snap, spot, out)
                cycle["checked"].add(candidate["ticker"])
            if not open_rows:
                # The proof, not a guess: the series the saved
                # Crypto catalog lists, the one status=open markets
                # call just made, what it returned, and when the
                # cheap recheck comes. Checked-and-none-open is a
                # good check, so the heartbeat stays fresh.
                out["detail"] = (
                    "5-minute Bitcoin: series %s%s is in Kalshi's "
                    "saved Crypto list, and the status=open markets "
                    "check just now returned %d market(s), 0 still "
                    "open. No book was fetched and nothing was "
                    "invented; next check in %d minutes."
                    % (FAST_SERIES,
                       " (%s)" % listed["title"] if listed.get("title")
                       and listed["title"] != FAST_SERIES else "",
                       len(rows), FAST_MARKETS_SECONDS // 60))
            elif candidate:
                out["detail"] = ("5-minute Bitcoin: %d open saved; the "
                                 "current one was checked with its "
                                 "real book." % len(open_rows))
            else:
                out["detail"] = ("5-minute Bitcoin: %d open saved, but "
                                 "none is an up/down market with a "
                                 "target that can be judged honestly, "
                                 "so no book was fetched."
                                 % len(open_rows))
            out["ok"] = True
            self.heartbeat("kalshi-5m",
                           "ok" if open_rows else "gap", out["detail"],
                           {"markets": len(open_rows),
                            "open": len(open_rows),
                            "returned": len(rows),
                            "series": FAST_SERIES,
                            "next_check_ts": now + FAST_MARKETS_SECONDS,
                            "settled": out["settled"],
                            "candidate": out["candidate"],
                            "listed": True}, now=now, ok=True)
            return out
        except Exception as e:  # recorded once; no retry in this cycle
            if getattr(e, "rate_limited", False):
                cycle["paused"] = True
            if getattr(e, "budget", False):
                # Budget-denied is not checked: keep the due time,
                # so the next minute runs it instead of the lane
                # sleeping a full cadence on no data. (A 429 pause
                # outlasts the cadence, so it needs no restore.)
                self.farm.set_setting("trading_fast_markets_ts",
                                      repr(float(last)))
            out["error"] = out["detail"] = (
                "5-minute Bitcoin check stopped: %s: %s"
                % (type(e).__name__, e))
            self.heartbeat("kalshi-5m", "error", out["detail"],
                           {"markets": out["markets"]}, now=now, ok=False)
            return out

    def _scout_due(self, now):
        """Is the longer scout due, without using its due time up?
        Only scout_kalshi itself, once it really starts, may move
        the saved time."""
        last = fnum(self.farm.get_setting(
            "trading_scout_markets_ts", "")) or 0
        return not 0 <= now - last < SCOUT_MARKETS_SECONDS

    def scout_kalshi(self, now=None, main_snapshot=None, force=False,
                     cycle=None):
        lane = "priority" if self.is_stopped() else "longer"
        with self._kalshi_lane(lane):
            return self._scout_kalshi(now, main_snapshot, force, cycle)

    def _scout_kalshi(self, now=None, main_snapshot=None, force=False,
                     cycle=None):
        """One paced scout cycle, at most every five minutes.

        Normal extra cost is one open-markets page plus up to
        SCOUT_BOOKS_PER_CYCLE real books -- several lengths, best
        strike of each expiry first, a checked ticker resting
        through its cooldown -- each started only if its projected
        finish is inside the minute, all through the shared
        2-second Kalshi getter. Priority-checked and busy markets
        are never re-fetched or re-judged here. A crowded minute
        defers the whole scout with its due time untouched; long
        overdue, it may start later with fewer books.
        The Crypto catalog is refreshed daily and must list the
        directional BTC series before any market is fetched or
        judged. A settled page is added only when a tracked
        (judged) market closed unresolved, at most every ten
        minutes. During a 429 pause this makes zero requests; an
        error is recorded and never retried in the cycle.
        """
        now = time.time() if now is None else now
        out = {"ok": False, "skipped": "", "series": 0, "markets": 0,
               "snapshots": 0, "settled": 0, "candidate": None,
               "book_ticker": None, "lengths": {}, "detail": "",
               "error": "", "candidates": [], "books": 0,
               "deferred_candidates": []}
        if self.is_stopped():
            return self._scout_monitor_only(
                LONGER_SERIES, "kalshi-longer", now, main_snapshot,
                out, force, "trading_scout_markets_ts",
                SCOUT_MARKETS_SECONDS)
        pause = self.rate_limit_state(now)
        if pause["paused"] or (cycle and cycle["paused"]):
            out["skipped"] = out["detail"] = pause["text"] or (
                "Kalshi asked us to slow down (429) this minute, so "
                "no more Kalshi requests were made.")
            self.heartbeat("kalshi-longer", "paused", out["detail"],
                           {}, now=now, ok=False)
            return out
        if not all(hasattr(self.client, k)
                   for k in ("series_crypto", "markets_series")):
            out["skipped"] = "This client cannot scout longer markets."
            return out
        if not force and not self._scout_due(now):
            out["skipped"] = ("Longer markets were checked under five "
                              "minutes ago, so no requests were made.")
            out["lengths"] = self._scout_lengths(now)
            return out
        last = fnum(self.farm.get_setting(
            "trading_scout_markets_ts", "")) or 0
        if not self._broad_may_start(cycle, now, last,
                                     SCOUT_MARKETS_SECONDS,
                                     SCOUT_BUDGET_SECONDS,
                                     SCOUT_OVERDUE_BUDGET, force):
            out["deferred"] = True
            out["skipped"] = out["detail"] = (
                "Longer Bitcoin markets are due, but pending and "
                "open markets came first and this minute's checks "
                "already took too long, so that heavy check waits "
                "for the next minute instead of being cut off half "
                "done. Its due time was not used up and no requests "
                "were made for it.")
            return out
        cycle = cycle or self._cycle()
        self.farm.set_setting("trading_scout_markets_ts", repr(float(now)))
        try:
            success = fnum(self.farm.get_setting(
                "trading_scout_series_ts", "")) or 0
            attempt = fnum(self.farm.get_setting(
                "trading_scout_series_attempt_ts", "")) or 0
            need = force or not success or now - success >= SCOUT_SERIES_SECONDS
            if need and (force or not attempt
                         or now - attempt >= SCOUT_SERIES_RETRY_SECONDS):
                self.farm.set_setting("trading_scout_series_attempt_ts",
                                      repr(float(now)))
                rows = self.client.series_crypto().get("series") or []
                with self.farm.lock:
                    self.farm.db.execute("DELETE FROM scout_series")
                    for r in rows:
                        ticker = r.get("ticker") or r.get("series_ticker")
                        if ticker:
                            self.farm.db.execute(
                                "INSERT OR REPLACE INTO scout_series"
                                "(ticker,title,category,frequency,asset,"
                                "last_seen,raw_json) VALUES(?,?,?,?,?,?,?)",
                                (ticker, r.get("title") or "",
                                 r.get("category") or "Crypto",
                                 r.get("frequency") or "",
                                 _asset_of(ticker, r.get("title") or ""),
                                 now, _limited_json(r)))
                    self.farm.db.commit()
                self.farm.set_setting("trading_scout_series_ts",
                                      repr(float(now)))
                out["series"] = len(rows)
            if not self.farm.one(
                    "SELECT ticker FROM scout_series WHERE ticker=?",
                    (LONGER_SERIES,)):
                out["detail"] = ("Kalshi's saved Crypto list does not list "
                                 "the longer Bitcoin series, so nothing "
                                 "was guessed or traded.")
                out["lengths"] = self._scout_lengths(now)
                self.heartbeat("kalshi-longer", "gap", out["detail"],
                               {"markets": 0}, now=now, ok=True)
                return out
            snap = main_snapshot
            if not snap:
                latest = self.latest_snapshot()
                snap = latest if latest and now - latest["ts"] <= 180 else None
            spot = (snap or {}).get("standin")
            data = self.client.markets_series(LONGER_SERIES, "open",
                                              limit=1000)
            rows = self._store_scout_markets(
                data.get("markets") or [], LONGER_SERIES, now, spot)
            out["markets"] = out["snapshots"] = len(rows)
            settled_attempt = fnum(self.farm.get_setting(
                "trading_scout_settled_ts", "")) or 0
            # Tracked means judged (a saved window), exactly as 5m:
            # any closed catalog row used to buy a settled page
            # every ten minutes forever, and first history is the
            # history slice's job, not this lane's reserve.
            unresolved = self.farm.one(
                "SELECT s.ticker FROM scout_markets s "
                "JOIN kalshi_windows w ON w.ticker=s.ticker "
                "WHERE s.series=? AND s.close_ts<=? "
                "AND (s.result IS NULL OR s.result='') LIMIT 1",
                (LONGER_SERIES, now))
            if unresolved and (
                    force or now - settled_attempt >= SCOUT_SETTLED_SECONDS) \
                    and self._time_for(cycle, KALSHI_CALL_SECONDS
                                       + KALSHI_BOOK_SECONDS):
                self.farm.set_setting("trading_scout_settled_ts",
                                      repr(float(now)))
                past = self.client.markets_series(
                    LONGER_SERIES, "settled", limit=100).get("markets") or []
                for r in self._store_scout_markets(
                        past, LONGER_SERIES, now, spot, source="settled"):
                    if self.window(r["ticker"]):
                        self.upsert_window({
                            "ticker": r["ticker"],
                            "event_ticker": r["event_ticker"],
                            "open_ts": r["open_ts"], "close_ts": r["close_ts"],
                            "target": r["target"], "status": r["status"],
                            "result": r["result"],
                            "expiration_value": r["expiration_value"],
                            "settlement_ts": r["settlement_ts"],
                            "volume": r["volume"], "source": "scout"})
                out["settled"] = len(past)
                self.grade(now=now)
                for name in ("grade", "grade_skipped"):
                    if hasattr(self.picks, name):
                        getattr(self.picks, name)(now)
            out["lengths"] = self._scout_lengths(now)
            # Fresh spot for the books: the page and its storing
            # can leave the main spot half a minute old, and spot
            # and book that far apart are rightly refused.
            if self._time_for(cycle, KALSHI_BOOK_SECONDS):
                snap = self._spot_snapshot(now, snap)
                spot = (snap or {}).get("standin") or spot
            candidates = self._scout_candidates(
                rows, now, spot, self._exclude(cycle))
            stamps = self._checked_map("trading_longer_checked")
            for candidate in candidates:
                if not self._time_for(cycle, KALSHI_BOOK_SECONDS):
                    out["deferred_candidates"].append(
                        candidate["ticker"])
                    continue
                label = timeframe_label(
                    (candidate["close_ts"] or 0)
                    - (candidate["open_ts"] or 0))
                snap = self._spot_if_old(now, snap)
                spot = (snap or {}).get("standin") or spot
                per = {}
                try:
                    self._process_scout_candidate(
                        candidate, LONGER_SERIES, label, now, snap,
                        spot, per)
                except Exception as e:
                    if getattr(e, "budget", False) and out["books"]:
                        # The lane ran on its reserve; extra books are
                        # surplus and rotate, not an error.
                        out["deferred_candidates"].append(
                            candidate["ticker"])
                        break
                    if getattr(e, "rate_limited", False):
                        cycle["paused"] = True
                    out["error"] = ("Longer Bitcoin book stopped: "
                                    "%s: %s" % (type(e).__name__, e))
                    break   # checked books stand; no retry this cycle
                cycle["checked"].add(candidate["ticker"])
                stamps[candidate["ticker"]] = now
                out["candidates"].append(candidate["ticker"])
                out["books"] += 1
                if out["candidate"] is None:
                    # The best one keeps the old fields, for every
                    # caller that already reads them.
                    for k in ("candidate", "book_ticker", "snapshot",
                              "window", "orderbook", "picks"):
                        if k in per:
                            out[k] = per[k]
                out.setdefault("results", {})[candidate["ticker"]] = \
                    per.get("picks")
            self._save_checked_map("trading_longer_checked", stamps, now)
            lengths = out["lengths"]
            out["detail"] = (
                "%d longer Bitcoin markets saved%s. %s Past longer "
                "markets keep target, result and volume; minute candles "
                "are not downloaded in this paced scout cycle.%s"
                % (len(rows),
                   "; %d checked with their real books, several "
                   "lengths first%s" % (
                       out["books"],
                       ", %d put off so the minute finishes on time"
                       % len(out["deferred_candidates"])
                       if out["deferred_candidates"] else "")
                   if out["books"] else
                   "; none was close and clean enough for a book check",
                   "A faster Bitcoin length is in the saved list."
                   if lengths["faster_btc"] else
                   "Kalshi has no faster Bitcoin market in the saved list.",
                   " More than 1000 were listed; the first page only was "
                   "taken to stay paced." if data.get("cursor") else ""))
            if out["error"]:
                out["detail"] += " " + out["error"]
            out["ok"] = not out["error"]
            self.heartbeat("kalshi-longer",
                           "error" if out["error"] else "ok",
                           out["detail"],
                           {"markets": len(rows), "settled": out["settled"],
                            "lengths": lengths, "books": out["books"],
                            "candidates": out["candidates"],
                            "candidate": out["candidate"]}, now=now,
                           ok=out["ok"])
            return out
        except Exception as e:  # recorded once; no retry in this cycle
            if getattr(e, "rate_limited", False):
                cycle["paused"] = True
            if getattr(e, "budget", False):
                self.farm.set_setting("trading_scout_markets_ts",
                                      repr(float(last)))
            out["error"] = out["detail"] = (
                "Longer Bitcoin check stopped: %s: %s"
                % (type(e).__name__, e))
            self.heartbeat("kalshi-longer", "error", out["detail"],
                           {"markets": out["markets"]}, now=now, ok=False)
            return out

    def _continuous_coins(self, now, allow_scan=True, deadline=None):
        fn = getattr(getattr(self.farm, "spot", None),
                     "continuous_poll", None)
        if not fn:
            return None
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        try:
            # A lane that knows the budget is told it, deadline
            # and all; an older one-argument lane is still called
            # its own way.
            kw = {}
            if "allow_scan" in params:
                kw["allow_scan"] = allow_scan
            if "deadline" in params:
                kw["deadline"] = deadline
            if not kw and any(v.kind == inspect.Parameter.VAR_KEYWORD
                              for v in params.values()):
                kw = {"allow_scan": allow_scan, "deadline": deadline}
            result = fn(now, **kw)
        except Exception as e:
            self.heartbeat("coins", "error",
                           "Coin check stopped: %s: %s"
                           % (type(e).__name__, e), {}, now=now, ok=False)
            return {"error": str(e)}
        if not result or (isinstance(result, dict) and (
                result.get("skipped") or result.get("paused")
                or ("ran" in result and not result["ran"]))
                and not result.get("error")):
            return result  # off, not due, or its own paused heartbeat
        error = (result.get("error") or "; ".join(
            str(x) for x in result.get("errors") or [])
            if isinstance(result, dict) else "")
        if isinstance(result, dict) and result.get("rows"):
            error = ""  # a partial scan is a gap in its detail, not a stop
        self.heartbeat(
            "coins", "error" if error else "ok",
            str(error or ((result.get("detail") or result.get("reason")) if isinstance(result, dict)
                          else "") or "Coin prices checked."),
            result.get("counts") or {
                k: len(result.get(k) or []) for k in
                ("rows", "picks", "candidates", "errors")
                if k in result} if isinstance(result, dict) else {},
            now=now, ok=not error)
        return result

    # -- Eyes --------------------------------------------------------------
    def open_trade_check_plan(self, now=None):
        """Faster open-trade checks INSIDE the existing budgets.

        Due 20 seconds after the last book actually recorded for
        that market (the minute main/priority book counts, so no
        duplicate book is bought), at most two books, and only as
        many as the persisted ledger proves the priority lane may
        start now: total 9/45s, 74/10m, 420/h at 5s spacing, with
        priority's own 2/20/120 reserve and 4/24/144 cap, and the
        main, 5m and longer reserves untouchable (arithmetic above
        KALSHI_BUDGETS). Honest math: a book every 20 seconds
        forever (180/hour) is still impossible under priority's cap
        and is not claimed; the minute quote+book is the reserve,
        sub-minute books ride only priority surplus. Due checks the
        ledger
        cannot afford are deferred and written to the gap ledger.
        Pending fills and shadow pending-fills are deliberately
        not sped up here: their tested fill is the next minute
        book, and changing that latency silently would change the
        strategy. Shadow grading from books already recorded is
        local and rides every sub-minute check."""
        now = time.time() if now is None else now
        busy = self._busy_kalshi()
        rows = [r for r in busy.values() if r["state"] == "open"]
        getter = getattr(self.client, "getter", None)
        room = (getter.kalshi_budget_room("priority")
                if isinstance(getter, RateLimitedGetter)
                else OPEN_CHECK_MAX_BOOKS)
        paused = self.rate_limit_state(now)["paused"]
        if paused:
            room = 0
        due, deferred, not_due = [], [], []
        for r in sorted(rows, key=lambda r: (r.get("close_ts") or 1e18,
                                             r["ticker"])):
            if r.get("close_ts") and r["close_ts"] <= now:
                continue    # settled check owns a closed market
            last = self.farm.one(
                "SELECT MAX(receipt_ts) ts FROM kalshi_orderbooks "
                "WHERE ticker=?", (r["ticker"],)) or {}
            checked = float(last.get("ts") or 0)
            r["last_book_ts"] = checked or None
            r["due_ts"] = checked + OPEN_CHECK_SECONDS if checked else now
            if now < r["due_ts"]:
                not_due.append(r["ticker"]); continue
            (due if len(due) < min(OPEN_CHECK_MAX_BOOKS, room)
             else deferred).append(r["ticker"])
        shadow = []
        if self._table_exists("shadow_picks"):
            shadow = [r["symbol"] for r in self.farm.q(
                "SELECT DISTINCT symbol FROM shadow_picks "
                "WHERE lane='kalshi' AND state IN "
                "('pending_fill','open')")]
        return {"due": due, "deferred": deferred, "not_due": not_due,
                "open": sorted(r["ticker"] for r in rows),
                "busy": sorted(busy), "shadow": shadow,
                "rows": rows, "paused": paused,
                "interval_seconds": OPEN_CHECK_SECONDS,
                "budget_room": room,
                "budgets": KALSHI_BUDGETS,
                "nonmain_budgets": KALSHI_NONMAIN_BUDGETS,
                "background_budgets": KALSHI_BACKGROUND_BUDGETS,
                "lane_budgets": KALSHI_LANE_BUDGETS,
                "lane_reserves": KALSHI_LANE_RESERVES,
                "spacing_seconds": KALSHI_INTERVAL,
                "text": ("Open trades are due a book-only check 20 "
                         "seconds after their last recorded book, "
                         "only when the Kalshi ledger proves priority "
                         "surplus; otherwise the check is deferred and "
                         "logged as a gap. Main, priority, 5-minute and "
                         "longer each keep their own reserve inside "
                         "420/hour at 5-second spacing; history gets "
                         "only true surplus.")}

    def open_trade_poll(self, now=None):
        """Run the plan above. No new candidate, no quote page, no
        broad scan, no history: local shadow grading first, then
        fresh spot and the open market's real book. A 429 or budget
        denial stops the check at once. Zero Kalshi requests when
        nothing is open, nothing is due, or the ledger has no room."""
        now = time.time() if now is None else now
        plan = self.open_trade_check_plan(now)
        out = dict(plan, checked=[], requests=0, errors=[],
                   shadow_graded=0)
        out.pop("rows", None)
        if plan["shadow"]:
            try:
                from .shadow import grade_kalshi_shadow
                out["shadow_graded"] = grade_kalshi_shadow(self.farm, now)
            except Exception as e:
                out["errors"].append("Shadow grading: %s" % e)
        by = {r["ticker"]: r for r in plan["rows"]}
        for ticker in plan["deferred"]:
            self.record_data_gap(
                "kalshi-open", "429" if plan["paused"] else "budget",
                now=now, expected_ts=by[ticker]["due_ts"],
                got_ts=by[ticker]["last_book_ts"], expected=ticker,
                got="deferred",
                detail="Open book due, but the persisted Kalshi "
                       "ledger had no priority room.")
        if not plan["due"]:
            return out
        snap = self._spot_snapshot(now)
        if snap is None:
            for ticker in plan["due"]:
                self.record_data_gap(
                    "kalshi-open", "stale", now=now,
                    expected_ts=by[ticker]["due_ts"],
                    got_ts=by[ticker]["last_book_ts"], expected=ticker,
                    got="no fresh spot",
                    detail="Fewer than two BTC feeds answered; no "
                           "book was judged against a guess.")
                out["deferred"].append(ticker)
            out["due"] = []
            return out
        for ticker in plan["due"]:
            window = self.window(ticker) or {}
            if not window:
                scout = self.farm.one(
                    "SELECT * FROM scout_markets WHERE ticker=?",
                    (ticker,))
                window = dict(scout) if scout else {}
            if not window:
                out["deferred"].append(ticker); continue
            try:
                with self._kalshi_lane("priority"):
                    book = self._record_orderbook(ticker)
            except Exception as e:
                out["errors"].append("%s: %s" % (ticker, e))
                out["deferred"].append(ticker)
                self.record_data_gap(
                    "kalshi-open",
                    "429" if getattr(e, "rate_limited", False)
                    else "budget" if getattr(e, "budget", False)
                    else "error", now=now,
                    expected_ts=by[ticker]["due_ts"],
                    got_ts=by[ticker]["last_book_ts"], expected=ticker,
                    got="no book", detail=str(e))
                break       # 429/budget/error: no next request
            out["requests"] += 1
            at = max(now, book.get("receipt_ts") or now)
            self.picks.process_kalshi(
                dict(snap, ticker=ticker), window, book, at,
                new_candidate=False)
            out["checked"].append(ticker)
        return out

    # -- arbitrage, every recording cycle --------------------------------
    @staticmethod
    def _yes_no_gap(book):
        """Buy Yes + buy No on one already-recorded real book.

        No request: Yes asks are the No bids' complements and No
        asks the Yes bids', depth walked level by level, the exact
        published taker fee (``taker_fee``, centicent rounding and
        all) charged on BOTH legs per level. A pair settles for
        exactly $1 whichever side wins, so net is arithmetic, not a
        forecast. The reported size is the most profitable real
        depth when any size clears both fees, else one pair (or the
        whole thinner side under one), so a negative net is a real
        per-pair gap, never a number shrunk toward zero. Execution
        (kalshi_pairs) re-walks this same recorded book at a whole-
        pair size and buys both legs in one transaction or neither. Cross-platform prediction matching is not done
        here at all -- same event, rules and times are not provable
        from the rows this cycle holds, and none is faked."""
        yes, no = book_asks(book, "yes"), book_asks(book, "no")
        depth = min(sum(q for _p, q in yes), sum(q for _p, q in no))
        if depth <= 0:
            return None

        def walk(asks, qty):
            cost = fee = 0.0
            left = qty
            for price, shown in asks:
                take = min(float(shown), left)
                if take <= 0:
                    continue
                cost += take * price
                fee += taker_fee(take, price)
                left -= take
                if left <= 1e-12:
                    break
            return cost, fee

        def at(qty):
            yc, yf = walk(yes, qty)
            nc, nf = walk(no, qty)
            return {"quantity": round(qty, 6),
                    "yes_ask_vwap": round(yc / qty, 6),
                    "no_ask_vwap": round(nc / qty, 6),
                    "combined_vwap": round((yc + nc) / qty, 6),
                    "fees": round(yf + nf, 6),
                    "net": round(qty - yc - nc - yf - nf, 6)}
        # Net can only change shape at a level boundary of either
        # side, so those cumulative sizes are the whole search.
        sizes = {depth}
        for asks in (yes, no):
            run = 0.0
            for _p, q in asks:
                run += float(q)
                if run < depth:
                    sizes.add(run)
        best = max((at(q) for q in sizes if q > 0),
                   key=lambda r: r["net"])
        return best if best["net"] > 0 else at(min(1.0, depth))

    def _kalshi_yes_no_scans(self, result, now):
        """This cycle's recorded books: scanned locally, saved to
        arb_scans, and -- when both asks, both exact fees, slippage
        and margin stay under the $1 payout -- bought as both paper
        legs together (kalshi_pairs, separate price-gap money)."""
        if self.is_stopped():
            return []
        from . import kalshi_pairs
        books, seen = [], set()
        for book in (result.orderbook,
                     (result.fast or {}).get("orderbook"),
                     (result.scout or {}).get("orderbook")):
            if book and book.get("ticker") not in seen:
                seen.add(book.get("ticker")); books.append(book)
        scans = []
        for book in books:
            gap = self._yes_no_gap(book)
            if not gap:
                continue
            row = dict(gap, ticker=book["ticker"],
                       orderbook_id=book.get("id"),
                       receipt_ts=book.get("receipt_ts"),
                       executable=gap["net"] > 0, trade=None)
            base = ("Kalshi Yes+No on the recorded book: Yes ask %.4f "
                    "+ No ask %.4f, both taker fees $%.4f on real "
                    "depth, net $%.4f for %s pair(s) settling at $1 "
                    "each. " % (gap["yes_ask_vwap"],
                                gap["no_ask_vwap"], gap["fees"],
                                gap["net"], gap["quantity"]))
            scan_id = None
            if self._table_exists("arb_scans"):
                scan_id = self.farm.ex(
                    "INSERT INTO arb_scans(ts,book,product,direction,"
                    "quantity,buy_vwap,sell_vwap,net,executable,reason) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (now, "arbitrage-paper", book["ticker"],
                     "buy Yes + buy No (Kalshi, one book)",
                     gap["quantity"], gap["combined_vwap"], 1.0,
                     gap["net"], 1 if gap["net"] > 0 else 0, base))
            if self._table_exists("arb_trades"):
                trade, why = kalshi_pairs.execute(
                    self, book, scan_id, now)
                row["trade"] = trade
            else:
                why = "Price-gap record not built yet; no legs placed."
            row["reason"] = base + why
            if scan_id:
                self.farm.ex("UPDATE arb_scans SET reason=? WHERE id=?",
                             (row["reason"], scan_id))
            scans.append(row)
        return scans

    def _arbitrage_cycle(self, result, now, started):
        """Arbitrage in its reserved slot, every recording cycle.

        Open/pending Kalshi money already went first inside the
        poll, and the Kalshi deadline was trimmed to leave this
        slot, so history (between polls) and the coin scan (after
        this, light minutes only) cannot starve it. The spot lane's
        ``arbitrage_cycle(now, deadline)`` is called when present --
        it owns its providers, its 429 pauses and Emergency Stop --
        with a monotonic deadline at second 48, or three seconds
        from now if Kalshi hung, never past second 52. Errors are
        isolated in the result; the local Kalshi Yes+No scan of
        books already recorded rides along either way."""
        try:
            from . import kalshi_pairs
            kalshi_pairs.settle(self, now)   # open pairs paid first
            scans = ([] if self.farm.get_setting("price_gaps_off") == "1"
                     else self._kalshi_yes_no_scans(result, now))
        except Exception as e:
            scans = []
            result.errors.append("Kalshi Yes+No scan: %s: %s"
                                 % (type(e).__name__, e))
        def beat(out):
            # The lane's own heartbeat, from its real result. Only
            # a coin actually judged is a good check, so a bumped
            # heartbeat can never make old books fresh; one place
            # failing beside coins judged is detail, not a stop.
            # Not set up and Emergency Stop are off/stopped, never
            # a data gap a minute in the ledger.
            best = out.get("best") or {}
            counts = dict(out.get("counts") or {})
            counts.update(
                checked=out.get("checked") or 0,
                coins=out.get("coins") or [],
                trades=len(out.get("trades") or []),
                requests=out.get("requests") or 0,
                rotation=out.get("rotation"),
                kalshi_yes_no=len(scans),
                best={k: best.get(k) for k in
                      ("product", "direction", "net", "net_pct",
                       "executable")} if best else None)
            detail = str(out.get("text") or out.get("detail")
                         or out.get("error") or "")
            if out.get("stopped") or self.is_stopped():
                status, ok = "stopped", False
            elif out.get("error"):
                status, ok = "error", False
            elif counts["checked"]:
                status, ok = "ok", True
            elif out.get("ran"):
                status, ok = "gap", False
            else:
                status, ok = "off", False
            try:
                self.heartbeat("gaps", status, detail, counts,
                               now=now, ok=ok)
            except Exception:
                pass        # a heartbeat must never lose the check
            return out

        if self.farm.get_setting("price_gaps_off") == "1":
            return beat({"ran": False, "kalshi_yes_no": scans,
                         "detail": "Price gaps are off. Open pairs "
                                   "still settle."})
        fn = getattr(getattr(self.farm, "spot", None),
                     "arbitrage_cycle", None)
        if not callable(fn):
            return beat({"ran": False, "kalshi_yes_no": scans,
                         "detail": "The spot lane has no arbitrage "
                                   "cycle yet; the local Kalshi "
                                   "Yes+No scan ran."})
        # A slow computer must not starve the lane entirely: if
        # Kalshi local work already ate the minute, arbitrage
        # still gets a real minimum slot.
        deadline = max(started + ARBITRAGE_DEADLINE_SECONDS,
                       self._monotonic() + 12.0)
        try:
            out = fn(now=now, deadline=deadline)
        except Exception as e:
            result.errors.append("Arbitrage: %s: %s"
                                 % (type(e).__name__, e))
            return beat({"ran": False, "error": str(e),
                         "kalshi_yes_no": scans, "deadline": deadline})
        out = dict(out) if isinstance(out, dict) else {"result": out}
        out["kalshi_yes_no"] = scans
        out.setdefault("deadline", deadline)
        return beat(out)

    def recording_poll(self, now=None):
        """The scheduled recorder check. Recording intent is the
        saved trading_recording setting and nothing else: a 429
        pause never turns it off, so the first scheduled check
        after the breaker expires resumes by itself at the same
        fixed pacing, and a new 429 only opens a longer pause.
        While paused poll_once makes zero network requests. Only
        you explicitly turning recording off keeps it off. The
        one exception is Emergency Stop with a trade already in:
        that trade stays watched even if recording was off, and
        nothing new is scanned or judged."""
        now = time.time() if now is None else now
        # One recording check at a time, across processes: the
        # minute hook, the app timer and a second copy all share
        # this lock file. A slow check (scouts plus coins) used to
        # meet the next minute coming the other way -- locked
        # database, a pick left half-judged. The duplicate now
        # makes zero requests, coins included, and says so. The
        # operating system frees the lock if a process dies, so
        # it can never wedge recording off.
        handle = open(Path(self.farm.data_dir) / "recording-poll.lock",
                      "a+", encoding="utf-8")
        try:
            lock_handle(handle, nonblocking=True)
        except BlockingIOError:
            handle.close()
            r = PollResult(ts=now)
            r.skipped = ("Another recording check is still running, "
                         "so this one was skipped. No requests were "
                         "made, coins included; the next minute "
                         "checks again.")
            return r
        try:
            claim = fnum(self.farm.get_setting(
                "recording_cycle_claim_ts", "")) or 0
            if 0 <= now - claim < MIN_POLL_GAP:
                r = PollResult(ts=now)
                r.skipped = ("This minute's cycle was already claimed "
                             "by the app or watcher; no duplicate "
                             "Kalshi, coin, shadow or bookkeeping ran.")
                return r
            self.farm.set_setting("recording_cycle_claim_ts",
                                  repr(float(now)))
            started = self._monotonic()
            self.picks.recover_stale_judging(now)
            # Kalshi is one lane, never the whole farm: off, paused
            # or broken stops only Kalshi. Coins below, records and
            # learning keep their own budgets and keep running.
            if self.farm.get_setting("trading_recording") != "1" and not self.open_trades()["total"]:
                result = PollResult(ts=now)
                result.skipped = (
                    "Kalshi is off because you turned it off. "
                    "No Kalshi requests were made. Coins, records "
                    "and learning keep running.")
            else:
                try:
                    result = self.poll_once(
                        now=now, started=started,
                        **({"open_only": True}
                           if self.farm.get_setting(
                               "trading_recording") != "1" else {}))
                except Exception as e:
                    result = PollResult(ts=now)
                    result.errors.append(
                        "Kalshi check stopped (%s: %s). Coins, "
                        "records and learning keep running."
                        % (type(e).__name__, e))
            # Arbitrage next, in the slot the trimmed Kalshi
            # deadline reserved: open money went first above, and
            # neither the coin scan below nor between-polls history
            # can take this minute's arbitrage check.
            result.arbitrage = self._arbitrage_cycle(result, now, started)
            # Coins self-pace and still run while Kalshi is paused;
            # a missing or switched-off coin lane is a no-op. Open
            # campaign updates are cheap and always run, but the
            # full scan is heavy: never in the same minute as a
            # longer scout that really ran, and never starting
            # once the minute is already well spent. Put off, it
            # keeps its due time and the next minute runs it.
            scout_ran = bool(result.scout
                             and not result.scout.get("skipped"))
            last_scan = fnum(self.farm.get_setting(
                "spot_continuous_last_scan", "")) or 0
            scan_overdue = bool(last_scan and now - last_scan >= 600)
            allow_scan = scan_overdue or (
                not scout_ran and self._monotonic() - started
                < COIN_SCAN_BUDGET_SECONDS)
            result.coins = self._continuous_coins(
                now, allow_scan=allow_scan,
                deadline=max(started + COIN_JUDGE_DEADLINE_SECONDS,
                             self._monotonic() + 35.0)
                if scan_overdue else
                started + COIN_JUDGE_DEADLINE_SECONDS)
            # Grading is records, not an entry: skipped picks are
            # graded every cycle even while entries are held or
            # dynamic picks are off, exactly when evidence matters.
            try:
                self.picks.grade_skipped(now)
            except Exception as e:
                result.errors.append("Skipped grading: %s: %s"
                                     % (type(e).__name__, e))
            # Rebuilt lanes (shadow.py): this cycle's own recorded
            # book and saved daily bars; a signal that passes the
            # real gates takes evidence-sized paper money. The one optional daily-bar
            # request starts only in a light minute, so it can
            # never eat the minute or the history slice after it.
            try:
                from .shadow import shadow_cycle
                result.shadow = shadow_cycle(
                    self.farm, now, result,
                    allow_fetch=self._monotonic() - started < 20)
            except Exception as e:
                result.errors.append("Shadow lanes: %s: %s"
                                     % (type(e).__name__, e))
            self._record_integrated_cycle(result, now)
            return result
        finally:
            unlock_handle(handle)
            handle.close()

    def _record_integrated_cycle(self, result, now):
        """Same cycle, no second poller and no provider call: swarm
        jobs from the real result, watcher heartbeat/gap ledger,
        broken-records alert. Bookkeeping failure is said, never
        allowed to lose the prices already saved."""
        try:
            from .alerts import sync_record_alerts
            from .records import RecordsKeeper
            keeper = RecordsKeeper(self.farm)
            issues = [a["text"] for a in keeper.health_alerts(now)
                      if a.get("kind") == "records_chain"]
            sync_record_alerts(self.farm, issues or None, now)
            self.farm.swarm.record_poll_cycle(
                result, started=now, finished=time.time())
            old = self.farm.one("SELECT counts_json FROM "
                                "lane_heartbeat WHERE lane='watcher'")
            try:
                before = json.loads((old or {}).get("counts_json")
                                    or "{}")
            except Exception:
                before = {}
            real = [e for e in result.errors
                    if e != result.skipped]
            # This cycle completed, so the watcher is ok; lane
            # errors stay on their own lanes (a missing Kalshi
            # 15-minute window is not a broken watcher).
            keeper.watcher_heartbeat(
                now, "ok",
                ("Checked once; coins, records and swarm recorded "
                 "from the same cycle. Lane problem: "
                 + "; ".join(real)) if real else result.skipped
                or "Checked once; coins, records and swarm recorded "
                   "from the same cycle.",
                {"cycles": int(before.get("cycles") or 0) + 1,
                 "errors": len(real),
                 "snapshot": bool(result.snapshot),
                 "coins": bool(result.coins),
                 "gaps_checked": (result.arbitrage or {}).get(
                     "checked") or 0,
                 "gaps_trades": len((result.arbitrage or {}).get(
                     "trades") or [])})
        except Exception as e:
            result.errors.append(
                "Cycle bookkeeping: %s: %s" % (type(e).__name__, e))

    def _record_live_market(self, market, now, result):
        """One 15-minute quote and its real book. Shared by the
        normal poll and Emergency Stop monitoring, so an open trade
        is never watched with thinner data than it was opened with.
        Returns whether Kalshi paused us."""
        row = market_row(market, "recorded")
        self.upsert_window(row)
        result.market = self.window(row["ticker"]) or row
        by = {r.name: r for r in result.readings}
        snap = {
            "ticker": row["ticker"], "ts": now, "standin": result.standin,
            "coinbase": by["Coinbase"].price, "kraken": by["Kraken"].price,
            "bitstamp": by["Bitstamp"].price,
            "feeds_json": json.dumps([{
                "name": r.name, "price": r.price, "source_ts": r.source_ts,
                "fetched_ts": r.fetched_ts, "error": r.error}
                for r in result.readings]),
            "yes_bid": fnum(market.get("yes_bid_dollars")),
            "yes_ask": fnum(market.get("yes_ask_dollars")),
            "no_bid": fnum(market.get("no_bid_dollars")),
            "no_ask": fnum(market.get("no_ask_dollars")),
            "last_price": fnum(market.get("last_price_dollars")),
            "seconds_left": (row["close_ts"] - now) if row["close_ts"] else None,
            "source": "live",
        }
        cols = list(snap)
        # ts is the spot fetch (the poll's start); the markets
        # reply with its shown quote arrived just now, and the
        # book will carry its own receipt. Three honest times.
        snap["quote_ts"] = max(now, self._wall())
        snap["id"] = self.farm.ex(
            "INSERT INTO kalshi_snapshots(%s) VALUES(%s)"
            % (",".join(cols), ",".join("?" * len(cols))),
            [snap[c] for c in cols])
        result.snapshot = snap
        try:
            result.orderbook = self._record_orderbook(row["ticker"])
        except Exception as e:
            result.errors.append("Order book: %s: %s"
                                 % (type(e).__name__, e))
            return bool(getattr(e, "rate_limited", False))
        return False

    @staticmethod
    def _readings_snapshot(result, now):
        by = {r.name: r for r in result.readings}
        return {"ts": now, "standin": result.standin,
                "coinbase": (by.get("Coinbase") or FeedReading("")).price,
                "kraken": (by.get("Kraken") or FeedReading("")).price,
                "bitstamp": (by.get("Bitstamp") or FeedReading("")).price,
                "feeds_json": json.dumps([{
                    "name": r.name, "price": r.price,
                    "source_ts": r.source_ts,
                    "fetched_ts": r.fetched_ts, "error": r.error}
                    for r in result.readings])}

    def _poll_stopped(self, now, refresh_settled, result,
                      started=None):
        """Emergency Stop: open Kalshi trades only, at the same pace.

        Nothing open means no feed or Kalshi request. A main trade
        gets the BTC feeds, its own quote and book, or a settled
        check once its window has rolled; a new current window is
        not recorded or judged. Every other open market then gets
        the same minute priority recheck as a normal poll, open
        only -- never its broad lane's two or five minute pace.
        Pending entries were cancelled by the stop, and no
        candidate, scan or edge rule runs here."""
        self._cancel_pending_entries(now)
        tickers = self._open_kalshi_tickers()
        result.skipped = STOP_TEXT
        if not tickers:
            result.graded = self.grade(now=now)
            self.heartbeat("kalshi-15m", "stopped",
                           STOP_TEXT + " Nothing is open, so no "
                           "requests were made.", {}, now=now, ok=True)
            return result
        last = fnum(self.farm.get_setting("trading_last_poll_ts", "")) or 0
        if 0 <= now - last < MIN_POLL_GAP:
            result.skipped = ("Emergency Stop: the open trades were "
                              "checked under a minute ago, so no "
                              "requests were made.")
            result.graded = self.grade(now=now)
            return result
        self.farm.set_setting("trading_last_poll_ts", repr(float(now)))
        result.readings = fetch_feeds(self.feed_getter, now=now)
        prices = [r.price for r in result.readings if r.ok]
        result.standin = statistics.median(prices) if prices else None
        result.errors += ["%s feed: %s" % (r.name, r.error)
                          for r in result.readings if r.error]
        main = [t for t in tickers if self._kalshi_series(t) == SERIES]
        kalshi_paused = False
        cycle = self._cycle(started)
        if main:
            market = None
            try:
                market = self.client.open_market(now=now)
            except Exception as e:
                kalshi_paused = bool(getattr(e, "rate_limited", False))
                result.errors.append("Market feed: %s: %s"
                                     % (type(e).__name__, e))
            if market and market.get("ticker") in main:
                cycle["checked"].add(market["ticker"])
                kalshi_paused = self._record_live_market(
                    market, now, result) or kalshi_paused
            # A rolled window is not a new candidate; it is only the
            # sign that the open one may now have a result to grade.
            if refresh_settled and not kalshi_paused and \
                    self._settled_due(now):
                self.farm.set_setting("trading_last_settled_check",
                                      repr(float(now)))
                try:
                    rows = self.client.markets(
                        "settled", limit=12).get("markets") or []
                    for m in rows:
                        if m.get("ticker") in main:
                            self.upsert_window(
                                market_row(m, "backfilled"))
                    result.settled_seen = len(
                        [m for m in rows if m.get("ticker") in main])
                    cycle["checked"].update(main)
                except Exception as e:
                    kalshi_paused = bool(
                        getattr(e, "rate_limited", False))
                    result.errors.append(
                        "Settlement check: %s: %s"
                        % (type(e).__name__, e))
        result.graded = self.grade(now=now)
        if result.snapshot:
            at = max(now, result.orderbook["receipt_ts"]) \
                if result.orderbook else now
            result.paper = self._monitor_kalshi_picks(
                result.snapshot, result.market, result.orderbook, at,
                timeframe="15m")
        else:
            for name in ("grade", "grade_skipped"):
                if hasattr(self.picks, name):
                    getattr(self.picks, name)(now)
        self.heartbeat(
            "kalshi-15m", "stopped",
            "; ".join(result.errors) or (
                STOP_TEXT + " Open trades only were checked."),
            {"snapshot": bool(result.snapshot),
             "orderbook": bool(result.orderbook),
             "open": len(tickers), "stopped": True},
            now=now, ok=not kalshi_paused)
        cycle["paused"] = kalshi_paused
        if not kalshi_paused:
            result.priority = self._priority_kalshi(
                now, result.snapshot
                or self._readings_snapshot(result, now),
                cycle, stopped=True)
            if result.priority.get("error"):
                result.errors.append(result.priority["error"])
        return result

    def poll_once(self, now=None, refresh_settled=True, started=None,
                  open_only=False):
        """One live check, in this order: main, priority, broad.

        Main is the open 15-minute market and its real book, plus
        settled only when a saved window closed without a result.
        Then every pending/open Kalshi market the main book did
        not cover is priority-checked this minute -- one by-name
        quote a series, one book a market, bounded and rotating.
        Then, with what time is left, the 5-minute scout when its
        two minutes are due and the longer scout when its five
        are, several bounded books each lane's own way. One cycle
        clock and checked set ride through all of it: no book
        twice, nothing started past the minute's deadline, and a
        429 anywhere stops every later Kalshi call. A duplicate
        check, or any check during a 429 pause, makes no Kalshi
        request at all."""
        now = time.time() if now is None else now
        if not self._poll_lock.acquire(blocking=False):
            r = PollResult(ts=now)
            r.skipped = "A live check is already running, so this duplicate was skipped."
            return r
        try:
            return self._poll_once(now, refresh_settled, started, open_only)
        finally:
            self._poll_lock.release()

    def _poll_once(self, now, refresh_settled=True, started=None,
                   open_only=False):
        with self._kalshi_lane("essential"):
            return self.__poll_once(now, refresh_settled, started, open_only)

    def __poll_once(self, now, refresh_settled=True, started=None,
                    open_only=False):
        started = self._monotonic() if started is None else started
        result = PollResult(ts=now)
        if self.is_stopped():
            self._cancel_pending_entries(now)
        pause = self.rate_limit_state(now)
        if pause["paused"]:
            result.skipped = pause["text"]
            result.errors.append(pause["text"])
            result.executions = self._execute_pending(None, now)
            result.graded = self.grade(now=now)
            self.heartbeat("kalshi-15m", "paused", pause["text"], {},
                           now=now, ok=False)
            return result
        if self.is_stopped() or open_only:
            return self._poll_stopped(now, refresh_settled, result,
                                      started)
        last = fnum(self.farm.get_setting("trading_last_poll_ts", "")) or 0
        if 0 <= now - last < MIN_POLL_GAP:
            result.skipped = ("Skipped a duplicate live check: the last "
                              "one was under a minute ago, so no "
                              "requests were made.")
            result.graded = self.grade(now=now)
            return result
        self.farm.set_setting("trading_last_poll_ts", repr(float(now)))
        kalshi_paused = False
        cycle = self._cycle(started)
        result.readings = fetch_feeds(self.feed_getter, now=now)
        prices = [r.price for r in result.readings if r.ok]
        result.standin = statistics.median(prices) if prices else None
        result.errors += ["%s feed: %s" % (r.name, r.error)
                          for r in result.readings if r.error]
        try:
            market = self.client.open_market(now=now)
        except Exception as e:
            market = None
            kalshi_paused = bool(getattr(e, "rate_limited", False))
            result.errors.append("Market feed: %s: %s" % (type(e).__name__, e))
        if market:
            row = market_row(market, "recorded")
            cycle["checked"].add(row["ticker"])
            kalshi_paused = self._record_live_market(
                market, now, result) or kalshi_paused
            # Orders decided before this check meet this fresh book,
            # before any new decision below. That is the whole point:
            # no instant fill at the price that made the decision.
            at = max(now, result.orderbook["receipt_ts"]) \
                if result.orderbook else now
            # A 429 is not a fill verdict: open orders stay pending
            # through the pause; only already-closed windows end.
            result.executions = self._execute_pending(
                result.orderbook, at,
                ticker=None if kalshi_paused else row["ticker"])
        elif not result.errors:
            result.errors.append("Market feed returned no open 15-minute window")
        if not market:
            result.executions = self._execute_pending(None, now)
        result.graded = self.grade(now=now)
        # The edge rule, only if it was switched on and a setup is
        # picked. It waits for the setup's own entry timing, the same
        # minutes-left the backtest judged, then decides once per
        # window on the first poll at or after that moment. The
        # fake order then waits for the next check's real order book.
        self.heartbeat(
            "kalshi-15m",
            "ok" if result.snapshot and result.orderbook else
            "gap" if result.snapshot else "error",
            "; ".join(result.errors) or
            "15-minute Bitcoin prices and real book saved.",
            {"snapshot": bool(result.snapshot),
             "orderbook": bool(result.orderbook),
             "settled_seen": result.settled_seen},
            now=now, ok=bool(result.snapshot))
        if self.picks.enabled():
            # Dynamic hierarchy, same snapshot and book: no extra
            # Kalshi request, and the old single rule does not also trade.
            self.picks.on_poll(result, now)
        elif result.snapshot and result.market and \
                result.market["ticker"] in self._busy_kalshi():
            # New dynamic picks off never abandons one already in:
            # a pending main pick still meets this book, an open
            # one still gets its plan, and nothing new is judged.
            self.picks.process_kalshi(
                result.snapshot, result.market, result.orderbook, now,
                timeframe="15m", new_candidate=False)
        # The legacy edge engine is retired from the live path:
        # trading_auto starts nothing, whatever it says. Its saved
        # record stays read-only; new automatic entries come from
        # the pick chain and the pre-registered lanes, evidence-
        # sized, through their real gates.
        cycle["paused"] = kalshi_paused
        if not kalshi_paused:
            # Money waiting or working first, every minute, even
            # when the 15-minute feed itself glitched: a pending
            # 1-hour pick never waits for its broad lane again.
            result.priority = self._priority_kalshi(
                now, result.snapshot
                or self._readings_snapshot(result, now), cycle)
            if result.priority.get("error"):
                result.errors.append(result.priority["error"])
        if refresh_settled and not kalshi_paused and not cycle["paused"] and self._settled_due(now):
            self.farm.set_setting("trading_last_settled_check",
                                  repr(float(now)))
            try:
                with self._kalshi_lane("priority"):
                    rows = self.client.markets("settled", limit=12).get("markets") or []
                for m in rows:
                    self.upsert_window(market_row(m, "backfilled"))
                result.settled_seen = len(rows)
            except Exception as e:
                kalshi_paused = bool(getattr(e, "rate_limited", False))
                result.errors.append("Settlement check: %s: %s"
                                     % (type(e).__name__, e))
        cycle["paused"] = cycle["paused"] or kalshi_paused
        result.graded = self.grade(now=now)
        if not cycle["paused"]:
            # No open 15-minute window (Kalshi maintenance, seen
            # live 2026-12-17 ~03:00 EST) must not starve the
            # broad lanes: they keep their own pace and reserves,
            # and the fresh BTC readings stand in for the missing
            # main snapshot, exactly as the priority lane does.
            # The broad lanes run on their reserves even while new
            # capital entries are held or shadow-only: their real
            # books are the evidence that can ever lift a hold, and
            # the pick chain's own gates decide capital. Bounded
            # books and tracked-only settled calls, not a catalog
            # snapshot habit, are what keep this honest.
            # Fast first: a 5-minute market goes stale while the
            # longer page is being read, never the other way round.
            # Each broad lane keeps its own pace, yields a crowded
            # minute with its due time untouched, may start late
            # when long overdue, and never re-fetches a book this
            # cycle already checked.
            broad_snap = result.snapshot or self._readings_snapshot(
                result, now)
            result.fast = self.scout_fast_kalshi(now, broad_snap,
                                                 cycle=cycle)
            if result.fast.get("error"):
                result.errors.append(result.fast["error"])
            result.scout = self.scout_kalshi(now, broad_snap,
                                             cycle=cycle)
            result.scout["fast"] = result.fast
            if result.scout.get("error"):
                result.errors.append(result.scout["error"])
        return result

    def backfill(self, progress=None, max_windows=None, since=None):
        """The settled-windows step of a history download.

        Paced pages, only the amount asked for. On its own this is
        targets and results; download_history adds the real
        in-window prices, and that is what every button runs.
        """
        if self.is_stopped():
            return {"windows": 0, "pages": 0, "tickers": [],
                    "earliest": None, "latest": None, "stopped": True,
                    "reason": STOP_TEXT + " History downloads wait "
                    "until you resume; saved history can still be tested."}
        total = pages = 0
        earliest = latest = None
        tickers = []
        for rows in self.client.settled_pages(max_windows=max_windows,
                                              min_close_ts=since):
            self._raise_if_stopped("The history download")
            pages += 1
            for m in rows:
                row = market_row(m, "backfilled")
                if since is not None and (row["close_ts"] or 0) < since:
                    continue
                if max_windows is not None and total >= max_windows:
                    break
                if self.upsert_window(row, commit=False):
                    total += 1
                    tickers.append(row["ticker"])
                    c = row["close_ts"]
                    if c:
                        earliest = c if earliest is None else min(earliest, c)
                        latest = c if latest is None else max(latest, c)
            with self.farm.lock:
                self.farm.db.commit()
            if progress:
                progress("Step 1 of 3: %d settled windows found so far. "
                         "A window is one 15-minute Up or Down market."
                         % total, None, None)
        self.audit("backfill", "Downloaded %d settled windows in %d pages."
                   % (total, pages))
        self.grade()
        return {"windows": total, "pages": pages, "tickers": tickers,
                "earliest": earliest, "latest": latest}

    def _historical_rows(self, window, candles, btc_closes):
        """Candle closes become snapshots. Nothing is invented.

        A candle's Yes bid and ask closes are stamped at its end, the
        No side is their complement (checked live: Yes ask 65c with
        No bid 35c), and the BTC price is the Coinbase 1-minute close
        for that same minute. Degenerate 0 or 1 quotes, crossed
        quotes and minutes with no BTC close are skipped and counted.
        """
        rows, skipped = [], {"degenerate": 0, "no_btc": 0}
        seen = set()
        for candle in sorted(candles, key=lambda c: c.get("end_period_ts") or 0):
            ts = fnum(candle.get("end_period_ts"))
            if ts is None or ts in seen:
                continue
            seen.add(ts)
            if not (window["open_ts"] < ts <= window["close_ts"]):
                continue
            yes_bid = candle_close(candle, "yes_bid")
            yes_ask = candle_close(candle, "yes_ask")
            if (yes_bid is None or yes_ask is None
                    or not 0 < yes_bid < 1 or not 0 < yes_ask < 1
                    or yes_bid > yes_ask):
                skipped["degenerate"] += 1
                continue
            btc = btc_closes.get(int(ts))
            if not btc:
                skipped["no_btc"] += 1
                continue
            last = candle_close(candle, "price")
            rows.append({
                "ticker": window["ticker"], "ts": ts, "standin": btc,
                "coinbase": btc, "kraken": None, "bitstamp": None,
                "feeds_json": json.dumps([{
                    "name": "Coinbase historical", "price": btc,
                    "source_ts": ts, "fetched_ts": time.time(),
                    "error": ""}]),
                "yes_bid": yes_bid, "yes_ask": yes_ask,
                "no_bid": round(1 - yes_ask, 4),
                "no_ask": round(1 - yes_bid, 4),
                "last_price": last if last is not None and 0 < last < 1 else None,
                "seconds_left": window["close_ts"] - ts,
                "source": "historical"})
        return rows, skipped

    # -- automated 15-minute history: small, ledgered, resumable -------
    def _history_15m_enqueue(self, now):
        rows = self.farm.q(
            "SELECT w.ticker, EXISTS(SELECT 1 FROM kalshi_snapshots s "
            "WHERE s.ticker=w.ticker AND s.source='historical') has "
            "FROM kalshi_windows w WHERE w.ticker LIKE ? "
            "AND w.result IN ('yes','no') AND w.open_ts IS NOT NULL "
            "AND w.close_ts-w.open_ts BETWEEN 840 AND 960 "
            "AND w.ticker NOT IN "
            "(SELECT ticker FROM kalshi_history_15m_windows) "
            "ORDER BY w.close_ts DESC LIMIT 500", (SERIES + "%",))
        for r in rows:
            self.farm.ex(
                "INSERT OR IGNORE INTO kalshi_history_15m_windows"
                "(ticker,state,updated,detail) VALUES(?,?,?,?)",
                (r["ticker"], "done" if r["has"] else "pending", now,
                 "already had historical prices" if r["has"] else ""))
        return len(rows)

    def _history_15m_save_window(self, ticker, state, now, detail="",
                                 snapshots=None):
        self.farm.ex(
            "UPDATE kalshi_history_15m_windows SET state=?,"
            "attempts=attempts+1,updated=?,detail=?,"
            "snapshots=COALESCE(?,snapshots) WHERE ticker=?",
            (state, now, detail, snapshots, ticker))

    def _history_15m_store(self, window, candles, btc, now, where):
        rows, skipped = self._historical_rows(window, candles, btc)
        if not rows:
            detail = ("Unreconstructable from public data already "
                      "supported here (%s): %d candle(s), %d "
                      "degenerate, %d without a Coinbase minute "
                      "close. No book or price was invented."
                      % (where, len(candles or []), skipped["degenerate"],
                         skipped["no_btc"]))
            self._history_15m_save_window(
                window["ticker"], "unreconstructable", now, detail, 0)
            self.record_data_gap(
                "kalshi-history-15m", "unreconstructable", now=now,
                expected_ts=window["close_ts"], expected=window["ticker"],
                got="no usable in-window prices", detail=detail)
            return 0
        cols = ["ticker", "ts", "standin", "coinbase", "kraken",
                "bitstamp", "feeds_json", "yes_bid", "yes_ask", "no_bid",
                "no_ask", "last_price", "seconds_left", "source"]
        with self.farm.lock:
            self.farm.db.executemany(
                "INSERT OR IGNORE INTO kalshi_snapshots(%s) VALUES(%s)"
                % (",".join(cols), ",".join("?" * len(cols))),
                [[r[c] for c in cols] for r in rows])
            self.farm.db.commit()
        self._history_15m_save_window(
            window["ticker"], "done", now,
            "%s 1-minute Yes/No candle closes; historical order-book "
            "depth is not served and was not invented" % where, len(rows))
        self._evidence_cache = None
        return len(rows)

    def history_15m_slice(self, now=None,
                          max_kalshi_requests=HISTORY_15M_REQUESTS_PER_SLICE,
                          budget_seconds=20):
        """At most two Kalshi requests of 15m history, background lane.

        Known settled windows missing prices first (one batch candle
        request for up to 20 nearby windows), a one-window historical
        fallback only with two requests reserved (live + archived
        endpoints), then one settled page of a saved one-day segment
        with its cursor. Horizon is setting
        ``trading_history_15m_days`` (default 30, clamped 1-365);
        ``trading_history_15m_auto=0`` turns it off. This never calls
        the manual unbounded download_history. Pending/open Kalshi
        trades, a 429 pause, Emergency Stop or no ledger room make
        zero requests. Empty/degenerate public data is labelled
        unreconstructable, never retried forever or invented."""
        now = time.time() if now is None else now
        out = {"kalshi_requests": 0, "windows_done": 0, "snapshots": 0,
               "pages": 0, "windows_found": 0, "unreconstructable": 0,
               "paused": False, "budget": False, "skipped": False,
               "up_to_date": False, "error": "", "detail": ""}
        if self.farm.get_setting("trading_history_15m_auto") == "0":
            out.update(skipped=True, detail="15-minute history is off.")
            return out
        if self.is_stopped():
            out.update(skipped=True, detail=STOP_TEXT)
            return out
        pause = self.rate_limit_state(now)
        if pause["paused"]:
            out.update(paused=True, detail=pause["text"])
            self.record_data_gap(
                "kalshi-history-15m", "429", now=now,
                expected_ts=int(now // 600) * 600,
                expected="history slice", got="paused",
                detail=pause["text"])
            return out
        if self._busy_kalshi():
            out.update(skipped=True, detail=(
                "A Kalshi trade is pending or open, so history "
                "yields its background budget to it."))
            self.record_data_gap(
                "kalshi-history-15m", "budget", now=now,
                expected_ts=int(now // 600) * 600,
                expected="history slice", got="yielded to open trade",
                detail=out["detail"])
            return out
        left = max(0, int(max_kalshi_requests))
        deadline = self._monotonic() + max(0.0, float(budget_seconds))
        getter = getattr(self.client, "getter", None)

        def spend(cost=1):
            nonlocal left
            if left < cost or self._monotonic() >= deadline:
                return False
            if isinstance(getter, RateLimitedGetter) \
                    and getter.kalshi_budget_room("history") < cost:
                out["budget"] = True
                self.record_data_gap(
                    "kalshi-history-15m", "budget", now=now,
                    expected_ts=int(now // 600) * 600,
                    expected="history slice", got="no ledger room",
                    detail="History surplus pool: 2/45s, 4/10m, "
                           "16/h, zero reserve; main, priority, 5m and "
                           "longer reserves untouched.")
                return False
            left -= cost
            out["kalshi_requests"] += cost
            return True

        try:
            with self._kalshi_lane("history"):
                while left and self._monotonic() < deadline:
                    self._history_15m_enqueue(now)
                    fallback = self.farm.one(
                        "SELECT w.* FROM kalshi_history_15m_windows q "
                        "JOIN kalshi_windows w ON w.ticker=q.ticker "
                        "WHERE q.state='fallback' "
                        "ORDER BY w.close_ts DESC LIMIT 1")
                    pending = self.farm.q(
                        "SELECT w.* FROM kalshi_history_15m_windows q "
                        "JOIN kalshi_windows w ON w.ticker=q.ticker "
                        "WHERE q.state='pending' "
                        "ORDER BY w.close_ts DESC LIMIT 60")
                    if fallback and left >= 2:
                        if not spend(2):
                            break
                        candles, where = self.client.candlesticks(
                            fallback["ticker"], fallback["open_ts"],
                            fallback["close_ts"])
                        btc = self.history.btc_closes(
                            fallback["open_ts"], fallback["close_ts"])
                        n = self._history_15m_store(
                            fallback, candles, btc, now, where)
                        out["snapshots"] += n
                        out["windows_done" if n else
                            "unreconstructable"] += 1
                        continue
                    if pending:
                        first = pending[0]
                        batch = [w for w in pending
                                 if first["close_ts"] - w["close_ts"]
                                 <= 6 * 3600][:HISTORY_15M_BATCH_WINDOWS]
                        batch.sort(key=lambda w: w["close_ts"])
                        if not spend(1):
                            break
                        fetched = self.client.candlesticks_batch(batch) \
                            if hasattr(self.client, "candlesticks_batch") \
                            else {}
                        btc = self.history.btc_closes(
                            batch[0]["open_ts"], batch[-1]["close_ts"])
                        for w in batch:
                            candles = fetched.get(w["ticker"]) or []
                            if not candles:
                                self._history_15m_save_window(
                                    w["ticker"], "fallback", now,
                                    "batch served no candles; archived "
                                    "fallback queued")
                                continue
                            n = self._history_15m_store(
                                w, candles, btc, now, "batch")
                            out["snapshots"] += n
                            out["windows_done" if n else
                                "unreconstructable"] += 1
                        continue
                    if fallback:
                        break   # one left cannot reserve live+archived
                    if not self._history_15m_discover(now, out, spend):
                        break
        except PublicDataError as e:
            out["paused"] = bool(e.rate_limited)
            out["budget"] = bool(e.budget)
            out["error"] = "" if (e.rate_limited or e.budget) else str(e)
            out["detail"] = str(e)
            self.record_data_gap(
                "kalshi-history-15m",
                "429" if e.rate_limited else "budget" if e.budget
                else "error", now=now, expected_ts=now,
                expected="history slice", got="stopped", detail=str(e))
        except Exception as e:
            out["error"] = out["detail"] = (
                "15-minute history stopped (%s: %s). Finished windows "
                "and the cursor are saved; a later slice resumes."
                % (type(e).__name__, e))
        if not out["detail"]:
            out["detail"] = (
                "15-minute history: %d window(s), %d minute prices, "
                "%d page(s), %d unreconstructable, in %d background "
                "Kalshi request(s).%s"
                % (out["windows_done"], out["snapshots"], out["pages"],
                   out["unreconstructable"], out["kalshi_requests"],
                   " Up to date back to the horizon."
                   if out["up_to_date"] else ""))
        return out

    def _history_15m_discover(self, now, out, spend):
        state = self.farm.one(
            "SELECT * FROM kalshi_history_15m_state WHERE id=1") or {}
        days = min(365.0, max(1.0, fnum(self.farm.get_setting(
            "trading_history_15m_days", "")) or 30.0))
        horizon = now - days * 86400
        if state.get("segment_start") is None:
            covered_start, covered_end = (state.get("covered_start"),
                                          state.get("covered_end"))
            if covered_end is not None and now - covered_end >= 3600:
                start = covered_end
                end = min(now, covered_end + HISTORY_15M_SEGMENT_SECONDS)
            elif covered_start is None:
                start, end = now - HISTORY_15M_SEGMENT_SECONDS, now
            elif covered_start > horizon:
                start = max(horizon,
                            covered_start - HISTORY_15M_SEGMENT_SECONDS)
                end = covered_start
            else:
                out["up_to_date"] = True
                return False
            state = dict(state, segment_start=start, segment_end=end,
                         cursor="")
            self._history_15m_save_state(state, now)
        if not spend(1):
            return False
        data = self.client.markets_series(
            SERIES, "settled", limit=HISTORY_15M_PAGE_LIMIT,
            cursor=state.get("cursor") or "",
            min_close_ts=state["segment_start"],
            max_close_ts=state["segment_end"])
        out["pages"] += 1
        rows = (data or {}).get("markets") or []
        for m in rows:
            row = market_row(m, "backfilled")
            if row.get("ticker") and self.upsert_window(row):
                out["windows_found"] += 1
        self._history_15m_enqueue(now)
        cursor = (data or {}).get("cursor") or ""
        if cursor and cursor == (state.get("cursor") or ""):
            self.record_data_gap(
                "kalshi-history-15m", "error", now=now,
                expected_ts=state["segment_end"],
                expected="settled cursor", got="repeated cursor",
                detail="Segment closed rather than asked for forever.")
            cursor = ""
        if cursor:
            state["cursor"] = cursor
        else:
            if not rows:
                detail = ("Settled list served no 15-minute windows "
                          "for this segment; the archived list is not "
                          "supported by the existing code, so it is "
                          "labelled unreconstructable, not invented.")
                out["unreconstructable"] += 1
                self.record_data_gap(
                    "kalshi-history-15m", "unreconstructable", now=now,
                    expected_ts=state["segment_end"],
                    expected="settled segment %s..%s"
                    % (iso(state["segment_start"]),
                       iso(state["segment_end"])),
                    got="no windows", detail=detail)
            starts = [x for x in (state.get("covered_start"),
                                  state["segment_start"]) if x is not None]
            ends = [x for x in (state.get("covered_end"),
                                state["segment_end"]) if x is not None]
            state.update(covered_start=min(starts), covered_end=max(ends),
                         segment_start=None, segment_end=None, cursor="")
        self._history_15m_save_state(state, now)
        return True

    def _history_15m_save_state(self, state, now):
        cols = ("covered_start", "covered_end", "segment_start",
                "segment_end", "cursor")
        self.farm.ex(
            "INSERT OR REPLACE INTO kalshi_history_15m_state"
            "(id,%s,updated,detail) VALUES(1,%s,?,?)"
            % (",".join(cols), ",".join("?" * len(cols))),
            [state.get(c) for c in cols] + [now, state.get("detail") or ""])

    def download_history(self, days=None, windows=None, progress=None,
                         now=None):
        with self._kalshi_lane("download"):
            return self._download_history(days, windows, progress, now)

    def _download_history(self, days=None, windows=None, progress=None,
                          now=None):
        """History that works on day one, and resumes.

        Settled windows plus their real 1-minute in-window Yes and No
        prices, lined up with Coinbase BTC 1-minute closes. The BTC
        price here is a historical stand-in from one feed; live
        recording uses the median of three feeds, and settlement is
        the official 60-second average either way.

        A window that already has historical prices is never
        downloaded again, each window is saved whole before the next
        is asked for, and a feed problem stops the download with a
        plain resume message instead of losing the work.
        """
        now = time.time() if now is None else now
        if (days is None) == (windows is None):
            raise ValueError("Pick one amount: days of history, or a "
                             "number of windows.")
        if days is not None and (fnum(days) is None or float(days) <= 0):
            raise ValueError("Days must be a number above zero. "
                             "Example: 3 gets about 288 windows.")
        if windows is not None and (fnum(windows) is None
                                    or int(windows) <= 0):
            raise ValueError("Windows must be a whole number above zero.")
        started = time.monotonic()
        getter = getattr(self.client, "getter", None)
        before = json.loads(json.dumps(getter.stats)) \
            if isinstance(getter, RateLimitedGetter) else None
        result = {"settled": 0, "pages": 0, "asked_windows": 0,
                  "already_had": 0, "downloaded_windows": 0,
                  "snapshots": 0, "empty_windows": 0,
                  "historical_endpoint": 0, "degenerate": 0, "no_btc": 0,
                  "error": "", "days": days, "windows_asked": windows}

        def say(text, done=None, total=None):
            if progress:
                progress(text, done, total)

        if self.is_stopped():
            result["stopped"] = True
            result["error"] = (STOP_TEXT + " History downloads wait "
                               "until you resume; saved history can "
                               "still be tested.")
            return self._finish_download(result, started, before, say)
        old_on_wait = getattr(getter, "on_wait", None)
        if isinstance(getter, RateLimitedGetter):
            getter.on_wait = lambda text: say(text)
        try:
            since = now - float(days) * 86400 if days is not None else None
            settled = self.backfill(
                progress=say,
                max_windows=int(windows) if windows is not None else None,
                since=since)
            result["settled"], result["pages"] = (settled["windows"],
                                                  settled["pages"])
            targets = [self.window(t) for t in settled["tickers"]]
            targets = [w for w in targets if w and w["result"] in ("yes", "no")
                       and w["open_ts"] and w["close_ts"]]
            targets.sort(key=lambda w: w["close_ts"])
            result["asked_windows"] = len(targets)
            have = {r["ticker"] for r in self.farm.q(
                "SELECT DISTINCT ticker FROM kalshi_snapshots "
                "WHERE source='historical'")}
            missing = [w for w in targets if w["ticker"] not in have]
            result["already_had"] = len(targets) - len(missing)
            if not missing:
                say("Done. Every one of the %d windows asked for already "
                    "has its in-window prices, so nothing was downloaded "
                    "again." % len(targets), 1, 1)
                return self._finish_download(result, started, before, say)
            # BTC closes only for the stretches actually missing.
            say("Step 2 of 3: BTC 1-minute closes for %d windows. "
                "%d already saved and skipped."
                % (len(missing), result["already_had"]))
            btc = {}
            groups = [[missing[0]]]
            for w in missing[1:]:
                if w["open_ts"] - groups[-1][-1]["close_ts"] > 3600:
                    groups.append([w])
                else:
                    groups[-1].append(w)
            for group in groups:
                self._raise_if_stopped("The history download")
                btc.update(self.client.coinbase_closes(
                    group[0]["open_ts"], group[-1]["close_ts"],
                    progress=lambda n: say(
                        "Step 2 of 3: %d BTC 1-minute closes saved in "
                        "memory for this download." % (len(btc) + n))))
            cols = ["ticker", "ts", "standin", "coinbase", "kraken",
                    "bitstamp", "feeds_json", "yes_bid", "yes_ask",
                    "no_bid", "no_ask", "last_price", "seconds_left",
                    "source"]
            # Batches sized to the feed's own period cap, each window
            # still saved whole before the next batch is asked for.
            batches, batch = [], []
            for w in missing:
                trial = batch + [w]
                span = (max(x["close_ts"] for x in trial)
                        - min(x["open_ts"] for x in trial)) / 60.0
                if batch and (len(trial) > 20 or span * len(trial) > 9000):
                    batches.append(batch); batch = [w]
                else:
                    batch = trial
            if batch:
                batches.append(batch)
            result["batches"] = len(batches)
            done = 0
            for batch in batches:
                self._raise_if_stopped("The history download")
                fetched = self.client.candlesticks_batch(batch) \
                    if hasattr(self.client, "candlesticks_batch") else {}
                for w in batch:
                    candles, where = fetched.get(w["ticker"]) or [], "batch"
                    if not candles:
                        candles, where = self.client.candlesticks(
                            w["ticker"], w["open_ts"], w["close_ts"])
                    if where == "historical":
                        result["historical_endpoint"] += 1
                    rows, skipped = self._historical_rows(w, candles, btc)
                    result["degenerate"] += skipped["degenerate"]
                    result["no_btc"] += skipped["no_btc"]
                    if rows:
                        with self.farm.lock:
                            self.farm.db.executemany(
                                "INSERT OR IGNORE INTO kalshi_snapshots(%s) "
                                "VALUES(%s)" % (",".join(cols),
                                                ",".join("?" * len(cols))),
                                [[r[c] for c in cols] for r in rows])
                            self.farm.db.commit()
                        result["downloaded_windows"] += 1
                        result["snapshots"] += len(rows)
                    else:
                        result["empty_windows"] += 1
                    done += 1
                say("Step 3 of 3: in-window prices, %d of %d windows. "
                    "Batched and paced slowly on purpose, so the "
                    "public feed is not hammered; you can leave "
                    "this running."
                    % (done, len(missing)), done, len(missing))
        except Exception as e:
            # Never die without a resume path: each finished window is
            # already saved whole, and the same button skips them.
            result["error"] = str(e) if isinstance(e, PublicDataError) else (
                "The download stopped (%s: %s). Everything finished is "
                "saved. Press the same button again and it resumes "
                "without re-downloading a window."
                % (type(e).__name__, e))
        finally:
            if isinstance(getter, RateLimitedGetter):
                getter.on_wait = old_on_wait
        return self._finish_download(result, started, before, say)

    def _finish_download(self, result, started, before, say):
        result["seconds"] = round(time.monotonic() - started, 1)
        getter = getattr(self.client, "getter", None)
        result["requests"], result["rate_limited"] = {}, 0
        if before is not None and isinstance(getter, RateLimitedGetter):
            for host, n in getter.stats["requests"].items():
                if n - before["requests"].get(host, 0):
                    result["requests"][host] = n - before["requests"].get(host, 0)
            result["rate_limited"] = (getter.stats["rate_limited"]
                                      - before["rate_limited"])
            result["waited_seconds"] = round(
                getter.stats["waited_seconds"] - before["waited_seconds"], 1)
        self._evidence_cache = None
        # A download can correct a saved window without moving the
        # history counts, so the saved evidence goes with it.
        self.farm.set_setting("trading_setup_evidence_cache", "")
        counts = self.counts()
        result["historical_windows"] = counts["historical_windows"]
        result["historical_snapshots"] = counts["historical_snapshots"]
        text = result["error"] or (
            "History ready: %d windows now have real 1-minute "
            "in-window prices (%d prices). Next: pick a setup and see "
            "how it would have done, fees counted."
            % (counts["historical_windows"], counts["historical_snapshots"]))
        result["text"] = text
        self.audit("history", text, {k: v for k, v in result.items()
                                     if k != "text"})
        say(text, 1, 1)
        return result

    def scoreboard(self):
        settled = self.windows(settled_only=True)
        up = sum(1 for w in settled if w["result"] == "yes")
        closes = {w["ticker"]: w["close_ts"] for w in settled}
        last = {}
        for snap in self.snapshots():
            c = closes.get(snap["ticker"])
            if snap["standin"] is not None and (c is None or snap["ts"] <= c + 1):
                last[snap["ticker"]] = snap
        checked = agreed = 0
        missed = set()
        for w in settled:
            s = last.get(w["ticker"])
            if not s or w["target"] is None:
                continue
            checked += 1
            if (s["standin"] >= w["target"]) == (w["result"] == "yes"):
                agreed += 1
            else:
                missed.add(w["ticker"])
        return {"windows": len(settled), "up": up, "down": len(settled) - up,
                "up_pct": (100.0 * up / len(settled)) if settled else None,
                "checked": checked, "agreed": agreed, "missed": missed}

    # -- backtest: real history, fees counted, no lookahead ---------------
    def _backtest_data(self):
        """Settled 15-minute windows from downloaded history AND
        your own live record, one source a window.

        Historical rows win for a window that has them, because
        they are regular minute closes; a settled window only ever
        recorded live joins with its real poll times instead of
        being thrown away. Scout copies and longer or faster
        markets never join a 15-minute test. Volatility is one
        cleaned BTC series, historical closes first and live
        prices only in real gaps, as prefix sums so a decision can
        read the 24 hours up to itself and nothing after itself.
        Gaps over 5 minutes are dropped, never bridged."""
        windows = []
        for w in self.windows(settled_only=True, newest_first=False):
            if not w["close_ts"] or not w["target"]:
                continue
            if w.get("open_ts") and not 840 <= \
                    w["close_ts"] - w["open_ts"] <= 960:
                continue
            windows.append(w)
        eligible = {w["ticker"] for w in windows}
        grouped, all_rows = {}, []
        for snap in self.snapshots():
            if snap["ticker"] not in eligible \
                    or snap.get("source") not in ("live", "historical"):
                continue
            grouped.setdefault(snap["ticker"], {}).setdefault(
                snap["source"], []).append(snap)
            all_rows.append(snap)
        by_ticker, sources = {}, {}
        for ticker, by_source in grouped.items():
            source = "historical" if by_source.get("historical") else "live"
            rows, seen = [], set()
            for snap in sorted(by_source[source], key=lambda x: x["ts"]):
                if snap["ts"] not in seen:
                    seen.add(snap["ts"]); rows.append(snap)
            by_ticker[ticker], sources[ticker] = rows, source
        windows = [w for w in windows if by_ticker.get(w["ticker"])]
        series = clean_btc_snapshots(all_rows, prefer="historical")
        ends, sums, squares = [], [0.0], [0.0]
        for a, b in zip(series, series[1:]):
            dt = b["ts"] - a["ts"]
            if 0 < dt <= 300:
                r = math.log(b["standin"] / a["standin"]) / math.sqrt(dt)
                ends.append(b["ts"])
                sums.append(sums[-1] + r)
                squares.append(squares[-1] + r * r)
        return {"windows": windows, "snaps": by_ticker,
                "sources": sources, "ends": ends,
                "sums": sums, "squares": squares,
                "historical_windows": sum(
                    v == "historical" for v in sources.values()),
                "live_windows": sum(v == "live" for v in sources.values())}

    @staticmethod
    def _vol_at(data, ts):
        """Measured volatility from steps ending at or before ts."""
        hi = bisect.bisect_right(data["ends"], ts)
        lo = bisect.bisect_right(data["ends"], ts - 86400)
        n = hi - lo
        if n < 10:
            return None, n
        total = data["sums"][hi] - data["sums"][lo]
        square = data["squares"][hi] - data["squares"][lo]
        var = max(0.0, square / n - (total / n) ** 2)
        return math.sqrt(var), n

    def _decisions(self, data, cfg):
        """One judgment per window, from the decision moment only.

        Downloaded history decides on the exact minute close and
        is priced at the exact next minute. A live-recorded window
        decides on the first real poll at or after that moment --
        the same rule the live poll uses -- no more than 150
        seconds late, and is priced at the next real poll before
        close, no more than 180 seconds later. The actual poll
        time, not the wished-for minute, sets the time left. The
        price, BTC and volatility are all at or before the
        decision; the fill snapshot never informs it. Past order
        books do not exist here, so this is not fill proof.
        """
        out = []
        minutes = int(cfg["entry_minutes_left"])
        for w in data["windows"]:
            snaps = data["snaps"][w["ticker"]]
            source = (data.get("sources") or {}).get(
                w["ticker"], snaps[0].get("source") if snaps else None)
            at = w["close_ts"] - minutes * 60
            if source == "live":
                snap = next((x for x in snaps
                             if at <= x["ts"] <= at + 150
                             and x["ts"] < w["close_ts"]), None)
                if snap is None:
                    continue
                nxt = next((x for x in snaps
                            if snap["ts"] < x["ts"] <= snap["ts"] + 180
                            and x["ts"] < w["close_ts"]), None)
            else:
                snap = next((x for x in snaps if x["ts"] == at), None)
                if snap is None:
                    continue
                nxt = next((x for x in snaps if x["ts"] == at + 60), None)
                if nxt and at + 60 >= w["close_ts"]:
                    nxt = None
            decided = snap["ts"]
            left = w["close_ts"] - decided
            vol, n = self._vol_at(data, decided)
            prob = fair_probability(snap["standin"], w["target"],
                                    left, vol)
            if prob is None:
                continue
            best = None
            for side, chance, ask in (("yes", prob, snap.get("yes_ask")),
                                      ("no", 1 - prob, snap.get("no_ask"))):
                if ask is None or not 0 < ask < 1:
                    continue
                edge = (chance - ask
                        - taker_fee(cfg["contracts"], ask) / cfg["contracts"])
                if best is None or edge > best["edge"]:
                    best = {"side": side, "chance": chance, "ask": ask,
                            "edge": edge}
            if best is None:
                continue
            out.append({"window": w, "decision": snap, "next": nxt,
                        "source": source or "historical",
                        "seconds_left": left,
                        "prob_up": prob, "vol": vol, "vol_steps": n, **best})
        return out

    @staticmethod
    def _simulate(decisions, cfg):
        """Paper money through judged windows, in time order.

        Edge below the bar means sit in cash. A downloaded trade is
        priced only at the exact decision+60s ask, a live-recorded
        one at its next real poll, both before close. That fill
        price must clear the same edge bar after fees as the live
        fake order does: a price that ran away in the minute is a
        no-fill, never a trade chased at any price. It pays the
        published taker fee, settles against the real result, and
        obeys an optional saved daily loss limit, available money
        and vault sweep as live paper. This is a price screen, not
        fill proof: no past depth is invented. Cash makes $0.
        """
        trades, skipped = [], {"below_edge": 0, "no_fill": 0,
                               "price_moved": 0, "daily_loss": 0,
                               "not_enough_money": 0}
        pnl = vault = fees = 0.0
        peak = equity = float(cfg["paper_money"])
        drawdown = 0.0
        by_day = {}
        for d in decisions:
            w = d["window"]
            if d["edge"] < cfg["min_edge_pct"] / 100.0:
                skipped["below_edge"] += 1
                continue
            day = local_datetime(w["close_ts"]).date()
            if cfg.get("daily_loss") is not None and by_day.get(day, 0.0) <= -cfg["daily_loss"]:
                skipped["daily_loss"] += 1
                continue
            fill = d["next"]
            if fill and fill["ts"] >= w["close_ts"]:
                fill = None
            elif fill and d.get("source") == "live":
                if not d["decision"]["ts"] < fill["ts"] \
                        <= d["decision"]["ts"] + 180:
                    fill = None
            elif fill and fill["ts"] != d["decision"]["ts"] + 60:
                fill = None
            ask = fill.get("yes_ask" if d["side"] == "yes" else "no_ask") \
                if fill else None
            if ask is None or not 0 < ask < 1:
                skipped["no_fill"] += 1
                continue
            fee = taker_fee(cfg["contracts"], ask)
            if d["chance"] - ask - fee / cfg["contracts"] \
                    < cfg["min_edge_pct"] / 100.0 - 1e-12:
                skipped["price_moved"] += 1
                continue
            if cfg["contracts"] * ask + fee > cfg["paper_money"] + pnl - vault:
                skipped["not_enough_money"] += 1
                continue
            won = w["result"] == d["side"]
            result = round((cfg["contracts"] if won else 0.0)
                           - cfg["contracts"] * ask - fee, 6)
            swept = round(result * cfg["vault_pct"] / 100.0, 6) \
                if result > 0 else 0.0
            pnl += result; vault += swept; fees += fee
            by_day[day] = by_day.get(day, 0.0) + result
            equity = cfg["paper_money"] + pnl
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            trades.append({
                "ticker": w["ticker"], "close_ts": w["close_ts"],
                "decision_ts": d["decision"]["ts"], "fill_ts": fill["ts"],
                "side": d["side"], "chance": d["chance"], "edge": d["edge"],
                "decision_ask": d["ask"], "fill_price": ask, "fee": fee,
                "result": w["result"], "won": won, "pnl": result,
                "vault": swept, "source": d.get("source", "historical"),
                "seconds_left": d.get("seconds_left"),
                "prob_up": d.get("prob_up")})
        wins = sum(1 for t in trades if t["won"])
        return {"windows": len(decisions), "trades": trades,
                "trade_count": len(trades), "wins": wins,
                "win_pct": 100.0 * wins / len(trades) if trades else None,
                "net": round(pnl, 6), "fees": round(fees, 6),
                "vault": round(vault, 6),
                "max_drawdown": round(drawdown, 6), "skipped": skipped}

    @staticmethod
    def _stretch_summary(decisions, sim):
        return {"windows": sim["windows"],
                "trade_count": sim["trade_count"], "wins": sim["wins"],
                "win_pct": sim["win_pct"], "net": sim["net"],
                "fees": sim["fees"], "vault": sim["vault"],
                "max_drawdown": sim["max_drawdown"],
                "skipped": sim["skipped"],
                "first_close": decisions[0]["window"]["close_ts"]
                if decisions else None,
                "last_close": decisions[-1]["window"]["close_ts"]
                if decisions else None}

    def _walk_forward(self, decisions, cfg, folds=4,
                      holdout_fraction=0.25):
        """Chronological stretches plus a last holdout, no fitting.

        The rule numbers never change here, so this does not claim
        a fitted model walked forward. It answers the honest
        question a fixed rule can answer: did it make money after
        fees in stretch after stretch, and in the last stretch
        held back from the earlier ones, or only in one lucky run?
        Each stretch starts with the same fake money."""
        decisions = list(decisions)
        n = len(decisions)
        if not n:
            return {"folds": [], "holdout": None, "earlier": None,
                    "positive_folds": 0, "traded_folds": 0,
                    "text": "No judged windows yet, so there is no "
                            "stretch-by-stretch record."}
        holdout_n = min(n - 1, max(1, round(n * holdout_fraction))) \
            if n >= 4 else 0
        earlier = decisions[:n - holdout_n] if holdout_n else decisions
        holdout = decisions[n - holdout_n:] if holdout_n else []
        count = max(1, min(int(folds), len(earlier)))
        rows = []
        for i in range(count):
            part = earlier[i * len(earlier) // count:
                           (i + 1) * len(earlier) // count]
            if part:
                rows.append(dict(
                    {"fold": i + 1},
                    **self._stretch_summary(
                        part, self._simulate(part, cfg))))
        held = (self._stretch_summary(holdout,
                                      self._simulate(holdout, cfg))
                if holdout else None)
        positive = sum(r["net"] > 0 for r in rows)
        traded = sum(bool(r["trade_count"]) for r in rows)
        text = ("%d earlier stretch(es) in time order: %d traded, "
                "%d ahead after fees. %s No rule was fitted to any "
                "stretch, and doing nothing made $0."
                % (len(rows), traded, positive,
                   "The last %d window(s) were held back: %d trades, "
                   "$%.2f after $%.2f fees."
                   % (held["windows"], held["trade_count"],
                      held["net"], held["fees"]) if held else
                   "Too few windows to hold any back."))
        return {"folds": rows, "holdout": held,
                "earlier": self._stretch_summary(
                    earlier, self._simulate(earlier, cfg)),
                "positive_folds": positive, "traded_folds": traded,
                "text": text}

    def walk_forward_summary(self, cfg=None, data=None, folds=4,
                             holdout_fraction=0.25):
        cfg = dict(cfg or self.settings())
        missing = [SETTING_FIELDS[k] for k in SETTING_FIELDS
                   if k != "daily_loss" and cfg.get(k) is None]
        if missing:
            raise ValueError(
                "No setup to test yet. Pick a named setup with one "
                "click, or fill in: " + ", ".join(missing) + ".")
        data = data or self._backtest_data()
        return self._walk_forward(self._decisions(data, cfg), cfg,
                                  folds, holdout_fraction)

    # -- calibration: said chance against what really happened --------
    def _snapshot_calibration(self):
        """Settled snapshot chances at stated times left, cached
        against the record so a minute poll never replays history
        just to correct one chance."""
        # Only what a settled snapshot chance can read: downloaded
        # snapshots, live snapshots of settled windows, and the
        # settled windows themselves. A new snapshot of the open
        # window arrives every minute and must never replay the
        # whole history just to correct one chance.
        key = self._calibration_state(True)[:2]
        cached = getattr(self, "_calibration_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        data, records = self._backtest_data(), []
        for minutes in COMPARE_TIMINGS:
            cfg = {"entry_minutes_left": minutes, "contracts": 1}
            for d in self._decisions(data, cfg):
                w = d["window"]
                records.append({
                    "source": "snapshots", "lane": "kalshi",
                    "market": "BTC", "timeframe": "15m",
                    "ticker": w["ticker"], "ts": d["decision"]["ts"],
                    "outcome_ts": w.get("settlement_ts") or w["close_ts"],
                    "seconds_left": d["seconds_left"],
                    "bucket": time_left_bucket(d["seconds_left"]),
                    "predicted_up": d["prob_up"],
                    "outcome_up": 1 if w["result"] == "yes" else 0})
        self._calibration_cache = (key, records)
        return records

    def _calibration_state(self, include_history):
        """Cheap identity of everything calibration can read.

        Settled windows (with their results and times), the
        snapshot rows history may replay, and the picks and paper
        trades whose windows have settled. A pick judged this
        minute or a snapshot of the open window is not in it, so
        the minute poll reuses the record it already built instead
        of rescanning it for every side of every market.
        """
        def row(sql):
            return tuple((self.farm.one(sql) or {}).values())
        snapshots = row(
            "SELECT (SELECT COUNT(*) FROM kalshi_snapshots "
            "WHERE source='historical'), "
            "(SELECT COALESCE(MAX(id),0) FROM kalshi_snapshots "
            "WHERE source='historical'), "
            "(SELECT COUNT(*) FROM kalshi_snapshots s "
            "JOIN kalshi_windows w ON w.ticker=s.ticker "
            "WHERE s.source='live' AND w.result IN ('yes','no'))") \
            if include_history else ()
        windows = row(
            "SELECT COUNT(*), COALESCE(SUM(result='yes'),0), "
            "COALESCE(SUM(close_ts),0), "
            "COALESCE(SUM(COALESCE(settlement_ts,0)),0) "
            "FROM kalshi_windows WHERE result IN ('yes','no')")
        picks = row(
            "SELECT COUNT(*), COALESCE(MAX(p.id),0), "
            "COALESCE(SUM(p.model_prob),0), "
            "COALESCE(SUM(COALESCE(p.outcome_ts,0)),0) "
            "FROM dynamic_picks p JOIN kalshi_windows w "
            "ON w.ticker=p.symbol WHERE p.lane='kalshi' "
            "AND p.model_prob IS NOT NULL "
            "AND w.result IN ('yes','no')") \
            if self._table_exists("dynamic_picks") else ()
        paper = row(
            "SELECT COUNT(*), COALESCE(MAX(p.id),0), "
            "COALESCE(SUM(COALESCE(p.model_prob,0)),0) "
            "FROM kalshi_paper p JOIN kalshi_windows w "
            "ON w.ticker=p.ticker "
            "WHERE w.result IN ('yes','no')")
        # Precomputed fast/longer chances are cheap rows, not a
        # replay, so they are in the identity (and the record)
        # whether or not the 15-minute snapshot replay is asked for.
        downloaded = row(
            "SELECT COUNT(*), COALESCE(SUM(predicted_up),0), "
            "COALESCE(SUM(outcome_ts),0), COALESCE(SUM(outcome_up),0) "
            "FROM kalshi_history_calibration") \
            if self._table_exists("kalshi_history_calibration") else ()
        return snapshots, windows, picks, paper, downloaded

    def calibration_records(self, now=None, include_history=True):
        """Settled chances known by now, built once per record.

        The built list carries every settled chance, future
        outcome times included; the no-lookahead cut is applied
        here on every call, so a cached list can never teach a
        pick something that was not known when it was judged.
        """
        now = time.time() if now is None else now
        include_history = bool(include_history)
        state = self._calibration_state(include_history)
        cache = getattr(self, "_calibration_records_cache", None)
        if cache is None:
            cache = self._calibration_records_cache = {}
        if (cache.get(include_history) or (None,))[0] != state:
            cache[include_history] = (
                state, self._build_calibration_records(include_history))
        rows = [dict(r) for r in cache[include_history][1]
                if r["outcome_ts"] <= now]
        # One row per market per time-left band, everywhere this
        # record is read: a window polled 15 times is one outcome,
        # not 15 proofs (audit: 215 rows, 21 markets).
        by = {}
        for r in rows:
            key = (r.get("ticker"), r.get("timeframe"), r.get("bucket"))
            if key not in by or (r.get("ts") or 0) >= (by[key].get("ts") or 0):
                by[key] = r
        return sorted(by.values(), key=lambda r: (r["ts"], r["source"]))

    def _build_calibration_records(self, include_history=True):
        """Every settled binary chance, whatever its outcome time.

        One orientation throughout: the chance of Up. A No pick's
        saved side chance is turned around before it joins, so an
        overconfident Up model is never used to push a No chance
        the wrong way. A pick teaches only after its window closed
        and its outcome time passed, which the caller cuts.
        Several times left in one window are correlated evidence,
        not independent proof, and the summary says so. The caller
        cuts this list at its own moment; nothing here knows it."""
        now = float("inf")
        records = []
        if include_history:
            records += [dict(r) for r in self._snapshot_calibration()
                        if r["ts"] < r["outcome_ts"] <= now]
        if self._table_exists("kalshi_history_calibration"):
            # Fast and longer lengths, precomputed by history.py at
            # download time: one chance per event per time-left
            # band, the live model on the decision minute's Coinbase
            # close. Reading them is cheap, so the minute poll gets
            # them too; include_history only gates the 15-minute
            # snapshot replay above.
            records += [{
                "source": "downloaded history", "lane": "kalshi",
                "market": "BTC", "timeframe": r["timeframe"],
                "ticker": r["ticker"], "ts": r["ts"],
                "outcome_ts": r["outcome_ts"],
                "seconds_left": r["seconds_left"], "bucket": r["bucket"],
                "predicted_up": r["predicted_up"],
                "outcome_up": r["outcome_up"]}
                for r in self.farm.q(
                    "SELECT * FROM kalshi_history_calibration")
                if r["ts"] < r["outcome_ts"]]
        windows = {w["ticker"]: w for w in self.windows(settled_only=True)}

        def label(duration):
            return {300: "5m", 900: "15m", 3600: "1h",
                    86400: "1d"}.get(int(duration or 0),
                                     timeframe_label(duration))

        def add(source, ticker, ts, side, chance, market, timeframe,
                seconds_left, outcome_ts):
            w = windows.get(ticker)
            if not w or chance is None or ts is None \
                    or not w.get("close_ts") or ts >= w["close_ts"]:
                return
            outcome_ts = outcome_ts or w.get("settlement_ts") \
                or w["close_ts"]
            if outcome_ts > now:
                return
            left = seconds_left if seconds_left is not None \
                else w["close_ts"] - ts
            records.append({
                "source": source, "lane": "kalshi",
                "market": str(market or "BTC").upper(),
                "timeframe": timeframe or label(
                    (w["close_ts"] or 0) - (w.get("open_ts") or 0)),
                "ticker": ticker, "ts": ts, "outcome_ts": outcome_ts,
                "seconds_left": left, "bucket": time_left_bucket(left),
                "predicted_up": chance if side == "yes" else 1 - chance,
                "outcome_up": 1 if w["result"] == "yes" else 0})

        if self._table_exists("dynamic_picks"):
            seen = set()
            for r in self.farm.q(
                    "SELECT * FROM dynamic_picks WHERE lane='kalshi' "
                    "AND model_prob IS NOT NULL ORDER BY created, id"):
                key = (r["symbol"], r["created"], r["side"])
                if key in seen:
                    continue
                seen.add(key)
                try:
                    numbers = json.loads(r.get("numbers") or "{}")
                except Exception:
                    numbers = {}
                if not isinstance(numbers, dict):
                    numbers = {}
                add("live picks", r["symbol"], r["created"], r["side"],
                    r["model_prob"], numbers.get("asset"),
                    numbers.get("timeframe"),
                    numbers.get("seconds_left"), r.get("outcome_ts"))
        for r in self.paper_trades():
            add("live paper", r["ticker"], r["entry_ts"], r["side"],
                r["model_prob"], "BTC", "15m", None, None)
        return sorted(records, key=lambda r: (r["ts"], r["source"]))

    @staticmethod
    def _calibration_group(records):
        n = len(records)
        if not n:
            return {"n": 0, "predicted": None, "actual": None,
                    "error": None, "brier": None}
        predicted = sum(r["predicted_up"] for r in records) / n
        actual = sum(r["outcome_up"] for r in records) / n
        return {"n": n, "predicted": round(predicted, 6),
                "actual": round(actual, 6),
                "error": round(predicted - actual, 6),
                "brier": round(sum(
                    (r["predicted_up"] - r["outcome_up"]) ** 2
                    for r in records) / n, 6)}

    def calibration_summary(self, now=None, include_history=True,
                            market=None, timeframe=None):
        records = [r for r in self.calibration_records(
            now, include_history)
            if (not market or r["market"] == str(market).upper())
            and (not timeframe or r["timeframe"] == timeframe)]
        groups = {}
        for r in records:
            groups.setdefault(
                (r["source"], r["market"], r["timeframe"], r["bucket"]),
                []).append(r)
        rows = [dict({"source": k[0], "market": k[1],
                      "timeframe": k[2], "bucket": k[3]},
                     **self._calibration_group(v))
                for k, v in sorted(groups.items())]
        return {"records": len(records), "groups": rows,
                "overall": self._calibration_group(records),
                "note": "Chance of Up against the real result, by "
                        "source, market, length and time left. "
                        "Several times in one window are correlated "
                        "evidence, not independent proof.",
                "text": "%d settled chance(s) checked in %d group(s). "
                        "A group with few chances changes little."
                        % (len(records), len(rows))}

    def calibrated_probability(self, prob, side="yes", market="BTC",
                               timeframe=None, seconds_left=None,
                               now=None, min_samples=20, lane="kalshi",
                               include_history=True,
                               same_timeframe_only=False):
        """Correct one side chance from the closest real record.

        The settled live record and the downloaded history of the
        same market, length and time left together, then the same
        length more broadly. The correction is shrunk by sample
        size; no usable record leaves the chance alone with a
        declared 8 percent uncertainty, never an invented edge.
        ``include_history=False`` (the minute poll) skips only the
        15-minute snapshot replay: fast and longer chances were
        precomputed at download time, so a fresh process reads
        cheap rows and never replays history to judge one pick.
        ``same_timeframe_only`` stops a longer market borrowing
        the 15-minute record as if it were its own.
        """
        if prob is None:
            return {"prob": None, "calibrated_prob": None,
                    "uncertainty": None, "n": 0, "error": None,
                    "source": "no chance to calibrate"}
        prob = max(0.0, min(1.0, float(prob)))
        bucket = time_left_bucket(seconds_left)
        if lane != "kalshi":
            return {"prob": prob, "calibrated_prob": prob,
                    "uncertainty": 0.08, "n": 0, "error": 0.0,
                    "bucket": bucket,
                    "source": "no binary calibration for this lane"}
        records = self.calibration_records(now, include_history)
        market = str(market or "BTC").upper()

        def pool(same_bucket=False, same_timeframe=True):
            # Live picks, downloaded fast/longer chances and settled
            # 15-minute snapshots together. Live paper rows stay out
            # of the close pools: a filled pick is already a live
            # pick, and counting it twice would flatter the sample.
            return [r for r in records
                    if r["market"] == market
                    and (not same_timeframe
                         or r["source"] in ("live picks",
                                            "downloaded history",
                                            "snapshots"))
                    and (not same_timeframe or not timeframe
                         or r["timeframe"] == timeframe)
                    and (not same_bucket or r["bucket"] == bucket)]

        def named(rows, where):
            have = [name for name in ("live picks",
                                      "downloaded history",
                                      "settled snapshots")
                    if any(r["source"] == ("snapshots" if name
                                           == "settled snapshots"
                                           else name) for r in rows)]
            return "%s, %s" % (" and ".join(have) or "no record", where)

        def one_per_market(rows):
            # 215 graded rows covered 21 markets in the audit: polls
            # of one window are one outcome. Keep the row closest to
            # the band's middle moment (the last in the band is the
            # deterministic, no-lookahead choice), one per market
            # per time-left band, and count MARKETS, not polls.
            by = {}
            for r in rows:
                key = r.get("ticker")
                # Prefer this time-left bucket, then latest known.
                score = (r.get("bucket") == bucket, r.get("ts") or 0)
                if key not in by or score >= by[key][0]:
                    by[key] = (score, r)
            return [v[1] for v in by.values()]
        up0 = prob if side == "yes" else 1 - prob
        band = int(min(9, max(0, up0 * 10)))
        def in_band(rows):
            return [r for r in rows if int(min(9, max(
                0, (r.get("predicted_up") or 0) * 10))) == band]
        close = one_per_market(in_band(pool(True)))
        banded = one_per_market(in_band(pool()))
        broad = one_per_market(pool())
        candidates = [
            (named(close, "same length, time left and %d-%d%% "
                   "probability band" % (band * 10, band * 10 + 10)), close),
            (named(banded, "same length and %d-%d%% probability "
                   "band" % (band * 10, band * 10 + 10)), banded),
            (named(broad, "same length"), broad),
            ("every settled chance for this market",
             one_per_market(pool(same_timeframe=False)))]
        if same_timeframe_only and timeframe:
            candidates = candidates[:-1]
        # A real downloaded record under the old 20-row gate used to
        # read as evidence_n 0 (34 history rows, none in a decision).
        # Prefer a full sample; otherwise the closest real sample
        # feeds the decision shrunk hard by its size, with its real
        # market count on the pick. Zero is still zero.
        name, chosen = next(
            ((k, v) for k, v in candidates if len(v) >= min_samples),
            next(((k, v) for k, v in candidates if v),
                 ("no past graded chances for this market yet", [])))
        group = self._calibration_group(chosen)
        n, error = group["n"], group["error"] or 0.0
        markets = len({r.get("ticker") for r in chosen})
        up = prob if side == "yes" else 1 - prob
        corrected = max(0.01, min(0.99, up - error * markets
                                  / (markets + 50.0))) if markets else up
        calibrated = corrected if side == "yes" else 1 - corrected
        # Mean error cannot see an over-big sigma (it cancels), and
        # a tiny correlated sample must never manufacture edge:
        # pick #409 got a 9-point boost from 34 rows over 7 hourly
        # events. Under 100 independent markets the correction may
        # only take confidence away, never add it to the side being
        # judged. The rebuilt shadow model uses no mean-error
        # calibration at all (shadow.py).
        if markets < 100:
            calibrated = min(calibrated, prob)
        uncertainty = 0.08 if not markets else min(0.15, math.sqrt(
            calibrated * (1 - calibrated) / (markets + 25))
            + abs(error) / 2)
        actual_side = None if group["actual"] is None else (
            group["actual"] if side == "yes" else 1 - group["actual"])
        return {"prob": prob, "calibrated_prob": round(calibrated, 6),
                "uncertainty": round(uncertainty, 4), "n": markets,
                "rows": n, "markets": markets,
                "past_similar_win_rate": None,  # banded detail owns similarity
                "past_predicted": group["predicted"],
                "error": round(error, 4), "brier": group["brier"],
                "bucket": bucket, "probability_band":
                "%d-%d%%" % (band * 10, band * 10 + 10),
                "before_probability": prob, "source": name,
                "text": "%s: %d settled chance(s), said %.1f%% Up, "
                        "really %.1f%%." % (
                            name, n, (group["predicted"] or 0) * 100,
                            (group["actual"] or 0) * 100) if n else name}

    def backtest(self, cfg=None, data=None):
        """A setup against the downloaded history, with the sample cut
        in time order into an earlier and a later half, each run fresh
        with the same paper money. A setup that only worked in the
        half it was picked from says so in its own numbers."""
        cfg = dict(cfg or self.settings())
        missing = [SETTING_FIELDS[k] for k in SETTING_FIELDS
                   if k != "daily_loss" and cfg.get(k) is None]
        if missing:
            raise ValueError(
                "No setup to test yet. Pick a named setup with one "
                "click, or fill in: " + ", ".join(missing) + ".")
        data = data or self._backtest_data()
        decisions = self._decisions(data, cfg)
        half = len(decisions) // 2
        out = self._simulate(decisions, cfg)
        out.update({
            "settings": {k: cfg.get(k) for k in SETTING_FIELDS},
            "history_windows": len(data["windows"]),
            "downloaded_windows": data.get("historical_windows", 0),
            "live_windows": data.get("live_windows", 0),
            "walk_forward": self._walk_forward(decisions, cfg),
            "earlier": self._simulate(decisions[:half], cfg),
            "later": self._simulate(decisions[half:], cfg),
            "split_ts": decisions[half]["window"]["close_ts"]
            if half < len(decisions) else None,
            "first_close": decisions[0]["window"]["close_ts"]
            if decisions else None,
            "last_close": decisions[-1]["window"]["close_ts"]
            if decisions else None,
            "cash_net": 0.0})
        out["status"] = self.evidence_status(out)
        return out

    @staticmethod
    def evidence_status(result):
        n, net = result["trade_count"], result["net"]
        if not result["windows"]:
            return "no history yet"
        if n < 30:
            return "too few trades to judge"
        if net <= 0:
            return "lost after fees; doing nothing made $0"
        if result["later"]["net"] <= 0:
            return "unproven: not ahead in the later half"
        if result["earlier"]["net"] <= 0:
            return "unproven: not ahead in the earlier half"
        return "ahead in both halves; evidence, not proof"

    def compare_setups(self, cfg=None, data=None):
        """The same money and size over a small stated grid: decide
        with %s minutes left, demand %s percent edge after fees.
        Picking the best row after seeing all of them flatters it,
        which is why every row carries its later half too.""" % (
            ", ".join(str(x) for x in COMPARE_TIMINGS),
            ", ".join(str(x) for x in COMPARE_EDGES_PCT))
        base = dict(cfg or self.settings())
        data = data or self._backtest_data()
        rows = []
        for minutes in COMPARE_TIMINGS:
            for edge in COMPARE_EDGES_PCT:
                rows.append(self.backtest(
                    dict(base, entry_minutes_left=minutes,
                         min_edge_pct=edge), data=data))
        return rows

    def setup_evidence(self):
        """Every named setup tested on the history on this computer.

        Cached against the record in memory AND saved, so screens
        stay cheap on 8 GB and a fresh recording process every
        minute does not replay every setup over the whole history
        just to calibrate one pick. The saved copy is read only
        when the history counts, the setup numbers and the
        backtest version all still match exactly; anything else
        is recomputed from the record, never trusted."""
        one = lambda q: self.farm.one(q)["c"]
        key = (one("SELECT COUNT(DISTINCT ticker) c FROM "
                   "kalshi_snapshots WHERE source='historical'"),
               one("SELECT COUNT(*) c FROM kalshi_snapshots "
                   "WHERE source='historical'"),
               one("SELECT COUNT(*) c FROM kalshi_snapshots s "
                   "JOIN kalshi_windows w ON w.ticker=s.ticker "
                   "WHERE s.source='live' "
                   "AND w.result IN ('yes','no')"),
               one("SELECT COUNT(*) c FROM kalshi_windows "
                   "WHERE result IN ('yes','no')"))
        if self._evidence_cache and self._evidence_cache[0] == key:
            return self._evidence_cache[1]
        if not key[0] and not key[2]:
            self._evidence_cache = (key, {})
            return {}
        fingerprint = hashlib.sha256(json.dumps(
            [EVIDENCE_CACHE_VERSION, SETUPS, list(SETTING_FIELDS)],
            sort_keys=True).encode()).hexdigest()[:16]
        try:
            saved = json.loads(self.farm.get_setting(
                "trading_setup_evidence_cache", "") or "{}")
        except ValueError:
            saved = {}
        evidence = saved.get("evidence") if isinstance(saved, dict) \
            else None
        if not (saved.get("key") == list(key)
                and saved.get("fingerprint") == fingerprint
                and isinstance(evidence, dict)
                and set(evidence) == {s["name"] for s in SETUPS}):
            data = self._backtest_data()
            evidence = {s["name"]: self.backtest(s, data=data)
                        for s in SETUPS}
            self.farm.set_setting("trading_setup_evidence_cache",
                                  json.dumps({"key": list(key),
                                              "fingerprint": fingerprint,
                                              "evidence": evidence}))
        self._evidence_cache = (key, evidence)
        return evidence

    def pick_setup(self, name):
        setup = next((s for s in SETUPS if s["name"] == name), None)
        if setup is None:
            raise ValueError("That setup does not exist.")
        self.save_settings({k: str(setup[k]) for k in SETTING_FIELDS
                            if k in setup})
        self.farm.set_setting("trading_daily_loss", "")
        self.farm.set_setting("trading_setup_name", name)
        self.audit("settings", "Setup picked with one click: %s. "
                   "Paper only, nothing was pre-picked." % name)
        return setup

    def setup_name(self):
        if any(v is None for k, v in self.settings().items()
               if k != "daily_loss"):
            return ""
        return self.farm.get_setting("trading_setup_name", "") \
            or "My own numbers"

    def next_step(self):
        """The one next click: how to do it and what it gets you."""
        counts = self.counts()
        if not counts["historical_windows"]:
            return {"key": "history", "button": "Get Real History",
                    "text": "Click Get Real History, then pick how "
                            "many days to download. You get each past "
                            "window's target, its minute-by-minute Yes "
                            "and No prices, and how it ended, so a rule "
                            "can be tested on what really happened."}
        if counts["historical_windows"] < 50:
            return {"key": "history", "button": "Get More History",
                    "text": "You have only %d past windows, too few to "
                            "tell luck from a rule that works. Click "
                            "Get More History and pick more days; "
                            "windows already saved are skipped."
                            % counts["historical_windows"]}
        if not self.setup_name():
            return {"key": "setup", "button": "Pick a Setup",
                    "text": "You have %d past windows to test on. "
                            "Click Pick a Setup and choose one rule; "
                            "each card shows what it would have made or "
                            "lost on your history, and nothing trades "
                            "yet." % counts["historical_windows"]}
        if not self.farm.get_setting("trading_last_backtest"):
            return {"key": "test", "button": "Test My Setup",
                    "text": "%s is picked. Click Test My Setup to "
                            "replay it over your past windows with fake "
                            "money and fees counted, so you see the "
                            "result before using it live."
                            % self.setup_name()}
        if self.farm.get_setting("trading_recording") != "1":
            return {"key": "live", "button": "Start Live Recording",
                    "text": "Your rule is tested. Click Start Live "
                            "Recording to save the current window's "
                            "prices every minute; recording alone "
                            "never trades."}
        return {"key": "paper", "button": "See Live and Paper",
                "text": "Prices are being saved every minute. "
                        "Click See Live and Paper to watch the current "
                        "window, or open Paper to turn your rule on "
                        "with fake money."}

    # -- proposer, Risk, paper execution, Grader ---------------------------
    def model_view(self, snapshot=None, window=None, now=None,
                   vol_lookback_seconds=86400, minimum_returns=10):
        """vol_lookback_seconds=3600 is the rebuilt trailing-1-hour
        option (the 24-hour window priced yesterday's regime at
        1.4-1.9x the last hour's volatility on the losing live
        picks); the caller states the lookback, nothing switches
        silently."""
        snapshot = snapshot or self.latest_snapshot()
        if not snapshot:
            return {"prob": None, "why": "No snapshot yet. Start recording."}
        window = window or self.window(snapshot["ticker"])
        if not window:
            return {"prob": None, "why": "No live window in the record."}
        at = snapshot["ts"]
        # One BTC series: live polls first, downloaded closes only
        # in real gaps, and never a scout market's copy of the same
        # price. The snapshot being judged joins once, by its time.
        scout = {r["ticker"] for r in self.farm.q(
            "SELECT ticker FROM scout_markets")}
        rows = [r for r in self.snapshots(
                    since=at - float(vol_lookback_seconds), until=at)
                if r["ticker"] not in scout]
        if snapshot.get("standin"):
            rows.append(dict(snapshot, source="live"))
        vol, n = realized_vol(rows, minimum_returns)
        if vol is None:
            return {"prob": None, "returns": n,
                    "vol_lookback_seconds": vol_lookback_seconds,
                    "why": "Not enough of your own snapshots yet to measure "
                           "volatility (%d price steps, %d needed)."
                           % (n, minimum_returns)}
        left = (window["close_ts"] - at) if window.get("close_ts") else None
        prob = fair_probability(snapshot["standin"], window["target"], left, vol)
        out = {"prob": prob, "vol": vol, "returns": n,
               "vol_lookback_seconds": vol_lookback_seconds,
               "seconds_left": left, "why": "" if prob is not None else
               "The window is closed or a price is missing."}
        if prob is not None:
            for side, p, ask in (("yes", prob, snapshot.get("yes_ask")),
                                 ("no", 1 - prob, snapshot.get("no_ask"))):
                out[side + "_edge"] = (p - ask - taker_fee(1, ask)) \
                    if ask is not None and 0 < ask < 1 else None
        return out

    def _refuse(self, reason, payload=None, ts=None):
        self.audit("risk_refusal", reason, payload, ts=ts)
        return {"ok": False, "reason": reason}

    def risk_check(self, window, snapshot, side, contracts, now,
                   edge=None, min_edge=None):
        """Risk disposes. Returns (True, fee) or (False, plain reason)."""
        if self.is_stopped():
            return False, ("New paper trades are stopped by you. "
                           + STOP_TEXT + " Resume first.")
        if not window or not snapshot:
            return False, "No live window and snapshot. Start recording first."
        if now - snapshot["ts"] > 90:
            return False, ("The snapshot is %d seconds old. Stale data "
                           "means stop; record a fresh one."
                           % int(now - snapshot["ts"]))
        if not window.get("close_ts") or window["close_ts"] <= now:
            return False, "That window is already closed."
        feeds = [snapshot.get(k) for k in ("coinbase", "kraken", "bitstamp")]
        feeds = [f for f in feeds if f]
        if snapshot.get("standin") is None or len(feeds) < 2:
            return False, "Fewer than two BTC feeds answered. Unknown means stop."
        try:
            sources = [f.get("source_ts") for f in
                       json.loads(snapshot.get("feeds_json") or "[]")]
        except Exception:
            sources = []
        if any(v and now - v > 180 for v in sources):
            return False, "A BTC feed timestamp is stale. Unknown means stop."
        if max(feeds) - min(feeds) > 0.01 * snapshot["standin"]:
            return False, "The BTC feeds disagree by more than 1 percent. Stop."
        ask = snapshot.get("yes_ask" if side == "yes" else "no_ask")
        if ask is None or not (0 < ask < 1):
            return False, "There is no live %s price." % side.title()
        if not contracts or contracts <= 0:
            return False, "Contracts must be a number you typed, above zero."
        if (any(t["ticker"] == window["ticker"] for t in self.paper_trades())
                or any(o["ticker"] == window["ticker"]
                       for o in self.paper_orders(state="pending"))):
            return False, "This window already has a paper entry. One per window."
        if min_edge is not None and (edge is None or edge < min_edge):
            return False, ("Edge after fees is %s, below your %s. No intent."
                           % ("unknown" if edge is None else "%.2f%%" % (edge * 100),
                              "%.2f%%" % (min_edge * 100)))
        s = self.settings()
        day = local_datetime(now).date()
        today = sum(t["pnl"] or 0 for t in self.paper_trades()
                    if t["state"] != "open" and t["exit_ts"]
                    and local_datetime(t["exit_ts"]).date() == day)
        if s["daily_loss"] is not None and today <= -s["daily_loss"]:
            return False, ("Daily paper loss limit hit: $%.2f today against "
                           "your $%.2f limit." % (today, s["daily_loss"]))
        fee = taker_fee(contracts, ask)
        cost = contracts * ask + fee
        available = self.balance()["available"]
        if available is None:
            return False, "Paper starting money is not typed yet."
        if cost > available:
            return False, ("Cost plus fee is $%.2f but only $%.2f paper "
                           "money is available. The vault is untouched."
                           % (cost, available))
        return True, fee

    def enter_paper(self, side, reason="your button", now=None,
                    window=None, snapshot=None, min_edge=None):
        now = time.time() if now is None else now
        if self.is_stopped():
            return self._refuse(
                "New paper trades are stopped by you. " + STOP_TEXT,
                ts=now)
        if entries_held(self.farm):
            return self._refuse(hold_reason(self.farm), ts=now)
        qualified, proof_why, _p = paper_capital_verdict(
            self.farm, kalshi_variant_id("BTC", "15m"), "kalshi", "15m")
        if not qualified:
            return self._refuse(proof_why, ts=now)
        missing = self.missing(auto=min_edge is not None)
        if missing:
            return self._refuse(
                "No setup picked yet, so there are no paper numbers. "
                "Open Trading Base, 2 Pick Setup, and pick a named "
                "setup with one click (or change the numbers "
                "yourself). Missing: " + ", ".join(missing) + ".",
                ts=now)
        snapshot = snapshot or self.latest_snapshot()
        window = window or (self.window(snapshot["ticker"]) if snapshot else None)
        s = self.settings()
        model = self.model_view(snapshot, window) if snapshot else {"prob": None}
        prob = model.get("prob")
        shown = None if prob is None else (prob if side == "yes" else 1 - prob)
        ask = snapshot.get("yes_ask" if side == "yes" else "no_ask") if snapshot else None
        edge = None
        if shown is not None and ask is not None and 0 < ask < 1:
            edge = shown - ask - taker_fee(s["contracts"], ask) / s["contracts"]
        self.audit("intent", "15-Minute Edge proposed paper %s, %s contracts "
                   "(%s)." % (side.title(), s["contracts"], reason),
                   {"ticker": window["ticker"] if window else None,
                    "side": side, "ask": ask, "edge": edge}, ts=now)
        ok, verdict = self.risk_check(window, snapshot, side, s["contracts"],
                                      now, edge=edge, min_edge=min_edge)
        if not ok:
            return self._refuse("Risk drone refused: " + verdict, ts=now)
        order_id = self.farm.ex(
            "INSERT INTO kalshi_paper_orders(book,ticker,side,requested,"
            "decision_ts,decision_ask,model_prob,edge,min_edge,reason,"
            "state) VALUES(?,?,?,?,?,?,?,?,?,?,'pending')",
            (BOOK, window["ticker"], side, s["contracts"], now, ask,
             shown, edge, min_edge, reason))
        text = ("Paper %s queued: %g contracts decided at %.1f cents, "
                "window %s. It meets the real order book at the next "
                "live check, so it may fill partly or not at all; "
                "recording must be on for that check. Local row only; "
                "no real order exists."
                % (side.title(), s["contracts"], ask * 100,
                   window["ticker"]))
        self.audit("paper_entry", text, {"order": order_id}, ts=now)
        self._transcript(text)
        return {"ok": True, "reason": text, "order_id": order_id,
                "pending": True}

    def run_edge_rule(self, now=None):
        """Retired. The old single edge rule was a second trading
        system with no proof gate; it enters nothing ever again,
        whatever trading_auto says. Its saved trades and orders
        stay readable, and open ones still grade."""
        now = time.time() if now is None else now
        return self._refuse(
            "The old edge rule is retired and enters nothing. "
            "New automatic paper entries come through the pick "
            "chain and the pre-registered lanes, evidence-sized "
            "and gated on fresh data and edge after fees. "
            "Recording and the saved record are untouched.",
            ts=now)

    def grade(self, now=None):
        now = time.time() if now is None else now
        graded = 0
        for t in self.paper_trades():
            if t["state"] != "open":
                continue
            w = self.window(t["ticker"])
            if not w or w["result"] not in ("yes", "no"):
                continue
            won = w["result"] == t["side"]
            pnl = round((t["contracts"] if won else 0.0)
                        - t["contracts"] * t["entry_price"]
                        - (t["entry_fee"] or 0), 6)
            vault_pct = self.settings()["vault_pct"] or 0
            vault = round(pnl * vault_pct / 100.0, 6) if pnl > 0 else 0.0
            self.farm.ex(
                "UPDATE kalshi_paper SET state='settled',exit_ts=?,"
                "exit_price=?,exit_fee=0,pnl=?,vault=? WHERE id=?",
                (w["settlement_ts"] or w["close_ts"], 1.0 if won else 0.0,
                 pnl, vault, t["id"]))
            text = ("Grader settled %s %s: window went %s, paper result "
                    "$%.2f after $%.4f fee%s." % (
                        t["ticker"], t["side"].title(),
                        "Up" if w["result"] == "yes" else "Down", pnl,
                        t["entry_fee"] or 0,
                        ", $%.2f swept to the untouched vault" % vault
                        if vault else ""))
            self.audit("grade", text, {"trade": t["id"], "pnl": pnl,
                                       "vault": vault}, ts=now)
            self._transcript(text)
            graded += 1
        if graded:
            self._write_record_memory()
        return graded

    # -- memory and Dreaming ------------------------------------------------
    def _ensure_memory(self):
        for rel in ("rules", "hive", "bases/trading", "bases/eyes",
                    "drones/risk", "transcripts", "dreams"):
            (self.memory / rel).mkdir(parents=True, exist_ok=True)
        try:
            from .dreaming import ensure_memory_scopes
            from .swarm import LEADS
            ensure_memory_scopes(self.memory, leads=list(LEADS))
        except Exception:
            pass
        rules = self.memory / "rules" / "trading-rules.md"
        if not rules.exists():
            self.write_memory(
                "rules/trading-rules.md",
                "# Trading rules (read-only to agents)\n\n"
                "- Paper only. No live orders, keys or accounts in this build.\n"
                "- Mix the hive, never the books.\n"
                "- Strategies propose; Risk disposes. Unknown means stop.\n"
                "- Nothing preselected. you types every amount and rule.\n"
                "- The vault is untouched. Dreaming only proposes.\n"
                "- No guaranteed profit. Fees are counted every time.\n",
                "Librarian Drone", "your trading invariants")
        playbook = self.memory / "bases" / "trading" / "playbook.md"
        if not playbook.exists():
            self.write_memory(
                "bases/trading/playbook.md",
                "# Trading base playbook\n\nNothing learned yet. Lessons "
                "land here only after you approves a Dreaming proposal.\n",
                "Librarian Drone", "empty playbook")

    def write_memory(self, rel, body, author, reason):
        path = self.memory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        m = re.search(r"^Version: (\d+)$", old, re.M)
        version = int(m.group(1)) + 1 if m else 1
        digest = hashlib.sha256(body.encode()).hexdigest()
        text = ("Version: %d\nAuthor: %s\nTime: %s\nReason: %s\n"
                "Body hash: %s\n\n%s" % (version, author, iso(time.time()),
                                         reason, digest, body))
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        self.farm.ex(
            "INSERT INTO trading_memory_versions(path,version,hash,author,"
            "created,reason) VALUES(?,?,?,?,?,?)",
            (rel, version, digest, author, time.time(), reason))
        return path

    def _transcript(self, text):
        from .dreaming import append_transcript
        append_transcript(self.memory / "transcripts" / "trading.md", text)

    def _write_record_memory(self):
        c, b = self.counts(), self.balance()
        settled = [t for t in self.paper_trades() if t["state"] != "open"]
        self.write_memory(
            "bases/trading/record.md",
            "# Trading record (from the database)\n\n"
            "- Windows: %d (%d settled, %d recorded live by you)\n"
            "- Snapshots: %d\n- Paper trades: %d (%d settled)\n"
            "- Paper result after fees: $%.2f\n- Fees: $%.2f\n"
            "- Vault: $%.2f\n\nSource: kalshi tables in the hive database. "
            "A short paper sample is not an edge.\n"
            "- Dynamic book (the real headline): %s\n"
            % (c["windows"], c["settled"], c["recorded"], c["snapshots"],
               c["paper"], len(settled), b["pnl"], b["fees"], b["vault"],
               self.memory_status()["text"]),
            "Grader Drone", "graded record changed")

    def dreaming(self, client=None, model="", now=None):
        # Lane B surgical: Dreaming v2 lives in dreaming.py (real
        # dynamic book first, replay, fingerprint dedupe).
        from .dreaming import dreaming as _dreaming
        return _dreaming(self, client, model, now)

    def apply_dream(self, path):
        from .dreaming import apply_dream as _apply
        return _apply(self, path)

    def memory_status(self, now=None):
        from .dreaming import memory_status as _status
        return _status(self.farm, now)

    # -- plain answers --------------------------------------------------------
    def status_text(self, now=None):
        now = time.time() if now is None else now
        c, b = self.counts(), self.balance()
        snap = self.latest_snapshot()
        lines = [
            "Trading base, paper only. Recording is %s. New paper trades "
            "are %s." % ("on" if self.farm.get_setting("trading_recording") == "1"
                         else "off",
                         "stopped" if self.is_stopped() else "allowed"),
            "Record: %d windows, %d settled, %d with real 1-minute "
            "history, %d live snapshots of your own."
            % (c["windows"], c["settled"], c["historical_windows"],
               c["live_snapshots"]),
            "Kalshi paper book (separate from production money): %d trades, "
            "$%.2f after $%.2f fees, vault $%.2f%s."
            % (c["paper"], b["pnl"], b["fees"], b["vault"],
               "" if b["available"] is None
               else ", $%.2f available" % b["available"])]
        if c["scout_markets"]:
            lengths = self._scout_lengths(now)
            lines.append(
                "Longer Bitcoin: %d open, %d past saved. %s"
                % (lengths["longer"], c["scout_settled"],
                   "A faster length is in the saved list."
                   if lengths["faster_btc"] else
                   "Kalshi has no faster Bitcoin market in the saved list."))
        if self.is_stopped():
            lines.append(self.stop_state(now)["text"])
        pause = self.rate_limit_state(now)
        if pause["paused"]:
            lines.append(pause["text"])
        if snap:
            w = self.window(snap["ticker"])
            lines.append(
                "Last snapshot %d seconds ago: BTC stand-in %s, target %s, "
                "Yes %s, No %s." % (
                    max(0, int(now - snap["ts"])),
                    "$%.2f" % snap["standin"] if snap["standin"] else "missing",
                    "$%.2f" % w["target"] if w and w["target"] else "missing",
                    "%.1fc" % (snap["yes_ask"] * 100) if snap["yes_ask"] else "missing",
                    "%.1fc" % (snap["no_ask"] * 100) if snap["no_ask"] else "missing"))
        step = self.next_step()
        lines.append("Next step: " + step["text"] + " Button: "
                     + step["button"] + " (Start Here tab).")
        return "\n".join(lines)

    def why_last_loss(self):
        losses = [t for t in self.paper_trades()
                  if t["state"] != "open" and (t["pnl"] or 0) < 0]
        if not losses:
            return ("No settled paper loss is in the record. Nothing to "
                    "explain, and nothing was guessed.")
        t = losses[0]
        w = self.window(t["ticker"]) or {}
        return ("From the record: paper %s, %s contracts at %.1f cents, "
                "fee $%.4f. The window settled %s (target %s, settlement "
                "%s), so the paper result was $%.2f. Model chance at entry: "
                "%s. Settlement is a 60-second average of the official "
                "index, so close calls can go the other way." % (
                    t["side"].title(), t["contracts"], t["entry_price"] * 100,
                    t["entry_fee"] or 0,
                    "Up" if w.get("result") == "yes" else "Down",
                    "$%.2f" % w["target"] if w.get("target") else "missing",
                    "$%.2f" % w["expiration_value"]
                    if w.get("expiration_value") else "missing", t["pnl"],
                    "not recorded" if t["model_prob"] is None
                    else "%.1f%%" % (t["model_prob"] * 100)))
