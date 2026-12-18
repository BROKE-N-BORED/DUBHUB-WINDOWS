"""DUBHUB home/navigation regressions from the 2026-12-16 PC audit.

Screens and functions only, in isolated data with polls stubbed and
sockets blocked. No usability claim: Joshua's PC verdict is final.
"""
import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["AGENT_FARM_DISABLE_NOTIFICATIONS"] = "1"


_real_connect = socket.socket.connect
_real_create = socket.create_connection
def _local(a):
    return isinstance(a, tuple) and str(a[0]) in ("127.0.0.1","::1","localhost","")
def _blocked(self, address, *args, **kwargs):
    if _local(address):
        return _real_connect(self, address, *args, **kwargs)
    raise OSError("network blocked in DUBHUB home tests")
def _blocked_create(address, *args, **kwargs):
    if _local(address):
        return _real_create(address, *args, **kwargs)
    raise OSError("network blocked in DUBHUB home tests")


socket.socket.connect = _blocked
socket.create_connection = _blocked_create

from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QTabWidget

from agent_farm import app as A
from agent_farm.core import Farm

QAPP = QApplication.instance() or QApplication([])
QAPP.setStyleSheet(A.STYLE)
A.Window._poll_trading = lambda w: None
A.Window._poll_open_trades = lambda w: None
A.Window._run_swarm_background = lambda w: False
A.Window._turn_watcher_on_plain = lambda w: "Watcher stubbed in tests."


def visible_text(window):
    QAPP.processEvents()
    painted = []
    from PySide6.QtWidgets import QWidget
    for w in window.findChildren(QWidget):
        if w.isVisible() and callable(getattr(w, "plain", None)):
            painted.append(w.plain())
    return "\n".join(
        [w.text() for w in window.findChildren(QLabel) if w.isVisible()]
        + [w.text() for w in window.findChildren(QPushButton)
           if w.isVisible()] + painted)


class DubhubHomeTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="dubhub-test-"))
        self.farm = Farm(self.dir)
        self.window = A.Window(self.farm)
        self.window.resize(1366, 768)
        self.window.show()
        QAPP.processEvents()
        self.addCleanup(self.window.close)

    def seed(self, amount=1000):
        now = time.time()
        self.assertTrue(self.window._start_fake_money(amount))
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,side,state,"
            "dollars,filled,avg_price,fee,model_prob,reason,plan,remaining)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now - 600, "kalshi", "KXBTC15M-TEST-1", "yes", "open",
             40.0, 100, 0.40, 0.5, 0.55, "bought", json.dumps(
                 {"stop_loss_pct": 20, "profit_pct": 30,
                  "max_loss_dollars": 40.5}), 100))
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,side,state,"
            "dollars,pnl,vault,reason,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (now - 3600, "shadow-kalshi", "KXBTC15M-TEST-0", "no",
             "settled", 20, -5.0, 0, "done", now - 3000))
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,side,state,"
            "dollars,reason) VALUES(?,?,?,?,?,?,?)",
            (now - 60, "kalshi", "KXBTC15M-TEST-2", "yes", "refused", 0,
             "Dynamic swarm: edge after fees 1.00% is below its 6.00% bar."))
        for lane in ("kalshi-15m", "coins", "polymarket", "gaps"):
            self.farm.ex(
                "INSERT OR REPLACE INTO lane_heartbeat(lane,last_check,"
                "last_ok,status,detail) VALUES(?,?,?,'ok',?)",
                (lane, now - 30, now - 30, "checked"))
        self.farm.ex(
            "INSERT INTO kalshi_windows(ticker,open_ts,close_ts,target,"
            "status,result) VALUES(?,?,?,?,?,?)",
            ("KXBTC15M-TEST-1", now - 600, now + 300, 44000, "active", ""))
        self.farm.ex(
            "INSERT INTO kalshi_snapshots(ticker,ts,standin,coinbase,kraken,"
            "bitstamp,yes_bid,yes_ask,no_bid,no_ask,seconds_left) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("KXBTC15M-TEST-1", now - 20, 44500, 44500, 44499, 44501,
             0.45, 0.47, 0.53, 0.55, 300))
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,depth,"
            "yes_bids_json,no_bids_json) VALUES(?,?,?,?,?)",
            ("KXBTC15M-TEST-1", now - 15, 1,
             json.dumps([[0.45, 500]]), json.dumps([[0.53, 500]])))
        self.window.refresh_all()

    def test_first_run_nothing_preselected_one_click(self):
        self.assertTrue(self.window.first_run.isVisible())
        self.assertFalse(any(b.isChecked() for b in
                             self.window.first_run_buttons.values()))
        self.assertEqual(self.window.model(), "")
        self.assertTrue(self.window._start_fake_money(1000))
        self.assertTrue(self.window.home_body.isVisible())
        self.assertEqual(self.window.state["started"], 1000)
        # Never overwrite an account that already exists.
        self.assertFalse(self.window._start_fake_money(100))

    def test_four_screens_no_tabs_tree_or_banner(self):
        self.seed()
        # Phase 2 added the Accounts screen (all accounts, lane
        # records, proof status) between Trades and Learning.
        self.assertEqual(list(self.window.pages),
                         ["Home", "Trades", "Accounts", "Learning",
                          "Work", "Settings"])
        self.assertEqual(self.window.findChildren(QTabWidget), [])
        self.assertEqual(self.window.windowTitle(), "DUBHUB")
        for name in A.SCREENS:
            self.assertTrue(self.window.show_screen(name))
            self.assertEqual(self.window.screen_name, name)

    def test_home_shows_money_trades_hive_chat_and_math_adds_up(self):
        self.seed()
        text = visible_text(self.window)
        for needle in ("Running between checks", "YOUR BALANCE",
                       "Cash", "In trades", "finished net",
                       "Bitcoin 15-minute", "Coordinator",
                       "Emergency Stop", "Last check",
                       "HISTORY — newest first", "No profit is proven",
                       "exit fees out"):
            self.assertIn(needle, text)
        for gone in ("CASH FREE", "Torus", "Spiral", "PAST MARKETS"):
            self.assertNotIn(gone, text)
        for banned in ("Agent Farm", "shadow", "Shadow", "KXBTC15M",
                       "Creep Board", "Trade by hand", "Real Trading Is Off"):
            self.assertNotIn(banned, text)
        state = self.window.state
        # cash + put in + set aside + open change == worth, by construction
        marked = sum(t["worth"] if t["worth"] is not None else t["cost"]
                     for t in state["open_trades"])
        self.assertAlmostEqual(state["cash"] + marked + state["vault"],
                               state["worth"], places=2)
        self.assertEqual(state["finished"], -5.0)
        self.assertEqual(len(state["open_trades"]), 1)

    def test_no_open_trades_says_looking_with_last_check(self):
        self.assertTrue(self.window._start_fake_money(500))
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,side,state,"
            "dollars,reason) VALUES(?,?,?,?,?,?,?)",
            (time.time(), "coins", "BTC-USD", "long", "refused", 0,
             "clearance -0.1% is under the real edge bar"))
        self.window.refresh_all()
        text = visible_text(self.window)
        self.assertIn("No open trades — the hive is looking.", text)
        self.assertIn("Last check", text)

    def test_questions_never_trade_or_start_jobs(self):
        self.seed()
        before = (self.farm.one("SELECT COUNT(*) c FROM dynamic_picks")["c"],
                  self.farm.one("SELECT COUNT(*) c FROM runs")["c"])
        for question in ("What trades are open?", "How is the money doing?",
                         "Should it buy Bitcoin now?", "Show my trades"):
            self.window.input.setPlainText(question)
            self.assertTrue(self.window.send())
            self.assertTrue(self.window.chat_result.text())
        after = (self.farm.one("SELECT COUNT(*) c FROM dynamic_picks")["c"],
                 self.farm.one("SELECT COUNT(*) c FROM runs")["c"])
        self.assertEqual(before, after)

    def test_trades_filters_and_refusal_reason(self):
        self.seed()
        self.window.show_screen("Trades")
        text = visible_text(self.window)
        self.assertIn("Open now (1)", text)
        self.assertIn("not a good enough deal after fees", text)
        self.assertIn("planned sells are automatic", text)
        self.window._set_lane_filter("coins")
        self.assertIn("Open now (0)", visible_text(self.window))
        self.window._set_lane_filter("gaps")
        self.assertIn("Price gaps", visible_text(self.window))

    def test_no_change_notes_are_not_approvals(self):
        self.seed()
        self.farm.ex(
            "INSERT INTO approvals(kind,detail,payload,status,created) "
            "VALUES('dreaming','Dreaming proposes Kalshi 15m "
            "extra_edge = 0.000, with replay evidence.','','waiting','x')")
        self.window.refresh_all()
        self.assertEqual(self.window.state["approvals"], [])
        self.assertEqual(self.window.state["no_change_notes"], 1)
        self.assertFalse(self.window.needs_btn.isVisible())

    def test_emergency_stop_is_one_button_and_resumes(self):
        self.seed()
        self.assertTrue(self.window._stop_everything())
        self.assertTrue(self.window.state["stopped"])
        self.assertEqual(self.window.stop_btn.text(), "Resume")
        self.assertIn("stay watched", visible_text(self.window))
        self.assertTrue(self.window._resume_all(ask=False))
        self.assertFalse(self.window.state["stopped"])

    def test_refresh_is_bounded_and_fast(self):
        self.seed()
        started = time.monotonic()
        for name in A.SCREENS:
            self.window.show_screen(name)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_auto_refresh_snapshot_shows_new_finish(self):
        self.seed()
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,side,state,"
            "dollars,filled,avg_price,fee,pnl,reason,outcome_ts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time()-300,"kalshi","KXBTC15M-NEW","yes","settled",
             10,20,.5,0,5,"done",time.time()))
        self.window._refresh_now()
        self.assertEqual(self.window.state["finished"],0.0)
        self.assertIn("finished net",visible_text(self.window))

    def test_settings_has_no_numeric_form(self):
        self.seed()
        self.window.show_screen("Settings")
        text = visible_text(self.window)
        for needle in ("Fake money", "Background watcher", "Backup",
                       "Repair information", "Emergency Stop"):
            self.assertIn(needle, text)
        from PySide6.QtWidgets import QLineEdit, QSpinBox
        visible = [w for w in self.window.findChildren(QLineEdit)
                   if w.isVisible()]
        self.assertLessEqual(len(visible), 1)
        self.assertEqual([w for w in self.window.findChildren(QSpinBox)
                          if w.isVisible()], [])


if __name__ == "__main__":
    unittest.main()
