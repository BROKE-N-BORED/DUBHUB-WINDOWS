"""Coin regime consumer (v2.4.4): the spot-history regime
packets are finally read by the lane they were measured for.

The discipline under test:
- the live classification uses the packets' own basis (24h
  return vs +/-0.5 x trailing-168h daily-equivalent vol; vol
  tiers are terciles of the trailing-168h vol);
- an unproven fit + a negative measured cell adds exactly the
  measured headwind to the campaign's cost hurdle (the counter
  direction only);
- a proven fit changes no gate and is reported as such;
- a neutral cell changes nothing;
- too little data reads as no reading, never an invented one.
"""
import math
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_farm import coin_regime, packets  # noqa: E402


def _candles(closes):
    return [{"ts": 3600.0 * i, "open": c, "close": c,
             "high": c * 1.001, "low": c * 0.999, "volume": 1.0}
            for i, c in enumerate(closes)]


def _series(n=600, drift=0.0015, wiggle=0.004):
    closes, price = [], 100.0
    for i in range(n):
        price *= math.exp(drift + wiggle * math.sin(i * 0.7))
        closes.append(price)
    return closes


FIXTURE_REF = {
    "regime_cells": [
        {"coin": "BTCUSDT", "regime": "up|all", "trend": "up",
         "vol_tier": "all", "horizon_h": 24, "n": 11678,
         "p_up": 0.4806, "mean_ret": -0.01},
        {"coin": "ETHUSDT", "regime": "up|all", "trend": "up",
         "vol_tier": "all", "horizon_h": 24, "n": 11000,
         "p_up": 0.51, "mean_ret": 0.004},
    ],
    "regime_fits_by_coin": {
        "BTCUSDT": {"per_horizon": {"24": {
            "skill": -0.0039, "beats_baseline": False}}},
        "ETHUSDT": {"per_horizon": {"24": {
            "skill": 0.0012, "beats_baseline": False}}},
    },
}


class LiveRegimeTests(unittest.TestCase):
    def test_uptrend_classified_by_packet_basis(self):
        live = coin_regime.live_regime(_candles(_series()))
        self.assertIsNotNone(live)
        self.assertEqual(live["trend"], "up")
        self.assertIn(live["vol_tier"], ("low", "mid", "high"))

    def test_too_few_candles_no_reading(self):
        self.assertIsNone(coin_regime.live_regime(
            _candles(_series(120))))

    def test_flat_series_is_flat(self):
        closes = [100.0 + 0.01 * math.sin(i) for i in range(600)]
        live = coin_regime.live_regime(_candles(closes))
        self.assertEqual(live["trend"], "flat")


class CampaignCheckTests(unittest.TestCase):
    def setUp(self):
        self._old = packets.coin_reference
        packets.coin_reference = lambda farm: FIXTURE_REF

    def tearDown(self):
        packets.coin_reference = self._old

    def test_unproven_negative_cell_adds_measured_headwind(self):
        out = coin_regime.campaign_regime_check(
            object(), "BTC-USD", _candles(_series()), 16.0, 2.0)
        self.assertIsNotNone(out)
        self.assertEqual(out["verdict"], "headwind")
        self.assertAlmostEqual(out["extra_demand_pct"], 1.0)
        self.assertFalse(out["fit_beats_baseline"])

    def test_unproven_positive_cell_changes_nothing(self):
        out = coin_regime.campaign_regime_check(
            object(), "ETH-USD", _candles(_series()), 16.0, 2.0)
        self.assertEqual(out["verdict"], "unproven_neutral")
        self.assertEqual(out["extra_demand_pct"], 0.0)

    def test_proven_fit_never_demands_and_never_eases(self):
        ref = {"regime_cells": FIXTURE_REF["regime_cells"],
               "regime_fits_by_coin": {"BTCUSDT": {"per_horizon": {
                   "24": {"skill": 0.01, "beats_baseline": True}}}}}
        packets.coin_reference = lambda farm: ref
        out = coin_regime.campaign_regime_check(
            object(), "BTC-USD", _candles(_series()), 16.0, 2.0)
        self.assertEqual(out["verdict"], "proven_positive")
        self.assertEqual(out["extra_demand_pct"], 0.0)

    def test_no_packets_no_reading(self):
        packets.coin_reference = lambda farm: None
        self.assertIsNone(coin_regime.campaign_regime_check(
            object(), "BTC-USD", _candles(_series()), 16.0, 2.0))


if __name__ == "__main__":
    unittest.main()
