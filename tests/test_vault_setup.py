"""Set-aside is Joshua's 75%, automatic on every install.

Joshua set the set-aside percent to 75% on his Linux PC on
2026-12-18 (dyn_vault_pct=75, vault_pct_chosen=1,
vault_pct_origin=joshua). The Windows edition is an identical
twin of the Linux edition -- same program, same settings -- so
75% is the percent in force everywhere, period. These tests pin
that: a fresh start sets 75% automatically with NO percent
typed anywhere, an existing install that never chose a percent
gets 75% applied automatically on the launch path (no prompt,
no choice card), and the SET ASIDE card stays on the Home money
bar at $0.00 once sweeps are on.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.money import (choose_vault_pct, chosen_vault_pct,
                              ensure_vault_pct, start_fake_money,
                              unified_money, vault_setup_needed,
                              vault_status)

NOW = 1_800_000_000.0


def settle(farm, pnl, tag="pick"):
    """One open Kalshi pick finished through the app's own
    settlement funnel, picks._finish."""
    farm.ex(
        "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
        "group_key,state,price,edge,dollars,contracts,filled,"
        "remaining,avg_price,fee,numbers,plan,reason,pnl,vault,"
        "outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
        "?,?,?,?)",
        (NOW - 7200, "kalshi", "KXBTC15M-T", "R", "yes", "g",
         "open", .20, .05, 21.0, 100, 100, 0, .20, 1.0, "{}",
         "{}", tag, 0, 0, None))
    row = farm.q("SELECT * FROM dynamic_picks ORDER BY id DESC "
                 "LIMIT 1")[0]
    row["pnl"] = pnl
    farm.trading.picks._finish(row, NOW, "settled")
    return farm.q("SELECT vault FROM dynamic_picks WHERE id=?",
                  (row["id"],))[0]["vault"]


def make_unchosen(farm):
    """Turn a started account back into a legacy un-chosen one:
    the shape of an install started before the percent was part
    of setup (Fauve's laptop)."""
    farm.set_setting("dyn_vault_pct", "")
    farm.set_setting("vault_pct_chosen", "")
    farm.set_setting("vault_pct_origin", "")


class FarmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)


class FreshStartSets75Automatically(FarmCase):
    def test_start_records_joshuas_75_with_no_percent_typed(self):
        r = start_fake_money(self.farm, 20, start_watcher=False,
                             now=NOW)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["vault_pct"], 75.0)
        self.assertEqual(self.farm.get_setting("dyn_vault_pct"),
                         "75")
        self.assertEqual(self.farm.get_setting("vault_pct_chosen"),
                         "1")
        self.assertEqual(self.farm.get_setting("vault_pct_origin"),
                         "joshua")
        self.assertEqual(chosen_vault_pct(self.farm), 75.0)
        self.assertFalse(vault_setup_needed(self.farm))
        status = vault_status(self.farm)
        self.assertTrue(status["sweeps_on"])
        self.assertFalse(status["off_by_choice"])
        self.assertEqual(status["pct_origin"], "joshua")
        self.assertIn("Joshua set that percent himself",
                      status["plain"])
        self.assertIn("75%", status["plain"])

    def test_win_sweeps_75_and_a_loss_never_touches_it(self):
        # Joshua's decisive simulation: fresh $20, no percent
        # typed anywhere -> +$2.00 win sweeps exactly $1.50.
        start_fake_money(self.farm, 20, start_watcher=False,
                         now=NOW)
        swept = settle(self.farm, 2.00, "win")
        self.assertAlmostEqual(swept, 1.50, places=6)
        m = unified_money(self.farm.db, NOW)
        self.assertAlmostEqual(m["vault"], 1.50, places=6)
        self.assertAlmostEqual(m["cash"], 20.50, places=6)
        self.assertAlmostEqual(m["worth"], 22.00, places=6)
        swept = settle(self.farm, -1.50, "loss")
        self.assertAlmostEqual(swept, 0.0, places=6)
        m = unified_money(self.farm.db, NOW)
        self.assertAlmostEqual(m["vault"], 1.50, places=6)
        self.assertAlmostEqual(m["cash"], 19.00, places=6)
        self.assertAlmostEqual(m["worth"], 20.50, places=6)

    def test_explicit_percent_still_records(self):
        # The backend parameter survives for callers that pass a
        # percent on purpose; the automatic default is 75.
        r = start_fake_money(self.farm, 20, start_watcher=False,
                             now=NOW, vault_pct=50)
        self.assertTrue(r["ok"], r)
        self.assertEqual(chosen_vault_pct(self.farm), 50.0)

    def test_bad_percent_starts_nothing(self):
        r = start_fake_money(self.farm, 20, start_watcher=False,
                             now=NOW, vault_pct=140)
        self.assertFalse(r["ok"])
        self.assertIsNone(unified_money(self.farm.db, NOW))
        self.assertEqual(self.farm.get_setting("vault_pct_chosen"),
                         "")


