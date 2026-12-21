"""Entries hold + evidence-sized paper. No network.

The live shape: an ACTIVE ETH grid with one lot in and one unfilled
level below price, while new picks were already off. Held, that
level buys nothing; unproven, it buys at reduced size; a routine
target under Ask me
first still sells automatically; grading still runs.
"""
import json, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.control import (proof_verdict, record_proof,
                                register_variant)
from agent_farm.core import Farm
from agent_farm.spot import advance, make_campaign
from proof_fixture import qualify, qualify_test_strategies

NOW = 1_800_000_000.0
LIMITS = {"allowance": "1000", "per_trade": "200", "exposure": "400",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "150", "vault_pct": "25"}
CFG = {"paper_money": 1000.0, "campaign_money": 100.0, "goal_pct": 90.0,
       "drawdown_pct": 90.0, "days": 30.0, "vault_pct": 25.0,
       "fee_pct": 0.6, "slippage_pct": 0.1, "margin_pct": 0.2,
       "max_spacing_pct": 6.0, "arb_money": 500.0,
       "loss_policy": "CUT_LOSSES"}
SCAN = {"price": 1400.0, "atr_pct": 1.2, "state": "RANGE",
        "detail": {"atr": 17.0, "ema20": 1380.0, "ema50": 1350.0,
                   "swing_high": 1450.0}}


def cand(**kw):
    c = {"lane": "kalshi", "symbol": "W1", "rule": "Dynamic swarm",
         "side": "yes", "group_key": "g1", "price": 0.40,
         "model_prob": 0.65, "calibrated_prob": 0.62, "edge": 0.23,
         "min_edge": 0.05, "calibrated_edge": 0.20,
         "uncertainty": 0.02, "evidence_n": 200, "liquidity": 10000,
         "spread": 0.01, "age_seconds": 5, "feeds": 3,
         "market_state": "15m window", "asset": "BTC",
         "timeframe": "15m", "timeframe_seconds": 900,
         "seconds_left": 600}
    c.update(kw); return c


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.p = self.farm.trading.picks
        self.p.save_settings(LIMITS); self.p.set_enabled(True)

    def eth_grid(self):
        c = make_campaign("ETH-USD", "CYCLE_GRID", dict(CFG), SCAN, NOW)
        c["lots"] = c["lots"][:2]
        c["lots"][0].update(level=1400.0, qty=0.01, cost=14.0)
        c["lots"][1].update(level=1355.0, money=25.0, qty=0.0, cost=0.0)
        c["cash"] = 86.0
        self.farm.spot._store(c)
        return c

    def tick(self, price):
        self.farm.spot.ticker = lambda coin: {"bid": price,
                                              "ask": price}


