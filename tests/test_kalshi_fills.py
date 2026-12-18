"""Kalshi fill depth and timing: real book levels, no invented fills."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.trading import (TradingHive, book_asks, parse_orderbook,
                                taker_fee, walk_book)
from test_trading import TradingCase, feed_getter

BOOK = {"orderbook_fp": {
    "yes_dollars": [["0.3000", "7"], ["0.3900", "3"]],
    "no_dollars": [["0.5500", "9"], ["0.6000", "4"]]}}


class TestBookMath(unittest.TestCase):
    def test_asks_derived_both_sides_with_quantities(self):
        book = parse_orderbook(BOOK)
        self.assertEqual(book_asks(book, "yes"), [[0.40, 4.0], [0.45, 9.0]])
        self.assertEqual(book_asks(book, "no"), [[0.61, 3.0], [0.70, 7.0]])

    def test_walk_levels_vwap_worst_and_fee_each_level(self):
        fill = walk_book([[0.40, 4], [0.45, 9]], 10, lambda p: p <= 0.45)
        self.assertEqual(fill["filled"], 10)
        self.assertAlmostEqual(fill["avg_price"], (4 * .40 + 6 * .45) / 10)
        self.assertEqual(fill["worst_price"], 0.45)
        self.assertAlmostEqual(fill["fee"],
                               taker_fee(4, .40) + taker_fee(6, .45))
        self.assertEqual([x["contracts"] for x in fill["levels"]], [4, 6])

    def test_partial_and_price_bar_cancel_the_rest(self):
        fill = walk_book([[0.40, 4], [0.45, 9]], 10, lambda p: p <= 0.40)
        self.assertEqual((fill["filled"], len(fill["levels"])), (4, 1))
        self.assertEqual(walk_book([], 10, lambda p: True)["filled"], 0)


class TestLiveFills(TradingCase):
    def queue(self, **kw):
        self.numbers()
        self.t.poll_once(now=self.now)
        w = self.t.window("KXBTC15M-LIVE")
        row = {"ticker": w["ticker"], "side": "yes", "requested": 10,
               "decision_ts": self.now, "decision_ask": 0.40,
               "model_prob": 0.70, "edge": 0.28, "min_edge": None,
               "reason": "test"}
        row.update(kw)
        oid = self.farm.ex(
            "INSERT INTO kalshi_paper_orders(book,ticker,side,requested,"
            "decision_ts,decision_ask,model_prob,edge,min_edge,reason,"
            "state) VALUES('kalshi-15m-paper',?,?,?,?,?,?,?,?,?,'pending')",
            [row[k] for k in ("ticker", "side", "requested", "decision_ts",
                              "decision_ask", "model_prob", "edge",
                              "min_edge", "reason")])
        return oid, w

    def book(self, receipt=None, yes=None, no=None):
        return {"id": None, "ticker": "KXBTC15M-LIVE",
                "receipt_ts": self.now + 20 if receipt is None else receipt,
                "yes": yes if yes is not None else [[0.39, 100]],
                "no": no if no is not None else [[0.60, 100]]}

    def test_book_recorded_with_receipt_time_and_quantities(self):
        self.client.book = BOOK
        poll = self.t.poll_once(now=self.now)
        self.assertGreaterEqual(poll.orderbook["receipt_ts"], self.now)
        saved = self.t.orderbooks("KXBTC15M-LIVE")[0]
        self.assertEqual(saved["no"], [[0.55, 9.0], [0.60, 4.0]])
        self.assertEqual(self.t.counts()["orderbooks"], 1)

    def test_manual_waits_next_check_partial_then_grades_actual_size(self):
        self.numbers()
        self.t.poll_once(now=self.now)
        queued = self.t.enter_paper("yes", now=self.now)
        self.assertTrue(queued["pending"])
        self.assertEqual(self.t.paper_trades(), [])
        self.client.book = BOOK  # only 4 at the 40c limit you saw
        poll = self.t.poll_once(now=self.now + 60)
        self.assertEqual(poll.executions[0]["filled"], 4)
        order = self.t.paper_orders()[0]
        self.assertEqual((order["state"], order["requested"]), ("partial", 10))
        self.assertEqual(json.loads(order["levels_json"])[0]["contracts"], 4)
        trade = self.t.paper_trades()[0]
        self.assertEqual((trade["contracts"], trade["entry_price"]), (4, 0.40))
        self.t.upsert_window(dict(self.t.window(trade["ticker"]),
                                  result="yes", status="settled",
                                  settlement_ts=self.now + 660))
        self.t.grade(now=self.now + 700)
        trade = self.t.paper_trades()[0]
        self.assertAlmostEqual(trade["pnl"], 4 - 1.6 - taker_fee(4, .40))
        self.assertAlmostEqual(trade["vault"], trade["pnl"] * 0.25)

    def test_rule_bar_stops_at_levels_that_no_longer_pass(self):
        self.queue(min_edge=0.05)
        # Yes asks 60c x2, then 64c: 64c no longer clears 5% after fees.
        book = self.book(no=[[0.36, 10], [0.40, 2]])
        out = self.t._execute_pending(book, book["receipt_ts"])
        self.assertEqual(out[0]["filled"], 2)
        self.assertEqual(self.t.paper_orders()[0]["worst_price"], 0.60)

    def test_empty_stale_closed_and_missing_are_no_fill(self):
        cases = []
        self.queue()
        cases.append(self.t._execute_pending(
            self.book(no=[]), self.now + 20)[0]["reason"])
        self.farm.ex("DELETE FROM kalshi_paper_orders")
        self.queue()
        cases.append(self.t._execute_pending(
            self.book(), self.now + 200)[0]["reason"])
        self.farm.ex("DELETE FROM kalshi_paper_orders")
        _, w = self.queue()
        cases.append(self.t._execute_pending(
            self.book(receipt=w["close_ts"]), w["close_ts"])[0]["reason"])
        self.farm.ex("DELETE FROM kalshi_paper_orders")
        self.queue()
        cases.append(self.t._execute_pending(
            None, self.now + 20, ticker="KXBTC15M-LIVE")[0]["reason"])
        for word, text in zip(("no Yes contracts", "stale", "closed",
                               "no order book"), cases):
            self.assertIn(word, text)
        self.assertEqual(self.t.paper_trades(), [])

    def test_pending_order_survives_restart(self):
        self.numbers()
        self.t.poll_once(now=self.now)
        self.t.enter_paper("yes", now=self.now)
        again = TradingHive(self.farm, self.client, feed_getter)
        self.assertEqual(len(again.paper_orders(state="pending")), 1)
        again.poll_once(now=self.now + 60)
        self.assertEqual(again.paper_orders()[0]["state"], "filled")
        self.assertEqual(again.paper_trades()[0]["contracts"], 10)


class TestHistoryTiming(unittest.TestCase):
    def decision(self, close, fill_ts):
        return {"window": {"ticker": "T%d" % close, "close_ts": close,
                           "result": "yes"},
                "decision": {"ts": close - 420},
                "next": {"ts": fill_ts, "yes_ask": 0.40, "no_ask": 0.61},
                "side": "yes", "chance": 0.7, "ask": 0.40, "edge": 0.2}

    def test_only_exact_plus_60_before_close_prices_a_trade(self):
        cfg = {"paper_money": 100, "contracts": 10, "min_edge_pct": 0,
               "daily_loss": 1000, "vault_pct": 0}
        rows = [self.decision(100000, 100000 - 360),   # exact +60
                self.decision(200000, 200000 - 240),   # +3 minutes
                self.decision(300000, 300000)]         # at close
        rows[2]["decision"]["ts"] = 300000 - 60
        r = TradingHive._simulate(rows, cfg)
        self.assertEqual(r["trade_count"], 1)
        self.assertEqual(r["skipped"]["no_fill"], 2)
        self.assertEqual(r["trades"][0]["fill_ts"]
                         - r["trades"][0]["decision_ts"], 60)


if __name__ == "__main__":
    unittest.main()
