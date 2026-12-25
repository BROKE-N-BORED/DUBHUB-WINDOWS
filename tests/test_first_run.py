"""Fresh first run: one explained click, nothing preselected."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.plain import books_table, plain_summary


class FreshPlain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")

    def test_fresh_never_says_paper_trades_are_on(self):
        s = plain_summary(self.farm)
        self.assertEqual(s["running"], "Nothing is running yet")
        self.assertIn("No fake money is set up yet", s["held_line"])
        self.assertNotIn("New paper trades are ON", s["held_line"])
        self.assertIn("One click", s["need"])
        self.assertTrue(all(v is None for v in
                            self.farm.trading.picks.settings().values()))

    def test_money_note_never_adds_bought_on_top(self):
        p = self.farm.trading.picks
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        p.save_settings({"allowance": "1000", "trade_loss_pct": "35",
                         "profit_pct": "40", "vault_pct": "25"})
        # Partly bought open trade: the old free+bought+reserved
        # equation double-counted the unfilled part.
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,dollars,reason,numbers,filled,remaining,avg_price,"
            "fee) VALUES(1,'kalshi','T','r','yes','open',50,'x','{}',"
            "100,100,.45,.01)")
        note = [b for b in books_table(self.farm)
                if b["key"] == "main"][0]["note"]
        self.assertIn("never extra money on top", note)
        self.assertNotIn("Free + bought", note)


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class FreshWindow(FreshPlain):
    def test_one_click_starts_fake_money_only(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        import agent_farm.app as A
        app.setStyleSheet(A.STYLE)
        polls = []
        original = A.Window._poll_trading
        A.Window._poll_trading = lambda w: polls.append(1)
        watcher = A.Window._turn_watcher_on_plain
        A.Window._turn_watcher_on_plain = (
            lambda w: "Background watcher: ON (test stub).")
        self.addCleanup(setattr, A.Window,
                        "_turn_watcher_on_plain", watcher)
        self.addCleanup(setattr, A.Window, "_poll_trading", original)
        w = A.Window(self.farm)
        w.resize(1366, 768); w.show(); app.processEvents()
        self.assertTrue(w.first_run.isVisible())
        # The whole choice is on screen at 1366x768, no scrolling.
        top = w.first_run.mapTo(w, w.first_run.rect().topLeft()).y()
        self.assertLessEqual(top + w.first_run.height(), 768)
        self.assertEqual(w.first_amount.text(), "")
        self.assertFalse(any(b.isChecked()
                             for b in w.first_run_buttons.values()))
        # A bad custom amount starts nothing and says so in place.
        w.first_amount.setText("abc")
        self.assertFalse(w._start_fake_money())
        self.assertTrue(w.first_run_error.isVisible())
        self.assertIsNone(self.farm.trading.picks.summary()["allowance"])
        w.first_run_buttons[20].click(); app.processEvents()
        p = self.farm.trading.picks
        self.assertTrue(p.enabled())
        self.assertEqual(self.farm.get_setting("trading_recording"), "1")
        limits = p.effective_limits()
        # The lead first-run offer is the fresh-start amount
        # ($20 since v2.4.17), and the old global bounds are
        # gone by design: no per-trade / exposure / correlation
        # numbers at all, so no hidden choke of any size.
        self.assertEqual((limits["allowance"], limits["per_trade"],
                          limits["exposure"], limits["correlation"]),
                         (20, None, None, None))
        self.assertFalse(w.first_run.isVisible())
        self.assertEqual(w.plain_cards["cash"].text(), "$20.00")
        self.assertEqual(w.plain_cards["bought"].text(), "$0.00")
        self.assertTrue(polls)
        spot = self.farm.spot
        self.assertEqual(spot.missing(), [])
        self.assertEqual(spot.missing(arb=True), [])
        # The old separate spot/arb cash keys stay blank under
        # the unified money model; the allowance is the only cash.
        self.assertEqual((spot.settings()["paper_money"],
                          spot.settings()["arb_money"],
                          spot.settings()["loss_policy"]),
                         (None, None, "CUT_LOSSES"))
        self.assertEqual(self.farm.get_setting("spot_continuous"), "1")
        self.assertIn("watcher: ON", w.start_watcher_label.text())
        # Never overwrites money already set up.
        self.assertFalse(w._start_fake_money(100))
        self.assertEqual(p.summary()["allowance"], 20)
        # Automatic boxes show the real limits and cannot go stale.
        w._show_trading("picks"); app.processEvents()
        self.assertFalse(w.dyn_fields["per_trade"].isEnabled())
        self.assertEqual(w.dyn_fields["exposure"].text(), "800")
        w.dyn_fields["allowance"].setText("500")
        self.assertTrue(w._save_dynamic(), w.trading_status.text())
        self.assertEqual(p.effective_limits()["exposure"], 400)