class Hold(Case):
    def test_active_grid_crossing_its_level_buys_nothing_held(self):
        qualify_test_strategies(self.farm)   # even proven: hold wins
        c = self.eth_grid(); self.tick(1300.0)
        self.farm.set_setting("entries_hold", "1")
        self.farm.spot.update_paper(NOW + 60)
        after = self.farm.spot.campaigns()[0]
        self.assertEqual(after["cash"], 86.0)
        self.assertEqual(after["lots"][1]["qty"], 0.0)
        self.assertEqual(self.farm.q("SELECT * FROM spot_fills"), [])
        self.assertEqual(after["last_price"], 1300.0)  # still watched

    def test_unproven_grid_buys_with_hold_off(self):
        # Proven-negative grid: real fill kept, dip lot cancelled.
        self.eth_grid(); self.tick(1300.0)
        self.farm.spot.update_paper(NOW + 60)
        c=self.farm.spot.campaigns()[0]
        self.assertEqual((c["strategy"],len(c["lots"]),c["cash"]),("SINGLE_POSITION",1,0.0))
        self.assertEqual(self.farm.q("SELECT * FROM spot_fills WHERE side='buy'"), [])

    def test_routine_target_ask_first_sells_no_approval(self):
        self.eth_grid(); self.tick(1600.0)
        self.farm.set_setting("entries_hold", "1")
        self.farm.spot.update_paper(NOW + 60)
        self.farm.spot.update_paper(NOW + 120)
        after = self.farm.spot.campaigns()[0]
        self.assertEqual(after["lots"][0]["qty"], 0)
        fills = self.farm.q("SELECT * FROM spot_fills")
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["side"], "sell")
        self.assertIn("grid target", fills[0]["reason"])
        self.assertEqual(self.farm.q(
            "SELECT * FROM approvals WHERE kind='trade_exit'"), [])

    def test_partial_profit_ask_first_sells(self):
        c = make_campaign("ETH-USD", "TREND_PULLBACK", dict(CFG),
                          dict(SCAN, state="UPTREND"), NOW)
        c["lots"][0].update(qty=0.01, cost=14.0)
        c["params"].update(entered=True, peak=1400.0)
        blocked = []
        fills = advance(c, NOW + 60, 1700.0, 1700.0, 1700.0,
                        allow_buys=False, allow_kill=False,
                        blocked=blocked)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["side"], "sell")
        self.assertEqual(blocked, [])

    def test_no_new_pick_campaign_resize_or_legacy_while_held(self):
        qualify_test_strategies(self.farm)
        c = self.eth_grid()
        self.farm.set_setting("entries_hold", "1")
        self.assertEqual(self.p.evaluate([cand()], NOW), [])
        self.assertEqual(self.p.picks(), [])
        self.assertEqual(self.p.coin_candidates([], now=NOW, start=True),
                         [])
        self.assertFalse(self.farm.spot.start_campaign(
            "BTC-USD", now=NOW)["ok"])
        self.assertFalse(self.p._resize_campaign(c, 50.0, NOW, "x"))
        self.assertFalse(self.farm.trading.enter_paper(
            "yes", now=NOW)["ok"])
        self.assertEqual(self.farm.spot.campaigns()[0]["cash"], 86.0)

    def test_pending_kalshi_fills_nothing_held_then_real_recheck(self):
        pid = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "group_key,state,price,dollars,contracts,numbers) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (NOW, "kalshi", "W1", "Dynamic swarm", "yes", "g",
             "pending", 0.40, 20.0, 50.0,
             json.dumps({"asset": "BTC", "timeframe": "15m",
                         "book_ts": NOW})))
        book = {"id": 9, "ticker": "W1", "receipt_ts": NOW + 60,
                "yes": [[0.39, 500]], "no": [[0.60, 500]]}
        self.farm.set_setting("entries_hold", "1")
        self.assertEqual(self.p._execute_kalshi(book, NOW + 60,
                                                ticker="W1"), [])
        self.assertEqual(self.p.picks()[0]["state"], "pending")
        self.farm.set_setting("entries_hold", "0")   # still unproven
        self.p._execute_kalshi(book, NOW + 60, ticker="W1")
        row = self.p.picks()[0]
        self.assertEqual((row["id"], row["state"]), (pid, "no_fill"))
        # Unproven no longer cancels it; the real fill recheck
        # (no fresh spot here) does.
        self.assertIn("fill recheck", row["reason"])
        self.assertNotIn("Shadow only", row["reason"])

    def test_grading_still_runs_while_held(self):
        self.farm.trading.upsert_window({
            "ticker": "W1", "open_ts": NOW - 900, "close_ts": NOW,
            "target": 100000, "source": "recorded", "result": "yes",
            "status": "settled"})
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "group_key,state,price,numbers) VALUES(?,?,?,?,?,?,?,?,?)",
            (NOW - 600, "kalshi", "W1", "Dynamic swarm", "yes", "g",
             "refused", 0.40, "{}"))
        self.farm.set_setting("entries_hold", "1")
        self.assertEqual(self.p.grade_skipped(NOW + 60), 1)
        self.assertIsNotNone(self.p.picks()[0]["shadow_pnl"])


