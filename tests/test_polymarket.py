"""Polymarket shadow lane: parsing, pacing, timed 429 pause,
persistence, skip reasons, and no forced entries. All offline."""
import json
import sqlite3
import sys
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import polymarket as pm
from agent_farm.trading import PublicDataError

NOW = 1_800_000_000.0


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class FakeFarm:
    """The Farm shape the lane uses: db, lock, q/one/ex, settings."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.settings = {}

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def ex(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.lastrowid

    def get_setting(self, key, default=""):
        return self.settings.get(key, default)


def market(mid="1", **over):
    row = {
        "id": mid, "conditionId": "0xabc" + mid,
        "slug": "will-it-rain-" + mid,
        "question": "Will it rain tomorrow %s?" % mid,
        "category": "Weather", "endDate": iso(NOW + 86400),
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.40", "0.60"]',
        "clobTokenIds": '["111%s", "222%s"]' % (mid, mid),
        "active": True, "closed": False, "acceptingOrders": True,
        "enableOrderBook": True, "negRisk": False,
        "orderPriceMinTickSize": 0.01, "orderMinSize": 5,
        "bestBid": 0.39, "bestAsk": 0.41, "spread": 0.02,
        "liquidityNum": 50000.0, "volumeNum": 200000.0,
        "volume24hr": 30000.0, "lastTradePrice": 0.40,
        "feesEnabled": True,
        "feeSchedule": {"exponent": 1, "rate": 0.01,
                        "takerOnly": True, "rebateRate": 0.25},
        "events": [{"slug": "rain", "title": "Rain?",
                    "category": "Weather"}],
    }
    row.update(over)
    return row


def book(token="1111"):
    return {"market": "0xabc1", "asset_id": token,
            "timestamp": str(int(NOW * 1000)), "hash": "h1",
            "bids": [{"price": "0.38", "size": "10"},
                     {"price": "0.39", "size": "25"},
                     {"price": "1.40", "size": "5"}],
            "asks": [{"price": "0.43", "size": "9"},
                     {"price": "0.41", "size": "30"}],
            "min_order_size": "5", "tick_size": "0.01",
            "neg_risk": False, "last_trade_price": "0.40"}


class LaneCase(unittest.TestCase):
    def make(self, getter):
        self.farm = FakeFarm()
        self.wall = [NOW]
        self.calls = []

        def counting(url):
            self.calls.append((self.wall[0], url))
            return getter(url)

        self.lane = pm.PolymarketLane(
            self.farm, getter=counting, clock=lambda: self.wall[0],
            sleeper=lambda n: self.wall.__setitem__(0, self.wall[0] + n))
        return self.lane

    def count(self, table):
        return self.farm.one(
            "SELECT COUNT(*) AS n FROM %s" % table)["n"]


class TestParsingAndFees(unittest.TestCase):
    def test_gamma_string_lists_and_fields(self):
        r = pm.parse_market(market())
        self.assertEqual(r["outcomes"], ["Yes", "No"])
        self.assertEqual((r["price_0"], r["price_1"]), (0.40, 0.60))
        self.assertEqual(r["token_ids"], ["1111", "2221"])
        self.assertEqual(r["fee_rate"], 0.01)
        self.assertEqual(r["end_ts"], NOW + 86400)
        self.assertEqual(r["event_title"], "Rain?")

    def test_v2_position_ids_win_and_fee_free_is_zero(self):
        r = pm.parse_market(market(
            version="v2", positionIds=["p1", "p2"],
            feesEnabled=False, feeSchedule={}))
        self.assertEqual(r["token_ids"], ["p1", "p2"])
        self.assertEqual(r["fee_rate"], 0.0)

    def test_official_fee_table_and_unknowns(self):
        # docs.polymarket.com/trading/fees, 100 shares.
        self.assertEqual(pm.taker_fee(100, 0.50, 0.05), 1.25)
        self.assertEqual(pm.taker_fee(100, 0.50, 0.01), 0.25)
        self.assertEqual(pm.taker_fee(100, 0.30, 0.05), 1.05)
        self.assertEqual(pm.taker_fee(100, 0.70, 0.05), 1.05)
        self.assertEqual(pm.taker_fee(100, 0.10, 0.05), 0.45)
        self.assertEqual(pm.taker_fee(100, 0.50, 0.0), 0.0)
        self.assertIsNone(pm.taker_fee(100, 0.50, None))
        self.assertIsNone(pm.taker_fee(100, 0.50, 0.05, exponent=2))

    def test_orderbook_sorted_best_first_ms_timestamp(self):
        b = pm.parse_orderbook(book())
        self.assertEqual(b["best_bid"], 0.39)
        self.assertEqual(b["best_ask"], 0.41)
        self.assertEqual(b["book_ts"], NOW)
        self.assertEqual(len(b["bids"]), 2)   # impossible 1.40 dropped

    def test_skip_reasons_and_ranking(self):
        rows = [pm.parse_market(market("1")),
                pm.parse_market(market("2", spread=0.30,
                                       liquidityNum=10.0)),
                pm.parse_market(market("3", closed=True)),
                pm.parse_market(market("4", feeSchedule={})),
                pm.parse_market(market("5", spread=0.01,
                                       bestBid=0.395, bestAsk=0.405))]
        clean, skipped = pm.scan_markets(rows, NOW)
        self.assertEqual([r["market_id"] for r in clean], ["5", "1", "2"])
        why = {r["market_id"]: " ".join(r["skip_reasons"])
               for r in skipped}
        self.assertIn("closed", why["3"])
        self.assertIn("fee schedule unknown", why["4"])


class TestPacingBudgetPause(LaneCase):
    def test_spacing_and_persisted_ledger(self):
        lane = self.make(lambda url: [])
        lane.client.get(pm.GAMMA_BASE + "/markets")
        lane.client.get(pm.CLOB_BASE + "/book?token_id=1")
        self.assertEqual([t for t, _u in self.calls],
                         [NOW, NOW + pm.REQUEST_INTERVAL])
        rows = self.farm.q("SELECT * FROM polymarket_requests")
        self.assertEqual([r["outcome"] for r in rows], ["ok", "ok"])

    def test_budget_denied_without_network(self):
        farm = FakeFarm()
        calls = []
        client = pm.PolymarketClient(
            farm, getter=lambda u: calls.append(u) or [],
            clock=lambda: NOW, sleeper=lambda n: None,
            interval=0, budgets=((60, 2), (3600, 10)))
        client.get(pm.GAMMA_BASE + "/a")
        client.get(pm.GAMMA_BASE + "/b")
        with self.assertRaises(PublicDataError) as c:
            client.get(pm.GAMMA_BASE + "/c")
        self.assertTrue(c.exception.budget)
        self.assertEqual(len(calls), 2)

    def test_429_timed_pause_zero_requests_then_expired_resumes(self):
        state = {"fail": True}

        def getter(url):
            if state["fail"]:
                raise urllib.error.HTTPError(url, 429, "no", {}, None)
            return []

        lane = self.make(getter)
        with self.assertRaises(PublicDataError) as c:
            lane.client.get(pm.GAMMA_BASE + "/markets")
        self.assertTrue(c.exception.rate_limited)
        until = lane.client.paused_until()
        self.assertEqual(until, NOW + 300)
        self.assertEqual(len(self.calls), 1)      # no inline retry
        # Both hosts are stopped, with zero requests during the pause.
        for url in (pm.GAMMA_BASE + "/markets",
                    pm.CLOB_BASE + "/book?token_id=1"):
            with self.assertRaises(PublicDataError):
                lane.client.get(url)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(lane.poll_cycle(now=NOW + 60)["status"],
                         "paused")
        self.assertEqual(len(self.calls), 1)
        # Expired: the next check simply runs again by itself.
        state["fail"] = False
        self.wall[0] = until + 1
        self.assertEqual(lane.client.get(pm.GAMMA_BASE + "/markets"), [])
        self.assertEqual(len(self.calls), 2)

    def test_retry_after_and_escalation_and_403(self):
        codes = [(429, {"Retry-After": "800"}), (429, {}), (403, {})]

        def getter(url):
            code, headers = codes.pop(0)
            raise urllib.error.HTTPError(url, code, "no", headers, None)

        lane = self.make(getter)
        with self.assertRaises(PublicDataError):
            lane.client.get(pm.GAMMA_BASE + "/markets")
        self.assertEqual(lane.client.paused_until(), NOW + 800)
        self.wall[0] = lane.client.paused_until() + 1
        with self.assertRaises(PublicDataError):
            lane.client.get(pm.GAMMA_BASE + "/markets")
        self.assertEqual(lane.client.paused_until(),
                         self.wall[0] + 900)      # streak 2 escalates
        self.wall[0] = lane.client.paused_until() + 1
        with self.assertRaises(PublicDataError) as c:
            lane.client.get(pm.CLOB_BASE + "/book?token_id=1")
        self.assertTrue(c.exception.rate_limited)  # 403 block stops too
        self.assertEqual(lane.client.paused_until(),
                         self.wall[0] + 1800)


class TestPollAndTab(LaneCase):
    def getter(self, page):
        def get(url):
            if "/book?" in url:
                return book()
            self.assertIn("active=true", url)
            self.assertIn("closed=false", url)
            return page
        return get

    def test_bounded_poll_persists_shadow_only_no_entries(self):
        page = [market("1"), market("2", spread=0.01),
                market("3", spread=0.40), market("4")]
        lane = self.make(self.getter(page))
        out = lane.poll_cycle(now=NOW, max_requests=3, book_count=10)
        self.assertTrue(out["ok"])
        self.assertEqual(out["requests"], 3)      # 1 page + 2 books
        self.assertEqual((out["markets"], out["clean"], out["skipped"],
                          out["books"]), (4, 4, 0, 2))
        self.assertEqual(self.count("polymarket_markets"), 4)
        self.assertEqual(self.count("polymarket_snapshots"), 4)
        self.assertEqual(self.count("polymarket_orderbooks"), 2)
        self.assertEqual(self.count("polymarket_shadow"), 4)
        self.assertEqual(self.count("polymarket_requests"), 3)
        # No entry, order, fill or paper-capital table exists at all.
        tables = {r["name"] for r in self.farm.q(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse([t for t in tables if any(
            w in t for w in ("paper", "order_", "fill", "pick",
                             "campaign")) and t != "polymarket_orderbooks"])
        status = lane.status(now=NOW + 60)
        self.assertTrue(status["running"])
        self.assertFalse(status["stale"])
        self.assertEqual((status["entries"], status["paper_capital"]),
                         (0, 0.0))
        self.assertEqual(status["markets_watched"], 4)
        self.assertEqual(status["best_markets"][0]["market_id"], "2")
        self.assertEqual(status["best_markets"][0]["yes_price"], 0.40)
        self.assertEqual(status["skipped"], [])
        self.assertIn("not a pick", status["text"])
        # A second poll the same day adds snapshots, not shadow copies.
        self.wall[0] = NOW + 600
        lane.poll_cycle(now=NOW + 600, max_requests=1)
        self.assertEqual(self.count("polymarket_shadow"), 4)
        self.assertEqual(self.count("polymarket_snapshots"), 8)

    def test_deadline_and_stop_make_zero_requests(self):
        lane = self.make(self.getter([market()]))
        out = lane.poll_cycle(now=NOW, deadline_ts=NOW + 1)
        self.assertEqual(out["requests"], 0)
        self.assertEqual(self.calls, [])
        self.farm.settings["trading_stopped"] = "1"
        self.assertEqual(lane.poll_cycle(now=NOW)["status"], "stopped")
        self.assertEqual(self.calls, [])

    def test_429_mid_cycle_keeps_page_and_stops(self):
        def get(url):
            if "/book?" in url:
                raise urllib.error.HTTPError(url, 429, "no", {}, None)
            return [market("1"), market("2")]

        lane = self.make(get)
        out = lane.poll_cycle(now=NOW)
        self.assertEqual(out["status"], "paused")
        self.assertEqual(out["requests"], 2)
        self.assertEqual(self.count("polymarket_markets"), 2)
        again = lane.poll_cycle(now=NOW + 60)
        self.assertEqual(again["requests"], 0)
        self.assertEqual(len(self.calls), 2)

    def test_budget_cut_tail_still_counts_completed_check(self):
        # 2026-12-19 (XP overnight): the discovery page and one book
        # land, then the check's deadline refuses the next book.
        # The work that was saved is a completed check: last_ok
        # must advance, with the cut noted -- not a failed cycle.
        lane = self.make(self.getter([market("1"), market("2")]))
        out = lane.poll_cycle(now=NOW, deadline_ts=NOW + 9)
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["requests"], 2)      # page + one book
        self.assertEqual(out["books"], 1)
        self.assertTrue(out["notes"])
        self.assertEqual(lane.client.state()["last_ok"], NOW)

    def test_book_reset_does_not_fail_completed_check(self):
        # A connection reset on a position/watch book skips that
        # book; the saved discovery page still completes the check.
        def get(url):
            if "/book?" in url:
                raise urllib.error.URLError(
                    ConnectionResetError(104,
                                         "Connection reset by peer"))
            return [market("1"), market("2")]

        lane = self.make(get)
        out = lane.poll_cycle(now=NOW)
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["markets"], 2)
        self.assertEqual(out["books"], 0)
        self.assertIn("reset", " ".join(out["notes"]).lower())
        self.assertEqual(lane.client.state()["last_ok"], NOW)

    def test_page_reset_still_fails_check(self):
        # The discovery page itself is core: if it cannot be
        # fetched, the check honestly did not happen.
        def get(url):
            if "/book?" in url:
                return book()
            raise urllib.error.URLError(
                ConnectionResetError(104, "Connection reset by peer"))

        lane = self.make(get)
        out = lane.poll_cycle(now=NOW)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "error")
        self.assertIsNone(lane.client.state()["last_ok"])

    def test_page_deadline_refusal_reports_budget_not_http(self):
        # A page never attempted because the check's time ran out
        # is a budget outcome, not a fake "answered HTTP nothing".
        lane = self.make(self.getter([market()]))
        out = lane.poll_cycle(now=NOW, deadline_ts=NOW + 1)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "budget")
        self.assertEqual(out["requests"], 0)
        self.assertNotIn("HTTP", out["text"])

    def test_search_filter_and_shadow_grading(self):
        page = [market("1"),
                market("2", question="Will the team win?",
                       category="Sports", slug="team-win")]
        lane = self.make(self.getter(page))
        lane.poll_cycle(now=NOW, max_requests=1)
        self.assertEqual([r["market_id"] for r in
                          lane.search_markets("team")], ["2"])
        self.assertEqual([r["market_id"] for r in
                          lane.search_markets(category="weather")],
                         ["1"])
        self.assertEqual(lane.grade_shadow(now=NOW)["graded"], 0)
        # Later seen closed and decided: graded, never guessed before.
        self.farm.ex("UPDATE polymarket_markets SET closed=1 "
                     "WHERE market_id='1'")
        self.farm.ex(
            "INSERT INTO polymarket_snapshots(ts,market_id,price_0,"
            "price_1,clean,skip_reasons_json) VALUES(?,?,?,?,0,?)",
            (NOW + 90000, "1", 1.0, 0.0, json.dumps(["closed"])))
        self.assertEqual(lane.grade_shadow(now=NOW + 90000)["graded"], 1)
        row = self.farm.one("SELECT * FROM polymarket_shadow "
                            "WHERE market_id='1'")
        self.assertEqual((row["state"], row["outcome"]),
                         ("graded", 1.0))
        self.assertAlmostEqual(row["brier"], 0.36)

    def test_status_shows_last_page_not_all_history(self):
        pages = [[market("1"), market("2")], [market("3")]]
        lane = self.make(lambda url: pages.pop(0))
        lane.poll_cycle(now=NOW, max_requests=1)
        self.wall[0] = NOW + 600
        lane.poll_cycle(now=NOW + 600, max_requests=1)
        status = lane.status(now=NOW + 660)
        self.assertEqual(status["markets_watched"], 1)
        self.assertEqual(status["counts"]["markets"], 3)
        self.assertEqual(len(lane.search_markets(
            current_only=False)), 3)

    def test_status_before_any_check(self):
        lane = self.make(lambda url: [])
        status = lane.status(now=NOW)
        self.assertFalse(status["running"])
        self.assertTrue(status["stale"])
        self.assertIn("has not checked yet", status["text"])
        self.assertTrue(lane.due(NOW))


if __name__ == "__main__":
    unittest.main()
