"""History, pacing, resume and backtest tests. All feeds mocked."""
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.trading import (PublicDataError, PublicMarkets,
                                RateLimitedGetter, TradingHive, iso)

BASE = 1699999200  # aligned to 15 minutes


def market(i, result=None):
    close = BASE + (i + 1) * 900
    return {"ticker": "KXBTC15M-T%03d" % i, "event_ticker": "T%03d" % i,
            "open_time": iso(close - 900), "close_time": iso(close),
            "floor_strike": 65000.0, "status": "settled",
            "result": result or ("yes" if i % 2 else "no"),
            "expiration_value": 65100.0, "settlement_ts": iso(close + 5),
            "volume_fp": 1000}


def candles_for(close, yes_bid=0.40, yes_ask=0.42):
    rows = []
    for m in range(14):
        rows.append({"end_period_ts": close - 840 + m * 60,
                     "yes_bid": {"close_dollars": str(yes_bid)},
                     "yes_ask": {"close_dollars": str(yes_ask)},
                     "price": {"close_dollars": "0.41"}})
    rows.append({"end_period_ts": close,  # degenerate settled quote
                 "yes_bid": {"close_dollars": "0.9990"},
                 "yes_ask": {"close_dollars": "1.0000"},
                 "price": {"close_dollars": "0.9990"}})
    return rows