class Proof(Case):
    def test_kalshi_15m_unproven_gets_meaningful_paper(self):
        # Name kept for history; the behavior it named is gone.
        # Rule 2 (the subject WAS the old sizing culture): this
        # test used to assert that an unproven family still got
        # "meaningful paper" -- $6.25 at the governor's 0.10
        # floor fraction times the proof book's fixed 0.75
        # factor. v2.4.8 abolished that world (governor
        # principle: no fixed factor may size a pick): the
        # sizing worker sizes only from the family's own
        # measured record, so an unproven Dynamic swarm family
        # -- no graded record, no per-$ proof record -- stands
        # down at $0 with the sizing reason recorded on the
        # pick, and only a proven record earns a real size
        # (seeded below, the same fixture the qualified-variant
        # test beside this one uses).
        rows = self.p.evaluate([cand()], NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["evidence_class"], "unproven")
        self.assertEqual(rows[0]["dollars"], 0.0)
        pick = self.p.picks()[0]
        self.assertEqual(pick["state"], "refused")
        self.assertIn("stands down: no graded record and no "
                      "proof record", pick["reason"])
        # A proven record for the same family -> real size.
        record_proof(self.farm, "Dynamic swarm", 200, 0.05, 0.02,
                     5.0, data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees", now=NOW)
        from agent_farm.money import PLATFORMS
        self.farm.ex("CREATE TABLE IF NOT EXISTS "
                     "platform_accounts(platform TEXT PRIMARY "
                     "KEY, start REAL NOT NULL, ts REAL NOT NULL)")
        for plat in PLATFORMS:
            self.farm.ex(
                "INSERT INTO platform_accounts(platform,start,"
                "ts) VALUES(?,?,?) ON CONFLICT(platform) DO "
                "UPDATE SET start=excluded.start",
                (plat, 1000.0 if plat == "kalshi" else 0.0, NOW))
        rows = self.p.evaluate([cand()], NOW)
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0]["dollars"], 5.0)
        self.assertEqual(self.p.picks()[0]["state"], "pending")

    def test_qualified_variant_may_enter_and_decay_benches_it(self):
        qualify(self.farm, "kalshi-btc-normal-curve-15m-v1", "kalshi")
        # v2.4.8: entry dollars come from the sizing worker,
        # from the pick family's own measured record
        # (sizing.py) against the Kalshi platform's own cash;
        # seed both (per-$ proof record for the Dynamic swarm
        # family; the platform pin, as test_paper_money does),
        # throwaway database only.
        record_proof(self.farm, "Dynamic swarm", 200, 0.05, 0.02,
                     5.0, data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees", now=NOW)
        from agent_farm.money import PLATFORMS
        self.farm.ex("CREATE TABLE IF NOT EXISTS "
                     "platform_accounts(platform TEXT PRIMARY "
                     "KEY, start REAL NOT NULL, ts REAL NOT NULL)")
        for plat in PLATFORMS:
            self.farm.ex(
                "INSERT INTO platform_accounts(platform,start,"
                "ts) VALUES(?,?,?) ON CONFLICT(platform) DO "
                "UPDATE SET start=excluded.start",
                (plat, 1000.0 if plat == "kalshi" else 0.0, NOW))
        self.assertGreater(self.p.evaluate([cand()], NOW)[0]["dollars"], 0)
        record_proof(self.farm, "kalshi-btc-normal-curve-15m-v1", 200,
                     -0.01, -0.02, 0.0, beats_cash=False,
                     beats_market_baseline=False,
                     data_snapshot_id="later",
                     fee_schedule_version="test-fee-v1", now=NOW)
        ok, why, _n = proof_verdict(
            self.farm, "kalshi-btc-normal-curve-15m-v1", "kalshi")
        self.assertFalse(ok); self.assertIn("does not qualify", why)

    def test_four_oos_trades_and_no_bar_never_qualify(self):
        register_variant(self.farm, "v1", "coins", "h",
                         parameters={"k": 1}, universe="ETH-USD",
                         timeframe="1h", latency_model="minute",
                         fee_schedule_version="f1",
                         data_snapshot_id="s1")
        record_proof(self.farm, "v1", 4, 1.0, 0.5, 50.0,
                     beats_cash=True, beats_market_baseline=True,
                     data_snapshot_id="s1", fee_schedule_version="f1")
        self.assertFalse(proof_verdict(self.farm, "v1", "coins")[0])
        self.farm.set_setting("proof_min_oos_trades_coins", "50")
        self.farm.set_setting("proof_min_dollars_per_day_coins", "1")
        ok, why, _n = proof_verdict(self.farm, "v1", "coins")
        self.assertFalse(ok); self.assertIn("4 out-of-sample", why)
        # A bar of 4 itself is not a bar, and coin proof never
        # unlocks a Kalshi entry.
        self.farm.set_setting("proof_min_oos_trades_coins", "4")
        self.assertFalse(proof_verdict(self.farm, "v1", "coins")[0])
        self.assertFalse(proof_verdict(self.farm, "v1", "kalshi")[0])

    def test_legacy_edge_engine_retired_even_if_auto_on(self):
        qualify_test_strategies(self.farm)
        self.farm.set_setting("trading_auto", "1")
        out = self.farm.trading.run_edge_rule(now=NOW)
        self.assertFalse(out["ok"]); self.assertIn("retired", out["reason"])


if __name__ == "__main__":
    unittest.main()
