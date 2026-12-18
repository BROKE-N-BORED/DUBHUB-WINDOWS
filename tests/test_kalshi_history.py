"""Fast and longer Kalshi history: bounded slices, resume, 429,
gaps, per-length calibration. Every feed is a counted fake; no
live Kalshi or Coinbase call exists in this file."""
import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.history import anchors
from agent_farm.picks import MAIN_RULE, kelly_dollars, timeframe_info
from agent_farm.trading import (PublicDataError, PublicMarkets,
                                TradingHive, iso)

BASE = 1699999200            # on an hour


def btc_at(ts):
    return 65000 + ((int(ts) // 60) % 5 - 2) * 10


def event_markets(series, name, open_ts, close_ts, targets=(64500, 64900,
                                                            65000, 65100,
                                                            65500),
                  expiration=64950.0):
    return [{"ticker": "%s-T%d" % (name, t), "event_ticker": name,
             "open_time": iso(open_ts), "close_time": iso(close_ts),
             "floor_strike": float(t), "strike_type": "greater",
             "status": "finalized",
             "result": "yes" if expiration > t else "no",
             "expiration_value": str(expiration),
             "settlement_ts": iso(close_ts + 600), "volume_fp": "100"}
            for t in targets]


class FakeKalshi:
    """Settled pages by settlement time, whole events, batch and
    single candles, Coinbase closes. Counts every Kalshi call."""

    def __init__(self, events, page=1000, fail_on=None, missing=(),
                 batch_missing=False):
        self.events = events          # {event: [market, ...]}
        self.series = {e: ("KXBTC5M" if e.startswith("KXBTC5M")
                           else "KXBTCD") for e in events}
        self.page, self.fail_on = page, fail_on
        self.missing, self.batch_missing = set(missing), batch_missing
        self.calls, self.coinbase_calls = [], 0

    def _call(self, kind):
        self.calls.append(kind)
        if self.fail_on and len(self.calls) == self.fail_on:
            raise PublicDataError("Kalshi asked us to slow down (429)",
                                  rate_limited=True, resume_ts=BASE + 99999)

    def markets_series(self, series, status="open", limit=1000, cursor="",
                       tickers=None, min_close_ts=None, max_close_ts=None,
                       min_settled_ts=None, max_settled_ts=None):
        self._call("page")
        rows = []
        for event, markets in self.events.items():
            if self.series[event] != series:
                continue
            for m in markets:
                from agent_farm.trading import parse_iso
                settled = parse_iso(m["settlement_ts"])
                if min_settled_ts <= settled <= max_settled_ts:
                    rows.append(m)
        rows.sort(key=lambda m: m["ticker"], reverse=True)
        at = int(cursor or 0)
        page = rows[at:at + self.page]
        return {"markets": page,
                "cursor": str(at + self.page)
                if at + self.page < len(rows) else ""}

    def markets_event(self, event_ticker):
        self._call("event")
        return {"markets": list(self.events.get(event_ticker) or [])}

    def _candles(self, ticker, start, end):
        return [{"end_period_ts": t,
                 "yes_bid": {"close_dollars": "0.40"},
                 "yes_ask": {"close_dollars": "0.42"},
                 "price": {"close_dollars": "0.41"}}
                for t in range(int(start) + 60, int(end) + 1, 60)
                if (ticker, t) not in self.missing]

    def candlesticks_batch(self, windows, start_ts=None, end_ts=None):
        self._call("batch")
        if self.batch_missing:
            return {}
        return {w["ticker"]: self._candles(w["ticker"], start_ts, end_ts)
                for w in windows}

    def candlesticks(self, ticker, open_ts, close_ts, series=None):
        self._call("single:%s" % series)
        return self._candles(ticker, open_ts, close_ts), "historical"

    def coinbase_closes(self, start, end, progress=None):
        self.coinbase_calls += 1
        return {t: btc_at(t)
                for t in range(int(start) + 60, int(end) + 1, 60)}


def hourly(count, first_close=BASE + 3600):
    return {"KXBTCD-H%03d" % i: event_markets(
        "KXBTCD", "KXBTCD-H%03d" % i, first_close + i * 3600 - 3600,
        first_close + i * 3600) for i in range(count)}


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

    def drain(self, t, now, days, series=("KXBTCD",), budget=200):
        for _ in range(60):
            out = t.history_backfill_slice(
                now=now, days=days, max_kalshi_requests=budget,
                budget_seconds=600, series_list=list(series))
            self.assertEqual(out["error"], "", out)
            if out["up_to_date"]:
                return out
        self.fail("history never came up to date")


class ClientShape(unittest.TestCase):
    def test_series_aware_chunked_and_historical_spelling(self):
        seen = []

        def getter(url):
            seen.append(url)
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            start, end = int(q["start_ts"][0]), int(q["end_ts"][0])
            assert end - start <= 5000 * 60, "over Kalshi's period cap"
            if "/historical/" in url:
                return {"candlesticks": [{
                    "end_period_ts": end,
                    "yes_bid": {"close": "0.40"},
                    "yes_ask": {"close": "0.42"},
                    "price": {"close": "0.41"}}]}
            return {"candlesticks": []}      # archived: live is empty
        rows, where = PublicMarkets(getter=getter).candlesticks(
            "KXBTCD-W-T65000", BASE, BASE + 608400, series="KXBTCD")
        self.assertEqual(where, "historical")
        self.assertEqual(len(rows), 3)       # 10,140 minutes, chunked
        self.assertTrue(all("/series/KXBTCD/" in u or "/historical/" in u
                            for u in seen))
        self.assertFalse(any("KXBTC15M" in u for u in seen))
        # The archived "close" spelling is read, not dropped.
        from agent_farm.trading import candle_close
        self.assertEqual(candle_close(rows[0], "yes_ask"), 0.42)

    def test_anchors_and_measured_length(self):
        self.assertEqual(anchors(300), [60, 180])
        self.assertEqual(anchors(3600), [60, 180, 420, 720, 1800])
        self.assertIn(12 * 3600, anchors(90000))
        self.assertIn(48 * 3600, anchors(608400))
        # A rounded label never renames a measured duration.
        self.assertEqual(timeframe_info("7 days", 608400),
                         ("169h", 608400.0))


class Backfill(Case):
    def test_bounded_resume_idempotent_and_whole_ladder(self):
        # Three hourly events; the settled page is tiny on purpose,
        # so discovery alone would truncate every strike ladder.
        fake = FakeKalshi(hourly(3), page=4)
        t = self.hive(fake)
        now = BASE + 4 * 3600
        slices = []
        for _ in range(40):
            out = t.history_backfill_slice(
                now=now, days=0.25, max_kalshi_requests=2,
                budget_seconds=600, series_list=["KXBTCD"])
            slices.append(out)
            self.assertLessEqual(out["kalshi_requests"], 2, out)
            if out["up_to_date"]:
                break
        self.assertTrue(slices[-1]["up_to_date"], slices[-1])
        status = t.history_status()
        self.assertEqual(status["lengths"]["1h"]["done"], 3)
        self.assertEqual(status["records"], 15)   # 3 events, 5 bands
        # The nearest strike was judged, from the whole ladder --
        # never the far "no" strikes a settled page starts with.
        rows = self.farm.q("SELECT * FROM kalshi_history_calibration")
        self.assertTrue(all(r["target"] == 65000 for r in rows))
        self.assertTrue(all(r["outcome_up"] == 0 for r in rows))
        self.assertTrue(all(0 < r["predicted_up"] < 1 for r in rows))
        candles = self.farm.q("SELECT * FROM kalshi_history_candles")
        self.assertEqual(len(candles), 3 * 60)
        self.assertTrue(all(c["btc_close"] == btc_at(c["ts"])
                            for c in candles))
        # Idempotent: up to date means zero further requests, and a
        # due slice inside ten minutes also asks for nothing.
        calls = len(fake.calls)
        out = t.history_backfill_slice(now=now, days=0.25,
                                       series_list=["KXBTCD"])
        self.assertTrue(out["up_to_date"])
        self.assertEqual(t.history_due_slice(now=now + 60)
                         ["kalshi_requests"], 0)
        self.assertEqual(len(fake.calls), calls)
        self.assertEqual(t.history_status()["records"], 15)

    def test_429_stops_the_slice_and_a_saved_pause_asks_nothing(self):
        fake = FakeKalshi(hourly(3), fail_on=2)
        t = self.hive(fake)
        now = BASE + 4 * 3600
        out = t.history_backfill_slice(now=now, days=0.25,
                                       budget_seconds=600,
                                       series_list=["KXBTCD"])
        self.assertTrue(out["paused"], out)
        self.assertEqual(len(fake.calls), 2)      # nothing after the 429
        # Work finished before it is saved, and resumes.
        self.farm.set_setting("trading_kalshi_paused_until",
                              repr(float(now + 3600)))
        out = t.history_backfill_slice(now=now, days=0.25,
                                       series_list=["KXBTCD"])
        self.assertTrue(out["paused"])
        self.assertEqual(len(fake.calls), 2)      # zero calls paused
        self.farm.set_setting("trading_kalshi_paused_until", "")
        fake.fail_on = None
        self.drain(t, now, 0.25)
        self.assertEqual(t.history_status()["records"], 15)
        # Emergency Stop blocks a download the same way.
        self.farm.set_setting("farm_stopped", "1")
        calls = len(fake.calls)
        self.assertTrue(t.history_backfill_slice(
            now=now + 86400, series_list=["KXBTCD"])["stopped"])
        self.assertEqual(len(fake.calls), calls)

    def test_missing_candle_is_a_gap_never_a_substitute_strike(self):
        close = BASE + 3600
        fake = FakeKalshi(hourly(1),
                          missing={("KXBTCD-H000-T65000", close - 1800)})
        t = self.hive(fake)
        self.drain(t, BASE + 2 * 3600, 0.25)
        rows = self.farm.q("SELECT * FROM kalshi_history_calibration")
        self.assertEqual(len(rows), 4)
        self.assertNotIn("15 to 60 minutes", [r["bucket"] for r in rows])
        gaps = self.farm.q("SELECT * FROM kalshi_history_gaps")
        self.assertEqual([(g["kind"], g["bucket"]) for g in gaps],
                         [("no-candle", "15 to 60 minutes")])
        self.assertIn("no other strike was substituted", gaps[0]["detail"])

    def test_batch_missing_falls_back_series_aware(self):
        fake = FakeKalshi(hourly(1), batch_missing=True)
        t = self.hive(fake)
        self.drain(t, BASE + 2 * 3600, 0.25)
        self.assertIn("single:KXBTCD", fake.calls)
        self.assertEqual(t.history_status()["records"], 5)
        self.assertTrue(all(
            r["endpoint"] == "historical" for r in self.farm.q(
                "SELECT endpoint FROM kalshi_history_candles")))

    def test_fast_and_week_lengths_keep_their_own_names(self):
        events = {"KXBTC5M-F0": event_markets(
                      "KXBTC5M", "KXBTC5M-F0", BASE, BASE + 300,
                      targets=(65000,)),
                  "KXBTCD-W0": event_markets(
                      "KXBTCD", "KXBTCD-W0", BASE, BASE + 608400)}
        t = self.hive(FakeKalshi(events))
        now = BASE + 608400 + 3600
        self.drain(t, now, 8, series=("KXBTCD", "KXBTC5M"), budget=400)
        lengths = t.history_status()["lengths"]
        self.assertEqual(lengths["5m"]["done"], 1)
        self.assertEqual(lengths["169h"]["done"], 1)
        self.assertEqual(sum(lengths["5m"]["records"].values()), 2)
        self.assertEqual(sum(lengths["169h"]["records"].values()), 7)
        # A week of real minute prices for the judged strike.
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM kalshi_history_candles "
            "WHERE event_ticker='KXBTCD-W0'")["c"], 608400 // 60)


class Calibration(Case):
    def filled(self, count=24):
        fake = FakeKalshi(hourly(count))
        t = self.hive(fake)
        now = BASE + (count + 1) * 3600
        self.drain(t, now, 2, budget=400)
        return t, now

    def candidate(self, t, now):
        close = now + 1800
        snap = {"ticker": "KXBTCD-NEXT-T65000", "ts": now,
                "standin": 65000.0, "coinbase": 65000.0,
                "kraken": 65000.0, "bitstamp": 65000.0,
                "yes_bid": 0.48, "yes_ask": 0.50, "no_bid": 0.50,
                "no_ask": 0.52, "seconds_left": 1800}
        window = {"ticker": snap["ticker"], "event_ticker": "KXBTCD-NEXT",
                  "open_ts": close - 3600, "close_ts": close,
                  "target": 65000.0, "series": "KXBTCD"}
        book = {"ticker": snap["ticker"], "receipt_ts": now, "id": 1,
                "yes": [[0.48, 1000]], "no": [[0.50, 1000]]}
        return t.picks.kalshi_candidate(
            snap, window, book, now, timeframe="1 hours",
            series="KXBTCD", model={"prob": 0.70, "vol": 0.0001})

    def test_history_changes_a_future_pick_bar_and_size(self):
        fake = FakeKalshi(hourly(24))
        t = self.hive(fake)
        now = BASE + 25 * 3600
        before = self.candidate(t, now)
        self.assertEqual(before["evidence_n"], 0)
        self.drain(t, now, 2, budget=400)
        after = self.candidate(t, now)
        # The model said about a coin flip 24 times at this length
        # and time left and Up never happened: the same 70 percent
        # chance is corrected down, shrunk by the sample, the bar
        # rises with the measured uncertainty, and Kelly sizes less.
        self.assertEqual(after["evidence_n"], 24)
        self.assertIn("downloaded history", after["evidence_source"])
        self.assertLess(after["calibrated_prob"],
                        before["calibrated_prob"])
        self.assertGreater(after["calibrated_prob"], 0.70 - 0.5)
        self.assertEqual(after["min_edge"], 0.0)  # no stacked bar; p_used carries it
        limits = 1000.0
        self.assertLess(kelly_dollars(after, limits)[0],
                        kelly_dollars(before, limits)[0])

    def test_lengths_never_borrow_and_no_lookahead(self):
        t, now = self.filled()
        for tf in ("25h", "5m", "15m"):
            out = t.calibrated_probability(
                0.7, timeframe=tf, seconds_left=1800, now=now,
                include_history=False, same_timeframe_only=True)
            self.assertEqual(out["n"], 0, (tf, out))
        # Before the first settlement was known, the downloaded
        # record teaches nothing, however much of it is saved.
        first = self.farm.one(
            "SELECT MIN(outcome_ts) m FROM kalshi_history_calibration")
        records = [r for r in t.calibration_records(
            first["m"] - 1, include_history=False)
            if r["source"] == "downloaded history"]
        self.assertEqual(records, [])
        # Every chance was decided before its outcome was known.
        self.assertTrue(all(r["ts"] < r["outcome_ts"] for r in
                            t.calibration_records(now,
                                                  include_history=False)))

    def test_live_and_downloaded_count_together(self):
        t, now = self.filled()
        close = BASE - 3600
        t.upsert_window({"ticker": "KXBTCD-LIVE", "event_ticker": "L",
                         "open_ts": close - 3600, "close_ts": close,
                         "target": 65000.0, "status": "settled",
                         "result": "yes", "settlement_ts": close + 60,
                         "source": "scout"})
        self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,model_prob,numbers,outcome_ts) "
            "VALUES(?,'kalshi','KXBTCD-LIVE',?,'yes','refused',0.5,0.8,"
            "?,?)", (close - 1800, MAIN_RULE,
                     json.dumps({"asset": "BTC", "timeframe": "1h",
                                 "seconds_left": 1800}), close + 60))
        out = t.calibrated_probability(
            0.7, timeframe="1h", seconds_left=1800, now=now,
            include_history=False, same_timeframe_only=True)
        self.assertEqual(out["n"], 25)       # 24 downloaded, 1 live
        self.assertIn("live picks and downloaded history", out["source"])


if __name__ == "__main__":
    unittest.main()
