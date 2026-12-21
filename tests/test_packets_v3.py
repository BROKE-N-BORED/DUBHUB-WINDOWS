"""Packets v3 (v2.4.4): the Phase-1 evidence pass imports as a
third versioned pass, its cells carry the negative evidence
into the correction mechanism, and it does NOT retire the v2
fit that earned steering on its own corpus.

The discipline under test:
- v3 imports under its own version label; v1/v2 rows stay;
- the row-level Polymarket cells (train-measured, Yes frame)
  and the Kalshi 15-minute cells are on file;
- a negative v3 cell corrects a chance DOWN through
  packet_learning.negative_correction, never up;
- the Polymarket lane's active fit is still the steering v2
  fit -- v3 issued no fit for the lane because its own fit
  did not beat the price out-of-sample.
"""
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.test_all_data_learning_visible import make  # noqa: E402
from agent_farm import packet_learning, packets  # noqa: E402


class PacketsV3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.farm, _p, _now = make(False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_v3_imports_under_its_own_version(self):
        packets.ensure_packets(self.farm)
        self.assertEqual(packets._meta(self.farm, "version_v3"),
                         packets.VERSION_V3)
        n = self.farm.one(
            "SELECT COUNT(*) c FROM base_rates WHERE version=?",
            (packets.VERSION_V3,))["c"]
        self.assertGreaterEqual(n, 160)
        # Prior versions' rows stay on file.
        self.assertEqual(packets._meta(self.farm, "version"),
                         packets.VERSION)
        self.assertEqual(packets._meta(self.farm, "version_v2"),
                         packets.VERSION_V2)

    def test_rowlevel_cells_on_file(self):
        packets.ensure_packets(self.farm)
        cell = self.farm.one(
            "SELECT * FROM base_rates WHERE version=? AND "
            "lane='polymarket' AND horizon='all' AND "
            "band_lo=0.2", (packets.VERSION_V3,))
        self.assertIsNotNone(cell)
        self.assertGreater(cell["n"], 1000000)
        self.assertLess(cell["rate"], cell["price_mean"])
        k = self.farm.one(
            "SELECT * FROM base_rates WHERE version=? AND "
            "lane='kalshi' AND band_lo=0.5",
            (packets.VERSION_V3,))
        self.assertIsNotNone(k)
        self.assertEqual(k["n"], 528)
        self.assertLess(k["rate"], k["price_mean"])

    def test_negative_cell_corrects_down_never_up(self):
        packets.ensure_packets(self.farm)
        corr = packet_learning.negative_correction(
            self.farm, "polymarket", 0.27, 0.27)
        self.assertIsNotNone(corr)
        self.assertLess(corr["prob"], 0.27)
        self.assertTrue(corr["cell"]["negative"])

    def test_v2_steering_fit_not_retired(self):
        packets.ensure_packets(self.farm)
        fit = packets.active_fit(self.farm, "polymarket")
        self.assertIsNotNone(fit)
        self.assertTrue(fit["steers"])
        self.assertEqual(fit["version"], packets.VERSION_V2)


if __name__ == "__main__":
    unittest.main()
