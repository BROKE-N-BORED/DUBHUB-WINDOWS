"""Polymarket paper money: one allowance, real books, rejudged fill,
automatic settlement, honest refusals. All offline, fake getter."""
import json
import math
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm import polymarket as pm
from agent_farm import shadow
from agent_farm.core import Farm
from test_entries_hold_proof import LIMITS

NOW = 1_800_000_000.0


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def market(mid="9", question="Will Bitcoin dip to $43,100 in December?",
           bid=0.36, ask=0.38, **over):
    # Inside the final 12-24 hour entry window, on purpose: spot
    # $44,000, 3.5% daily vol and 18 hours left price this dip at
    # about 50%, so a 38c ask clears the 4c bar and the
    # volatility check, a 42c ask fails robustness alone, and a
    # 50c ask has no edge -- the same shape the old 15-day,
    # $40,000 fixture had, without the multi-day hold.
    row = {"id": mid, "conditionId": "0x" + mid, "slug": "m-" + mid,
           "question": question, "category": "Crypto",
           "endDate": iso(NOW + 18 * 3600),
           "outcomes": '["Yes", "No"]',
           "outcomePrices": '["%s", "%s"]' % ((bid + ask) / 2,
                                               1 - (bid + ask) / 2),
           "clobTokenIds": '["111%s", "222%s"]' % (mid, mid),
           "active": True, "closed": False, "acceptingOrders": True,
           "enableOrderBook": True, "negRisk": False,
           "orderPriceMinTickSize": 0.01, "orderMinSize": 5,
           "bestBid": bid, "bestAsk": ask, "spread": round(ask - bid, 4),
           "liquidityNum": 100000.0, "volumeNum": 500000.0,
           "volume24hr": 80000.0, "lastTradePrice": (bid + ask) / 2,
           "feesEnabled": True,
           "feeSchedule": {"exponent": 1, "rate": 0.01,
                           "takerOnly": True, "rebateRate": 0.25},
           "events": [{"slug": "btc", "title": "BTC",
                       "category": "Crypto"}]}
    row.update(over)
    return row


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.db.close)
        picks = self.farm.trading.picks
        picks.save_settings(LIMITS); picks.set_enabled(True)
        self.farm.set_setting("dyn_dynamic_bounds", "1")
        self.farm.set_setting("spot_loss_policy", "CUT_LOSSES")
        shadow.ensure_schema(self.farm)
        self.spot(NOW - 60)
        price = 44000.0
        for i in range(61):
            ts = NOW - (61 - i) * 86400
            self.farm.ex(
                "INSERT OR REPLACE INTO shadow_daily_candles "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("binanceus-usdt-daily", "BTC", ts, price, price,
                 price, price, 1.0))
            price *= math.exp(0.035 if i % 2 else -0.035)
        self.wall = [NOW]
        self.calls = []
        self.crypto = [market()]
        self.closed_page = []
        self.book_ask = 0.38

        def getter(url):
            self.calls.append(url)
            if "/tags/slug/crypto" in url:
                return {"id": "21", "slug": "crypto"}
            if "closed=any" in url:
                return self.closed_page
            if "/book?" in url:
                return {"market": "0x9", "asset_id": "1119",
                        "timestamp": str(int(self.wall[0] * 1000)),
                        "bids": [{"price": str(self.book_ask - 0.02),
                                  "size": "500"}],
                        "asks": [{"price": str(self.book_ask),
                                  "size": "500"}],
                        "min_order_size": "5", "tick_size": "0.01",
                        "neg_risk": False, "last_trade_price": "0.37"}
            if "tag_id=21" in url:
                return self.crypto
            return []

        self.lane = pm.PolymarketLane(
            self.farm, getter=getter, clock=lambda: self.wall[0],
            sleeper=lambda n: self.wall.__setitem__(
                0, self.wall[0] + n))

    def spot(self, ts, price=44000.0):
        self.farm.ex(
            "INSERT INTO spot_scans(ts,product,state,passed,price,bid,"
            "ask) VALUES(?,?,?,?,?,?,?)",
            (ts, "BTC-USD", "RANGE", 1, price, price, price))

    def cycle(self, at):
        self.wall[0] = at
        self.spot(at - 60)
        return self.lane.poll_cycle(now=at)

    def pick(self):
        return self.farm.one("SELECT * FROM dynamic_picks WHERE "
                             "lane='polymarket' ORDER BY id DESC")


