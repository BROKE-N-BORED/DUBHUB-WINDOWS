"""Lane D: emergency stop screen, money lanes, who is working,
incremental refresh. Plain reads run anywhere; window tests need
the Qt env, like the rest of the suite."""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.plain import (effective_kill_policy, existing_trades,
                              kill_choices, money_lanes, plain_summary,
                              stop_state_plain, swarm_plain)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.now = time.time()

    def tearDown(self):
        self.tmp.cleanup()

    def pick(self, lane="kalshi", symbol="KXBTC15M-1", state="settled",
             pnl=None, filled=0, fee=0, exit_fee=0, dollars=25,
             numbers=None, external=None, side="yes"):
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,reason,filled,pnl,fee,exit_fee,dollars,numbers,"
            "external_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.now, lane, symbol, "Careful Learner", side, state,
             "done", filled, pnl, fee, exit_fee, dollars,
             json.dumps(numbers or {}), external))

    def campaign(self, product="ETH-USD", state="CLOSED", start=100,
                 cash=110, vault=0, fees=1.0):
        return self.farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "loss_policy,start_money,cash,vault,realized,fees,hwm,"
            "started,ends,params,lots) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("spot", product, "grid", state, "", start, cash, vault,
             cash + vault - start, fees, start, self.now, self.now,
             "{}", "[]"))


class StopPlain(Base):
    def test_setting_fallback_and_backend(self):
        class Bare:
            def get_setting(self, key, default=""):
                return "1" if key == "farm_stopped" else default
        self.assertTrue(stop_state_plain(Bare())["stopped"])
        self.assertFalse(stop_state_plain(self.farm)["stopped"])
        self.farm.stop_all()
        state = stop_state_plain(self.farm)
        self.assertTrue(state["stopped"])
        self.assertIn("No new trades or work", state["banner"])
        self.assertIn("Coins stay watched", state["banner"])
        self.assertIn("nothing was dumped", state["banner"])

    def test_first_screen_says_stop_plainly(self):
        self.farm.stop_all()
        s = plain_summary(self.farm, self.now)
        self.assertEqual(s["running"], "Emergency Stop is on")
        self.assertIn("Open coins stay watched", s["doing"])
        self.assertIn("press Resume", s["need"])
        self.assertIsNone(s["action_key"])


class ExistingAndChoices(Base):
    def test_only_trades_already_had_with_backend_keys(self):
        pid = self.pick(state="open", filled=10)
        self.pick(symbol="KXBTC15M-2", state="pending")  # never bought
        cid = self.campaign(state="ACTIVE", cash=90)
        self.pick(lane="coins", symbol="ETH-USD", state="open",
                  filled=1, external=cid)
        loose = self.campaign(product="SOL-USD", state="SUSPENDED")
        old = self.farm.ex(
            "INSERT INTO kalshi_paper(book,ticker,side,contracts,"
            "entry_ts,entry_price,entry_fee,state) "
            "VALUES('paper','KXBTC15M-9','no',10,?,0.4,0.1,'open')",
            (self.now,))
        trades = existing_trades(self.farm)
        keys = [t["key"] for t in trades]
        self.assertEqual(keys, ["kalshi-pick:%d" % pid,
                                "coins-campaign:%d" % cid,
                                "kalshi-paper:%d" % old,
                                "coins-campaign:%d" % loose])

    def test_unchosen_is_ask_trade_beats_lane(self):
        # The record is the emergency_kill_choices setting since
        # the exit-permission table went with its apparatus
        # (v2.4.2 merge); kill_choices already fell back to it.
        pid = self.pick(state="open", filled=10)
        trade = existing_trades(self.farm)[0]
        self.assertEqual(effective_kill_policy(trade, kill_choices(
            self.farm)), ("ask", "not chosen"))
        self.farm.set_setting(
            "emergency_kill_choices",
            json.dumps({"lanes": {"kalshi-15m": "auto"}}))
        self.assertEqual(effective_kill_policy(trade, kill_choices(
            self.farm)), ("auto", "lane"))
        self.farm.set_setting(
            "emergency_kill_choices",
            json.dumps({"lanes": {"kalshi-15m": "auto"},
                        "trades": {"kalshi-pick:%d" % pid: "ask"}}))
        self.assertEqual(effective_kill_policy(trade, kill_choices(
            self.farm)), ("ask", "trade"))


