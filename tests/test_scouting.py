"""Longer Kalshi scout: fake public data only, paced, paper only."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.trading import PublicDataError, PublicMarkets, iso
from test_trading import FakeKalshi, TradingCase


def scout_market(ticker, opened, close, target, result="",
                 yes_bid=.38, yes_ask=.40, cap=None, kind="greater"):
    return {
        "ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0],
        "open_time": iso(opened), "close_time": iso(close),
        "floor_strike": target, "cap_strike": cap, "strike_type": kind,
        "rules_primary": "Bitcoin at or above the target.",
        "rules_secondary": "Official index average.",
        "status": "settled" if result else "open", "result": result,
        "expiration_value": 65200 if result else None,
        "settlement_ts": iso(close + 60) if result else None,
        "volume_fp": "1234.5", "yes_bid_dollars": str(yes_bid),
        "yes_ask_dollars": str(yes_ask), "no_bid_dollars": ".58",
        "no_ask_dollars": ".61", "last_price_dollars": ".39",
        "yes_bid_size_fp": "77", "yes_ask_size_fp": "88",
        "no_bid_size_fp": "99", "no_ask_size_fp": "111"}


class ScoutFake(FakeKalshi):
    def __init__(self, now):
        super().__init__(now)
        self.calls = []
        self.series = [
            {"ticker": "KXBTC15M", "title": "Bitcoin 15 minutes",
             "category": "Crypto", "frequency": "fifteen minutes"},
            {"ticker": "KXBTCD", "title": "Bitcoin directional",
             "category": "Crypto", "frequency": "hourly"},
            {"ticker": "KXETH15M", "title": "Ethereum 15 minutes",
             "category": "Crypto", "frequency": "fifteen minutes"}]
        hour = now + 2700
        self.open_rows = [
            # Nearest, but the gap between prices is far too wide.
            scout_market("KXBTCD-WIDE", now - 600, now + 1200, 65000,
                         yes_bid=.10, yes_ask=.50),
            scout_market("KXBTCD-HOUR-FAR", hour - 3600, hour, 66000),
            scout_market("KXBTCD-HOUR", hour - 3600, hour, 65100),
            scout_market("KXBTCD-DAY", now - 3600, now + 24 * 3600,
                         65000),
            scout_market("KXBTCD-RANGE", now, now + 7 * 86400, 64000,
                         cap=66000, kind="between")]
        self.settled_rows = [
            scout_market("KXBTCD-OLD-HOUR", now - 7200, now - 3600,
                         64000, "yes"),
            scout_market("KXBTCD-OLD-DAY", now - 90000, now - 3600,
                         66000, "no")]

    def open_market(self, now=None):
        self.calls.append(("main-open",)); return self.live

    def orderbook(self, ticker, depth=50):
        self.calls.append(("book", ticker)); return self.book

    def markets(self, status, limit=100, cursor=""):
        self.calls.append(("main", status))
        return super().markets(status, limit, cursor)

    def series_crypto(self):
        self.calls.append(("series",)); return {"series": self.series}

    def markets_series(self, series, status="open", limit=1000, **kw):
        self.calls.append(("markets", series, status, limit))
        return {"markets": self.open_rows if status == "open"
                else self.settled_rows}


class ScoutCase(TradingCase):
    def setUp(self):
        super().setUp()
        self.client = ScoutFake(self.now)
        self.t.client = self.client
        self.snap = {"ticker": "KXBTC15M-LIVE", "ts": self.now,
                     "standin": 65000.0, "coinbase": 65000.0,
                     "kraken": 65010.0, "bitstamp": 64990.0,
                     "feeds_json": "[]"}


class TestClient(unittest.TestCase):
    def test_paced_getter_urls_and_compat(self):
        urls = []
        c = PublicMarkets(getter=lambda u: urls.append(u) or {})
        c.series_crypto()
        c.markets_series("KXBTCD", "open", limit=1000,
                         tickers=["A", "B"])
        c.markets("settled", limit=12)
        self.assertIn("/series?category=Crypto", urls[0])
        self.assertIn("series_ticker=KXBTCD", urls[1])
        self.assertIn("tickers=A%2CB", urls[1])
        self.assertIn("series_ticker=KXBTC15M", urls[2])


class TestScout(ScoutCase):
    def test_discovery_lengths_history_and_several_books(self):
        # A tracked (judged, saved-window) longer market closed
        # with no result yet: that, and only that, buys the settled
        # page below -- first history is the history slice's job.
        self.farm.ex("INSERT INTO scout_markets(ticker,series,close_ts,"
                     "result) VALUES('KXBTCD-OLD-HOUR','KXBTCD',?,'')",
                     (self.now - 3600,))
        self.t.upsert_window({"ticker": "KXBTCD-OLD-HOUR",
                              "event_ticker": "KXBTCD-OLD",
                              "open_ts": self.now - 7200,
                              "close_ts": self.now - 3600,
                              "target": 64000.0, "status": "open",
                              "result": "", "source": "scout"})
        r = self.t.scout_kalshi(self.now, self.snap)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.client.calls, [
            ("series",), ("markets", "KXBTCD", "open", 1000),
            ("markets", "KXBTCD", "settled", 100),
            # Several lengths, best strike of each expiry first,
            # then the rest by rank -- never just the best one.
            ("book", "KXBTCD-HOUR"), ("book", "KXBTCD-DAY"),
            ("book", "KXBTCD-HOUR-FAR")])
        self.assertEqual(r["candidate"], "KXBTCD-HOUR")
        self.assertEqual(r["books"], 3)
        self.assertEqual((r["lengths"]["fast"], r["lengths"]["15m"]),
                         (0, 1))
        self.assertGreaterEqual(r["lengths"]["longer"], 4)
        self.assertIn("no faster Bitcoin", r["detail"])
        day = self.farm.one("SELECT * FROM scout_markets "
                            "WHERE ticker='KXBTCD-DAY'")
        self.assertEqual(day["target"], 65000)
        self.assertEqual(day["strike_type"], "greater")
        self.assertIn("Official index", day["rules_secondary"])
        ranged = self.farm.one("SELECT * FROM scout_markets "
                               "WHERE ticker='KXBTCD-RANGE'")
        self.assertEqual(ranged["cap_strike"], 66000)
        snap = self.farm.one("SELECT * FROM scout_snapshots "
                             "WHERE ticker='KXBTCD-HOUR'")
        self.assertEqual((snap["yes_ask"], snap["yes_bid_size"],
                          snap["spread"], snap["spot"]),
                         (.40, 77, .02, 65000))
        self.assertEqual(self.t.counts()["scout_settled"], 2)
        self.assertIsNotNone(self.t.window("KXBTCD-HOUR"))
        self.assertIsNotNone(self.t.window("KXBTCD-DAY"))
        lane = {x["lane"]: x for x in self.t.lane_status(self.now)}
        self.assertFalse(lane["kalshi-longer"]["stale"])

    def test_due_pacing_cooldown_then_books_again(self):
        self.t.scout_kalshi(self.now, self.snap)
        calls = list(self.client.calls)
        r = self.t.scout_kalshi(self.now + 60, self.snap)
        self.assertIn("under five minutes", r["skipped"])
        self.assertEqual(self.client.calls, calls)
        self.t.scout_kalshi(self.now + 301, self.snap)
        # No daily catalog, no settled page, and every candidate
        # here was book-checked five minutes ago, so the cooldown
        # rests them instead of spamming the same refusals.
        self.assertEqual(self.client.calls[len(calls):], [
            ("markets", "KXBTCD", "open", 1000)])
        calls = list(self.client.calls)
        self.t.scout_kalshi(self.now + 602, self.snap)
        self.assertEqual([c[0] for c in self.client.calls[len(calls):]],
                         ["markets", "book", "book", "book"])

    def test_absent_series_is_not_guessed(self):
        self.client.series = self.client.series[:1]
        r = self.t.scout_kalshi(self.now, self.snap)
        self.assertEqual(self.client.calls, [("series",)])
        self.assertIn("does not list", r["detail"])
        self.assertEqual(self.t.counts()["scout_markets"], 0)

    def test_pause_zero_requests_and_error_never_retries(self):
        self.farm.set_setting("trading_kalshi_paused_until",
                              repr(self.now + 900))
        r = self.t.scout_kalshi(self.now, self.snap, force=True)
        self.assertIn("paused", r["skipped"])
        self.assertEqual(self.client.calls, [])
        self.farm.set_setting("trading_kalshi_paused_until", "")

        def boom(*a, **kw):
            self.client.calls.append(("markets",))
            raise PublicDataError("slow down (429)", rate_limited=True)
        self.client.markets_series = boom
        r = self.t.scout_kalshi(self.now, self.snap)
        self.assertIn("429", r["error"])
        self.assertEqual(self.client.calls, [("series",), ("markets",)])
        self.t.scout_kalshi(self.now + 60, self.snap)
        self.assertEqual(len(self.client.calls), 2)

    def test_pending_pick_first_and_process_hook(self):
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,state) "
                     "VALUES(?,'kalshi','KXBTCD-DAY','pending')",
                     (self.now,))
        seen_all = []
        self.t.picks.enabled = lambda: True
        self.t.picks.process_kalshi = (
            lambda snap, window, book, now, **kw:
            seen_all.append(dict(snap=snap, window=window, book=book,
                                 now=now, **kw)) or ["judged"])
        r = self.t.scout_kalshi(self.now, self.snap)
        self.assertEqual(r["candidate"], "KXBTCD-DAY")  # waiting first
        seen = seen_all[0]
        self.assertEqual((seen["asset"], seen["timeframe"],
                          seen["series"]), ("BTC", "25 hours", "KXBTCD"))
        self.assertEqual(seen["snap"]["coinbase"], 65000)
        self.assertGreater(seen["snap"]["seconds_left"], 80000)
        self.assertEqual(seen["window"]["target"], 65000)

    def test_heartbeat_stale_and_error_keeps_last_ok(self):
        self.t.heartbeat("kalshi-longer", "ok", "fresh", {"markets": 3},
                         now=self.now)
        self.t.heartbeat("kalshi-longer", "error", "gap", {},
                         now=self.now + 300, ok=False)
        lane = {x["lane"]: x
                for x in self.t.lane_status(self.now + 901)}
        self.assertTrue(lane["kalshi-longer"]["stale"])
        self.assertEqual(lane["kalshi-longer"]["last_ok"], self.now)
        self.assertTrue(lane["coins"]["stale"])

    def test_poll_scouts_when_due_then_main_only(self):
        r = self.t.poll_once(now=self.now)
        self.assertTrue(r.scout["ok"], r.errors)
        # One open page, three books, and no settled page: nothing
        # tracked is unresolved in this poll.
        self.assertEqual([c[0] for c in self.client.calls],
                         ["main-open", "book", "series", "markets",
                          "book", "book", "book"])
        calls = len(self.client.calls)
        self.t.poll_once(now=self.now + 60)
        self.assertEqual([c[0] for c in self.client.calls[calls:]],
                         ["main-open", "book"])
        lane = {x["lane"]: x for x in self.t.lane_status(self.now + 60)}
        self.assertFalse(lane["kalshi-15m"]["stale"])

    def test_coins_run_while_kalshi_paused(self):
        self.farm.set_setting("trading_recording", "1")
        self.farm.set_setting("trading_kalshi_paused_until",
                              repr(self.now + 900))
        seen = []
        self.farm.spot = SimpleNamespace(continuous_poll=lambda now:
            seen.append(now) or {"ran": True, "rows": [1],
                                 "reason": "Coins checked."})
        r = self.t.recording_poll(now=self.now)
        self.assertIsNone(r.snapshot)
        self.assertEqual((seen, self.client.calls), ([self.now], []))
        lane = {x["lane"]: x for x in self.t.lane_status(self.now)}
        self.assertFalse(lane["coins"]["stale"])

    def test_daily_loss_optional_and_dreaming_patterns(self):
        self.t.save_settings({"daily_loss": "20"})
        self.t.pick_setup("Careful Learner")
        self.assertIsNone(self.t.settings()["daily_loss"])
        self.assertEqual(self.t.setup_name(), "Careful Learner")
        self.assertNotIn("daily paper loss limit in dollars",
                         self.t.missing(auto=True))
        self.assertEqual(self.t._simulate([], {
            "paper_money": 100, "contracts": 5, "min_edge_pct": 5,
            "vault_pct": 50})["net"], 0)
        for i in range(4):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,state,"
                "pnl,numbers,outcome_ts) VALUES(?,'kalshi',?,"
                "'Careful Learner','settled',-0.75,'{}',?)",
                (self.now - 3600, "W%d" % i, self.now - 1000 + i))
        text = self.t.dreaming(now=self.now).read_text()
        self.assertIn("per lane and timeframe", text)
        self.assertIn("4 settled", text)


if __name__ == "__main__":
    unittest.main()
