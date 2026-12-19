"""Packet brain: base rates and calibration fits from downloaded
history.  The discipline under test: a fit steers only when its
held-out score beat the raw number and the market price; the
correction shrinks toward the market by the measured skill; a
fit that did not improve out-of-sample accuracy changes nothing.
"""
import json
import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.test_all_data_learning_visible import make  # noqa: E402
from agent_farm import packets  # noqa: E402
from agent_farm.learning import band_calibration, accuracy_report  # noqa: E402


def _write_packet(tmp, fits, cells=None):
    path = os.path.join(tmp, "packets_v1.json")
    payload = {"version": packets.VERSION, "fits": fits,
               "base_rates": cells or [],
               "coin_reference": {"months": 59, "source": "test",
                                  "from_ts": 1, "to_ts": 2}}
    with open(path, "w") as fh:
        json.dump(payload, fh)
    return path


class PacketTests(unittest.TestCase):
    def setUp(self):
        self._old = packets._DATA_PATH

    def tearDown(self):
        packets._DATA_PATH = self._old

    def test_import_and_base_rate_lookup(self):
        tmp, farm, _p, _now = make(False)
        try:
            cells = [{"lane": "kalshi", "band_lo": 0.10,
                      "band_hi": 0.20, "category": "Crypto",
                      "horizon": "24h", "vol_tier": "high",
                      "n": 5000, "wins": 700, "rate": 0.14,
                      "price_mean": 0.15, "brier": 0.13,
                      "source": "becker-kalshi"}]
            packets._DATA_PATH = _write_packet(tmp.name, [], cells)
            self.assertEqual(packets.ensure_packets(farm),
                             packets.VERSION)
            self.assertEqual(packets.ensure_packets(farm),
                             packets.VERSION)  # idempotent
            cell = packets.base_rate(farm, "kalshi", 0.15,
                                     category="Crypto",
                                     horizon="24h", vol_tier="high")
            self.assertEqual(cell["n"], 5000)
            self.assertAlmostEqual(cell["rate"], 0.14)
            # Fallback: unknown tier still finds the cell.
            cell2 = packets.base_rate(farm, "kalshi", 0.15,
                                      category="Crypto",
                                      horizon="24h", vol_tier="low")
            self.assertIsNotNone(cell2)
            self.assertIsNone(packets.base_rate(farm, "kalshi", 0.55))
            ref = packets.coin_reference(farm)
            self.assertEqual(ref["months"], 59)
        finally:
            tmp.cleanup()

    def test_v2_file_imports_over_v1_and_its_steering_fit_steers(self):
        # v2.4.2 merge: the v2 packet file is the live one. It
        # imports as a second versioned pass over v1 (whose cells
        # stay on file), and a fit whose recorded out-of-sample
        # verdict beat its baseline steers through the ordinary
        # correction path.
        tmp, farm, _p, _now = make(False)
        try:
            packets._DATA_PATH = _write_packet(tmp.name, [], [])
            v2 = {"version": packets.VERSION_V2,
                  "base_rates": [
                      {"lane": "polymarket", "band_lo": 0.60,
                       "band_hi": 0.70, "category": "all",
                       "horizon": "7d", "vol_tier": "high",
                       "n": 5000, "wins": 3400, "rate": 0.68,
                       "price_mean": 0.65, "brier": 0.20,
                       "source": "fixture-v2"}],
                  "fits": [
                      {"lane": "polymarket", "method": "band",
                       "params": {"cells": [[0.0, 1.0, 0.5]]},
                       "train_n": 100, "test_n": 50,
                       "brier_raw": 0.20, "brier_market": 0.20,
                       "brier_cal": 0.21, "skill": -0.01,
                       "steers": False, "source": "fixture-v2",
                       "plain": "did not beat the raw price"},
                      {"lane": "polymarket", "method": "band",
                       "params": {"cells": [[0.0, 0.5, 0.40],
                                            [0.5, 1.0, 0.62]]},
                       "train_n": 13210, "test_n": 5662,
                       "brier_raw": 0.0519, "brier_market": None,
                       "brier_cal": 0.0507, "skill": 0.0242,
                       "steers": True, "source": "fixture-v2-7d",
                       "plain": "beat the raw price out-of-sample"}],
                  "coin_reference": {"months": 60, "source": "v2",
                                     "from_ts": 1, "to_ts": 2}}
            with open(os.path.join(tmp.name, packets._DATA_NAME_V2),
                      "w") as fh:
                json.dump(v2, fh)
            self.assertEqual(packets.ensure_packets(farm),
                             packets.VERSION)
            cell = packets.base_rate(farm, "polymarket", 0.65,
                                     category="all", horizon="7d",
                                     vol_tier="high")
            self.assertEqual(cell["version"], packets.VERSION_V2)
            fit = packets.active_fit(farm, "polymarket")
            self.assertTrue(fit["steers"])
            self.assertAlmostEqual(fit["skill"], 0.0242)
            corr = packets.packet_correction(
                farm, "polymarket", 0.70, market_price=0.70)
            self.assertIsNotNone(corr)
            self.assertEqual(packets.coin_reference(farm)["months"],
                             60)   # v2's reference replaced v1's
            summary = packets.packets_summary(farm)
            self.assertEqual(summary["version"], packets.VERSION_V2)
            # Idempotent: a second pass imports nothing twice.
            packets.ensure_packets(farm)
            rows = farm.q("SELECT COUNT(*) AS n FROM base_rates")
            self.assertEqual(rows[0]["n"], 1)
        finally:
            tmp.cleanup()

    def test_non_steering_fit_changes_nothing(self):
        tmp, farm, _p, now = make(True)
        try:
            fits = [{"lane": "kalshi", "method": "platt",
                     "params": {"a": 0.5, "b": 0.0},
                     "train_n": 6000, "test_n": 2700,
                     "brier_raw": 0.1331, "brier_market": 0.1321,
                     "brier_cal": 0.1331, "skill": -0.008,
                     "steers": False, "source": "dubhub-record",
                     "plain": "did not beat the market"}]
            packets._DATA_PATH = _write_packet(tmp.name, fits)
            self.assertIsNone(packets.packet_correction(
                farm, "kalshi", 0.3, market_price=0.28))
            plain = band_calibration(farm, "kalshi", 0.3, before=now)
            self.assertNotIn("packet", plain)
            report = accuracy_report(farm, now)
            joined = " ".join(report["plain_lines"])
            self.assertIn("does NOT steer", joined)
        finally:
            tmp.cleanup()

    def test_steering_fit_shrinks_toward_market(self):
        tmp, farm, _p, now = make(False)
        try:
            fits = [{"lane": "polymarket", "method": "band",
                     "params": {"cells": [[0.0, 0.5, 0.40],
                                          [0.5, 1.0, 0.62]]},
                     "train_n": 900000, "test_n": 400000,
                     "brier_raw": 0.1900, "brier_market": 0.1900,
                     "brier_cal": 0.1805, "skill": 0.05,
                     "steers": True, "source": "od2961",
                     "plain": "beat the raw price out-of-sample"}]
            packets._DATA_PATH = _write_packet(tmp.name, fits)
            corr = packets.packet_correction(
                farm, "polymarket", 0.70, market_price=0.70)
            # fitted 0.62, weight 0.05 -> barely moves toward it.
            self.assertAlmostEqual(corr["prob"], 0.696, places=3)
            # Through the lane's own entry point, Yes side.
            band = band_calibration(farm, "polymarket", 0.70,
                                    price=0.70, side="yes", before=now)
            self.assertIn("packet", band)
            self.assertAlmostEqual(band["prob"], 0.696, places=3)
            # No side: flip in, fit, flip back.  Raw No chance 0.30
            # is a Yes chance of 0.70 -> same correction mirrored.
            band_no = band_calibration(farm, "polymarket", 0.30,
                                       price=0.30, side="no",
                                       before=now)
            self.assertAlmostEqual(band_no["prob"], 0.304, places=3)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
