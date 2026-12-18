"""Slice 3 data plane: pacing first, offline fake getters only."""
import json
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm import shadow, watcher
from agent_farm.core import Farm
from agent_farm.trading import (KALSHI_BACKGROUND_BUDGETS, KALSHI_BASE,
                                KALSHI_BUDGETS, KALSHI_NONMAIN_BUDGETS,
                                PublicDataError, RateLimitedGetter,
                                TradingHive, iso)
from test_scouting import ScoutCase

NOW = 1_800_000_000.0
BOOK = {"orderbook_fp": {"yes_dollars": [["0.3900", "100"]],
                         "no_dollars": [["0.6000", "100"]]}}


def feeds(url):
    if "coinbase" in url:
        return {"price": "65000", "time": iso(NOW)}
    if "kraken" in url:
        return {"error": [], "result": {"XXBTZUSD": {"c": ["65010"]}}}
    return {"last": "64990", "timestamp": str(int(NOW))}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.farm.set_setting("entries_hold", "1")

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()

    def hive(self, client):
        t = TradingHive(self.farm, client, feeds)
        self.farm.trading = t
        t._wall = lambda: NOW
        return t


class Budgets(Case):
    def getter(self, fn, wall):
        return RateLimitedGetter(
            fn, sleeper=lambda n: wall.__setitem__(0, wall[0] + n),
            clock=lambda: wall[0], wall_clock=lambda: wall[0],
            jitter=lambda: 0,
            state_path=Path(self.tmp.name) / "state.json")

    def test_two_hours_of_wanting_more_never_exceeds_any_cap(self):
        wall, calls = [NOW], []

        def http(url):
            calls.append((wall[0], url.rsplit("lane=", 1)[1]))
            return {"ok": len(calls)}
        g = self.getter(http, wall)
        n = 0
        for step in range(0, 7200, 20):
            wall[0] = max(wall[0], NOW + step)
            lanes = ["priority", "background"]
            if step % 60 == 0:
                lanes = ["essential", "essential"] + lanes
            for lane in lanes:
                n += 1
                try:
                    with g.kalshi_lane(lane):
                        g(KALSHI_BASE + "/m?n=%d&lane=%s" % (n, lane))
                except PublicDataError as e:
                    self.assertTrue(e.budget)
        self.assertTrue(calls)
        starts = [t for t, _ in calls]
        self.assertTrue(all(b - a >= 5.0 - 1e-9
                            for a, b in zip(starts, starts[1:])))
        rules = [(KALSHI_BUDGETS, lambda l: True),
                 (KALSHI_NONMAIN_BUDGETS, lambda l: l != "essential"),
                 (KALSHI_BACKGROUND_BUDGETS,
                  lambda l: l in ("background", "download"))]
        for at, _ in calls:
            for budgets, counts in rules:
                for window, cap in budgets:
                    used = [t for t, l in calls
                            if at - window < t <= at and counts(l)]
                    self.assertLessEqual(len(used), cap, (at, window, cap))

    def test_manual_download_cannot_escape_background_share(self):
        wall, calls = [NOW], []
        g = self.getter(lambda u: calls.append(wall[0]) or {}, wall)
        g._kalshi_requests = [[NOW, "background"]] * 3
        with g.kalshi_lane("download"):
            g(KALSHI_BASE + "/m?download=1")
        self.assertGreaterEqual(calls[0], NOW + 45)

    def test_429_stops_only_that_provider_and_survives_restart(self):
        wall, calls = [NOW], []

        def http(url):
            calls.append(url)
            if "coinbase" in url:
                raise urllib.error.HTTPError(url, 429, "no", {}, None)
            return {"ok": True}
        g = self.getter(http, wall); g.bind_data_store(self.farm.trading)
        with self.assertRaises(PublicDataError):
            g("https://api.exchange.coinbase.com/x")
        self.assertEqual(g("https://api.kraken.com/x"), {"ok": True})
        with self.assertRaises(PublicDataError):
            g("https://api.exchange.coinbase.com/y")
        self.assertEqual(len(calls), 2)          # no inline retry
        again = self.getter(http, wall)
        again.bind_data_store(self.farm.trading)  # fresh process
        with self.assertRaises(PublicDataError):
            again("https://api.exchange.coinbase.com/z")
        self.assertEqual(len(calls), 2)
        rows = self.farm.q("SELECT * FROM provider_request_ledger")
        self.assertEqual([r["outcome"] for r in rows], ["http_429", "ok"])

    def test_db_cache_candles_not_books(self):
        wall, calls = [NOW], []
        g = self.getter(lambda u: calls.append(u) or {"ok": len(calls)},
                        wall)
        g.bind_data_store(self.farm.trading)
        url = KALSHI_BASE + "/markets/candlesticks?x=1"
        self.assertEqual(g(url), {"ok": 1})
        fresh = self.getter(lambda u: calls.append(u) or {"ok": 99}, wall)
        fresh.bind_data_store(self.farm.trading)
        self.assertEqual(fresh(url), {"ok": 1})  # DB, not process memory
        self.assertEqual(len(calls), 1)
        book = KALSHI_BASE + "/markets/A/orderbook?depth=50"
        # A live book rides its lane's reserve, never the surplus
        # pool the candle above spent from.
        with fresh.kalshi_lane("essential"):
            fresh(book); fresh(book)
        self.assertEqual(len(calls), 3)          # never stamped fresh


