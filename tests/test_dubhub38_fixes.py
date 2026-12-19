"""The three defects the dubhub37 verification caught on XP, each
with the regression test that would have caught it before deploy:

1. Home's money bar printed "Sweeps are off right now" while
   sweeps were ON, because _refresh_home built the bar's data
   from a key list that dropped vault_sweeps_on.  The old tests
   handed the flag to the bar directly, so they stayed green.
   Here the bar's data is built with app.py's own _HOME_MONEY_KEYS
   from a real home state -- the real wiring.
2. The coordinator could not answer "what is the set aside
   status": it fell through to the generic capabilities text.
   Here the question goes through classify_request and the real
   Coordinator.answer_question.
3. The Home status line and Work Live "WORKING NOW" headline
   still led with "Graded a finished trade" whenever a grading
   job was the newest running job.  Here a grading job IS the
   newest running job, and the headline must still be the newest
   analysis/decision job, with grading counted once as a clause.

Plus the percent-origin wording: once Joshua sets a percent
himself, no surface may keep calling it the assistant's default,
and settings confirmations must not print the vault sentence
twice.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

from agent_farm.app import _HOME_MONEY_KEYS, load_state  # noqa: E402
from agent_farm.coordinator import Coordinator  # noqa: E402
from agent_farm.core import Farm, classify_request  # noqa: E402
from agent_farm.hive import ensure_schema as hive_schema  # noqa: E402
from agent_farm.home_state import get_home_state  # noqa: E402
from agent_farm.learning import ensure_schema  # noqa: E402
from agent_farm.money import start_fake_money, vault_status  # noqa: E402
from agent_farm.visual import MoneyBar  # noqa: E402
from agent_farm.visual_data import load_live_work  # noqa: E402

NOW = 1_797_500_000.0


class VaultFarmBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        start_fake_money(self.farm, 1000, start_watcher=False,
                         now=NOW - 86400)
        self.farm.set_setting("dyn_vault_pct", "25")
        self.farm.set_setting("vault_pct_chosen", "1")
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,"
            "side,group_key,state,price,edge,dollars,contracts,"
            "filled,remaining,avg_price,fee,numbers,plan,reason,"
            "pnl,vault,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?,?,?,?)",
            (NOW - 7200, "kalshi", "KXBTC15M-T", "R", "yes", "g",
             "settled", .20, .05, 21.0, 100, 100, 0, .20, 1.0, "{}",
             "{}", "test", 194.80, 48.70, NOW - 3600))


class HomeMoneyBarWiringTests(VaultFarmBase):
    """Defect 1: the bar's words must follow the real sweep state
    when the data dict is built the way app.py builds it."""

    def bar(self):
        # The full real wiring: load_state (home_state read plus
        # app.py's normalise step, which rebuilds the dict and
        # dropped these keys a second time) and then the exact
        # key list _refresh_home hands the bar.
        state = load_state(self.farm, now=NOW)
        data = {k: state.get(k) for k in _HOME_MONEY_KEYS}
        bar = MoneyBar()
        bar.set_data(data)
        return bar

    def test_sweeps_on_says_on(self):
        bar = self.bar()
        self.assertIn("Sweeps are on", bar.locked_words())
        self.assertNotIn("Sweeps are off", bar.locked_words())
        self.assertEqual(bar.locked_short(),
                         "sweeps on — 25% of each win")

    def test_sweeps_off_says_off(self):
        self.farm.set_setting("vault_pct_chosen", "")
        bar = self.bar()
        self.assertIn("Sweeps are off", bar.locked_words())
        self.assertEqual(bar.locked_short(), "sweeps off")

    def test_origin_joshua_is_credited_to_joshua(self):
        self.farm.set_setting("vault_pct_origin", "joshua")
        words = self.bar().locked_words()
        self.assertIn("Joshua set that", words)
        self.assertNotIn("assistant's default", words)

    def test_origin_default_keeps_default_wording(self):
        # Corrected setup (2026-12-19) records origin "joshua"
        # at start, so the only percent still worded as the
        # assistant's default is one with NO origin on record --
        # an install from before the origin flag existed.
        self.farm.set_setting("vault_pct_origin", "")
        words = self.bar().locked_words()
        self.assertIn("assistant's default", words)
        self.assertNotIn("Joshua set that", words)


class CoordinatorVaultAnswerTests(VaultFarmBase):
    """Defect 2: a set-aside question is read_only and is answered
    from the vault record, through the real classify/answer path."""

    def answer(self, text="what is the set aside status"):
        self.assertEqual(classify_request(text), "read_only")
        return Coordinator(self.farm).answer_question(text)

    def test_answer_states_the_facts(self):
        text = self.answer()
        self.assertIn("Set-aside sweeps are on", text)
        self.assertIn("25", text)
        # Setup recorded the percent with origin "joshua"
        # (2026-12-19 correction), so the answer credits him,
        # never the assistant's default.
        self.assertIn("Joshua set that percent himself", text)
        self.assertNotIn("assistant's default", text)
        self.assertIn("$48.70", text)
        self.assertIn("set aside 10%", text)
        self.assertNotIn("I can answer from the real record", text)
        self.assertNotIn("your choice", text)
        self.assertNotIn("chosen by you", text)

    def test_answer_when_sweeps_off(self):
        self.farm.set_setting("vault_pct_chosen", "")
        text = self.answer("how much is set aside?")
        self.assertIn("sweeps are off", text.lower())
        self.assertIn("$48.70", text)

    def test_answer_after_joshua_sets_the_percent(self):
        self.farm.set_setting("dyn_vault_pct", "10")
        self.farm.set_setting("vault_pct_origin", "joshua")
        text = self.answer()
        self.assertIn("10", text)
        self.assertIn("Joshua set that percent himself", text)
        self.assertNotIn("assistant's default", text)


class VaultOriginAndDedupeTests(VaultFarmBase):
    """Defects 4+5 at the string level the commands print."""

    def test_confirmation_sentence_appears_once(self):
        # _set_aside_command answers "Done. " + vault plain; the
        # plain text alone must carry the sweep sentence once.
        answer = "Done. " + vault_status(self.farm)["plain"]
        self.assertEqual(answer.count("Set-aside sweeps are"), 1)

    def test_origin_flag_flips_the_plain_wording(self):
        # Setup already recorded origin "joshua" (2026-12-19
        # correction: the percent is chosen at setup, origin
        # recorded). Clearing the flag back to the pre-flag
        # state is the only "default" left, and setting it
        # again flips the wording back.
        self.assertEqual(vault_status(self.farm)["pct_origin"],
                         "joshua")
        self.farm.set_setting("vault_pct_origin", "")
        self.assertEqual(vault_status(self.farm)["pct_origin"],
                         "default")
        self.farm.set_setting("vault_pct_origin", "joshua")
        status = vault_status(self.farm)
        self.assertEqual(status["pct_origin"], "joshua")
        self.assertIn("Joshua set that percent himself",
                      status["plain"])
        self.assertNotIn("assistant's default", status["plain"])


class WorkingNowGradingTests(unittest.TestCase):
    """Defect 3: with a grading job as the newest running job, the
    running list still headlines the newest analysis/decision job
    and counts grading once, as a bookkeeping clause."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        ensure_schema(self.farm)
        hive_schema(self.farm)

    def job(self, lead, job, state, started):
        self.farm.ex(
            "INSERT INTO hive_jobs(lead,job,state,started,finished,"
            "items,copies) VALUES(?,?,?,?,?,?,?)",
            (lead, job, state, started, started, 1, 1))

    def seed(self):
        # Three grading jobs finished earlier today, one analysis
        # job running, and a grading job running NEWEST of all.
        for i in range(3):
            self.job("shadow-kalshi", "kalshi-shadow-settled",
                     "done", NOW - 3600 - i)
        self.job("shadow-kalshi", "kalshi-15m-decision",
                 "running", NOW - 300)
        self.job("shadow-kalshi", "kalshi-shadow-settled",
                 "running", NOW - 60)

    def test_headline_is_analysis_not_grading(self):
        self.seed()
        live = load_live_work(self.farm, NOW)
        running = live["view"]["running"]
        self.assertTrue(running)
        self.assertTrue(running[0]["job"].startswith(
            "Judged a market with its crew"), running[0]["job"])
        self.assertIn("Also graded 4 finished trades in the last "
                      "day (bookkeeping).", running[0]["job"])
        for entry in running:
            self.assertFalse(entry["job"].startswith("Graded"),
                             entry["job"])
        self.assertTrue(live["now"][0].startswith(
            "WORKING NOW — Kalshi: Judged a market"), live["now"][0])

    def test_grading_only_running_is_one_counted_clause(self):
        for i in range(2):
            self.job("shadow-kalshi", "kalshi-shadow-settled",
                     "done", NOW - 3600 - i)
        self.job("shadow-kalshi", "kalshi-shadow-settled",
                 "running", NOW - 60)
        running = load_live_work(self.farm, NOW)["view"]["running"]
        self.assertEqual(len(running), 1)
        self.assertEqual(
            running[0]["job"],
            "Also graded 3 finished trades in the last day "
            "(bookkeeping).")


if __name__ == "__main__":
    unittest.main()
