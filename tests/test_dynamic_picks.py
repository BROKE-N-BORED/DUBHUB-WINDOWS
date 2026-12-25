"""Dynamic budget, Kelly sizing role and per-pick hierarchy."""
import sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.picks import ROLES, allocate

LIMITS = {"allowance": 1000, "per_trade": 200, "exposure": 400,
          "trade_loss_pct": 35, "profit_pct": 40,
          "correlation": 150, "vault_pct": 25}

def cand(**kw):
    c = {"lane": "kalshi", "symbol": "W1", "rule": "Rule", "side": "yes",
         "group_key": "g1", "price": 0.40, "model_prob": 0.65,
         "calibrated_prob": 0.62, "edge": 0.23, "min_edge": 0.05,
         "calibrated_edge": 0.20, "uncertainty": 0.02, "evidence_n": 200,
         "calibration_error": 0.01, "liquidity": 10000, "spread": 0.01,
         "age_seconds": 5, "feeds": 3, "market_state": "15m window",
         "asset": "BTC", "timeframe": "15m", "timeframe_seconds": 900,
         "seconds_left": 600, "volatility": 0.001}
    c.update(kw); return c

class Allocator(unittest.TestCase):
    def test_zero_three_six_and_budget(self):
        self.assertEqual(allocate([], LIMITS), [])
        for n in (3, 6, 12):
            rows = allocate([cand(symbol="W%d" % i, group_key="g%d" % i)
                             for i in range(n)], LIMITS)
            self.assertEqual(len(rows), n)
            self.assertLessEqual(sum(r["dollars"] for r in rows), 1000)  # actual cash
            self.assertTrue(all(r["dollars"] >= 0 for r in rows))
    def test_strong_weak_thin_correlated_differ(self):
        strong = allocate([cand()], LIMITS)[0]
        weak = allocate([cand(calibrated_prob=0.47, uncertainty=0.03,
                              evidence_n=10)], LIMITS)[0]
        # A cheap contract with a real edge: its governor-fraction
        # Kelly size exceeds the $10 book, so depth is what binds.
        thin = allocate([cand(liquidity=10, price=0.10)], LIMITS)[0]
        self.assertGreater(strong["dollars"], weak["dollars"])
        self.assertLessEqual(thin["dollars"], 10)  # real depth
        self.assertIn("real book depth", thin["caps"])
        pair = allocate([cand(), cand(symbol="W2"), cand(symbol="W3")], dict(LIMITS, correlation=50))
        self.assertLess(sum(r["dollars"] for r in pair), 3*strong["dollars"])  # shared context shrinks
        self.assertTrue(any("same shared bet" in c for r in pair for c in r["caps"]))
    def test_no_edge_is_zero_and_cash_left(self):
        r = allocate([cand(calibrated_prob=0.40)], LIMITS)[0]
        self.assertEqual(r["dollars"], 0)

