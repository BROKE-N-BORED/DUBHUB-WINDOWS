"""Accounts screen simplicity proof (Joshua's rule, 2026-12-19:
keep it simple, never crowd one window with confusing material;
and, in his words the same day: "The accounts tab is for
accounts.")

The tab shows the accounts and their balances, in plain words
a person can read at a glance -- the paper total, then one
short block per platform.  Each line is an account's name, its
total, and its money parts (cash free, in trades, set aside).
Everything else does not belong on this tab in any form: not
the explainer header, not finished-trade records or fees (that
is Trades-tab information), not started-with history, not the
PredictIt note, not internal records (proof fits, allocation
and governor detail, watched counts), and not behind a toggle.
Those records live on the screens whose job they are (Trades,
Learning); the data functions behind them are untouched.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from agent_farm import money
from agent_farm.accounts import accounts_view
from agent_farm.core import Farm

NOW = 1_800_000_000.0

# Words for the inside of the machine.  None of them may ever
# reach the Accounts tab.
BANNED = ("brier", "platt", "packet", "calibrat", "corrected",
          "kelly", "allocation", "governor", "coordinator",
          "held-out", "held out", "out-of-sample",
          "out of sample", "skill")

# Detailed-records content from the old tab.  None of it may
# appear on the Accounts tab in any form.
DETAILED = ("Show detailed records", "Records in detail",
            "Proof — what would unlock real money",
            "Watching now", "No proof record yet")

# Lines that are not an account or an account's balance, ruled
# off the tab by Joshua on 2026-12-19: the explainer header,
# finished-trade records and fees, started-with history, and
# the PredictIt note.
NOT_ACCOUNTS = ("Every account and wallet", "Started with",
                "finished", "fees", "PredictIt",
                "No finished trades yet", "No record yet",
                "nothing real is connected",
                "Nothing real is connected")


def seed_fauve_shaped(farm):
    """A $20 start, 12 finished Kalshi trades (3 won, 9 lost,
    net -$0.84, fees $0.68), nothing anywhere else -- the shape
    of the laptop screen that prompted the rule."""
    farm.set_setting("dyn_allowance", "20")
    pnls = (0.50, 0.30, 0.16) + (-0.20,) * 9
    fees = (0.06,) * 8 + (0.05,) * 4
    for i, (pnl, fee) in enumerate(zip(pnls, fees)):
        farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,"
            "side,state,price,dollars,contracts,avg_price,fee,pnl,"
            "vault,filled,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?)",
            (NOW - 90000 + i * 100, "kalshi", "KXBTC15M-SEED",
             "r", "yes", "settled", 0.40, 2.0, 5.0, 0.40, fee,
             pnl, 0.0, 1, NOW - 80000 + i * 100))
    rec = money.migrate_platform_money(farm.db, NOW)
    assert rec["ok"], rec
    # Fauve's split: Kalshi did all the trading on the $20.
    for platform, start in (("kalshi", 18.0), ("polymarket", 1.0),
                            ("coins", 1.0), ("price_gaps", 0.0)):
        farm.ex("UPDATE platform_accounts SET start=? WHERE "
                "platform=?", (start, platform))
    farm.db.commit()


def opening_text(view):
    opening = view["opening"]
    return opening["summary"] + "\n" + "\n".join(opening["blocks"])


class OpeningView(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        seed_fauve_shaped(self.farm)
        self.view = accounts_view(self.farm, NOW)

    def test_opening_has_no_machine_jargon(self):
        text = opening_text(self.view).lower()
        for term in BANNED:
            self.assertNotIn(term, text)

    def test_opening_shows_the_account_plainly(self):
        text = opening_text(self.view)
        self.assertIn("Paper account: $19.16 total -- $19.16 "
                      "cash free, $0.00 in trades, $0.00 set "
                      "aside.", text)
        for name in ("Kalshi", "Polymarket", "Coins",
                     "Price gaps"):
            self.assertIn(name, text)
        self.assertIn("Kalshi: $17.16 total -- $17.16 cash "
                      "free, $0.00 in trades, $0.00 set aside.",
                      text)

    def test_opening_has_no_detailed_records(self):
        text = opening_text(self.view)
        for phrase in DETAILED:
            self.assertNotIn(phrase, text)

    def test_opening_is_accounts_and_balances_only(self):
        text = opening_text(self.view)
        for phrase in NOT_ACCOUNTS:
            self.assertNotIn(phrase, text)


class TabShowsAccountsOnly(unittest.TestCase):
    """The built tab itself: no toggle, no detailed-records
    widgets, nothing on the page but the accounts."""

    def setUp(self):
        from PySide6.QtWidgets import QApplication
        from agent_farm import app as app_mod
        QApplication.instance() or QApplication([])
        self.app_mod = app_mod
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = Farm(Path(tmp.name) / "data")
        seed_fauve_shaped(farm)
        old_poll = app_mod.Window._poll_trading
        app_mod.Window._poll_trading = lambda window: None
        self.addCleanup(setattr, app_mod.Window, "_poll_trading",
                        old_poll)
        self.window = app_mod.Window(farm)
        self.addCleanup(self.window.close)
        self.window._refresh_accounts()

    def test_no_toggle_and_no_detail_widgets(self):
        w = self.window
        for attr in ("accounts_details_toggle", "accounts_details",
                     "accounts_detail", "accounts_proof"):
            self.assertFalse(hasattr(w, attr),
                             "Accounts tab still carries %s" % attr)
        from PySide6.QtWidgets import QCheckBox
        page = w.pages["Accounts"]
        self.assertEqual([], page.findChildren(QCheckBox))

    def test_tab_text_is_accounts_only(self):
        from PySide6.QtWidgets import QLabel
        page = self.window.pages["Accounts"]
        text = "\n".join(label.text() for label
                         in page.findChildren(QLabel))
        lowered = text.lower()
        for term in BANNED:
            self.assertNotIn(term, lowered)
        for phrase in DETAILED:
            self.assertNotIn(phrase, text)
        for phrase in NOT_ACCOUNTS:
            self.assertNotIn(phrase, text)
        # And the accounts themselves are there, plainly.
        self.assertIn("$19.16 total",
                      self.window.accounts_money.text())
        self.assertIn("Kalshi", self.window.accounts_lanes.text())
        self.assertIn("Kalshi: $17.16 total -- $17.16 cash "
                      "free, $0.00 in trades, $0.00 set aside.",
                      self.window.accounts_lanes.text())


if __name__ == "__main__":
    unittest.main()
