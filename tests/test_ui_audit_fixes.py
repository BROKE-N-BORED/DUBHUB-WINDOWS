"""UI audit regressions. Fake database only; connections are blocked."""
import json
import os
import socket
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from agent_farm import app
from agent_farm.core import Farm
from agent_farm.plain import (answer_chat, heartbeat_from_db, idle_cash_reason,
                              lane_health, money_use, plain_summary,
                              search_everything, strategy_plain)


_real_connect = socket.socket.connect
_real_create = socket.create_connection


def _local(address):
    return isinstance(address, tuple) and str(address[0]) in (
        "127.0.0.1", "::1", "localhost", "")


def _blocked(self, address, *args, **kwargs):
    if _local(address):
        return _real_connect(self, address, *args, **kwargs)
    raise OSError("network blocked in UI audit tests")


def _blocked_create(address, *args, **kwargs):
    if _local(address):
        return _real_create(address, *args, **kwargs)
    raise OSError("network blocked in UI audit tests")


socket.create_connection = _blocked_create
socket.socket.connect = _blocked
QAPP = QApplication.instance() or QApplication([])


def seed(farm, now=None):
    now = time.time() if now is None else now
    for key, value in {
            "dyn_allowance": 1000, "dyn_per_trade": 300,
            "dyn_exposure": 500, "dyn_trade_loss_pct": 20,
            "dyn_profit_pct": 10, "dyn_correlation": 450,
            "dyn_vault_pct": 10, "dyn_enabled": 1,
            "trading_recording": 1, "spot_continuous": 1,
            "trading_kalshi_paused_until": now + 3600,
            "spot_paper_money": 500, "arb_paper_money": 500}.items():
        farm.set_setting(key, str(value))
    campaigns = []
    for product, money, lots, price, target, expected, seconds in (
            ("BTC-USD", 300,
             [{"level": 95000, "money": 180, "qty": .0019, "cost": 180},
              {"level": 92000, "money": 120, "qty": 0, "cost": 0}],
             96000, 36, 18, 21600),
            ("ETH-USD", 100,
             [{"level": 3000, "money": 100, "qty": 0, "cost": 0}],
             3150, 14, 9, 14400)):
        params = {"target_dollars": target,
                  "expected_dollars_per_day": expected,
                  "cycle_seconds": seconds, "worst_dollars": 45}
        campaigns.append(farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "start_money,cash,vault,realized,fees,started,ends,params,lots,"
            "last_price,last_ts) VALUES('spot-paper',?,'GRID','ACTIVE',?,?,?,"
            "0,1.2,?,?,?,?,?,?)",
            (product, money, money - sum(x["cost"] for x in lots), 0,
             now - 3600, now + seconds, json.dumps(params), json.dumps(lots),
             price, now - 30)))
        farm.ex("INSERT INTO spot_scans(ts,product,state,passed,price,bid,ask,"
                "spread_pct,volume_usd,atr_pct,spacing_pct,reasons) "
                "VALUES(?,?,'RANGE',1,?,?,?,?,1000000,2,1,'')",
                (now - 30, product, price, price - 1, price + 1, .02))
    for symbol, dollars, cid, target, expected, seconds in (
            ("BTC-USD", 300, campaigns[0], 36, 18, 21600),
            ("ETH-USD", 100, campaigns[1], 14, 9, 14400)):
        farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,rule,side,state,"
                "dollars,max_loss,caps,reason,numbers,external_id,plan) "
                "VALUES(?, 'coins',?,'Dynamic swarm','long','open',?,45,"
                "'per-trade cap','good after fees',?,?,?)",
                (now - 3600, symbol, dollars,
                 json.dumps({"target_dollars": target,
                             "expected_dollars_per_day": expected,
                             "cycle_seconds": seconds,
                             "strategy": "GRID"}), cid, "{}"))
    farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,rule,side,state,"
            "dollars,fee,pnl,reason,numbers,outcome_ts) VALUES"
            "(?, 'kalshi-15m','BTC','Dynamic swarm','yes','settled',50,2,-12,"
            "'finished below target','{}',?)", (now - 7200, now - 3600))
    farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,rule,state,reason,"
            "numbers) VALUES(?, 'coins','LTC-USD','Dynamic swarm','refused',"
            "'edge after fees was too small','{}')", (now - 60,))
    farm.ex("INSERT INTO kalshi_windows(ticker,open_ts,close_ts,target,status,"
            "source) VALUES('KXBTC-FAKE',?,?,97000,'closed','live')",
            (now - 8100, now - 7200))
    farm.ex("INSERT INTO kalshi_snapshots(ticker,ts,standin,yes_bid,yes_ask,"
            "no_bid,no_ask,seconds_left,source) VALUES"
            "('KXBTC-FAKE',?,96000,.4,.42,.56,.58,0,'live')", (now - 7200,))
    farm.ex("INSERT INTO arb_scans(ts,book,product,direction,quantity,"
            "buy_vwap,sell_vwap,net,executable,reason) VALUES"
            "(?, 'arb-paper','BTC-USD','buy here sell there',.01,96000,96100,"
            "-2,0,'fees eat the gap')", (now - 86400,))
    farm.ex("INSERT INTO approvals(kind,detail,payload,status,created) "
            "VALUES('shell','Run a local check','printf fake','waiting',"
            "'2026-12-15 18:00')")
    farm.ex("INSERT INTO approvals(kind,detail,payload,status,created) "
            "VALUES('note','Old finished note','','approved','2026-12-14')")
    farm.ex("INSERT INTO money_items(lane,name,status,blocked_on,path,updated) "
            "VALUES('services','Dashboard setup','ready','needs a listing',"
            "?, '2026-12-15')", (str(farm.data_dir / "service.txt"),))
    (farm.data_dir / "BTC-template-notes.txt").write_text("fake")
    farm.set_setting("trading_last_backtest", json.dumps({
        "ts": now - 3600, "setup": "Saved setup", "windows": 80,
        "history_windows": 100, "trade_count": 9, "net": -4,
        "fees": 3, "status": "Not proven."}))
    return now


class UIAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(self.tmp.name)
        self.now = seed(self.farm)
        self.old_poll = app.Window._poll_trading
        app.Window._poll_trading = lambda window: None
        self.addCleanup(setattr, app.Window, "_poll_trading", self.old_poll)
        self.said = []
        self.old_say = app.Window._say
        app.Window._say = lambda w, title, text: self.said.append((title, text))
        self.addCleanup(setattr, app.Window, "_say", self.old_say)
        self.w = app.Window(self.farm)
        self.addCleanup(self.w.close)
        self.w.resize(1366, 720); self.w.show(); QAPP.processEvents()

    def test_fit_banner_details_groups_and_hive(self):
        # 2.0.0: four screens, no tabs/tree/banner (old 9-tab test
        # retired with the window it described).
        self.assertLessEqual(self.w.minimumSizeHint().width(), 1366)
        self.assertLessEqual(self.w.minimumSizeHint().height(), 768)
        # Phase 2 added the Accounts screen between Trades and
        # Learning; the list follows the shipped chrome.
        self.assertEqual(list(self.w.pages),
                         ["Home", "Trades", "Accounts", "Learning",
                          "Work", "Settings"])
        self.assertEqual(self.w.windowTitle(), "DUBHUB")

    def test_lane_truth_money_strategy_and_books(self):
        health = {x["key"]: x for x in lane_health(self.farm, self.now)}
        self.assertEqual(health["coins"]["state"], "running")
        self.assertIn("paused until", health["kalshi"]["state"])
        self.assertIn("last good price", health["coins"]["line"])
        self.assertEqual(heartbeat_from_db(self.farm, self.now)["source"], "database")
        use = money_use(self.farm, self.now)
        self.assertEqual((use["bought"], use["reserved"]), (180, 220))
        plain = plain_summary(self.farm, self.now)
        self.assertIn("Actually bought $180.00", plain["money_line"])
        self.assertIn("Reserved waiting $220.00", plain["money_line"])
        self.assertNotIn("working", plain["money_line"].lower())
        self.assertIn("nothing recent was good enough",
                      idle_cash_reason(self.farm, self.now))
        # One allowance now: no overlapping books to warn about.
        self.assertTrue(plain["books"])
        self.assertIn("waiting to buy", answer_chat(
            self.farm, "what trades do I have?", now=self.now).lower())
        self.assertIn("target $36.00", answer_chat(
            self.farm, "what is the strategy?", now=self.now))
        tiny = strategy_plain({"symbol": "BTC-USD", "numbers": json.dumps({
            "target_dollars": 1.14, "cycle_seconds": 7 * 86400})})
        self.assertTrue(tiny["tiny"]); self.assertIn("not a meaningful", tiny["line"])
        self.farm.set_setting("dyn_exposure", "400")
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,rule,state,"
                     "reason,numbers) VALUES(?, 'coins','SOL-USD','x','refused',"
                     "'shared cap: $0.01 room left','{}')", (self.now,))
        self.assertIn("not cap-blocked", idle_cash_reason(self.farm, self.now))  # legacy exposure never read

    def test_chat_questions_have_no_side_effects(self):
        before = (self.farm.one("SELECT COUNT(*) c FROM dynamic_picks")["c"],
                  self.farm.one("SELECT COUNT(*) c FROM tasks")["c"])
        for question, word in (
                ("what trades do I have?", "Bitcoin"),
                ("how did today go?", "today"),
                ("why am I losing?", "finished"),
                ("coins vs Kalshi?", "Coins"),
                ("why are you buying so little?", "actually bought")):
            self.assertIn(word.lower(), answer_chat(
                self.farm, question, now=self.now).lower())
        self.w.input.setPlainText("what is running?")
        self.w.input.submitted.emit()
        self.assertEqual(before,
                         (self.farm.one("SELECT COUNT(*) c FROM dynamic_picks")["c"],
                          self.farm.one("SELECT COUNT(*) c FROM tasks")["c"]))
        found = search_everything(self.farm, "BTC")
        self.assertTrue({"Trades", "Files"} <= {x["group"] for x in found})


if __name__ == "__main__":
    unittest.main()
