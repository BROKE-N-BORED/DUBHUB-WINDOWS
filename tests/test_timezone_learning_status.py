"""2026-12-17: one clock, honest running status, Learning cards.

Offline, paper only.  The screenshot that started this showed a
trade finished "3:08 PM" while it was 12:52 PM in New York: the
saved Unix time was 15:08 UTC and the proof computer's own clock
was UTC, so the conversion was right and the render clock was
wrong.  These tests pin the conversion itself (winter, summer,
saved zone words, provider text) so neither reading can drift.
"""
import json, os, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import timeutil
from agent_farm.core import Farm
from agent_farm.home_state import get_home_state
from agent_farm.money import start_fake_money
from agent_farm.phone_deck import PAGE, project_state
from agent_farm.visual_data import _accuracy_cards

NOW = 1_800_000_000.0
# The real saved finish from the rejected proof: 15:08:52 UTC.
FINISHED = 1797520132.4453769


def in_zone(name):
    class Ctx:
        def __enter__(self):
            self.old = os.environ.get("TZ")
            os.environ["TZ"] = name; time.tzset()
        def __exit__(self, *a):
            if self.old: os.environ["TZ"] = self.old
            else: os.environ.pop("TZ", None)
            time.tzset()
    return Ctx()


class OneClock(unittest.TestCase):
    def test_utc_stored_shows_pc_local_winter_and_summer(self):
        with in_zone("America/New_York"):
            self.assertEqual(
                timeutil.format_time(FINISHED, with_date=True,
                                     with_zone=True),
                "Dec 17, 10:08 AM EST")
            summer = timeutil.parse_saved_time("2026-07-01T12:00:00Z")
            self.assertEqual(
                timeutil.format_time(summer, with_date=True,
                                     with_zone=True),
                "Jul 1, 8:00 AM EDT")   # daylight saving, not -5 fixed
        with in_zone("UTC"):
            self.assertEqual(
                timeutil.format_time(FINISHED, with_date=True,
                                     with_zone=True),
                "Dec 17, 3:08 PM UTC")

    def test_saved_zone_word_and_provider_text_never_shift(self):
        with in_zone("America/New_York"):
            # Text this program wrote on a UTC computer, read here.
            self.assertEqual(
                timeutil.format_time("2026-12-17 15:08:52 UTC",
                                     with_date=True, with_zone=True),
                "Dec 17, 10:08 AM EST")
            self.assertAlmostEqual(
                timeutil.parse_saved_time("2026-12-17 10:08:52 EST"),
                FINISHED, delta=1)
            # Provider text with no Z is UTC, never local wall time.
            self.assertAlmostEqual(
                timeutil.parse_saved_time("2026-12-17T15:08:52",
                                          naive="utc"),
                FINISHED, delta=1)
            from agent_farm.trading import parse_iso
            self.assertAlmostEqual(parse_iso("2026-12-17T15:08:52"),
                                   FINISHED, delta=1)
            self.assertIsNone(timeutil.parse_saved_time("not a time"))
            # DST day is 23 hours, not a fixed 86,400 seconds.
            from datetime import date
            a, b = timeutil.day_bounds(date(2026, 3, 8))
            self.assertEqual(b - a, 23 * 3600)


class RunningStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.f = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.f.close)
        start_fake_money(self.f, 1000, start_watcher=False,
                         now=NOW - 86400)

    def beat(self, lane, check, ok, status):
        self.f.ex("INSERT OR REPLACE INTO lane_heartbeat VALUES"
                  "(?,?,?,?,?,'{}')", (lane, check, ok, status, status))

    def lane(self, state, key):
        return next(l for l in state["lanes"] if l["key"] == key)

    def test_budget_check_is_running_not_dead(self):
        # Checked 2 minutes ago, hit the request budget, so last_ok
        # is old: the old reading said "Not running".
        self.beat("polymarket", NOW - 120, NOW - 5000, "budget")
        s = get_home_state(self.f, now=NOW)
        self.assertTrue(s["running"])
        self.assertEqual(s["last_check_ts"], NOW - 120)
        self.assertEqual(self.lane(s, "polymarket")["status"],
                         "Waiting, will check again")
        self.assertIn("last real check", s["running_plain"])

    def test_error_after_good_check_is_a_problem_and_old_is_behind(self):
        self.beat("coins", NOW - 60, NOW - 120, "error")
        s = get_home_state(self.f, now=NOW)
        self.assertEqual(self.lane(s, "coins")["status"], "Problem")
        self.assertTrue(s["running"])   # checking, with a problem
        self.beat("coins", NOW - 5000, NOW - 5000, "ok")
        s = get_home_state(self.f, now=NOW)
        self.assertFalse(s["running"])
        self.assertEqual(self.lane(s, "coins")["status"], "Behind")
        self.assertIn("last real check", s["running_plain"])

    def test_history_alone_never_proves_the_app_is_alive(self):
        self.beat("kalshi-history", NOW - 60, NOW - 60, "ok")
        self.assertFalse(get_home_state(self.f, now=NOW)["running"])


