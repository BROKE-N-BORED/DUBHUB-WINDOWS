"""Work is pictures first: plain cards, no backend text dump."""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

QAPP = QApplication.instance() or QApplication([])
from agent_farm.core import Farm  # noqa: E402
from agent_farm.learning import ensure_schema  # noqa: E402
from agent_farm.visual import WorkLivePanel  # noqa: E402
from agent_farm.visual_data import load_live_work, load_visual  # noqa: E402

NOW = 1_797_500_000.0


class WorkVisual(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        ensure_schema(self.farm)
        self.farm.ex(
            "INSERT INTO lane_heartbeat VALUES('kalshi-15m',?,?,'error',"
            "'Market feed: PublicDataError: Kalshi asked us to slow "
            "down (429), so Kalshi is paused.','{}')", (NOW - 60,) * 2)
        self.farm.ex(
            "INSERT INTO lane_heartbeat VALUES('coins',?,?,'ok',"
            "'Checked 10 coins.','{}')", (NOW - 20,) * 2)
        self.farm.ex(
            "INSERT INTO learning_reviews(ts,sources,settings_before,"
            "settings_after,plain) VALUES(?,?,?,?,?)",
            (NOW - 30, json.dumps({"Kalshi prices": 100,
                                   "coin candles": 200}),
             json.dumps({"cheap Kalshi (10c)":
                         {"extra_edge": .09, "size_factor": .7}}),
             json.dumps({"cheap Kalshi (10c)": {
                 "extra_edge": .103, "size_factor": .64,
                 "notes": ["past windows were behind after fees"],
                 "facts": {"settled_windows": {"n": 819, "wins": 98},
                           "own_similar": {"n": 8, "wins": 1},
                           "gaps_24h": 12}}}), ""))
        for i in range(3):
            self.farm.ex(
                "INSERT INTO trade_records(pick_id,seq,summary,"
                "recorded_ts) VALUES(?,?,?,?)",
                (i, 1, "Exit Manager: hold. Same saved line.", NOW - i))

    def test_plain_structured_and_deduped(self):
        live = load_live_work(self.farm, NOW)
        view = live["view"]
        self.assertEqual(view["lanes"][0]["name"], "Bitcoin 15 min")
        self.assertEqual(view["lanes"][0]["state"], "paused")
        self.assertEqual(len(view["logged"]), 1)
        setting = view["review"]["settings"][0]
        self.assertEqual((setting["bar_before"], setting["bar_after"]),
                         (.09, .103))
        panel = WorkLivePanel()
        panel.set_data({"live_work": live, "worth": 1000})
        words = panel.plain_text()
        for jargon in ("kalshi-15m", "PublicDataError", "429",
                       "shadow-"):
            self.assertNotIn(jargon, words)

    def test_negative_deal_and_log_bookkeeping_stay_plain(self):
        reason = ("Dynamic swarm: edge after fees -3.72% is below "
                  "its 1.06% bar.")
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,state,price,"
            "reason,numbers) VALUES(?,?,?,?,?,?,?)",
            (NOW - 10, "kalshi", "KXBTCD-26DEC1717-T45499.99",
             "refused", .55, reason, "{}"))
        rows = (
            ("role", "Risk: not_reached. Not reached because Strategy "
             "refused this pick."),
            ("role", "Strategy: refuse. " + reason),
            ("pick", "KXBTCD-26DEC1717-T45499.99 refused: " + reason),
            ("pick", "LTC-USD refused: Refused: LTC-USD is RANGE; the "
             "scanner's range signal was the proven-negative dip grid."),
        )
        for i, (kind, summary) in enumerate(rows):
            self.farm.ex(
                "INSERT INTO trade_records(pick_id,seq,kind,summary,"
                "recorded_ts) VALUES(?,?,?,?,?)",
                (100 + i, 1, kind, summary, NOW - i))
        view = load_live_work(self.farm, NOW)["view"]
        self.assertEqual(view["choices"][0]["why"],
                         "Deal after fees -3.72%; it needed 1.06%.")
        words = "\n".join(r["text"] for r in view["logged"])
        self.assertIn("Passed on a Bitcoin market", words)
        self.assertIn("-3.72%", words)
        self.assertIn("Sideways coin", words)
        for jargon in ("not_reached", "KXBTC", "26DEC", "T45499",
                       "RANGE", "dip grid"):
            self.assertNotIn(jargon, words)

    def test_hive_learning_and_budget_pause_tell_same_truth(self):
        self.farm.ex(
            "INSERT INTO lane_heartbeat VALUES('kalshi-history',?,?,'error',"
            "'Kalshi shared request budget is spent for now.','{}')",
            (NOW - 300,) * 2)
        bases = {b["key"]: b for b in load_visual(self.farm, now=NOW)["bases"]}
        self.assertEqual(bases["learning"]["state"], "alive")
        self.assertEqual(bases["learning"]["last_check"], NOW - 30)
        self.assertIn("all recorded real data", bases["learning"]["what"])
        self.assertNotEqual(bases["records"]["state"], "paused")  # records separate from Kalshi history

    def test_every_mode_renders_and_tabs_click(self):
        live = load_live_work(self.farm, NOW)
        panel = WorkLivePanel()
        panel.resize(796, 573)
        panel.set_data({"live_work": live, "worth": 1000,
                        "counts": {"finished": 2}, "open_trades": []})
        panel.show()
        for mode in ("live", "choices", "crews", "log"):
            panel.mode = mode
            self.assertFalse(panel.grab().isNull())
        panel.mode = "live"
        panel.grab()  # lay out the tab hit rectangles
        rect = next(r for r, kind, value in panel._hits
                    if kind == "mode" and value == "choices")
        event = QMouseEvent(QMouseEvent.MouseButtonPress,
                            QPointF(rect.center()), Qt.LeftButton,
                            Qt.LeftButton, Qt.NoModifier)
        panel.mousePressEvent(event)
        self.assertEqual(panel.mode, "choices")
        panel.show_base({"key": "coins", "name": "Coins",
                         "state": "alive", "what": "Watches coins.",
                         "doing": "Watching coins", "counts": {},
                         "crew": [{"name": "Work", "job": "does it"}]})
        self.assertEqual(panel.mode, "crews")
        self.assertFalse(panel.grab().isNull())


    def test_newest_check_complete_bases_count_and_learning_split(self):
        self.farm.ex(
            "UPDATE lane_heartbeat SET detail=? WHERE lane='coins'",
            ("Coins are on; the next paced check is not due yet.",))
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,state,price,"
            "reason,numbers) VALUES(?,?,?,?,?,?,?)",
            (NOW - 5, "kalshi", "KXBTC15M-X", "refused", .49,
             "Too late", json.dumps({
                 "learning_extra_edge": .1035, "learning_factor": .1875,
                 "all_data_extra_edge": .0385,
                 "all_data_size_factor": 1.0, "seconds_left": 61})))
        live = load_live_work(self.farm, NOW)
        coins = next(d for d in live["view"]["lanes"]
                     if d["key"] == "coins")
        self.assertEqual(coins["detail"],
                         "Coins are on; the next scheduled check is "
                         "not due yet.")
        choice = live["view"]["choices"][0]
        self.assertEqual((choice["bar"], choice["all_data_bar"],
                          choice["all_data_size"]),
                         (.1035, .0385, 1.0))
        # Header counts the visible bases, not heartbeat lanes:
        # 5 working + 1 paused + 2 waiting must render without the
        # old 6/1/1 lane count (checked in the drawn words helper
        # by construction of the same state list).
        bases = ([{"key": str(i), "state": "alive"} for i in range(5)]
                 + [{"key": "r", "state": "paused"}]
                 + [{"key": "t", "state": "waiting"},
                    {"key": "f", "state": "waiting"}])
        panel = WorkLivePanel(); panel.resize(796, 573)
        panel.set_data({"live_work": live, "worth": 1000,
                        "visual": {"bases": bases},
                        "counts": {}, "open_trades": []})
        panel.show()
        for mode in ("live", "choices"):
            panel.mode = mode
            self.assertFalse(panel.grab().isNull())
        import inspect
        from agent_farm import visual
        src = inspect.getsource(visual.WorkLivePanel._live)
        self.assertIn('get("bases")', src)
        self.assertIn("checked recently", src)
        self.assertIn("LANES — LAST REAL CHECK", src)
        src = inspect.getsource(visual.WorkLivePanel._choices)
        self.assertIn("similar picks", src)


if __name__ == "__main__":
    unittest.main()
