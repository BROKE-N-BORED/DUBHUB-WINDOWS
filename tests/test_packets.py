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