class MoneyLanes(Base):
    def test_six_lanes_never_mixed(self):
        self.pick(pnl=12.5, filled=10, fee=0.5, exit_fee=0.25)
        self.pick(symbol="KXBTC15M-2", pnl=-4, filled=10, fee=0.5)
        self.pick(symbol="KXBTC15M-3", state="refused")
        self.pick(symbol="KXBTC-1H", pnl=30, filled=10, fee=1,
                  numbers={"timeframe_seconds": 3600})
        cid = self.campaign()          # mirrored: counted once
        self.pick(lane="coins", symbol="ETH-USD", pnl=10, filled=1,
                  fee=1, external=cid)
        self.campaign(product="SOL-USD", cash=95, fees=2)
        for ok in (1, 0, 0):
            self.farm.ex(
                "INSERT INTO arb_scans(ts,book,product,direction,"
                "quantity,buy_vwap,sell_vwap,net,executable,reason) "
                "VALUES(?,'arb','ETH-USD','a',1,1,1,5,?,'')",
                (self.now - 120, ok))
        self.farm.upsert_money("templates", "Pack A", "ready to sell")
        self.farm.upsert_money("templates", "Pack B", "blocked",
                               blocked_on="cover")
        self.farm.record_income("templates", 40, "sale")
        self.farm.trading.heartbeat("kalshi-15m", "ok",
                                    now=self.now - 60)
        lanes = {x["key"]: x for x in money_lanes(self.farm, self.now)}
        self.assertEqual(list(lanes),
                         ["kalshi-15m", "kalshi-longer", "coins",
                          "polymarket", "gaps", "templates", "income"])
        x = lanes["kalshi-15m"]
        self.assertEqual((x["made"], x["lost"], x["fees"],
                          x["skipped_safety"], x["needs_you"]),
                         (12.5, 4.0, 1.25, 1, 0))
        # A bumped heartbeat with no prices saved is not freshness.
        self.assertIn("No prices fetched", x["freshness"])
        self.assertEqual(lanes["kalshi-longer"]["made"], 30)
        self.assertEqual((lanes["coins"]["made"], lanes["coins"]["lost"],
                          lanes["coins"]["fees"]), (10, 5, 3))
        gaps = lanes["gaps"]
        self.assertEqual((gaps["made"], gaps["skipped_safety"]), (0, 2))
        self.assertIn("A check is not a trade", gaps["note"])
        self.assertEqual((lanes["templates"]["made"],
                          lanes["templates"]["blocked"]), (0, 1))
        self.assertEqual(lanes["income"]["made"], 40)


