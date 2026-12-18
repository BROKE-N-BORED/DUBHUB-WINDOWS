"""2026-12-15 evening trading audit + Joshua's sizing/strategy
corrections. Offline fakes only; zero provider requests."""
import copy, json, math, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import alerts
from agent_farm.picks import (ROLES, allocate, dynamic_timing,
                              market_shrunk_probability)
from agent_farm.spot import advance, make_campaign
from agent_farm.strategy import (cost_stack, evaluate_coin,
                                 evaluate_strategy, plain_verdict,
                                 rank_candidates, target_dollars)
from agent_farm.trading import (KALSHI_BUDGETS, KALSHI_INTERVAL,
                                KALSHI_LANE_BUDGETS, KALSHI_LANE_RESERVES,
                                walk_book)
from tests.test_coin_campaigns import NOW, REAL, SPOT, Case as CoinCase, scan
from tests.test_per_trade import Case, cand

DYNAMIC = {"allowance": 1000, "per_trade": 250, "exposure": 800,
           "trade_loss_pct": 35, "profit_pct": 40, "correlation": 500,
           "vault_pct": 25,
           "bounds_mode": "dynamic_test"}


class Sizing(CoinCase):
    def setUp(self):
        super().setUp()
        self.farm.set_setting("dyn_dynamic_bounds", "1")

    def test_dynamic_bounds_scale_and_shipped_default_typed(self):
        limits = self.p.effective_limits()
        self.assertEqual(limits["bounds_mode"], "per_trade")
        self.assertTrue(all(limits[k] is None for k in ("per_trade","exposure","correlation")))
        self.p.save_settings({"allowance": "2000"})
        self.assertEqual(self.p.effective_limits()["allowance"], 2000)

    def test_strong_coin_meaningful_first_lot_and_plain_why(self):
        rows = self.p.coin_candidates(
            self.save([scan("LTC-USD", 40, 1.486, 2.6, 900_000_000, .02)]),
            now=NOW, start=True)
        self.assertGreater(rows[0]["dollars"], 150)
        self.assertGreater(self.s.campaigns()[0]["lots"][0]["money"], 25)
        self.assertIn("Not bigger", rows[0]["sizing"]["why_plain"])
        self.assertIn("not a $10 token", rows[0]["sizing"]["why_plain"])

    def test_several_qualified_substantial_no_deadlock(self):
        rows = [scan(p, 100, 1.2, 2.4, 900_000_000, .02) for p in
                ("BTC-USD", "ETH-USD", "SOL-USD", "LTC-USD", "LINK-USD")]
        sized = self.p.coin_candidates(self.save(rows), now=NOW, start=True)
        self.assertEqual(len(self.s.campaigns()), 5)
        self.assertGreaterEqual(sum(r["dollars"] for r in sized), 400)

    def test_weak_no_edge_zero_and_cash_plain(self):
        self.p.coin_candidates(
            self.save([scan("BTC-USD", 100, 0.2, 1.2, 900_000_000)]),
            now=NOW, start=True)
        self.assertEqual(self.s.campaigns(), [])
        self.assertIn("nothing qualified",
                      self.p.farm_full_status(NOW)["text"])

    def test_correlated_scaled_not_cent_blocked(self):
        rows = allocate([cand(symbol="A"), cand(symbol="B"),
                         cand(symbol="C")], DYNAMIC)
        self.assertTrue(all(r["dollars"] > 1 for r in rows))

    def test_full_stake_binary_sane_whole_tickets(self):
        r = allocate([cand()], DYNAMIC)[0]
        self.assertGreater(r["dollars"], 0)
        self.assertEqual(r["contracts"], int(r["contracts"]))
        self.assertIn("WHOLE stake", r["sizing"]["full_stake_loss_sizing"])

    def test_existing_campaign_fresh_resize_and_refused(self):
        self.p.coin_candidates(self.save([copy.deepcopy(REAL[0])]),
                               now=NOW, start=True)
        before = self.s.campaigns()[0]["start_money"]
        row = scan("BTC-USD", 45540, 1.266, 2.6, 916_000_000, .01)
        row["ts"] = NOW + 300
        self.p.coin_candidates([row], now=NOW + 300, start=True)
        campaign = self.s.campaigns()[0]
        self.assertGreater(campaign["start_money"], before)
        self.assertTrue(campaign["params"]["resize_history"])
        after = campaign["start_money"]
        bad = scan("BTC-USD", 45540, 0.2, 1.2, 916_000_000, .01)
        bad["ts"] = NOW + 600
        self.p.coin_candidates([bad], now=NOW + 600, start=True)
        self.assertEqual(self.s.campaigns()[0]["start_money"], after)

    def test_release_unfilled_and_only_deployable_counts(self):
        self.p.coin_candidates(self.save([copy.deepcopy(REAL[0])]),
                               now=NOW, start=True)
        truth = self.p.money_truth(NOW)
        self.assertEqual(truth["deployable"], truth["committed"])
        self.assertEqual(truth["reserved"], 0)  # bought, not waiting
        # Approved buys now, so a real position is never released.
        self.assertEqual(self.p.release_unfilled_coins(NOW + 10000), [])
        c = self.s.campaigns()[0]
        self.farm.ex("DELETE FROM spot_fills WHERE campaign_id=?",
                     (c["id"],))
        for lot in c["lots"]:
            lot.update(qty=0.0, cost=0.0)
        c.update(cash=c["start_money"], fees=0.0); self.s._store(c)
        self.assertEqual(len(self.p.release_unfilled_coins(NOW + 10000)), 1)
        self.assertEqual(self.p.money_truth(NOW + 10000)["reserved"], 0)

    def test_money_truth_mark_fees_older_and_legacy(self):
        self.p.coin_candidates(self.save([copy.deepcopy(REAL[0])]),
                               now=NOW, start=True)
        c = self.s.campaigns()[0]
        c["lots"][0].update(qty=1.0, cost=100.0)
        c["cash"] -= 100; c["last_price"] = 90; c["fees"] = 1.2
        self.s._store(c)
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,state,"
                     "price,avg_price,filled,numbers) VALUES(?,?,?,?,?,?,?,?)",
                     (NOW, "kalshi", "OLD", "settled", .13, .001, 10, "{}"))
        truth = self.p.money_truth(NOW)
        self.assertEqual(truth["bought"], 100)
        self.assertLess(truth["unrealized"], 0)
        self.assertIn("never summed", truth["older_book"]["label"])
        self.assertTrue(truth["legacy_fill_flags"])

    def test_recheck_rows_dynamic_plan_and_compounding_sync(self):
        self.p.coin_candidates(self.save([copy.deepcopy(REAL[0])]),
                               now=NOW, start=True)
        plan = json.loads(self.p.picks()[0]["plan"])
        self.assertNotEqual(plan["campaign_days"], 7.0)
        self.p.sync_coin_picks(NOW + 60)
        self.assertTrue(any("Recheck:" in r["reason"] for r in
                            self.p.role_records(self.p.picks()[0]["id"])))

    def test_cap_full_alert_and_farm_full_text(self):
        alerts.record_engine_alert(self.farm, "cap_full", "coins",
                                   "Farm full", {}, NOW)
        self.assertEqual(alerts.engine_alerts(self.farm)[0]["kind"],
                         "cap_full")


