"""The governor principle, proven: governing values are a
worker's decision from the lane's own record, set directly to
the value the record indicates is best -- no constants table,
no ranges, no step caps, no minimum evidence counts.

* A strong lane's fraction ceiling is set UP to its record's
  own growth-optimal multiplier, and a weaker lane's is set
  DOWN to its own -- through the same code path, in the same
  review pass, each landing within a rounding step of the
  value an independent brute-force search over the fixture's
  returns finds.
* A bleeding lane's drawdown values are set from its own
  deepest fall; a lane that never fell keeps the priors.
* Every change lands in the shared allocation_adjustments
  record with before/after, a reason and the evidence.
* A farm with no record moves nothing: the priors stand.
* The allocation analyst sets its Kelly fraction the same
  way, from the same kind of record.

Offline, synthetic records only.
"""
import math
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_farm import allocation, money
from agent_farm import governor as G
from agent_farm.core import Farm


def seed_pick(farm, lane, dollars, pnl, ts, symbol="S"):
    """A settled pick whose cost is exactly ``dollars`` (no
    fill saved, so the cost accounting reads the committed
    dollars) and whose result is ``pnl``."""
    farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,state,"
            "price,dollars,pnl,outcome_ts) VALUES(?,?,?,"
            "'settled',0.5,?,?,?)", (ts, lane, symbol, dollars,
                                     pnl, ts))


def brute_force_best_multiplier(returns):
    """The growth-optimal stake multiplier of these per-dollar
    returns, found by an independent grid search -- the test's
    own expectation, computed from the fixture's record, not
    from the code under test."""
    def growth(m):
        total = 0.0
        for r in returns:
            term = 1.0 + m * r
            if term <= 0:
                return float("-inf")
            total += math.log(term)
        return total
    best_m, best_v = 0.0, growth(0.0)
    m = 0.0
    while m <= 1.0:
        v = growth(m)
        if v > best_v:
            best_m, best_v = m, v
        m += 0.0005
    return best_m


# Kalshi's record: 20 wins at +50% of stake, 10 losses at
# -60%. Its growth-optimal multiplier is 4/9 ~= 0.444 -- above
# the 0.25 prior, so the governor must loosen.
STRONG = [(100.0, 50.0)] * 20 + [(100.0, -60.0)] * 10
STRONG_RETURNS = [0.5] * 20 + [-0.6] * 10
# Polymarket's record: 20 wins at +30%, 12 losses at -45%.
# Its growth-optimal multiplier is ~= 0.139 -- below the 0.25
# prior, so the governor must tighten.
WEAK = [(100.0, 30.0)] * 20 + [(100.0, -45.0)] * 12
WEAK_RETURNS = [0.3] * 20 + [-0.45] * 12


def seed_record(farm, lane, record, base):
    # Interleave wins and losses so the equity path is a path,
    # not a cliff: two wins, one loss, repeat.
    wins = [r for r in record if r[1] > 0]
    losses = [r for r in record if r[1] <= 0]
    seq = []
    wi = li = 0
    while wi < len(wins) or li < len(losses):
        for _ in range(2):
            if wi < len(wins):
                seq.append(wins[wi])
                wi += 1
        if li < len(losses):
            seq.append(losses[li])
            li += 1
    for i, (dollars, pnl) in enumerate(seq):
        seed_pick(farm, lane, dollars, pnl, base + i * 60)