def market(ticker, close):
    return {"ticker": ticker, "event_ticker": ticker,
            "open_time": iso(close - 900), "close_time": iso(close),
            "floor_strike": 65000.0, "status": "settled", "result": "yes",
            "expiration_value": 65100.0,
            "settlement_ts": iso(close + 60), "volume_fp": "10"}


def candles(close):
    return [{"end_period_ts": close - 900 + 60 * i,
             "yes_bid": {"close_dollars": "0.38"},
             "yes_ask": {"close_dollars": "0.40"},
             "price": {"close_dollars": "0.39"}} for i in range(1, 16)]


class HistoryFake:
    def __init__(self):
        self.calls = []
        self.pages = {
            "": ([market("KXBTC15M-A", NOW - 1800),
                  market("KXBTC15M-B", NOW - 2700)], "c1"),
            "c1": ([market("KXBTC15M-C", NOW - 3600)], "")}

    def markets_series(self, series, status, limit=1000, cursor="", **kw):
        self.calls.append(("page", cursor, kw))
        rows, nxt = self.pages[cursor]
        return {"markets": rows, "cursor": nxt}

    def candlesticks_batch(self, windows):
        self.calls.append(("batch", [w["ticker"] for w in windows]))
        return {w["ticker"]: candles(w["close_ts"]) for w in windows
                if not w["ticker"].endswith("-B")}

    def candlesticks(self, ticker, open_ts, close_ts):
        self.calls.append(("fallback", ticker))
        return [], "none"

    def coinbase_closes(self, start, end, progress=None):
        self.calls.append(("coinbase", start, end))
        return {t: 65000.0 for t in range(int(start) + 60, int(end) + 1, 60)}


class History(Case):
    def test_bounded_resumable_idempotent_unreconstructable(self):
        fake = HistoryFake(); t = self.hive(fake)
        self.farm.set_setting("trading_history_15m_days", "1")
        slices = [t.history_15m_slice(now=NOW, max_kalshi_requests=n,
                                      budget_seconds=600)
                  for n in (1, 1, 2, 1, 1)]
        self.assertEqual([s["kalshi_requests"] for s in slices],
                         [1, 1, 2, 1, 1])
        state = self.farm.one("SELECT * FROM kalshi_history_15m_state")
        self.assertEqual(state["covered_start"], NOW - 86400)
        rows = {r["ticker"]: r for r in self.farm.q(
            "SELECT * FROM kalshi_history_15m_windows")}
        self.assertEqual(rows["KXBTC15M-A"]["state"], "done")
        self.assertEqual(rows["KXBTC15M-B"]["state"], "unreconstructable")
        self.assertIn("No book", rows["KXBTC15M-B"]["detail"])
        self.assertEqual(rows["KXBTC15M-C"]["state"], "done")
        self.assertEqual(len(t.snapshots(source="historical")), 30)
        calls = list(fake.calls)
        out = t.history_15m_slice(now=NOW, budget_seconds=600)
        self.assertTrue(out["up_to_date"])
        self.assertEqual(fake.calls, calls)      # idempotent, zero calls
        gaps = self.farm.q("SELECT * FROM data_gap_ledger "
                           "WHERE reason='unreconstructable'")
        self.assertEqual(len(gaps), 1)

    def test_due_slice_shares_one_allowance(self):
        fake = HistoryFake(); t = self.hive(fake)
        t.upsert_window({"ticker": "KXBTC15M-A", "event_ticker": "A",
                         "open_ts": NOW - 2700, "close_ts": NOW - 1800,
                         "target": 65000, "status": "settled",
                         "result": "yes", "source": "recorded"})
        self.farm.ex("INSERT INTO kalshi_history_15m_state(id,"
                     "covered_start,covered_end) VALUES(1,?,?)",
                     (NOW - 86400, NOW))
        self.farm.set_setting("trading_history_15m_days", "1")
        seen = {}
        t.history.backfill_slice = lambda **kw: (
            seen.update(kw) or {"kalshi_requests": kw["max_kalshi_requests"],
                                "detail": "other", "error": ""})
        out = t.history_due_slice(now=NOW, max_kalshi_requests=6,
                                  budget_seconds=600)
        self.assertEqual(out["history_15m"]["kalshi_requests"], 1)
        # Six asked, but history is zero-reserve surplus capped at
        # 4/10 minutes, so the other slice shares only the 3 left.
        self.assertEqual(seen["max_kalshi_requests"], 3)
        self.assertEqual(out["kalshi_requests"], 4)


class OpenFake:
    def __init__(self, getter=None):
        self.calls = []; self.getter = getter

    def orderbook(self, ticker, depth=50):
        self.calls.append(ticker); return BOOK


