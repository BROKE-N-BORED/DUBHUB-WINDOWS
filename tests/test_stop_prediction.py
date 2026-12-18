"""Emergency Stop, kill permission and prediction honesty.

Every feed is a counted fake. The stop must block new work without
dumping a trade already in, unchosen kill permission must ask, and
a backtest must never read a price before it existed.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.spot import advance, make_campaign
from agent_farm.trading import (TradingHive, clean_btc_snapshots, iso,
                                realized_vol)

NOW = 1_800_000_000.0          # aligned to 15 minutes
CFG = {"paper_money": 1000, "campaign_money": 250, "goal_pct": 3,
       "drawdown_pct": 6, "days": 7, "vault_pct": 25, "fee_pct": 0.6,
       "slippage_pct": 0.1, "margin_pct": 0.2, "max_spacing_pct": 6,
       "arb_money": 500, "loss_policy": "CUT_LOSSES"}


def market(ticker, opened, close, result="", target=65000.0):
    return {"ticker": ticker, "event_ticker": ticker,
            "open_time": iso(opened), "close_time": iso(close),
            "floor_strike": target, "strike_type": "greater_or_equal",
            "status": "settled" if result else "open", "result": result,
            "expiration_value": 65100.0 if result else None,
            "settlement_ts": iso(close + 60) if result else None,
            "volume_fp": 1000, "yes_bid_dollars": "0.38",
            "yes_ask_dollars": "0.40", "no_bid_dollars": "0.58",
            "no_ask_dollars": "0.61", "last_price_dollars": "0.39",
            "yes_bid_size_fp": "100", "yes_ask_size_fp": "100",
            "no_bid_size_fp": "100", "no_ask_size_fp": "100"}


def scan_row(state="RANGE", price=100.0):
    return {"price": price, "state": state, "atr_pct": 0.8,
            "detail": {"atr": 0.8, "ema20": 99.0, "ema50": 97.0,
                       "swing_high": 101.0}}


class FakeClient:
    def __init__(self):
        self.calls = []
        self.live = market("KXBTC15M-OPEN", NOW - 300, NOW + 600)
        self.settled = []
        self.series = {}

    def open_market(self, now=None):
        self.calls.append(("open", now))
        return self.live

    def orderbook(self, ticker, depth=50):
        self.calls.append(("book", ticker))
        return {"orderbook_fp": {
            "yes_dollars": [["0.3900", "1000"]],
            "no_dollars": [["0.6000", "1000"]]}}

    def markets(self, status, limit=100, cursor=""):
        self.calls.append(("markets", status, limit))
        return {"markets": self.settled[:limit]}

    def markets_series(self, series, status="open", limit=1000,
                       tickers=None, **kw):
        self.calls.append(("series", series, status, tickers))
        return {"markets": self.series.get((series, status), [])}

    def series_crypto(self):
        self.calls.append(("catalog",))
        return {"series": []}

    def settled_pages(self, **kw):
        self.calls.append(("settled_pages",))
        yield []


class FakePicks:
    def __init__(self):
        self.monitored, self.processed, self.synced = [], [], []

    def enabled(self):
        return True

    def recover_stale_judging(self, now):
        return 0

    def monitor_one(self, snap, window, book, now, asset="BTC",
                    timeframe=None, model=None):
        self.monitored.append((window["ticker"], timeframe,
                               bool(book)))
        return [(1, "HOLD")]

    def grade(self, now=None):
        return 0

    def grade_skipped(self, now=None):
        return 0

    def process_kalshi(self, *a, **kw):
        self.processed.append((a, kw))
        return {}

    def on_poll(self, result, now):
        self.processed.append(("on_poll", now))
        return []

    def sync_coin_picks(self, now=None):
        self.synced.append(now)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.t = self.farm.trading
        self.s = self.farm.spot
        self.client = FakeClient()
        self.t.client = self.client
        self.feed_calls = []

        def feeds(url):
            self.feed_calls.append(url)
            if "coinbase" in url:
                return {"price": "65000", "time": iso(NOW)}
            if "kraken" in url:
                return {"error": [],
                        "result": {"XXBTZUSD": {"c": ["65010"]}}}
            return {"last": "64990", "timestamp": str(int(NOW))}
        self.t.feed_getter = feeds
        self.coin_calls = []
        self.bid, self.ask = 99.95, 100.05

        def coins(url):
            self.coin_calls.append(url)
            return {"bid": str(self.bid), "ask": str(self.ask),
                    "price": str(self.bid), "volume": "100000"}
        self.s.get = coins
        self.picks = FakePicks()
        self.t.picks = self.picks

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()

    def window(self, ticker, opened, close, result=""):
        self.t.upsert_window({
            "ticker": ticker, "event_ticker": ticker,
            "open_ts": opened, "close_ts": close, "target": 65000.0,
            "status": "settled" if result else "open",
            "result": result, "expiration_value": None,
            "settlement_ts": close + 60 if result else None,
            "volume": 1000, "source": "recorded"})

    def pick(self, ticker, state="open", lane="kalshi", created=NOW - 300,
             side="yes", chance=0.7, numbers=None, outcome_ts=None):
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,model_prob,numbers,outcome_ts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (created, lane, ticker, "Dynamic swarm", side, state, 0.4,
             chance, json.dumps(numbers or {}), outcome_ts))

    def typed_coins(self):
        self.s.save_settings({k: v for k, v in CFG.items()
                              if k != "loss_policy"})
        self.s.pick_loss_policy("CUT_LOSSES")


class TestStopAndPermission(Case):
    def test_unchosen_asks_and_trade_type_lane_order(self):
        who = ("kalshi-pick:12", "kalshi", "kalshi-15m")
        first = self.t.exit_permission(*who)
        self.assertEqual((first["permission"], first["selected"]),
                         ("ask", False))
        self.assertIn("Nothing was preselected", first["text"])
        self.t.set_exit_permission("lane", "kalshi", "Auto-kill OK")
        self.assertTrue(self.t.may_auto_exit(*who))
        self.t.set_exit_permission("type", "kalshi-15m", "Ask me first")
        self.assertFalse(self.t.may_auto_exit(*who))
        self.t.set_exit_permission("trade", "kalshi-pick:12", "auto")
        self.assertTrue(self.t.may_auto_exit(*who))
        self.t.set_exit_permission("trade", "kalshi-pick:12", "")
        self.assertEqual(self.t.exit_permission(*who)["source"], "type")

        asked = self.t.exit_decision(
            *who, reason="lost enough", label="15-minute Bitcoin",
            now=NOW)
        again = self.t.exit_decision(
            *who, reason="lost enough", label="15-minute Bitcoin",
            now=NOW + 60)
        # Ask-me-first is manual/emergency kill only. A planned
        # sell executes and creates no approval.
        self.assertEqual(asked["action"], "exit")
        self.assertIsNone(asked["approval_id"])
        self.assertFalse(again["approval_created"])
        self.assertEqual(self.farm.q(
            "SELECT * FROM approvals WHERE kind='trade_exit'"), [])
        self.assertIn("Planned sell", asked["text"])

        self.t.set_exit_permission("trade", "kalshi-pick:12", "auto")
        allowed = self.t.exit_decision(*who, reason="lost enough",
                                       now=NOW + 120)
        self.assertEqual(allowed["action"], "exit")

    def test_stop_is_persistent_cancels_pending_keeps_open(self):
        self.window("KXBTC15M-OPEN", NOW - 300, NOW + 600)
        open_id = self.pick("KXBTC15M-OPEN")
        pending_id = self.pick("KXBTC15M-NEXT", state="pending")
        self.farm.ex(
            "INSERT INTO kalshi_paper_orders(book,ticker,side,requested,"
            "decision_ts,state) VALUES('kalshi-15m-paper',"
            "'KXBTC15M-OPEN','yes',5,?,'pending')", (NOW - 60,))
        self.farm.set_setting("trading_auto", "1")
        state = self.t.stop_all(NOW, reason="Joshua pressed it")
        self.assertTrue(state["stopped"])
        self.assertTrue(state["farm_stopped"])
        self.assertTrue(state["trading_stopped"])
        self.assertEqual(state["cancelled"]["total"], 2)
        self.assertEqual(self.farm.one(
            "SELECT state FROM dynamic_picks WHERE id=?",
            (open_id,))["state"], "open")
        self.assertEqual(self.farm.one(
            "SELECT state FROM dynamic_picks WHERE id=?",
            (pending_id,))["state"], "no_fill")
        self.assertEqual(self.farm.get_setting("trading_auto"), "0")
        self.assertTrue(TradingHive(self.farm, self.client).is_stopped())

        resumed = self.t.resume_all(NOW + 60)
        self.assertFalse(resumed["stopped"])
        self.assertEqual(self.farm.get_setting("farm_stopped"), "0")
        self.assertEqual(self.farm.get_setting("trading_stopped"), "0")
        self.assertEqual(self.farm.get_setting("trading_auto"), "0")

        # The older flag alone is the same stop.
        self.farm.set_setting("trading_stopped", "1")
        self.assertTrue(self.t.is_stopped())
        self.assertTrue(self.s.is_stopped())

    def test_no_open_trade_means_no_network_and_new_work_refuses(self):
        self.t.stop_all(NOW)
        poll = self.t.poll_once(now=NOW)
        self.assertIn("Emergency Stop", poll.skipped)
        self.assertIn("Emergency Stop", self.t.scout_fast_kalshi(NOW)["detail"])
        self.assertIn("Emergency Stop", self.t.scout_kalshi(NOW)["detail"])
        self.assertTrue(self.t.backfill()["stopped"])
        history = self.t.download_history(days=3, now=NOW)
        self.assertTrue(history["stopped"])
        self.assertFalse(self.t.enter_paper("yes", now=NOW)["ok"])
        self.assertFalse(self.t.run_edge_rule(now=NOW)["ok"])
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.feed_calls, [])

        self.assertTrue(self.s.scan(now=NOW)["stopped"])
        self.assertFalse(self.s.start_campaign("BTC-USD", now=NOW)["ok"])
        self.assertTrue(self.s.backfill_timeframes(NOW)["stopped"])
        with self.assertRaises(ValueError):
            self.s.arbitrage_scan(now=NOW)
        with self.assertRaises(ValueError):
            self.s.fetch_candles("BTC", now=NOW)
        with self.assertRaises(ValueError):
            self.s.backtest(now=NOW, download=True)
        self.assertEqual(self.coin_calls, [])


    def test_window_type_groups_and_joshua_kill_helper(self):
        self.t.set_exit_permission("type", "kalshi-15m", "auto")
        self.assertTrue(self.t.may_auto_exit(
            "kalshi-pick:1", "kalshi", "kalshi-5m"))
        self.t.set_exit_permission("type", "kalshi-longer", "auto")
        self.assertTrue(self.t.may_auto_exit(
            "kalshi-pick:2", "kalshi", "kalshi-1h"))
        self.window("KXBTC15M-OPEN", NOW - 300, NOW + 600)
        ident = self.farm.ex(
            "INSERT INTO kalshi_paper(book,ticker,side,contracts,"
            "entry_ts,entry_price,entry_fee,state) VALUES("
            "'kalshi-15m-paper','KXBTC15M-OPEN','yes',10,?,0.40,0.1,"
            "'open')", (NOW - 300,))
        self.assertFalse(self.t.kill_trade_by_joshua(
            "kalshi-paper:%s" % ident, now=NOW)["ok"])
        self.t.stop_all(NOW)
        out = self.t.kill_trade_by_joshua(
            "kalshi-paper:%s" % ident, now=NOW, by_joshua=True)
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.farm.one(
            "SELECT state FROM kalshi_paper WHERE id=?",
            (ident,))["state"], "settled")
        pick = self.t.kill_trade_by_joshua(
            "kalshi-pick:99", now=NOW, by_joshua=True)
        self.assertFalse(pick["ok"])
        self.assertTrue(pick["needs_integration"])


class TestStoppedMonitoring(Case):
    def test_main_open_trade_watched_even_if_recording_was_off(self):
        self.window("KXBTC15M-OPEN", NOW - 300, NOW + 600)
        self.pick("KXBTC15M-OPEN")
        self.t.stop_all(NOW - 10)
        result = self.t.recording_poll(now=NOW)
        self.assertEqual(result.snapshot["ticker"], "KXBTC15M-OPEN")
        self.assertTrue(result.orderbook)
        self.assertEqual(self.picks.monitored,
                         [("KXBTC15M-OPEN", "15m", True)])
        self.assertEqual(self.picks.processed, [])   # no fill, no pick
        self.assertEqual([c[0] for c in self.client.calls],
                         ["open", "book"])
        self.assertEqual(len(self.feed_calls), 3)
        self.assertEqual(self.coin_calls, [])
        self.assertTrue(result.coins["stopped"])

    def test_rolled_window_grades_open_and_records_no_new_market(self):
        self.window("KXBTC15M-OLD", NOW - 960, NOW - 60)
        self.pick("KXBTC15M-OLD", created=NOW - 600)
        self.client.live = market("KXBTC15M-NEW", NOW - 60, NOW + 840)
        self.client.settled = [
            market("KXBTC15M-OLD", NOW - 960, NOW - 60, "yes"),
            market("KXBTC15M-OTHER", NOW - 1860, NOW - 960, "no")]
        self.t.stop_all(NOW - 10)
        result = self.t.poll_once(now=NOW)
        self.assertIsNone(result.snapshot)
        self.assertEqual(self.t.window("KXBTC15M-OLD")["result"], "yes")
        self.assertIsNone(self.t.window("KXBTC15M-NEW"))
        self.assertIsNone(self.t.window("KXBTC15M-OTHER"))
        self.assertEqual(self.picks.processed, [])

    def test_fast_lane_checks_open_ticker_by_name_only(self):
        self.window("KXBTC5M-OPEN", NOW - 120, NOW + 180)
        self.pick("KXBTC5M-OPEN")
        self.client.series[("KXBTC5M", "open")] = [
            market("KXBTC5M-OPEN", NOW - 120, NOW + 180),
            market("KXBTC5M-NEW", NOW + 180, NOW + 480)]
        self.t.stop_all(NOW - 10)
        snap = {"ts": NOW, "standin": 65000.0, "coinbase": 65000.0,
                "kraken": 65010.0, "bitstamp": 64990.0,
                "feeds_json": "[]"}
        out = self.t.scout_fast_kalshi(NOW, snap)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["monitored"], ["KXBTC5M-OPEN"])
        self.assertEqual(self.client.calls[0],
                         ("series", "KXBTC5M", "open", ["KXBTC5M-OPEN"]))
        self.assertIsNone(self.farm.one(
            "SELECT ticker FROM scout_markets "
            "WHERE ticker='KXBTC5M-NEW'"))
        self.assertEqual(self.picks.processed, [])

    def test_coins_update_open_only_and_add_nothing(self):
        self.typed_coins()
        c = make_campaign("BTC-USD", "CYCLE_GRID", dict(CFG),
                          scan_row(), NOW - 3600)
        self.s._store(c)
        self.bid, self.ask = 90.0, 90.1       # every grid level reached
        self.t.stop_all(NOW - 10)
        result = self.s.continuous_poll(NOW)
        self.assertTrue(result["updated"], result)
        self.assertFalse(result["scanned"])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(len(self.coin_calls), 1)   # its ticker only
        saved = self.s.campaigns()[0]
        self.assertEqual(sum(l["qty"] for l in saved["lots"]), 0)
        self.assertEqual(self.s.latest_scans(), [])

    def test_ask_first_campaign_planned_sell_executes(self):
        self.typed_coins()
        c = make_campaign("BTC-USD", "CYCLE_GRID", dict(CFG),
                          scan_row(), NOW - 7200)
        advance(c, NOW - 3600, 90, 100, 91)   # lots really in
        self.s._store(c)
        self.bid, self.ask = 81.0, 81.1       # drawdown exit
        notes = self.s.update_paper(NOW)
        saved = self.s.campaigns()[0]
        self.assertEqual(saved["state"], "CLOSED")
        self.assertEqual(sum(l["qty"] for l in saved["lots"]), 0)
        self.assertTrue(any("fill(s)" in n for n in notes))
        self.assertTrue(self.farm.q(
            "SELECT * FROM spot_fills WHERE side='sell'"))
        self.assertFalse(self.s.kill_campaign(c["id"], now=NOW + 120)["ok"])
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM approvals WHERE kind='trade_exit' "
            "AND status='waiting'")), 0)

    def test_selected_auto_kill_closes_when_plan_says_exit(self):
        self.typed_coins()
        c = make_campaign("ETH-USD", "CYCLE_GRID", dict(CFG),
                          scan_row(), NOW - 7200)
        advance(c, NOW - 3600, 90, 100, 91)
        self.s._store(c)
        self.t.set_exit_permission(
            "trade", "coins-campaign:%s" % c["id"], "auto")
        self.bid, self.ask = 81.0, 81.1
        self.t.stop_all(NOW - 10)
        self.s.update_paper(NOW)
        self.assertEqual(self.s.campaigns()[0]["state"], "CLOSED")
        self.assertEqual(self.farm.q(
            "SELECT * FROM approvals WHERE kind='trade_exit'"), [])


class TestPrediction(Case):
    def test_volatility_series_never_double_counts_or_reads_scout(self):
        live = [{"ts": NOW + i * 60 + 7, "standin": 65000 + (i % 3) * 20,
                 "source": "live", "ticker": "KXBTC15M-A"}
                for i in range(30)]
        historical = [{"ts": NOW + i * 60, "standin": 64200.0,
                       "source": "historical", "ticker": "KXBTC15M-A"}
                      for i in range(30)]
        historical.append({"ts": NOW - 3600, "standin": 64800.0,
                           "source": "historical",
                           "ticker": "KXBTC15M-OLD"})
        scout = [{"ts": NOW + i * 60 + 9, "standin": 90000.0,
                  "source": "scout", "ticker": "KXBTCD-X"}
                 for i in range(30)]
        cleaned = clean_btc_snapshots(live + historical + scout)
        self.assertEqual(len(cleaned), 31)    # live plus the real gap
        self.assertNotIn(90000.0, [r["standin"] for r in cleaned])
        self.assertEqual(realized_vol(live + historical + scout),
                         realized_vol(live + historical[-1:]))

    def test_fill_price_that_ran_away_is_no_fill(self):
        cfg = {"paper_money": 100, "contracts": 10, "min_edge_pct": 5,
               "daily_loss": None, "vault_pct": 25}
        decision = {
            "window": {"ticker": "T", "close_ts": NOW, "result": "yes"},
            "decision": {"ts": NOW - 420},
            "next": {"ts": NOW - 360, "yes_ask": 0.95, "no_ask": 0.06},
            "side": "yes", "chance": 0.70, "ask": 0.40, "edge": 0.28,
            "source": "historical"}
        result = TradingHive._simulate([decision], cfg)
        self.assertEqual(result["trade_count"], 0)
        self.assertEqual(result["skipped"]["price_moved"], 1)
        self.assertEqual(result["net"], 0)

    def test_live_record_joins_test_and_holdout_is_last(self):
        for i in range(24):
            opened = NOW - (24 - i) * 900
            close = opened + 900
            ticker = "KXBTC15M-L%02d" % i
            self.window(ticker, opened, close,
                        "yes" if i % 2 else "no")
            for j in range(15):
                ts = opened + 20 + j * 60
                price = 65200 + ((i * 15 + j) % 5 - 2) * 20
                self.farm.ex(
                    "INSERT INTO kalshi_snapshots(ticker,ts,standin,"
                    "coinbase,kraken,bitstamp,feeds_json,yes_bid,yes_ask,"
                    "no_bid,no_ask,seconds_left,source) "
                    "VALUES(?,?,?,?,?,?, '[]',0.38,0.40,0.58,0.61,?,'live')",
                    (ticker, ts, price, price, price, price, close - ts))
        # A longer settled market must not dress up a 15-minute test.
        self.window("KXBTCD-DAY", NOW - 86400, NOW, "yes")
        self.farm.ex(
            "INSERT INTO kalshi_snapshots(ticker,ts,standin,yes_ask,"
            "no_ask,source) VALUES('KXBTCD-DAY',?,65200,0.4,0.61,'live')",
            (NOW - 420,))
        cfg = {"paper_money": 1000, "contracts": 10, "min_edge_pct": 0,
               "daily_loss": None, "vault_pct": 25,
               "entry_minutes_left": 7}
        result = self.t.backtest(cfg)
        self.assertEqual(result["live_windows"], 24)
        self.assertEqual(result["downloaded_windows"], 0)
        self.assertGreater(result["windows"], 20)
        self.assertGreater(result["trade_count"], 0)
        self.assertTrue(all(t["source"] == "live"
                            for t in result["trades"]))
        walk = result["walk_forward"]
        self.assertEqual(len(walk["folds"]), 4)
        self.assertEqual(walk["earlier"]["windows"]
                         + walk["holdout"]["windows"], result["windows"])
        self.assertLess(walk["earlier"]["last_close"],
                        walk["holdout"]["first_close"] + 1)
        self.assertIn("held back", walk["text"])
        self.assertEqual(self.t.walk_forward_summary(cfg)["holdout"],
                         walk["holdout"])

    def test_calibration_orientation_time_left_and_no_lookahead(self):
        for i in range(20):
            close = NOW - (20 - i) * 900
            ticker = "KXBTC15M-C%02d" % i
            self.window(ticker, close - 900, close,
                        "yes" if i < 10 else "no")
            self.pick(ticker, state="refused", created=close - 420,
                      side="no", chance=0.8,
                      numbers={"asset": "BTC", "timeframe": "15m",
                               "seconds_left": 420},
                      outcome_ts=close + 60)
        # Settled in the table, but its outcome was not known by now.
        self.window("KXBTC15M-FUTURE", NOW - 900, NOW, "yes")
        self.pick("KXBTC15M-FUTURE", state="refused", created=NOW - 420,
                  side="no", chance=0.8,
                  numbers={"asset": "BTC", "timeframe": "15m",
                           "seconds_left": 420},
                  outcome_ts=NOW + 1000)
        summary = self.t.calibration_summary(NOW)
        group = next(r for r in summary["groups"]
                     if r["source"] == "live picks")
        self.assertEqual(group["n"], 20)
        self.assertEqual(group["bucket"], "5 to 10 minutes")
        self.assertAlmostEqual(group["predicted"], 0.2)  # chance of Up
        self.assertAlmostEqual(group["actual"], 0.5)
        corrected = self.t.calibrated_probability(
            0.8, side="no", timeframe="15m", seconds_left=420, now=NOW)
        self.assertEqual(corrected["n"], 20)
        self.assertLess(corrected["calibrated_prob"], 0.8)
        self.assertIn("probability band", corrected["source"])

    def test_spot_candle_close_cannot_decide_its_own_fill(self):
        c = make_campaign("BTC-USD", "TREND_PULLBACK", dict(CFG),
                          scan_row("UPTREND"), 0)
        entry = c["params"]["entry_limit"]
        fills = advance(c, 3600, entry, 100, 95, candle=True)
        # The resting limit was reached; the close below invalidation
        # was not known earlier in the hour and cannot erase it.
        self.assertEqual([f["side"] for f in fills], ["buy"])

        c = make_campaign("ETH-USD", "TREND_PULLBACK",
                          dict(CFG, goal_pct=50, drawdown_pct=50),
                          scan_row("UPTREND"), 0)
        lot = c["lots"][0]
        lot.update(qty=1.0, cost=99.4)
        c["cash"] = 150.6
        c["params"].update(entered=True, peak=100.0, trail=98.0,
                           partial_done=True)
        advance(c, 3600, 98.5, 110, 109, candle=True)
        # The high may have come after the low. The stop known at
        # the open was 98, so this candle cannot stop itself out.
        self.assertNotEqual(c["state"], "CLOSED")
        self.assertGreater(c["params"]["trail"], 100)


if __name__ == "__main__":
    unittest.main()
