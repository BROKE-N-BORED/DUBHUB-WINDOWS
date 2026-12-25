"""Refused Kalshi shadow decisions are graded (v2.4.14).

The registered lanes' edge bar is set by the edge analyst from
the FULL graded record: taken trades plus the bar's own graded
refusals. Before this fix the ledger carried every refused
decision with pnl None forever -- nothing ever graded a refusal
-- so the analyst saw taken trades only. Once its bar rose
above the market's edges, no new taken trades could occur, the
record could never change, and the bar could never come back
down: the lane sealed itself shut (live on XP 2026-12-21:
bar 3.9c -> 16.8c on 136 taken / 0 graded non-taken; zero
T-12m signals in the 3 days after, over 170 evaluated windows).

These tests pin the repaired evidence path: sync_ledger grades
a refused decision counterfactually once its window's settled
result is recorded, stamps the bar that actually judged it, and
the analyst's registered review can then move the bar DOWN on
the completed record. Throwaway DBs, offline, no money table
touched.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import edge
from agent_farm.core import Farm
from agent_farm.learning import sync_ledger
from agent_farm.shadow import KALSHI_T10, KALSHI_T12, ensure_variants
from agent_farm.trading import taker_fee

BASE = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
NOW = BASE + 30 * 86400
WINDOWS = """
CREATE TABLE IF NOT EXISTS kalshi_windows(
 ticker TEXT PRIMARY KEY, event_ticker TEXT, open_ts REAL,
 close_ts REAL, target REAL, status TEXT, result TEXT,
 expiration_value REAL, settlement_ts REAL, volume REAL,
 source TEXT)"""


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        ensure_variants(self.farm, BASE)
        edge.ensure_schema(self.farm)
        self.farm.ex(WINDOWS)

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def settle(self, ticker, result):
        self.farm.ex(
            "INSERT OR REPLACE INTO kalshi_windows(ticker,result,"
            "close_ts) VALUES(?,?,?)", (ticker, result, BASE))

    def decision(self, i, verdict="no_edge", yes_edge=.10,
                 yes_ask=.45, bar=.168134, variant=KALSHI_T12):
        close = BASE + i * 900
        ticker = "KXBTC15M-G%04d-15" % i
        numbers = {"vol_1h": .00005, "seconds_left": 700,
                   "edge_bar": bar,
                   "yes": {"ask": yes_ask, "ask_qty": 99,
                           "chance": .55, "edge": yes_edge},
                   "no": {"ask": round(1 - yes_ask + .02, 6),
                          "ask_qty": 99, "chance": .45,
                          "edge": round(yes_edge - .2, 6)}}
        self.farm.ex(
            "INSERT OR IGNORE INTO shadow_decisions "
            "VALUES(?,?,?,?,?,?)",
            (variant, ticker, str(close), close - 700, verdict,
             json.dumps(numbers)))
        return ticker

    def outcome(self, ticker, variant=KALSHI_T12):
        return self.farm.one(
            "SELECT * FROM learning_outcomes WHERE variant_id=? "
            "AND symbol=?", (variant, ticker))


class Grading(Case):
    def test_winning_refusal_graded_at_decision_terms(self):
        t = self.decision(1)
        self.settle(t, "yes")
        sync_ledger(self.farm, NOW)
        row = self.outcome(t)
        self.assertEqual(row["outcome_kind"], "no_edge")
        self.assertAlmostEqual(
            row["pnl"], round(1 - .45 - taker_fee(1, .45), 6))
        # The bar stamped on the row is the bar that judged the
        # decision, not the registry's 0.03 fallback.
        self.assertAlmostEqual(row["base_edge_bar"], .168134)

    def test_losing_refusal_graded_negative(self):
        t = self.decision(2)
        self.settle(t, "no")
        sync_ledger(self.farm, NOW)
        row = self.outcome(t)
        self.assertAlmostEqual(
            row["pnl"], round(-.45 - taker_fee(1, .45), 6))

    def test_unsettled_window_stays_ungraded(self):
        t = self.decision(3)
        sync_ledger(self.farm, NOW)
        row = self.outcome(t)
        self.assertIsNone(row["pnl"])
        self.assertAlmostEqual(row["base_edge_bar"], .168134)

    def test_no_model_decision_never_graded(self):
        close = BASE + 4 * 900
        ticker = "KXBTC15M-G0004-15"
        self.farm.ex(
            "INSERT OR IGNORE INTO shadow_decisions "
            "VALUES(?,?,?,?,?,?)",
            (KALSHI_T12, ticker, str(close), close - 700,
             "no_model",
             json.dumps({"vol_1h": .00005, "seconds_left": 700,
                         "edge_bar": .168134,
                         "model_why": "thin vol"})))
        self.settle(ticker, "yes")
        sync_ledger(self.farm, NOW)
        self.assertIsNone(self.outcome(ticker)["pnl"])


class AnalystRecord(Case):
    def test_pairs_include_graded_refusals(self):
        t = self.decision(5)
        self.settle(t, "yes")
        sync_ledger(self.farm, NOW)
        rec = edge._registered_pairs(self.farm)
        self.assertEqual(rec["taken"], 0)
        self.assertEqual(rec["refused"], 1)
        self.assertEqual(len(rec["pairs"]), 1)
        edge_v, unit = rec["pairs"][0]
        self.assertAlmostEqual(edge_v, .10)
        self.assertAlmostEqual(
            unit, round(1 - .45 - taker_fee(1, .45), 6))

    def test_bar_can_come_back_down_on_completed_record(self):
        # Taken record alone totals best at the high bar: two
        # closed picks at edge .20, +0.25 per contract each.
        for i in (10, 11):
            close = BASE + i * 900
            ticker = "KXBTC15M-G%04d-15" % i
            numbers = {"vol_1h": .00005, "seconds_left": 700,
                       "latency_seconds": 60,
                       "yes": {"ask": .45, "ask_qty": 99,
                               "chance": .7, "edge": .20},
                       "no": {"ask": .57, "ask_qty": 99,
                              "chance": .3, "edge": -.22}}
            self.farm.ex(
                "INSERT OR IGNORE INTO shadow_decisions "
                "VALUES(?,?,?,?,?,?)",
                (KALSHI_T12, ticker, str(close), close - 700,
                 "shadow_pick", json.dumps(numbers)))
            self.farm.ex(
                "INSERT INTO shadow_picks(variant_id,lane,symbol,"
                "side,signal_ts,decision_ts,state,source,"
                "fee_schedule_version,decision_price,model_prob,"
                "edge,fill_ts,fill_price,quantity,dollars,fee,"
                "exit_ts,exit_price,pnl,numbers,reason,created,"
                "updated) VALUES(" + ",".join("?" * 24) + ")",
                (KALSHI_T12, "kalshi", ticker, "yes", close,
                 close - 700, "closed", "kalshi-recorded-book",
                 "test-fee", .45, .7, .20, close - 640, .45, 20,
                 10.0, .3, close, 1.0, 5.0, json.dumps(numbers),
                 "taken test", close, close))
        # Ten refusals at edge .10 the 16.8c bar turned away;
        # every one would have won at its decision terms.
        for i in range(20, 30):
            t = self.decision(i)
            self.settle(t, "yes")
        # The bar in force is the sealed one.
        self.farm.ex(
            "INSERT OR REPLACE INTO edge_params(platform,variant,"
            "param,value,updated_ts,version) VALUES(?,?,?,?,?,?)",
            ("kalshi", "registered", "edge_bar", .168134, NOW, 3))
        sync_ledger(self.farm, NOW)
        edge.EdgeAnalyst(self.farm, "kalshi").review(NOW)
        learned = edge.value_for(self.farm, "kalshi", "registered",
                                 "edge_bar")
        self.assertAlmostEqual(learned, .10)


if __name__ == "__main__":
    unittest.main()