class ExistingAccountGets75Automatically(FarmCase):
    def test_unchosen_account_is_detected(self):
        start_fake_money(self.farm, 20, start_watcher=False,
                         now=NOW)
        make_unchosen(self.farm)
        self.assertEqual(chosen_vault_pct(self.farm), 0.0)
        self.assertTrue(vault_setup_needed(self.farm))

    def test_ensure_applies_75_and_touches_no_money(self):
        start_fake_money(self.farm, 100, start_watcher=False,
                         now=NOW)
        make_unchosen(self.farm)
        settle(self.farm, 3.00, "win before upgrade")
        before = unified_money(self.farm.db, NOW)
        self.assertTrue(ensure_vault_pct(self.farm))
        self.assertEqual(self.farm.get_setting("dyn_vault_pct"),
                         "75")
        self.assertEqual(self.farm.get_setting("vault_pct_chosen"),
                         "1")
        self.assertEqual(self.farm.get_setting("vault_pct_origin"),
                         "joshua")
        # Applied once: a second launch changes nothing.
        self.assertFalse(ensure_vault_pct(self.farm))
        self.assertFalse(vault_setup_needed(self.farm))
        after = unified_money(self.farm.db, NOW)
        for key in ("started", "cash", "vault", "worth"):
            self.assertAlmostEqual(after[key], before[key],
                                   places=6, msg=key)
        # And wins from here on sweep at Joshua's 75%.
        swept = settle(self.farm, 2.00, "win after upgrade")
        self.assertAlmostEqual(swept, 1.50, places=6)

    def test_ensure_does_not_overwrite_a_chosen_percent(self):
        start_fake_money(self.farm, 20, start_watcher=False,
                         now=NOW)
        r = choose_vault_pct(self.farm, 30, origin="joshua")
        self.assertTrue(r["ok"], r)
        self.assertFalse(ensure_vault_pct(self.farm))
        self.assertEqual(chosen_vault_pct(self.farm), 30.0)

    def test_paused_percent_is_not_mistaken_for_never_chosen(self):
        # 'pause set aside' clears the chosen flag and keeps
        # the percent on record. The upgrade path must never
        # silently undo that pause by re-applying 75%.
        start_fake_money(self.farm, 20, start_watcher=False,
                         now=NOW)
        r = choose_vault_pct(self.farm, 25, origin="joshua")
        self.assertTrue(r["ok"], r)
        self.farm.set_setting("vault_pct_chosen", "")
        self.assertEqual(chosen_vault_pct(self.farm), 0.0)
        self.assertFalse(vault_setup_needed(self.farm))
        self.assertFalse(ensure_vault_pct(self.farm))
        self.assertEqual(self.farm.get_setting("dyn_vault_pct"),
                         "25")
        self.assertEqual(chosen_vault_pct(self.farm), 0.0)

    def test_ensure_on_unstarted_account_does_nothing(self):
        self.assertFalse(ensure_vault_pct(self.farm))
        self.assertEqual(self.farm.get_setting("vault_pct_chosen"),
                         "")


