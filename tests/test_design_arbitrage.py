"""Automated price gaps: real books mocked, venue fees, no forced trades.

The lane used to exist only as a manual check the automated cycle
never called. These tests pin the cycle the minute can call: a
bounded saved rotation, each place's own taker fee (the typed fee
is set to zero here to prove it never touches this lane), depth
walked at the final size, slippage and margin counted in dollars,
a saved row even when nothing clears, both fake legs only when a
gap truly clears, and one place failing never killing the others.
No network: every book below is a mock.
"""
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from agent_farm.core import Farm
from agent_farm.spot import ARB_BOOK, COINS, PacedGetter

NOW = datetime(2026, 12, 16, 17, 0, tzinfo=timezone.utc).timestamp()
DEEP = 10.0
# Coinbase 0.90% taker, Kraken 0.80% (fees.py starting tiers).
CB_FEE, KR_FEE = 0.009, 0.008


def book(bid, ask, qty=DEEP):
    return ([(bid, qty)], [(ask, qty)])


BAD = book(80, 120)          # a place that answered, offering nothing


def venue_of(url):
    for key, name in (("coinbase", "Coinbase"), ("kraken", "Kraken"),
                      ("binance.us", "Binance.US"),
                      ("bitstamp", "Bitstamp")):
        if key in url:
            return name
    raise AssertionError(url)


def coin_of(url):
    up = url.upper()
    if "XBT" in up:
        return "BTC"
    if "XDG" in up:
        return "DOGE"
    for coin, _pair in COINS:
        if coin in up:
            return coin
    raise AssertionError(url)


class ArbCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.farm = Farm(self.root / "data")
        self.s = self.farm.spot
        self.calls = []
        self.books = {}       # (venue, coin) -> (bids, asks)
        self.failures = {}    # (venue, coin or "*") -> exception
        self.s.save_settings(
            {"paper_money": 1000, "arb_money": 500, "margin_pct": 0.2,
             "slippage_pct": 0.1, "vault_pct": 25, "fee_pct": 0})
        self.s.get = PacedGetter(getter=self._getter, interval=0)

    def _getter(self, url):
        self.calls.append(url)
        venue, coin = venue_of(url), coin_of(url)
        failure = (self.failures.get((venue, coin))
                   or self.failures.get((venue, "*")))
        if failure is not None:
            raise failure
        bids, asks = self.books.get((venue, coin), book(99, 100))
        shape = {"bids": [[str(p), str(q), 0] for p, q in bids],
                 "asks": [[str(p), str(q), 0] for p, q in asks]}
        if venue == "Kraken":
            return {"error": [], "result": {"X": shape}}
        return shape

    def gap(self, coin="BTC", bid=105):
        """Buy Coinbase at 100, sell Kraken at ``bid``; others useless."""
        self.books[("Coinbase", coin)] = book(99, 100)
        self.books[("Kraken", coin)] = book(bid, bid + 1)
        self.books[("Binance.US", coin)] = BAD
        self.books[("Bitstamp", coin)] = BAD

    def rows(self, table):
        return self.farm.q("SELECT * FROM %s ORDER BY id" % table)


class TestNoGap(ArbCase):
    def test_exact_net_after_venue_fees_and_nothing_forced(self):
        self.gap(bid=101)     # 1% headline gap, 1.7% of venue fees
        out = self.s.arbitrage_cycle(now=NOW)
        self.assertTrue(out["ran"])
        self.assertEqual(out["checked"], 2)
        self.assertEqual(out["requests"], 8)
        self.assertEqual(out["trades"], [])
        self.assertEqual(self.rows("arb_trades"), [])
        best = out["best"]
        self.assertEqual(best["product"], "BTC-USD")
        self.assertEqual(best["direction"], "buy Coinbase, sell Kraken")
        self.assertFalse(best["executable"])
        # Half the $500 pot is cash; the slippage allowance is inside
        # it, so the walked buy cost is 250 / 1.001 exactly.
        qty = (250 / 1.001) / (100 * (1 + CB_FEE))
        buy_cost = qty * 100 * (1 + CB_FEE)
        proceeds = qty * 101 * (1 - KR_FEE)
        self.assertAlmostEqual(best["quantity"], qty, places=9)
        self.assertAlmostEqual(best["buy_cost"], buy_cost, places=9)
        self.assertAlmostEqual(best["sell_proceeds"], proceeds, places=9)
        self.assertAlmostEqual(best["net"], proceeds - buy_cost, places=9)
        self.assertLess(best["net"], 0)
        self.assertAlmostEqual(best["slippage_allowance"],
                               0.001 * (buy_cost + proceeds), places=9)
        self.assertAlmostEqual(best["safety_margin"], 0.002 * buy_cost,
                               places=9)
        # Each leg's own published fee, never the typed zero.
        self.assertAlmostEqual(best["buy_fee_rate"], CB_FEE, places=12)
        self.assertAlmostEqual(best["sell_fee_rate"], KR_FEE, places=12)
        self.assertIn("coinbase-advanced-intro", best["buy_fee_preset"])
        self.assertIn("kraken-pro-tier1", best["sell_fee_preset"])
        # The ordinary result is still saved, coin by coin, exactly.
        saved = self.rows("arb_scans")
        self.assertEqual([r["product"] for r in saved],
                         ["BTC-USD", "ETH-USD"])
        self.assertTrue(all(r["book"] == ARB_BOOK for r in saved))
        self.assertAlmostEqual(saved[0]["net"], best["net"], places=9)
        self.assertIn("Nothing cleared, so no fake trade was forced",
                      out["text"])
        # Binance.US is asked for dollars, never a stablecoin.
        binance = [u for u in self.calls if "binance.us" in u]
        self.assertTrue(binance)
        self.assertTrue(all("USD&" in u and "USDT" not in u
                            for u in binance))


