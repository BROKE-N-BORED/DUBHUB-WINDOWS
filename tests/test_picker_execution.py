"""Picker execution (Joshua's D1 ruling, 2026-12-20).

The picker layer is made to work as designed, never retired:
PickerTeam PICKS ONLY, and the lane execution step downstream
(architecture.execute_picker_takes) hands every recorded "take"
to its platform lane's existing execution path. The lane
re-judges the candidate on the current real book, after fees,
at the edge analyst's worker-set bar: a pass trades through the
lane's normal paper path, a fail is REFUSED with the lane's
reason, a stale take is CLOSED unexecuted, and no take ever
executes twice.

On v247 every one of these tests fails: nothing consumed
picker_decisions at all, and PickerTeam.decide demanded a
hard-coded 1% GROSS bar (no fees, no analyst value) before it
would even record a take.

Paper only, no network: every book, model and market below is a
saved shape or a fake getter, exactly as the lanes' own tests
drive them.
"""
import json
import math
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from tests.proof_fixture import qualify_test_strategies
from tests.test_all_data_learning_visible import make
from tests.test_polymarket_paper import market as pm_market, NOW as PM_NOW
from agent_farm import architecture as arch
from agent_farm import polymarket as pm
from agent_farm import shadow
from agent_farm.core import Farm
from agent_farm.picks import MAIN_RULE

LIMITS = {"allowance": "1000", "per_trade": "200", "exposure": "400",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "150", "vault_pct": "25"}


def pin_platform(farm, platform, amount=1000.0):
    """v2.4.8: sizing reads the platform's OWN account
    (money.cash_available).  These fixtures save typed limits
    after the farm (and its one-time platform migration) already
    exist, so the migration never split the allowance here;
    pin the platform's starting balance directly, the way
    test_paper_money's fixture does."""
    from agent_farm.money import PLATFORMS
    farm.ex("CREATE TABLE IF NOT EXISTS platform_accounts("
            "platform TEXT PRIMARY KEY, start REAL NOT NULL,"
            "ts REAL NOT NULL)")
    for p in PLATFORMS:
        farm.ex("INSERT INTO platform_accounts(platform,start,ts)"
                " VALUES(?,?,?) ON CONFLICT(platform) DO UPDATE"
                " SET start=excluded.start",
                (p, amount if p == platform else 0.0, 1_800_000_000.0))


def seed_take(farm, platform, market_key, ts, reason="test take"):
    arch.ensure_schema(farm)
    return farm.ex(
        "INSERT INTO picker_decisions(platform, market_key, ts,"
        " analysis_id, compilation_id, decision, reason, payload)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (platform, market_key, ts, None, None, "take", reason,
         json.dumps({"prob": 0.9, "market": 0.6})))


def executions(farm):
    arch.ensure_schema(farm)
    return farm.q("SELECT * FROM picker_executions ORDER BY "
                  "decision_id")


# ------------------------------------------------------------------
# The pick step itself: no hard-coded gross bar.
# ------------------------------------------------------------------

class PickerBarRemoved(unittest.TestCase):
    def _farm_with_analysis(self, prob, market_prob):
        tmp, farm, _p, now = make(False)
        arch.ensure_schema(farm)
        farm.ex(
            "INSERT INTO platform_analyses(platform, market_key,"
            " ts, model_prob, market_prob, calibrated_prob,"
            " band_json, source) VALUES('kalshi','M1',?,NULL,?,?,"
            "NULL,'test')", (now, market_prob, prob))
        comp = arch.CoordinatorCompiler(farm).compile(now)
        arch.CoordinatorCompiler(farm).distribute(comp, now)
        return tmp, farm, now

    def test_small_gap_is_a_take_now(self):
        # Gap +0.005: under the old hard-coded 1% gross bar this
        # was a skip. The pick carries no bar; the lane's
        # after-fee re-judge at execution is the binding test.
        tmp, farm, now = self._farm_with_analysis(0.805, 0.80)
        try:
            out = arch.PickerTeam(farm, "kalshi").decide("M1", now)
            self.assertEqual(out["decision"], "take")
            self.assertIn("lane execution step", out["reason"])
        finally:
            tmp.cleanup()

    def test_no_gap_is_a_skip(self):
        tmp, farm, now = self._farm_with_analysis(0.795, 0.80)
        try:
            out = arch.PickerTeam(farm, "kalshi").decide("M1", now)
            self.assertEqual(out["decision"], "skip")
            self.assertIn("no advantage over the price",
                          out["reason"])
        finally:
            tmp.cleanup()