class ChosenPercentUnchanged(FarmCase):
    """Regression: an install with a percent already chosen --
    Joshua's PC shape, 75% set by him -- behaves exactly as
    before."""

    def test_75_percent_by_hand_sweeps_75(self):
        start_fake_money(self.farm, 100, start_watcher=False,
                         now=NOW)
        self.farm.set_setting("dyn_vault_pct", "75")
        self.farm.set_setting("vault_pct_chosen", "1")
        self.farm.set_setting("vault_pct_origin", "joshua")
        self.assertFalse(vault_setup_needed(self.farm))
        swept = settle(self.farm, 2.00, "win")
        self.assertAlmostEqual(swept, 1.50, places=6)
        status = vault_status(self.farm)
        self.assertEqual(status["pct_origin"], "joshua")
        self.assertTrue(status["sweeps_on"])
        self.assertIn("Joshua set that percent himself",
                      status["plain"])


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1",
                     "Qt env")
class SetupWindow(FarmCase):
    def setUp(self):
        super().setUp()
        from PySide6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        import agent_farm.app as A
        self.A = A
        self.app.setStyleSheet(A.STYLE)
        self._poll = A.Window._poll_trading
        A.Window._poll_trading = lambda w: None
        watcher = A.Window._turn_watcher_on_plain
        A.Window._turn_watcher_on_plain = (
            lambda w: "Background watcher: ON (test stub).")
        self.addCleanup(setattr, A.Window,
                        "_turn_watcher_on_plain", watcher)
        self.addCleanup(setattr, A.Window, "_poll_trading",
                        self._poll)

    def window(self):
        w = self.A.Window(self.farm)
        self.addCleanup(w.close)
        w.resize(1366, 768)
        w.show()
        self.app.processEvents()
        return w

    def test_first_run_has_no_percent_field_and_sets_75(self):
        w = self.window()
        self.assertTrue(w.first_run.isVisible())
        self.assertFalse(hasattr(w, "first_vault_pct"))
        self.assertFalse(hasattr(w, "vault_setup"))
        self.assertTrue(w._start_fake_money(20))
        self.assertEqual(self.farm.get_setting("dyn_vault_pct"),
                         "75")
        self.assertEqual(self.farm.get_setting("vault_pct_chosen"),
                         "1")
        self.assertEqual(self.farm.get_setting("vault_pct_origin"),
                         "joshua")

    def test_existing_account_auto_gets_75_no_prompt(self):
        start_fake_money(self.farm, 20, start_watcher=False,
                         now=NOW)
        make_unchosen(self.farm)
        before = unified_money(self.farm.db, NOW)
        w = self.window()
        # No choice card exists, and the percent is already set.
        self.assertFalse(hasattr(w, "vault_setup"))
        self.assertEqual(self.farm.get_setting("dyn_vault_pct"),
                         "75")
        self.assertEqual(self.farm.get_setting("vault_pct_chosen"),
                         "1")
        self.assertEqual(self.farm.get_setting("vault_pct_origin"),
                         "joshua")
        after = unified_money(self.farm.db, NOW)
        for key in ("started", "cash", "vault", "worth"):
            self.assertAlmostEqual(after[key], before[key],
                                   places=6, msg=key)

    def test_money_bar_keeps_set_aside_at_zero_at_75(self):
        from agent_farm.app import _HOME_MONEY_KEYS, load_state
        from agent_farm.visual import MoneyBar
        start_fake_money(self.farm, 20, start_watcher=False,
                         now=NOW)
        state = load_state(self.farm, now=NOW)
        data = {k: state.get(k) for k in _HOME_MONEY_KEYS}
        bar = MoneyBar()
        bar.set_data(data)
        keys = [x[0] for x in bar.shown_segments()]
        self.assertIn("vault", keys)
        self.assertIn("Sweeps are on", bar.locked_words())
        self.assertIn("Joshua set that 75% himself",
                      bar.locked_words())
        self.assertEqual(bar.locked_short(),
                         "sweeps on — 75% of each win")


if __name__ == "__main__":
    unittest.main()