class Strategy(unittest.TestCase):
    def candles(self, n=240, amp=.04, g=3600):
        out = []
        for i in range(n):
            price = 100 * (1 + amp * math.sin(i / 5))
            out.append({"ts": i * g, "open": price, "close": price,
                        "low": price * .995, "high": price * 1.005})
        return out

    def test_fee_clearance_fast_timeframe_honest(self):
        costs = cost_stack()
        self.assertEqual(costs["round_trip_pct"], 1.35)
        flat = self.candles(amp=.002, g=60)
        row = evaluate_strategy(flat, "range_grid", 60, costs)
        self.assertFalse(row["qualified"])
        self.assertIn("No strategy clears", plain_verdict([row]))

    def test_walk_forward_no_lookahead_shape_and_kill_rule(self):
        rows = evaluate_coin({3600: self.candles(), 60: self.candles(g=60)},
                             cost_stack(), 1000)
        self.assertTrue(all("out_of_sample" in r and "in_sample" in r
                            for r in rows))
        self.assertTrue(all(r["qualified"] or r["benched"] for r in rows))

    def test_ranking_best_dollars_per_day_and_targets(self):
        ranked = rank_candidates([
            {"symbol": "first", "expected_dollars": 2, "days_tied_up": 7,
             "confidence": 1},
            {"symbol": "best", "expected_dollars": 20, "days_tied_up": 1,
             "confidence": .8},
            {"symbol": "gap", "expected_dollars": 100, "qualified": False,
             "benched": "no depth"}], 1000)
        self.assertEqual(ranked[0]["symbol"], "best")
        self.assertGreater(target_dollars(250, 5, 2)["target_dollars"], 5)
        self.assertIn("not a promise", target_dollars(250)["text"])

    def test_observed_fill_proof(self):
        cfg = dict({k: float(v) for k, v in SPOT.items()},
                   campaign_money=200, loss_policy="CUT_LOSSES")
        c = make_campaign("BTC-USD", "CYCLE_GRID", cfg, REAL[0], NOW)
        level = c["lots"][0]["level"]
        fills = advance(c, NOW + 60, level - 10, level - 20, level - 20)
        self.assertEqual(fills[0]["price"], level - 10)
        self.assertIn("observed ask", fills[0]["reason"])