class OpenPriority(Case):
    def open_trade(self, t):
        t.upsert_window({"ticker": "KXBTC15M-O", "event_ticker": "O",
                         "open_ts": NOW - 300, "close_ts": NOW + 600,
                         "target": 65000, "status": "open", "result": "",
                         "source": "recorded"})
        self.farm.ex("INSERT INTO kalshi_paper(book,ticker,side,contracts,"
                     "entry_ts,entry_price,state) VALUES"
                     "('b','KXBTC15M-O','yes',1,?,0.4,'open')", (NOW - 200,))
        self.farm.ex("INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
                     "depth,yes_bids_json,no_bids_json) "
                     "VALUES('KXBTC15M-O',?,50,'[]','[]')", (NOW - 25,))

    def test_open_first_history_yields_and_slots_fire(self):
        fake = OpenFake(); t = self.hive(fake); self.open_trade(t)
        t.picks.process_kalshi = lambda *a, **kw: None
        self.assertEqual(t.history_15m_slice(now=NOW)["kalshi_requests"], 0)
        self.farm.set_setting("trading_recording", "1")
        self.assertTrue(watcher.history_between_polls(
            self.farm, 50, now=NOW)["skipped"])
        out = t.open_trade_poll(now=NOW)
        self.assertEqual(out["checked"], ["KXBTC15M-O"])
        self.assertEqual(fake.calls, ["KXBTC15M-O"])
        # Anchored +20/+40 slots in a bounded minute tail.
        clock, seen = [NOW + 10], []
        t.open_trade_poll = lambda now=None: seen.append(now) or {}
        watcher.vm_minute_tail(
            self.farm, NOW, deadline=NOW + 60, clock=lambda: clock[0],
            sleeper=lambda n: clock.__setitem__(0, clock[0] + n))
        self.assertEqual(seen, [NOW + 20, NOW + 40])

    def test_budget_deferral_and_heartbeat_fill_gap_ledger(self):
        wall = [NOW]
        g = RateLimitedGetter(lambda u: {}, wall_clock=lambda: wall[0],
                              sleeper=lambda n: None, jitter=lambda: 0)
        fake = OpenFake(g); t = self.hive(fake); self.open_trade(t)
        # Priority's whole 4/45s cap spent (its 2 reserve plus the
        # capped surplus), so the open check must defer.
        g._kalshi_requests = [[NOW - 15, "priority"], [NOW - 10, "priority"],
                              [NOW - 5, "priority"], [NOW, "priority"]]
        out = t.open_trade_poll(now=NOW)
        self.assertEqual(out["requests"], 0)
        self.assertEqual(out["deferred"], ["KXBTC15M-O"])
        t.heartbeat("kalshi-5m", "gap", "budget spent", {}, now=NOW,
                    ok=False)
        gaps = self.farm.q("SELECT * FROM data_gap_ledger ORDER BY id")
        self.assertEqual([(r["lane"], r["reason"]) for r in gaps],
                         [("kalshi-open", "budget"),
                          ("kalshi-5m", "budget")])
        self.assertEqual(gaps[0]["expected_ts"], NOW - 5)
        self.assertEqual(gaps[0]["got_ts"], NOW - 25)


class Held(ScoutCase):
    def test_entries_held_still_records_and_grades_shadow(self):
        self.farm.set_setting("entries_hold", "1")
        self.farm.set_setting("trading_recording", "1")
        self.farm.spot = types.SimpleNamespace(
            continuous_poll=lambda now, **kw: {
                "ran": True, "rows": [], "detail": "coins checked"})
        shadow.ensure_schema(self.farm)
        self.t.upsert_window({
            "ticker": "KXBTC15M-OLD", "event_ticker": "OLD",
            "open_ts": self.now - 1800, "close_ts": self.now - 900,
            "target": 65000, "status": "settled", "result": "yes",
            "settlement_ts": self.now - 840, "source": "recorded"})
        self.farm.ex(
            "INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
            "signal_ts,decision_ts,state,fill_ts,fill_price,quantity,"
            "fee,numbers,created,updated) VALUES('v','kalshi',"
            "'KXBTC15M-OLD','yes',?,?,'open',?,0.4,10,0.1,'{}',?,?)",
            (self.now - 900, self.now - 1500, self.now - 1440,
             self.now - 1500, self.now - 1500))
        r = self.t.recording_poll(now=self.now)
        self.assertTrue(r.snapshot and r.orderbook)
        # Entries held is a money hold, not a data hold: the broad
        # lane still scouts on its own reserve (open page plus
        # three real books, no settled page -- nothing tracked is
        # unresolved), and no pick or paper money appears.
        self.assertTrue(r.scout["ok"], r.scout)
        self.assertEqual(r.scout["books"], 3)
        self.assertEqual([c[0] for c in self.client.calls],
                         ["main-open", "book", "series", "markets",
                          "book", "book", "book"])
        self.assertEqual(self.farm.q("SELECT * FROM dynamic_picks"), [])
        self.assertEqual(self.farm.q("SELECT * FROM kalshi_paper"), [])
        row = self.farm.one("SELECT * FROM shadow_picks")
        self.assertEqual(row["state"], "closed")
        self.assertAlmostEqual(row["pnl"], 5.9)


if __name__ == "__main__":
    unittest.main()