class GovernorSetsToBest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        self.now = time.time()
        self.base = self.now - 200000
        # The recorded whole the governor measures against,
        # written the way a real farm's money setup writes it
        # (the invented-1000 fallback is gone -- v2.4.2).
        self.farm.set_setting("dyn_allowance", "1000")

    def test_strong_loosens_weak_tightens_same_pass(self):
        seed_record(self.farm, "kalshi", STRONG, self.base)
        seed_record(self.farm, "polymarket", WEAK, self.base)
        out = G.review_all(self.farm, self.now)
        self.assertTrue(out.get("ran"), out)
        for lane in ("kalshi", "polymarket"):
            self.assertNotIn("error", out["lanes"][lane],
                             out["lanes"][lane])
        k = G.params_for(self.farm, "kalshi", create=False)
        p = G.params_for(self.farm, "polymarket", create=False)
        # Each lane's ceiling is its own record's best value.
        self.assertAlmostEqual(
            k["fraction_max"],
            brute_force_best_multiplier(STRONG_RETURNS),
            delta=0.01)
        self.assertAlmostEqual(
            p["fraction_max"],
            brute_force_best_multiplier(WEAK_RETURNS),
            delta=0.01)
        # ...which loosens the strong lane off the prior and
        # tightens the weak one, through the same code path.
        self.assertGreater(k["fraction_max"], G.PRIORS["fraction_max"])
        self.assertLess(p["fraction_max"], G.PRIORS["fraction_max"])
        # Every change is in the shared adjustments record with
        # before/after, a reason and the evidence pack.
        for lane in ("kalshi", "polymarket"):
            rows = self.farm.q(
                "SELECT * FROM allocation_adjustments WHERE "
                "platform=? AND param='governor_fraction_max'",
                (lane,))
            self.assertEqual(len(rows), 1, rows)
            row = rows[0]
            self.assertEqual(row["before_value"],
                             G.PRIORS["fraction_max"])
            self.assertAlmostEqual(
                row["after_value"],
                k["fraction_max"] if lane == "kalshi"
                else p["fraction_max"], places=6)
            self.assertTrue(row["reason"])
            self.assertTrue(row["evidence"])

    def test_bleeding_lane_drawdown_values_come_from_its_fall(self):
        # Ten straight losses of $45 on $100 stakes: the lane
        # fell $450 of the $1,000 allowance and never recovered.
        for i in range(10):
            seed_pick(self.farm, "polymarket", 100.0, -45.0,
                      self.base + i * 60)
        # A lane that only won has no fall to learn from.
        for i in range(6):
            seed_pick(self.farm, "kalshi", 100.0, 25.0,
                      self.base + i * 60)
        G.review_all(self.farm, self.now)
        p = G.params_for(self.farm, "polymarket", create=False)
        # The taper now reaches its floor at the deepest fall
        # the lane's own record shows -- 45% of the allowance,
        # not the 10% prior -- and the lockout drawdown bar is
        # set from the same fall.
        self.assertAlmostEqual(p["taper_full"], 0.45, places=6)
        self.assertAlmostEqual(p["lockout_drawdown"], 0.45,
                               places=6)
        rows = self.farm.q(
            "SELECT * FROM allocation_adjustments WHERE "
            "platform='polymarket' AND "
            "param='governor_taper_full'")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["before_value"],
                         G.PRIORS["taper_full"])
        self.assertAlmostEqual(rows[0]["after_value"], 0.45,
                               places=6)
        # The winning lane's taper stands at the prior: its
        # record shows no fall to set it from.
        k = G.params_for(self.farm, "kalshi", create=False)
        self.assertEqual(k["taper_full"], G.PRIORS["taper_full"])
        self.assertEqual(k["lockout_drawdown"],
                         G.PRIORS["lockout_drawdown"])

    def test_fresh_farm_moves_nothing(self):
        out = G.review_all(self.farm, self.now)
        self.assertTrue(out.get("ran"), out)
        self.assertFalse(self.farm.q(
            "SELECT * FROM allocation_adjustments WHERE "
            "param LIKE 'governor_%'"))
        for lane in G.LANES:
            params = G.params_for(self.farm, lane, create=False)
            for name, prior in G.PRIORS.items():
                self.assertEqual(params[name], prior,
                                 (lane, name))


class AnalystSetsToBest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        self.now = time.time()
        self.base = self.now - 200000
        # The recorded whole the governor measures against,
        # written the way a real farm's money setup writes it
        # (the invented-1000 fallback is gone -- v2.4.2).
        self.farm.set_setting("dyn_allowance", "1000")

    def test_kelly_set_to_the_records_best(self):
        money._ensure_platform_accounts(self.farm.db)
        self.farm.ex("INSERT INTO platform_accounts(platform,"
                     "start,ts) VALUES('kalshi',1000.0,?)",
                     (self.base,))
        seed_record(self.farm, "kalshi", STRONG, self.base)
        before = allocation.params_for(self.farm, "kalshi",
                                       self.now)
        out = allocation.AllocationAnalyst(
            self.farm, "kalshi").review(self.now)
        kelly = [a for a in out["adjustments"]
                 if a["param"] == "kelly_fraction"]
        self.assertEqual(len(kelly), 1, out["plain"])
        # Set directly to the record's own growth-optimal
        # multiplier -- the same value the independent search
        # finds -- not nudged toward it.
        self.assertAlmostEqual(
            kelly[0]["after"],
            brute_force_best_multiplier(STRONG_RETURNS),
            delta=0.01)
        self.assertEqual(kelly[0]["before"],
                         before["kelly_fraction"])
        rows = self.farm.q(
            "SELECT * FROM allocation_adjustments WHERE "
            "platform='kalshi' AND param='kelly_fraction'")
        self.assertEqual(len(rows), 1, rows)
        self.assertTrue(rows[0]["reason"])
        self.assertTrue(rows[0]["evidence"])
        after = allocation.params_for(self.farm, "kalshi",
                                      self.now)
        self.assertAlmostEqual(after["kelly_fraction"],
                               kelly[0]["after"], places=6)
        self.assertGreater(after["version"], before["version"])


if __name__ == "__main__":
    unittest.main()
