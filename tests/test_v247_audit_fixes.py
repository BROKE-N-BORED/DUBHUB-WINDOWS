"""v2.4.7 fixes from the 2026-12-20 debug/bottleneck audit.

Each test names the audit finding it covers and fails on the
v2.4.5/v2.4.6 code it fixes:

1. Gate collapse (audit §2.1): learned edge_params on XP had run
   to a one-point ATR band (lo = hi = 0.910642), 0.0 spread
   ceilings, a $244M coin volume floor and a $31k Polymarket
   liquidity floor. Sane bounds now bind every read, every set,
   and repair stored values on first writing read.
2. Learning dead ends (audit §3A/§3B): adjustment_for could never
   qualify capital (hard-coded False), and the picks
   consecutive-loss brake was computed then hard-coded off.
3. Polymarket HTTP errors (audit §2.3): a non-429/403 error was
   logged as a bare status, so the HTTP 422 loop was
   undiagnosable from DUBHUB's own logs. The endpoint, status and
   a bounded response-body snippet are now recorded.
4. Watcher (audit §2.4/§4.3): a coordinator failure was swallowed
   by except: pass, and a stalled cycle left no record of where
   it stopped. Both are now written down.
5. Database indexes (audit §2.6): the aggregate queries the
   audit/monitor run had no indexes (proven by EXPLAIN QUERY
   PLAN on the 2026-12-18 database copy); the ensure-schema
   paths now create them on existing databases too.
"""
import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import edge, learning, polymarket as pm, watcher
from agent_farm.core import Farm
from tests.test_polymarket import FakeFarm, NOW


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()


class GateCollapse(Case):
    # The exact values read live from XP on 2026-12-20.
    COLLAPSED = {
        ("coins", "spot"): {
            "scan_atr_lo_pct": 0.910642, "scan_atr_hi_pct": 0.910642,
            "scan_max_spread_pct": 0.0, "candidate_max_spread": 0.0,
            "scan_min_volume": 244321398.0},
        ("polymarket", "main"): {
            "scan_liquidity": 31062.64, "prob_band_lo": 0.086958,
            "prob_band_hi": 0.304106},
    }

    def seed(self):
        edge.ensure_schema(self.farm)
        for (platform, variant), params in self.COLLAPSED.items():
            edge.params_for(self.farm, platform, variant)
            for param, value in params.items():
                self.farm.ex(
                    "UPDATE edge_params SET value=? WHERE platform=? "
                    "AND variant=? AND param=?",
                    (value, platform, variant, param))

    def test_collapsed_values_are_clamped_on_read(self):
        self.seed()
        coins = edge.params_for(self.farm, "coins", "spot",
                                create=False)
        self.assertLess(coins["scan_atr_lo_pct"],
                        coins["scan_atr_hi_pct"])
        self.assertGreaterEqual(
            coins["scan_atr_hi_pct"] - coins["scan_atr_lo_pct"], 0.25)
        self.assertGreater(coins["scan_max_spread_pct"], 0.0)
        self.assertGreater(coins["candidate_max_spread"], 0.0)
        self.assertLessEqual(coins["scan_min_volume"], 10000000.0)
        poly = edge.params_for(self.farm, "polymarket", "main",
                               create=False)
        self.assertLessEqual(poly["scan_liquidity"], 10000.0)
        # The live band's high end was cut to 0.304: a band that
        # admits no above-even chance is a wall. Floor is 0.50.
        self.assertGreaterEqual(poly["prob_band_hi"], 0.50)
        self.assertGreaterEqual(
            poly["prob_band_hi"] - poly["prob_band_lo"], 0.05)

    def test_repair_is_written_back_on_writing_read(self):
        self.seed()
        edge.params_for(self.farm, "coins", "spot")  # create=True
        row = self.farm.one(
            "SELECT value FROM edge_params WHERE platform='coins' "
            "AND variant='spot' AND param='scan_max_spread_pct'")
        self.assertGreater(row["value"], 0.0)
        row = self.farm.one(
            "SELECT value FROM edge_params WHERE platform='coins' "
            "AND variant='spot' AND param='scan_min_volume'")
        self.assertLessEqual(row["value"], 10000000.0)

    def test_analyst_cannot_set_outside_the_bounds(self):
        edge.ensure_schema(self.farm)
        analyst = edge.EdgeAnalyst(self.farm, "coins")
        edge.params_for(self.farm, "coins", "spot")
        applied = []
        adj = analyst._adjust(
            "spot", "scan_min_volume", 1000000.0, 244321398.0,
            {}, "test set", NOW, applied.append)
        self.assertIsNotNone(adj)
        self.assertLessEqual(adj["after"], 10000000.0)
        self.assertEqual(applied, [adj["after"]])
        adj = analyst._adjust(
            "spot", "scan_max_spread_pct", 0.5, 0.0,
            {}, "test set", NOW, applied.append)
        self.assertGreater(adj["after"], 0.0)