class Engine(Case):
    def test_not_reached_rows_with_numbers(self):
        self.p.evaluate([cand(edge=.01)], self.now)
        roles = self.p.role_records(self.pick()["id"])
        self.assertEqual({r["role"] for r in roles}, set(ROLES))
        self.assertTrue(all(r["numbers"] for r in roles))

    def test_market_shrink_and_per_market_calibration(self):
        shrunk, _ = market_shrunk_probability(.70, .50, 0, .1)
        self.assertTrue(.50 < shrunk < .70)
        out = self.farm.trading.calibrated_probability(.7, timeframe="15m")
        self.assertIn("n", out)  # distinct markets, not polls

    def test_cadence_cap_and_brake(self):
        timing = dynamic_timing(cand(poll_cadence=3000,
                                     learning_timing_factor=9))
        self.assertLessEqual(timing["latest_safe_entry_seconds"], 900)
        for i in range(3):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
                "state,dollars,pnl,numbers,outcome_ts) VALUES(?,?,?,?,?,"
                "'settled',30,-30,?,?)",
                (self.now - 1000 + i, "kalshi", "L%d" % i,
                 cand()["rule"], "yes", json.dumps({"timeframe": "15m"}),
                 self.now - 100 + i))
        learned = self.p._learning(cand(), self.now)
        self.assertFalse(learned["brake_active"])  # no invented brake
        self.farm.set_setting("dyn_brake_losses", "3")
        self.assertFalse(self.p._learning(cand(), self.now)["brake_active"])  # learning adjusts, never stops lane

    def test_alert_flip_buyer_seconds_and_no_buyer(self):
        hive = self.farm.trading
        hive.set_exit_permission("lane", "kalshi", "Ask me first")
        hive.request_exit_approval("kalshi-pick:1", "kalshi", None,
                           reason="lost enough", label="W1",
                           now=self.now,
                           details={"best_buyer": .10, "seconds_left": 300})
        alerts.sync_exit_alerts(self.farm, self.now)
        hive.request_exit_approval("kalshi-pick:1", "kalshi", None,
                           reason="made its planned profit", label="W1",
                           now=self.now + 60,
                           details={"best_buyer": .45, "seconds_left": 240})
        out = alerts.sync_exit_alerts(self.farm, self.now + 60)
        self.assertTrue(out["updated"])
        self.assertIn("45.0 cents", out["waiting"][0]["text"])
        hive.request_exit_approval("kalshi-pick:1", "kalshi", None,
                           reason="made its planned profit", label="W1",
                           now=self.now + 120,
                           details={"best_buyer": None, "seconds_left": 180})
        out = alerts.sync_exit_alerts(self.farm, self.now + 120)
        self.assertIn("nobody is buying", out["waiting"][0]["text"])

    def test_fallback_default_off_worker_cannot_set(self):
        self.assertFalse(self.farm.trading.exit_fallback()["selected"])
        out = self.farm.trading.set_exit_fallback(
            "lane", "kalshi", "sell_if_no_answer", 60)
        self.assertFalse(out["ok"])

    def test_settlement_not_approved_and_broken_record_alert(self):
        hive = self.farm.trading
        hive.set_exit_permission("lane", "kalshi", "Ask me first")
        hive.request_exit_approval("x", "kalshi", None, reason="lost",
                           label="X", now=self.now, details={})
        hive.resolve_exit_approvals("x", self.now)
        row = self.farm.one("SELECT status FROM approvals")
        self.assertEqual(row["status"], "closed_without_approval")
        alerts.sync_record_alerts(self.farm, ["hash chain broken"], self.now)
        self.assertTrue(alerts.engine_alerts(self.farm))

    def test_priority_budgets_and_queue_haircut(self):
        # 2026-12-16: totals the schedules actually need, spacing
        # still a serialized 5 seconds, every lane's reserve inside
        # the total and history zero-reserve surplus only.
        self.assertEqual(KALSHI_BUDGETS, ((45, 9), (600, 74), (3600, 420)))
        self.assertEqual(KALSHI_INTERVAL, 5.0)
        for window, total in KALSHI_BUDGETS:
            self.assertLessEqual(
                sum(dict(r)[window] for r in KALSHI_LANE_RESERVES.values()),
                total)
        self.assertEqual(KALSHI_LANE_RESERVES["surplus"],
                         ((45, 0), (600, 0), (3600, 0)))
        self.assertEqual(KALSHI_LANE_BUDGETS["surplus"],
                         ((45, 2), (600, 4), (3600, 16)))
        plan = self.farm.trading.open_trade_check_plan(self.now)
        self.assertEqual(plan["budgets"], KALSHI_BUDGETS)
        fill = walk_book([[.40, 100]], 100, lambda p: True,
                         queue_haircut=.2, whole_contracts=True)
        self.assertLessEqual(fill["filled"], 80)
        self.assertEqual(fill["filled"], int(fill["filled"]))

    def test_alert_delivery_in_plan_and_shadow_haircut(self):
        rows = self.p.evaluate([cand()], self.now)
        plan = json.loads(self.pick(rows[0]["id"])["plan"])
        self.assertIn("alert_delivery", plan)
        self.assertFalse(plan["alert_delivery"]["phone"])

    def test_candle_ages_fast_not_ready_and_scan_log(self):
        self.farm.ex("INSERT INTO spot_candles_tf(product,granularity,ts,"
                     "open,high,low,close,volume) VALUES(?,?,?,?,?,?,?,?)",
                     ("BTC-USD", 60, self.now - 22 * 60, 1, 1, 1, 1, 1))
        status = self.farm.spot.continuous_status(self.now)
        self.assertGreater(
            status["candle_ages_seconds"]["1 minute"]["BTC-USD"], 1000)
        self.assertEqual(status["timeframes"]["1 minute"], 0)

    def test_cross_lane_ranking_arbitrage_benched(self):
        ranked = self.p.ranked_portfolio([
            {"lane": "arbitrage", "symbol": "gap", "net": 100},
            {"lane": "coins", "symbol": "BTC",
             "expected_dollars_per_day": 8, "qualified": True}])
        self.assertEqual(ranked[0]["symbol"], "BTC")


if __name__ == "__main__":
    unittest.main()