def learning_view():
    return {
        "review": {"ts": FINISHED, "total": 222710, "sources": [
            {"name": "coin candles", "count": 43053},
            {"name": "longer markets", "count": 38435}]},
        "cards": [{"name": "Cheap Kalshi, about 10¢",
                   "pattern_lines": ["819 similar finished markets "
                                     "· 98 won · behind after fees"],
                   "change_lines": ["Extra deal needed: 9.7¢ → 10.3¢",
                                    "Size allowed: 68% → 64%"]}],
        "since": {"checked": 5, "applied": 5, "decisive": 0,
                  "finished": 0, "finished_result": 0.0, "open": 0,
                  "waiting": 0, "affected_rows": [
                      {"name": "Coins · Ethereum (ETH)",
                       "state": "passed on",
                       "effect_short": "+0.05% needed",
                       "decisive": False}]},
        "lane_rows": ["Coins: newest pick had to look 0.19% better."],
        "accuracy_cards": [
            {"lane": "kalshi", "label": "Kalshi",
             "verdict": "Did not beat the market price",
             "lines": ["8,202 model chances graded · 2,692 market "
                       "prices",
                       "Most off: said 15%, won 11% — 577 at 10-20%"]},
            {"lane": "polymarket", "label": "Polymarket",
             "verdict": "Not proven yet — no model chances graded",
             "lines": ["0 model chances graded · 233 market prices"]},
            {"lane": "coins", "label": "Coins",
             "verdict": "Not proven yet — no graded chances",
             "lines": ["No model accuracy to claim for coins yet."]},
            {"lane": "errors", "label": "Finished trades",
             "verdict": "",
             "lines": ["• market moved against it: 8 of 21 "
                       "finished trades"]}],
        "trades": [{"ts": FINISHED, "lane": "Kalshi",
                    "title": "Bitcoin 15-minute — Yes", "pnl": -5.01,
                    "cost": 5.01,
                    "next_text": "Next Kalshi pick could use 19% of "
                                 "its normal size and was passed on.",
                      "next_short": "Next Kalshi pick: 19% of "
                                    "normal size · passed on.",
                    "why_lines": ["7 similar finished trades lost "
                                  "money, so this gets less.",
                                  "340 recorded data gaps in the "
                                  "last day."]}],
        "chronological": [], "loss_plain": "Small record, not proof."}


class PhoneLearning(unittest.TestCase):
    def test_cards_and_status_reach_the_phone(self):
        out = project_state({"snapshot_ts": NOW, "last_check_ts": NOW - 60,
                             "running": True, "setup": True,
                             "learning_view": learning_view()})
        d = out["learning_view"]
        self.assertEqual(out["last_check_ts"], NOW - 60)
        self.assertEqual(d["cards"][0]["change_lines"][0],
                         "Extra deal needed: 9.7¢ → 10.3¢")
        self.assertEqual(d["affected"][0]["effect"], "+0.05% needed")
        self.assertEqual(d["latest_trade"]["ts"], FINISHED)
        self.assertNotIn("…", json.dumps(d))
        # Accuracy cards reach the phone whole, per platform.
        self.assertEqual(
            [c["lane"] for c in d["accuracy_cards"]],
            ["kalshi", "polymarket", "coins", "errors"])
        self.assertEqual(d["accuracy_cards"][0]["verdict"],
                         "Did not beat the market price")
        for words in ("1 · What it reviewed", "2 · What it found",
                      "3 · What changed", "4 · Picks affected",
                      "5 · Results since", "6 · Accuracy",
                      "never blended", "last real check",
                      "timeZoneName"):
            self.assertIn(words, PAGE)


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1",
                     "Qt env")
