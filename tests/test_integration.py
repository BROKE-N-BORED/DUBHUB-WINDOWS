"""Final integration: kill permission in the pick chain, Joshua's
button, the farm's own swarm, live calibration, and the window.

Paper only, no network: books are handed in or faked at the one
place a fresh book is read, and every poll below is a counted fake.
"""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm import watcher
from agent_farm.core import Farm
from agent_farm.picks import MAIN_RULE
from agent_farm.spot import make_campaign
from test_per_trade import Case, cand

CFG = {"paper_money": 1000, "campaign_money": 250, "goal_pct": 3,
       "drawdown_pct": 6, "days": 7, "vault_pct": 25, "fee_pct": 0.6,
       "slippage_pct": 0.1, "margin_pct": 0.2, "max_spacing_pct": 6,
       "arb_money": 500, "loss_policy": "CUT_LOSSES"}


class ExitPermission(Case):
    def waiting(self):
        return self.farm.q("SELECT * FROM approvals "
                           "WHERE kind='trade_exit' AND status='waiting'")

    def test_unchosen_planned_sell_executes_no_approval(self):
        pid = self.open_pick()
        out = self.monitor(pid, [[0.20, 500]], [[0.75, 500]], 0.25)
        self.assertEqual(out, [(pid, "EXIT")])
        row = self.pick(pid)
        self.assertEqual((row["state"], row["remaining"]), ("settled", 0))
        self.assertEqual(self.waiting(), [])

    def test_kill_choice_never_gates_planned_sell_by_length(self):
        pid = self.open_pick()
        numbers = dict(self.pick(pid)["numbers"], timeframe="1h",
                       timeframe_seconds=3600)
        self.farm.ex("UPDATE dynamic_picks SET numbers=? WHERE id=?",
                     (json.dumps(numbers), pid))
        self.assertEqual(
            self.monitor(pid, [[0.20, 500]], [[0.75, 500]], 0.25),
            [(pid, "EXIT")])
        self.assertEqual(self.pick(pid)["state"], "settled")
        self.assertEqual(self.waiting(), [])

    def test_coordinator_reads_either_stop_flag(self):
        self.farm.set_setting("farm_stopped", "1")   # older flag off
        self.assertEqual(self.p.evaluate([cand()], self.now), [])
        self.assertIn("stopped by you", self.pick()["reason"])


class JoshuaKill(Case):
    def test_button_only_fresh_book_part_then_rest(self):
        pid = self.open_pick()
        # A legacy waiting exit row, as the removed apparatus
        # used to write it: the Kill button must still close it
        # out honestly when the trade ends (resolve stays).
        self.farm.ex(
            "INSERT INTO approvals(kind,detail,payload,created) "
            "VALUES('trade_exit',?,?,?)",
            ("lost enough", json.dumps(
                {"trade": "kalshi-pick:%d" % pid}), self.now))
        books, bids = [], [[0.65, 30]]

        def fresh(ticker):
            books.append(ticker)
            return {"id": len(books), "ticker": ticker,
                    "receipt_ts": self.now + 60, "yes": bids,
                    "no": [[0.32, 500]]}
        self.farm.trading._record_orderbook = fresh
        refused = self.p.kill_pick_by_joshua(pid, now=self.now + 60)
        self.assertFalse(refused["ok"])
        self.assertEqual(books, [])            # no network, no sale

        part = self.farm.trading.kill_trade_by_joshua(
            "kalshi-pick:%d" % pid, now=self.now + 60, by_joshua=True)
        self.assertTrue(part["ok"] and part["partial"], part)
        self.assertEqual((part["sold"], part["remaining"]), (30, 70))
        self.assertGreater(part["fees"], 0)   # exit fees counted
        self.assertIn("stays watched", part["text"])
        self.assertNotIn("try again", part["text"])
        self.assertEqual(self.pick(pid)["state"], "open")
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM approvals WHERE status='waiting'")), 1)

        bids[:] = [[0.65, 500]]
        done = self.p.kill_pick_by_joshua(pid, now=self.now + 120,
                                          by_joshua=True)
        self.assertTrue(done["ok"] and not done["partial"], done)
        self.assertEqual(self.pick(pid)["state"], "settled")
        self.assertEqual(self.farm.q(
            "SELECT * FROM approvals WHERE status='waiting'"), [])
        self.assertEqual(books, ["M1", "M1"])  # one fresh book a press

    def test_no_buyers_and_no_fresh_prices_sell_nothing(self):
        pid = self.open_pick()
        self.farm.trading._record_orderbook = lambda ticker: {
            "id": 1, "ticker": ticker, "receipt_ts": self.now,
            "yes": [], "no": [[0.75, 500]]}
        out = self.p.kill_pick_by_joshua(pid, now=self.now,
                                         by_joshua=True)
        self.assertFalse(out["ok"])
        self.assertIn("Nobody was buying", out["reason"])
        self.assertEqual((self.pick(pid)["state"],
                          self.pick(pid)["remaining"]), ("open", 100))

        def broken(ticker):
            raise RuntimeError("feed down")
        self.farm.trading._record_orderbook = broken
        out = self.p.kill_pick_by_joshua(pid, now=self.now,
                                         by_joshua=True)
        self.assertFalse(out["ok"])
        self.assertIn("nothing was sold or guessed", out["reason"])

    def test_coin_pick_is_its_campaign_settled_once(self):
        c = make_campaign("ETH-USD", "CYCLE_GRID", dict(CFG),
                          {"price": 100.0, "state": "RANGE",
                           "atr_pct": 0.8,
                           "detail": {"atr": 0.8, "ema20": 99.0,
                                      "ema50": 97.0,
                                      "swing_high": 101.0}},
                          self.now - 3600)
        self.farm.spot._store(c)
        pid = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,dollars,numbers,external_id,monitor_state) "
            "VALUES(?,'coins','ETH-USD','Coin scanner','long','open',"
            "100,'{}',?,'HOLD')", (self.now, c["id"]))
        out = self.p.kill_pick_by_joshua(pid, now=self.now,
                                         by_joshua=True)
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.farm.spot.campaigns()[0]["state"],
                         "CLOSED")
        self.assertEqual(self.pick(pid)["state"], "settled")


