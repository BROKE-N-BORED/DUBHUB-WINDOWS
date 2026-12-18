"""Kalshi Yes+No two legs: both or neither, settled honestly."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import kalshi_pairs
from agent_farm.core import Farm
from agent_farm.trading import PollResult

NOW = 1797468000.0
# Yes bids .55/.60, No bids .40/.50 -> Yes ask .50 (4), No ask .40.
CLEAR = {"ticker": "T1", "id": 7, "receipt_ts": NOW,
         "yes": [[.55, 10], [.60, 10]], "no": [[.40, 10], [.50, 4]]}


class Pairs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.farm.spot.save_settings(
            {"arb_money": 500, "margin_pct": 0.2, "slippage_pct": 0.1,
             "vault_pct": 25})
        self.t = self.farm.trading

    def cycle(self, book):
        r = PollResult(ts=NOW); r.orderbook = book
        return self.t._kalshi_yes_no_scans(r, NOW)

    def test_clearing_book_buys_both_and_settles_profit(self):
        scan = self.cycle(dict(CLEAR))[0]
        self.assertIsNotNone(scan["trade"], scan["reason"])
        trades = self.farm.q("SELECT * FROM arb_trades")
        legs = self.farm.q("SELECT * FROM arb_legs ORDER BY side")
        self.assertEqual((len(trades), len(legs)), (1, 2))
        t = trades[0]
        self.assertEqual((t["state"], t["quantity"], t["net"]),
                         ("OPEN", 4, 0.0))
        self.assertEqual([l["side"] for l in legs], ["buy no", "buy yes"])
        self.assertTrue(all(l["quantity"] == 4 for l in legs))
        self.assertAlmostEqual(sum(l["amount"] for l in legs),
                               t["buy_cost"], places=6)
        bal = self.farm.spot.arbitrage_balance()
        self.assertAlmostEqual(bal["working"], 500 - t["buy_cost"])
        self.assertEqual(bal["worth"], 500)      # held at cost
        # Same market again: depth is never bought twice.
        self.assertIsNone(self.cycle(dict(CLEAR, id=8))[0]["trade"])
        self.farm.ex("INSERT INTO kalshi_windows(ticker,result) "
                     "VALUES('T1','no')")
        self.assertEqual(kalshi_pairs.settle(self.t, NOW + 900),
                         [t["id"]])
        t = self.farm.one("SELECT * FROM arb_trades")
        self.assertEqual((t["state"], t["grade"], t["sell_proceeds"]),
                         ("COMPLETED", "win", 4.0))
        self.assertGreater(t["net"], 0)
        self.assertEqual(t["vault_sweep"], 0.0)  # vault not chosen
        bal = self.farm.spot.arbitrage_balance()
        self.assertAlmostEqual(bal["worth"], 500 + t["net"], places=6)
        kinds = [r["kind"] for r in self.farm.q(
            "SELECT kind FROM trading_audit WHERE book='arbitrage-paper'")]
        self.assertIn("kalshi-pair-settled", kinds)

    def test_non_clearing_and_one_sided_place_nothing(self):
        tight = {"ticker": "T2", "id": 1, "receipt_ts": NOW,
                 "yes": [[.57, 10]], "no": [[.40, 10]]}   # asks 1.03
        self.assertIsNone(self.cycle(tight)[0]["trade"])
        thin = {"ticker": "T3", "id": 2, "receipt_ts": NOW,
                "yes": [[.60, 10]], "no": [[.50, 0.5]]}  # under 1 pair
        self.assertIsNone(self.cycle(thin)[0]["trade"])
        one = {"ticker": "T4", "id": 3, "receipt_ts": NOW,
               "yes": [], "no": [[.50, 10]]}
        self.assertEqual(self.cycle(one), [])
        self.assertEqual(self.farm.q("SELECT * FROM arb_trades"), [])
        self.assertEqual(self.farm.q("SELECT * FROM arb_legs"), [])

    def test_budget_caps_whole_pairs(self):
        p = kalshi_pairs.plan(
            {"yes": [[.60, 1000]], "no": [[.50, 1000]]}, 25.0,
            {"slippage_pct": .1, "margin_pct": .2})
        self.assertLessEqual(p["total"], 25.0)
        self.assertEqual(p["quantity"], int(p["quantity"]))


if __name__ == "__main__":
    unittest.main()
