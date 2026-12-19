"""The learning map: the same record, drawn two ways.

The legacy map (sources / patterns / touched from the latest
review) still builds for the consumers that read it.  The
v2.4.0 graph (learning_map.build_map) is what the Learning
screen and the phone render: per-platform nodes -- sources,
analysts, corrections, picks -- with edges ONLY where a
recorded influence exists, and every correction's detail
carrying its results since the change, from the records."""
import json
import os
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.test_all_data_learning_visible import make, cand  # noqa: E402
from agent_farm.learning import record_learning_review  # noqa: E402
from agent_farm.learning_map import build_map  # noqa: E402
from agent_farm.visual_data import load_learning  # noqa: E402
from agent_farm.visual import LearningMap  # noqa: E402
from agent_farm.phone_deck import project_state  # noqa: E402

NOW = 1_800_000_000.0


def _learning():
    tmp, farm, p, now = make(True)
    p.evaluate([cand()], now)
    record_learning_review(farm, now, force=True)
    lv = load_learning(farm, now=time.time())
    return tmp, farm, lv


class LegacyMapTests(unittest.TestCase):
    def test_map_nodes_come_from_the_record(self):
        tmp, farm, lv = _learning()
        try:
            m = lv["map"]
            self.assertTrue(m["sources"])
            lanes = {s["lane"] for s in m["sources"]}
            self.assertIn("kalshi", lanes)
            self.assertTrue(m["patterns"])
            self.assertTrue(all(p["lane"] in
                                ("kalshi", "polymarket", "coins",
                                 "gaps", "shared")
                                for p in m["patterns"]))
            for t in m["touched"]:
                self.assertIn("next", (t["next_text"] + t["next_short"]).lower())
        finally:
            tmp.cleanup()


class GraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_graph_builds_per_platform(self):
        tmp, farm, lv = _learning()
        try:
            g = lv["map_graph"]
            self.assertEqual(set(g["platforms"]),
                             {"kalshi", "polymarket", "coins"})
            kalshi = g["platforms"]["kalshi"]
            kinds = {n["kind"] for n in kalshi["nodes"]}
            self.assertIn("source", kinds)
            self.assertIn("analyst", kinds)
            for n in kalshi["nodes"]:
                self.assertTrue(n["detail"])
                self.assertEqual(n["platform"], "kalshi")
            ids = {n["id"] for n in kalshi["nodes"]}
            for a, b in kalshi["edges"]:
                self.assertIn(a, ids)
                self.assertIn(b, ids)
        finally:
            tmp.cleanup()

    def test_widget_graph_layout_and_click(self):
        # v2.4.2 level-of-detail: the map opens on ONE box per
        # platform (never every node at once -- the old single
        # view crammed ~17 boxes per platform into a third of
        # the screen each).  A tap opens that platform's crew at
        # full height; the back box returns to the platforms.
        tmp, farm, lv = _learning()
        try:
            w = LearningMap()
            w.resize(1300, 900)
            w.set_data(lv["map_graph"])
            w.show()
            self.app.processEvents()
            from PySide6.QtCore import QPointF, Qt, QEvent
            from PySide6.QtGui import QMouseEvent

            def click(node):
                ev = QMouseEvent(
                    QEvent.MouseButtonPress,
                    QPointF(node["rect"].center()),
                    Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
                w.mousePressEvent(ev)

            nodes = w._layout(1300, 900)
            self.assertEqual([n["kind"] for n in nodes],
                             ["platform"] * len(nodes))
            self.assertGreaterEqual(len(nodes), 1)
            self.assertLessEqual(len(nodes), 3)
            got = []
            w.picked.connect(got.append)
            target = next(n for n in nodes
                          if n["lane"] == "kalshi")
            click(target)
            self.assertTrue(got)
            self.assertIn("detail", got[0])
            self.assertEqual(w.focus, "kalshi")
            crew = w._layout(1300, 900)
            expected = len(lv["map_graph"]["platforms"]
                           ["kalshi"]["nodes"])
            self.assertEqual(
                len([n for n in crew
                     if n["kind"] != "back"]), expected)
            self.assertGreaterEqual(expected, 6)
            for n in crew:
                self.assertIn(n["lane"],
                              ("kalshi", "polymarket", "coins"))
            back = next(n for n in crew if n["kind"] == "back")
            click(back)
            self.assertIsNone(w.focus)
            self.assertTrue(w.plain().startswith("Learning map"))
        finally:
            tmp.cleanup()

    def test_phone_carries_the_graph(self):
        tmp, farm, lv = _learning()
        try:
            state = project_state({"learning_view": lv})
            g = state["learning_view"]["map_graph"]
            nodes = g["platforms"]["kalshi"]["nodes"]
            self.assertTrue(nodes)
            self.assertTrue(all(n["detail"] for n in nodes))
        finally:
            tmp.cleanup()


class RecordedInfluenceTests(unittest.TestCase):
    """Edges only where a recorded influence exists, and the
    detail's results-since numbers match the records."""

    def setUp(self):
        self.tmp, self.farm, self.p, self.now = make(False)

    def tearDown(self):
        self.tmp.cleanup()

    def _alloc_adj(self, ts, after=0.12):
        self.farm.ex(
            "CREATE TABLE IF NOT EXISTS allocation_adjustments("
            "id INTEGER PRIMARY KEY, ts REAL, platform TEXT, "
            "param TEXT, before_value REAL, after_value REAL, "
            "evidence TEXT, reason TEXT)")
        self.farm.ex(
            "INSERT INTO allocation_adjustments(ts, platform, "
            "param, before_value, after_value, evidence, reason) "
            "VALUES(?,?,?,?,?,?,?)",
            (ts, "kalshi", "kelly_fraction", 0.10, after,
             json.dumps({"new_settled": {"n": 25, "net": 30.0,
                                         "cost": 200.0,
                                         "fees": 4.0}}),
             "test adjustment"))
        return self.farm.one(
            "SELECT id FROM allocation_adjustments")["id"]

    def _settled(self, pnl, outcome_ts, numbers=None,
                 created=None):
        self.farm.ex(
            "INSERT INTO dynamic_picks(created, lane, symbol, "
            "rule, side, state, price, dollars, pnl, numbers, "
            "outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (created or outcome_ts - 60, "kalshi", "KX", "r",
             "yes", "settled", 0.4, 10.0, pnl,
             json.dumps(numbers or {}), outcome_ts))

    def test_adjustment_with_no_touch_draws_no_line(self):
        adj_id = self._alloc_adj(NOW - 1000)
        g = build_map(self.farm, NOW)
        kalshi = g["platforms"]["kalshi"]
        nid = "adj:alloc:%d" % adj_id
        self.assertIn(nid, {n["id"] for n in kalshi["nodes"]})
        # No pick carries this value, so no edge leaves the
        # adjustment node, and its detail says so plainly.
        self.assertFalse([e for e in kalshi["edges"]
                          if e[0] == nid])
        node = [n for n in kalshi["nodes"] if n["id"] == nid][0]
        self.assertIn("none recorded", node["detail"])

    def test_results_since_matches_the_records(self):
        adj_id = self._alloc_adj(NOW - 1000)
        self._settled(5.0, NOW - 500)
        self._settled(-2.0, NOW - 400)
        self._settled(99.0, NOW - 2000)  # before the change
        g = build_map(self.farm, NOW)
        node = [n for n in g["platforms"]["kalshi"]["nodes"]
                if n["id"] == "adj:alloc:%d" % adj_id][0]
        self.assertIn("Results since:", node["detail"])
        self.assertIn("2 pick(s) settled since, net $+3.00",
                      node["detail"])

    def test_pick_carrying_the_value_is_touched(self):
        adj_id = self._alloc_adj(NOW - 1000, after=0.12)
        numbers = {"own_settings": {"sizing": {"allocation": {
            "platform": "kalshi", "kelly_fraction": 0.12,
            "max_risk_fraction": 0.05, "group_fraction": 0.10,
            "bound": 16.0}}}}
        self._settled(1.5, NOW - 500, numbers=numbers,
                      created=NOW - 600)
        g = build_map(self.farm, NOW)
        kalshi = g["platforms"]["kalshi"]
        nid = "adj:alloc:%d" % adj_id
        pick_edges = [e for e in kalshi["edges"] if e[0] == nid
                      and e[1].startswith("pick:")]
        self.assertEqual(len(pick_edges), 1)
        node = [n for n in kalshi["nodes"] if n["id"] == nid][0]
        self.assertIn("1 pick(s)", node["detail"])


class OverviewTests(unittest.TestCase):
    """The v2.4.2 opening view's data: per platform, plain
    words only -- beating its own past, what changed lately,
    the values in force.  No scores or internals."""

    def test_overview_cards_carry_the_three_plain_things(self):
        tmp, farm, lv = _learning()
        try:
            self.assertIn("overview", lv)
            platforms = lv["overview"]["platforms"]
            self.assertEqual(set(platforms),
                             {"kalshi", "polymarket", "coins"})
            for entry in platforms.values():
                self.assertTrue(entry["standing"])
                self.assertTrue(entry["changed"])
                self.assertTrue(entry["values"])
                joined = " ".join(
                    [entry["standing"]] + entry["changed"]
                    + entry["values"]).lower()
                for jargon in ("brier", "packet fit",
                               "governor internal"):
                    self.assertNotIn(jargon, joined)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
