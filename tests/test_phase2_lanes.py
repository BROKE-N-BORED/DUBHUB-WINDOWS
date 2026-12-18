"""Phase 2 lanes: Polymarket complete-set execution/settlement,
the maker simulation lane, and the cross-platform scan record.

All offline: tempdir Farms, saved books written by hand in the
real tables' shapes, no network anywhere.
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import maker_lane, polymarket_pairs
from agent_farm.core import Farm


def _farm(tmp):
    farm = Farm(Path(tmp) / "data")
    farm.set_setting("spot_arb_money", "1000")
    farm.set_setting("spot_margin_pct", "0")
    farm.set_setting("spot_slippage_pct", "0")
    return farm


class PolymarketPairs(unittest.TestCase):
    MARKET = {"market_id": "m1", "fee_rate": 0.05,
              "fee_exponent": 1, "fees_enabled": 1}

    def _book(self, farm, token, asks, now):
        return farm.one(
            "SELECT * FROM polymarket_orderbooks WHERE id=?",
            (farm.ex(
                "INSERT INTO polymarket_orderbooks(ts,market_id,"
                "token_id,outcome,book_ts,bids_json,asks_json,"
                "best_bid,best_ask) VALUES(?,?,?,?,?,?,?,?,?)",
                (now, "m1", token, "Yes" if token == "ty" else "No",
                 now, json.dumps([[asks[0][0] - 0.02, 50]]),
                 json.dumps(asks), asks[0][0] - 0.02, asks[0][0])),))

    def test_execute_and_settle(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            from agent_farm import polymarket
            polymarket.ensure_schema(farm)
            now = time.time()
            yes = self._book(farm, "ty", [[0.40, 10]], now)
            no = self._book(farm, "tn", [[0.50, 10]], now)
            trade, why = polymarket_pairs.execute(
                farm, self.MARKET, yes, no, now)
            self.assertIsNotNone(trade, why)
            self.assertEqual(trade["quantity"], 10)
            row = farm.one("SELECT * FROM arb_trades WHERE id=?",
                           (trade["id"],))
            self.assertEqual(row["state"], "OPEN")
            legs = farm.q("SELECT * FROM arb_legs WHERE trade_id=?",
                          (trade["id"],))
            self.assertEqual(len(legs), 2)
            # A second pair on the same market is refused.
            again, why2 = polymarket_pairs.execute(
                farm, self.MARKET, yes, no, now)
            self.assertIsNone(again)
            self.assertIn("already open", why2)
            # Settle from the real closed, decided record.
            farm.ex("INSERT INTO polymarket_markets(market_id,"
                    "closed,last_seen) VALUES('m1',1,?)", (now,))
            farm.ex("INSERT INTO polymarket_snapshots(ts,market_id,"
                    "price_0,price_1) VALUES(?,?,1.0,0.0)",
                    (now, "m1"))
            done = polymarket_pairs.settle(farm, now)
            self.assertEqual(done, [trade["id"]])
            row = farm.one("SELECT * FROM arb_trades WHERE id=?",
                           (trade["id"],))
            self.assertEqual(row["state"], "COMPLETED")
            self.assertAlmostEqual(
                row["net"], 10 - float(row["buy_cost"]), places=6)
            self.assertEqual(row["grade"], "win")

    def test_stale_book_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            from agent_farm import polymarket
            polymarket.ensure_schema(farm)
            now = time.time()
            yes = self._book(farm, "ty", [[0.40, 10]], now - 3600)
            no = self._book(farm, "tn", [[0.50, 10]], now)
            trade, why = polymarket_pairs.execute(
                farm, self.MARKET, yes, no, now)
            self.assertIsNone(trade)
            self.assertIn("stale", why)

    def test_unknown_fee_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            from agent_farm import polymarket
            polymarket.ensure_schema(farm)
            now = time.time()
            yes = self._book(farm, "ty", [[0.40, 10]], now)
            no = self._book(farm, "tn", [[0.50, 10]], now)
            market = dict(self.MARKET, fee_rate=None)
            trade, why = polymarket_pairs.execute(
                farm, market, yes, no, now)
            self.assertIsNone(trade)
            self.assertIn("fee unknown", why)


class MakerLaneCycle(unittest.TestCase):
    def test_quote_fill_settle_from_saved_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            now = time.time()
            farm.ex(
                "INSERT INTO kalshi_windows(ticker,open_ts,close_ts,"
                "status) VALUES('KXBTC15M-T1',?,?, 'open')",
                (now - 300, now + 600))
            farm.ex(
                "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
                "depth,yes_bids_json,no_bids_json) "
                "VALUES('KXBTC15M-T1',?,20,?,?)",
                (now, json.dumps([[0.40, 30]]),
                 json.dumps([[0.50, 10]])))
            lane = maker_lane.MakerLane(farm)
            out = lane.cycle(now)
            self.assertEqual(out["quotes"], 1, out)
            quote = farm.one("SELECT * FROM maker_quotes")
            self.assertEqual(quote["state"], "open")
            self.assertAlmostEqual(quote["fair_value"], 0.475,
                                   places=4)
            # A later real book crosses the bid with depth: the
            # No bids at 0.54 make the Yes ask 0.46 <= bid 0.465.
            farm.ex(
                "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
                "depth,yes_bids_json,no_bids_json) "
                "VALUES('KXBTC15M-T1',?,20,?,?)",
                (now + 60, json.dumps([[0.44, 30]]),
                 json.dumps([[0.54, 10]])))
            out = lane.cycle(now + 60)
            self.assertEqual(out["fills"], 1, out)
            fill = farm.one("SELECT * FROM maker_fills")
            self.assertEqual(fill["basis"], "book cross")
            self.assertAlmostEqual(fill["qty"], 10)
            pos = farm.one("SELECT * FROM maker_positions")
            self.assertAlmostEqual(pos["qty_yes"], 10)
            self.assertAlmostEqual(pos["cost"], 4.65, places=4)
            # The real result settles the simulation.
            farm.ex("UPDATE kalshi_windows SET result='yes' "
                    "WHERE ticker='KXBTC15M-T1'")
            out = lane.cycle(now + 120)
            self.assertEqual(out["settled"], 1, out)
            pos = farm.one("SELECT * FROM maker_positions")
            self.assertEqual(pos["state"], "settled")
            self.assertAlmostEqual(pos["pnl"], 5.35, places=4)
            self.assertEqual(pos["grade"], "win")

    def test_polymarket_candidate_quotes(self):
        # Regression: the Polymarket candidate path reads
        # market_id off the joined book row (a market_key lookup
        # crashed the whole phase2 pass on the live record).
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            from agent_farm import polymarket
            polymarket.ensure_schema(farm)
            now = time.time()
            farm.ex(
                "INSERT INTO polymarket_markets(market_id,question,"
                "outcomes_json,token_ids_json,end_ts,closed,"
                "first_seen,last_seen) VALUES('pm1','Will BTC be "
                "up?','[\"Yes\", \"No\"]','[\"ty\", \"tn\"]',?,0,?,?)",
                (now + 3600, now - 3600, now))
            farm.ex(
                "INSERT INTO polymarket_orderbooks(ts,market_id,"
                "token_id,outcome,book_ts,bids_json,asks_json,"
                "best_bid,best_ask) VALUES(?,?,?,?,?,?,?,?,?)",
                (now, "pm1", "ty", "Yes", now,
                 json.dumps([[0.40, 30]]), json.dumps([[0.50, 10]]),
                 0.40, 0.50))
            lane = maker_lane.MakerLane(farm)
            out = lane.cycle(now)
            self.assertEqual(out["quotes"], 1, out)
            quote = farm.one(
                "SELECT * FROM maker_quotes WHERE platform="
                "'polymarket'")
            self.assertIsNotNone(quote)
            self.assertAlmostEqual(quote["fair_value"], 0.475,
                                   places=4)

    def test_no_later_book_no_fills(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            now = time.time()
            farm.ex(
                "INSERT INTO kalshi_windows(ticker,open_ts,close_ts,"
                "status) VALUES('KXBTC15M-T2',?,?, 'open')",
                (now - 300, now + 600))
            farm.ex(
                "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
                "depth,yes_bids_json,no_bids_json) "
                "VALUES('KXBTC15M-T2',?,20,?,?)",
                (now, json.dumps([[0.40, 30]]),
                 json.dumps([[0.50, 10]])))
            lane = maker_lane.MakerLane(farm)
            lane.cycle(now)
            out = lane.cycle(now + 60)
            self.assertEqual(out["fills"], 0)
            self.assertIsNone(farm.one("SELECT * FROM maker_fills"))


class CrossScanRecord(unittest.TestCase):
    def test_equivalent_trade_finding_recorded_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = _farm(tmp)
            now = time.time()
            base = {"asset": "BTC", "threshold": 100000,
                    "settle_ts": now + 86400,
                    "source_class": "shared index",
                    "fee_known": True, "ts": now}
            obs = [dict(base, platform="kalshi", market_key="k1",
                        yes_ask=0.40, no_ask=0.55,
                        yes_ask_qty=10, no_ask_qty=10),
                   dict(base, platform="polymarket",
                        market_key="p1", yes_ask=0.55, no_ask=0.48,
                        yes_ask_qty=10, no_ask_qty=10,
                        fee_rate=0.05, fee_exponent=1)]
            out = maker_lane.cross_scan_cycle(farm, now, obs)
            self.assertEqual(out["trades"], 1, out)
            row = farm.one("SELECT * FROM phase2_cross_scans")
            self.assertEqual(row["kind"], "trade")
            out2 = maker_lane.cross_scan_cycle(farm, now + 60, obs)
            self.assertEqual(out2["written"], 0)   # deduped an hour


if __name__ == "__main__":
    unittest.main()
