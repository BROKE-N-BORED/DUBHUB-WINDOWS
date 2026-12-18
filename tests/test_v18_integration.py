"""v1.8 integration hooks: history between minutes, alert keeper,
the coin minute's real deadline, a cancelled pick judged again on
the same fresh book, and the window's keeper pass.

Fake clocks and counted fakes only; no network anywhere.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm import watcher
from agent_farm.alerts import sync_exit_alerts
from agent_farm.core import Farm
from agent_farm.records import RecordsKeeper
from agent_farm.trading import PRIORITY_CADENCE
from test_alerts_daily import Base as AlertBase
from test_continuous_coins import NOW as COIN_NOW, ContinuousCase
from test_v18_kalshi import NOW, Case as KalshiCase, market


class HistoryBetweenMinutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.now = 1_800_000_000.0
        self.clock = [self.now]
        self.polls, self.history = [], []
        self.poll_seconds = 10.0
        self.farm.trading.recording_poll = self._poll
        self.farm.trading.history_due_slice = (
            lambda **kw: self.history.append(kw)
            or {"kalshi_requests": 3, "detail": "a slice"})
        self.farm.set_setting("trading_recording", "1")
        self.farm.set_setting("polymarket_off", "1")  # offline test

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()

    def _poll(self, now=None):
        self.polls.append(now)
        self.clock[0] += self.poll_seconds
        return SimpleNamespace(skipped="", errors=[],
                               snapshot={"ts": now})

    def loop(self, cycles=2):
        return watcher.run_watcher(
            farm=self.farm, clock=lambda: self.clock[0],
            sleeper=lambda s: self.clock.__setitem__(
                0, self.clock[0] + s),
            max_cycles=cycles, records=False)

    def test_light_minute_runs_one_bounded_slice_next_minute_on_time(self):
        out = self.loop()
        self.assertEqual(out["cycles"], 2)
        self.assertEqual(self.polls, [self.now, self.now + 60])
        self.assertEqual(len(self.history), 1)   # between, never in
        kw = self.history[0]
        self.assertEqual(kw["max_kalshi_requests"],
                         watcher.HISTORY_REQUESTS_PER_SLICE)
        # 50 seconds were left: budget capped, and it ends a whole
        # hung request before the next check either way.
        self.assertEqual(kw["budget_seconds"],
                         watcher.HISTORY_MAX_BUDGET_SECONDS)
        self.assertLessEqual(
            kw["budget_seconds"] + watcher.HISTORY_RESERVE_SECONDS, 50)

    def test_heavy_minute_skips_it_and_it_stays_due(self):
        self.poll_seconds = 45.0        # a scout or coin minute
        self.loop()
        self.assertEqual(self.history, [])
        self.assertEqual(self.polls, [self.now, self.now + 60])
        # The gate itself: too little left, recording off, and the
        # exact budget a barely-light minute gets.
        self.assertIsNone(watcher.history_between_polls(self.farm, 29))
        out = watcher.history_between_polls(self.farm, 30,
                                            now=self.now)
        self.assertIsNotNone(out)
        self.assertEqual(self.history[-1]["budget_seconds"], 12.0)
        self.farm.set_setting("trading_recording", "0")
        self.assertIsNone(watcher.history_between_polls(self.farm, 55))
        self.assertEqual(len(self.history), 1)

    def test_duplicate_minute_never_runs_history_beside_it(self):
        self.farm.trading.recording_poll = lambda now=None: \
            SimpleNamespace(
                skipped="Another recording check is still running, "
                        "so this one was skipped.",
                errors=[], snapshot=None)
        self.loop()
        self.assertEqual(self.history, [])


class AlertKeeper(AlertBase):
    def test_alert_once_in_the_trades_own_keeper(self):
        pid = self.pick()
        first = self.ask(pid)
        for minute in range(4):
            sync_exit_alerts(self.farm, self.now + minute * 60,
                             self.notifier)
        kept = RecordsKeeper(self.farm).trade_record(pid)
        alerts = [e for e in kept["entries"] if e["kind"] == "alert"]
        self.assertEqual(len(alerts), 1)          # no duplicate spam
        self.assertEqual(alerts[0]["payload"]["approval_id"],
                         first["approval_id"])
        self.assertEqual(alerts[0]["payload"]["id"],
                         first["approval_id"])
        self.assertIn("Nothing was sold", alerts[0]["summary"])
        # The role line the keeper sync carries is there beside it,
        # a different kind, and the main keeper has the trade indexed.
        self.assertTrue(any(e["kind"] == "role"
                            and "One alert made" in e["summary"]
                            for e in kept["entries"]))
        self.assertIsNotNone(kept["index"])


class CoinMinuteBudget(ContinuousCase):
    def test_timeframe_fetches_yield_and_deadline_reaches_judging(self):
        self.on()
        clock = [1000.0]
        self.s._monotonic = lambda: clock[0]
        real = self.getter

        def slow(url):
            clock[0] += 2.0          # pacing plus a reply, each call
            return real(url)
        self.s.get = slow
        # The scan's twenty calls spend 40 of the 54 seconds, so no
        # faster-candle fetch may start: judging goes first.
        out = self.s.continuous_poll(COIN_NOW, deadline=1054.0)
        self.assertTrue(out["scanned"])
        self.assertEqual(len(self.getter.calls), 20)   # scan only
        self.assertEqual(len(out["timeframes"]), 10)   # hourly, local
        self.assertEqual(
            self.farm.get_setting("spot_tf_rotation"), "")  # unmoved
        self.assertEqual(len(self.picks.calls), 1)
        self.assertEqual(self.picks.calls[0][3], 1054.0)  # real deadline

    def test_timed_out_scan_judged_next_minute_no_new_requests(self):
        self.on()
        real = self.picks.coin_candidates
        attempts = []

        def flaky(rows, now=None, start=False, deadline=None):
            attempts.append((list(rows), now, deadline))
            if len(attempts) == 1:
                raise TimeoutError("the whole batch was put back")
            return real(rows, now=now, start=start, deadline=deadline)
        self.picks.coin_candidates = flaky
        out = self.s.continuous_poll(COIN_NOW, deadline=10 ** 12)
        self.assertTrue(out["judge_retry"])
        self.assertIn("judged next minute", out["reason"])
        calls = len(self.getter.calls)
        out = self.s.continuous_poll(COIN_NOW + 60, deadline=10 ** 12)
        self.assertTrue(out["retried_scan"])
        self.assertIn("60 seconds ago", out["reason"])
        self.assertEqual(len(self.getter.calls), calls)  # no burst
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM spot_scans")["c"], 10)  # no copies
        self.assertEqual(self.farm.get_setting(
            "spot_scan_judge_retry"), "")
        # Judged with the scan's real time on it, not dressed as now.
        self.assertTrue(all(r["ts"] == COIN_NOW
                            for r in attempts[1][0]))
        # And nothing loops: the next minute is simply not due.
        self.assertFalse(self.s.continuous_poll(
            COIN_NOW + 120, deadline=10 ** 12)["ran"])


class CancelledPickJudgedAgain(KalshiCase):
    ticker = "KXBTCD-HOUR"

    def pending_26c(self):
        close, at = NOW + 2700, NOW - 60
        self.t.upsert_window(self.window(self.ticker, close))
        c = self.p.kalshi_candidate(
            self.snap(at, self.ticker, yes_ask=.26, no_ask=.77),
            self.window(self.ticker, close),
            self.book(at + 5, self.ticker, yes=[[0.23, 1000]],
                      no=[[0.74, 1000]]),
            at + 5, timeframe="1h", series="KXBTCD",
            model={"prob": 0.45, "vol": 0.00005},
            poll_cadence=PRIORITY_CADENCE)
        pid = self.p.evaluate([c], at + 5)[0]["id"]
        self.assertEqual((self.pick(pid)["state"],
                          self.pick(pid)["price"]), ("pending", 0.26))
        return pid

    def recheck_18c(self, prob, snap_ts=NOW):
        return self.p.process_kalshi(
            self.snap(snap_ts, self.ticker, yes_ask=.18, no_ask=.85),
            self.window(self.ticker, NOW + 2700),
            self.book(NOW + 5, self.ticker, yes=[[0.17, 1000]],
                      no=[[0.82, 1000]]),
            NOW, timeframe="1h", series="KXBTCD",
            model={"prob": prob, "vol": 0.00005},
            poll_cadence=PRIORITY_CADENCE, new_candidate=False)

    def rows(self):
        return self.farm.q("SELECT * FROM dynamic_picks "
                           "WHERE symbol=? ORDER BY id", (self.ticker,))

    def test_pick_234_shape_same_cycle_in_the_priority_minute(self):
        pid = self.pending_26c()
        self.client.open_rows["KXBTCD"] = [
            market(self.ticker, NOW - 900, NOW + 2700,
                   yes_bid=.17, yes_ask=.18)]
        self.client.books[self.ticker] = {"orderbook_fp": {
            "yes_dollars": [["0.1700", "1000"]],
            "no_dollars": [["0.8200", "1000"]]}}
        self.t.model_view = lambda snap, window, now=None: {
            "prob": 0.40, "vol": 0.00005}
        # Inside the broad scout's cooldown besides: the priority
        # reevaluation must not wait for it.
        self.farm.set_setting("trading_longer_checked",
                              json.dumps({self.ticker: NOW}))
        self.lanes_not_due()
        r = self.t.poll_once(now=NOW)
        self.assertEqual(self.client.calls, [
            ("main-open",), ("book", "KXBTC15M-LIVE"),
            ("markets", "KXBTCD", "open", 10, (self.ticker,)),
            ("book", self.ticker)])     # no extra request of any kind
        # 2026-12-15 audit: an improved ask that still passes the
        # fresh time, chance, bar and book gates fills at the
        # better price instead of cancelling and chasing it.
        self.assertFalse(r.priority["results"][self.ticker]
                         ["reevaluated"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "open")
        self.assertAlmostEqual(rows[0]["avg_price"], 0.18, places=6)
        self.assertGreater(rows[0]["filled"], 0)

    def test_chance_moved_too_far_refuses_honestly_once(self):
        pid = self.pending_26c()
        out = self.recheck_18c(0.19)
        self.assertTrue(out["reevaluated"])
        old, new = self.rows()
        self.assertEqual((old["state"], new["state"], new["dollars"]),
                         ("no_fill", "refused", 0.0))
        self.assertIn("below its", new["reason"])
        self.assertEqual(json.loads(new["numbers"])
                         ["reevaluates_pick_id"], pid)
        # Not pending, so the next minute judges nothing again.
        out = self.p.process_kalshi(
            self.snap(NOW + 60, self.ticker, yes_ask=.18, no_ask=.85),
            self.window(self.ticker, NOW + 2700),
            self.book(NOW + 65, self.ticker, yes=[[0.17, 1000]],
                      no=[[0.82, 1000]]),
            NOW + 60, timeframe="1h", series="KXBTCD",
            model={"prob": 0.19, "vol": 0.00005},
            poll_cadence=PRIORITY_CADENCE, new_candidate=False)
        self.assertFalse(out["reevaluated"])
        self.assertEqual(len(self.rows()), 2)

    def test_stale_stopped_and_busy_never_requeue(self):
        self.pending_26c()
        out = self.recheck_18c(0.40, snap_ts=NOW - 600)   # stale spot
        self.assertFalse(out["reevaluated"])
        self.assertEqual(len(self.rows()), 1)

        self.setUp()
        self.pending_26c()
        self.farm.set_setting("farm_stopped", "1")
        out = self.recheck_18c(0.40)
        self.assertFalse(out["reevaluated"])
        self.assertEqual(len(self.rows()), 1)

        self.setUp()
        self.pending_26c()
        self.open_pick(self.ticker, close=NOW + 2700, duration=3600)
        out = self.recheck_18c(0.40)
        self.assertFalse(out["reevaluated"])   # no duplicate beside it
        self.assertEqual(len(self.rows()), 2)


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1",
                     "Qt env")
class WindowKeeperAndHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        from PySide6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        self.app.setStyleSheet(STYLE)
        self.w = Window(self.farm)
        self.addCleanup(self.w.close)
        self.addCleanup(self.tmp.cleanup)

    def test_records_pass_syncs_trade_keepers_and_detail_names_it(self):
        pid = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,filled,remaining,avg_price,dollars,numbers) "
            "VALUES(1,'kalshi','KXBTC15M-1','Dynamic swarm','yes',"
            "'open',10,10,0.4,25,'{}')")
        self.w._records_due_work()      # not daily-due only any more
        self.assertIsNotNone(self.farm.one(
            "SELECT * FROM trade_keepers WHERE pick_id=?", (pid,)))
        self.assertIsNotNone(self.farm.one(
            "SELECT * FROM trade_record_index WHERE pick_id=?", (pid,)))
        self.w._refresh_trading()
        self.w._dyn_ids = [pid]
        self.w.dyn_table.setCurrentCell(0, 0)
        self.w._pick_detail()
        self.assertIn("Records Keeper (pick %s)" % pid,
                      self.w.dyn_detail.text())
        self.assertIn("Fast and longer history",
                      self.w.longer_history.text())


if __name__ == "__main__":
    unittest.main()
