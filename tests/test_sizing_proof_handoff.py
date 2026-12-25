"""v2.4.12: the sizing bootstrap, unsealed.

The defect (code review 2026-12-23, problem 1): sizing.
family_record let a family's live record govern whenever
any live sample existed, so a family whose live lower bound
went at or below zero stood down, placed nothing, and its
record could never change -- permanent stand-down by
construction.  The escape hatch was dead twice over: the
proof branch fired only with zero live samples, and the
per-$ marker it required was written by no writer in the
codebase (both real proof writers write per-trade records
with no marker and no lower bound).

The fix under test:

- control.record_per_dollar_proof is the per-$ writer: it
  records a genuine out-of-sample sample of per-$ returns,
  computing the mean and the one-sided Student-t lower
  bound with the sizing worker's own estimator, and states
  the unit in the notes with the sizing worker's marker --
  writer and reader agree by construction.
- family_record's hand-off: the live record governs while
  its own bound is positive; a per-$ proof record with a
  positive lower bound governs while the live bound is not
  (no samples, a sample of one, or a bound at or below
  zero), so the family places proof-sized trades and
  rebuilds a live record; the live record governs again
  the moment its own bound turns positive.  Governance is
  a pure function of the two records -- no latch, no state.
- No edge is invented anywhere: a family with no positive
  proof record still stands down, with the numbers.
"""
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_farm import sizing  # noqa: E402
from agent_farm.control import (record_per_dollar_proof,  # noqa: E402
                                record_proof, register_variant)
from agent_farm.core import Farm  # noqa: E402

NOW = 1_800_000_000.0

# A genuine-looking positive per-$ sample: 200 out-of-sample
# trades, mean +$0.0625 a dollar, spread small enough that
# the Student-t lower bound stays positive (~+$0.0549).
POSITIVE_SAMPLE = [0.10] * 150 + [-0.05] * 50
# Its mirror: mean -$0.0625, bound ~-$0.0701.
NEGATIVE_SAMPLE = [-0.10] * 150 + [0.05] * 50


def bare_farm(tmp):
    farm = Farm(Path(tmp.name) / "data")
    _ = farm.trading.picks  # creates the dynamic_picks schema
    return farm


def add_pick(farm, pid, lane, rule, filled, avg_price, fee,
             pnl, state="settled"):
    farm.ex(
        "INSERT INTO dynamic_picks(id, created, lane, rule, "
        "state, filled, avg_price, fee, pnl, dollars) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (pid, NOW - 200000 + pid, lane, rule, state, filled,
         avg_price, fee, pnl, filled * avg_price + fee))


def seed_losers(farm, lane, rule, start=100):
    """10 settled picks at $0.50, filled 10, no fee: 3 full
    wins, 7 full losses -> per-$ mean -$0.40, bound ~-$0.96."""
    for i in range(10):
        pnl = 5.0 if i < 3 else -5.0
        add_pick(farm, start + i, lane, rule, 10, 0.5, 0.0, pnl)


def write_positive_proof(farm, family):
    return record_per_dollar_proof(
        farm, family, POSITIVE_SAMPLE, 5.0,
        data_snapshot_id="test-snapshot",
        fee_schedule_version="test-fee-v1",
        notes="fixture: genuine out-of-sample per-$ replay",
        now=NOW)


def recorded_proof(farm, family):
    return farm.one(
        "SELECT * FROM strategy_proof_records WHERE "
        "variant_id=? ORDER BY recorded_ts DESC, id DESC "
        "LIMIT 1", (family,))


class WriterReaderRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        self.family = "fixture-roundtrip-v1"
        register_variant(
            self.farm, self.family, "kalshi", "test-hash",
            {"fixture": 1}, "test universe", "15m", "minute",
            "test-fee-v1", "test-snapshot", now=NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_writer_record_is_what_the_reader_requires(self):
        write_positive_proof(self.farm, self.family)
        row = recorded_proof(self.farm, self.family)
        self.assertIsNotNone(row)
        # The marker the reader checks is in the notes the
        # writer composed.
        self.assertIn(sizing.PER_DOLLAR_MARKER, row["notes"])
        # The bound recorded is the sample's own Student-t
        # bound, recomputed here from the sample itself.
        n = len(POSITIVE_SAMPLE)
        mean = sum(POSITIVE_SAMPLE) / n
        var = sum((x - mean) ** 2 for x in POSITIVE_SAMPLE) \
            / (n - 1)
        want_lb = mean - sizing.t_critical_95(n - 1) \
            * math.sqrt(var) / math.sqrt(n)
        self.assertGreater(want_lb, 0)
        self.assertAlmostEqual(row["expectancy_after_costs"],
                               mean, places=9)
        self.assertAlmostEqual(row["expectancy_lower_bound"],
                               want_lb, places=9)
        self.assertEqual(row["oos_trades"], n)

    def test_reader_accepts_the_writers_record(self):
        write_positive_proof(self.farm, self.family)
        row = recorded_proof(self.farm, self.family)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["live_n"], 0)
        self.assertEqual(rec["source"], "proof")
        self.assertEqual(rec["n"], row["oos_trades"])
        self.assertAlmostEqual(rec["mean"],
                               row["expectancy_after_costs"])
        self.assertAlmostEqual(
            rec["mu_adj"], row["expectancy_lower_bound"])
        self.assertIsNotNone(rec["proof"])

    def test_writer_refuses_a_sample_with_no_bound(self):
        # A sample under two has no spread and no bound
        # exists -- the same arithmetic the live record is
        # judged by -- so the writer refuses rather than
        # writing a sizing record that could never govern.
        with self.assertRaises(ValueError):
            record_per_dollar_proof(
                self.farm, self.family, [0.25], 5.0, now=NOW)
        with self.assertRaises(ValueError):
            record_per_dollar_proof(
                self.farm, self.family, [], 5.0, now=NOW)
        self.assertIsNone(recorded_proof(self.farm,
                                         self.family))

    def test_negative_sample_is_written_but_governs_nothing(self):
        # Honesty runs both directions: a genuine negative
        # per-$ result is recorded as measured, and the
        # reader stands the family down on it.
        record_per_dollar_proof(
            self.farm, self.family, NEGATIVE_SAMPLE, -5.0,
            data_snapshot_id="test-snapshot",
            fee_schedule_version="test-fee-v1",
            notes="fixture: genuine negative replay", now=NOW)
        row = recorded_proof(self.farm, self.family)
        self.assertLess(row["expectancy_lower_bound"], 0)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertAlmostEqual(
            rec["mu_adj"], row["expectancy_lower_bound"])
        out = sizing.size_for(
            self.farm, lane="kalshi", family=self.family,
            prob=0.62, price=0.50, fee_per_unit=0.01,
            platform_cash=425.09, min_qty=1)
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)


class NegativeLivePositiveProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        self.family = "fixture-sealed-family-v1"
        seed_losers(self.farm, "kalshi", self.family)

    def tearDown(self):
        self.tmp.cleanup()

    def test_live_record_alone_is_negative(self):
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["live_n"], 10)
        self.assertAlmostEqual(rec["mean"], -0.40)
        self.assertLess(rec["mu_adj"], 0)

    def test_proof_governs_and_sizes(self):
        write_positive_proof(self.farm, self.family)
        row = recorded_proof(self.farm, self.family)
        bound = row["expectancy_lower_bound"]
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["source"], "proof")
        self.assertAlmostEqual(rec["mu_adj"], bound)
        # The live record's own numbers ride along.
        self.assertAlmostEqual(rec["live"]["mean"], -0.40)
        self.assertLess(rec["live"]["mu_adj"], 0)
        out = sizing.size_for(
            self.farm, lane="kalshi", family=self.family,
            prob=0.62, price=0.50, fee_per_unit=0.01,
            platform_cash=425.09, min_qty=1)
        self.assertTrue(out["sized"], out["reason"])
        # The proof bound, not the pick's larger claimed
        # edge, is the trusted edge (edge_used is the bound
        # rounded to the audit's 6 places).
        self.assertAlmostEqual(out["edge_used"], bound,
                               places=5)
        self.assertGreater(out["edge_pick"], out["edge_used"])
        # Kelly on the trusted edge against the platform's
        # own cash, whole contracts at the all-in cost.
        b = (1 - 0.51) / 0.51
        want_qty = int(math.floor((bound / b) * 425.09 / 0.51))
        self.assertEqual(out["qty"], want_qty)
        self.assertAlmostEqual(out["dollars"],
                               want_qty * 0.51, places=6)
        self.assertGreater(out["dollars"], 0.0)
        # The reason names the hand-off and both records.
        self.assertIn("proof record governs", out["reason"])
        self.assertIn("10 picks", out["reason"])


class NegativeLiveNoProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        self.family = "fixture-no-proof-v1"
        seed_losers(self.farm, "kalshi", self.family)

    def tearDown(self):
        self.tmp.cleanup()

    def _size(self):
        return sizing.size_for(
            self.farm, lane="kalshi", family=self.family,
            prob=0.62, price=0.50, fee_per_unit=0.01,
            platform_cash=425.09, min_qty=1)

    def test_no_proof_record_still_zero(self):
        out = self._size()
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("10 settled picks", out["reason"])
        self.assertIn("0.4000", out["reason"])

    def test_per_trade_proof_is_not_a_sizing_record(self):
        # A per-trade record with fine-looking numbers and
        # even a lower bound is a different unit: no marker,
        # never read as a per-$ record.
        record_proof(
            self.farm, self.family, 455, 0.50, 0.40, 5.0,
            data_snapshot_id="test-snapshot",
            fee_schedule_version="test-fee-v1",
            notes="fixture: per-trade campaign record",
            now=NOW)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertIsNone(rec["proof"])
        out = self._size()
        self.assertEqual(out["dollars"], 0.0)

    def test_negative_per_dollar_proof_still_zero(self):
        record_per_dollar_proof(
            self.farm, self.family, NEGATIVE_SAMPLE, -5.0,
            data_snapshot_id="test-snapshot",
            fee_schedule_version="test-fee-v1",
            notes="fixture: genuine negative replay", now=NOW)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertIsNotNone(rec["proof"])
        self.assertNotEqual(rec["source"], "proof")
        out = self._size()
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)
        # The refusal carries both records' numbers.
        self.assertIn("10 settled picks", out["reason"])
        self.assertIn("per-$ proof record", out["reason"])
        self.assertIn("earns no size either", out["reason"])


class PositiveLiveBoundGovernsTests(unittest.TestCase):
    def test_live_bound_governs_over_proof(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        family = "fixture-live-positive-v1"
        # Five settled picks with per-$ returns
        # [0.9, 0.7, 0.8, 0.6, 0.75]: mean 0.75, spread
        # 0.1118, lower bound ~+0.6434 -- positive, and far
        # above the proof record's ~+0.0549.
        for i, ret in enumerate([0.9, 0.7, 0.8, 0.6, 0.75]):
            add_pick(farm, 200 + i, "polymarket", family, 10,
                     0.5, 0.0, ret * 5.0)
        write_positive_proof(farm, family)
        row = recorded_proof(farm, family)
        rec = sizing.family_record(farm, "polymarket", family)
        self.assertEqual(rec["source"], "live")
        self.assertAlmostEqual(rec["mean"], 0.75)
        self.assertAlmostEqual(rec["mu_adj"], 0.6434,
                               delta=0.001)
        self.assertGreater(rec["mu_adj"],
                           row["expectancy_lower_bound"])
        out = sizing.size_for(
            farm, lane="polymarket", family=family, prob=0.95,
            price=0.50, fee_per_unit=0.01,
            platform_cash=111.22, min_qty=1)
        self.assertTrue(out["sized"], out["reason"])
        # The live bound governs: the trusted edge is the
        # live record's bound, not the proof record's.
        self.assertAlmostEqual(out["edge_used"],
                               rec["mu_adj"], places=6)
        self.assertIn("5 settled picks", out["reason"])


class HandoffTests(unittest.TestCase):
    def test_governance_follows_the_records_both_ways(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        family = "fixture-handoff-v1"
        seed_losers(farm, "kalshi", family)
        write_positive_proof(farm, family)
        rec = sizing.family_record(farm, "kalshi", family)
        self.assertEqual(rec["source"], "proof")
        # One settled winner lands: the live record is still
        # dominated by the old losses (bound still below
        # zero), so the proof record keeps governing while
        # the live record rebuilds.  No latch, no state --
        # the same pure function of the two records.
        add_pick(farm, 500, "kalshi", family, 10, 0.5, 0.0,
                 5.0)
        rec = sizing.family_record(farm, "kalshi", family)
        self.assertEqual(rec["live_n"], 11)
        self.assertLess(rec["live"]["mu_adj"], 0)
        self.assertEqual(rec["source"], "proof")
        # Enough winners settle that the live record's own
        # bound turns positive: the live record governs
        # again, at its own (larger) bound.
        for i in range(30):
            add_pick(farm, 600 + i, "kalshi", family, 10, 0.5,
                     0.0, 5.0)
        rec = sizing.family_record(farm, "kalshi", family)
        self.assertEqual(rec["live_n"], 41)
        self.assertGreater(rec["live"]["mu_adj"], 0)
        self.assertEqual(rec["source"], "live")
        self.assertAlmostEqual(rec["mu_adj"],
                               rec["live"]["mu_adj"])
        self.assertGreater(rec["mu_adj"], 0.40)


if __name__ == "__main__":
    unittest.main()
