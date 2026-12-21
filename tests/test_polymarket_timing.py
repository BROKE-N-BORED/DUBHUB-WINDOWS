"""Polymarket timing tool (Joshua, 2026-12-19): the lane times
the requests it already makes, records every cycle and its gap,
and a worker derives the working numbers -- call time, pacing,
page size, planned requests -- from that record instead of from
guesses. All offline: fixture timing records in the XP-slow and
VM-fast shapes, and a simulated slow network whose long
transfers die the way the real page stalled on XP.
"""
import json
import sys
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import polymarket as pm
from agent_farm.trading import PublicDataError
from tests.test_polymarket import FakeFarm, market, book, NOW

GAMMA_PAGE = ("https://gamma-api.polymarket.com/markets?"
              "active=true&closed=false&limit=100")
CLOB_BOOK = ("https://clob.polymarket.com/book?token_id=1111")


def seed_timings(farm, spec, start=NOW - 7200.0):
    """spec: (path_class, duration, bytes, items, count)."""
    pm.ensure_schema(farm)
    ts = start
    for cls, duration, size, items, count in spec:
        for _ in range(count):
            ts += 10.0
            farm.ex(
                "INSERT INTO polymarket_timings(ledger_id,ts,host,"
                "path_class,bytes,duration_s,ttfb_s,body_s,items,"
                "outcome) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (None, ts, "gamma-api.polymarket.com", cls, size,
                 duration, duration * 0.2, duration * 0.8, items,
                 "ok"))


def seed_cycles(farm, window=42.0, count=10):
    pm.ensure_schema(farm)
    for i in range(count):
        farm.ex(
            "INSERT INTO polymarket_cycles(started_ts,finished_ts,"
            "kind,ok,status,requests,window_s,gap_s) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (NOW - 3600 + i * 300, NOW - 3570 + i * 300, "full", 1,
             "ok", 6, window, 270.0))


# The XP shape: the 800 KB page takes ~13 s, books ~1.5 s, the
# by-id lookup ~6 s, and cycles are offered ~42 s of a minute.
SLOW = [("book", 1.5, 3000, None, 40),
        ("markets_by_id", 6.0, 200000, 100, 10),
        ("markets_page", 13.0, 800000, 100, 12)]
# The VM shape: same page in ~1.1 s, everything else sub-second.
FAST = [("book", 0.3, 3000, None, 40),
        ("markets_by_id", 0.8, 200000, 100, 10),
        ("markets_page", 1.1, 800000, 100, 12)]


class TestTimingCapture(unittest.TestCase):
    def make_client(self, getter):
        self.farm = FakeFarm()
        self.calls = []

        def counting(url):
            self.calls.append(url)
            return getter(url)

        return pm.PolymarketClient(
            self.farm, getter=counting, clock=lambda: NOW,
            sleeper=lambda n: None)

    def test_one_row_per_request_and_no_extra_requests(self):
        client = self.make_client(lambda url: [market()])
        out = client.get(GAMMA_PAGE)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(self.calls), 1)
        rows = self.farm.q("SELECT * FROM polymarket_timings")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["path_class"], "markets_page")
        self.assertEqual(row["host"], "gamma-api.polymarket.com")
        self.assertEqual(row["items"], 1)
        self.assertEqual(row["outcome"], "ok")
        self.assertIsNotNone(row["duration_s"])
        # The plain getter carries no size split: recorded as
        # unmeasured, never invented.
        self.assertIsNone(row["bytes"])

    def test_size_and_split_recorded_when_the_getter_measures(self):
        def getter(url):
            getter.last_timing = {"bytes": 798721, "ttfb_s": 0.9,
                                  "body_s": 11.5}
            return {"bids": [], "asks": []}
        getter.last_timing = None
        self.farm = FakeFarm()
        client = pm.PolymarketClient(
            self.farm, getter=getter, clock=lambda: NOW,
            sleeper=lambda n: None)
        client.get(CLOB_BOOK)
        row = self.farm.one("SELECT * FROM polymarket_timings")
        self.assertEqual(row["path_class"], "book")
        self.assertEqual(row["bytes"], 798721)
        self.assertEqual(row["ttfb_s"], 0.9)
        self.assertEqual(row["body_s"], 11.5)

    def test_failure_is_timed_too_and_pause_unchanged(self):
        def getter(url):
            raise urllib.error.HTTPError(
                url, 429, "slow down", {}, None)
        client = self.make_client(getter)
        with self.assertRaises(PublicDataError):
            client.get(GAMMA_PAGE)
        row = self.farm.one("SELECT * FROM polymarket_timings")
        self.assertEqual(row["outcome"], "http_429")
        self.assertGreater(client.paused_until(), 0)