class LiveCalibration(Case):
    def settled(self, ticker, close, result, duration=3600,
                outcome=None, timeframe="1h", left=1800):
        self.farm.trading.upsert_window(dict(
            self.window(ticker, close, duration), result=result,
            settlement_ts=close + 60, status="settled"))
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,model_prob,numbers,outcome_ts) "
            "VALUES(?,'kalshi',?,?,'yes','refused',0.5,0.8,?,?)",
            (close - left, ticker, MAIN_RULE,
             json.dumps({"asset": "BTC", "timeframe": timeframe,
                         "seconds_left": left}),
             close + 60 if outcome is None else outcome))

    def test_live_length_and_time_left_then_honest_fallback(self):
        for i in range(20):
            close = self.now - (20 - i) * 3600
            self.settled("H%02d" % i, close,
                         "yes" if i < 10 else "no")
        calibrated, _u, n, error, source = self.p._calibration(
            MAIN_RULE, 0.8, 0.5, self.now, "BTC", "1h",
            side="yes", seconds_left=1800)
        self.assertEqual(n, 20)
        self.assertLess(calibrated, 0.8)       # said 80, really 50
        self.assertAlmostEqual(error, 0.3)
        self.assertIn("same length, time left and 80-90% probability band", source)
        # A day market never borrows the hour or 15-minute record,
        # and another coin never borrows Bitcoin's.
        for asset, tf in (("BTC", "1d"), ("ETH", "1h")):
            _c, uncertainty, n, _e, _s = self.p._calibration(
                MAIN_RULE, 0.8, 0.5, self.now, asset, tf,
                side="yes", seconds_left=1800)
            self.assertEqual((n, uncertainty), (0, 0.08))
        # Too few live 15-minute chances: the setups' own history.
        _c, _u, n, _e, source = self.p._calibration(
            MAIN_RULE, 0.8, 0.5, self.now, "BTC", "15m",
            side="yes", seconds_left=420)
        self.assertEqual(n, 200)
        self.assertIn("pooled", source)

    def test_record_built_once_and_cut_at_each_moment(self):
        self.settled("H1", self.now - 3600, "yes")
        self.settled("H2", self.now - 1800, "yes",
                     outcome=self.now + 5000)
        t = self.farm.trading
        t._calibration_records_cache = {}
        builds, real = [], t._build_calibration_records
        t._build_calibration_records = (
            lambda include=True: builds.append(include) or real(include))
        self.assertEqual(len(t.calibration_records(
            self.now, include_history=False)), 1)
        # This minute's open pick and snapshot change nothing settled.
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,model_prob) VALUES(?,'kalshi','OPEN',?,'yes',"
            "'refused',0.7)", (self.now, MAIN_RULE))
        self.farm.ex(
            "INSERT INTO kalshi_snapshots(ticker,ts,standin,source) "
            "VALUES('OPEN',?,100000,'live')", (self.now,))
        self.assertEqual(len(t.calibration_records(
            self.now, include_history=False)), 1)
        # The future outcome joins only once its time has passed,
        # from the same built record.
        self.assertEqual(len(t.calibration_records(
            self.now + 6000, include_history=False)), 2)
        self.assertEqual(builds, [False])


class SwarmAndWatcher(Case):
    def test_farm_swarm_wired_and_kinds_never_duplicate_recording(self):
        swarm = self.farm.swarm
        self.assertIn("records_due", swarm.executors)
        self.assertIn("recording_poll", swarm.executors)
        polls = []
        swarm.executors["recording_poll"]["fn"] = (
            lambda items, c: polls.append(1) or {})
        swarm.submit("recording_poll")
        swarm.submit("money_status")
        out = swarm.run_next(kinds={"money_status"})
        self.assertEqual(out["kind"], "money_status")
        self.assertEqual(polls, [])

    def test_watcher_watches_open_trade_with_recording_off(self):
        self.open_pick()
        self.farm.set_setting("trading_recording", "0")
        self.farm.set_setting("farm_stopped", "1")
        self.farm.set_setting("trading_stopped", "1")
        polls = []
        self.farm.trading.recording_poll = lambda now=None: (
            polls.append(now) or types.SimpleNamespace(
                skipped="Emergency Stop", errors=[], snapshot=None))
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(r["polled"])
        self.assertEqual(polls, [self.now])
        self.assertTrue(r["counts"]["watching_open"])


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1",
                     "Qt env")
class WindowIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.now = time.time()
        from PySide6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        self.app.setStyleSheet(STYLE)
        self.w = Window(self.farm)
        self.said = []
        self.w._say = lambda *a: self.said.append(a)
        self.addCleanup(self.w.close)
        self.addCleanup(self.tmp.cleanup)

    def open_row(self):
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,filled,remaining,avg_price,dollars,numbers) "
            "VALUES(?,'kalshi','KXBTC15M-1',?,'yes','open',10,10,0.4,"
            "25,'{}')", (self.now, MAIN_RULE))

    def test_kill_partial_and_refused_are_honest(self):
        from PySide6.QtWidgets import QPushButton
        trade = {"key": "kalshi-pick:1", "label": "Bitcoin",
                 "lane_label": "15-minute", "detail": "Yes"}
        button = QPushButton("Kill this trade (Joshua only)")
        answers = [{"ok": False, "reason": "Nobody was buying."},
                   {"ok": True, "partial": True,
                    "text": "Sold 3 of 10. The rest stays watched."}]
        self.farm.trading.kill_trade_by_joshua = (
            lambda key, by_joshua=False: answers.pop(0))
        self.assertFalse(self.w._kill_trade(trade, button, ask=False))
        self.assertTrue(button.isEnabled())
        self.assertIn("Nobody was buying", self.said[-1][1])
        self.assertTrue(self.w._kill_trade(trade, button, ask=False))
        self.assertTrue(button.isEnabled())    # the rest is still in
        self.assertIn("Kill the rest", button.text())

    def test_questions_backup_stop_need_no_folder_no_suffix(self):
        import agent_farm.app as app
        captured = []

        class FakeThread:
            def __init__(self, window, request):
                captured.append(request)
                self.event = types.SimpleNamespace(
                    connect=lambda fn: None)
                self.finished_run = types.SimpleNamespace(
                    connect=lambda fn: None)

            def start(self):
                pass
        real, app.SwarmThread = app.SwarmThread, FakeThread
        self.addCleanup(setattr, app, "SwarmThread", real)
        self.farm.set_setting("source", "")
        other = self.farm.create_chat("Templates chat")
        picked = []
        self.w.pick_folder = lambda key: picked.append(key)
        for request in ("how much fake money do I have?",
                        "backup to /tmp/farm-backup.zip",
                        "stop everything"):
            self.w.current_chat = other
            self.w.input.setPlainText(request)
            self.w.send_btn.setEnabled(True)
            self.w.send()
        # The question is answered read-only in its own chat; only
        # the backup and stop jobs reach the swarm. Questions never
        # trade, scan, or start work.
        self.assertEqual(captured,
                         ["backup to /tmp/farm-backup.zip",
                          "stop everything"])
        messages = self.farm.q(
            "SELECT speaker,text FROM messages WHERE chat_id=? "
            "ORDER BY id", (other,))
        self.assertEqual(messages[0]["text"],
                         "how much fake money do I have?")
        self.assertTrue(messages[1]["text"])
        self.assertNotEqual(messages[1]["speaker"], "joshua")
        self.assertEqual(picked, [])
        # Real file work still asks for the folder first.
        self.w.input.setPlainText("organize my project files")
        self.w.send_btn.setEnabled(True)
        self.w.send()
        self.assertEqual(picked, ["source"])
        self.assertEqual(len(captured), 2)

    def test_retry_refusal_timer_and_quiet_records(self):
        self.farm.set_setting("source", "")
        self.w._table_id = lambda table: 123
        self.w.retry()
        self.assertIn("work folder", self.said[-1][1])

        pid = self.open_row()
        self.farm.set_setting("trading_recording", "0")
        self.farm.stop_all()
        self.w._sync_recording()
        self.assertTrue(self.w.trade_timer.isActive())
        self.farm.ex("UPDATE dynamic_picks SET state='settled' "
                     "WHERE id=?", (pid,))
        self.w._sync_recording()
        # The minute timer stays on: Kalshi off or stopped never
        # shuts down coins, records, or learning. Each lane gates
        # its own requests inside the check.
        self.assertTrue(self.w.trade_timer.isActive())
        self.farm.resume_all()

        polls = []
        self.farm.swarm.executors["recording_poll"]["fn"] = (
            lambda items, c: polls.append(1) or {})
        self.farm.swarm.submit("recording_poll")
        self.w._records_due_work()
        self.assertEqual(polls, [])            # never a second poll
        jobs = self.farm.q("SELECT kind,status FROM swarm_jobs")
        self.assertIn({"kind": "records_due", "status": "done"}, jobs)


if __name__ == "__main__":
    unittest.main()