class LearningCardsQt(unittest.TestCase):
    def test_cards_fit_and_trade_pages(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import (QApplication, QLabel,
                                       QScrollArea)
        q = QApplication.instance() or QApplication([])
        from agent_farm import app
        from agent_farm.theme import STYLE
        q.setStyleSheet(STYLE)
        old = app.Window._poll_trading
        app.Window._poll_trading = lambda w: None
        self.addCleanup(setattr, app.Window, "_poll_trading", old)
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        farm = Farm(tmp.name); self.addCleanup(farm.close)
        with in_zone("America/New_York"):
            w = app.Window(farm); self.addCleanup(w.close)
            for t in (w.trade_timer, w.open_timer, w.swarm_timer,
                      w.swarm_first_timer, w.refresh_timer,
                      w.phone_timer):
                t.stop()
            w.resize(1366, 768); w.show(); q.processEvents()
            view = learning_view()
            view["trades"] = view["trades"] * 3
            w.state = dict(w.state, learning_view=view)
            w.stack.setCurrentWidget(w.pages["Learning"])
            w._refresh_learning(); q.processEvents(); q.processEvents()
            text = "\n".join(x.text() for x in
                             w.pages["Learning"].findChildren(QLabel))
            for words in ("1 · What it reviewed", "5 · Results since",
                          "Dec 17, 10:08 AM EST", "9.7¢ → 10.3¢",
                          "6 · Accuracy — Kalshi",
                          "Did not beat the market price",
                          "Accuracy — Polymarket",
                          "Accuracy — Coins",
                          "What finished trades did", "1 of 3"):
                self.assertIn(words, text)
            self.assertNotIn("…", text)
            # No inner card scroll at all, and no label is clipped:
            # on real XP data the cards scrolled inside and hid
            # their own content.
            self.assertEqual(
                w.pages["Learning"].findChildren(QScrollArea), [])
            for lab in w.pages["Learning"].findChildren(QLabel):
                if lab.isVisible() and lab.text() and lab.wordWrap():
                    self.assertLessEqual(
                        lab.heightForWidth(lab.width()),
                        lab.height() + 1, lab.text())
            w._learn_turn(1); q.processEvents()
            self.assertEqual(w._learn_page_label.text(), "2 of 3")
            # A much longer saved reason is capped with an honest
            # count, never hidden behind an inner scrollbar.
            view["trades"][1] = dict(view["trades"][1], why_lines=[
                "Saved reason line %d with enough words to wrap "
                "across the card more than once." % i
                for i in range(14)])
            w._learn_trades = view["trades"]; w._paint_learn_trade()
            q.processEvents(); q.processEvents()
            text = "\n".join(x.text() for x in
                             w.pages["Learning"].findChildren(QLabel))
            self.assertIn("+ 12 more saved reasons", text)
            self.assertEqual(
                w.pages["Learning"].findChildren(QScrollArea), [])


class AccuracyCards(unittest.TestCase):
    def test_per_platform_plain_cards_never_blended(self):
        # XP-shaped numbers, 2026-12-17 screenshot.
        acc = {"totals": {
                   "kalshi": {"model": 8202, "market": 2692},
                   "polymarket": {"model": 0, "market": 233},
                   "coins": {"model": 0, "market": 0}},
               "rows": [
                   {"lane": "kalshi", "source": "model",
                    "kind": "band", "key": "10-20%", "n": 577,
                    "said": 0.15, "actual": 0.11, "error": 0.04},
                   {"lane": "polymarket", "source": "market",
                    "kind": "band", "key": "30-40%", "n": 20,
                    "said": 0.35, "actual": 0.40, "error": -0.05}],
               "oos": {"kalshi": {"train_n": 4101, "test_n": 4101,
                                  "raw_error": 0.32,
                                  "corrected_error": 0.31}}}
        cards = _accuracy_cards(
            acc, ["market moved against it: 8 of 21 finished trades"],
            ["Coins: recorded; no learning change on its newest "
             "pick.",
             "Polymarket: recorded; no learning change on its "
             "newest pick.",
             "Price gaps: 3,284 checks recorded; their fees can "
             "make coins more careful."],
            {"fitted": True, "test_n": 806, "model_brier": 0.137,
             "market_brier": 0.135, "beats_market": False})
        by_lane = {c["lane"]: c for c in cards}
        self.assertEqual(by_lane["kalshi"]["verdict"],
                         "Did not beat the market price")
        self.assertIn("8,202 model chances graded",
                      by_lane["kalshi"]["lines"][0])
        self.assertIn("said 15%, won 11%",
                      by_lane["kalshi"]["lines"][1])
        self.assertIn("no model chances graded",
                      by_lane["polymarket"]["verdict"])
        self.assertIn("Market said 35%, won 40%",
                      " ".join(by_lane["polymarket"]["lines"]))
        # Coins borrow nobody's numbers.
        coins = " ".join(by_lane["coins"]["lines"])
        self.assertIn("No model accuracy to claim for coins", coins)
        self.assertNotIn("8,202", coins)
        self.assertNotIn("233", coins)
        self.assertIn("8 of 21", by_lane["errors"]["lines"][0])
        for card in cards:
            self.assertLessEqual(len(card["lines"]), 5)


if __name__ == "__main__":
    unittest.main()
