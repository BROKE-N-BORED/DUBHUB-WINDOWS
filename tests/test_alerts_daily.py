"""Engine alerts and the daily report.

The Ask-me-first exit-alert apparatus this file used to prove was
removed in the v2.4.2 merge (planned sells execute on the trade's
own plan; the only manual close is his Kill button). What stays
proved here: the desktop notifier's manners, the live engine-alert
sync the watcher carries in its heartbeat (broken records stay
loud), and the daily report.

No network, no real desktop: notifiers are counters and the
recording poll is a stub.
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
from agent_farm.alerts import desktop_notify, engine_alerts
from agent_farm.core import Farm
from agent_farm.daily_report import daily_report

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

class Alerts(Base):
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

    def test_desktop_notify_unavailable_is_plain(self):
        self.assertEqual(desktop_notify("t", "b", which=lambda n: None)
                         ["status"], "unavailable")

    def _stub_poll(self):
        self.farm.trading.recording_poll = lambda now=None: \
            types.SimpleNamespace(skipped="", errors=[],
                                  snapshot={"ts": now})

    def test_watcher_carries_engine_alerts_in_its_heartbeat(self):
        # v2.4.2 merge: what the watcher syncs is the live
        # engine-alert system. A broken records chain is loud in
        # the heartbeat until it resolves; nothing else is
        # invented.
        self._stub_poll()
        self.farm.trading.audit("check", "saved", {}, ts=self.now)
        self.farm.ex("UPDATE trading_audit SET payload=? "
                     "WHERE id=(SELECT MIN(id) FROM trading_audit)",
                     (json.dumps({"tampered": True}),))
        with mock.patch.dict(
                os.environ, {"AGENT_FARM_DISABLE_NOTIFICATIONS": "1"}):
            r = watcher.watcher_cycle(self.farm, self.now, self.notifier)
        self.assertTrue(r["ok"])
        self.assertTrue(r["alerts"]["urgent"])
        self.assertEqual(r["counts"]["engine_alerts_waiting"], 1)
        self.assertEqual(len(engine_alerts(self.farm)), 1)
        self.assertEqual(engine_alerts(self.farm)[0]["kind"],
                         "broken_records")

    def test_watcher_with_nothing_wrong_alerts_nothing(self):
        self._stub_poll()
        with mock.patch.dict(
                os.environ, {"AGENT_FARM_DISABLE_NOTIFICATIONS": "1"}):
            r = watcher.watcher_cycle(self.farm, self.now, self.notifier)
        self.assertTrue(r["ok"])
        self.assertFalse(r["alerts"]["urgent"])
        self.assertEqual(r["counts"]["engine_alerts_waiting"], 0)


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


if __name__ == "__main__":
    unittest.main()
