"""Polymarket tab and watcher integration. All offline: the only
getter here is a fake, and the window's minute poll is stubbed."""
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import polymarket as pm
from agent_farm import watcher
from agent_farm.core import Farm


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _market(now, mid, question, prices, bid, ask, **over):
    row = {
        "id": mid, "conditionId": "0x" + mid, "slug": "m-" + mid,
        "question": question, "category": "Weather",
        "endDate": _iso(now + 86400),
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["%s", "%s"]' % prices,
        "clobTokenIds": '["111%s", "222%s"]' % (mid, mid),
        "active": True, "closed": False, "acceptingOrders": True,
        "enableOrderBook": True, "negRisk": False,
        "orderPriceMinTickSize": 0.01, "orderMinSize": 5,
        "bestBid": bid, "bestAsk": ask, "spread": round(ask - bid, 4),
        "liquidityNum": 50000.0, "volumeNum": 200000.0,
        "volume24hr": 30000.0, "lastTradePrice": float(prices[0]),
        "feesEnabled": True,
        "feeSchedule": {"exponent": 1, "rate": 0.01,
                        "takerOnly": True, "rebateRate": 0.25},
        "events": [{"slug": "e", "title": "Event",
                    "category": "Weather"}],
    }
    row.update(over)
    return row


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.db.close)
        self.now = time.time()
        self.calls = []
        page = [
            _market(self.now, "1", "Will it rain tomorrow?",
                    ("0.50", "0.50"), 0.49, 0.51),
            _market(self.now, "2", "Near certain thing?",
                    ("0.99", "0.01"), 0.987, 0.992),
            _market(self.now, "3", "Wide spread thing?",
                    ("0.50", "0.50"), 0.30, 0.70),
        ]

        def getter(url):
            self.calls.append(url)
            if "gamma-api" in url:
                return page
            return {"market": "0x1", "asset_id": "1111",
                    "timestamp": str(int(self.now * 1000)),
                    "bids": [{"price": "0.49", "size": "10"}],
                    "asks": [{"price": "0.51", "size": "10"}],
                    "min_order_size": "5", "tick_size": "0.01",
                    "neg_risk": False, "last_trade_price": "0.50"}

        self.lane = pm.PolymarketLane(
            self.farm, getter=getter, clock=lambda: self.now,
            sleeper=lambda n: None)


class WatcherIntegration(Base):
    def test_due_quiet_slot_collects_then_waits_five_minutes(self):
        out = watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now, lane=self.lane)
        self.assertTrue(out["ok"])
        # 2026-12-17: spread and liquidity rank watching; the real
        # ask, depth, fees and minimum order judge a trade, so the
        # wide market is saved clean and judged, not fixed-banned.
        self.assertEqual((out["markets"], out["clean"],
                          out["skipped"]), (3, 3, 0))
        self.assertEqual(out["requests"], 4)  # one page, three books
        self.assertEqual(len(self.calls), 4)
        # Not due again inside the cadence: zero more requests.
        self.assertIsNone(watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now + 60, lane=self.lane))
        self.assertEqual(len(self.calls), 4)
        status = self.lane.status(now=self.now)
        self.assertEqual((status["entries"],
                          status["paper_capital"]), (0, 0.0))

    def test_heavy_minute_and_busy_trade_and_pause_make_no_requests(self):
        self.assertIsNone(watcher.polymarket_between_polls(
            self.farm, 10.0, now=self.now, lane=self.lane))
        self.farm.trading.open_trade_check_plan = (
            lambda now=None: {"busy": True})
        out = watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now, lane=self.lane)
        self.assertEqual((out["status"], out["requests"]),
                         ("skipped", 0))
        self.farm.trading.open_trade_check_plan = (
            lambda now=None: {"busy": False})
        self.farm.ex("UPDATE polymarket_state SET paused_until=?",
                     (self.now + 900,))
        self.assertIsNone(watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now, lane=self.lane))
        self.assertEqual(self.calls, [])

    def test_kalshi_off_does_not_stop_polymarket(self):
        self.farm.set_setting("trading_recording", "0")
        out = watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now, lane=self.lane)
        self.assertTrue(out["ok"])
        self.assertEqual(out["markets"], 3)

    def test_records_keeper_counts_polymarket_tables(self):
        from agent_farm.records import (EXACT_TABLES, RecordsKeeper)
        watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now, lane=self.lane)
        self.assertIn("polymarket_snapshots", EXACT_TABLES)
        health = RecordsKeeper(self.farm).data_health(now=self.now)
        self.assertEqual(health["tables"]["polymarket_snapshots"]
                         ["rows"], 3)
        self.assertEqual(health["counts"]["polymarket_markets"], 3)
        self.assertEqual(health["counts"]["polymarket_orderbooks"], 3)


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1",
                     "Qt env")
class PolymarketWindow(Base):
    def test_tab_plain_searchable_nothing_picked_fits(self):
        from PySide6.QtWidgets import QApplication, QCheckBox
        watcher.polymarket_between_polls(
            self.farm, 40.0, now=self.now, lane=self.lane)
        self.farm.trading.recording_poll = lambda: types.SimpleNamespace(
            skipped="offline test", errors=[])
        self.farm.trading.open_trade_poll = lambda: {}
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        w = Window(self.farm); self.addCleanup(w.close)
        w.resize(1366, 768); w.show()
        w._show_tab("Polymarket"); app.processEvents()
        self.assertEqual(w.tabs.tabText(w.tabs.currentIndex()),
                         "Polymarket")
        self.assertLessEqual((w.width(), w.height()), (1366, 768))
        status = w.polymarket_status_label.text()
        self.assertIn("Running", status)
        self.assertIn("3 markets watched, 2 clean, 1 skipped", status)
        self.assertIn("Paper picks off; recording only.", status)
        detail = w.polymarket_detail_label.text()
        self.assertIn("watch list, not a pick", detail)
        self.assertIn("Last check", detail)
        table = w.polymarket_table
        self.assertEqual(table.rowCount(), 2)
        # Spread compared with price: the 50c market reads first,
        # the 99c near-certainty is still there, nothing hidden.
        self.assertIn("rain", table.item(0, 0).text())
        self.assertIn("Near certain", table.item(1, 0).text())
        self.assertIn("Yes 50.0c", table.item(0, 1).text())
        self.assertIn("No 50.0c", table.item(0, 1).text())
        self.assertEqual(table.item(0, 2).text(), "2.0c")
        self.assertEqual(table.item(0, 3).text(), "$50k")
        self.assertTrue(table.item(0, 5).text())
        self.assertEqual(table.selectedItems(), [])
        skipped = w.polymarket_skipped_table
        self.assertEqual(skipped.rowCount(), 1)
        self.assertIn("Wide spread", skipped.item(0, 0).text())
        self.assertIn("wider than", skipped.item(0, 1).text())
        self.assertEqual(
            w.polymarket_page.findChildren(QCheckBox), [])
        # Local search: no getter call can happen from the screen.
        before = len(self.calls)
        w.polymarket_search.setText("rain"); app.processEvents()
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(skipped.rowCount(), 0)
        self.assertEqual(len(self.calls), before)
        w.polymarket_search.clear(); app.processEvents()
        self.assertEqual(table.rowCount(), 2)


if __name__ == "__main__":
    unittest.main()
