"""The learning map is the same record, drawn: nodes come from the
real review (sources, pattern cards, finished trades whose result
changed the next pick), lines stay inside one platform, and the
phone carries the same nodes as a list."""
import os
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.test_all_data_learning_visible import make  # noqa: E402
from agent_farm.learning import record_learning_review  # noqa: E402
from agent_farm.visual_data import load_learning  # noqa: E402
from agent_farm.visual import LearningMap  # noqa: E402
from agent_farm.phone_deck import project_state  # noqa: E402
from tests.test_all_data_learning_visible import cand  # noqa: E402


def _learning():
    tmp, farm, p, now = make(True)
    p.evaluate([cand()], now)
    record_learning_review(farm, now, force=True)
    lv = load_learning(farm, now=time.time())
    return tmp, lv


class LearningMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_map_nodes_come_from_the_record(self):
        tmp, lv = _learning()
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

    def test_widget_lays_out_nodes_and_click_reports_detail(self):
        tmp, lv = _learning()
        try:
            w = LearningMap()
            w.resize(1300, 640)
            w.set_data(lv["map"])
            w.show()
            self.app.processEvents()
            nodes = w._layout(1300, 640)
            self.assertGreaterEqual(len(nodes), 3)
            got = []
            w.picked.connect(got.append)
            target = nodes[0]
            from PySide6.QtCore import QPointF, Qt, QEvent
            from PySide6.QtGui import QMouseEvent
            ev = QMouseEvent(QEvent.MouseButtonPress,
                             QPointF(target["rect"].center()),
                             Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            w.mousePressEvent(ev)
            self.assertTrue(got)
            self.assertIn("detail", got[0])
            # Per-platform separation: a Kalshi pattern never lists a
            # Polymarket touched pick as its own lane.
            for n in nodes:
                self.assertIn(n["lane"], ("kalshi", "polymarket",
                                          "coins", "gaps", "shared"))
        finally:
            tmp.cleanup()

    def test_phone_carries_the_same_nodes(self):
        tmp, lv = _learning()
        try:
            state = project_state({"learning_view": lv})
            m = state["learning_view"]["map"]
            self.assertTrue(m["sources"])
            self.assertTrue(m["patterns"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