class TestDerivation(unittest.TestCase):
    def derive(self, spec):
        farm = FakeFarm()
        seed_timings(farm, spec)
        seed_cycles(farm)
        return farm, pm.derive_timing_fit(farm, now=NOW)

    def test_slow_profile_derives_slow_numbers(self):
        farm, fit = self.derive(SLOW)
        self.assertAlmostEqual(fit["call_seconds"], 13.0)
        self.assertAlmostEqual(fit["call_seconds_markets_page"],
                               13.0)
        self.assertAlmostEqual(fit["call_seconds_book"], 1.5)
        self.assertAlmostEqual(fit["interval_seconds"], 1.5)
        self.assertAlmostEqual(fit["pace_unit_seconds"], 7.5)
        # A full page costs 13 s against a 10.5 s share of the
        # window: the page shrinks to fit the share.
        self.assertEqual(fit["page_limit"], 81.0)
        # Every move is on record with the measurements behind it.
        history = farm.q("SELECT * FROM polymarket_timing_fit")
        self.assertTrue(history)
        for row in history:
            self.assertIsNone(row["before"])
            self.assertEqual(row["after"],
                             fit[row["param"]])
            evidence = json.loads(row["evidence"])
            self.assertEqual(evidence["rows"], 62)
            self.assertEqual(evidence["ok"], 62)

    def test_records_load_shrinks_the_window_the_fit_plans_for(self):
        # v2.4.2 merge (XP stall evidence): the records crew's own
        # audit rows say how much of the machine the database work
        # took; the fit plans the page against the window that is
        # left, not the window the venue timings alone suggest.
        farm = FakeFarm()
        seed_timings(farm, SLOW)
        seed_cycles(farm)
        farm.ex("CREATE TABLE IF NOT EXISTS records_audit("
                "id INTEGER PRIMARY KEY, ts REAL, kind TEXT, "
                "detail TEXT)")
        # Half of the last seven days spent in storage passes.
        farm.ex("INSERT INTO records_audit(ts,kind,detail) "
                "VALUES(?,?,?)",
                (NOW - 100.0, "storage_pass",
                 json.dumps({"seconds": 302400.0})))
        fit = pm.derive_timing_fit(farm, now=NOW)
        self.assertAlmostEqual(fit["records_busy_share"], 0.5,
                               places=3)
        self.assertAlmostEqual(fit["window_effective_seconds"],
                               21.0)
        # The 13 s page is now fitted to a quarter of 21 s: 40.
        self.assertEqual(fit["page_limit"], 40.0)

    def test_fast_profile_derives_fast_numbers(self):
        farm, fit = self.derive(FAST)
        self.assertAlmostEqual(fit["call_seconds"], 1.1)
        self.assertAlmostEqual(fit["interval_seconds"], 0.5)
        self.assertAlmostEqual(fit["pace_unit_seconds"], 1.3)
        # A full page costs 1.1 s here -- it already fits, so no
        # page limit is set and discovery stays one page.
        self.assertNotIn("page_limit", fit)

    def test_profiles_move_the_lane_settings_apart(self):
        slow_farm, slow = self.derive(SLOW)
        fast_farm, fast = self.derive(FAST)
        slow_lane = pm.PolymarketLane(slow_farm, getter=lambda u: [])
        fast_lane = pm.PolymarketLane(fast_farm, getter=lambda u: [])
        slow_lane.client.timing_fit = slow
        fast_lane.client.timing_fit = fast
        # Pacing: the slow machine's starts space wider.
        self.assertGreater(slow_lane.client._pacing(),
                           fast_lane.client._pacing())
        # Page size: the slow machine fetches smaller pages.
        self.assertEqual(slow_lane._page_size(100), 81)
        self.assertEqual(fast_lane._page_size(100), 100)
        # Planned requests inside the same 42 s window: fewer
        # where each one measurably costs more.
        self.assertEqual(
            slow_lane._derived_request_cap(NOW, NOW + 42.0, 6), 5)
        self.assertEqual(
            fast_lane._derived_request_cap(NOW, NOW + 42.0, 6), 6)

    def test_thin_record_moves_nothing(self):
        farm = FakeFarm()
        seed_timings(farm, [("book", 1.5, 3000, None, 10)])
        fit = pm.derive_timing_fit(farm, now=NOW)
        self.assertEqual(fit, {})
        self.assertEqual(
            farm.one("SELECT COUNT(*) AS n FROM "
                     "polymarket_timing_params")["n"], 0)


