"""v1.8 slice: one Ask-me-first alert per exit, and the daily report.

No network, no real desktop: notifiers are counters, the recording
poll is a stub that pauses a trade the way the real check does, and
the window test turns desktop bubbles off by name.
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock
from datetime import date, datetime, time as day_time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import watcher
from agent_farm.alerts import (desktop_notify, sync_exit_alerts,
                               urgent_exit_state)
from agent_farm.core import Farm
from agent_farm.daily_report import daily_report
from agent_farm.plain import plain_summary

LIMITS = {"allowance": "1000", "per_trade": "50", "exposure": "200",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "75", "vault_pct": "25"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        # A fixed local day, built from local midnight, so the test
        # says the same thing in every time zone.
        self.day = date(2026, 12, 15)
        self.start = datetime.combine(self.day, day_time.min).timestamp()
        self.now = self.start + 14 * 3600
        self.calls = []

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def notifier(self, title, body):
        self.calls.append((title, body))
        return {"status": "sent", "detail": "Desktop notification sent."}

    def pick(self, lane="kalshi", symbol="KXBTC15M-1", state="open",
             created=None, fill_ts=None, outcome_ts=None, filled=10,
             pnl=None, seconds=900, external=None, learning=None,
             side="yes"):
        numbers = {"timeframe_seconds": seconds}
        if learning:
            numbers["learning_reason"] = learning
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,reason,filled,pnl,dollars,numbers,fill_ts,"
            "outcome_ts,external_id,monitor_state) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.now - 3600 if created is None else created, lane,
             symbol, "Dynamic swarm", side, state, "saved", filled, pnl,
             25, json.dumps(numbers), fill_ts, outcome_ts, external,
             "PAUSE" if state == "open" else "DONE"))

    def ask(self, pick_id, now=None, reason="This trade lost enough "
            "under its own plan."):
        out = self.farm.trading.request_exit_approval(
            "kalshi-pick:%s" % pick_id, "kalshi", "kalshi-15m",
            reason=reason, label="KXBTC15M-1 yes",
            now=self.now if now is None else now)
        return dict(out, action="ask")


class Alerts(Base):
    def test_one_alert_per_episode_no_spam_and_on_the_record(self):
        pid = self.pick()
        first = self.ask(pid)
        self.assertEqual(first["action"], "ask")
        for minute in range(5):
            # The plan keeps saying exit every minute; the approval
            # and the alert both stay the one already made.
            self.ask(pid, self.now + minute * 60)
            out = sync_exit_alerts(self.farm, self.now + minute * 60,
                                   self.notifier)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Nothing was sold", self.calls[0][1])
        rows = self.farm.q("SELECT * FROM trade_exit_alerts")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["approval_id"], rows[0]["pick_id"],
                          rows[0]["notification"]),
                         (first["approval_id"], pid, "sent"))
        self.assertTrue(out["urgent"] and out["count"] == 1)
        self.assertEqual(out["new"], [])
        roles = self.farm.q("SELECT * FROM dynamic_roles "
                            "WHERE pick_id=? AND verdict='alert'", (pid,))
        self.assertEqual(len(roles), 1)
        self.assertEqual(roles[0]["role"], "Exit Manager")
        self.assertEqual(json.loads(roles[0]["numbers"])["approval_id"],
                         first["approval_id"])
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM trading_audit WHERE kind='exit_alert'")), 1)
        # A second process on the same record alerts nobody again.
        again = Farm(self.dir)
        try:
            sync_exit_alerts(again, self.now + 600, self.notifier)
        finally:
            again.close()
        self.assertEqual(len(self.calls), 1)

    def test_resolved_episode_then_a_new_exit_alerts_again(self):
        pid = self.pick()
        self.ask(pid)
        sync_exit_alerts(self.farm, self.now, self.notifier)
        self.farm.trading.resolve_exit_approvals(
            "kalshi-pick:%s" % pid, "Finished by itself.")
        out = sync_exit_alerts(self.farm, self.now + 60, self.notifier)
        self.assertFalse(out["urgent"])
        self.assertIsNotNone(self.farm.one(
            "SELECT resolved_ts FROM trade_exit_alerts")["resolved_ts"])
        second = self.ask(pid, self.now + 120,
                          "The pick stopped looking profitable.")
        sync_exit_alerts(self.farm, self.now + 120, self.notifier)
        sync_exit_alerts(self.farm, self.now + 180, self.notifier)
        self.assertEqual(len(self.calls), 2)
        rows = self.farm.q("SELECT * FROM trade_exit_alerts ORDER BY id")
        self.assertEqual([r["approval_id"] for r in rows][1],
                         second["approval_id"])
        self.assertIsNone(rows[1]["resolved_ts"])

    def test_two_trades_one_banner_and_a_coin_pick_is_found(self):
        self.ask(self.pick())
        cid = self.farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "start_money,cash,vault,fees,started,params,lots) "
            "VALUES('spot','ETH-USD','grid','ACTIVE',100,90,0,0,?,"
            "'{}','[]')", (self.now,))
        coin = self.pick(lane="coins", symbol="ETH-USD", external=cid,
                         seconds=86400)
        self.farm.trading.request_exit_approval(
            "coins-campaign:%s" % cid, "coins", reason="Goal hit.",
            label="ETH-USD", now=self.now)
        out = sync_exit_alerts(self.farm, self.now, self.notifier)
        self.assertEqual((out["count"], len(self.calls)), (2, 2))
        self.assertIn("1 more fake trade needs you too", out["banner"])
        self.assertEqual(self.farm.one(
            "SELECT pick_id FROM trade_exit_alerts WHERE trade=?",
            ("coins-campaign:%s" % cid,))["pick_id"], coin)

    def test_notification_unavailable_or_broken_never_fails(self):
        self.assertEqual(desktop_notify("t", "b", which=lambda n: None)
                         ["status"], "unavailable")
        pid = self.pick(); self.ask(pid)
        def broken(title, body):
            raise RuntimeError("no desktop")
        out = sync_exit_alerts(self.farm, self.now, broken)
        self.assertTrue(out["urgent"])           # banner does not care
        self.assertEqual(self.farm.one(
            "SELECT notification FROM trade_exit_alerts")
            ["notification"], "failed")
        # And it is still one alert, not a retry every minute.
        sync_exit_alerts(self.farm, self.now + 60, self.notifier)
        self.assertEqual(self.calls, [])

    def test_notify_send_is_an_argument_list_and_bounded(self):
        seen = {}
        def runner(cmd, **kw):
            seen.update(cmd=cmd, kw=kw)
            return types.SimpleNamespace(returncode=0, stderr="")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_FARM_DISABLE_NOTIFICATIONS", None)
            out = desktop_notify("Agent Farm", "$(touch /tmp/x); rm -rf / "
                                 + "x" * 900, runner=runner,
                                 which=lambda n: "/usr/bin/notify-send")
        self.assertEqual(out["status"], "sent")
        self.assertIsInstance(seen["cmd"], list)
        self.assertNotIn("shell", seen["kw"])
        self.assertEqual(seen["kw"]["timeout"], 3)
        self.assertLessEqual(len(seen["cmd"][-1]), 400)
        self.assertIn("--urgency=critical", seen["cmd"])

    def test_urgent_first_screen_even_under_emergency_stop(self):
        self.farm.trading.picks.save_settings(LIMITS)
        self.farm.trading.picks.set_enabled(True)
        self.farm.set_setting("trading_recording", "1")
        pid = self.pick()
        self.assertFalse(plain_summary(self.farm, self.now)["urgent"])
        self.ask(pid)
        self.farm.set_setting("farm_stopped", "1")
        s = plain_summary(self.farm, self.now)
        self.assertEqual(s["running"], "Needs you now")
        self.assertIn("Nothing was sold", s["doing"])
        self.assertEqual((s["action_key"], s["action_button"]),
                         ("exit_approval", "Decide now"))
        self.assertTrue(s["urgent"] and s["stopped"])
        # Reading the summary made no alert and sent nothing.
        self.assertEqual(urgent_exit_state(self.farm)["count"], 1)
        self.assertEqual(self.farm.q(
            "SELECT name FROM sqlite_master "
            "WHERE name='trade_exit_alerts'"), [])

    def test_watcher_alerts_once_with_the_app_closed(self):
        pid = self.pick()
        self.farm.set_setting("trading_recording", "1")
        polls = []
        def poll(now=None):
            polls.append(now)
            self.ask(pid, now)      # what the real check does
            return types.SimpleNamespace(skipped="", errors=[],
                                         snapshot={"ts": now})
        self.farm.trading.recording_poll = poll
        r = watcher.watcher_cycle(self.farm, self.now, self.notifier)
        self.assertTrue(r["ok"] and r["alerts"]["urgent"])
        self.assertTrue(r["detail"].startswith("NEEDS YOU NOW"))
        r = watcher.watcher_cycle(self.farm, self.now + 60, self.notifier)
        self.assertEqual((len(polls), len(self.calls)), (2, 1))
        self.assertEqual(r["counts"]["exit_alerts_waiting"], 1)
        self.assertEqual(r["counts"]["exit_alerts_new"], 0)
        beat = self.farm.one("SELECT * FROM lane_heartbeat "
                             "WHERE lane='watcher'")
        self.assertIn("NEEDS YOU NOW", beat["detail"])

    def test_watcher_survives_a_broken_desktop(self):
        pid = self.pick(); self.ask(pid)
        self.farm.set_setting("trading_recording", "1")
        self.farm.trading.recording_poll = lambda now=None: \
            types.SimpleNamespace(skipped="", errors=[],
                                  snapshot={"ts": now})
        r = watcher.watcher_cycle(
            self.farm, self.now,
            lambda t, b: (_ for _ in ()).throw(OSError("no bus")))
        self.assertTrue(r["ok"] and r["alerts"]["urgent"])


class Daily(Base):
    def role(self, pid, role, reason, numbers):
        self.farm.ex("INSERT INTO dynamic_roles(pick_id,seq,role,"
                     "verdict,reason,numbers,ts) VALUES(?,?,?,?,?,?,?)",
                     (pid, 16, role, "pass", reason,
                      json.dumps(numbers), self.now))

    def test_numbers_lanes_learning_and_errors(self):
        h = 3600
        p1 = self.pick(state="settled", pnl=-5, fill_ts=self.start + h,
                       outcome_ts=self.start + 2 * h)
        self.pick(symbol="KXBTCD-1", state="settled", pnl=12,
                  created=self.start - 20 * h, fill_ts=self.start - 19 * h,
                  outcome_ts=self.start + 3 * h, seconds=86400)
        cid = self.farm.ex(
            "INSERT INTO spot_campaigns(id,book,product,strategy,state,"
            "start_money,cash,vault,fees,started,last_ts,params,lots) "
            "VALUES(99,'spot','ETH-USD','grid','CLOSED',100,103,0,0,?,?,"
            "'{}','[]')", (self.start + h, self.start + 4 * h))
        self.pick(lane="coins", symbol="ETH-USD", state="settled", pnl=3,
                  fill_ts=self.start + h, outcome_ts=self.start + 4 * h,
                  external=cid, seconds=86400)
        p4 = self.pick(symbol="KXBTC15M-2", state="refused", filled=0,
                       created=self.start + 5 * h,
                       learning="Learned from the graded record: 3 "
                                "similar finished trades are behind, "
                                "so this gets less.")
        p5 = self.pick(lane="coins", symbol="SOL-USD", state="refused",
                       filled=0, created=self.start + 6 * h, seconds=86400)
        self.farm.ex("INSERT INTO spot_campaigns(book,product,strategy,"
                     "state,start_money,cash,vault,fees,started,last_ts,"
                     "params,lots) VALUES('spot','BTC-USD','grid',"
                     "'ACTIVE',100,90,0,0,?,?,'{}','[]')",
                     (self.start + 7 * h, self.start + 7 * h))
        self.farm.ex("INSERT INTO kalshi_paper(book,ticker,side,contracts,"
                     "entry_ts,entry_price,entry_fee,exit_ts,pnl,state) "
                     "VALUES('old','KXBTC15M-0','yes',10,?,0.5,0.1,?,2,"
                     "'settled')", (self.start + h, self.start + 2 * h))
        self.farm.trading.audit("risk_refusal", "Too much at once.",
                                {}, ts=self.start + 8 * h)
        for i, ok in enumerate((1, 0, 0)):
            self.farm.ex("INSERT INTO arb_scans(ts,book,product,"
                         "executable,reason) VALUES(?,'arb','BTC',?,'x')",
                         (self.start + i * h, ok))
        self.farm.ex("INSERT INTO income(day,lane,amount,note) "
                     "VALUES(?,?,40,'sale')", (self.day.isoformat(), "x"))
        self.farm.ex("INSERT INTO income(day,lane,amount,note) "
                     "VALUES(?,?,-5,'fee')", (self.day.isoformat(), "x"))
        self.farm.ex("INSERT INTO money_items(lane,name,status,updated) "
                     "VALUES('templates','Pack','ready',?)",
                     (self.day.isoformat() + " 10:00:00",))
        self.role(p1, "Grader", "Finished behind.", {"pnl": -5})
        self.role(p1, "Memory/Dreaming",
                  "Finished behind $5.00 after fees. One trade alone "
                  "changes no rule.", {"pnl": -5})
        self.role(p4, "Grader", "Skipped pick checked with no money.",
                  {"shadow_pnl": -0.02})
        self.role(p4, "Grader", "Skipped pick checked with no money.",
                  {"shadow_pnl": -0.02})       # same pick, counted once
        self.role(p5, "Grader", "Skipped pick checked with no money.",
                  {"shadow_pnl": 0.01})
        self.farm.set_setting("trading_recording", "1")
        self.farm.trading.heartbeat("kalshi-15m", "error",
                                    "The price feed did not answer.",
                                    {}, now=self.now, ok=False)
        for lane in ("kalshi-longer", "coins", "kalshi-5m"):
            self.farm.trading.heartbeat(lane, "ok", "Checked.", {},
                                        now=self.now, ok=True)
        r = daily_report(self.farm, now=self.now)
        b = r["by_lane"]
        self.assertEqual((b["kalshi-15m"]["net"], b["kalshi-15m"]["taken"],
                          b["kalshi-15m"]["skipped"],
                          b["kalshi-15m"]["finished"]), (-5, 1, 1, 1))  # older test and legacy refusal stay separate
        self.assertEqual((b["kalshi-longer"]["net"],
                          b["kalshi-longer"]["taken"]), (12, 0))
        # The mirrored campaign is its pick, counted once; the open
        # unmirrored one is taken, not finished.
        self.assertEqual((b["coins"]["net"], b["coins"]["taken"],
                          b["coins"]["skipped"], b["coins"]["finished"]),
                         (3, 2, 1, 1))
        self.assertEqual((b["older-test"]["net"], b["older-test"]["taken"], b["older-test"]["finished"]), (2, 1, 1))
        self.assertEqual((r["taken"], r["skipped"]), (3, 2))
        self.assertEqual(r["best_lane"]["key"], "kalshi-longer")
        self.assertEqual((b["income"]["net"], b["income"]["finished"]),
                         (35, 2))          # real, and never "best fake"
        self.assertEqual((b["gaps"]["checks"], b["gaps"]["net"]), (3, 0))
        self.assertEqual(b["templates"]["changed"], 1)
        self.assertEqual((r["learned"]["graded_taken"],
                          r["learned"]["graded_skipped"],
                          r["learned"]["skipped_would_win"],
                          r["learned"]["skipped_would_lose"]), (1, 2, 1, 1))
        self.assertNotIn("Changed for similar picks", r["text"])  # words alone are not an applied change
        self.assertIn("The price feed did not answer.", r["text"])
        self.assertIn("Fake money and real money stay separate", r["text"])
        self.assertIn("A check is not a trade", r["text"])
        self.assertFalse(r["empty"])

    def test_empty_day_and_local_boundaries(self):
        r = daily_report(self.farm, now=self.start - 5 * 86400 + 3600,
                         day="2026-12-10")
        self.assertTrue(r["empty"])
        self.assertIn("Nothing happened this day", r["text"])
        self.assertIn("Best fake-money lane: none yet", r["text"])
        self.assertIn("Recording is off", r["text"])
        self.assertIn("Nothing new was graded", r["text"])
        self.pick(state="refused", filled=0, created=self.start - 1)
        self.pick(symbol="KXBTC15M-2", state="refused", filled=0,
                  created=self.start)
        self.pick(symbol="KXBTC15M-3", state="refused", filled=0,
                  created=self.start + 86400)   # next local day
        r = daily_report(self.farm, now=self.now)
        self.assertEqual(r["skipped"], 1)
        self.assertEqual(r["date"], "2026-12-15")

    def test_all_lost_says_lost_the_least_and_old_gaps_are_not_invented(self):
        self.pick(state="settled", pnl=-9, fill_ts=self.start,
                  outcome_ts=self.start + 3600)
        self.pick(lane="coins", symbol="ETH-USD", state="settled", pnl=-2,
                  fill_ts=self.start, outcome_ts=self.start + 3600,
                  seconds=86400)
        r = daily_report(self.farm, now=self.now + 3 * 86400,
                         day=self.day)
        self.assertEqual(r["best_lane"]["key"], "coins")
        self.assertIn("lost the least", r["best_text"])
        self.assertIn("gap ledger keeps them", r["text"])


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class WindowAlerts(Base):
    def test_banner_decision_path_and_report_button(self):
        os.environ["AGENT_FARM_DISABLE_NOTIFICATIONS"] = "1"
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        self.farm.trading.picks.save_settings(LIMITS)
        self.farm.trading.picks.set_enabled(True)
        pid = self.pick()
        approval = self.ask(pid)["approval_id"]
        w = Window(self.farm)       # recording off: no price check
        w.resize(1366, 768); w.show(); app.processEvents()
        try:
            self.assertTrue(w.urgent_frame.isVisible())
            self.assertIn("NEEDS YOU NOW", w.urgent_label.text())
            self.assertEqual(w.plain_running.text(), "Needs you now")
            self.assertEqual(w.guide_next_btn.text(), "Decide now")
            self.assertEqual(len(self.farm.q(
                "SELECT * FROM trade_exit_alerts")), 1)
            w.refresh_all(); app.processEvents()   # still one
            self.assertEqual(len(self.farm.q(
                "SELECT * FROM trade_exit_alerts")), 1)
            d = w._exit_decision_dialog()
            self.assertIn(approval, d.kill_buttons)
            self.assertEqual(d.later_btn.text(),
                             "Not now — leave it paused")
            d.close()
            # Approve and Reject both route to the decision, never to
            # the ordinary path, and the approval stays waiting.
            seen = []
            w._show_exit_decisions = lambda i=None: seen.append(i)
            w._table_id = lambda table: approval
            w.approve_picked(); w.reject_picked()
            self.assertEqual(seen, [approval, approval])
            self.assertEqual(self.farm.one(
                "SELECT status FROM approvals WHERE id=?", (approval,))
                ["status"], "waiting")
            self.assertEqual(w.daily_btn.text(), "Today's report")
            report = w._daily_report_dialog()
            self.assertIn("MADE OR LOST, LANE BY LANE",
                          report.report_text.toPlainText())
            report.close()
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()
