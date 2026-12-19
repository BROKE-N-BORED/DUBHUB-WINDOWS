"""The edge analyst: every edge-related demand value is SET to
whatever the variant's full graded record totals best at
(Joshua's governor principle, 2026-12-19 -- "it should be set to
whatever is fucking best").

Covered: priors on a fresh farm (and the read-only path writes
nothing); the Kalshi setup bar lands ON the value the fixture's
own outcomes indicate as best -- computed from the fixture, not
from any step constant; a record whose best value is the current
value produces no change; a thin record (2 graded judgements)
still sets the indicated value in full; there is NO fee floor --
outcomes are already net of fees, so a bar may land below the
record's average fee when the record says so; the entry window
is set from decision-time totals; the registered lane's bar
lands on its indicated value and the engine reads it; the
Polymarket bar and band are set from graded candidate history;
coin values are set from settled picks and closed campaigns;
every move lands in the shared allocation_adjustments record
with before/after and the evidence pack; the invented constants
of the first build (step cap, ceiling, ranges, evidence count)
do not exist in the module.
"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_farm import edge, polymarket, shadow
from agent_farm.core import Farm

NOW = 1_800_000_000.0


def dyn(farm, lane="kalshi", state="settled", pnl=None, shadow=None,
        edge_v=None, numbers=None, fee=0.0, filled=0.0, when=NOW - 100):
    farm.ex(
        "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
        "state,price,edge,fee,filled,pnl,shadow_pnl,numbers,"
        "outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (when, lane, "KXBTC15M", "Dynamic swarm", "yes", state, 0.5,
         edge_v, fee, filled, pnl, shadow,
         json.dumps(numbers or {}), when + 50))


class EdgeAnalystTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        edge.ensure_schema(self.farm)
        from agent_farm import learning
        learning.ensure_schema(self.farm)

    def tearDown(self):
        self.tmp.cleanup()

    def adjustments(self, param=None):
        sql = "SELECT * FROM allocation_adjustments"
        args = ()
        if param:
            sql += " WHERE param=?"
            args = (param,)
        return self.farm.q(sql + " ORDER BY id", args)

    # -- priors ----------------------------------------------------
    def test_priors_on_fresh_farm_and_read_only_writes_nothing(self):
        pm = edge.params_for(self.farm, "polymarket", "main",
                             create=False)
        self.assertEqual(pm["edge_bar"], 0.04)
        self.assertEqual(pm["prob_band_lo"], 0.12)
        self.assertEqual(pm["prob_band_hi"], 0.88)
        self.assertEqual(pm["max_open_per_coin"], 1)
        coins = edge.params_for(self.farm, "coins", "spot",
                                create=False)
        self.assertEqual(coins["setup_move_share"], 0.75)
        self.assertEqual(coins["stop_atr"], 1.5)
        reg = edge.params_for(self.farm, "kalshi", "registered",
                              create=False)
        self.assertEqual(reg["edge_bar"], 0.03)
        rows = self.farm.q("SELECT * FROM edge_params")
        self.assertEqual(rows, [])   # the read-only path wrote none

    def test_setup_values_none_until_a_setup_is_live(self):
        live = edge.setup_values(self.farm)
        self.assertIsNone(live["min_edge_pct"])
        moved = edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(moved, [])
        self.assertEqual(self.adjustments(), [])

    def test_the_invented_constants_do_not_exist(self):
        # The first build wrapped every dynamized value in fixed
        # constants nobody ordered (Joshua, 2026-12-19: "Who said
        # anything about creating new bars at 10%?"). None of
        # that species may exist in the module.
        for name in ("MAX_STEP", "ABS_STEPS", "RANGES", "DEMAND_MAX",
                     "MIN_NEW_GRADED", "MIN_SIDE", "DEMAND_PARAMS"):
            self.assertFalse(hasattr(edge, name), name)
        for priors in edge.PRIORS.values():
            self.assertNotIn("learning_extra_edge", priors)

    # -- the Kalshi setup bar --------------------------------------
    def _live_setup(self, min_edge="5", entry="7"):
        self.farm.set_setting("trading_setup_name", "Careful Learner")
        self.farm.set_setting("trading_min_edge_pct", min_edge)
        self.farm.set_setting("trading_entry_minutes_left", entry)

    def test_setup_bar_lands_on_the_records_best_value(self):
        # The fixture's own arithmetic, per contract after fees:
        #   bar 8%: -2.00 (10 settled at 0.08 lost 0.20 each)
        #   bar 6%: -1.00 (the 0.06 settled made 0.10 each)
        #   bar 5% (current): -1.00
        #   bar 4%: +2.00 (bar-refused at 0.04 graded +0.30 each)
        #   bar 3%: +5.00 (bar-refused at 0.03 graded +0.30 each)
        # The record totals best at 3.00%, so the bar is set to
        # 3.00% -- directly, in one review, with no packet fit on
        # file and no guard consulted.
        self._live_setup()
        for _ in range(10):
            dyn(self.farm, pnl=-2.0, filled=10.0, edge_v=0.08)
            dyn(self.farm, pnl=1.0, filled=10.0, edge_v=0.06)
            dyn(self.farm, state="refused", shadow=0.3, edge_v=0.04,
                numbers={"min_edge": 0.05})
            dyn(self.farm, state="refused", shadow=0.3, edge_v=0.03,
                numbers={"min_edge": 0.05})
        moved = edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(
            float(self.farm.get_setting("trading_min_edge_pct")), 3.0)
        rows = self.adjustments("min_edge_pct")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["platform"], "kalshi")
        self.assertEqual(rows[0]["before_value"], 5.0)
        self.assertEqual(rows[0]["after_value"], 3.0)
        self.assertIn("totals best", rows[0]["reason"])
        pack = json.loads(rows[0]["evidence"])
        self.assertIn("record", pack)
        self.assertIn("at_the_set_value", pack)
        self.assertTrue(any(m["param"] == "min_edge_pct"
                            for m in moved))
        # The window had no decision-time record: untouched.
        self.assertEqual(
            self.farm.get_setting("trading_entry_minutes_left"), "7")

    def test_setup_bar_rises_to_the_records_best_value(self):
        # High edges win, low edges lose: totals peak at 8%.
        #   bar 8%: +2.00; bar 6%: +1.00; bar 5% (current): +1.00;
        #   bar 4%: 0.00. One review moves the bar 5.00 -> 8.00:
        # no step cap and no ceiling stand in the way.
        self._live_setup()
        for _ in range(10):
            dyn(self.farm, pnl=2.0, filled=10.0, edge_v=0.08)
            dyn(self.farm, pnl=-1.0, filled=10.0, edge_v=0.06)
            dyn(self.farm, pnl=-1.0, filled=10.0, edge_v=0.04)
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(
            float(self.farm.get_setting("trading_min_edge_pct")), 8.0)
        rows = self.adjustments("min_edge_pct")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["after_value"], 8.0)

    def test_setup_no_change_when_the_current_value_is_best(self):
        # Settled at 0.06 made money; the bar's refusals at 0.04
        # graded negative. Totals: bar 6%: +1.00, bar 5% (current,
        # same admitted set): +1.00, bar 4%: -2.00. The current
        # value already totals best, so nothing is set.
        self._live_setup()
        for _ in range(10):
            dyn(self.farm, pnl=1.0, filled=10.0, edge_v=0.06)
            dyn(self.farm, state="refused", shadow=-0.3, edge_v=0.04,
                numbers={"min_edge": 0.05})
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(self.farm.get_setting("trading_min_edge_pct"),
                         "5")
        self.assertEqual(self.adjustments(), [])

    def test_thin_record_still_sets_the_indicated_value(self):
        # Two graded judgements are the whole record: +0.50 at
        # 0.06 settled, +0.40 graded at 0.02 refused. Totals:
        # bar 5%: +0.50; bar 2%: +0.90. No evidence count gates
        # the set -- the bar lands on 2.00% in full.
        self._live_setup()
        dyn(self.farm, pnl=0.5, filled=1.0, edge_v=0.06)
        dyn(self.farm, state="refused", shadow=0.4, edge_v=0.02,
            numbers={"min_edge": 0.05})
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(
            float(self.farm.get_setting("trading_min_edge_pct")), 2.0)

    def test_no_fee_floor_the_record_is_already_after_fees(self):
        # The settled record paid 6% of price in average fees --
        # above the current 5.00% bar. The first build's fee
        # floor would have forbidden any ease under 6%. There is
        # no floor now: outcomes are already net of fees, and
        # the record totals best at 3.00% (settled +1.00 at the
        # current bar, +4.00 with the graded refusals admitted),
        # so the bar is set to 3.00%.
        self._live_setup()
        for _ in range(10):
            dyn(self.farm, pnl=1.0, fee=0.6, filled=10.0, edge_v=0.06)
            dyn(self.farm, state="refused", shadow=0.3, edge_v=0.03,
                numbers={"min_edge": 0.05})
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(
            float(self.farm.get_setting("trading_min_edge_pct")), 3.0)

    def test_entry_window_is_set_from_decision_time_totals(self):
        # Picks decided 2 minutes out made 0.20 per contract;
        # picks decided 6 minutes out lost 0.20. Totals by
        # window: 2 min: +2.00; 6 min: 0.00; 7 (current): 0.00.
        # The window is set to 2 minutes -- a five-minute move in
        # one review, no notch and no 1-14 range.
        self._live_setup()
        for _ in range(10):
            dyn(self.farm, pnl=2.0, filled=10.0, edge_v=0.06,
                numbers={"seconds_left": 120})
            dyn(self.farm, pnl=-2.0, filled=10.0, edge_v=0.06,
                numbers={"seconds_left": 360})
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(
            self.farm.get_setting("trading_entry_minutes_left"), "2")
        rows = self.adjustments("entry_minutes_left")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["before_value"], 7.0)
        self.assertEqual(rows[0]["after_value"], 2.0)
        # The bar's own totals tied at every candidate (the two
        # groups cancel), so the bar itself did not move.
        self.assertEqual(self.adjustments("min_edge_pct"), [])

    def test_no_record_no_move(self):
        self._live_setup()
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        self.assertEqual(self.farm.get_setting("trading_min_edge_pct"),
                         "5")
        self.assertEqual(self.adjustments(), [])

    # -- registered lane ---------------------------------------------
    def test_registered_bar_lands_on_indicated_value(self):
        # Per contract after fees, bar recorded on each row 0.03:
        #   taken at 0.05: +0.10 each (+1.00)
        #   taken at 0.04: -0.30 each (-3.00)
        #   graded non-taken at 0.02: +0.05 each (+0.50)
        #   graded non-taken at 0.06: +0.90 each -- NOT the bar's
        #     refusals (0.06 > the recorded 0.03 bar), excluded.
        # Totals: bar 5%: +1.00; bar 4%: -2.00; bar 3% (current):
        # -2.00; bar 2%: -1.50. Best is 0.05, set directly.
        from agent_farm.shadow import KALSHI_T12

        def outcome(key, kind, edge_v, pnl, bar=None):
            self.farm.ex(
                "INSERT INTO learning_outcomes(outcome_key,"
                "variant_id,lane,outcome_kind,state,pnl,fee,"
                "quantity,edge,base_edge_bar,decision_ts,updated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, KALSHI_T12, "kalshi", kind, "closed", pnl,
                 0.02, 10.0, edge_v, bar, NOW - 100, NOW - 50))

        for i in range(10):
            outcome("t5-%d" % i, "taken", 0.05, 1.0)
            outcome("t4-%d" % i, "taken", 0.04, -3.0)
            outcome("r2-%d" % i, "graded", 0.02, 0.5, bar=0.03)
        for i in range(5):
            outcome("r6-%d" % i, "graded", 0.06, 9.0, bar=0.03)
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        learned = edge.value_for(self.farm, "kalshi", "registered",
                                 "edge_bar")
        self.assertAlmostEqual(learned, 0.05)
        self.assertAlmostEqual(shadow._registered_bar(self.farm),
                               0.05)
        rows = [r for r in self.adjustments("edge_bar")
                if r["platform"] == "kalshi"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["before_value"], 0.03)
        self.assertEqual(rows[0]["after_value"], 0.05)

    # -- Polymarket ---------------------------------------------------
    def _pm_tables(self):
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

    def _pm_candidate(self, market, outcome, prob, ask, edge_v):
        self.farm.ex(
            "INSERT INTO polymarket_shadow(market_id,day_ts,ts,"
            "outcome,graded_ts) VALUES(?,?,?,?,?)",
            (market, NOW - 90000, NOW - 90000, outcome, NOW - 10))
        self.farm.ex(
            "INSERT INTO polymarket_candidate_history(market_id,"
            "ts,question,side,model_prob,ask,edge,verdict,reason,"
            "numbers) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (market, NOW - 100, "Q?", "yes", prob, ask, edge_v,
             "refused", "", json.dumps(
                 {"liquidity": 5000.0, "fee_rate": 0.0})))

    def test_polymarket_values_set_from_candidate_history(self):
        # Graded would-be pnl per share after fees (fee rate 0):
        #   prob 0.70, ask 0.60, Yes won:  +0.40 at edge 0.08
        #   prob 0.65, ask 0.70, Yes won:  +0.30 at edge 0.05
        #   prob 0.60, ask 0.55, Yes lost: -0.55 at edge 0.045
        # Edge totals by bar (admitted = edge >= bar): 8c: +0.40;
        # 5c: +0.70; 4.5c: +0.15; 4c (current, same admitted set
        # as 4.5c): +0.15 -> the bar is set to 0.05.
        # Band totals: current 0.12-0.88 admits all: +0.15; the
        # run 0.65-0.70 totals +0.70 -> band set to (0.65, 0.70).
        self._pm_tables()
        self._pm_candidate("M1", 1.0, 0.70, 0.60, 0.08)
        self._pm_candidate("M2", 1.0, 0.65, 0.70, 0.05)
        self._pm_candidate("M3", 0.0, 0.60, 0.55, 0.045)
        edge.EdgeAnalyst(self.farm, "polymarket").review(NOW)
        self.assertAlmostEqual(polymarket._edge_bar(self.farm), 0.05)
        self.assertEqual(polymarket._prob_band(self.farm),
                         (0.65, 0.70))
        rows = [r for r in self.adjustments("edge_bar")
                if r["platform"] == "polymarket"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["before_value"], 0.04)
        self.assertEqual(rows[0]["after_value"], 0.05)
        # Liquidity totals tie at the only recorded value, and
        # there is no volatility or busy record: no other moves.
        self.assertEqual(self.adjustments("scan_liquidity"), [])
        self.assertEqual(self.adjustments("vol_robust"), [])
        self.assertEqual(self.adjustments("max_open_per_coin"), [])

    def test_polymarket_no_record_no_move(self):
        self._pm_tables()
        edge.EdgeAnalyst(self.farm, "polymarket").review(NOW)
        self.assertEqual(self.adjustments(), [])
        self.assertEqual(polymarket._edge_bar(self.farm), 0.04)

    # -- coins ---------------------------------------------------------
    def test_coin_values_set_from_the_settled_record(self):
        # Closed campaigns, grouped by the values actually run:
        #   offset 0.50 / stop 1.5 (the priors): -5.00 twice
        #   offset 0.75 / stop 2.0:              +8.00 twice
        # Group totals: offset 0.75 (+16) beats 0.50 (-10);
        # stop 2.0 (+16) beats 1.5 (-10). Both set directly.
        def campaign(offset, stop, realized, key):
            self.farm.ex(
                "INSERT INTO spot_campaigns(book,product,strategy,"
                "state,realized,started,params) "
                "VALUES(?,?,?,?,?,?,?)",
                ("paper", "BTC-USD", "TREND_PULLBACK", "CLOSED",
                 realized, NOW - 100, json.dumps(
                     {"cfg": {"entry_atr_offset": offset},
                      "horizon_plan": {"stop_atr": stop}})))

        campaign(0.5, 1.5, -5.0, 1)
        campaign(0.5, 1.5, -5.0, 2)
        campaign(0.75, 2.0, 8.0, 3)
        campaign(0.75, 2.0, 8.0, 4)
        # Settled picks and their own break-even move shares:
        # be = cost_pct / typical_move_pct. Five at be 0.25 made
        # +4.00 each; five at be 0.75 lost 4.00 each. Totals:
        # share 0.25: +20.00; share 0.75 (the prior): 0.00.
        for _ in range(5):
            dyn(self.farm, lane="coins", pnl=4.0,
                numbers={"horizon_plan": {"cost_pct": 1.0,
                                          "typical_move_pct": 4.0}})
            dyn(self.farm, lane="coins", pnl=-4.0,
                numbers={"horizon_plan": {"cost_pct": 3.0,
                                          "typical_move_pct": 4.0}})
        edge.EdgeAnalyst(self.farm, "coins").review(NOW)
        self.assertAlmostEqual(
            edge.value_for(self.farm, "coins", "spot",
                           "entry_atr_offset"), 0.75)
        self.assertAlmostEqual(
            edge.value_for(self.farm, "coins", "spot", "stop_atr"),
            2.0)
        self.assertAlmostEqual(
            edge.value_for(self.farm, "coins", "spot",
                           "setup_move_share"), 0.25)
        rows = self.adjustments("setup_move_share")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["before_value"], 0.75)
        self.assertEqual(rows[0]["after_value"], 0.25)

    # -- the pass itself ------------------------------------------------
    def test_review_all_throttled_and_seeds_reviews(self):
        out = edge.review_all(self.farm, NOW)
        self.assertEqual(set(out), {"kalshi", "polymarket", "coins"})
        self.assertEqual(edge.review_all(self.farm, NOW + 60), {})
        rows = self.farm.q("SELECT * FROM edge_reviews")
        self.assertTrue(rows)   # every variant got its review row


if __name__ == "__main__":
    unittest.main()