class SwarmLine(Base):
    def fake(self, status):
        # The window reads the farm's own swarm, so that is the fake.
        self.farm.swarm = types.SimpleNamespace(status=lambda: status)

    def test_coordinator_leads_workers_plain(self):
        self.fake({
            "coordinator": {"name": "Main Base", "doing": "running the farm",
                            "status": "working"},
            "leads": [{"name": "Trading Lead", "status": "idle",
                       "workers": [{"name": "Eyes", "task": "watching Bitcoin",
                                    "status": "running"}]}],
            "workers": [{"name": "Packer", "status": "idle"}]})
        s = swarm_plain(self.farm)
        self.assertTrue(s["available"])
        self.assertIn("Main Base", s["line"])
        self.assertIn("Eyes — watching Bitcoin", s["line"])
        self.assertIn("Trading Lead (lead)", s["details"])
        self.assertIn("Packer (worker)", s["details"])

    def test_nobody_and_flat_shapes(self):
        self.fake({"agents": []})
        self.assertIn("nobody right now", swarm_plain(self.farm)["line"])


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class WindowTests(Base):
    def setUp(self):
        super().setUp()
        from PySide6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        self.app.setStyleSheet(STYLE)
        self.w = Window(self.farm)
        self.w._say = lambda *a: None
        self.addCleanup(self.w.close)

    def test_banner_stop_resume_and_dialog(self):
        w = self.w
        pid = self.pick(state="open", filled=10)
        self.campaign(state="ACTIVE", cash=90)
        self.assertTrue(w.stop_btn.isEnabled())
        self.assertFalse(w.resume_btn.isEnabled())
        self.assertTrue(w._stop_everything(show=False))
        self.assertIn("Emergency Stop is on", w.stop_label.text())
        self.assertIn("nothing was dumped", w.stop_label.text())
        self.assertFalse(w.stop_btn.isEnabled())
        self.assertTrue(w.resume_btn.isEnabled())
        d = w._emergency_dialog()
        self.assertEqual(len(d.trades), 2)
        for controls in list(d.lane_controls.values()) + \
                list(d.trade_controls.values()):
            self.assertFalse(any(b.isChecked()
                                 for b in controls.values()))
        text = w._choices_text(w._choices_from(d), d.trades)
        self.assertIn("ask me first", text)
        self.assertIn("not chosen", text)
        d.lane_controls["kalshi-15m"]["auto"].setChecked(True)
        d.trade_controls["kalshi-pick:%d" % pid]["ask"].setChecked(True)
        self.assertTrue(w._save_kill_choices(d, ask=False))
        saved = kill_choices(self.farm)
        self.assertEqual(saved["lanes"]["kalshi-15m"], "auto")
        self.assertEqual(saved["trades"]["kalshi-pick:%d" % pid], "ask")
        self.assertIn("Nothing was killed", d.status.text())
        killed = []
        self.farm.trading.kill_trade_by_joshua = (
            lambda key, by_joshua=False:
            killed.append((key, by_joshua))
            or {"ok": True, "partial": False, "text": "ended"})
        self.assertTrue(w._kill_trade(d.trades[0], ask=False))
        self.assertEqual(killed, [("kalshi-pick:%d" % pid, True)])
        self.assertTrue(w._resume_all(ask=False))
        self.assertIn("off", w.stop_label.text())

    def test_incremental_refresh_and_timings(self):
        w = self.w
        w._show_tab("Money Board")
        self.app.processEvents()
        calls = []
        for name in ("_refresh_guide", "_refresh_chat_screen",
                     "_refresh_trading", "_refresh_tasks",
                     "_refresh_money", "_refresh_approvals",
                     "_refresh_settings"):
            setattr(w, name, lambda n=name: calls.append(n))
        w.refresh_all()
        self.assertEqual(calls, ["_refresh_money"])
        self.assertIn("Money Board", w.refresh_timings["last"])
        calls.clear()
        w.refresh_all(full=True)
        self.assertNotIn("_refresh_settings", calls)
        self.assertEqual(len(calls), 6)

    def test_money_settings_labels_backup(self):
        w = self.w
        self.farm.record_income("templates", 40, "sale")
        w._show_tab("Money Board"); self.app.processEvents()
        self.assertGreaterEqual(w.lane_table.rowCount(), 6)
        self.assertEqual(w.income_table.currentRow(), -1)
        self.assertTrue(w._undo_income(ask=False))
        self.assertEqual(self.farm.income_total(), 0)
        w.hide_labels_box.setChecked(True)
        self.assertEqual(self.farm.get_setting("swarm_show_labels"), "0")
        self.assertIn("Who is working", w.swarm_line.text())
        self.assertTrue(w._backup(str(Path(self.tmp.name) / "b.zip")))
        self.assertTrue((Path(self.tmp.name) / "b.zip").exists())
        self.assertTrue(hasattr(w, "watcher_on_btn"))
        self.assertTrue(hasattr(w, "restore_btn"))


if __name__ == "__main__":
    unittest.main()