class CapitalQualification(unittest.TestCase):
    """A qualifying shadow book CAN qualify; a thin one cannot."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        learning.ensure_schema(self.farm)

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def seed_record(self, n, pnl=1.0, dollars=10.0):
        for i in range(n):
            self.farm.ex(
                "INSERT INTO learning_outcomes(outcome_key,"
                "variant_id,lane,source_kind,outcome_kind,state,"
                "signal_ts,pnl,pnl_fraction) VALUES(?,?,?,?,?,?,?,?,?)",
                ("k%03d" % i, "variant-x", "kalshi", "shadow",
                 "taken", "closed", 1000.0 + i, pnl,
                 pnl / dollars))
        self.farm.ex(
            "INSERT INTO learning_adjustments(fingerprint,variant_id,"
            "band_key,kind,status,version,size_factor,extra_edge,"
            "train_n,oos_n,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("fp-x", "variant-x", "variant:*", "promote_candidate",
             "active", 1, 1.10, 0.0, n - 5, 5, 2000.0, 2000.0))

    def test_strong_record_qualifies(self):
        self.seed_record(35)            # 35 settled, all +10%
        adj = learning.adjustment_for(self.farm, "variant-x")
        self.assertTrue(adj["promote_candidate"])
        self.assertTrue(adj["qualifies_capital"])
        self.assertEqual(adj["numbers"]["qualify_settled"], 35)
        self.assertGreater(adj["numbers"]["qualify_net"], 0)

    def test_thin_record_does_not_qualify(self):
        self.seed_record(15)            # the old promote fixture
        adj = learning.adjustment_for(self.farm, "variant-x")
        self.assertTrue(adj["promote_candidate"])
        self.assertFalse(adj["qualifies_capital"])

    def test_losing_record_does_not_qualify(self):
        self.seed_record(35, pnl=-1.0)
        adj = learning.adjustment_for(self.farm, "variant-x")
        self.assertFalse(adj["qualifies_capital"])


class LossBrake(unittest.TestCase):
    """The consecutive-loss brake engages on its computed terms."""

    def test_brake_engages_and_releases(self):
        from tests.test_per_trade import Case as PicksCase, cand
        case = PicksCase()
        case.setUp()
        try:
            import json as _json
            for i in range(3):
                case.farm.ex(
                    "INSERT INTO dynamic_picks(created,lane,symbol,"
                    "rule,side,state,dollars,pnl,numbers,outcome_ts) "
                    "VALUES(?,?,?,?,?,'settled',30,-30,?,?)",
                    (case.now - 1000 + i, "kalshi", "L%d" % i,
                     cand()["rule"], "yes",
                     _json.dumps({"timeframe": "15m"}),
                     case.now - 100 + i))
            learned = case.p._learning(cand(), case.now)
            self.assertTrue(learned["brake_active"])
            self.assertTrue(learned["brake_error"])
            # Long after the cooldown the same streak no longer
            # brakes: the brake rests the lane, it does not stop it.
            later = case.p._learning(cand(), case.now + 10 * 3600)
            self.assertFalse(later["brake_active"])
        finally:
            case.tearDown()


class PolymarketHttpDetail(unittest.TestCase):
    def test_422_records_endpoint_status_and_body(self):
        farm = FakeFarm()
        body = b'{"error":"offset too large, use keyset"}'

        def getter(url, timeout=15):
            raise urllib.error.HTTPError(
                url, 422, "Unprocessable Entity", {},
                io.BytesIO(body))

        client = pm.PolymarketClient(farm, getter=getter,
                                     clock=lambda: NOW,
                                     sleeper=lambda s: None)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            client.get("https://gamma-api.polymarket.com/markets?"
                       "offset=2100")
        self.assertIn("422", caught.exception.dubhub_http_detail)
        self.assertIn("/markets", caught.exception.dubhub_http_detail)
        self.assertIn("offset too large",
                      caught.exception.dubhub_http_detail)
        row = farm.one("SELECT * FROM polymarket_requests")
        self.assertEqual(row["outcome"], "http_422")
        self.assertIn("offset too large", row["detail"])


class WatcherCoordinatorFailure(Case):
    def test_coordinator_failure_is_recorded_not_swallowed(self):
        self.farm.trading.recording_poll = (
            lambda now=None: type("R", (), {"skipped": "",
                                            "errors": [],
                                            "snapshot": None})())
        with mock.patch(
                "agent_farm.architecture.coordinator_cycle",
                side_effect=RuntimeError("coordinator boom")):
            r = watcher.watcher_cycle(self.farm, NOW)
        self.assertEqual(r["counts"].get("coordinator_error"),
                         "RuntimeError: coordinator boom")
        self.assertIn("Coordinator problem", r["detail"])
        beat = self.farm.one(
            "SELECT * FROM lane_heartbeat WHERE lane='coordinator'")
        self.assertIsNotNone(beat)
        self.assertEqual(beat["status"], "error")

    def test_cycle_log_opens_and_closes(self):
        self.farm.trading.recording_poll = (
            lambda now=None: type("R", (), {"skipped": "",
                                            "errors": [],
                                            "snapshot": None})())
        with mock.patch(
                "agent_farm.architecture.coordinator_cycle",
                return_value=None):
            watcher.watcher_cycle(self.farm, NOW)
        rows = self.farm.q("SELECT * FROM watcher_cycle_log")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["started"], NOW)
        self.assertIsNotNone(rows[0]["finished"])


class AggregateIndexes(Case):
    def test_ensure_schema_creates_indexes_on_existing_db(self):
        pm.ensure_schema(self.farm)
        self.farm.ex(
            "CREATE TABLE IF NOT EXISTS "
            "polymarket_candidate_history(market_id TEXT,ts REAL,"
            "question TEXT,side TEXT,model_prob REAL,ask REAL,"
            "edge REAL,verdict TEXT,reason TEXT,numbers TEXT)")
        pm.ensure_schema(self.farm)
        learning.ensure_schema(self.farm)
        from agent_farm import control
        control.ensure_schema(self.farm)
        names = {r["name"] for r in self.farm.q(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        for wanted in ("polymarket_candidate_history_ts",
                       "polymarket_candidate_history_market",
                       "learning_outcomes_shadow_closed",
                       "learning_adjustments_variant_status",
                       "strategy_proof_variant_ts"):
            self.assertIn(wanted, names)
        plan = [str(r) for r in self.farm.q(
            "EXPLAIN QUERY PLAN SELECT * FROM "
            "polymarket_candidate_history ORDER BY ts")]
        self.assertTrue(any("USING INDEX" in p for p in plan), plan)


if __name__ == "__main__":
    unittest.main()