def btc_at(ts):
    return 65000 + ((int(ts) // 60) % 7 - 3) * 25


class FakeHistory:
    def __init__(self, count=6, fail_once=None):
        self.markets = [market(i) for i in range(count)]
        self.calls = {}
        self.fail_once = fail_once

    def settled_pages(self, max_windows=None, min_close_ts=None):
        rows = list(reversed(self.markets))
        yield rows[:max_windows] if max_windows else rows

    def coinbase_closes(self, start, end, progress=None):
        return {t: btc_at(t) for t in range(int(start) + 60, int(end) + 1, 60)}

    def candlesticks_batch(self, windows):
        self.batches = getattr(self, "batches", 0) + 1
        if self.fail_once in [w["ticker"] for w in windows]:
            self.fail_once = None
            raise RuntimeError("feed dropped")
        for w in windows:
            self.calls[w["ticker"]] = self.calls.get(w["ticker"], 0) + 1
        return {w["ticker"]: candles_for(int(w["close_ts"]))
                for w in windows}

    def candlesticks(self, ticker, open_ts, close_ts):
        self.calls[ticker] = self.calls.get(ticker, 0) + 1
        if ticker == self.fail_once:
            self.fail_once = None
            raise RuntimeError("feed dropped")
        return candles_for(int(close_ts)), "live"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()

    def hive(self, client):
        t = TradingHive(self.farm, client)
        self.farm.trading = t
        return t

    def filled(self, count=40):
        t = self.hive(FakeHistory(count))
        r = t.download_history(windows=count)
        self.assertEqual(r["error"], "", r)
        return t, r


class TestPacing(unittest.TestCase):
    def clock(self):
        state = {"now": 0.0, "sleeps": []}
        def sleeper(n):
            state["sleeps"].append(n); state["now"] += n
        return state, sleeper, lambda: state["now"]

    def test_under_two_requests_a_second(self):
        state, sleeper, clock = self.clock()
        starts = []
        getter = RateLimitedGetter(
            getter=lambda url: starts.append(clock()) or {},
            sleeper=sleeper, clock=clock)
        for _ in range(4):
            getter("https://example.com/x")
        self.assertEqual([round(x, 6) for x in starts],
                         [0.0, 0.55, 1.1, 1.65])
        self.assertEqual(getter.stats["requests"], {"example.com": 4})

    def test_429_hard_stops_that_host_with_no_inline_retry(self):
        state, sleeper, clock = self.clock()
        seen = []
        def flaky(url):
            seen.append(url)
            raise urllib.error.HTTPError(
                url, 429, "slow down", {"Retry-After": "3"}, None)
        getter = RateLimitedGetter(getter=flaky, sleeper=sleeper,
                                   clock=clock)
        with self.assertRaises(PublicDataError) as caught:
            getter("https://example.com/x")
        self.assertIn("stopped at once", str(caught.exception))
        self.assertEqual(len(seen), 1)  # never retried inline
        with self.assertRaises(PublicDataError):
            getter("https://example.com/y")
        self.assertEqual(len(seen), 1)  # paused host: no network
        self.assertEqual(getter.stats["rate_limited"], 1)

    def test_429_that_never_clears_stops_with_a_resume_fix(self):
        state, sleeper, clock = self.clock()
        seen = []
        def always(url):
            seen.append(url)
            raise urllib.error.HTTPError(url, 429, "no", {}, None)
        getter = RateLimitedGetter(getter=always, sleeper=sleeper,
                                   clock=clock, max_retries=2)
        with self.assertRaises(PublicDataError) as caught:
            getter("https://example.com/x")
        self.assertIn("resumes where it left off", str(caught.exception))
        self.assertEqual(len(seen), 1)

class TestHistory(Case):
    def test_coinbase_close_keyed_by_the_minute_it_closes(self):
        client = PublicMarkets(getter=lambda url: [
            [BASE, 1, 2, 3, 65010.0, 5], [BASE + 60, 1, 2, 3, 65020.0, 5]])
        closes = client.coinbase_closes(BASE, BASE + 120)
        self.assertEqual(closes, {BASE + 60: 65010.0, BASE + 120: 65020.0})

    def test_historical_endpoint_fallback(self):
        def getter(url):
            if "/historical/" in url:
                return {"candlesticks": candles_for(BASE + 900)}
            return {"candlesticks": []}
        rows, where = PublicMarkets(getter=getter).candlesticks(
            "KXBTC15M-OLD", BASE, BASE + 900)
        self.assertEqual((len(rows), where), (15, "historical"))

    def test_alignment_complements_and_degenerate_skipped(self):
        t, r = self.filled(4)
        self.assertEqual((r["downloaded_windows"], r["snapshots"]), (4, 56))
        self.assertEqual(r["degenerate"], 4)  # the settled 0/1 minute
        snap = t.snapshots(ticker="KXBTC15M-T000", source="historical")[0]
        self.assertEqual(snap["ts"], BASE + 60)
        self.assertEqual(snap["standin"], btc_at(BASE + 60))
        self.assertEqual((snap["yes_bid"], snap["yes_ask"],
                          snap["no_bid"], snap["no_ask"]),
                         (0.40, 0.42, 0.58, 0.60))
        self.assertEqual(t.latest_snapshot(), None)  # history is not live

    def test_interruption_resumes_without_redownloading(self):
        client = FakeHistory(45, fail_once="KXBTC15M-T025")
        t = self.hive(client)
        first = t.download_history(windows=45)
        self.assertIn("resumes", first["error"])
        self.assertEqual(first["downloaded_windows"], 20)  # first batch
        second = t.download_history(windows=45)
        self.assertEqual(second["error"], "")
        self.assertEqual((second["already_had"],
                          second["downloaded_windows"]), (20, 25))
        self.assertEqual(client.calls["KXBTC15M-T000"], 1)
        self.assertEqual(client.calls["KXBTC15M-T001"], 1)
        third = t.download_history(windows=45)
        self.assertEqual((third["already_had"],
                          third["downloaded_windows"]), (45, 0))

    def test_batch_request_shape_and_cap(self):
        seen = []
        def getter(url):
            seen.append(url)
            return {"markets": [{"market_ticker": "A",
                                 "candlesticks": [{"end_period_ts": 1}]}]}
        out = PublicMarkets(getter=getter).candlesticks_batch(
            [{"ticker": "A", "open_ts": BASE, "close_ts": BASE + 900},
             {"ticker": "B", "open_ts": BASE + 900,
              "close_ts": BASE + 1800}])
        self.assertEqual(list(out), ["A"])
        self.assertIn("market_tickers=A%2CB", seen[0])
        self.assertIn("period_interval=1", seen[0])

    def test_old_farm_gains_source_column(self):
        root = Path(self.tmp.name) / "old"
        root.mkdir()
        db = sqlite3.connect(str(root / "agent-farm.db"))
        db.execute("CREATE TABLE kalshi_snapshots(id INTEGER PRIMARY KEY,"
                   "ticker TEXT, ts REAL, standin REAL, coinbase REAL,"
                   "kraken REAL, bitstamp REAL, feeds_json TEXT,"
                   "yes_bid REAL, yes_ask REAL, no_bid REAL, no_ask REAL,"
                   "last_price REAL, seconds_left REAL)")
        db.execute("INSERT INTO kalshi_snapshots(ticker,ts,standin) "
                   "VALUES('OLD',1,65000)")
        db.commit(); db.close()
        farm = Farm(root)
        self.assertEqual(farm.one("SELECT source FROM kalshi_snapshots")
                         ["source"], "live")
        farm.db.close()


CFG = {"paper_money": 100, "contracts": 10, "min_edge_pct": 0,
       "daily_loss": 1000, "vault_pct": 25, "entry_minutes_left": 7}


class TestBacktest(Case):
    def test_fees_fill_next_minute_cash_and_time_split(self):
        t, _ = self.filled(40)
        r = t.backtest(CFG)
        self.assertGreater(r["windows"], 30)
        self.assertGreater(r["trade_count"], 0)
        self.assertGreater(r["fees"], 0)
        self.assertEqual(r["cash_net"], 0.0)
        self.assertEqual(r["earlier"]["windows"] + r["later"]["windows"],
                         r["windows"])
        self.assertLess(r["earlier"]["trades"][-1]["close_ts"]
                        if r["earlier"]["trades"] else 0, r["split_ts"] + 1)
        self.assertEqual(len({x["ticker"] for x in r["trades"]}),
                         r["trade_count"])  # one entry per window
        for trade in r["trades"]:
            self.assertEqual(trade["fill_ts"] - trade["decision_ts"], 60)
            self.assertGreater(trade["fee"], 0)
        self.assertGreaterEqual(r["max_drawdown"], 0)

    def test_no_lookahead_future_cannot_change_the_decision(self):
        t, _ = self.filled(40)
        before = t._decisions(t._backtest_data(), CFG)[5]
        ticker, at = before["window"]["ticker"], before["decision"]["ts"]
        # Rewrite everything after the decision minute in that window.
        self.farm.ex("UPDATE kalshi_snapshots SET standin=99000, "
                     "coinbase=99000, yes_bid=0.90, yes_ask=0.92, "
                     "no_bid=0.08, no_ask=0.10 WHERE ticker=? AND ts>?",
                     (ticker, at))
        after = next(d for d in t._decisions(t._backtest_data(), CFG)
                     if d["window"]["ticker"] == ticker)
        self.assertEqual(after["prob_up"], before["prob_up"])
        self.assertEqual(after["side"], before["side"])
        self.assertEqual(after["edge"], before["edge"])
        self.assertEqual(after["vol"], before["vol"])
        self.assertNotEqual(after["next"]["yes_ask"],
                            before["next"]["yes_ask"])  # only the fill moved

    def test_cash_limits_and_money(self):
        t, _ = self.filled(40)
        picky = t.backtest(dict(CFG, min_edge_pct=90))
        self.assertEqual(picky["trade_count"], 0)
        self.assertEqual(picky["skipped"]["below_edge"], picky["windows"])
        broke = t.backtest(dict(CFG, paper_money=1))
        self.assertEqual(broke["trade_count"], 0)
        self.assertGreater(broke["skipped"]["not_enough_money"], 0)

    def test_setups_nothing_prepicked_evidence_is_computed(self):
        t, _ = self.filled(40)
        self.assertEqual(t.setup_name(), "")
        self.assertTrue(all(v is None for v in t.settings().values()))
        evidence = t.setup_evidence()
        self.assertEqual(len(evidence), 4)
        for r in evidence.values():
            self.assertTrue(r["status"])
            self.assertGreater(r["history_windows"], 0)
        t.pick_setup("Careful Learner")
        self.assertEqual(t.setup_name(), "Careful Learner")
        self.assertEqual(t.settings()["entry_minutes_left"], 7)
        rows = t.compare_setups()
        self.assertEqual(len(rows), 20)  # 5 timings x 4 edge bars
        self.assertEqual({r["settings"]["entry_minutes_left"] for r in rows},
                         {12, 10, 7, 5, 3})

    def test_auto_rule_waits_for_the_setup_timing(self):
        # The legacy auto rule is retired (2026-12-15): its timing
        # setting stays readable, but no poll path runs it.
        t = self.hive(FakeHistory(2))
        t.pick_setup("Careful Learner")
        self.assertEqual(t.settings()["entry_minutes_left"], 7)
        code = (Path(__file__).parent.parent / "agent_farm" /
                "trading.py").read_text()
        self.assertNotIn("0 < left <= timing * 60", code)
        self.assertFalse(t.run_edge_rule()["ok"])


if __name__ == "__main__":
    unittest.main()


import os
@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class TestGuidedWindow(Case):
    def test_stranger_loop_and_every_screen_explains_itself(self):
        from PySide6.QtWidgets import QApplication, QLabel, QPushButton
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        t, _ = self.filled(60)
        w = Window(self.farm)
        w.resize(1366, 768); w.show(); app.processEvents()
        self.assertEqual(w.tabs.tabText(w.tabs.currentIndex()), "Start Here")
        # Nothing is running or picked yet: the plain first screen
        # offers starting points instead of pushing one setup.
        self.assertFalse(w.guide_next_btn.isVisible())
        self.assertTrue(w.first_run.isVisible())
        self.assertIn("Start with $1,000 fake money",
                      [b.text() for b in w.first_run.findChildren(QPushButton)])
        # Screens refresh when opened, as Joshua sees them.
        w._show_trading("setup"); app.processEvents()
        self.assertTrue(all(b.text() == "" for b in w.trade_fields.values()))
        self.assertFalse(w.auto_box.isChecked())
        for label in w.setup_evidence_labels.values():
            self.assertIn("Tested on your", label.text())
            self.assertIn("fees", label.text())
        # One click does the whole setup.
        w.setup_buttons["Careful Learner"].click()
        app.processEvents()
        self.assertEqual(t.setup_name(), "Careful Learner")
        self.assertEqual(w.trade_fields["entry_minutes_left"].text(), "7")
        w._show_backtest(t.backtest())
        self.assertIn("later half", w.test_summary.text())
        w._show_compare(t.compare_setups())
        self.assertEqual(w.test_table.rowCount(), 20)
        # Short and concrete: how to do it, and what it gets you.
        w._refresh_trading()
        self.assertIn("fake", w.trading_status.text().lower())
        self.assertNotIn(w.guide_next.text(), w.trading_status.text())
        # Lazy screens refresh when opened; walk them as a user would.
        for name in ("Main Chat", "Creep Board", "Money Board",
                     "Approvals", "Search", "Start Here"):
            w._show_tab(name); app.processEvents()
        text = "\n".join(x.text() for x in w.findChildren(QLabel))
        for phrase in ("will Bitcoin finish at or above a target price?",
                       "Yes pays $1", "DO YOU NEED TO DO ANYTHING?",
                       "Each past window brings its target price",
                       "A setup is the rule",
                       "How good the deal must be",
                       "It cannot see the ending first",
                       "Doing nothing makes $0",
                       "Watching alone never trades",
                       "Try one fake trade by hand",
                       "Dream Now reviews graded trades",
                       "it changes no rules",
                       "originals are copied, never moved",
                       "Creep Board", "Your Click Decides",
                       "Search chats, tasks, and the Money Board",
                       "Most of this screen is optional",
                       "Change the numbers myself", "Example: 7"):
            self.assertIn(phrase, text)
        # The walkthrough is gone; technical detail stays hidden
        # behind Show details on the plain first screen.
        for gone in ("To do -", "What the bases are", "What this is:",
                     "Honest part:", "Plain facts:"):
            self.assertNotIn(gone, text)
        self.assertTrue(w.start_details.isHidden())
        self.assertEqual(w.details_btn.text(), "Show details")
        for b in w.findChildren(QPushButton):
            self.assertNotIn("&", b.text())
            self.assertNotIn("—", b.text())
        self.assertLessEqual(w.width(), 1366)
        w.close()
