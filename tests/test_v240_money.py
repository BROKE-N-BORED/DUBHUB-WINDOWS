"""v2.4.0 proof: per-platform paper accounts, the migration
that splits the one pot, and the learned allocation that
replaced the fixed 5% / 10% caps.

* Migration on a real-shaped DB: total worth, cash and vault
  are identical before and after to the cent; every finished
  trade is still present and attributed to its own platform;
  the split follows lifetime traded dollars.
* Allocation: at a small balance the trade's own fee minimum
  governs the bound; at a large balance the learned fraction
  governs -- the difference comes from fee math, not a fixed %.
* The allocation analyst's adjustment moves a platform's
  parameters and is recorded with before/after values.
* A Kalshi win sweeps into the KALSHI set-aside only.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from agent_farm import allocation, money
from agent_farm.core import Farm
from test_entries_hold_proof import LIMITS, cand

NOW = 1_800_000_000.0


def _pick(farm, lane, state, dollars, pnl=None, price=0.40,
          vault=0.0, filled=1, outcome_ts=None, created=None):
    farm.ex(
        "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
        "state,price,dollars,contracts,avg_price,fee,pnl,vault,"
        "filled,numbers,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,"
        "?,?,?,?,?,?)",
        (created or NOW - 100000, lane, "S-%s" % lane, "r", "yes",
         state, price, dollars,
         (dollars / price) if filled and price else 0,
         price if filled else None,
         round(0.02 * dollars, 4) if filled else 0.0,
         pnl, vault, filled, json.dumps({"timeframe": "15m"}),
         outcome_ts))


class Migration(Case := unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.p = self.farm.trading.picks
        self.p.save_settings(LIMITS)
        # Real-shaped history: Kalshi did most of the trading,
        # Polymarket some, Coins none yet; one open Kalshi pick,
        # refusals, and set-aside already locked from wins.
        _pick(self.farm, "kalshi", "settled", 100.0, pnl=12.0,
              vault=3.0, outcome_ts=NOW - 90000)
        _pick(self.farm, "kalshi", "settled", 100.0, pnl=-8.0,
              outcome_ts=NOW - 80000)
        _pick(self.farm, "shadow-kalshi", "settled", 50.0,
              pnl=4.0, vault=1.0, outcome_ts=NOW - 70000)
        _pick(self.farm, "polymarket", "settled", 40.0, pnl=6.0,
              vault=1.5, outcome_ts=NOW - 60000)
        _pick(self.farm, "kalshi", "open", 25.0, filled=1,
              created=NOW - 5000)
        _pick(self.farm, "kalshi", "refused", 10.0, filled=0,
              created=NOW - 1000)
        _pick(self.farm, "coins", "refused", 10.0, filled=0,
              created=NOW - 1000)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reconciles_to_the_cent(self):
        before = money.unified_money(self.farm.db, NOW)
        rec = money.migrate_platform_money(self.farm.db, NOW)
        self.assertTrue(rec["ok"], rec)
        after = money.platform_money(self.farm.db, NOW)
        self.assertTrue(after["migrated"])
        t = after["totals"]
        self.assertAlmostEqual(t["worth"], before["worth"],
                               places=2)
        self.assertAlmostEqual(t["cash"], before["cash"],
                               places=2)
        self.assertAlmostEqual(t["vault"], before["vault"],
                               places=2)
        self.assertAlmostEqual(t["vault"], 5.5, places=2)
        # Finished record preserved and attributed per platform.
        rows = after["platforms"]
        self.assertEqual(rows["kalshi"]["finished_count"], 3)
        self.assertEqual(rows["polymarket"]["finished_count"], 1)
        self.assertAlmostEqual(rows["kalshi"]["finished"], 8.0,
                               places=2)
        self.assertAlmostEqual(rows["polymarket"]["finished"],
                               6.0, places=2)
        self.assertAlmostEqual(rows["kalshi"]["vault"], 4.0,
                               places=2)
        self.assertAlmostEqual(rows["polymarket"]["vault"], 1.5,
                               places=2)
        self.assertEqual(rows["kalshi"]["open_count"], 1)
        # Split follows lifetime traded dollars: Kalshi traded
        # $250 of $290, Polymarket $40, Coins nothing (reserve).
        starts = money.platform_starts(self.farm.db)
        self.assertAlmostEqual(sum(starts.values()), 1000.0,
                               places=2)
        self.assertGreater(starts["kalshi"], starts["polymarket"])
        self.assertGreater(starts["polymarket"], starts["coins"])
        self.assertGreater(starts["coins"], 0.0)

    def test_idempotent(self):
        first = money.migrate_platform_money(self.farm.db, NOW)
        self.assertTrue(first["ok"])
        starts = money.platform_starts(self.farm.db)
        second = money.migrate_platform_money(self.farm.db, NOW)
        # The second call returns the stored migration record
        # and changes nothing.
        self.assertTrue(second and second.get("ok"))
        self.assertEqual(second.get("starts"), first["starts"])
        self.assertEqual(money.platform_starts(self.farm.db),
                         starts)

    def test_refusal_counts_bucket_causes(self):
        self.farm.ex(
            "UPDATE dynamic_picks SET reason=? WHERE lane='coins'",
            ("refused: the smallest size whose fees stop "
             "dominating this trade is $10.00",))
        counts = money.refusal_counts(self.farm.db, NOW)
        self.assertIn("coins", counts)
        self.assertGreaterEqual(
            counts["coins"]["by_cause"].get("fee minimum", 0), 1)
        self.assertGreaterEqual(counts["coins"]["total"], 1)


class AllocationBounds(unittest.TestCase):
    def test_fee_minimum_governs_small_balance(self):
        params = {"kelly_fraction": 0.10, "max_risk_fraction": 0.05,
                  "group_fraction": 0.10, "version": 1}
        # Coins carry a fixed $10 venue minimum order. On a
        # $100 platform the learned 5% bound is $5 -- under the
        # minimum -- so the trade's own fee minimum sets the
        # bound, and it is a LARGER share of the small account.
        bound, which = allocation.bound_for(params, 100.0, 10.0,
                                            100.0)
        self.assertEqual(which, "fee minimum")
        self.assertAlmostEqual(bound, 10.0, places=2)
        # $10,000 platform: the learned fraction governs.
        bound, which = allocation.bound_for(params, 10000.0, 10.0,
                                            10000.0)
        self.assertEqual(which, "learned bound")
        self.assertAlmostEqual(bound, 500.0, places=2)

    def test_minimum_viable_from_the_trade_numbers(self):
        # Coins: the venue's fixed $10 minimum order.
        self.assertEqual(
            allocation.minimum_viable_size("coins"), 10.0)
        # Kalshi: one contract at its fee-loaded cost -- the
        # per-contract fee is the same drag at any size, so no
        # larger floor is invented.
        mv = allocation.minimum_viable_size("kalshi", price=0.50)
        self.assertGreater(mv, 0.50)
        self.assertLess(mv, 0.60)
        # Polymarket: the market's own minimum shares x price.
        self.assertAlmostEqual(
            allocation.minimum_viable_size(
                "polymarket", price=0.50, min_order_size=5),
            2.50, places=2)

    def test_cash_binds_last(self):
        params = {"kelly_fraction": 0.10, "max_risk_fraction": 0.20,
                  "group_fraction": 0.30, "version": 1}
        bound, which = allocation.bound_for(params, 1000.0, 2.59,
                                            12.0)
        self.assertEqual(which, "platform cash")
        self.assertAlmostEqual(bound, 12.0, places=2)


class AnalystAdjusts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.p = self.farm.trading.picks
        self.p.save_settings(LIMITS)
        money.migrate_platform_money(self.farm.db, NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_adjustment_recorded_with_before_after(self):
        # 25 settled Kalshi trades, strongly profitable after
        # fees: the analyst must move Kalshi's sizing and record
        # exactly what changed and why.
        for i in range(25):
            _pick(self.farm, "kalshi", "settled", 20.0, pnl=3.0,
                  outcome_ts=NOW - 50000 + i * 60,
                  created=NOW - 60000 + i * 60)
        before = allocation.params_for(self.farm, "kalshi", NOW)
        out = allocation.AllocationAnalyst(
            self.farm, "kalshi").review(NOW)
        self.assertTrue(out["adjustments"], out["plain"])
        rows = self.farm.q(
            "SELECT * FROM allocation_adjustments "
            "WHERE platform='kalshi'")
        self.assertTrue(rows)
        for r in rows:
            self.assertIsNotNone(r["before_value"])
            self.assertIsNotNone(r["after_value"])
            self.assertTrue(r["reason"])
            self.assertTrue(r["evidence"])
        after = allocation.params_for(self.farm, "kalshi", NOW)
        self.assertGreater(after["version"], before["version"])
        # Polymarket was not touched by Kalshi's review.
        self.assertFalse(self.farm.q(
            "SELECT * FROM allocation_adjustments "
            "WHERE platform='polymarket'"))

    def test_flat_record_changes_nothing(self):
        # A record with no profit and no loss in it indicates no
        # better value: the growth arithmetic is flat at every
        # stake and every bound, so the analyst sets nothing.
        # (There is no minimum-evidence count any more -- a
        # short PROFITABLE record does move the values, because
        # its own arithmetic says so; see AnalystSetsToBest.)
        for i in range(5):
            _pick(self.farm, "kalshi", "settled", 20.0, pnl=0.0,
                  outcome_ts=NOW - 50000 + i * 60,
                  created=NOW - 60000 + i * 60)
        out = allocation.AllocationAnalyst(
            self.farm, "kalshi").review(NOW)
        self.assertEqual(out["adjustments"], [])
        self.assertFalse(self.farm.q(
            "SELECT * FROM allocation_adjustments "
            "WHERE platform='kalshi'"))


class PerPlatformVault(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.p = self.farm.trading.picks
        self.p.save_settings(LIMITS)
        self.p.set_enabled(True)
        money.migrate_platform_money(self.farm.db, NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def test_kalshi_win_sweeps_to_kalshi_only(self):
        # Kalshi's own set-aside percent: 50%. No percent chosen
        # for the other platforms and none account-wide, so only
        # Kalshi sweeps.
        self.farm.set_setting("vault_pct_chosen_kalshi", "1")
        self.farm.set_setting("dyn_vault_pct_kalshi", "50")
        rows = self.p.evaluate([cand()], NOW)
        self.assertEqual(len(rows), 1)
        row = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi' "
            "ORDER BY id DESC LIMIT 1")[0]
        row["pnl"] = 20.0
        self.p._finish(row, NOW, "test settlement")
        pm = money.platform_money(self.farm.db, NOW)
        self.assertAlmostEqual(pm["platforms"]["kalshi"]["vault"],
                               10.0, places=2)
        self.assertAlmostEqual(
            pm["platforms"]["polymarket"]["vault"], 0.0, places=2)
        self.assertAlmostEqual(pm["platforms"]["coins"]["vault"],
                               0.0, places=2)


if __name__ == "__main__":
    unittest.main()
