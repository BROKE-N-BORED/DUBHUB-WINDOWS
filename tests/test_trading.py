"""Trading hive tests: mocked public feeds, real paper loop and grading."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Coordinator, Farm, approve
from agent_farm.trading import TradingHive, iso, taker_fee


def market(ticker, close, result="", target=64000.0):
    return {"ticker": ticker, "event_ticker": ticker,
            "open_time": iso(close - 900), "close_time": iso(close),
            "floor_strike": target, "status": "settled" if result else "open",
            "result": result, "expiration_value": 65100.0 if result else None,
            "settlement_ts": iso(close + 60) if result else None,
            "volume_fp": 1000, "yes_bid_dollars": "0.38",
            "yes_ask_dollars": "0.40", "no_bid_dollars": "0.58",
            "no_ask_dollars": "0.61", "last_price_dollars": "0.39"}


class FakeKalshi:
    def __init__(self, now):
        self.now = now
        self.live = market("KXBTC15M-LIVE", now + 600)
        self.settled = [market("KXBTC15M-%03d" % i, now - 900 * (i + 1),
                               "yes" if i % 2 else "no") for i in range(40)]
        # Yes ask 40c from the No bid, No ask 61c from the Yes bid.
        self.book = {"orderbook_fp": {
            "yes_dollars": [["0.3900", "1000"]],
            "no_dollars": [["0.6000", "1000"]]}}

    def orderbook(self, ticker, depth=50):
        return self.book

    def open_market(self, now=None):
        return self.live

    def markets(self, status, limit=100, cursor=""):
        return {"markets": self.settled[:limit] if status == "settled" else []}

    def settled_pages(self, max_windows=None, min_close_ts=None):
        rows = self.settled[:max_windows] if max_windows else self.settled
        yield rows[:20]
        if rows[20:]:
            yield rows[20:]


def feed_getter(url):
    now = time.time()
    if "coinbase" in url:
        return {"price": "65000", "time": iso(now)}
    if "kraken" in url:
        return {"error": [], "result": {"XXBTZUSD": {"c": ["65010"]}}}
    return {"last": "64990", "timestamp": str(int(now))}


class TradingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.farm = Farm(self.root / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.now = time.time()
        self.client = FakeKalshi(self.now)
        self.t = TradingHive(self.farm, self.client, feed_getter)
        self.farm.trading = self.t
        # Own recorded history, so volatility is measured, not assumed.
        for i in range(16):
            self.farm.ex(
                "INSERT INTO kalshi_snapshots(ticker,ts,standin,coinbase,"
                "kraken,bitstamp,feeds_json,yes_ask,no_ask) "
                "VALUES('OLD',?,?,?,?,?,'[]',0.4,0.61)",
                (self.now - 600 + i * 30, 64800 + i * 18 + (i % 3) * 25,
                 64800, 64810, 64790))

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()

    def numbers(self):
        self.t.save_settings({"paper_money": "100", "contracts": "10",
                              "min_edge_pct": "0", "daily_loss": "20",
                              "vault_pct": "25",
                              "entry_minutes_left": "7"})


class TestTradingHive(TradingCase):
    def test_bases_and_nothing_preselected(self):
        lanes = [b["lane"] for b in self.farm.bases_ordered()]
        self.assertEqual(lanes[:3], ["eyes", "trading", "memory"])
        self.assertTrue(all(v is None for v in self.t.settings().values()))
        result = self.t.enter_paper("yes", now=self.now)
        self.assertFalse(result["ok"])
        self.assertIn("pick a named", result["reason"])
        self.assertEqual(self.t.paper_trades(), [])

    def test_verified_fee(self):
        self.assertEqual(taker_fee(100, 0.50), 1.75)
        self.assertEqual(taker_fee(100, 0.10), 0.63)

    def test_full_paper_loop_audit_memory_dreaming(self):
        back = self.t.backfill()
        self.assertEqual((back["windows"], back["pages"]), (40, 2))
        self.numbers()
        poll = self.t.poll_once(now=self.now)
        self.assertTrue(poll.ok, poll.errors)
        self.assertEqual(poll.standin, 65000)
        # Legacy edge rule retired 2026-12-15; the loop below is
        # the proven manual paper entry (test proof fixture).
        entered = self.t.enter_paper("yes", now=self.now)
        self.assertTrue(entered["ok"], entered)
        self.assertEqual(self.t.paper_trades(), [])  # no instant fill
        self.t.poll_once(now=self.now + 60)  # next check, real book
        trade = self.t.paper_trades()[0]
        self.assertEqual((trade["book"], trade["side"], trade["state"]),
                         ("kalshi-15m-paper", "yes", "open"))
        # One per window: Risk refuses the second.
        self.assertIn("One per window",
                      self.t.enter_paper("yes", now=self.now)["reason"])
        self.t.upsert_window(dict(self.t.window(trade["ticker"]),
                                  result="yes", status="settled",
                                  expiration_value=65100.0,
                                  settlement_ts=self.now + 660))
        self.assertEqual(self.t.grade(now=self.now + 700), 1)
        trade = self.t.paper_trades()[0]
        expected = 10 - 4 - taker_fee(10, 0.40)
        self.assertAlmostEqual(trade["pnl"], expected)
        self.assertAlmostEqual(trade["vault"], expected * 0.25)
        self.assertTrue((self.t.memory / "bases/trading/record.md").is_file())
        self.assertTrue((self.t.memory / "rules/trading-rules.md").is_file())
        # Hash-chained audit really chains.
        rows = self.farm.q("SELECT * FROM trading_audit ORDER BY id")
        self.assertTrue({"intent", "paper_entry", "grade", "risk_refusal"}
                        <= {r["kind"] for r in rows})
        for a, b in zip(rows, rows[1:]):
            self.assertEqual(b["prev_hash"], a["hash"])
        # Dreaming proposes only, until his click.
        playbook = self.t.memory / "bases/trading/playbook.md"
        before = playbook.read_text()
        path = self.t.dreaming(now=self.now + 800)
        self.assertIn("Nothing was changed", path.read_text())
        self.assertIn("$%.2f" % expected, path.read_text())
        self.assertEqual(playbook.read_text(), before)
        approval = self.farm.one(
            "SELECT * FROM approvals WHERE kind='dreaming' AND status='waiting'")
        self.assertIsNone(approval)  # no-change: report only, no click owed
        self.assertEqual(playbook.read_text(), before)

    def test_separate_books(self):
        self.numbers()
        self.t.poll_once(now=self.now)
        self.assertTrue(self.t.enter_paper("yes", now=self.now)["ok"])
        self.t.poll_once(now=self.now + 60)
        self.farm.record_income("templates", 25, "real sale Joshua recorded")
        self.farm.upsert_money("templates", "Template Pack", "ready to sell")
        # Real production income never funds or changes the paper book.
        self.assertEqual(self.farm.income_total(), 25)
        self.assertAlmostEqual(self.t.balance()["available"],
                               100 - 4 - taker_fee(10, 0.40))
        self.assertEqual(self.t.balance()["pnl"], 0)

    def test_risk_stale_stopped_and_cost(self):
        self.numbers()
        self.t.poll_once(now=self.now)
        self.assertIn("Stale data",
                      self.t.enter_paper("yes", now=self.now + 500)["reason"])
        self.farm.set_setting("trading_stopped", "1")
        self.assertIn("stopped by you",
                      self.t.enter_paper("yes", now=self.now)["reason"])
        self.farm.set_setting("trading_stopped", "0")
        self.t.save_settings({"contracts": "10000"})
        self.assertIn("vault is untouched",
                      self.t.enter_paper("yes", now=self.now)["reason"])
        self.assertEqual(self.t.paper_trades(), [])

    def test_coordinator_trading_commands(self):
        coord = Coordinator(self.farm, trading=self.t)
        r = coord.submit("start recording", self.root, self.root / "out")
        self.assertIn("Recording is on", r["summary"])
        self.assertEqual(self.farm.get_setting("trading_recording"), "1")
        r = coord.submit("paper trade the 15-minute windows",
                         self.root, self.root / "out")
        self.assertIn("no manual", r["summary"])
        r = coord.submit("what is the hive doing?", self.root, self.root / "out")
        self.assertIn("separate from production money", r["summary"])
        r = coord.submit("dream on the record", self.root, self.root / "out")
        self.assertIn("proposes", r["summary"].lower())
        r = coord.submit("stop new trades", self.root, self.root / "out")
        self.assertEqual(self.farm.get_setting("trading_stopped"), "1")
        self.assertTrue(self.farm.q("SELECT * FROM tasks WHERE tool='trading'"))

    def test_no_live_order_code(self):
        code = (Path(__file__).parent.parent / "agent_farm" /
                "trading.py").read_text()
        for banned in ("/orders", "api_key", "Authorization", "private_key",
                       "withdraw", "data=body", "method=\"POST\"",
                       "method='POST'"):
            self.assertNotIn(banned, code)
        self.assertIn("read-only public data", code)


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class TestTradingWindow(TradingCase):
    def test_trading_tab_blank_numbers_and_real_dots(self):
        from PySide6.QtWidgets import QApplication, QPushButton
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        self.t.backfill()
        self.t.poll_once(now=self.now)
        w = Window(self.farm)
        w.resize(1366, 768); w.show(); app.processEvents()
        self.assertIn("Trading Base",
                      [w.tabs.tabText(i) for i in range(w.tabs.count())])
        w._show_trading("live"); app.processEvents()
        self.assertTrue(all(b.text() == "" for b in w.trade_fields.values()))
        self.assertFalse(w.auto_box.isChecked())
        # Timer on, lanes gated inside: Kalshi off never stops coins.
        self.assertTrue(w.trade_timer.isActive())
        self.assertGreaterEqual(len(w.torus.rows), 40)
        self.assertGreaterEqual(len(w.spiral.rows), 40)
        for b in w.findChildren(QPushButton):
            self.assertNotIn("&", b.text())
            self.assertNotIn("—", b.text())
        w.close()


if __name__ == "__main__":
    unittest.main()
