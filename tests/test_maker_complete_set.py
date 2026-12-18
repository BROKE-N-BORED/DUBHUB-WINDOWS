"""Complete sets beyond one exchange, the cross-platform scan,
the read-only PredictIt feed, and paper market making.

Pure functions are tested pure; the one test that needs a Farm
hands polymarket_pair_plan a real tempdir Farm to prove the
signature the lanes will use.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import complete_set, maker, predictit
from agent_farm.core import Farm
from agent_farm.trading import taker_fee as kalshi_fee

NOW = 1797468000.0


def kalshi_fee_fn(price, qty):
    return kalshi_fee(qty, price)


class PlanPair(unittest.TestCase):
    def test_clears_with_depth_and_fees(self):
        plan = complete_set.plan_pair(
            [[0.40, 10]], [[0.50, 10]], kalshi_fee_fn, budget=100.0)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["quantity"], 10)
        self.assertGreater(plan["yes_fee"], 0)
        self.assertGreater(plan["no_fee"], 0)
        self.assertLess(plan["total"], plan["quantity"])
        self.assertGreater(plan["net"], 0)
        self.assertAlmostEqual(plan["yes_vwap"], 0.40)
        self.assertAlmostEqual(plan["no_vwap"], 0.50)

    def test_walks_levels_not_just_top(self):
        plan = complete_set.plan_pair(
            [[0.40, 4], [0.44, 10]], [[0.50, 20]],
            kalshi_fee_fn, budget=100.0)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["quantity"], 14)   # thinner side's depth
        self.assertEqual(plan["yes_levels"], [[0.40, 4.0], [0.44, 10.0]])
        self.assertAlmostEqual(plan["yes_vwap"],
                               (4 * 0.40 + 10 * 0.44) / 14)

    def test_refuses_when_fees_eat_the_gap(self):
        # Asks sum to 98c; the two real fees push the pair over $1.
        self.assertIsNone(complete_set.plan_pair(
            [[0.48, 10]], [[0.50, 10]], kalshi_fee_fn, budget=1000.0))

    def test_refuses_one_sided_and_thin_books(self):
        self.assertIsNone(complete_set.plan_pair(
            [[0.40, 10]], [], kalshi_fee_fn, budget=100.0))
        self.assertIsNone(complete_set.plan_pair(
            [], [[0.50, 10]], kalshi_fee_fn, budget=100.0))
        self.assertIsNone(complete_set.plan_pair(
            [[0.40, 0.5]], [[0.50, 10]], kalshi_fee_fn, budget=100.0))

    def test_whole_pairs_only_and_budget_caps(self):
        plan = complete_set.plan_pair(
            [[0.40, 100]], [[0.50, 100]], kalshi_fee_fn, budget=25.0)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["quantity"], int(plan["quantity"]))
        self.assertLessEqual(plan["total"], 25.0)

    def test_unknown_fee_refuses(self):
        self.assertIsNone(complete_set.plan_pair(
            [[0.40, 10]], [[0.50, 10]],
            lambda price, qty: None, budget=100.0))


class PolymarketPairPlan(unittest.TestCase):
    BOOK_Y = {"asks": [[0.40, 10]]}
    BOOK_N = {"asks": [[0.50, 10]]}

    def test_fee_unknown_is_watch_only(self):
        plan, reason = complete_set.polymarket_pair_plan(
            None, {"fee_rate": None, "fee_exponent": None},
            self.BOOK_Y, self.BOOK_N, budget=100.0)
        self.assertIsNone(plan)
        self.assertEqual(reason, "fee unknown: watch only")

    def test_unverified_exponent_is_watch_only(self):
        plan, reason = complete_set.polymarket_pair_plan(
            None, {"fee_rate": 0.05, "fee_exponent": 2},
            self.BOOK_Y, self.BOOK_N, budget=100.0)
        self.assertIsNone(plan)
        self.assertEqual(reason, "fee unknown: watch only")

    def test_known_schedule_plans_with_real_farm(self):
        with tempfile.TemporaryDirectory() as tmp:
            farm = Farm(Path(tmp) / "data")
            plan, _reason = complete_set.polymarket_pair_plan(
                farm, {"fee_rate": 0.05, "fee_exponent": 1},
                self.BOOK_Y, self.BOOK_N, budget=100.0)
        self.assertIsNotNone(plan)
        self.assertGreater(plan["fees"], 0)
        self.assertGreater(plan["net"], 0)


class Equivalence(unittest.TestCase):
    META = {"asset": "BTC", "threshold": 100000, "settle_ts": NOW,
            "source_class": "CF Benchmarks BRTI",
            "question": "BTC above 100000?"}

    def test_bitcoin_sources_differ(self):
        other = dict(self.META, source_class="Chainlink")
        ok, reason = complete_set.equivalence(self.META, other)
        self.assertFalse(ok)
        self.assertIn("CF Benchmarks BRTI", reason)
        self.assertIn("Chainlink", reason)

    def test_identical_meta_is_equivalent(self):
        ok, _reason = complete_set.equivalence(self.META,
                                               dict(self.META))
        self.assertTrue(ok)

    def test_different_threshold_refused(self):
        ok, reason = complete_set.equivalence(
            self.META, dict(self.META, threshold=99000))
        self.assertFalse(ok)
        self.assertIn("threshold", reason)

    def test_missing_fields_default_false(self):
        ok, _ = complete_set.equivalence(self.META, {"asset": "BTC"})
        self.assertFalse(ok)
        ok, _ = complete_set.equivalence({}, {})
        self.assertFalse(ok)


def _obs(platform, yes_ask, no_ask, **kw):
    base = {"platform": platform, "market_key": platform + "-1",
            "asset": "BTC", "threshold": 100000, "settle_ts": NOW,
            "source_class": "shared index", "yes_ask": yes_ask,
            "no_ask": no_ask, "yes_bid": None, "no_bid": None,
            "fee_known": True, "ts": NOW}
    base.update(kw)
    return base


class CrossPlatformScan(unittest.TestCase):
    def test_equivalent_pair_with_real_gap_trades(self):
        kalshi = _obs("kalshi", 0.40, 0.55)
        poly = _obs("polymarket", 0.55, 0.48,
                    fee_rate=0.05, fee_exponent=1)
        results = complete_set.cross_platform_scan([kalshi, poly])
        trades = [r for r in results if r["kind"] == "trade"]
        self.assertEqual(len(trades), 1, results)
        trade = trades[0]
        self.assertGreater(trade["expected_net"], 0)
        legs = {(l["platform"], l["side"]) for l in trade["legs"]}
        self.assertEqual(legs, {("kalshi", "yes"),
                                ("polymarket", "no")})
        # Expected net is $1 less both asks and both legs' fees.
        fees = sum(l["fee"] for l in trade["legs"])
        self.assertAlmostEqual(trade["expected_net"],
                               1 - 0.40 - 0.48 - fees, places=9)

    def test_mid_only_quotes_never_trade(self):
        kalshi = _obs("kalshi", None, None,
                      yes_bid=0.39, no_bid=0.54)
        poly = _obs("polymarket", None, None,
                    yes_bid=0.54, no_bid=0.47,
                    fee_rate=0.05, fee_exponent=1)
        results = complete_set.cross_platform_scan([kalshi, poly])
        self.assertTrue(results)
        self.assertTrue(all(r["kind"] == "watch" for r in results))

    def test_predictit_is_watch_only(self):
        kalshi = _obs("kalshi", 0.40, 0.55)
        pred = _obs("predictit", 0.30, 0.40, fee_known=False)
        results = complete_set.cross_platform_scan([kalshi, pred])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["kind"], "watch")
        self.assertIn("fee unknown", results[0]["reason"])

    def test_non_equivalent_sources_watch_with_reason(self):
        kalshi = _obs("kalshi", 0.40, 0.55,
                      source_class="CF Benchmarks BRTI")
        poly = _obs("polymarket", 0.55, 0.48,
                    source_class="Chainlink",
                    fee_rate=0.05, fee_exponent=1)
        results = complete_set.cross_platform_scan([kalshi, poly])
        self.assertEqual(results[0]["kind"], "watch")
        self.assertIn("CF Benchmarks BRTI", results[0]["reason"])
        self.assertIn("Chainlink", results[0]["reason"])

    def test_gap_that_fails_fees_is_watch(self):
        kalshi = _obs("kalshi", 0.49, 0.55)
        poly = _obs("polymarket", 0.55, 0.50,
                    fee_rate=0.05, fee_exponent=1)
        results = complete_set.cross_platform_scan([kalshi, poly])
        self.assertTrue(all(r["kind"] == "watch" for r in results))


SAMPLE_FEED = {
    "markets": [{
        "id": 8152, "name": "Who will win the nomination?",
        "shortName": "Nominee?", "status": "Open",
        "timeStamp": "2026-12-18T14:00:00Z",
        "contracts": [{
            "id": 31930, "name": "Candidate A", "shortName": "A",
            "status": "Open", "dateEnd": "NA",
            "lastTradePrice": 0.25, "bestBuyYesCost": 0.26,
            "bestBuyNoCost": 0.75, "bestSellYesCost": 0.25,
            "bestSellNoCost": 0.74, "lastClosePrice": 0.25}]}]}


class PredictItFeed(unittest.TestCase):
    def test_parse_live_shape(self):
        markets = predictit.parse_markets(SAMPLE_FEED)
        self.assertEqual(len(markets), 1)
        contract = markets[0]["contracts"][0]
        self.assertEqual(contract["last_price"], 0.25)
        self.assertEqual(contract["best_buy_yes"], 0.26)
        self.assertEqual(contract["best_sell_yes"], 0.25)

    def test_observations_are_watch_only_by_construction(self):
        obs = predictit.observations(SAMPLE_FEED)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["platform"], "predictit")
        self.assertEqual(obs[0]["yes_ask"], 0.26)
        self.assertEqual(obs[0]["no_ask"], 0.75)
        self.assertEqual(obs[0]["yes_bid"], 0.25)
        self.assertFalse(obs[0]["fee_known"])

    def test_client_uses_injected_getter_and_deadline(self):
        calls = []
        client = predictit.PredictItClient(
            getter=lambda url: calls.append(url) or SAMPLE_FEED,
            clock=lambda: 100.0)
        markets = client.fetch_all(deadline_ts=200.0)
        self.assertEqual(len(markets), 1)
        self.assertEqual(calls, [predictit.ALL_URL])
        with self.assertRaises(TimeoutError):
            client.fetch_all(deadline_ts=50.0)
        self.assertEqual(len(calls), 1)   # deadline: no request made


class MakerPricing(unittest.TestCase):
    BOOK = {"bids": [[0.40, 30]], "asks": [[0.50, 10]]}

    def test_microprice_weights_by_other_side_size(self):
        # Heavy bid side pulls the price toward the ask.
        self.assertAlmostEqual(maker.microprice(self.BOOK),
                               (0.50 * 30 + 0.40 * 10) / 40)
        even = {"bids": [[0.40, 10]], "asks": [[0.50, 10]]}
        self.assertAlmostEqual(maker.microprice(even), 0.45)

    def test_microprice_none_on_empty_or_one_sided(self):
        self.assertIsNone(maker.microprice({"bids": [], "asks": []}))
        self.assertIsNone(maker.microprice(
            {"bids": [[0.40, 5]], "asks": []}))

    def test_fair_value_clamps_flow_nudge(self):
        self.assertAlmostEqual(
            maker.fair_value(self.BOOK, flow_ewma=0.5),
            maker.microprice(self.BOOK) + 0.02)
        self.assertAlmostEqual(
            maker.fair_value(self.BOOK, flow_ewma=-0.5),
            maker.microprice(self.BOOK) - 0.02)
        self.assertIsNone(maker.fair_value({"bids": [], "asks": []}))

    def test_long_inventory_lowers_both_quotes(self):
        flat = maker.as_quotes(0.50, 0, 100, 450, 900)
        long = maker.as_quotes(0.50, 50, 100, 450, 900)
        self.assertFalse(flat["pulled"])
        self.assertLess(long["bid"], flat["bid"])
        self.assertLess(long["ask"], flat["ask"])
        short = maker.as_quotes(0.50, -50, 100, 450, 900)
        self.assertGreater(short["bid"], flat["bid"])
        self.assertGreater(short["ask"], flat["ask"])

    def test_toxicity_widens_spread(self):
        calm = maker.as_quotes(0.50, 0, 100, 450, 900, toxicity=0.0)
        toxic = maker.as_quotes(0.50, 0, 100, 450, 900, toxicity=1.0)
        self.assertAlmostEqual(
            (toxic["ask"] - toxic["bid"])
            - (calm["ask"] - calm["bid"]), 0.06, places=6)

    def test_pull_rules(self):
        self.assertTrue(maker.as_quotes(0.5, 0, 100, 10, 900)["pulled"])
        self.assertTrue(maker.as_quotes(0.5, 0, 100, 60, 900)["pulled"])
        self.assertTrue(maker.as_quotes(None, 0, 100, 450, 900)["pulled"])
        self.assertFalse(maker.as_quotes(0.5, 0, 100, 450, 900)["pulled"])
        reasons = maker.as_quotes(0.5, 0, 100, 60, 900)["reasons"]
        self.assertTrue(any("final minute" in r for r in reasons))

    def test_sizes_taper_near_cap_on_adding_side(self):
        near = maker.as_quotes(0.50, 90, 100, 450, 900, base_size=10)
        self.assertEqual(near["bid_size"], 1)    # long: buying tapers
        self.assertEqual(near["ask_size"], 10)   # selling stays full
        near_short = maker.as_quotes(0.50, -90, 100, 450, 900,
                                     base_size=10)
        self.assertEqual(near_short["ask_size"], 1)
        self.assertEqual(near_short["bid_size"], 10)

    def test_update_toxicity(self):
        self.assertAlmostEqual(maker.update_toxicity(0.0, 0.05), 0.2)
        self.assertEqual(maker.update_toxicity(0.0, -0.05), 0.0)
        self.assertEqual(maker.update_toxicity(0.05, 0.05), 1.0)


class MakerFills(unittest.TestCase):
    QUOTE = {"bid": 0.45, "ask": 0.55, "bid_size": 10, "ask_size": 10,
             "pulled": False, "ts": 100.0}

    def test_bid_fills_on_print_through_it_only(self):
        tape = [{"ts": 101, "price": 0.46, "qty": 5},   # above: no
                {"ts": 102, "price": 0.44, "qty": 4}]   # through: yes
        fills = maker.fills_from_tape(self.QUOTE, tape)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["qty"], 4)
        self.assertEqual(fills[0]["price"], 0.45)
        self.assertEqual(fills[0]["basis"], "trade print")

    def test_ask_fills_and_size_caps(self):
        tape = [{"ts": 101, "price": 0.60, "qty": 25}]
        fills = maker.fills_from_tape(self.QUOTE, tape)
        self.assertEqual([(f["side"], f["qty"]) for f in fills],
                         [("ask", 10)])

    def test_prints_before_the_quote_do_not_fill(self):
        tape = [{"ts": 99, "price": 0.40, "qty": 5}]
        self.assertEqual(maker.fills_from_tape(self.QUOTE, tape), [])

    def test_empty_tape_no_fills(self):
        self.assertEqual(maker.fills_from_tape(self.QUOTE, []), [])
        self.assertEqual(maker.fills_from_book_cross(self.QUOTE, []), [])

    def test_book_cross_needs_depth(self):
        thin = [{"bids": [], "asks": [[0.44, 3]]}]
        fills = maker.fills_from_book_cross(self.QUOTE, thin)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["qty"], 3)   # partial: depth only
        self.assertEqual(fills[0]["basis"], "book cross")
        no_cross = [{"bids": [], "asks": [[0.46, 100]]}]
        self.assertEqual(maker.fills_from_book_cross(
            self.QUOTE, no_cross), [])

    def test_pulled_quote_never_fills(self):
        pulled = dict(self.QUOTE, pulled=True)
        tape = [{"ts": 101, "price": 0.40, "qty": 5}]
        self.assertEqual(maker.fills_from_tape(pulled, tape), [])


class MakerSettlement(unittest.TestCase):
    def test_position_and_settle_both_results(self):
        fills = [{"side": "bid", "qty": 10, "price": 0.40},
                 {"side": "bid", "contract": "no", "qty": 10,
                  "price": 0.50}]
        pos = maker.position_net(fills)
        self.assertEqual(pos, {"qty_yes": 10, "qty_no": 10,
                               "cost": 9.0})
        self.assertEqual(maker.settle_value(pos, "yes"), 1.0)
        self.assertEqual(maker.settle_value(pos, "no"), 1.0)

    def test_directional_settle(self):
        pos = maker.position_net(
            [{"side": "bid", "qty": 10, "price": 0.40}])
        self.assertEqual(maker.settle_value(pos, "yes"), 6.0)
        self.assertEqual(maker.settle_value(pos, "no"), -4.0)

    def test_sell_reduces_position_and_cost(self):
        pos = maker.position_net(
            [{"side": "bid", "qty": 10, "price": 0.40},
             {"side": "ask", "qty": 4, "price": 0.55}])
        self.assertEqual(pos["qty_yes"], 6)
        self.assertAlmostEqual(pos["cost"], 4.0 - 2.2)

    def test_unknown_result_settles_nothing(self):
        pos = {"qty_yes": 10, "qty_no": 0, "cost": 4.0}
        self.assertIsNone(maker.settle_value(pos, "unknown"))


if __name__ == "__main__":
    unittest.main()