class TestDeadlineProjection(unittest.TestCase):
    def make_client(self, farm):
        return pm.PolymarketClient(
            farm, getter=lambda url: [market()], clock=lambda: NOW,
            sleeper=lambda n: None)

    def test_prior_allows_what_the_measured_page_cannot_do(self):
        # Ten seconds left: the guessed 6 s call time waves the
        # page through; the measured 13 s refuses it up front,
        # before the network is touched.
        farm = FakeFarm()
        client = self.make_client(farm)
        out = client.get(GAMMA_PAGE, deadline_ts=NOW + 10.0)
        self.assertEqual(len(out), 1)
        client.timing_fit = {"call_seconds_markets_page": 13.0,
                             "call_seconds_book": 1.5}
        with self.assertRaises(PublicDataError):
            client.get(GAMMA_PAGE, deadline_ts=NOW + 10.0)
        out = client.get(CLOB_BOOK, deadline_ts=NOW + 10.0)
        self.assertEqual(len(out), 1)


class SlowNetwork:
    """The XP path, simulated: a transfer's seconds are its
    size's seconds (0.13 s per market on a page, 1.5 s a book),
    and any single transfer longer than 12 s dies -- the stall
    that killed the real 800 KB page. The fake clock advances by
    what each transfer cost."""

    def __init__(self, wall):
        self.wall = wall
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(url).query)
        if "/book" in url:
            self.wall[0] += 1.5
            return book()
        if "/tags/" in url:
            return {"id": 123}
        if "id=" in query:
            return []
        limit = int(query.get("limit", ["100"])[0])
        if "/keyset" in url:
            # Keyset shape (v2.4.6): the cursor is the position it
            # names, the page carries the next one until the list
            # of 100 is used up.
            pos = int(query.get("after_cursor", ["0"])[0])
            count = max(0, min(limit, 100 - pos))
            if 0.13 * count > 12.0:
                raise urllib.error.URLError("timed out")
            self.wall[0] += 0.13 * count
            nxt = pos + count
            return {"markets": [market(str(pos + i + 1))
                                for i in range(count)],
                    "next_cursor": str(nxt) if nxt < 100 else None}
        offset = int(query.get("offset", ["0"])[0])
        count = max(0, min(limit, 100 - offset))
        if 0.13 * count > 12.0:
            raise urllib.error.URLError("timed out")
        self.wall[0] += 0.13 * count
        return [market(str(offset + i + 1)) for i in range(count)]