class TestModel(unittest.TestCase):
    def test_parser_narrow_and_model(self):
        self.assertEqual(
            pm.parse_crypto_market("Will Bitcoin dip to $40,000 by "
                                   "December 31, 2026?")["strike"],
            40000.0)
        self.assertEqual(pm.parse_crypto_market(
            "Bitcoin above 44,000 on December 17?")["kind"], "above")
        self.assertIsNone(pm.parse_crypto_market(
            "Bitcoin Up or Down on December 16?"))
        self.assertIsNone(pm.parse_crypto_market(
            "Will Satoshi move any Bitcoin in 2026?"))
        near = pm.model_probability("touch_down", 44000, 43000, .035, 15)
        far = pm.model_probability("touch_down", 44000, 35000, .035, 15)
        self.assertGreater(near, far)
        self.assertAlmostEqual(
            pm.model_probability("above", 44000, 44000, .035, 1)
            + pm.model_probability("below", 44000, 44000, .035, 1), 1.0)


class TestPaper(Case):
    def test_trade_fill_settle_one_allowance_keeper_learning(self):
        out = self.cycle(NOW)
        self.assertEqual(len(out["paper"]["created"]), 1, out["text"])
        pick = self.pick()
        # Approved = fill attempt now on the real book in hand.
        self.assertEqual(pick["state"], "open")
        self.assertEqual(len(out["paper"]["filled"]), 1)
        # Meaningful, shown cap only -- never dust, never a
        # second balance. Under the Phase 2 sizing governor this
        # unproven lane sizes at the 0.10 floor fraction (the old
        # flat half-Kelly made it larger); the floor assertion
        # follows the approved governor policy.
        self.assertGreaterEqual(pick["dollars"], 10.0)
        self.assertLessEqual(pick["dollars"], 250.0)
        self.assertTrue(self.farm.one(
            "SELECT * FROM trade_keepers WHERE pick_id=?",
            (pick["id"],)))
        self.assertTrue(self.farm.one(
            "SELECT * FROM capital_allocations WHERE dollars>0"))
        truth = self.farm.trading.picks.money_truth(now=NOW)
        self.assertAlmostEqual(truth["committed"], pick["dollars"],
                               places=2)
        pick = self.pick()
        self.assertEqual(pick["avg_price"], 0.38)
        self.assertGreater(pick["fee"], 0)
        status = self.lane.status(now=NOW)
        self.assertTrue(status["paper_on"])
        self.assertEqual(len(status["open_trades"]), 1)
        # Closed and decided comes back by id and settles itself.
        self.closed_page = [market(
            closed=True, acceptingOrders=False,
            outcomePrices='["1", "0"]', bestBid=0.999, bestAsk=1.0,
            spread=0.001)]
        self.crypto = []
        out = self.cycle(NOW + 600)
        self.assertEqual(len(out["paper"]["settled"]), 1, out["text"])
        pick = self.pick()
        self.assertEqual(pick["state"], "settled")
        self.assertGreater(pick["pnl"], 0)
        from agent_farm.learning import learning_cycle
        learning_cycle(self.farm, NOW + 700)
        self.assertTrue(self.farm.q(
            "SELECT * FROM learning_outcomes WHERE "
            "lane='polymarket'"))
        self.assertTrue(self.farm.one(
            "SELECT * FROM dynamic_roles WHERE pick_id=? AND "
            "role='Grader'", (pick["id"],)))
        self.assertEqual(self.farm.one(
            "SELECT state FROM polymarket_signals WHERE id=?",
            (pick["external_id"],))["state"], "settled")
        # The crypto tag was resolved once and cached.
        self.assertEqual(sum("/tags/" in u for u in self.calls), 1)

    def test_edge_gone_at_fill_book_never_buys(self):
        # Gamma looked fine; the real CLOB book does not. The
        # same-cycle fill attempt refuses with numbers, $0 in.
        self.book_ask = 0.60
        out = self.cycle(NOW)
        self.assertIsNone(self.pick())
        self.assertTrue(any("no trade" in str(x)
                            for x in out["paper"]["skipped"]))

    def test_no_edge_tail_and_unknown_fee_refused_with_numbers(self):
        self.crypto = [market(bid=0.49, ask=0.50)]
        out = self.cycle(NOW)
        self.assertIsNone(self.pick())
        self.assertIn("under the 4c bar", out["paper"]["best"]["reason"])
        self.crypto = [market(
            "10", "Will Bitcoin dip to $30,000 in December?",
            bid=0.06, ask=0.07)]
        out = self.cycle(NOW + 300)
        self.assertIsNone(self.pick())
        self.assertIn("outside", self.farm.one(
            "SELECT reason FROM polymarket_candidates")["reason"])
        self.crypto = [market("11", feeSchedule={})]
        self.cycle(NOW + 600)
        self.assertIsNone(self.pick())
        self.assertIn("fee schedule unknown", self.farm.one(
            "SELECT reason FROM polymarket_candidates")["reason"])

    def test_hold_blocks_entry_and_closed_shadow_grades(self):
        self.farm.set_setting("entries_hold", "1")
        out = self.cycle(NOW)
        self.assertIsNone(self.pick())
        self.assertEqual(out["paper"]["created"], [])
        # A watched market past its end is fetched back and graded.
        self.farm.ex("UPDATE polymarket_markets SET end_ts=?",
                     (NOW - 10,))
        self.farm.ex("DELETE FROM polymarket_meta WHERE "
                     "key='last_closed_check'")
        self.closed_page = [market(
            closed=True, acceptingOrders=False,
            outcomePrices='["1", "0"]', bestBid=0.999, bestAsk=1.0,
            spread=0.001)]
        self.crypto = []
        out = self.cycle(NOW + 300)
        self.assertEqual(out["graded"], 1, out["text"])
        graded = self.farm.one("SELECT * FROM polymarket_shadow "
                               "WHERE state='graded'")
        self.assertEqual(graded["outcome"], 1.0)
        self.assertIsNotNone(graded["brier"])

    def _pending(self):
        """A real same-cycle trade put back to pending, as a crash
        between creating the pick and its fill would leave it."""
        self.cycle(NOW)
        pick = self.pick()
        self.assertEqual(pick["state"], "open")
        self.farm.ex("UPDATE dynamic_picks SET state='pending',"
                     "dollars=25.0,filled=0,remaining=NULL,"
                     "avg_price=NULL,fee=0 WHERE id=?", (pick["id"],))
        self.farm.ex("UPDATE polymarket_signals SET "
                     "state='pending_fill' WHERE id=?",
                     (pick["external_id"],))
        return self.pick()

    @staticmethod
    def _book(ask, bid, depth=500.0):
        return {"asks": [[ask, depth]], "bids": [[bid, depth]],
                "best_ask": ask, "best_bid": bid,
                "min_order_size": 5}

    def test_lingering_pending_rejudges_horizon(self):
        pick = self._pending()
        self.farm.ex("UPDATE polymarket_signals SET end_ts=? "
                     "WHERE id=?",
                     (NOW + 0.2 * 86400, pick["external_id"]))
        self.assertIsNone(self.lane._fill_pending(
            pick, self._book(0.38, 0.36), NOW, {}))
        pick = self.pick()
        self.assertEqual(pick["state"], "no_fill")
        self.assertEqual(pick["remaining"], 0)
        self.assertIn("edge", pick["reason"])  # fresh model, no window ban

    def test_lingering_pending_rejudges_spread_and_robustness(self):
        pick = self._pending()  # wide spread alone is not a ban; robustness below is
        # Back to pending: 42c still has plain edge against the
        # ~50% model, but the edge dies with volatility moved 20%,
        # which the decision gates always refused.
        self.farm.ex("UPDATE dynamic_picks SET state='pending' "
                     "WHERE id=?", (pick["id"],))
        self.assertIsNone(self.lane._fill_pending(
            self.pick(), self._book(0.42, 0.40), NOW, {}))
        pick = self.pick()
        self.assertEqual(pick["state"], "no_fill")
        self.assertIn("volatility-robustness", pick["reason"])
        self.assertIn("with volatility moved 20%", pick["reason"])

    def test_lingering_pending_good_book_fills_partially(self):
        pick = self._pending()
        filled = self.lane._fill_pending(
            pick, self._book(0.38, 0.36, depth=60.0), NOW, {})
        self.assertEqual(filled["shares"], 60)
        pick = self.pick()
        self.assertEqual(pick["state"], "open")
        self.assertEqual(pick["filled"], 60)
        self.assertEqual(pick["fee"], pm.taker_fee(60, 0.38, 0.01, 1))
        self.assertAlmostEqual(pick["dollars"],
                               60 * 0.38 + pick["fee"], places=6)
        self.assertLess(pick["dollars"], 25.0)   # rest released


if __name__ == "__main__":
    unittest.main()
