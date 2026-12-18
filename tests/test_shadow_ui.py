"""Shadow/proof screen: held first, plain counts, read-only.

Throwaway databases only, no provider requests. Window tests need
the Qt env, like the rest of the suite.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.plain import plain_summary, shadow_plain
from agent_farm.shadow import COIN_VOL, KALSHI_T12, ensure_variants

LIMITS = {"allowance": "1000", "per_trade": "50", "exposure": "200",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "75", "vault_pct": "25"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.now = time.time()

    def seed(self):
        f, now = self.farm, self.now
        f.trading.picks.save_settings(LIMITS)
        f.set_setting("entries_hold", "1")
        f.set_setting("entries_hold_reason", "test hold")
        f.set_setting("trading_recording", "1")
        f.set_setting("spot_continuous", "1")
        ensure_variants(f, now=now - 86400)
        f.ex("INSERT INTO shadow_decisions VALUES(?,?,?,?,?,?)",
             (KALSHI_T12, "KXBTC15M-1", "1", now - 120,
              "no_edge", "{}"))
        for vid, lane, symbol, ts, pnl in (
                (KALSHI_T12, "kalshi", "KXBTC15M-0", now - 7200, -4.0),
                (KALSHI_T12, "kalshi", "KXBTC15M-9", now - 3600, 1.5),
                (COIN_VOL, "coins", "BTC", now - 86400, -0.7)):
            f.ex("INSERT INTO shadow_picks(variant_id,lane,symbol,"
                 "side,signal_ts,decision_ts,state,pnl,reason,"
                 "created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (vid, lane, symbol, "yes", ts, ts, "closed", pnl,
                  "seed", ts, ts))
        f.ex("INSERT INTO shadow_lane_state VALUES(?,?,?,?,?)",
             (COIN_VOL, "BTC", now - 86400, now - 300, "seed"))


class ShadowPlain(Base):
    def test_first_screen_held_shadow_counts_not_proven(self):
        self.seed()
        s = plain_summary(self.farm, self.now)
        self.assertIn("New trades are HELD by the entries hold",
                      s["held_line"])
        self.assertIn("nothing was sold", s["held_line"])
        self.assertIn("Prices are still being saved", s["shadow_line"])
        self.assertIn("4 strategies being tested", s["shadow_line"])
        self.assertIn("3 pretend trades so far, 3 finished, "
                      "lost $3.20 in shadow", s["shadow_line"])
        self.assertIn("never real money", s["shadow_line"])
        self.assertIn("Not proven yet.", s["shadow_line"])
        self.assertIn("Started with $1000.00", s["money_line"])
        # Held never invites switching an unproven test on.
        self.assertTrue(s["need"].startswith("No."))
        self.assertIsNone(s["action_key"])

    def test_per_strategy_plain_details_behind_click(self):
        self.seed()
        shadow = shadow_plain(self.farm, self.now)
        self.assertEqual(len(shadow["strategies"]), 4)
        by = {s["variant_id"]: s for s in shadow["strategies"]}
        t12 = by[KALSHI_T12]
        self.assertIn("12 minutes left", t12["name"])
        self.assertIn("2 pretend trades", t12["counts"])
        self.assertIn("1 win, 1 loss", t12["counts"])
        self.assertIn("1,100 pretend trades", t12["sample"])
        self.assertIn("No proof bar is set yet", t12["bar"])
        self.assertIn("not good enough after fees", t12["last"])
        self.assertIn("Data last checked", t12["freshness"])
        self.assertEqual(t12["proof"], "Not proven yet.")
        front = " ".join(t12[k] for k in
                         ("name", "what", "counts", "sample", "bar",
                          "last", "freshness"))
        self.assertNotIn(KALSHI_T12, front)
        self.assertIn(KALSHI_T12, t12["details"])
        self.assertIn("Fees:", t12["details"])
        self.assertIn("past test", t12["details"])
        self.assertIn("many months", by[COIN_VOL]["sample"])
        for s in shadow["strategies"]:
            self.assertFalse(s["qualified"])

    def test_waiting_approval_still_needs_joshua(self):
        self.seed()
        self.farm.ex("INSERT INTO approvals(kind,detail,status) "
                     "VALUES('exit','seed','waiting')")
        s = plain_summary(self.farm, self.now)
        self.assertTrue(s["need"].startswith("Yes."))
        self.assertEqual(s["action_key"], "approvals")

    def test_absent_and_empty_tables_are_safe(self):
        for table in ("shadow_picks", "shadow_decisions",
                      "shadow_lane_state", "strategy_proof_records",
                      "strategy_registry"):
            self.farm.ex("DROP TABLE IF EXISTS " + table)
        shadow = shadow_plain(self.farm, self.now)
        self.assertEqual(shadow["strategies"], [])
        self.assertIn("No shadow tests are set up yet",
                      shadow["summary"])
        self.assertIn("shadow_line", plain_summary(self.farm,
                                                   self.now))


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1",
                     "Qt env")
class ShadowWindow(Base):
    def test_read_only_and_fits_1366x768(self):
        from PySide6.QtWidgets import (QApplication, QCheckBox,
                                       QComboBox, QLineEdit,
                                       QPushButton, QScrollArea)
        self.seed()
        # The window polls on open; a test never asks a provider.
        import types
        self.farm.trading.recording_poll = lambda: types.SimpleNamespace(
            skipped="offline test", errors=[])
        self.farm.trading.open_trade_poll = lambda: {}
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        w = Window(self.farm); self.addCleanup(w.close)
        w.resize(1366, 768); w.show(); app.processEvents()
        self.assertIn("HELD", w.shadow_held_label.text())
        self.assertIn("Not proven yet", w.shadow_summary_label.text())
        w._show_trading("shadow"); app.processEvents()
        self.assertLessEqual(w.width(), 1366)
        self.assertLessEqual(w.height(), 768)
        self.assertIsInstance(w.trading_pages["shadow"], QScrollArea)
        buttons = w.shadow_page.findChildren(QPushButton)
        self.assertTrue(buttons)
        self.assertLessEqual({b.text() for b in buttons},
                             {"Show details", "Hide details"})
        for kind in (QCheckBox, QComboBox, QLineEdit):
            self.assertEqual(w.shadow_page.findChildren(kind), [])
        self.assertFalse(any(b.isChecked() for b in buttons))


if __name__ == "__main__":
    unittest.main()
