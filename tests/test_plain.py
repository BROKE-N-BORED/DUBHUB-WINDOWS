"""The first screen says what matters, without trading jargon."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.plain import plain_reason, plain_summary

LIMITS = {"allowance": "1000", "per_trade": "50", "exposure": "200",
          "trade_loss_pct": "35", "profit_pct": "40", "correlation": "75", "vault_pct": "25"}
JARGON = ("kelly", "exposure", "calibration", "calibrated", "hierarchy",
          "allocator", "order book", "edge bar", "vault")


class Plain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.now = time.time()

    def ready(self):
        self.farm.trading.picks.save_settings(LIMITS)
        self.farm.trading.picks.set_enabled(True)
        self.farm.set_setting("trading_recording", "1")

    def pick(self, state="refused", pnl=None, filled=0, reason=None):
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,state,"
            "reason,filled,pnl,vault,dollars) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (self.now, "kalshi", "W", "Careful Learner", state,
             reason or "Careful Learner: edge after fees 1.00% is "
                       "below its 5.00% bar.",
             filled, pnl, 0, 0))

    def assert_plain(self, summary):
        front = " ".join(str(summary[k]) for k in
                         ("running", "money_line", "result", "doing", "need"))
        for word in JARGON:
            self.assertNotIn(word, front.lower())

    def test_needs_action_when_nothing_is_set_up(self):
        s = plain_summary(self.farm, self.now)
        self.assertEqual(s["running"], "Nothing is running yet")
        self.assertIn("One click: pick a fake-money amount", s["need"])
        self.assertIsNone(s["action_key"])
        self.assert_plain(s)

    def test_running_no_trades_says_why_it_skipped(self):
        self.ready(); self.pick(); self.pick()
        s = plain_summary(self.farm, self.now)
        self.assertIn("Kalshi on", s["running"])
        self.assertEqual((s["started"], s["current"], s["cash"]),
                         ("$1000.00", "$1000.00", "$1000.00"))
        self.assertEqual((s["taken"], s["skipped"], s["result"]),
                         ("0", "2", "$0.00"))
        self.assertIn("not a good enough deal after fees", s["doing"])
        self.assertTrue(s["need"].startswith("No."))
        self.assert_plain(s)

    def test_win_and_loss(self):
        self.ready()
        self.pick("settled", pnl=12.5, filled=10, reason="done")
        s = plain_summary(self.farm, self.now)
        self.assertEqual(s["result"], "Made $12.50")
        self.assertEqual(s["current"], "$1012.50")
        self.pick("settled", pnl=-20, filled=10, reason="done")
        s = plain_summary(self.farm, self.now)
        self.assertEqual(s["result"], "Lost $7.50")
        self.assertEqual((s["taken"], s["current"]), ("2", "$992.50"))
        self.assert_plain(s)

    def test_paused_starts_again_by_itself(self):
        self.ready()
        self.farm.set_setting("trading_kalshi_paused_until",
                              repr(self.now + 900))
        again = Farm(self.dir)
        s = plain_summary(again, self.now)
        self.assertIn("Kalshi paused until", s["running"])
        self.assertIn("start again by itself", s["doing"])
        self.assertTrue(s["need"].startswith("No."))
        self.assert_plain(s)

    def test_saved_reasons_become_plain(self):
        self.assertEqual(plain_reason("No real depth at a passing price"),
                         "There was not enough for sale at a good price.")
        self.assertEqual(plain_reason("Shown price and real prices do not match."),
                         "The shown price and the real prices for sale did not match.")


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class PlainWindow(unittest.TestCase):
    setUp = Plain.setUp
    pick = Plain.pick
    def test_first_screen_and_details(self):
        from PySide6.QtWidgets import QApplication, QLabel
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        self.farm.trading.picks.save_settings(LIMITS)
        self.farm.trading.picks.set_enabled(True)
        self.pick()
        w = Window(self.farm)  # recording off here: no price check
        self.farm.set_setting("trading_recording", "1")
        w._refresh_guide(); w.resize(1366, 768); w.show(); app.processEvents()
        self.assertIn("Kalshi on", w.plain_running.text())
        self.assertEqual(w.plain_cards["cash"].text(), "$1000.00")
        self.assertTrue(w.start_details.isHidden())
        self.assertTrue(w.dyn_details.isHidden())
        front = " ".join(x.text() for x in w.tabs.widget(0).findChildren(QLabel)
                         if x.isVisible())
        for word in JARGON:
            self.assertNotIn(word, front.lower())
        w.details_btn.click(); app.processEvents()
        self.assertFalse(w.start_details.isHidden())
        self.assertEqual(w.details_btn.text(), "Hide details")
        w.close()


if __name__ == "__main__":
    unittest.main()