class TestSlowProfileCycle(unittest.TestCase):
    def make_lane(self, farm, wall):
        net = SlowNetwork(wall)
        lane = pm.PolymarketLane(
            farm, getter=net, clock=lambda: wall[0],
            sleeper=lambda n: wall.__setitem__(0, wall[0] + n))
        return lane, net

    def test_old_settings_die_on_the_page_derived_ones_complete(
            self):
        # No timing record: the priors plan one 100-market page,
        # the transfer stalls past 12 s, and the check fails on
        # its core page -- the XP night, in miniature.
        farm, wall = FakeFarm(), [NOW]
        lane, net = self.make_lane(farm, wall)
        result = lane.poll_cycle(now=NOW, deadline_ts=NOW + 42.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["markets"], 0)

        # The measured record in place: the same network, the
        # same window -- the cycle plans pages of 81 and finishes.
        farm, wall = FakeFarm(), [NOW]
        seed_timings(farm, SLOW)
        seed_cycles(farm)
        lane, net = self.make_lane(farm, wall)
        result = lane.poll_cycle(now=NOW, deadline_ts=NOW + 42.0)
        self.assertTrue(result["ok"], result["text"])
        self.assertEqual(result["markets"], 100)
        # Two pages carried the breadth the one page used to:
        # the second keyset page resumes at cursor 81.
        pages = [u for u in net.calls if "/markets/keyset" in u]
        self.assertGreaterEqual(len(pages), 2)
        self.assertTrue(any("after_cursor=81" in u
                            for u in net.calls))
        # The cycle itself is on record, with its window.
        cycle = farm.one(
            "SELECT * FROM polymarket_cycles ORDER BY id DESC")
        self.assertEqual(cycle["ok"], 1)
        self.assertAlmostEqual(cycle["window_s"], 42.0)

    def test_stalled_body_is_cut_at_the_request_budget(self):
        # The XP failure shape (v2.4.2 merge): a reply that
        # arrives almost whole and then drips forever. urlopen's
        # socket timeout alone never fires -- every drip restarts
        # it -- so before the merge this one read could hold a
        # whole check for minutes. The timed getter now reads
        # against a hard end time and cuts the reply.
        import time as _time

        class Drip:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=-1):
                _time.sleep(0.05)
                return b"{}"          # never EOF, never empty

        original = pm.https_ctx.urlopen
        pm.https_ctx.urlopen = lambda req, timeout=None: Drip()
        try:
            getter = pm.TimedJsonGetter()
            started = _time.monotonic()
            with self.assertRaises(TimeoutError):
                getter(GAMMA_PAGE, timeout=0.3)
            self.assertLess(_time.monotonic() - started, 2.5)
            self.assertIsNone(getter.last_timing)
        finally:
            pm.https_ctx.urlopen = original

    def test_client_hands_the_deadline_to_the_getter(self):
        # The request's whole budget is the time the check has
        # left, so a started request ENDS inside its window too
        # (v2.4.2 merge) -- the deadline projection alone only
        # decided whether to start it.
        seen = {}

        def getter(url, timeout=None):
            seen["timeout"] = timeout
            return []

        farm = FakeFarm()
        client = pm.PolymarketClient(
            farm, getter=getter, clock=lambda: NOW,
            sleeper=lambda s: None)
        client.get(GAMMA_PAGE, deadline_ts=NOW + 42.0)
        self.assertIsNotNone(seen.get("timeout"))
        self.assertAlmostEqual(seen["timeout"], 42.0, delta=1.0)
        # A plain one-argument getter is still called plainly.
        plain = pm.PolymarketClient(
            farm, getter=lambda url: [], clock=lambda: NOW,
            sleeper=lambda s: None)
        self.assertEqual(plain.get(GAMMA_PAGE,
                                   deadline_ts=NOW + 42.0), [])

    def test_cycle_gap_is_recorded(self):
        farm, wall = FakeFarm(), [NOW]
        lane, net = self.make_lane(farm, wall)
        # A network that answers instantly: only the record
        # matters here.
        lane.client.getter = lambda url: []
        first = lane.poll_cycle(now=NOW, deadline_ts=NOW + 42.0)
        wall[0] = NOW + 600.0
        second = lane.poll_cycle(now=NOW + 600.0,
                                 deadline_ts=NOW + 642.0)
        rows = farm.q("SELECT * FROM polymarket_cycles ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]["gap_s"])
        self.assertAlmostEqual(rows[1]["gap_s"], 600.0)


if __name__ == "__main__":
    unittest.main()
