"""Hold times that match the signal, 2026-12-16. Paper only.

Joshua: trades open so long, or ending so late, are not his
design -- and do not be so extreme it breaks it, just make it
work to make money after real fees. So a 15-minute coin signal
gets hours, not 1.17 days; an hourly one gets 16 hours, not
two days; a setup that cannot clear both fees, spread,
slippage and margin inside its own horizon stays cash with
the exact reason; a directional binary is only entered in
its final day (Polymarket 12-24 hours, its daily-bar model
floor kept); and everything already open keeps the plan it
was opened under. No network: every book, scan and market
below is a saved shape handed straight to the code.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm import polymarket as pm
from agent_farm.core import Farm
from agent_farm.picks import (BINARY_ENTRY_MAX_SECONDS,
                              binary_entry_error, coin_horizon_plan)

NOW = 1_800_000_000.0
SPOT = {"paper_money": "1000", "campaign_money": "250", "goal_pct": "3",
        "drawdown_pct": "6", "days": "7", "vault_pct": "25",
        "fee_pct": "0.6", "slippage_pct": "0.1", "margin_pct": "0.2",
        "max_spacing_pct": "6", "arb_money": "500"}
DYN = {"allowance": "1000", "per_trade": "200", "exposure": "400",
       "trade_loss_pct": "35", "profit_pct": "40",
       "correlation": "150", "vault_pct": "25"}


class TestHorizonTable(unittest.TestCase):
    def test_fast_signals_get_hours_longer_signals_may_hold(self):
        costs = 0.016          # about the real Coinbase stack
        hours = {}
        for tf in (300, 900, 3600, 4 * 3600, 86400, 604800):
            plan = coin_horizon_plan(tf, 1.2, costs)
            hours[tf] = plan["horizon_seconds"] / 3600.0
        self.assertEqual(hours, {300: 16 * 5 / 60.0, 900: 4.0,
                                 3600: 16.0, 4 * 3600: 48.0,
                                 86400: 240.0, 604800: 672.0})
        self.assertLess(hours[900], 24.0)    # never day-long
        self.assertLess(hours[3600], 24.0)
        self.assertEqual(BINARY_ENTRY_MAX_SECONDS, 24 * 3600)
        # 2026-12-17: no invented entry window. An open binary is
        # judged on fresh data, fees, its learned bar and Risk.
        self.assertIsNone(binary_entry_error(24 * 3600))
        self.assertIsNone(binary_entry_error(24 * 3600 + 1))
        self.assertIsNone(binary_entry_error(11))

    def test_goal_and_stop_come_from_the_measured_move(self):
        # The live shapes: LTC 15m at 1.63% hourly ATR used to
        # carry a 6.11% goal, 4.89% stop and 1.17 days; ETH 1h
        # at 1.393% a 5.22% goal over 2.0 days.
        ltc = coin_horizon_plan(900, 1.63, 0.016)
        self.assertEqual(ltc["horizon_seconds"], 4 * 3600)
        self.assertAlmostEqual(ltc["goal_pct"], 0.845, places=3)
        self.assertAlmostEqual(ltc["drawdown_pct"], 2.8225, places=4)
        # The goal is the setup move net of every cost, and the
        # stop carries the costs a fresh mark already shows.
        self.assertAlmostEqual(
            ltc["goal_pct"] + ltc["cost_pct"], ltc["setup_move_pct"])
        self.assertGreater(ltc["drawdown_pct"], ltc["cost_pct"])
        eth = coin_horizon_plan(3600, 1.393, 0.016)
        self.assertEqual(eth["horizon_seconds"], 16 * 3600)
        self.assertLess(eth["goal_pct"], 5.22)
        # A calm coin cannot pay Coinbase fees in 16 hours, and
        # the plan says so instead of clamping a goal up.
        self.assertLess(coin_horizon_plan(3600, 0.3, 0.016)["goal_pct"],
                        0.0)
        # A typed shorter clock remeasures the move over it.
        short = coin_horizon_plan(3600, 1.2, 0.016,
                                  max_seconds=4 * 3600)
        self.assertEqual(short["horizon_seconds"], 4 * 3600)
        self.assertLess(short["setup_move_pct"],
                        coin_horizon_plan(3600, 1.2,
                                          0.016)["setup_move_pct"])


def scan(product="LTC-USD", atr=1.63, granularity=900, price=100.0):
    return {"ts": NOW, "product": product, "state": "UPTREND",
            "passed": 1, "price": price, "bid": price,
            "ask": price * 1.00025, "spread_pct": 0.05,
            "volume_usd": 90_000_000, "atr_pct": atr,
            "spacing_pct": 2.444, "grid_ok": 1, "score": 0.8,
            "timeframe_seconds": granularity,
            "strategy_evidence": {
                "qualified": True, "benched": None,
                "strategy": "pullback", "granularity": granularity,
                "expected_dollars_per_day": 5.0,
                "out_of_sample": {"trades": 12,
                                  "avg_days_held": 0.2925}},
            "reasons": "passes",
            "detail": {"atr": price * atr / 100, "ema20": price,
                       "ema50": price * 0.97,
                       "swing_high": price * 1.03, "candles": 290,
                       "cusum_alarm": False,
                       "probs": {"down": 0.15, "range": 0.27,
                                 "up": 0.58},
                       "ou": {"phi": 0.95, "half_life_hours": 12.0,
                              "z": -0.3}}}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.db.close)
        qualify_test_strategies(self.farm)
        self.s, self.p = self.farm.spot, self.farm.trading.picks
        self.s.save_settings(SPOT)
        self.s.pick_loss_policy("CUT_LOSSES")
        self.p.save_settings(DYN)
        self.p.set_enabled(True)
        self.farm.set_setting("dyn_dynamic_bounds", "1")

    def save(self, row):
        self.farm.ex(
            "INSERT INTO spot_scans(ts,product,state,passed,price,"
            "bid,ask,spread_pct,volume_usd,atr_pct,spacing_pct,"
            "grid_ok,score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?,?)",
            (row["ts"], row["product"], row["state"], row["passed"],
             row["price"], row["bid"], row["ask"], row["spread_pct"],
             row["volume_usd"], row["atr_pct"], row["spacing_pct"],
             row["grid_ok"], row["score"], row["reasons"],
             json.dumps(row["detail"])))
        return row


class TestCoins(Case):
    def test_clearing_15m_buys_now_inside_four_hours(self):
        sized = self.p.coin_candidates([self.save(scan())], now=NOW,
                                       start=True)
        self.assertTrue(sized and sized[0]["dollars"] > 0, sized)
        c = self.s.campaigns()[0]
        self.assertEqual(c["strategy"], "TREND_PULLBACK")
        self.assertEqual(len(c["lots"]), 1)      # no dip lots
        self.assertGreater(c["lots"][0]["qty"], 0)
        self.assertAlmostEqual(c["ends"] - NOW, 4 * 3600, delta=1.0)
        cfg = c["params"]["cfg"]
        self.assertLess(cfg["goal_pct"], 6.11)   # the old wish
        self.assertGreater(cfg["goal_pct"], 0.0)
        self.assertLess(cfg["drawdown_pct"], 4.89)
        plan = json.loads(self.p.picks()[0]["plan"])
        self.assertEqual(plan["horizon_plan"]["horizon_seconds"],
                         4 * 3600)

    def test_clearing_1h_is_sixteen_hours_not_two_days(self):
        row = scan("ETH-USD", atr=1.393, granularity=3600)
        sized = self.p.coin_candidates([self.save(row)], now=NOW,
                                       start=True)
        self.assertTrue(sized and sized[0]["dollars"] > 0, sized)
        c = self.s.campaigns()[0]
        self.assertAlmostEqual(c["ends"] - NOW, 16 * 3600, delta=1.0)
        self.assertLess(c["params"]["cfg"]["goal_pct"], 5.22)

    def test_costs_not_cleared_stays_cash_with_the_exact_reason(self):
        row = scan("BTC-USD", atr=0.3, granularity=3600)
        self.p.coin_candidates([self.save(row)], now=NOW, start=True)
        self.assertEqual(self.s.campaigns(), [])
        pick = self.p.picks()[0]
        self.assertEqual(pick["state"], "refused")
        self.assertIn("16.0-hour limit", pick["reason"])
        self.assertIn("both fees, spread, slippage and margin",
                      pick["reason"])
        self.assertIn("does not clear costs inside its own horizon",
                      pick["reason"])

    def test_already_open_long_campaign_is_never_rewritten(self):
        self.p.coin_candidates([self.save(scan())], now=NOW,
                               start=True)
        c = self.s.campaigns()[0]
        # The live open shape, opened under the old rules.
        c["ends"] = NOW + 1.17 * 86400
        c["params"]["cfg"].update(days=1.17, goal_pct=6.11,
                                  drawdown_pct=4.89)
        self.s._store(c)
        before = self.s.campaigns()[0]
        other = scan("BTC-USD", atr=0.3, granularity=3600)
        self.p.coin_candidates([self.save(other)], now=NOW + 60,
                               start=True)
        after = next(x for x in self.s.campaigns()
                     if x["id"] == c["id"])
        self.assertEqual(after["ends"], before["ends"])
        self.assertEqual(after["params"]["cfg"]["goal_pct"], 6.11)
        self.assertEqual(after["params"]["cfg"]["drawdown_pct"], 4.89)
        self.assertEqual(after["lots"], before["lots"])
        self.assertEqual(after["state"], "ACTIVE")


class TestKalshi(Case):
    def candidate(self, ticker, close, duration):
        snap = {"ts": NOW, "yes_ask": 0.50, "no_ask": 0.52,
                "coinbase": 100000, "kraken": 100000,
                "bitstamp": 100000, "standin": 100000}
        window = {"ticker": ticker, "open_ts": close - duration,
                  "close_ts": close, "target": 100000,
                  "source": "recorded"}
        book = {"id": 1, "ticker": ticker, "receipt_ts": NOW,
                "yes": [[0.48, 500]], "no": [[0.50, 500]]}
        return self.p.kalshi_candidate(snap, window, book, NOW,
                                       model={"prob": 0.70})

    def test_days_long_waits_final_day_still_trades(self):
        # Name kept for history; 2026-12-17 removed the invented
        # final-day gate, so a good open days-long market is judged
        # now under every real gate instead of refused for its clock.
        # v2.4.8: sizing comes from the sizing worker, which sizes
        # from the family's own measured record -- a family with no
        # record stands down by design, so this timing test seeds
        # the record it judges under (a started Kalshi platform
        # account and 30 settled Dynamic swarm picks at +$0.40 a
        # dollar after fees, no spread, so the record's lower bound
        # is +$0.40) instead of relying on the old record-free
        # Kelly stack this test used to pass through.
        from agent_farm import money as _money
        _money._ensure_platform_accounts(self.farm.db)
        self.farm.ex(
            "INSERT INTO platform_accounts(platform,start,ts) "
            "VALUES('kalshi',1000.0,?)", (NOW,))
        for i in range(30):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,"
                "rule,side,state,price,filled,avg_price,fee,"
                "dollars,pnl,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,"
                "?,?,?,?)",
                (NOW - 90000 + i, "kalshi", "SEED", "Dynamic swarm",
                 "yes", "settled", 0.5, 2.0, 0.5, 0.0, 1.0, 0.40,
                 NOW - 80000 + i))
        far = self.candidate("FAR", NOW + 2 * 86400, 7 * 86400)
        self.assertIsNone(far["timing_error"])
        rows = self.p.evaluate([far], NOW)
        self.assertTrue(rows and rows[0]["dollars"] > 0, rows)
        near = self.candidate("NEAR", NOW + 12 * 3600, 86400)
        self.assertIsNone(near["timing_error"])
        rows = self.p.evaluate([near], NOW)
        self.assertTrue(rows and rows[0]["dollars"] > 0, rows)


class TestPolymarket(Case):
    def setUp(self):
        super().setUp()

        def no_network(url):
            raise AssertionError("network in a design test: " + url)
        self.lane = pm.PolymarketLane(self.farm, getter=no_network,
                                      clock=lambda: NOW)
        self.cache = {"BTC": ({"spot": 44000.0, "spot_ts": NOW - 60,
                               "vol_daily": 0.035, "vol_bars": 60},
                              "")}

    def row(self, end, market_id="9"):
        return {"market_id": market_id, "clean": True,
                "skip_reasons": [], "outcomes": ["Yes", "No"],
                "question": "Bitcoin above 44,000 on December 17?",
                "end_ts": end, "spread": 0.02, "liquidity": 100000.0,
                "best_bid": 0.38, "best_ask": 0.40,
                "fee_rate": 0.01, "fee_exponent": 1,
                "token_ids": ["111", "222"], "min_order_size": 5}

    def test_1_8_days_refused_honestly_18_hours_allowed(self):
        # 2026-12-17: no invented 12-24 hour window. Fresh spot and
        # book, fees, robustness and Risk judge an open market.
        far = self.lane._evaluate(self.row(NOW + 1.8 * 86400), NOW,
                                  dict(self.cache), set())
        self.assertEqual(far["verdict"], "candidate", far["reason"])
        self.assertIsNotNone(far["edge"])
        self.assertGreater(far["edge"], pm.EDGE_BAR)
        near = self.lane._evaluate(self.row(NOW + 18 * 3600), NOW,
                                   dict(self.cache), set())
        self.assertEqual(near["verdict"], "candidate", near["reason"])
        self.assertGreaterEqual(near["edge"], pm.EDGE_BAR)
        self.assertGreater(near["robust_edge"], 0.0)
        soon = self.lane._evaluate(self.row(NOW + 6 * 3600), NOW,
                                   dict(self.cache), set())
        self.assertEqual(soon["verdict"], "candidate", soon["reason"])
        closed = self.lane._evaluate(self.row(NOW - 60), NOW,
                                     dict(self.cache), set())
        self.assertEqual(closed["verdict"], "refused")

    def test_open_binary_untouched_and_settlement_intact(self):
        sid = self.farm.ex(
            "INSERT INTO polymarket_signals(ts,market_id,state,side,"
            "outcome,token_id,question,asset,kind,strike,end_ts,spot,"
            "spot_ts,vol_daily,model_prob,decision_price,edge,"
            "fee_rate,fee_exponent,numbers,reason) VALUES("
            "?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (NOW - 3600, "old", "open", "yes", "Yes", "111",
             "Bitcoin above 44,000 on December 18?", "BTC", "above",
             44000.0, NOW + 1.8 * 86400, 44000.0, NOW - 3600, 0.035,
             0.55, 0.40, 0.14, 0.01, 1, "{}", "opened under v1"))
        pid = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "group_key,state,price,dollars,contracts,filled,"
            "remaining,avg_price,fee,external_id,plan,monitor_state,"
            "numbers) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (NOW - 3600, "polymarket", "old", "v1", "yes",
             "polymarket-btc", "open", 0.40, 4.1, 10, 10, 10, 0.40,
             0.1, sid, json.dumps({"early_sell_bid": 0.97,
                                   "planned_sells_automatic": True}),
             "HOLD", "{}"))
        self.lane._evaluate(self.row(NOW + 1.8 * 86400, "other"), NOW,
                            dict(self.cache), set())
        self.assertEqual(self.lane._settle_local(NOW), [])
        pick = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                             (pid,))
        self.assertEqual((pick["state"], pick["dollars"],
                          pick["remaining"], pick["avg_price"]),
                         ("open", 4.1, 10, 0.40))
        # Its planned settlement still runs by itself.
        self.farm.ex("INSERT INTO polymarket_markets(market_id,closed)"
                     " VALUES(?,1)", ("old",))
        self.farm.ex("INSERT INTO polymarket_snapshots(ts,market_id,"
                     "price_0,price_1) VALUES(?,?,1.0,0.0)",
                     (NOW + 60, "old"))
        done = self.lane._settle_local(NOW + 60)
        self.assertEqual([d["pick_id"] for d in done], [pid])
        pick = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                             (pid,))
        self.assertEqual(pick["state"], "settled")
        self.assertAlmostEqual(pick["pnl"], 10 - 4.0 - 0.1)


if __name__ == "__main__":
    unittest.main()
