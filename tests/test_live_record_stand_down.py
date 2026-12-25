"""v2.4.18, Move 1 (gap audit #1): a proof-armed family can be
stood down by its own live record.

The defect (audit Part 1, #5): sizing.family_record let a
positive per-$ proof govern whenever the live record's bound
was at or below zero, so a family armed by a proof could bleed
at proof size forever; only a human re-running a replay and
recording a newer proof could disarm it.  DUBHUB's live
forward stream -- its truest out-of-sample data -- could not
by itself stand the family down.

The fix under test, under Joshua's governor principle (no
invented counts, bars, thresholds or caps): the live record
takes over governing -- in the negative direction -- when it
judges the family at least as strongly as the proof it
replaces, on the estimator's own outputs: at least as many
settled samples as the proof's out-of-sample count, and an
interval half-width (mean - bound) no wider than the proof
record's.  (The count comparison rides along because width
alone collapses to zero for a coincident sample of any size;
the records' own counts separate two lucky points from a
hundred measured ones.)  Properties:

(a) a proof-armed family whose live record is decisively
    negative (tight interval, bound below zero, half-width no
    wider than the proof's) stands down: size_for returns $0
    and the audit record names the live record as the reason,
    in plain words;
(b) a proof-armed family with only 1-2 noisy losing live
    trades does NOT stand down -- a thin record's interval is
    wide by the estimator's own arithmetic, so noise cannot
    disarm;
(c) the live-positive takeover still works (also covered by
    test_sizing_proof_handoff);
(d) T-10m's stand-down shape (negative proof) and T-12m's
    arming shape (empty live record, positive proof) are
    unchanged;
(e) re-arming happens only via a fresh proof record (newer,
    and precise enough to govern again) or the live record
    itself turning positive -- never with time.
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
from agent_farm.control import record_per_dollar_proof  # noqa: E402
from agent_farm.core import Farm  # noqa: E402

NOW = 1_800_000_000.0

# The handoff fixture proof: n=200, mean +$0.0625, bound
# ~+$0.0549, interval half-width ~0.0076.
POSITIVE_SAMPLE = [0.10] * 150 + [-0.05] * 50
# The stand-down fixture proof: n=30, mean +$0.10, bound
# ~+$0.0369, half-width ~0.0631 -- positive but light enough
# that a 60-pick live record can outweigh it (the decisive
# live fixture below has more samples AND a narrower
# interval, the two comparisons the rule makes).
STANDDOWN_PROOF = [0.30] * 15 + [-0.10] * 15
# A more precise positive proof: n=400, same shape as
# POSITIVE_SAMPLE, half-width ~0.0054 -- narrower than
# POSITIVE_SAMPLE's, and 400 samples outweigh any live
# record in these fixtures.
PRECISE_POSITIVE_SAMPLE = [0.10] * 300 + [-0.05] * 100
NEGATIVE_SAMPLE = [-0.10] * 150 + [0.05] * 50
# A decisively negative live record: 60 settled picks clustered
# tightly at -$0.20 a dollar (alternating -0.17 / -0.23):
# mean -0.20, spread ~0.030, half-width ~0.0065 -- narrower
# than POSITIVE_SAMPLE's, bound ~-0.2065.
DECISIVE_LOSERS = [-0.17, -0.23] * 30
# Winners of the same tight shape, for the re-arm-by-live test.
TIGHT_WINNERS = [0.19, 0.21] * 100


def stats(returns):
    n = len(returns)
    mean = sum(returns) / n
    var = sum((x - mean) ** 2 for x in returns) / (n - 1)
    half = sizing.t_critical_95(n - 1) * math.sqrt(var) \
        / math.sqrt(n)
    return mean, mean - half, half


def bare_farm(tmp):
    farm = Farm(Path(tmp.name) / "data")
    _ = farm.trading.picks  # creates the dynamic_picks schema
    return farm


def add_pick(farm, pid, lane, rule, ret, state="settled"):
    """One settled pick whose per-$ return is ``ret``: filled
    10 at $0.50, no fee, so the stake is $5.00 and pnl is
    ret * $5.00 -- the same shape the handoff fixtures use."""
    farm.ex(
        "INSERT INTO dynamic_picks(id, created, lane, rule, "
        "state, filled, avg_price, fee, pnl, dollars) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (pid, NOW - 200000 + pid, lane, rule, state, 10, 0.5,
         0.0, ret * 5.0, 5.0))


def seed_live(farm, lane, rule, returns, start=100):
    for i, ret in enumerate(returns):
        add_pick(farm, start + i, lane, rule, ret)


def write_proof(farm, family, sample, now=NOW):
    return record_per_dollar_proof(
        farm, family, sample, 5.0,
        data_snapshot_id="test-snapshot",
        fee_schedule_version="test-fee-v1",
        notes="fixture: genuine out-of-sample per-$ replay",
        now=now)


def size(farm, lane, family):
    return sizing.size_for(
        farm, lane=lane, family=family, prob=0.62, price=0.50,
        fee_per_unit=0.01, platform_cash=425.09, min_qty=1)


class FixtureShapeTests(unittest.TestCase):
    """The fixtures really have the precision relationships the
    governance tests rely on -- computed with the estimator
    itself, not typed in."""

    def test_fixture_precision_relationships(self):
        _, p_bound, p_half = stats(POSITIVE_SAMPLE)
        self.assertGreater(p_bound, 0)
        _, s_bound, s_half = stats(STANDDOWN_PROOF)
        self.assertGreater(s_bound, 0)
        _, l_bound, l_half = stats(DECISIVE_LOSERS)
        self.assertLess(l_bound, 0)
        # The decisive live record outweighs the stand-down
        # proof on both comparisons the rule makes: more
        # samples, and a narrower interval.
        self.assertGreater(len(DECISIVE_LOSERS),
                           len(STANDDOWN_PROOF))
        self.assertLessEqual(l_half, s_half)
        # ...but not the heavy proof: fewer samples than its
        # 200, whatever the widths say.
        self.assertLess(len(DECISIVE_LOSERS),
                        len(POSITIVE_SAMPLE))
        _, p2_bound, p2_half = stats(PRECISE_POSITIVE_SAMPLE)
        self.assertGreater(p2_bound, 0)
        self.assertLess(p2_half, l_half)
        self.assertGreater(len(PRECISE_POSITIVE_SAMPLE),
                           len(DECISIVE_LOSERS))
        _, n_bound, n_half = stats([-1.0, -0.6])
        self.assertLess(n_bound, 0)
        self.assertGreater(n_half, p_half)


class DecisiveLiveStandsDownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = bare_farm(self.tmp)
        self.family = "fixture-live-stand-down-v1"
        write_proof(self.farm, self.family, STANDDOWN_PROOF)
        seed_live(self.farm, "kalshi", self.family,
                  DECISIVE_LOSERS)

    def test_live_record_governs_and_stands_down(self):
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["source"], "live")
        self.assertTrue(rec["live_overruled_proof"])
        _, want_bound, want_half = stats(DECISIVE_LOSERS)
        self.assertAlmostEqual(rec["mu_adj"], want_bound,
                               places=5)
        self.assertLess(rec["mu_adj"], 0)
        self.assertAlmostEqual(rec["live_half_width"], want_half,
                               places=5)
        _, _, proof_half = stats(STANDDOWN_PROOF)
        self.assertAlmostEqual(rec["proof_half_width"],
                               proof_half, places=5)
        # The plain-words record names the stand-down and the
        # overruled proof.
        self.assertIn("stands down", rec["plain"])
        self.assertIn("proof", rec["plain"])

    def test_size_for_is_zero_with_the_reason(self):
        out = size(self.farm, "kalshi", self.family)
        self.assertFalse(out["sized"])
        self.assertEqual(out["dollars"], 0.0)
        self.assertIn("stands down", out["reason"])
        self.assertIn("live record", out["reason"])
        self.assertIn("proof", out["reason"])

    def test_stand_down_persists_while_live_stays_negative(self):
        # No timer, no latch release: more of the same live
        # record changes nothing.
        seed_live(self.farm, "kalshi", self.family,
                  DECISIVE_LOSERS, start=500)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["source"], "live")
        self.assertLess(rec["mu_adj"], 0)
        self.assertEqual(size(self.farm, "kalshi",
                                self.family)["dollars"], 0.0)


class NoiseCannotDisarmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = bare_farm(self.tmp)
        self.family = "fixture-noise-v1"
        write_proof(self.farm, self.family, POSITIVE_SAMPLE)

    def test_one_losing_pick_does_not_disarm(self):
        add_pick(self.farm, 100, "kalshi", self.family, -1.0)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["source"], "proof")
        self.assertFalse(rec["live_overruled_proof"])
        self.assertTrue(size(self.farm, "kalshi",
                             self.family)["sized"])

    def test_two_noisy_losing_picks_do_not_disarm(self):
        add_pick(self.farm, 100, "kalshi", self.family, -1.0)
        add_pick(self.farm, 101, "kalshi", self.family, -0.6)
        rec = sizing.family_record(self.farm, "kalshi",
                                   self.family)
        self.assertEqual(rec["source"], "proof")
        self.assertFalse(rec["live_overruled_proof"])
        # The live interval is far wider than the proof's: the
        # audit record shows both widths.
        self.assertGreater(rec["live_half_width"],
                           rec["proof_half_width"])
        out = size(self.farm, "kalshi", self.family)
        self.assertTrue(out["sized"], out["reason"])
        self.assertGreater(out["dollars"], 0.0)


class CoincidentSampleTests(unittest.TestCase):
    """Identical returns have zero spread, so the width
    comparison alone collapses: it cannot tell two coincident
    points from hundreds.  The records' own counts make that
    distinction -- a coincident live sample disarms a proof
    only when it carries at least the proof's own weight of
    samples.  (The pre-existing shape is also pinned by
    test_sizing_worker: two identical -$1.00 losers against a
    1,200-trade proof fall back to the proof.)"""

    def _farm(self, family, live_returns):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        write_proof(farm, family, POSITIVE_SAMPLE)
        seed_live(farm, "kalshi", family, live_returns)
        return farm

    def test_coincident_losers_below_proof_weight_fall_back(self):
        farm = self._farm("fixture-coincident-light-v1",
                          [-1.0] * 60)
        rec = sizing.family_record(farm, "kalshi",
                                   "fixture-coincident-light-v1")
        self.assertEqual(rec["live"]["std"], 0.0)
        self.assertEqual(rec["source"], "proof")
        self.assertFalse(rec["live_overruled_proof"])
        self.assertTrue(size(farm, "kalshi",
                             "fixture-coincident-light-v1")
                        ["sized"])

    def test_coincident_losers_at_proof_weight_stand_down(self):
        # 250 straight full losses against a 200-trade proof:
        # the purest bleed there is, and the record is
        # decisive on both of the rule's comparisons.
        farm = self._farm("fixture-coincident-heavy-v1",
                          [-1.0] * 250)
        rec = sizing.family_record(farm, "kalshi",
                                   "fixture-coincident-heavy-v1")
        self.assertEqual(rec["source"], "live")
        self.assertTrue(rec["live_overruled_proof"])
        self.assertEqual(size(farm, "kalshi",
                              "fixture-coincident-heavy-v1")
                         ["dollars"], 0.0)


class RearmTests(unittest.TestCase):
    def _stood_down_farm(self, family):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        write_proof(farm, family, STANDDOWN_PROOF)
        seed_live(farm, "kalshi", family, DECISIVE_LOSERS)
        rec = sizing.family_record(farm, "kalshi", family)
        assert rec["source"] == "live" and rec["mu_adj"] < 0
        return farm

    def test_fresh_precise_proof_rearms(self):
        farm = self._stood_down_farm("fixture-rearm-proof-v1")
        write_proof(farm, "fixture-rearm-proof-v1",
                    PRECISE_POSITIVE_SAMPLE, now=NOW + 1000)
        rec = sizing.family_record(farm, "kalshi",
                                   "fixture-rearm-proof-v1")
        self.assertEqual(rec["source"], "proof")
        self.assertFalse(rec["live_overruled_proof"])
        self.assertGreater(rec["mu_adj"], 0)
        self.assertTrue(size(farm, "kalshi",
                             "fixture-rearm-proof-v1")["sized"])

    def test_live_record_turning_positive_rearms(self):
        farm = self._stood_down_farm("fixture-rearm-live-v1")
        seed_live(farm, "kalshi", "fixture-rearm-live-v1",
                  TIGHT_WINNERS, start=500)
        combined = DECISIVE_LOSERS + TIGHT_WINNERS
        _, want_bound, _ = stats(combined)
        self.assertGreater(want_bound, 0)
        rec = sizing.family_record(farm, "kalshi",
                                   "fixture-rearm-live-v1")
        self.assertEqual(rec["source"], "live")
        self.assertAlmostEqual(rec["mu_adj"], want_bound,
                               places=5)
        self.assertTrue(size(farm, "kalshi",
                             "fixture-rearm-live-v1")["sized"])


class UnchangedShapesTests(unittest.TestCase):
    def test_empty_live_positive_proof_still_arms(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        family = "fixture-t12m-shape-v1"
        write_proof(farm, family, POSITIVE_SAMPLE)
        rec = sizing.family_record(farm, "kalshi", family)
        self.assertEqual(rec["source"], "proof")
        self.assertFalse(rec["live_overruled_proof"])
        self.assertIsNone(rec["live_half_width"])
        self.assertTrue(size(farm, "kalshi", family)["sized"])

    def test_negative_proof_and_negative_live_still_down(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = bare_farm(tmp)
        family = "fixture-t10m-shape-v1"
        write_proof(farm, family, NEGATIVE_SAMPLE)
        seed_live(farm, "kalshi", family, DECISIVE_LOSERS)
        rec = sizing.family_record(farm, "kalshi", family)
        self.assertLess(rec["mu_adj"], 0)
        self.assertFalse(rec["live_overruled_proof"])
        self.assertEqual(size(farm, "kalshi",
                              family)["dollars"], 0.0)


if __name__ == "__main__":
    unittest.main()