class TestClearingGap(ArbCase):
    def test_simultaneous_legs_grading_money_and_idempotence(self):
        self.gap(bid=105)
        out = self.s.arbitrage_cycle(now=NOW)
        self.assertEqual(len(out["trades"]), 1, out["text"])
        trade = out["trades"][0]
        qty = (250 / 1.001) / (100 * (1 + CB_FEE))
        buy_cost = qty * 100 * (1 + CB_FEE)
        proceeds = qty * 105 * (1 - KR_FEE)
        slippage = 0.001 * (buy_cost + proceeds)
        realized = proceeds - buy_cost - slippage
        self.assertGreater(realized, trade["safety_margin"])
        self.assertAlmostEqual(trade["net_after_fees"],
                               proceeds - buy_cost, places=9)
        self.assertAlmostEqual(trade["net"], realized, places=9)
        # 2026-12-17: the 25% in settings was code-written, never
        # chosen, so future sweeps are paused and nothing locks.
        self.assertEqual(trade["vault_sweep"], 0.0)
        self.assertEqual((trade["state"], trade["grade"]),
                         ("COMPLETED", "win"))
        legs = self.rows("arb_legs")
        self.assertEqual([l["side"] for l in legs], ["buy", "sell"])
        self.assertEqual({l["ts"] for l in legs}, {NOW})
        self.assertEqual([l["venue"] for l in legs],
                         ["Coinbase", "Kraken"])
        self.assertAlmostEqual(legs[0]["quantity"], legs[1]["quantity"],
                               places=12)
        self.assertAlmostEqual(legs[0]["price"], 100.1, places=9)
        self.assertAlmostEqual(legs[1]["price"], 105 * 0.999, places=9)
        # The realized net is exactly the two legs' dollars.
        self.assertAlmostEqual(legs[1]["amount"] - legs[0]["amount"],
                               realized, places=9)
        self.assertLessEqual(legs[0]["amount"], 250 + 1e-9)
        balance = self.s.arbitrage_balance()
        self.assertAlmostEqual(balance["realized"], realized, places=6)
        self.assertEqual(balance["vault"], 0.0)
        self.assertAlmostEqual(balance["working"],
                               500 + realized, places=6)
        self.assertEqual(balance["trades"], 1)
        self.assertEqual(self.s.balance()["available"], 1000)  # spot
        # The same check again trades nothing and saves no duplicate.
        self.farm.set_setting("spot_arb_rotation", "0")
        again = self.s.arbitrage_cycle(now=NOW)
        self.assertEqual(again["trades"], [])
        self.assertTrue(any("already traded" in x
                            for x in again["skipped"]))
        self.assertEqual(len(self.rows("arb_trades")), 1)
        self.assertEqual(len(self.rows("arb_legs")), 2)
        self.assertEqual(len(self.rows("arb_scans")), 2)

    def test_two_clearing_coins_never_spend_the_same_dollars(self):
        self.gap("BTC")
        self.gap("ETH")
        out = self.s.arbitrage_cycle(now=NOW)
        self.assertEqual(sum(r["executable"] for r in out["rows"]), 2)
        self.assertEqual(len(out["trades"]), 1, out["text"])
        self.assertLessEqual(sum(t["buy_cost"] for t in out["trades"]),
                             250 + 1e-9)
        self.assertTrue(any("not spent twice" in x
                            for x in out["skipped"]))

    def test_a_smaller_size_that_clears_is_not_erased_by_depth(self):
        self.gap(bid=105)
        self.books[("Coinbase", "BTC")] = (
            [(99, DEEP)], [(100, 0.5), (110, DEEP)])
        out = self.s.arbitrage_cycle(now=NOW)
        self.assertEqual(len(out["trades"]), 1, out["text"])
        self.assertAlmostEqual(out["trades"][0]["quantity"], 0.5,
                               places=12)
        self.assertGreater(out["trades"][0]["net"], 0)

    def test_manual_check_still_buys_nothing(self):
        self.gap(bid=105)
        rows = self.s.arbitrage_scan(now=NOW)
        self.assertEqual(len(rows), 10)
        self.assertTrue(next(r for r in rows
                             if r["product"] == "BTC-USD")["executable"])
        self.assertEqual(self.rows("arb_trades"), [])


