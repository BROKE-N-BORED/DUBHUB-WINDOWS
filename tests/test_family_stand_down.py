"""v2.4.5: proven-negative families stand down on their own
record, and the Kalshi packet corrections reach the picker.

The discipline under test:

- The Test A record (the coin campaign engine's own causal
  backtest: 455 held-out trades, -$1.67 a trade after fees,
  every coin negative) enters the book as proof records for
  the ten coin TREND_PULLBACK variants through
  family_evidence.ensure_family_evidence -- the records-pass
  import, idempotent.
- With that record in the book, a campaign the old build
  would have opened is refused, and the refusal names the
  measured expectancy and the trade count.
- The stand-down lifts by evidence only: a newer family
  record with positive expectancy ends it, with no setting,
  toggle or timer involved.
- The Polymarket 7-day fit that earned steering keeps
  steering, untouched.
- Kalshi chances in the packets-v3 negative bands arrive at
  the picker corrected -- including on a farm whose own
  graded record is still empty, where the correction used
  to be discarded by the picker's blend -- for the 15-minute
  lane and the longer lane alike; a positive cell is never
  corrected (one direction only).
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_farm import family_evidence, packet_learning  # noqa: E402
from agent_farm import packets  # noqa: E402
from agent_farm.control import record_proof  # noqa: E402
from agent_farm.core import Farm  # noqa: E402
from tests.proof_fixture import qualify_test_strategies  # noqa: E402
from tests.test_coin_campaigns import DYN, REAL, SPOT  # noqa: E402

NOW = 1_800_000_000.0


def bare_farm(tmp):
    farm = Farm(Path(tmp.name) / "data")
    return farm


def campaign_farm(tmp):
    """The coin-campaign fixture farm of test_coin_campaigns:
    typed spot/picks settings, seeded (positive, old) proof
    fixture, one saved passing UPTREND scan for BTC-USD."""
    farm = bare_farm(tmp)
    qualify_test_strategies(farm)
    spot = farm.spot
    spot.save_settings(SPOT)
    spot.pick_loss_policy("CUT_LOSSES")
    farm.trading.picks.save_settings(DYN)
    farm.trading.picks.set_enabled(True)
    r = REAL[0]
    farm.ex(
        "INSERT INTO spot_scans(ts,product,state,passed,price,"
        "bid,ask,spread_pct,volume_usd,atr_pct,spacing_pct,"
        "grid_ok,score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,"
        "?,?,?,?,?,?,?)",
        (r["ts"], r["product"], r["state"], r["passed"],
         r["price"], r["bid"], r["ask"], r["spread_pct"],
         r["volume_usd"], r["atr_pct"], r["spacing_pct"],
         r["grid_ok"], r["score"], r["reasons"],
         __import__("json").dumps(r["detail"])))
    return farm


class FamilyEvidenceRecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)

    def tearDown(self):
        self.tmp.cleanup()

    def test_test_a_record_enters_the_book_once(self):
        out = family_evidence.ensure_family_evidence(self.farm)
        self.assertEqual(len(out["recorded"]), 10)
        again = family_evidence.ensure_family_evidence(self.farm)
        self.assertEqual(again["recorded"], [])
        n = self.farm.one(
            "SELECT COUNT(*) c FROM strategy_proof_records "
            "WHERE data_snapshot_id=?",
            (family_evidence.TEST_A_SNAPSHOT,))["c"]
        self.assertEqual(n, 10)
        btc = self.farm.one(
            "SELECT * FROM strategy_proof_records WHERE "
            "variant_id=?",
            (family_evidence.variant_for("BTC-USD"),))
        self.assertEqual(btc["oos_trades"], 33)
        self.assertAlmostEqual(btc["expectancy_after_costs"],
                               -1.2136)

    def test_every_coin_stands_down_on_the_record(self):
        family_evidence.ensure_family_evidence(self.farm)
        for product in family_evidence.PRODUCTS:
            v = family_evidence.family_verdict(self.farm, product)
            self.assertTrue(v and v["stood_down"], product)
            self.assertIn("stand down", v["plain"])
        status = family_evidence.family_status(self.farm)
        self.assertEqual(len(status["stood_down"]), 10)
        self.assertIn("455", status["plain"])
        self.assertIn("until new evidence", status["plain"])

    def test_no_record_no_opinion(self):
        self.assertIsNone(
            family_evidence.family_verdict(self.farm, "BTC-USD"))
        self.assertIsNone(
            family_evidence.family_status(self.farm)["plain"])


class CampaignStandDownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_campaign_that_would_open_is_refused_with_evidence(self):
        # Contrast first: the same farm and scan, without the
        # family record, opens the campaign (the v2.4.4
        # behavior on this exact setup).
        farm = campaign_farm(self.tmp)
        out = farm.spot.start_campaign("BTC-USD", now=NOW,
                                       money=100.0)
        self.assertTrue(out["ok"], out["reason"])
        self.assertEqual(len(farm.spot.campaigns()), 1)

    def test_campaign_refused_once_evidence_is_in_the_book(self):
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        farm = campaign_farm(tmp2)
        family_evidence.ensure_family_evidence(farm)
        out = farm.spot.start_campaign("BTC-USD", now=NOW,
                                       money=100.0)
        self.assertFalse(out["ok"])
        self.assertEqual(farm.spot.campaigns(), [])
        # The refusal names the measured expectancy and the
        # trade count -- this coin's and the family's.
        self.assertIn("stand down", out["reason"])
        self.assertIn("$1.21", out["reason"])
        self.assertIn("33 out-of-sample trades", out["reason"])
        self.assertIn("455 trades", out["reason"])
        # And it is the refusal of record, in the audit book.
        rows = farm.q("SELECT reason FROM trading_audit WHERE "
                      "kind='spot-refused'")
        self.assertTrue(any("stand down" in r["reason"]
                            for r in rows))

    def test_stand_down_lifts_when_evidence_turns_positive(self):
        tmp3 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp3.cleanup)
        farm = campaign_farm(tmp3)
        family_evidence.ensure_family_evidence(farm)
        variant = family_evidence.variant_for("BTC-USD")
        record_proof(
            farm, variant, 200, 0.05, 0.01, 5.0,
            max_drawdown_dollars=20.0, worst_loss_dollars=10.0,
            beats_cash=True, beats_market_baseline=True,
            data_snapshot_id=(family_evidence.SERIES
                              + "test-a-rerun-fixture"),
            fee_schedule_version="test-fee-v1",
            notes="fixture re-test: the family turned "
                  "positive on a newer held-out record",
            now=NOW + 1000)
        v = family_evidence.family_verdict(farm, "BTC-USD")
        self.assertFalse(v["stood_down"])
        self.assertTrue(v["turned"])
        out = farm.spot.start_campaign("BTC-USD", now=NOW,
                                       money=100.0)
        self.assertNotIn("stand down", out["reason"])
        self.assertTrue(out["ok"], out["reason"])
        self.assertEqual(len(farm.spot.campaigns()), 1)


class SevenDayFitUntouchedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        packets.ensure_packets(self.farm)

    def tearDown(self):
        self.tmp.cleanup()

    def test_polymarket_steering_fit_still_steers(self):
        family_evidence.ensure_family_evidence(self.farm)
        fit = packets.active_fit(self.farm, "polymarket")
        self.assertIsNotNone(fit)
        self.assertTrue(fit["steers"])
        corr = packets.packet_correction(self.farm, "polymarket",
                                         0.27, 0.27)
        self.assertIsNotNone(corr)
        self.assertLess(corr["prob"], 0.27)


class KalshiCorrectionReachTests(unittest.TestCase):
    """The v3 Kalshi cell for band 0.5-0.6 measured prices
    overstating the win rate by 0.0389 over 528 chances
    (rate 0.5057 vs price_mean 0.5446): a 0.60 model chance
    at a 0.55 price must arrive at the picker corrected to
    0.562858, on a cold farm and a warm one, at 15-minute
    and longer horizons."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        packets.ensure_packets(self.farm)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unit_correction_exists(self):
        corr = packet_learning.negative_correction(
            self.farm, "kalshi", 0.60, 0.55)
        self.assertIsNotNone(corr)
        self.assertAlmostEqual(corr["prob"], 0.562858, places=5)

    def test_correction_reaches_picker_on_cold_farm(self):
        picks = self.farm.trading.picks
        for seconds_left in (600, 90000):   # 15m and longer
            out, band = picks._band_apply(
                0.60, 0.60, "yes", seconds_left, NOW, price=0.55)
            self.assertTrue(band.get("packet_negative"))
            self.assertAlmostEqual(out, 0.562858, places=5,
                                   msg="seconds_left=%s"
                                       % seconds_left)

    def test_correction_reaches_picker_on_warm_farm(self):
        rows = [("KXBTC15M-T%d" % i, 0.55, 1 if i < 30 else 0,
                 NOW - 100000 + i * 100, NOW - 90000 + i * 100,
                 "10m") for i in range(60)]
        with self.farm.lock:
            self.farm.db.executemany(
                "INSERT INTO kalshi_history_calibration(ticker,"
                "predicted_up,outcome_up,ts,outcome_ts,bucket) "
                "VALUES(?,?,?,?,?,?)", rows)
            self.farm.db.commit()
        picks = self.farm.trading.picks
        out, band = picks._band_apply(0.60, 0.60, "yes", 600,
                                      NOW, price=0.55)
        self.assertLess(out, 0.55)
        self.assertAlmostEqual(out, band["prob"], places=6)

    def test_positive_cell_is_never_corrected(self):
        # Band 0.3-0.4 measured the other way (rate above the
        # mean price): the packet worker has no correction,
        # and the picker must keep the chance exactly as it
        # stood.  One direction only.
        self.assertIsNone(packet_learning.negative_correction(
            self.farm, "kalshi", 0.40, 0.35))
        picks = self.farm.trading.picks
        out, band = picks._band_apply(0.40, 0.40, "yes", 600,
                                      NOW, price=0.35)
        self.assertFalse(band.get("packet_negative"))
        self.assertAlmostEqual(out, 0.40)


if __name__ == "__main__":
    unittest.main()
