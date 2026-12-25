"""v2.4.8: the sizing worker (agent_farm/sizing.py).

The discipline under test:

- Size comes from the family's own measured record -- the
  per-dollar returns of its settled picks -- trusted only up
  to the record's one-sided Student-t lower bound.  No fixed
  cap, factor or minimum-evidence count anywhere.
- REPLAY 6406: at pick 6406's decision point (2026-12-19
  14:56) the GBM family's settled record was FOUR picks
  (3904/4025 were still open; they settled 2026-12-21).
  Those four average +$0.8056 a dollar, but their own spread
  puts the lower bound at -$0.1163 a dollar, so the worker
  sizes $0 where the old path sized $91.43 -- at the
  decision-point cash ($185.6156) and at the after-the-fact
  cash ($94.185) alike.
- A proven-positive per-$ proof record sizes for real, and
  the record's lower bound -- not the pick's larger claimed
  edge -- is the edge used.
- A negative family, a thin-but-lucky family, and a family
  with nothing measured all size $0, with the numbers in
  the reason.
- Every answer, sized or not, carries the full audit dict.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_farm import sizing  # noqa: E402
from agent_farm.control import record_proof, register_variant  # noqa: E402
from agent_farm.core import Farm  # noqa: E402

NOW = 1_800_000_000.0
GBM = "polymarket-crypto-threshold-gbm60-v3"
LANE = "polymarket"

# The GBM family's settled record BEFORE pick 6406, exactly
# as XP's book holds it (BUILD-RECORD, "Measured family
# records"): (id, filled, avg_price, fee, pnl).  Cost is
# filled*avg_price + fee, per allocation._pick_cost.
PRE_6406 = [
    (1635, 64, 0.4, 0.1536, 26.63194),
    (2090, 7, 0.289, 0.01438, 3.69933),
    (2506, 128, 0.83, 0.18061, 16.41024),
    (3682, 81, 0.79, 0.13438, 14.01326),
]
# Settled 2026-12-21, after the decision: the family's
# record as of Dec 21, not the decision point.
POST_6406 = [
    (3904, 90, 0.12, 0.09504, -10.89504),
    (4025, 17, 0.159, 0.02273, -2.72573),
]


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


def seed_gbm(farm, rows):
    for pid, filled, avg, fee, pnl in rows:
        add_pick(farm, pid, LANE, GBM, filled, avg, fee, pnl)


class TCriticalTests(unittest.TestCase):
    def test_known_values(self):
        for df, want in [(1, 6.3138), (2, 2.9200), (3, 2.3534),
                         (5, 2.0150), (11, 1.7959), (30, 1.6973),
                         (1000, 1.6464)]:
            self.assertAlmostEqual(sizing.t_critical_95(df),
                                   want, delta=2e-3,
                                   msg="df=%s" % df)

    def test_df_under_one_refused(self):
        with self.assertRaises(ValueError):
            sizing.t_critical_95(0)


class Replay6406Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        seed_gbm(self.farm, PRE_6406)

    def tearDown(self):
        self.tmp.cleanup()

    def test_decision_point_record(self):
        rec = sizing.family_record(self.farm, LANE, GBM)
        self.assertEqual(rec["n"], 4)
        self.assertEqual(rec["live_n"], 4)
        self.assertEqual(rec["wins"], 4)
        self.assertAlmostEqual(rec["mean"], 0.8056, delta=0.01)
        self.assertAlmostEqual(rec["std"], 0.7835, delta=0.01)
        self.assertAlmostEqual(rec["mu_adj"], -0.1163,
                               delta=0.01)

    def test_size_is_zero_at_either_cash_figure(self):
        for cash in (185.6156, 94.185):
            out = sizing.size_for(
                self.farm, lane=LANE, family=GBM,
                prob=0.418108, price=0.25, fee_per_unit=0.001875,
                platform_cash=cash, min_qty=5)
            self.assertFalse(out["sized"])
            self.assertEqual(out["dollars"], 0.0)
            self.assertEqual(out["qty"], 0)
            # The reason carries the record's own numbers.
            self.assertIn("4 settled picks", out["reason"])
            self.assertIn("0.8056", out["reason"])
            self.assertIn("0.1163", out["reason"])

    def test_record_as_of_dec_21(self):
        seed_gbm(self.farm, POST_6406)
        rec = sizing.family_record(self.farm, LANE, GBM)
        self.assertEqual(rec["n"], 6)
        self.assertAlmostEqual(rec["mean"], 0.2038, delta=0.01)
        self.assertAlmostEqual(rec["mu_adj"], -0.7115,
                               delta=0.01)
        out = sizing.size_for(
            self.farm, lane=LANE, family=GBM, prob=0.418108,
            price=0.25, fee_per_unit=0.001875,
            platform_cash=94.185, min_qty=5)
        self.assertEqual(out["dollars"], 0.0)


class ProvenPositiveProofTests(unittest.TestCase):
    VARIANT = "fixture-per-dollar-positive-v1"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = bare_farm(self.tmp)
        register_variant(
            self.farm, self.VARIANT, LANE, "test-hash",
            {"fixture": 1}, "test universe", "15m", "minute",
            "test-fee-v1", "test-snapshot", now=NOW)
        record_proof(
            self.farm, self.VARIANT, 1200, 0.0610, 0.0380, 5.0,
            max_drawdown_dollars=20.0, worst_loss_dollars=10.0,
            beats_cash=True, beats_market_baseline=True,
            data_snapshot_id="test-snapshot",
            fee_schedule_version="test-fee-v1",
            notes="fixture: per-$ trading record -- returns "
                  "per $1 staked after fees",
            now=NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_stands_on_the_proof(self):
        rec = sizing.family_record(self.farm, LANE, self.VARIANT)
        self.assertEqual(rec["live_n"], 0)
        self.assertEqual(rec["n"], 1200)
        self.assertAlmostEqual(rec["mean"], 0.0610)
        self.assertAlmostEqual(rec["mu_adj"], 0.0380)
        self.assertIsNone(rec["std"])
        self.assertIsNotNone(rec["proof"])

    def test_sizes_for_real_bound_governs(self):
        out = sizing.size_for(
            self.farm, lane=LANE, family=self.VARIANT,
            prob=0.62, price=0.50, fee_per_unit=0.01,
            platform_cash=94.185, min_qty=5)
        self.assertTrue(out["sized"], out["reason"])
        # The record's bound governs over the pick's larger
        # claimed edge (e_pick = 0.2157 here).
        self.assertAlmostEqual(out["edge_used"], 0.0380)
        self.assertGreater(out["edge_pick"], out["edge_used"])
        # Kelly on the trusted edge: f = 0.038 / ((1-.51)/.51)
        # = 0.039551 of $94.185 -> 7 contracts at $0.51.
        self.assertEqual(out["qty"], 7)
        self.assertGreaterEqual(out["qty"], 5)
        self.assertAlmostEqual(out["dollars"], 3.57, places=6)
        self.assertGreater(out["dollars"], 0.0)
        self.assertLess(out["dollars"], 94.185)

    def test_live_losers_fall_back_to_proof(self):
        # v2.4.12: two live settled losers arrive (n=2, both
        # -$1.00 a dollar, bound -$1.00).  Before v2.4.12 the
        # live record governed whenever it existed and the
        # family was sealed at $0 forever; now a live record
        # whose own bound is not positive falls back to the
        # family's per-$ proof record, which governs until
        # the live record's own bound turns positive.  The
        # live record still rides along in the audit.
        add_pick(self.farm, 11, LANE, self.VARIANT, 10, 0.5,
                 0.0, -5.0)
        add_pick(self.farm, 12, LANE, self.VARIANT, 10, 0.5,
                 0.0, -5.0)
        rec = sizing.family_record(self.farm, LANE, self.VARIANT)
        self.assertEqual(rec["live_n"], 2)
        self.assertEqual(rec["source"], "proof")
        self.assertAlmostEqual(rec["live"]["mean"], -1.0)
        self.assertAlmostEqual(rec["live"]["mu_adj"], -1.0)
        self.assertAlmostEqual(rec["mu_adj"], 0.0380)
        self.assertIsNotNone(rec["proof"])
        out = sizing.size_for(
            self.farm, lane=LANE, family=self.VARIANT,
            prob=0.62, price=0.50, fee_per_unit=0.01,
            platform_cash=94.185, min_qty=5)
        self.assertTrue(out["sized"], out["reason"])
        self.assertAlmostEqual(out["edge_used"], 0.0380)
        self.assertEqual(out["qty"], 7)
        self.assertAlmostEqual(out["dollars"], 3.57, places=6)


class NonPerDollarProofTests(unittest.TestCase):
    def test_per_trade_proof_is_not_a_sizing_record(self):
        # family_evidence's campaign records are per-TRADE;
        # without the per-$ marker in the notes the sizing
        # worker must not read one as a per-$ record, however
        # good its numbers look.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        variant = "fixture-per-trade-only-v1"
        register_variant(
            farm, variant, "coins", "test-hash", {"fixture": 1},
            "test universe", "1h", "minute", "test-fee-v1",
            "test-snapshot", now=NOW)
        record_proof(
            farm, variant, 455, 0.50, 0.40, 5.0,
            data_snapshot_id="test-snapshot",
            fee_schedule_version="test-fee-v1",
            notes="fixture: per-trade campaign record",
            now=NOW)
        rec = sizing.family_record(farm, "coins", variant)
        self.assertIsNone(rec["proof"])
        self.assertIsNone(rec["mu_adj"])
        out = sizing.size_for(
            farm, lane="coins", family=variant, prob=0.62,
            price=0.50, fee_per_unit=0.01, platform_cash=94.185,
            min_qty=5)
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("nothing measured", out["reason"])


class NegativeFamilyTests(unittest.TestCase):
    def test_negative_record_stands_down_with_numbers(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        rule = "fixture-negative-family-v1"
        # 10 settled picks at $0.50: 3 full wins, 7 full
        # losses -> per-$ mean -$0.40.
        for i in range(10):
            pnl = 5.0 if i < 3 else -5.0
            add_pick(farm, 100 + i, "kalshi", rule, 10, 0.5,
                     0.0, pnl)
        rec = sizing.family_record(farm, "kalshi", rule)
        self.assertEqual(rec["n"], 10)
        self.assertAlmostEqual(rec["mean"], -0.40)
        self.assertLess(rec["mu_adj"], 0)
        out = sizing.size_for(
            farm, lane="kalshi", family=rule, prob=0.62,
            price=0.50, fee_per_unit=0.01, platform_cash=94.185,
            min_qty=1)
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("10 settled picks", out["reason"])
        self.assertIn("0.4000", out["reason"])


class NoRecordTests(unittest.TestCase):
    def test_nothing_measured_sizes_zero(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        out = sizing.size_for(
            farm, lane=LANE, family="no-such-family",
            prob=0.62, price=0.50, fee_per_unit=0.01,
            platform_cash=94.185, min_qty=5)
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("no graded record and no proof record",
                      out["reason"])
        self.assertIn("nothing measured", out["reason"])


class ThinRecordTests(unittest.TestCase):
    def test_two_different_lucky_returns_size_zero(self):
        # n=2, both positive but different (+1.81, +1.03 a
        # dollar): mean 1.42, spread 0.5515, and t(0.95, 1) =
        # 6.3138 crushes the bound below zero.  A thin record
        # cannot produce a stake, however lucky it looks.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        rule = "fixture-thin-lucky-v1"
        add_pick(farm, 21, LANE, rule, 100, 0.35, 0.0, 63.35)
        add_pick(farm, 22, LANE, rule, 100, 0.49, 0.0, 50.47)
        rec = sizing.family_record(farm, LANE, rule)
        self.assertEqual(rec["n"], 2)
        self.assertAlmostEqual(rec["mean"], 1.42, delta=0.01)
        self.assertLess(rec["mu_adj"], 0)
        out = sizing.size_for(
            farm, lane=LANE, family=rule, prob=0.90, price=0.50,
            fee_per_unit=0.0, platform_cash=100.0, min_qty=1)
        self.assertEqual(out["dollars"], 0.0)

    def test_two_identical_returns_zero_spread(self):
        # Degenerate sample: two IDENTICAL +1.00 per-$ returns
        # have zero measured spread, so the t-interval has
        # width 0 and the bound equals the mean.  That is
        # what the estimator says; inventing a floor for the
        # spread would be an invented constant, so the
        # formula stays pure and this test documents the
        # outcome honestly: it sizes (Kelly 0.8 on e=0.8,
        # b=1.0 -> $80 of the $100 platform cash).
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        rule = "fixture-identical-returns-v1"
        add_pick(farm, 31, LANE, rule, 10, 0.5, 0.0, 5.0)
        add_pick(farm, 32, LANE, rule, 10, 0.5, 0.0, 5.0)
        rec = sizing.family_record(farm, LANE, rule)
        self.assertEqual(rec["std"], 0.0)
        self.assertAlmostEqual(rec["mu_adj"], 1.0)
        out = sizing.size_for(
            farm, lane=LANE, family=rule, prob=0.90, price=0.50,
            fee_per_unit=0.0, platform_cash=100.0, min_qty=1)
        self.assertTrue(out["sized"], out["reason"])
        self.assertAlmostEqual(out["dollars"], 80.0)

    def test_single_pick_has_no_bound(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        rule = "fixture-one-pick-v1"
        add_pick(farm, 41, LANE, rule, 10, 0.5, 0.0, 5.0)
        rec = sizing.family_record(farm, LANE, rule)
        self.assertEqual(rec["n"], 1)
        self.assertIsNone(rec["mu_adj"])
        out = sizing.size_for(
            farm, lane=LANE, family=rule, prob=0.90, price=0.50,
            fee_per_unit=0.0, platform_cash=100.0, min_qty=1)
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("no lower bound exists", out["reason"])


class VenueMinimumTests(unittest.TestCase):
    def test_below_venue_minimum_places_nothing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        rule = "fixture-identical-returns-v1"
        add_pick(farm, 51, LANE, rule, 10, 0.5, 0.0, 5.0)
        add_pick(farm, 52, LANE, rule, 10, 0.5, 0.0, 5.0)
        # Trusted edge earns 1 contract on $1.00 of cash --
        # under the venue minimum of 5.
        out = sizing.size_for(
            farm, lane=LANE, family=rule, prob=0.90, price=0.50,
            fee_per_unit=0.0, platform_cash=1.0, min_qty=5)
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("venue minimum of 5", out["reason"])
        self.assertIn("earns 1 contract", out["reason"])


class BadPriceTests(unittest.TestCase):
    def test_at_or_above_a_dollar_all_in_no_payoff(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        out = sizing.size_for(
            farm, lane=LANE, family="anything", prob=0.99,
            price=0.99, fee_per_unit=0.02, platform_cash=100.0,
            min_qty=1)
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("no payoff", out["reason"])

    def test_no_chance_supplied(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        out = sizing.size_for(
            farm, lane=LANE, family="anything", prob=None,
            price=0.50, fee_per_unit=0.01, platform_cash=100.0,
            min_qty=1)
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("no calibrated chance", out["reason"])


class AuditDictTests(unittest.TestCase):
    def test_every_answer_carries_the_full_audit(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        seed_gbm(farm, PRE_6406)
        results = [
            # stand-down on the record
            sizing.size_for(
                farm, lane=LANE, family=GBM, prob=0.418108,
                price=0.25, fee_per_unit=0.001875,
                platform_cash=185.6156, min_qty=5),
            # no record at all
            sizing.size_for(
                farm, lane=LANE, family="no-such-family",
                prob=0.62, price=0.50, fee_per_unit=0.01,
                platform_cash=94.185, min_qty=5),
            # bad price
            sizing.size_for(
                farm, lane=LANE, family=GBM, prob=0.99,
                price=0.99, fee_per_unit=0.02,
                platform_cash=100.0, min_qty=1),
        ]
        for out in results:
            for key in ("sized", "dollars", "qty", "fraction",
                        "unit_cost", "edge_pick", "edge_used",
                        "payoff_b", "platform_cash", "family",
                        "reason"):
                self.assertIn(key, out)
            fam = out["family"]
            for key in ("family", "lane", "n", "wins",
                        "win_rate", "mean", "std", "mu_adj",
                        "live_n", "proof", "plain"):
                self.assertIn(key, fam)
            self.assertTrue(out["reason"])


if __name__ == "__main__":
    unittest.main()