# ------------------------------------------------------------------
# Kalshi: the lane's own one-market pass is the execution path.
# ------------------------------------------------------------------

class KalshiCase(unittest.TestCase):
    TICKER = "W1"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.p = self.farm.trading.picks
        qualify_test_strategies(self.farm)
        self.p.save_settings(LIMITS)
        self.p.set_enabled(True)
        self.now = time.time()
        # Recorded shape, as in test_per_trade: the model said
        # 70 and won 60, in two setups (calibration evidence).
        def trades(tag):
            return [{"ticker": "%s%d" % (tag, i), "decision_ts": i,
                     "side": "yes", "chance": 0.70, "won": i < 60,
                     "close_ts": self.now - 86400}
                    for i in range(100)]
        self.farm.trading.setup_evidence = lambda: {
            "Careful Learner": {"trades": trades("A")},
            "Balanced Tester": {"trades": trades("B")}}
        # v2.4.8: Kalshi picks are sized by the sizing worker
        # from the family's own measured record (sizing.py); a
        # family with no record stands down at $0 and the take
        # would be refused for size, not executed.  These tests
        # exercise execution downstream of a sized pick, so the
        # fixture seeds the record the worker reads: a per-$
        # proof record for the Dynamic swarm family (the rule
        # Kalshi picks are saved under), positive with a
        # positive lower bound, throwaway database only.
        from agent_farm.control import record_proof
        record_proof(self.farm, MAIN_RULE, 200, 0.05, 0.02, 5.0,
                     data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees",
                     now=self.now)
        pin_platform(self.farm, "kalshi")
        self._seed_market()

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_market(self, yes_bids=((0.57, 500),),
                     no_bids=((0.38, 500), (0.40, 500))):
        now = self.now
        self.farm.trading.upsert_window({
            "ticker": self.TICKER, "open_ts": now - 300,
            "close_ts": now + 600, "target": 100000,
            "source": "recorded"})
        # A half hour of live snapshots, spot drifting up off the
        # target: the lane's own model view reads a strong Yes.
        for i in range(31):
            ts = now - 1800 + i * 60
            price = 100000 + i * 15
            self.farm.ex(
                "INSERT INTO kalshi_snapshots(ticker,ts,standin,"
                "coinbase,kraken,bitstamp,yes_bid,yes_ask,no_bid,"
                "no_ask,seconds_left,source) VALUES(?,?,?,?,?,?,"
                "?,?,?,?,?,'live')",
                (self.TICKER, ts, price, price, price, price,
                 0.57, 0.60, 0.38, 0.43, 600))
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
            "depth,yes_bids_json,no_bids_json) VALUES(?,?,?,?,?)",
            (self.TICKER, now, 10, json.dumps(list(yes_bids)),
             json.dumps(list(no_bids))))

    def test_take_that_passes_becomes_exactly_one_trade(self):
        did = seed_take(self.farm, "kalshi", self.TICKER, self.now)
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(out["executed"], 1, out)
        rows = executions(self.farm)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision_id"], did)
        self.assertEqual(rows[0]["outcome"], "executed")
        picks = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi' AND "
            "symbol=?", (self.TICKER,))
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["state"], "open")
        self.assertGreater(picks[0]["dollars"], 0)
        self.assertEqual(rows[0]["pick_id"], picks[0]["id"])
        # Idempotent: a second run executes nothing twice.
        out2 = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(
            (out2["executed"], out2["refused"], out2["closed"]),
            (0, 0, 0))
        self.assertEqual(len(executions(self.farm)), 1)
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi' AND "
            "symbol=?", (self.TICKER,))), 1)

    def test_take_that_fails_after_fees_is_refused_with_reason(self):
        # The real book's Yes ask is 98c (No bid 2c): whatever
        # the model thinks, there is no edge after fees.
        self.farm.ex("DELETE FROM kalshi_orderbooks")
        self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
            "depth,yes_bids_json,no_bids_json) VALUES(?,?,?,?,?)",
            (self.TICKER, self.now, 10,
             json.dumps([[0.90, 500]]), json.dumps([[0.02, 500]])))
        seed_take(self.farm, "kalshi", self.TICKER, self.now)
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(out["executed"], 0, out)
        self.assertEqual(out["refused"], 1, out)
        rows = executions(self.farm)
        self.assertEqual(rows[0]["outcome"], "refused")
        self.assertTrue(rows[0]["reason"])
        opens = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi' AND "
            "symbol=? AND state IN ('open','pending')",
            (self.TICKER,))
        self.assertEqual(opens, [])

    def test_stale_take_closes_without_trading(self):
        seed_take(self.farm, "kalshi", self.TICKER,
                  self.now - arch.FRESH_SECONDS - 1)
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(out["closed"], 1, out)
        rows = executions(self.farm)
        self.assertEqual(rows[0]["outcome"], "closed")
        self.assertIn("freshness", rows[0]["reason"])
        self.assertEqual(self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi'"), [])

    def test_emergency_stop_blocks_execution(self):
        did = seed_take(self.farm, "kalshi", self.TICKER, self.now)
        self.farm.set_setting("farm_stopped", "1")
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertTrue(out["stopped"])
        self.assertEqual(executions(self.farm), [])
        self.assertEqual(self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi'"), [])
        # The take stays on the record: resume, and the same
        # take executes -- nothing was burned by the stop.
        self.farm.set_setting("farm_stopped", "0")
        out2 = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(out2["executed"], 1, out2)
        rows = executions(self.farm)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision_id"], did)


# ------------------------------------------------------------------
# Polymarket: the lane's own evaluate/intent/paper path.
# ------------------------------------------------------------------

class PolymarketCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.db.close)
        picks = self.farm.trading.picks
        picks.save_settings(LIMITS)
        picks.set_enabled(True)
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        self.farm.set_setting("spot_loss_policy", "CUT_LOSSES")
        # v2.4.8: Polymarket picks are sized by the sizing
        # worker from the GBM family's own measured record
        # (sizing.py); with no record the lane stands down and
        # the take is refused for size.  Seed the per-$ proof
        # record the worker reads, positive with a positive
        # lower bound, throwaway database only.
        from agent_farm.control import record_proof
        record_proof(self.farm, pm.PAPER_VARIANT, 200, 0.15,
                     0.10, 5.0, data_snapshot_id="test-snapshot",
                     fee_schedule_version=pm.FEE_VERSION,
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees",
                     now=PM_NOW)
        pin_platform(self.farm, "polymarket")
        shadow.ensure_schema(self.farm)
        self._spot(PM_NOW - 60)
        price = 44000.0
        for i in range(61):
            ts = PM_NOW - (61 - i) * 86400
            self.farm.ex(
                "INSERT OR REPLACE INTO shadow_daily_candles "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("binanceus-usdt-daily", "BTC", ts, price, price,
                 price, price, 1.0))
            price *= math.exp(0.035 if i % 2 else -0.035)
        self.wall = [PM_NOW]
        self.book_ask = 0.38
        self.market_row = pm_market()

        def getter(url):
            if "id=" in url and "/markets" in url:
                return [self.market_row]
            if "/book?" in url:
                return {"market": "0x9", "asset_id": "1119",
                        "timestamp": str(int(self.wall[0] * 1000)),
                        "bids": [{"price": str(self.book_ask - 0.02),
                                  "size": "500"}],
                        "asks": [{"price": str(self.book_ask),
                                  "size": "500"}],
                        "min_order_size": "5", "tick_size": "0.01",
                        "neg_risk": False, "last_trade_price": "0.37"}
            return []

        self.lane = pm.PolymarketLane(
            self.farm, getter=getter,
            clock=lambda: self.wall[0],
            sleeper=lambda n: self.wall.__setitem__(
                0, self.wall[0] + n))

    def _spot(self, ts, price=44000.0):
        self.farm.ex(
            "INSERT INTO spot_scans(ts,product,state,passed,price,"
            "bid,ask) VALUES(?,?,?,?,?,?,?)",
            (ts, "BTC-USD", "RANGE", 1, price, price, price))

    def _analyst_moves_the_bar(self):
        """The edge analyst sets this lane's bar from a graded
        record, exactly as test_edge_analyst proves it does:
        small-edge winners and a bigger-edge loser in the
        candidate history, then the analyst's own review. The
        bar lands at the small edge that actually paid (0.001),
        and the trusted band at the probs that paid (0.71-0.72).
        Nothing here types a bar in by hand."""
        from agent_farm import edge
        self.farm.db.executescript(
            "CREATE TABLE IF NOT EXISTS polymarket_shadow("
            " id INTEGER PRIMARY KEY, market_id TEXT, day_ts REAL,"
            " ts REAL, variant_id TEXT, state TEXT DEFAULT"
            " 'watching', price_0 REAL, best_bid REAL, best_ask"
            " REAL, spread REAL, fee_rate REAL, reason TEXT,"
            " outcome REAL, brier REAL, graded_ts REAL,"
            " UNIQUE(market_id, day_ts));"
            "CREATE TABLE IF NOT EXISTS"
            " polymarket_candidate_history(market_id TEXT,ts REAL,"
            " question TEXT,side TEXT,model_prob REAL,ask REAL,"
            " edge REAL,verdict TEXT,reason TEXT,numbers TEXT);")
        self.farm.db.commit()

        def cand(mid, outcome, prob, ask, edge_v):
            self.farm.ex(
                "INSERT INTO polymarket_shadow(market_id,day_ts,"
                "ts,outcome,graded_ts) VALUES(?,?,?,?,?)",
                (mid, PM_NOW - 90000, PM_NOW - 90000, outcome,
                 PM_NOW - 10))
            self.farm.ex(
                "INSERT INTO polymarket_candidate_history"
                "(market_id,ts,question,side,model_prob,ask,edge,"
                "verdict,reason,numbers) VALUES(?,?,?,?,?,?,?,?,"
                "?,?)",
                (mid, PM_NOW - 100, "Q?", "yes", prob, ask, edge_v,
                 "refused", "", json.dumps(
                     {"liquidity": 5000.0, "fee_rate": 0.0})))

        for i, p in enumerate((0.70, 0.71, 0.72)):
            cand("W%d" % i, 1.0, p, 0.55, 0.001)
        cand("L0", 0.0, 0.71, 0.55, 0.05)
        edge.EdgeAnalyst(self.farm, "polymarket").review(PM_NOW)

    def test_take_that_passes_becomes_exactly_one_trade(self):
        # The market the wired packet data admits once the
        # analyst's bar is set from the record: model 71.3%
        # against a 55c ask; the packet-corrected edge is thin,
        # so the test's typed limits carry the larger allowance
        # position sizing needs to reach the 5-share minimum.
        self._analyst_moves_the_bar()
        self.farm.trading.picks.save_settings(
            {"allowance": "10000", "per_trade": "2000",
             "exposure": "4000", "trade_loss_pct": "35",
             "profit_pct": "40", "correlation": "1500",
             "vault_pct": "25"})
        self.market_row = pm_market(
            question="Will Bitcoin dip to $43,500 in December?",
            bid=0.53, ask=0.55)
        self.book_ask = 0.55
        self._spot(PM_NOW - 30)
        seed_take(self.farm, "polymarket", "9", PM_NOW)
        out = arch.execute_picker_takes(
            self.farm, PM_NOW, polymarket_lane=self.lane)
        self.assertEqual(out["executed"], 1, out)
        rows = executions(self.farm)
        self.assertEqual(rows[0]["outcome"], "executed")
        picks = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='polymarket'")
        self.assertEqual(len(picks), 1)
        self.assertGreater(picks[0]["dollars"], 0)
        self.assertEqual(rows[0]["pick_id"], picks[0]["id"])
        out2 = arch.execute_picker_takes(
            self.farm, PM_NOW, polymarket_lane=self.lane)
        self.assertEqual(
            (out2["executed"], out2["refused"], out2["closed"]),
            (0, 0, 0))
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM dynamic_picks WHERE "
            "lane='polymarket'")), 1)

    def test_take_that_fails_after_fees_is_refused_with_reason(self):
        # Model 71.3% against a 55c ask clears the raw gap, but
        # on the real book the packet-corrected chance leaves
        # ~0.3c after fees -- under the analyst's 4c bar, so the
        # lane refuses with its own numbers and nothing trades.
        self.market_row = pm_market(
            question="Will Bitcoin dip to $43,500 in December?",
            bid=0.53, ask=0.55)
        self.book_ask = 0.55
        self._spot(PM_NOW - 30)
        seed_take(self.farm, "polymarket", "9", PM_NOW)
        out = arch.execute_picker_takes(
            self.farm, PM_NOW, polymarket_lane=self.lane)
        self.assertEqual(out["executed"], 0, out)
        self.assertEqual(out["refused"], 1, out)
        rows = executions(self.farm)
        self.assertEqual(rows[0]["outcome"], "refused")
        self.assertTrue(rows[0]["reason"])
        self.assertEqual(self.farm.q(
            "SELECT * FROM dynamic_picks WHERE "
            "lane='polymarket'"), [])


if __name__ == "__main__":
    unittest.main()