class Chain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir); self.p = self.farm.trading.picks
        qualify_test_strategies(self.farm)  # test proof fixture
        self.p.save_settings({k: str(v) for k, v in LIMITS.items()})
        self.p.set_enabled(True); self.now = time.time()
        # v2.4.8: Kalshi picks are sized by the sizing worker
        # from the family's own measured record (sizing.py); a
        # family with no record stands down at $0.  These chain
        # tests exercise the chain downstream of a sized pick,
        # so the fixture seeds the record the worker reads --
        # settled picks under each rule at +$0.50 a dollar
        # after fees, a proven-positive measured record, in
        # this throwaway database only.
        for rule in ("Rule", "Other"):
            for i in range(20):
                self.farm.ex(
                    "INSERT INTO dynamic_picks(created,lane,"
                    "symbol,rule,side,state,dollars,pnl) VALUES"
                    "(?,?,?,?,?,?,?,?)",
                    (self.now - 100000 + i, "kalshi",
                     "SEED-%s" % rule, rule, "yes", "settled",
                     10.0, 5.0))
    def test_full_chain_persisted_and_restart(self):
        rows = self.p.evaluate([cand()], self.now)
        self.assertGreater(rows[0]["dollars"], 0)
        roles = self.p.role_records(rows[0]["id"])
        # Every role but Grader and Memory/Dreaming, in order, the
        # five new checks included and the old names unchanged.
        self.assertEqual([r["role"] for r in roles], list(ROLES))
        for name in ("Data Check", "Timing/Opportunity", "Timeframe",
                     "Portfolio", "Exit Manager"):
            self.assertIn(name, ROLES)
        sizing = next(r for r in roles if r["role"] == "Sizing/Allocator")
        self.assertIn("sizing worker", sizing["reason"])
        again = Farm(self.dir)
        # The chain's own pick, beside the seeded family record.
        self.assertEqual(len([r for r in again.trading.picks.picks()
                              if r["symbol"] == "W1"]), 1)
    def test_each_gate_vetoes(self):
        cases = [
            dict(age_seconds=999), dict(scanner_ok=False),
            dict(market_state="UNCLEAR"), dict(model_prob=None, edge=None),
            dict(edge=0.01), dict(liquidity=0),
            dict(calibrated_edge=-0.01), dict(risk_error="Risk says no."),
            dict(data_check_error="Paused: the prices do not agree."),
            dict(timeframe_error="Unknown length."),
            dict(seconds_left=0),
            dict(portfolio_error="No room left.")]
        for i, kw in enumerate(cases):
            self.p.evaluate([cand(symbol="V%d" % i, **kw)], self.now)
        self.farm.set_setting("trading_stopped", "1")
        self.p.evaluate([cand(symbol="STOP")], self.now)
        self.farm.set_setting("trading_stopped", "0")
        refused = [r for r in self.p.picks() if r["state"] == "refused"]
        self.assertEqual(len(refused), len(cases) + 1)
        for r in refused:
            self.assertTrue(any(x["verdict"] == "refuse" for x in self.p.role_records(r["id"])))
    def test_fees_and_no_daily_loss_stop(self):
        # There is no daily loss limit any more: each trade carries
        # its own loss, pause and profit plan instead.
        self.assertNotIn("daily_loss", self.p.settings())
        self.p.evaluate([cand(edge=0.0, calibrated_edge=-0.02)], self.now)
        self.assertEqual(self.p.picks()[0]["state"], "refused")
        rows = self.p.evaluate([cand(symbol="L")], self.now)
        self.farm.ex("UPDATE dynamic_picks SET state='settled',pnl=-100 "
                     "WHERE id=?", (rows[0]["id"],))
        rows = self.p.evaluate([cand(symbol="L2")], self.now)
        self.assertGreater(rows[0]["dollars"], 0)
        self.assertEqual(self.p.picks()[0]["state"], "pending")
        self.assertIsNotNone(self.p.picks()[0]["plan"])
    def test_shared_liquidity_spent_once_and_grade(self):
        t = self.farm.trading
        t.upsert_window({"ticker": "W1", "close_ts": self.now + 600,
                         "target": 1, "source": "recorded"})
        self.p.evaluate([cand(), cand(rule="Other")], self.now)
        book = {"id": 1, "ticker": "W1", "receipt_ts": self.now + 60,
                "yes": [[0.39, 1000]], "no": [[0.60, 200]]}  # 200 Yes asks
        # A fill needs its fresh recheck data, never the old chance
        # alone (pick 44): spot snapshot, window and model too.
        self.p._execute_kalshi(
            book, self.now + 60,
            snap={"ts": self.now + 60, "yes_ask": 0.40, "no_ask": 0.61,
                  "coinbase": 100000, "kraken": 100000,
                  "bitstamp": 100000, "standin": 100000},
            window={"ticker": "W1", "open_ts": self.now - 300,
                    "close_ts": self.now + 600, "target": 100000},
            model={"prob": 0.65, "vol": 0.00005})
        self.assertLessEqual(sum(r["filled"] for r in self.p.picks()), 200)
        self.farm.ex("UPDATE kalshi_windows SET result='yes' WHERE ticker='W1'")
        self.p.grade(self.now + 700)
        settled = [r for r in self.p.picks() if r["state"] == "settled"]
        self.assertTrue(settled)
        roles = [r["role"] for r in self.p.role_records(settled[0]["id"])]
        self.assertIn("Grader", roles); self.assertIn("Memory/Dreaming", roles)
    def test_any_number_of_rules(self):
        self.farm.set_setting("dyn_rules",
            '[{"name":"Mine","min_edge_pct":4,"entry_minutes_left":5}]')
        self.assertEqual(len(self.p.rules()), 5)
    def test_nothing_preselected(self):
        f = Farm(Path(self.tmp.name) / "fresh")
        self.assertFalse(f.trading.picks.enabled())
        self.assertTrue(all(v is None for v in f.trading.picks.settings().values()))

    def test_coin_rows_same_chain_not_faked_fill(self):
        self.farm.spot.save_settings({"fee_pct":"0.1","slippage_pct":"0.1",
            "margin_pct":"0.2","drawdown_pct":"6"})
        row={"product":"ETH-USD","state":"UPTREND","passed":1,"ask":100,
             "spread_pct":0.05,"spacing_pct":2.0,"volume_usd":50000000,
             "atr_pct":1.2,"ts":self.now,"reasons":"passes","strategy_evidence":{"qualified":True,"benched":None,"strategy":"pullback","granularity":3600,"expected_dollars_per_day":5.0,"out_of_sample":{"trades":12,"avg_days_held":0.5}},}
        rows=self.p.coin_candidates([row],self.now)
        self.assertTrue(rows)
        # A qualifying coin is campaign capital, not a binary
        # Kelly bet: sized over its own lot minimum, but the coin
        # numbers are not all typed, so judged, never a faked fill.
        self.assertEqual(self.p.picks()[0]["state"],"judged")
        self.assertGreaterEqual(rows[0]["dollars"],
                                rows[0]["viable_minimum"])
        self.assertEqual(self.p.picks()[0]["filled"],0)
        self.assertEqual(self.p.picks()[0]["numbers"]["timeframe"],"1h")

if __name__ == "__main__":
    unittest.main()
