"""v1.8 Kalshi: minute priority, real book truth, rotating longer.

Fake public data only, counted call by call, paper only. The shapes
are the live ones: a 1-hour pick pending while its broad lane slept
for minutes, shown quotes lagging tight real books by 4 to 96 cents,
and one best longer ticker standing in front of every other length.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.trading import (PRIORITY_CADENCE, PublicDataError,
                                TradingHive, iso)

NOW = 1_800_000_000.0
LIMITS = {"allowance": "1000", "per_trade": "200", "exposure": "400",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "150", "vault_pct": "25"}
BOOK = {"orderbook_fp": {"yes_dollars": [["0.5700", "1000"]],
                         "no_dollars": [["0.4000", "1000"]]}}  # ask 60c


def market(ticker, opened, close, target=65000.0, result="",
           yes_bid=.57, yes_ask=.60):
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0],
            "open_time": iso(opened), "close_time": iso(close),
            "floor_strike": target, "strike_type": "greater",
            "status": "settled" if result else "open", "result": result,
            "expiration_value": 65100 if result else None,
            "settlement_ts": iso(close + 60) if result else None,
            "volume_fp": "1000", "yes_bid_dollars": str(yes_bid),
            "yes_ask_dollars": str(yes_ask), "no_bid_dollars": ".40",
            "no_ask_dollars": ".43", "last_price_dollars": ".58"}


class Fake:
    """One counted public client. Every call advances both clocks
    the way pacing plus a reply really would."""

    def __init__(self, case):
        self.case = case
        self.calls = []
        self.live = market("KXBTC15M-LIVE", NOW - 300, NOW + 600)
        self.open_rows = {}
        self.settled_rows = {}
        self.books = {}
        self.rate_limit_books = set()
        self.step = 2.0

    def _call(self, call):
        self.calls.append(call)
        self.case.clock[0] += self.step
        self.case.wall[0] += self.step

    def open_market(self, now=None):
        self._call(("main-open",))
        return self.live

    def orderbook(self, ticker, depth=50):
        self._call(("book", ticker))
        if ticker in self.rate_limit_books:
            raise PublicDataError("slow down (429)", rate_limited=True)
        return self.books.get(ticker, BOOK)

    def markets(self, status, limit=100, cursor=""):
        self._call(("main", status))
        return {"markets": []}

    def series_crypto(self):
        self._call(("series",))
        return {"series": [{"ticker": t, "title": t, "category": "Crypto"}
                           for t in ("KXBTC15M", "KXBTC5M", "KXBTCD")]}

    def markets_series(self, series, status="open", limit=1000,
                       tickers=None, **kw):
        self._call(("markets", series, status, limit,
                    tuple(tickers or ())))
        rows = (self.open_rows if status == "open"
                else self.settled_rows).get(series, [])
        if tickers:
            rows = [r for r in rows if r["ticker"] in tickers]
        return {"markets": rows}

    def book_tickers(self):
        return [c[1] for c in self.calls if c[0] == "book"]


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = Farm(Path(self.tmp.name) / "data")
        qualify_test_strategies(self.farm)  # test proof fixture
        self.clock, self.wall = [1000.0], [NOW]
        self.client = Fake(self)

        def feeds(url):
            if "coinbase" in url:
                return {"price": "65000", "time": iso(self.wall[0])}
            if "kraken" in url:
                return {"error": [], "result": {"XXBTZUSD": {"c": ["65010"]}}}
            return {"last": "64990", "timestamp": str(int(self.wall[0]))}
        self.t = TradingHive(self.farm, self.client, feeds)
        self.farm.trading = self.t
        self.t._monotonic = lambda: self.clock[0]
        self.t._wall = lambda: self.wall[0]
        self.t.model_view = lambda snap, window, now=None: {
            "prob": 0.75, "vol": 0.00005}
        self.t.setup_evidence = lambda: {}
        self.p = self.t.picks
        self.p.save_settings(LIMITS)
        self.p.set_enabled(True)
        # Downloaded calibration fixture: a length with evidence 0
        # is shadow only now, so these live-lane shapes carry a
        # 30-market record.
        _real_calibration = self.p._calibration
        def _calibration(rule, model, price, *a, **kw):
            out = _real_calibration(rule, model, price, *a, **kw)
            return out if out[2] else (model, 0.05, 30, 0.0,
                                       "downloaded history fixture")
        self.p._calibration = _calibration
        for ticker in ("KXBTC15M", "KXBTC5M", "KXBTCD"):
            self.farm.ex("INSERT OR REPLACE INTO scout_series(ticker) "
                         "VALUES(?)", (ticker,))
        self.farm.set_setting("trading_scout_series_ts", repr(NOW))
        # v2.4.8: Kalshi picks are sized by the sizing worker
        # from the family's own measured record (sizing.py); a
        # family with no record stands down at $0.  Seed the
        # per-$ proof record the worker reads for the Dynamic
        # swarm family (positive, positive lower bound) and the
        # Kalshi platform's own starting cash (the farm's
        # one-time platform migration ran before these typed
        # limits were saved, so pin it directly, as
        # test_paper_money does), throwaway database only.
        from agent_farm.control import record_proof
        from agent_farm.picks import MAIN_RULE
        record_proof(self.farm, MAIN_RULE, 200, 0.05, 0.02, 5.0,
                     data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees", now=NOW)
        from agent_farm.money import PLATFORMS
        self.farm.ex("CREATE TABLE IF NOT EXISTS "
                     "platform_accounts(platform TEXT PRIMARY "
                     "KEY, start REAL NOT NULL, ts REAL NOT NULL)")
        for plat in PLATFORMS:
            self.farm.ex(
                "INSERT INTO platform_accounts(platform,start,"
                "ts) VALUES(?,?,?) ON CONFLICT(platform) DO "
                "UPDATE SET start=excluded.start",
                (plat, 1000.0 if plat == "kalshi" else 0.0, NOW))

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()

    def lanes_not_due(self, now=NOW):
        self.farm.set_setting("trading_fast_markets_ts", repr(now))
        self.farm.set_setting("trading_scout_markets_ts", repr(now))

    def snap(self, ts=NOW, ticker=None, yes_ask=.60, no_ask=.43, **kw):
        return dict({"ticker": ticker, "ts": ts, "standin": 65000.0,
                     "coinbase": 65000.0, "kraken": 65010.0,
                     "bitstamp": 64990.0, "feeds_json": "[]",
                     "yes_ask": yes_ask, "no_ask": no_ask}, **kw)

    def book(self, ts=NOW, ticker="W1", yes=None, no=None):
        return {"id": int(ts) % 100000, "ticker": ticker,
                "receipt_ts": ts,
                "yes": [[0.57, 1000]] if yes is None else yes,
                "no": [[0.40, 1000]] if no is None else no}

    def window(self, ticker, close, duration=3600):
        return {"ticker": ticker, "event_ticker": ticker,
                "open_ts": close - duration, "close_ts": close,
                "target": 65000.0, "status": "open", "result": "",
                "source": "scout"}

    def pending_longer(self, ticker="KXBTCD-HOUR", close=NOW + 2700,
                       at=NOW - 60):
        self.client.open_rows.setdefault("KXBTCD", []).append(
            market(ticker, close - 3600, close))
        # Legacy pending row; new approvals fill now, but the
        # priority minute must still rescue an older pending pick.
        self.t.upsert_window(self.window(ticker, close))
        c = self.p.kalshi_candidate(
            self.snap(at, ticker), self.window(ticker, close),
            self.book(at + 5, ticker), at + 5, timeframe="1h",
            series="KXBTCD", model={"prob": 0.75, "vol": 0.00005},
            poll_cadence=PRIORITY_CADENCE)
        pid = self.p.evaluate([c], at + 5)[0]["id"]
        self.assertEqual(self.pick(pid)["state"], "pending")
        return pid

    def open_pick(self, ticker, close=NOW + 7200, duration=86400):
        self.t.upsert_window(self.window(ticker, close, duration))
        plan = {"dollars": 60.0, "stop_loss_dollars": 20.0,
                "profit_dollars": 20.0, "stop_chance": 0.38,
                "exit_seconds_left": 60, "pause_age_seconds": 90,
                "pause_apart_seconds": 30}
        return self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,dollars,filled,remaining,avg_price,fee,"
            "fill_ts,plan,monitor_state,numbers) VALUES(?,"
            "'kalshi',?,'Dynamic swarm','yes','open',0.60,60,100,"
            "100,0.60,1.0,?,?,'HOLD',?)",
            (NOW - 600, ticker, NOW - 300, json.dumps(plan),
             json.dumps({"timeframe": "1d", "asset": "BTC"})))

    def pick(self, pid):
        return self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                             (pid,))


class PriorityMinute(Case):
    def test_pending_longer_next_minute_no_broad_scout_no_new_pick(self):
        pid = self.pending_longer()
        self.lanes_not_due()
        r = self.t.poll_once(now=NOW)
        self.assertEqual(self.client.calls, [
            ("main-open",), ("book", "KXBTC15M-LIVE"),
            ("markets", "KXBTCD", "open", 10, ("KXBTCD-HOUR",)),
            ("book", "KXBTCD-HOUR")])   # by name, no page, no scout
        self.assertEqual(r.priority["checked"], ["KXBTCD-HOUR"])
        self.assertEqual(self.pick(pid)["state"], "open")  # really filled
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM dynamic_picks "
            "WHERE symbol='KXBTCD-HOUR'")["c"], 1)  # nothing new judged

    def test_open_longer_monitored_every_minute(self):
        pid = self.open_pick("KXBTCD-DAY")
        self.client.open_rows["KXBTCD"] = [
            market("KXBTCD-DAY", NOW + 7200 - 86400, NOW + 7200)]
        self.lanes_not_due()
        for at in (NOW, NOW + 60):
            self.wall[0] = at
            r = self.t.poll_once(now=at)
            self.assertEqual(r.priority["checked"], ["KXBTCD-DAY"])
            self.assertEqual(
                r.priority["results"]["KXBTCD-DAY"]["monitored"],
                [(pid, "HOLD")])
        self.assertEqual(self.client.book_tickers().count("KXBTCD-DAY"), 2)

    def test_429_pause_zero_calls_and_mid_cycle_429_stops_broad(self):
        self.pending_longer()
        self.farm.set_setting("trading_kalshi_paused_until",
                              repr(NOW + 900))
        r = self.t.poll_once(now=NOW)
        self.assertIn("paused", r.skipped)
        self.assertEqual(self.client.calls, [])   # zero, main included

        self.setUp()
        self.pending_longer()
        self.client.rate_limit_books = {"KXBTCD-HOUR"}
        self.client.open_rows["KXBTC5M"] = [
            market("KXBTC5M-CUR", NOW - 120, NOW + 180)]
        r = self.t.poll_once(now=NOW)   # broad lanes due, never reached
        self.assertIn("429", r.priority["error"])
        self.assertEqual([c[0] for c in self.client.calls],
                         ["main-open", "book", "markets", "book"])
        self.assertIsNone(r.fast)

    def test_no_duplicate_main_priority_or_scout_book(self):
        self.open_pick("KXBTC15M-LIVE", NOW + 600, 900)
        self.pending_longer()
        self.client.open_rows["KXBTC5M"] = [
            market("KXBTC5M-CUR", NOW - 120, NOW + 180)]
        self.client.open_rows["KXBTCD"] += [
            market("KXBTCD-DAY", NOW - 3600, NOW + 86400),
            market("KXBTCD-WEEK", NOW - 3600, NOW + 7 * 86400)]
        r = self.t.poll_once(now=NOW)
        books = self.client.book_tickers()
        self.assertEqual(len(books), len(set(books)), books)
        self.assertEqual(books[:3], ["KXBTC15M-LIVE", "KXBTCD-HOUR",
                                     "KXBTC5M-CUR"])
        self.assertNotIn("KXBTCD-HOUR", r.scout["candidates"])

    def test_many_markets_bounded_and_rotating(self):
        rows = []
        for i in range(10):
            ticker = "KXBTCD-M%02d" % i
            self.open_pick(ticker)
            rows.append(market(ticker, NOW + 7200 - 86400, NOW + 7200,
                               target=64000 + i * 100))
        self.client.open_rows["KXBTCD"] = rows
        self.lanes_not_due()
        r = self.t.poll_once(now=NOW)
        self.assertEqual((r.priority["books"], len(r.priority["deferred"])),
                         (8, 2))
        self.assertIn("rotate first", r.priority["detail"])
        deferred = r.priority["deferred"]
        self.wall[0] = NOW + 60
        self.lanes_not_due(NOW + 60)
        r = self.t.poll_once(now=NOW + 60)
        self.assertEqual(r.priority["checked"][:2], deferred)

    def test_emergency_stop_open_longer_at_minute_pace(self):
        pid = self.open_pick("KXBTCD-DAY")
        self.client.open_rows["KXBTCD"] = [
            market("KXBTCD-DAY", NOW + 7200 - 86400, NOW + 7200)]
        self.lanes_not_due()       # broad lane checked moments ago
        self.t.stop_all(NOW - 10)
        r = self.t.poll_once(now=NOW)
        self.assertEqual(r.priority["checked"], ["KXBTCD-DAY"])
        self.assertEqual(self.client.book_tickers(), ["KXBTCD-DAY"])
        self.assertEqual(self.pick(pid)["state"], "open")  # not dumped

    def test_missing_settled_by_name_and_legacy_pending_fills(self):
        pid = self.pending_longer("KXBTCD-GONE", NOW + 2700)
        self.client.open_rows["KXBTCD"] = [
            market("KXBTCD-LEGACY", NOW - 900, NOW + 2700)]
        self.client.settled_rows["KXBTCD"] = [
            market("KXBTCD-GONE", NOW - 900, NOW + 2700, result="yes")]
        self.t.save_settings({"paper_money": "100", "contracts": "5",
                              "min_edge_pct": "0", "vault_pct": "25",
                              "entry_minutes_left": "7"})
        self.t.upsert_window(self.window("KXBTCD-LEGACY", NOW + 2700))
        self.farm.ex(
            "INSERT INTO kalshi_paper_orders(book,ticker,side,requested,"
            "decision_ts,decision_ask,state) VALUES('kalshi-15m-paper',"
            "'KXBTCD-LEGACY','yes',5,?,0.60,'pending')", (NOW - 60,))
        self.lanes_not_due()
        r = self.t.poll_once(now=NOW)
        self.assertEqual(r.priority["settled"], 1)
        self.assertEqual(self.pick(pid)["state"], "no_fill")
        self.assertEqual(self.t.paper_orders()[0]["state"], "filled")
        settled = [c for c in self.client.calls if c[0] == "markets"
                   and c[2] == "settled"]
        self.assertEqual(settled[0][4], ("KXBTCD-GONE",))


class BookIsTruth(Case):
    def candidate(self, snap, book, close=NOW + 600, prob=0.75,
                  ticker="W1"):
        return self.p.kalshi_candidate(
            snap, self.window(ticker, close, 900), book, NOW,
            model={"prob": prob, "vol": 0.00005})

    def test_fresh_book_and_spot_lagging_quote_passes_everywhere(self):
        # Entry: quote 49, real ask 60 -- the live 11-cent shape.
        c = self.candidate(self.snap(NOW, "W1", yes_ask=.49),
                           self.book(NOW + 5))
        self.assertIsNone(c["data_check_error"])
        self.assertEqual(c["quote_lag_cents"], 11.0)
        pid = self.p.evaluate([c], NOW + 5)[0]["id"]
        roles = {r["role"]: r for r in self.p.role_records(pid)}
        self.assertEqual(roles["Data Check"]["verdict"], "pass")
        self.assertIn("lagged the real book by 11.0 cents",
                      roles["Data Check"]["reason"])
        # Fill recheck: quote still lagging, book and spot fresh.
        at = NOW + 60
        self.p.process_kalshi(self.snap(at, "W1", yes_ask=.53),
                              self.window("W1", NOW + 600, 900),
                              self.book(at + 5), at,
                              model={"prob": 0.75, "vol": 0.00005})
        row = self.pick(pid)
        self.assertEqual(row["state"], "open")
        self.assertIn("lagged the real book by 7.0 cents", row["reason"])
        # Open monitor: a lagging quote never pauses the trade.
        at = NOW + 120
        out = self.p.monitor_one(
            self.snap(at, "W1", yes_ask=.20),
            self.window("W1", NOW + 600, 900), self.book(at + 5),
            at + 5, model={"prob": 0.75, "vol": 0.00005})
        self.assertEqual(out, [(pid, "HOLD")])

    def test_live_refused_shapes_pass_data_check(self):
        # Read back from the 62 live refusals (report has the whole
        # summary): ticker side, quote, book ask/bid, seconds left.
        shapes = [("yes", .18, .11, .10, 493, 0.30),
                  ("yes", .26, .22, .21, 612, 0.38),
                  ("no", .53, .30, .29, 432, 0.30),
                  ("yes", .72, .31, .30, 252, 0.65),
                  ("no", .965, .003, .002, 12, 0.95),
                  ("yes", .53, .35, .34, 670, 0.45)]
        for i, (side, quote, ask, bid, left, prob) in enumerate(shapes):
            ticker = "R%d" % i
            yes = [[bid, 1000]] if side == "yes" else [[1 - ask, 1000]]
            no = [[1 - ask, 1000]] if side == "yes" else [[bid, 1000]]
            snap = self.snap(NOW, ticker, yes_ask=quote if side == "yes"
                             else .99, no_ask=quote if side == "no" else .99,
                             quote_ts=NOW + 2)
            c = self.candidate(snap, self.book(NOW + 5, ticker, yes, no),
                               NOW + left, prob, ticker)
            self.assertIsNone(c["data_check_error"], (shapes[i], c))
            self.assertEqual(c["side"], side)
            self.assertGreater(c["quote_lag_cents"], 3.0)

    def test_stale_mismatched_crossed_empty_still_refused(self):
        old_feed = json.dumps([
            {"name": "Coinbase", "price": 65000, "source_ts": NOW - 200,
             "fetched_ts": NOW, "error": ""},
            {"name": "Kraken", "price": 65010, "source_ts": None,
             "fetched_ts": NOW, "error": ""}])
        cases = [
            ("stale spot", self.snap(NOW - 200, "W1"), self.book(NOW)),
            ("stale book", self.snap(NOW, "W1"), self.book(NOW - 200)),
            ("apart", self.snap(NOW - 40, "W1"), self.book(NOW)),
            ("old feed", self.snap(NOW, "W1", feeds_json=old_feed),
             self.book(NOW + 5)),
            ("crossed", self.snap(NOW, "W1"),
             self.book(NOW + 5, yes=[[0.65, 1000]])),
            ("other snapshot", self.snap(NOW, "OTHER"), self.book(NOW + 5)),
        ]
        for name, snap, book in cases:
            with self.subTest(name):
                c = self.candidate(snap, book)
                self.assertIsNotNone(c["data_check_error"], c)
        self.assertIn("Coinbase price feed is",
                      self.candidate(cases[3][1], cases[3][2])
                      ["data_check_error"])
        wrong = self.candidate(self.snap(NOW, "W1"),
                               self.book(NOW + 5, "OTHER"))
        self.assertIn("another market", wrong["data_error"])
        empty = self.candidate(self.snap(NOW, "W1"),
                               self.book(NOW + 5, yes=[], no=[]))
        self.assertIn("nothing for sale", empty["data_error"])


class LongerRotation(Case):
    def page(self):
        rows = []
        for close, tag in ((NOW + 3600, "H"), (NOW + 7200, "T"),
                           (NOW + 86400, "D")):
            for i, target in enumerate((65000, 65200, 65400)):
                rows.append(market("KXBTCD-%s%d" % (tag, i),
                                   close - 3600, close, target=target))
        self.client.open_rows["KXBTCD"] = rows
        self.farm.ex("INSERT INTO scout_markets(ticker,series,result) "
                     "VALUES('KXBTCD-OLD','KXBTCD','yes')")

    def test_several_bounded_and_rotating(self):
        self.page()
        self.t.model_view = lambda snap, window, now=None: {
            "prob": 0.55, "vol": 0.00005}   # refused, never pending
        first = self.t.scout_kalshi(NOW, self.snap())
        self.assertEqual(first["candidates"],
                         ["KXBTCD-H0", "KXBTCD-T0", "KXBTCD-D0"])
        self.wall[0] = NOW + 301
        second = self.t.scout_kalshi(NOW + 301, self.snap(NOW + 301))
        self.assertEqual(second["books"], 3)
        self.assertFalse(set(first["candidates"])
                         & set(second["candidates"]))
        self.assertEqual(second["candidates"],
                         ["KXBTCD-H1", "KXBTCD-T1", "KXBTCD-D1"])

    def test_broad_yields_then_overdue_lane_is_not_starved(self):
        self.pending_longer()
        self.page()
        self.client.open_rows["KXBTCD"].append(
            market("KXBTCD-HOUR", NOW - 900, NOW + 2700))
        self.client.step = 6.0        # a slow, crowded minute
        self.farm.set_setting("trading_fast_markets_ts", repr(NOW))
        self.farm.set_setting("trading_scout_markets_ts", repr(NOW - 400))
        r = self.t.poll_once(now=NOW)
        self.assertEqual(r.priority["checked"], ["KXBTCD-HOUR"])
        self.assertTrue(r.scout["deferred"])
        self.assertEqual(float(self.farm.get_setting(
            "trading_scout_markets_ts")), NOW - 400)   # due time intact

        # Long overdue, the same crowded minute lets it start late
        # with only the books the deadline really has room for.
        self.setUp()
        self.pending_longer()
        self.page()
        self.client.open_rows["KXBTCD"].append(
            market("KXBTCD-HOUR", NOW - 900, NOW + 2700))
        self.client.step = 6.0
        self.farm.set_setting("trading_fast_markets_ts", repr(NOW))
        self.farm.set_setting("trading_scout_markets_ts", repr(NOW - 1300))
        r = self.t.poll_once(now=NOW)
        self.assertFalse(r.scout.get("deferred"))
        # The Kalshi deadline is 38s now (arbitrage keeps its slot
        # in every cycle), so this crowded minute really has room
        # for one of the three books and puts the rest off.
        self.assertEqual(r.scout["books"], 1)
        self.assertEqual(len(r.scout["deferred_candidates"]), 2)
        self.assertLessEqual(self.clock[0] - 1000.0, 38)


if __name__ == "__main__":
    unittest.main()
