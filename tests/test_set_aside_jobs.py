"""Set-aside is a settings job the coordinator must actually do:
'unpause set aside', 'pause set aside' and 'set aside 10%' execute
and confirm; questions about it stay questions.  And no screen or
answer may credit Joshua with choosing the 25% -- it was the
assistant's default; the facts are all the wording may state."""
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

from agent_farm.core import classify_request  # noqa: E402
from agent_farm.money import vault_status  # noqa: E402
from agent_farm.visual import MoneyBar  # noqa: E402

_app = QApplication.instance() or QApplication([])


class _Farm:
    def __init__(self):
        self.store = {"dyn_vault_pct": "25", "vault_pct_chosen": "1"}

    def get_setting(self, key, default=""):
        return self.store.get(key, default)


class ClassifyTests(unittest.TestCase):
    def test_set_aside_commands_are_settings_jobs(self):
        for text in ("unpause SET ASIDE", "unpause set aside",
                     "pause set aside", "set aside 10%",
                     "turn on the vault sweeps", "resume set aside"):
            self.assertEqual(classify_request(text), "setting", text)

    def test_questions_and_emergency_words_are_not_settings(self):
        self.assertEqual(classify_request("what is set aside?"),
                         "read_only")
        self.assertEqual(classify_request("how much is in the vault?"),
                         "read_only")
        self.assertEqual(classify_request("stop"), "stop")
        self.assertEqual(classify_request("pause everything"), "stop")
        self.assertEqual(classify_request("resume"), "resume")


class WordingTests(unittest.TestCase):
    def test_vault_status_states_facts_only(self):
        plain = vault_status(_Farm())["plain"]
        self.assertNotIn("chosen by you", plain)
        self.assertNotIn("your choice", plain)
        self.assertIn("assistant's default", plain)
        self.assertIn("25", plain)

    def test_money_bar_set_aside_line_is_factual(self):
        bar = MoneyBar()
        bar.set_data({"worth": 1000, "cash": 900, "waiting": 0,
                      "in_trades": 50, "vault": 48.70,
                      "vault_sweeps_on": True,
                      "finished_summary": {"vault_pct": 25}})
        words = bar.locked_words()
        self.assertIn("Sweeps are on", words)
        self.assertIn("assistant's default", words)
        self.assertNotIn("your choice", words)
        self.assertEqual(bar.locked_short(), "sweeps on — 25% of each win")
        bar.set_data({"worth": 1000, "cash": 900, "waiting": 0,
                      "in_trades": 50, "vault": 48.70,
                      "vault_sweeps_on": False,
                      "finished_summary": {"vault_pct": 25}})
        self.assertIn("Sweeps are off", bar.locked_words())
        self.assertNotIn("your choice", bar.locked_words())


if __name__ == "__main__":
    unittest.main()