class TestCycleBounds(ArbCase):
    def test_rotation_is_bounded_saved_and_covers_all_ten(self):
        seen = []
        for i in range(5):
            out = self.s.arbitrage_cycle(now=NOW + i * 60)
            self.assertEqual(out["checked"], 2)
            self.assertEqual(out["requests"], 8)
            seen += out["coins"]
        self.assertEqual(seen, [c + "-USD" for c, _p in COINS])
        self.assertEqual(out["rotation"], 0)
        self.assertEqual(self.farm.get_setting("spot_arb_rotation"), "0")
        self.assertEqual(len(self.rows("arb_scans")), 10)

    def test_deadline_starts_no_fetch_it_would_blow(self):
        self.s._monotonic = lambda: 1000.0
        out = self.s.arbitrage_cycle(now=NOW, deadline=1005.0)
        self.assertFalse(out["ran"])
        self.assertEqual((out["checked"], out["requests"]), (0, 0))
        self.assertEqual(self.calls, [])
        self.assertEqual(out["rotation"], 0)

    def test_unfinished_coin_leads_the_next_call(self):
        checks = iter([0.0] * 4 + [100.0] * 10)
        self.s._monotonic = lambda: next(checks)
        out = self.s.arbitrage_cycle(now=NOW, deadline=50.0)
        self.assertEqual(out["coins"], ["BTC-USD"])
        self.assertEqual(out["rotation"], 1)
        self.assertIn("leads next time", out["text"])
        self.s._monotonic = lambda: 0.0
        self.assertEqual(
            self.s.arbitrage_cycle(now=NOW + 60)["coins"][0], "ETH-USD")

    def test_bitstamp_drops_out_at_its_no_new_positions_day(self):
        later = datetime(2027, 2, 2, tzinfo=timezone.utc).timestamp()
        out = self.s.arbitrage_cycle(now=later)
        self.assertEqual(out["checked"], 2)
        self.assertFalse([u for u in self.calls if "bitstamp" in u])
        self.assertTrue(any("Bitstamp skipped" in e
                            for e in out["errors"]))


class TestFailuresAndStop(ArbCase):
    def test_one_place_429_and_another_failing_kill_nothing(self):
        self.failures[("Binance.US", "*")] = urllib.error.HTTPError(
            "https://api.binance.us/x", 429, "slow", {}, None)
        self.failures[("Bitstamp", "BTC")] = urllib.error.URLError("down")
        out = self.s.arbitrage_cycle(now=NOW)
        self.assertEqual(out["checked"], 2, out["text"])
        self.assertEqual(out["requests"], 7)
        # The 429 place was asked once, never retried for the next coin.
        self.assertEqual(len([u for u in self.calls
                              if "binance.us" in u]), 1)
        self.assertEqual(len([e for e in out["errors"] if "429" in e]), 1)
        btc = out["rows"][0]
        self.assertEqual(btc["venues_checked"], ["Coinbase", "Kraken"])
        self.assertEqual(len(self.rows("arb_scans")), 2)

    def test_emergency_stop_blocks_scan_and_trade(self):
        self.gap(bid=105)
        self.farm.set_setting("trading_stopped", "1")
        out = self.s.arbitrage_cycle(now=NOW)
        self.assertTrue(out["stopped"])
        self.assertFalse(out["ran"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows("arb_scans"), [])
        self.assertEqual(self.rows("arb_trades"), [])
        with self.assertRaises(ValueError):
            self.s.arbitrage_scan(now=NOW)


if __name__ == "__main__":
    unittest.main()
