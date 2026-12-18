"""Spot and arbitrage lanes: invariants, engine, books, screens."""
from tests.proof_fixture import qualify_test_strategies
import hashlib
import json
import math
import os
import random
import tempfile
import unittest
import urllib.error
from pathlib import Path

from agent_farm import calculations as calc
from agent_farm.core import Farm
from agent_farm.spot import (ARB_BOOK, SPOT_BOOK, PacedGetter, advance,
                             classify, make_campaign)
from agent_farm.trading import PublicDataError

CFG = {"paper_money": 1000, "campaign_money": 250, "goal_pct": 3,
       "drawdown_pct": 6, "days": 7, "vault_pct": 25, "fee_pct": 0.6,
       "slippage_pct": 0.1, "margin_pct": 0.2, "max_spacing_pct": 6,
       "arb_money": 500, "loss_policy": "CUT_LOSSES"}


def candles(kind="range", n=300):
    r, x, rows = random.Random(0), 0.0, []
    for i in range(n):
        if kind == "range":
            x = 0.92 * x + r.gauss(0, 0.004); c = 100 * math.exp(x)
        elif kind == "up":
            c = 100 * 1.0015 ** i + 0.3 * math.sin(i / 3)
        else:
            c = 100 * 0.9985 ** i + 0.3 * math.sin(i / 3)
        rows.append({"ts": i * 3600, "open": c, "close": c,
                     "high": c * 1.003, "low": c * 0.997, "volume": 1000})
    return rows


def scan_row(state="RANGE", price=100.0):
    return {"price": price, "state": state, "atr_pct": 0.8,
            "detail": {"atr": 0.8, "ema20": 99.0, "ema50": 97.0,
                       "swing_high": 101.0}}


class SpotCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.farm = Farm(self.root / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.s = self.farm.spot

    def typed(self, policy="CUT_LOSSES"):
        self.s.save_settings({k: v for k, v in CFG.items()
                              if k != "loss_policy"})
        self.s.pick_loss_policy(policy)


class TestInvariants(SpotCase):
    def test_nothing_preselected(self):
        self.assertTrue(self.s.missing())
        self.assertEqual(self.s.settings()["loss_policy"], "")
        self.assertIsNone(self.s.balance()["available"])
        self.assertFalse(self.s.start_campaign("BTC-USD")["ok"])

    def test_reference_formulas_are_the_specs(self):
        # Test vectors from the build pack, not re-litigated.
        self.assertAlmostEqual(float(calc.cost_hurdle(0.006, 0.006)),
                               1.006 / 0.994 - 1, places=12)
        with self.assertRaises(ValueError):
            calc.grid_spacing(0.05, 0.01, 1.5, 0.05, 0.04)  # never clamp
        self.assertEqual(float(calc.profit_sweep(-5, 0.25)), 0)
        self.assertEqual(calc.campaign_boundary_check(
            start_equity=100, current_equity=90, high_water_mark=110,
            profit_goal_fraction=0.03, max_drawdown_fraction=0.06,
            max_high_water_drawdown_fraction=0.06, started_ms=0,
            now_ms=1, max_duration_ms=1000, regime_valid=True),
            "DRAWDOWN")  # loss limits outrank the goal

    def test_no_live_key_or_order_code(self):
        code = (Path(__file__).parent.parent / "agent_farm" /
                "spot.py").read_text()
        for banned in ("api_key", "Authorization", "private_key",
                       "method=\"POST\"", "method='POST'", "/orders"):
            self.assertNotIn(banned, code)

    def test_429_stops_that_provider(self):
        calls = []
        def getter(url):
            calls.append(url)
            raise urllib.error.HTTPError(url, 429, "slow", {}, None)
        g = PacedGetter(getter=getter, interval=0)
        with self.assertRaises(PublicDataError):
            g("https://api.kraken.com/x")
        with self.assertRaises(PublicDataError):
            g("https://api.kraken.com/y")
        self.assertEqual(len(calls), 1)  # stopped, not retried

    def test_market_states_and_cash(self):
        self.assertEqual(classify(candles("range"))["state"], "RANGE")
        self.assertEqual(classify(candles("up"))["state"], "UPTREND")
        self.assertEqual(classify(candles("down"))["state"], "DOWNTREND")
        self.assertEqual(classify(candles()[:20])["state"], "UNCLEAR")

    def test_separate_books_one_hash_chain(self):
        self.typed()
        self.s.audit("spot-scan", "a")
        self.s.audit("arbitrage-scan", "b", book=ARB_BOOK)
        rows = self.farm.q("SELECT * FROM trading_audit ORDER BY id")
        self.assertIn(SPOT_BOOK, {r["book"] for r in rows})
        self.assertIn(ARB_BOOK, {r["book"] for r in rows})
        for prev, row in zip(rows, rows[1:]):
            self.assertEqual(row["prev_hash"], prev["hash"])
            body = row["payload"]
            self.assertEqual(row["hash"], hashlib.sha256(
                ("%s|%s|%s|%s|%s|%s" % (row["prev_hash"], row["ts"],
                 row["book"], row["kind"], row["reason"], body)).encode()
            ).hexdigest())


class TestEngine(SpotCase):
    def test_grid_cycle_vault_and_fresh_scan_buyback(self):
        c = make_campaign("BTC-USD", "CYCLE_GRID", dict(CFG),
                          scan_row(), 0)
        lots = [l["money"] for l in c["lots"]]
        # Initial position is half the deployable money; adds are
        # equal and never grow -- no martingale, no parked $0.
        self.assertAlmostEqual(lots[0], sum(lots) / 2)
        self.assertEqual(len(set(lots[1:])), 1)
        self.assertLess(sum(lots), 250)              # cash reserve
        level = c["lots"][0]["level"]
        fills = advance(c, 3600, level, 100, 99)
        self.assertEqual([f["side"] for f in fills], ["buy"])
        fills = advance(c, 7200, 99, 105, 104)
        self.assertEqual([f["side"] for f in fills], ["sell"])
        self.assertGreater(c["vault"], 0)
        self.assertGreater(c["realized"], 0)
        # Price back at the level, but no fresh scan: no buy-back.
        fills = advance(c, 10800, level, 100, 99)
        self.assertEqual([f for f in fills if f["side"] == "buy"], [])
        fills = advance(c, 14400, level * 0.97, 100, 98, scan_ts=13000)
        self.assertTrue([f for f in fills if f["side"] == "buy"])

    def test_hold_suspends_cut_closes(self):
        for policy, state in (("HOLD_FOR_PROFIT", "SUSPENDED"),
                              ("CUT_LOSSES", "CLOSED")):
            c = make_campaign("BTC-USD", "CYCLE_GRID",
                              dict(CFG, loss_policy=policy), scan_row(), 0)
            advance(c, 3600, 90, 100, 91)      # all lots fill, falling
            fills = advance(c, 7200, 80, 82, 81)
            self.assertEqual(c["state"], state, policy)
            if policy == "HOLD_FOR_PROFIT":
                self.assertTrue(any(l["qty"] > 0 for l in c["lots"]))
                self.assertEqual([f for f in fills
                                  if f["side"] == "sell"], [])
                self.assertIn("unrealised loss", c["close_reason"])
            else:
                self.assertLess(c["realized"], 0)

    def test_trend_pullback_partial_and_ratchet(self):
        c = make_campaign("ETH-USD", "TREND_PULLBACK", dict(CFG),
                          scan_row("UPTREND"), 0)
        entry = c["params"]["entry_limit"]
        fills = advance(c, 3600, entry, 100, 100)
        self.assertEqual([f["side"] for f in fills], ["buy"])
        fills = advance(c, 7200, 102.1, 104, 103.8)
        self.assertTrue(any("partial" in f["reason"] for f in fills))
        trail = c["params"]["trail"]
        advance(c, 10800, 102.2, 103.5, 103)        # wider move, lower peak
        self.assertGreaterEqual(c["params"]["trail"], trail)  # ratchet
        advance(c, 14400, 90, 100, 95)
        self.assertEqual(c["state"], "CLOSED")

    def test_risk_refuses_stale_and_downtrend(self):
        self.typed()
        import time
        now = time.time()
        for product, state, passed, ts, reasons in (
                ("ADA-USD", "DOWNTREND", 0, now, "downtrend: cash"),
                ("BTC-USD", "RANGE", 1, now - 9999, "passes")):
            self.farm.ex(
                "INSERT INTO spot_scans(ts,product,state,passed,price,bid,"
                "ask,spread_pct,volume_usd,atr_pct,spacing_pct,grid_ok,"
                "score,reasons,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, product, state, passed, 100, 99.9, 100.1, 0.2,
                 5e6, 0.8, 1.5, 1, 0.5, reasons,
                 json.dumps(scan_row()["detail"])))
        # Latest scan is ADA's timestamp; BTC is not in it, so refused.
        self.assertIn("cash", self.s.start_campaign("ADA-USD", now)["reason"])
        self.assertFalse(self.s.start_campaign("BTC-USD", now)["ok"])
        self.assertEqual(self.s.campaigns(), [])

    def test_arbitrage_depth_fees_and_separate_money(self):
        self.typed()
        def getter(url):
            if "kraken" in url:
                return {"error": [], "result": {"X": {
                    "bids": [["103", "2", 0], ["102", "5", 0]],
                    "asks": [["104", "2", 0]]}}}
            return {"bids": [["99", "5", 1]], "asks": [["100", "1", 1],
                                                       ["100.5", "5", 1]]}
        self.s.get = PacedGetter(getter=getter, interval=0)
        rows = self.s.arbitrage_scan(now=123456)
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(r["executable"] for r in rows))  # 3% gap
        self.assertTrue(all(r["buy_vwap"] > 100 for r in rows))  # depth
        self.assertEqual(self.s.balance()["available"], 1000)  # untouched
        self.assertTrue(self.farm.q(
            "SELECT * FROM arb_scans WHERE book=?", (ARB_BOOK,)))

    def test_backtest_no_lookahead_shape(self):
        self.typed()
        import time
        now = int(time.time() // 3600 * 3600)
        for coin in ("BTC", "ETH"):
            rows = candles("range", 44 * 24)
            self.s._save_candles(coin + "-USD",
                                 [[now - (len(rows) - i) * 3600, r["low"],
                                   r["high"], r["open"], r["close"], 5000]
                                  for i, r in enumerate(rows)])
        s = self.s.backtest(days=30, now=now, download=False)
        self.assertGreater(s["candles"], 2000)
        self.assertIn("not proof of an edge", s["text"])
        for r in s["results"]:
            self.assertGreaterEqual(r["started"], now - 31 * 86400)


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class TestSpotWindow(SpotCase):
    def test_coins_screen_blank_unpicked_live_disabled(self):
        from PySide6.QtWidgets import QApplication, QPushButton
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        w = Window(self.farm)
        w.resize(1366, 768); w.show(); app.processEvents()
        w._show_trading("coins"); app.processEvents()
        self.assertTrue(all(f.text() == "" for f in w.spot_fields.values()))
        self.assertIn("not picked", w.spot_policy.text())
        self.assertEqual(w.scan_table.currentRow(), -1)
        live = [b for b in w.findChildren(QPushButton)
                if b.text().startswith("Real Trading Is Off")]
        self.assertTrue(live and not live[0].isEnabled())
        labels = [w.trading_tabs.tabText(i)
                  for i in range(w.trading_tabs.count())]
        self.assertIn("Coins", labels); self.assertIn("Price Gaps", labels)
        for b in w.findChildren(QPushButton):
            self.assertNotIn("&", b.text())
        w.close()


if __name__ == "__main__":
    unittest.main()
