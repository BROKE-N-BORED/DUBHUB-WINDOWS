"""Exact learning + Dreaming, slice 3 lane B.  Throwaway DBs,
offline; no provider is ever called and no money table is touched."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.dreaming import _independent, approved_learning_adjustments
from agent_farm.learning import (adjustment_for, band_key_for,
                                 learning_cycle, sync_ledger)
from agent_farm.shadow import COIN_VOL, KALSHI_T10, KALSHI_T12, ensure_variants

BASE = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
NOW = BASE + 30 * 86400
FUTURE = {"symbol": "KXBTC15M-FUTURE-15", "lane": "kalshi", "side": "yes",
          "price": .45, "edge": .04, "vol_1h": .00005, "spread": .02,
          "seconds_left": 700}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        ensure_variants(self.farm, BASE)

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def type_bars(self, **kw):
        bars = {"learning_min_independent_outcomes": 10,
                "learning_min_oos_outcomes": 5,
                "learning_bench_expectancy_fraction": -0.10,
                "learning_shrink_expectancy_fraction": -0.02,
                "learning_promote_expectancy_fraction": 0.05,
                "learning_decay_window_outcomes": 10,
                "learning_decay_expectancy_fraction": -0.30}
        bars.update(kw)
        for k, v in bars.items():
            self.farm.set_setting(k, v)

    def shadow(self, i, pnl=-2.0, edge=.04, price=.45, state="closed",
               variant=KALSHI_T12, decision=True, side="yes"):
        close = BASE + i * 900
        ticker = "KXBTC15M-T%04d-15" % i
        numbers = {"vol_1h": .00005, "seconds_left": 700,
                   "latency_seconds": 60, "close_ts": close,
                   "yes": {"ask": price, "ask_qty": 99, "chance": .55,
                           "edge": edge},
                   "no": {"ask": round(1 - price + .02, 6),
                          "ask_qty": 99, "chance": .45, "edge": -.1}}
        if decision:
            self.farm.ex(
                "INSERT OR IGNORE INTO shadow_decisions VALUES(?,?,?,?,?,?)",
                (variant, ticker, str(close), close - 700, "shadow_pick",
                 json.dumps(numbers)))
        self.farm.ex(
            "INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
            "signal_ts,decision_ts,state,source,fee_schedule_version,"
            "decision_price,model_prob,edge,fill_ts,fill_price,quantity,"
            "dollars,fee,exit_ts,exit_price,pnl,numbers,reason,created,"
            "updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (variant, "kalshi", ticker, side, close, close - 700, state,
             "kalshi-recorded-book", "test-fee", price, .55, edge,
             close - 640, price, 20, 10.0, .3,
             close if state == "closed" else None,
             0.0 if state == "closed" else None,
             pnl if state in ("closed", "no_fill") else None,
             json.dumps(numbers), "shadow test", close, close))
        return ticker

    def legacy(self, symbol, created, outcome_ts, state="refused",
               shadow_pnl=-.1, pnl=None, side="yes"):
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "group_key,state,price,edge,dollars,numbers,reason,pnl,"
            "shadow_pnl,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (created, "kalshi", symbol, "Dynamic swarm", side,
             "kalshi-btc-yes", state, .45, .04, 10,
             json.dumps({"timeframe": "15m", "seconds_left": 700}),
             "old reason", pnl, shadow_pnl, outcome_ts))


class Ledger(Case):
    def test_independence_never_grading_time_and_kinds(self):
        # One window, three polls, graded in pieces, side even flips.
        for j in range(3):
            self.legacy("KXBTC15M-SAME-15", BASE + j * 60,
                        BASE + 9000 + j * 5000,
                        side="yes" if j < 2 else "no")
        # Four different windows graded in one pass.
        for j in range(4):
            self.legacy("KXBTC15M-W%d-15" % j, BASE + 900 * (j + 1),
                        BASE + 99999)
        rows = self.farm.q("SELECT * FROM dynamic_picks")
        self.assertEqual(len(_independent(rows)), 5)
        self.assertEqual(len(_independent(
            [r for r in rows if "SAME" in r["symbol"]])), 1)
        # Shadow kinds: no-edge and no-model decisions, a no-fill,
        # and a taken pick whose decision must not double-count.
        for i, verdict in ((50, "no_edge"), (51, "no_model")):
            self.farm.ex(
                "INSERT INTO shadow_decisions VALUES(?,?,?,?,?,?)",
                (KALSHI_T12, "KXBTC15M-D%d-15" % i, str(BASE + i * 900),
                 BASE + i * 900 - 700, verdict,
                 json.dumps({"vol_1h": .00005, "seconds_left": 700,
                             "model_why": "thin vol",
                             "yes": {"ask": .45, "chance": .46,
                                     "edge": .001}})))
        self.shadow(52, pnl=0, state="no_fill")
        self.shadow(53, pnl=-2)
        self.shadow(54, state="open")          # long overdue
        out = sync_ledger(self.farm, NOW)
        self.assertEqual(out["counts"]["legacy/refused"], 5)
        self.assertEqual(out["counts"]["shadow/no_edge"], 1)
        self.assertEqual(out["counts"]["shadow/no_model"], 1)
        self.assertEqual(out["counts"]["shadow/no_fill"], 1)
        self.assertEqual(out["counts"]["shadow/taken"], 2)
        self.assertTrue(any("still open" in x["why"]
                            for x in out["overdue"]["items"]))
        legacy = self.farm.one("SELECT * FROM learning_outcomes WHERE "
                               "symbol='KXBTC15M-SAME-15'")
        self.assertTrue(legacy["variant_id"].startswith("legacy:"))
        self.assertIsNone(legacy["pnl_fraction"])   # inexact, never adjusts

    def test_exact_bands_and_unrecorded_said_plainly(self):
        self.shadow(1, pnl=-2)
        self.farm.ex(
            "INSERT INTO shadow_picks(variant_id,lane,symbol,side,"
            "signal_ts,decision_ts,state,source,decision_price,fill_ts,"
            "fill_price,quantity,dollars,fee,exit_ts,exit_price,pnl,"
            "numbers,reason,created,updated) VALUES(?,?,?,?,?,?,?,?,?,"
            "?,?,?,?,?,?,?,?,?,?,?,?)",
            (COIN_VOL, "coins", "BTC", "long", BASE, BASE + 86400,
             "closed", "binanceus-usdt-daily", 65000, BASE + 86400,
             65100, .001, 100, .1, BASE + 5 * 86400, 64000, -2,
             json.dumps({"taker_buffer_fraction": .0003}),
             "shadow coin", BASE, BASE))
        sync_ledger(self.farm, NOW)
        k = self.farm.one("SELECT * FROM learning_outcomes WHERE "
                          "variant_id=?", (KALSHI_T12,))
        self.assertEqual(k["band_key"], band_key_for(FUTURE, "kalshi"))
        for part in ("instrument=KXBTC15M", "regime=unrecorded",
                     "price=40-50c", "edge=3-6c", "vol=vol1h0.2-0.5%",
                     "spread=spread0.01-0.03", "time=left10-15m"):
            self.assertIn(part, k["band_key"])
        self.assertEqual((k["pnl_fraction"], k["latency_seconds"]),
                         (-0.2, 60))
        self.assertIn("latency 60s", k["fill_quality"])
        c = self.farm.one("SELECT * FROM learning_outcomes WHERE "
                          "variant_id=?", (COIN_VOL,))
        for part in ("instrument=BTC", "price=spot-scale-free",
                     "edge=unrecorded", "vol=unrecorded", "time=1d"):
            self.assertIn(part, c["band_key"])


class Adjustments(Case):
    def test_untyped_uses_code_defaults(self):
        for i in range(15):
            self.shadow(i, pnl=-2)
        out = learning_cycle(self.farm, NOW)  # nothing typed
        self.assertTrue(out["adjustments"])
        self.assertLess(adjustment_for(self.farm, KALSHI_T12,
                                       FUTURE)["size_factor"], 1.0)

    def test_too_few_and_legacy_never_adjust(self):
        self.type_bars()
        for i in range(14):                    # needs 10 + 5
            self.shadow(i, pnl=-2)
        for j in range(20):                    # plenty, but inexact
            self.legacy("KXBTC15M-OLD%d-15" % j, BASE + j * 900,
                        BASE + 99999, state="settled", shadow_pnl=None,
                        pnl=-5)
        out = learning_cycle(self.farm, NOW)
        self.assertEqual(out["adjustments"], [])
        self.assertIn("Too few", out["too_few"][0]["plain"])
        self.assertFalse(adjustment_for(self.farm, KALSHI_T12,
                                        FUTURE)["bench"])

    def test_losing_band_benched_exactly_idempotent_variant_untouched(self):
        self.type_bars()
        before = self.farm.one("SELECT * FROM strategy_registry WHERE "
                               "variant_id=?", (KALSHI_T12,))
        for i in range(15):
            self.shadow(i, pnl=-2)
        out = learning_cycle(self.farm, NOW)
        self.assertEqual({a["kind"] for a in out["adjustments"]}, {"bench"})
        adj = adjustment_for(self.farm, KALSHI_T12, FUTURE)
        self.assertTrue(adj["bench"])
        self.assertEqual(10.0 * adj["size_factor"], 0.0)  # future changes
        self.assertEqual((adj["adjustments"][0]["train_n"],
                          adj["adjustments"][0]["oos_n"]), (10, 5))
        self.assertFalse(adj["qualifies_capital"])
        # The variant as a whole lost too, so its other price band
        # is benched as well; the other timing is untouched.
        self.assertTrue(adjustment_for(
            self.farm, KALSHI_T12, dict(FUTURE, price=.85))["bench"])
        self.assertFalse(adjustment_for(
            self.farm, KALSHI_T10, FUTURE)["bench"])
        again = learning_cycle(self.farm, NOW + 60)
        self.assertEqual(again["ledger"]["outcomes"],
                         out["ledger"]["outcomes"])
        self.assertEqual(len(self.farm.q(
            "SELECT id FROM learning_adjustments")),
            len(out["adjustments"]))
        self.assertEqual(self.farm.one(
            "SELECT * FROM strategy_registry WHERE variant_id=?",
            (KALSHI_T12,)), before)

    def test_out_of_sample_refuses_in_sample_only_tweak(self):
        self.type_bars()
        for i in range(10):
            self.shadow(i, pnl=-2)             # bench looks great here
        for i in range(10, 15):
            self.shadow(i, pnl=2)              # unseen data says no
        out = learning_cycle(self.farm, NOW)
        self.assertEqual(out["adjustments"], [])
        self.assertEqual(out["rejected"][0]["kind"], "bench")
        self.assertEqual(adjustment_for(self.farm, KALSHI_T12,
                                        FUTURE)["size_factor"], 1.0)

    def test_shrink_band(self):
        self.type_bars()
        for i in range(15):
            self.shadow(i, pnl=-0.5)           # -5% of dollars
        learning_cycle(self.farm, NOW)
        self.assertEqual(adjustment_for(self.farm, KALSHI_T12,
                                        FUTURE)["size_factor"], 0.5)

    def test_extra_edge_band(self):
        self.type_bars()
        for i in range(15):
            self.shadow(i, pnl=-0.1)           # -1%, edge under the new bar
        learning_cycle(self.farm, NOW)
        adj = adjustment_for(self.farm, KALSHI_T12, FUTURE)
        self.assertEqual((adj["extra_edge"], adj["bench"]), (0.02, False))

    def test_promote_candidate_is_not_proof(self):
        self.type_bars()
        for i in range(15):
            self.shadow(i, pnl=1)
        learning_cycle(self.farm, NOW)
        adj = adjustment_for(self.farm, KALSHI_T12, FUTURE)
        self.assertTrue(adj["promote_candidate"])
        self.assertEqual((adj["size_factor"], adj["qualifies_capital"]),
                         (1.1, False))  # bounded, never proof

    def test_decay_benches_variant_on_predeclared_band(self):
        self.type_bars(learning_decay_window_outcomes=5,
                       learning_decay_expectancy_fraction=-0.10)
        for i in range(5):                     # too few for a band fit
            self.shadow(i, pnl=-2)
        out = learning_cycle(self.farm, NOW)
        self.assertEqual(out["decay"][0]["kind"], "decay_bench")
        self.assertTrue(adjustment_for(
            self.farm, KALSHI_T12, dict(FUTURE, price=.85))["bench"])


class DreamingExact(Case):
    def test_proposal_needs_approval_then_exact_numbers(self):
        self.type_bars()
        before = self.farm.one("SELECT * FROM strategy_registry WHERE "
                               "variant_id=?", (KALSHI_T12,))
        for i in range(16):                    # low edge loses, high wins
            low = i % 2 == 0
            self.shadow(i, pnl=-3 if low else 2,
                        edge=.035 if low else .09)
        path = self.farm.trading.dreaming(now=NOW)
        text = Path(path).read_text()
        self.assertIn("Walk-forward on the exact ledger", text)
        self.assertIn("11 earlier", text)
        self.assertIn("5 later unseen", text)
        self.assertIn("Exact learning ledger", text)
        self.assertTrue(self.farm.one(
            "SELECT id FROM approvals WHERE kind='dreaming' AND "
            "status='waiting'"))
        # Nothing applies before Joshua's click.
        self.assertEqual(adjustment_for(self.farm, KALSHI_T12,
                                        FUTURE)["extra_edge"], 0.0)
        self.farm.trading.apply_dream(path)
        adj = adjustment_for(self.farm, KALSHI_T12, FUTURE)
        self.assertEqual(adj["extra_edge"], 0.01)
        self.assertEqual(adj["numbers"]["dreaming_extra_edge"], 0.01)
        # Not pooled into the old lane/timeframe row.
        self.assertEqual(approved_learning_adjustments(
            self.farm, "kalshi", "15m")["extra_edge"], 0.0)
        proposal = self.farm.one(
            "SELECT * FROM learning_variant_proposals")
        self.assertEqual(proposal["status"], "approved")
        self.assertIsNone(self.farm.one(
            "SELECT variant_id FROM strategy_registry WHERE variant_id=?",
            (proposal["proposed_variant_id"],)))
        self.assertEqual(self.farm.one(
            "SELECT * FROM strategy_registry WHERE variant_id=?",
            (KALSHI_T12,)), before)


if __name__ == "__main__":
    unittest.main()
