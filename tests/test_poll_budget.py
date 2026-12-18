"""The recording minute's time budget. Fake clocks, no network.

Live evidence: normal checks took 7-15 seconds, and checks where
the longer scout and/or the full coin scan stacked on top were
killed at 60.09 seconds by the scheduled hook -- coin picks left
judging, no longer heartbeat at all. Main plus fast always run, at
most one heavy lane joins them, and a lane put off keeps its due
time so the next minute is the one that runs it whole.
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.spot import make_campaign
from test_continuous_coins import NOW, ContinuousCase
from test_scouting import ScoutCase, scout_market
from test_spot import CFG, scan_row


class BudgetCase(ScoutCase):
    def setUp(self):
        super().setUp()
        self.clock = [1000.0]
        self.t._monotonic = lambda: self.clock[0]
        self.farm.set_setting("trading_recording", "1")
        self.scans = []
        self.farm.spot = SimpleNamespace(
            continuous_poll=lambda now, allow_scan=True:
                self.scans.append(allow_scan)
                or {"ran": True, "rows": [], "reason": "Coins checked."})
        self.slow = [0.0]           # seconds the main check "takes"
        real = self.client.open_market

        def open_market(now=None):
            self.clock[0] += self.slow[0]
            self.slow[0] = 0.0
            return real(now=now)
        self.client.open_market = open_market


class TestHeavyLanesTakeTurns(BudgetCase):
    def test_late_minute_puts_both_off_and_uses_up_no_due_time(self):
        self.farm.set_setting("trading_scout_markets_ts",
                              repr(self.now - 400))
        self.slow[0] = 35.0
        r = self.t.recording_poll(now=self.now)
        self.assertIsNotNone(r.snapshot)        # main always runs
        self.assertTrue(r.scout["deferred"])
        self.assertIn("due time was not used up", r.scout["detail"])
        # No scout request at all, and its saved time never moved.
        self.assertEqual([c[0] for c in self.client.calls],
                         ["main-open", "book"])
        self.assertEqual(
            float(self.farm.get_setting("trading_scout_markets_ts")),
            self.now - 400)
        self.assertEqual(self.scans, [False])   # no coin scan either

        # The next minute runs the scout whole: heartbeat lands,
        # and the coin scan still does not stack on top of it.
        r = self.t.recording_poll(now=self.now + 60)
        self.assertTrue(r.scout["ok"], r.errors)
        lane = {x["lane"]: x
                for x in self.t.lane_status(self.now + 60)}
        self.assertFalse(lane["kalshi-longer"]["stale"])
        self.assertEqual(self.scans, [False, False])

        # The minute after that is the coin scan's.
        r = self.t.recording_poll(now=self.now + 120)
        self.assertIn("under five minutes", r.scout["skipped"])
        self.assertEqual(self.scans, [False, False, True])

    def test_scout_inside_its_budget_still_keeps_coins_out(self):
        self.slow[0] = 17.0         # under 20: the scout may start
        r = self.t.recording_poll(now=self.now)
        self.assertTrue(r.scout["ok"], r.errors)
        self.assertEqual(self.scans, [False])

    def test_coin_scan_budget_when_no_scout_is_due(self):
        self.farm.set_setting("trading_scout_markets_ts",
                              repr(self.now - 60))
        self.slow[0] = 31.0         # over 30: scan waits a minute
        self.t.recording_poll(now=self.now)
        self.assertEqual(self.scans, [False])
        self.t.recording_poll(now=self.now + 60)
        self.assertEqual(self.scans, [False, True])

    def test_no_15m_window_does_not_starve_longer_lane(self):
        # Live 2026-12-17 ~03:00 EST: Kalshi returned no open
        # 15-minute window minute after minute (both installs),
        # and the broad lanes never ran at all because they were
        # gated on that market existing. Longer markets went
        # 37 minutes stale with no pause. One lane missing must
        # never stop the others.
        self.client.open_market = lambda now=None: None
        r = self.t.recording_poll(now=self.now)
        self.assertIn("Market feed returned no open 15-minute window",
                      r.errors)
        self.assertTrue(r.scout["ok"], r.errors)
        lane = {x["lane"]: x
                for x in self.t.lane_status(self.now)}
        self.assertFalse(lane["kalshi-longer"]["stale"])
        # The missing window is that lane's error, not the watcher's:
        # the cycle completed and the other lanes ran (live
        # 2026-12-17 04:03 EST, watcher in error for 22 minutes
        # while coins/gaps/longer/Polymarket were fresh and ok).
        self.assertEqual(lane["kalshi-15m"]["status"], "error")
        self.assertEqual(lane["watcher"]["status"], "ok")
        self.assertEqual(lane["watcher"]["last_ok"], self.now)

    def test_one_scout_page_is_one_commit(self):
        markets = [scout_market("KXBTCD-%03d" % i, self.now - 3600,
                                self.now + 3600, 64000 + i)
                   for i in range(50)]
        statements = []
        self.farm.db.set_trace_callback(statements.append)
        try:
            rows = self.t._store_scout_markets(markets, "KXBTCD",
                                               self.now, 65000.0)
        finally:
            self.farm.db.set_trace_callback(None)
        self.assertEqual(len(rows), 50)
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM scout_markets")["c"], 50)
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM scout_snapshots")["c"], 50)
        # Not a commit a market: on the live disk that was measured
        # at about 0.4 seconds a market, minutes for one page.
        self.assertEqual(
            [q for q in statements if q.strip().upper() == "COMMIT"],
            ["COMMIT"])


class TestCoinScanBudget(ContinuousCase):
    def test_put_off_scan_keeps_its_due_time_and_updates_still_run(self):
        self.on()
        self.s._store(make_campaign("BTC-USD", "CYCLE_GRID", dict(CFG),
                                    scan_row(), NOW - 3600))
        result = self.s.continuous_poll(NOW, allow_scan=False)
        self.assertTrue(result["updated"])      # cheap work still runs
        self.assertFalse(result["scanned"])
        self.assertTrue(result["scan_deferred"])
        self.assertIn("due time was not used up", result["reason"])
        self.assertEqual(len(self.getter.calls), 1)   # its ticker only
        self.assertEqual(
            self.farm.get_setting("spot_continuous_last_scan"), "")
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM spot_scans")["c"], 0)
        # Next minute, budget in hand: the same due scan runs whole
        # and its candidates reach the pick chain.
        result = self.s.continuous_poll(NOW + 60)
        self.assertTrue(result["scanned"])
        self.assertEqual(len(result["rows"]), 10)
        self.assertEqual(len(self.picks.calls), 1)

    def test_hourly_candles_only_when_stale(self):
        self.on()
        hourly = lambda calls: sum("granularity=3600" in u
                                   for u in calls)
        self.s.continuous_poll(NOW)
        self.assertEqual(hourly(self.getter.calls), 10)
        self.assertTrue(self.s._hourly_candles_fresh("BTC-USD", NOW))
        calls = len(self.getter.calls)
        self.s.continuous_poll(NOW + 300)
        # Newest closed candle already saved: no hourly download.
        self.assertEqual(hourly(self.getter.calls[calls:]), 0)
        calls = len(self.getter.calls)
        self.s.continuous_poll(NOW + 3600)
        # A new hour closed, so every coin is stale again.
        self.assertEqual(hourly(self.getter.calls[calls:]), 10)
        # The newest candle alone is not enough: holes in the
        # twelve days mean stale, and the scan repairs them.
        self.farm.ex("DELETE FROM spot_candles WHERE product='BTC-USD' "
                     "AND ts<?", (NOW + 3600 - 5 * 86400,))
        self.assertFalse(
            self.s._hourly_candles_fresh("BTC-USD", NOW + 3600))


class TestEvidenceAcrossProcesses(BudgetCase):
    def test_saved_evidence_read_only_while_the_record_matches(self):
        self.t.upsert_window({
            "ticker": "KXBTC15M-OLD", "event_ticker": "OLD",
            "open_ts": self.now - 1800, "close_ts": self.now - 900,
            "target": 65000.0, "status": "settled", "result": "yes",
            "expiration_value": 65100.0,
            "settlement_ts": self.now - 840, "volume": 1000,
            "source": "backfilled"})
        self.farm.ex(
            "INSERT INTO kalshi_snapshots(ticker,ts,standin,yes_bid,"
            "yes_ask,no_bid,no_ask,source) VALUES('KXBTC15M-OLD',?,"
            "65050,0.4,0.42,0.58,0.6,'historical')", (self.now - 1320,))
        first = self.t.setup_evidence()
        self.assertEqual(len(first), 4)

        def replayed():
            raise AssertionError("history replayed in a fresh process")
        self.t._backtest_data = replayed
        self.t._evidence_cache = None       # the next minute's process
        self.assertEqual(self.t.setup_evidence(), first)
        # The record moved: the saved copy is not trusted.
        self.t._evidence_cache = None
        self.farm.ex(
            "INSERT INTO kalshi_snapshots(ticker,ts,standin,yes_bid,"
            "yes_ask,no_bid,no_ask,source) VALUES('KXBTC15M-OLD',?,"
            "65060,0.4,0.42,0.58,0.6,'historical')", (self.now - 1260,))
        with self.assertRaises(AssertionError):
            self.t.setup_evidence()


if __name__ == "__main__":
    unittest.main()
