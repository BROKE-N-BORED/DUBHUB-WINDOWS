"""Keyset discovery tests for the v2.4.6 Polymarket fix.

The deadlock these guard: Gamma's plain /markets rejects
offset paging past a window -- offset=2100 answered HTTP 422
("offset too large, use /markets/keyset for deeper
pagination") -- and the lane's recorded offset climbed to
exactly 2100 on XP (2026-12-20). The wrap only fired on an
empty SUCCESSFUL page, never on an error, so every check
failed on its first page forever. Discovery now pages through
/markets/keyset: the response's next_cursor is requested as
after_cursor (verified live 2026-12-20; a next_cursor request
parameter is silently ignored), the cursor persists across
checks, and a validation error on a resumed page resets the
position and refetches the top page in the same check.
"""
import sys
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import polymarket as pm
from tests.test_polymarket import FakeFarm, market, book, NOW

UNIVERSE = 250


class KeysetNet:
    """A Gamma-shaped getter over a fixed 250-market list,
    serving /markets/keyset exactly as the live endpoint does:
    after_cursor in, {"markets": [...], "next_cursor": ...}
    out, the cursor naming the position it points at ("c<pos>").

    fail_cursor: raise this HTTP code for any keyset request
    that carries an after_cursor (a stale resumed position).
    fail_all: raise this HTTP code for every keyset request.
    """

    def __init__(self, fail_cursor=None, fail_all=None):
        self.calls = []
        self.fail_cursor = fail_cursor
        self.fail_all = fail_all

    def __call__(self, url):
        self.calls.append(url)
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(url).query)
        if "/book" in url:
            return book()
        if "/tags/" in url:
            return {"id": 123}
        if "id=" in query:
            return []
        if "tag_id" in query:
            return []
        if "/keyset" not in url:
            return []
        code = self.fail_all or (
            self.fail_cursor if "after_cursor" in query else None)
        if code:
            raise urllib.error.HTTPError(url, code, "no", {}, None)
        limit = int(query.get("limit", ["100"])[0])
        raw = query.get("after_cursor", [""])[0]
        pos = int(raw[1:]) if raw.startswith("c") else 0
        end = min(pos + limit, UNIVERSE)
        return {"markets": [market(str(i + 1))
                            for i in range(pos, end)],
                "next_cursor": ("c%d" % end) if end < UNIVERSE
                else None}

    def keyset_cursors(self):
        out = []
        for url in self.calls:
            if "/keyset" in url:
                query = urllib.parse.parse_qs(
                    urllib.parse.urlparse(url).query)
                out.append(query.get("after_cursor", [None])[0])
        return out


def make_lane(farm, net, wall):
    return pm.PolymarketLane(
        farm, getter=net, clock=lambda: wall[0],
        sleeper=lambda s: None)


def cursor_meta(farm):
    row = farm.one("SELECT value FROM polymarket_meta "
                   "WHERE key='discovery_cursor'")
    return None if row is None else row["value"]


def seed_cursor(farm, value):
    pm.ensure_schema(farm)
    farm.ex("INSERT OR REPLACE INTO polymarket_meta VALUES(?,?)",
            ("discovery_cursor", value))


class TestKeysetClientShape(unittest.TestCase):
    def make_client(self, farm, getter):
        return pm.PolymarketClient(
            farm, getter=getter, clock=lambda: NOW,
            sleeper=lambda s: None)

    def test_next_page_is_requested_as_after_cursor(self):
        farm, seen = FakeFarm(), []

        def getter(url):
            seen.append(url)
            return {"markets": [market("7")], "next_cursor": "NEXT"}

        client = self.make_client(farm, getter)
        markets, nxt = client.markets_keyset(10, cursor="CUR")
        self.assertEqual([m["id"] for m in markets], ["7"])
        self.assertEqual(nxt, "NEXT")
        self.assertIn("/markets/keyset", seen[0])
        self.assertIn("after_cursor=CUR", seen[0])
        # The trap the live API sets: next_cursor as a REQUEST
        # parameter is ignored and page one comes back forever.
        self.assertNotIn("next_cursor=", seen[0])

    def test_first_page_sends_no_cursor_and_end_shapes(self):
        farm, seen = FakeFarm(), []

        def getter(url):
            seen.append(url)
            return {"markets": [market("1")]}   # no cursor: end

        client = self.make_client(farm, getter)
        markets, nxt = client.markets_keyset(10)
        self.assertEqual(len(markets), 1)
        self.assertIsNone(nxt)
        self.assertNotIn("after_cursor", seen[0])
        # A bare-list answer (defensive) is one page, no cursor.
        client2 = self.make_client(FakeFarm(), lambda url: [1, 2])
        self.assertEqual(client2.markets_keyset(10), ([1, 2], None))


class TestKeysetLanePaging(unittest.TestCase):
    def test_pages_follow_cursors_within_one_check(self):
        farm, net, wall = FakeFarm(), KeysetNet(), [NOW]
        lane = make_lane(farm, net, wall)
        # The derived page size (100) is smaller than the check's
        # breadth (250): three keyset pages carry it.
        pm.ensure_schema(farm)
        farm.ex("INSERT OR REPLACE INTO polymarket_timing_params"
                "(param,value,updated_ts) VALUES(?,?,?)",
                ("page_limit", 100.0, NOW))
        r = lane.poll_cycle(now=NOW, deadline_ts=NOW + 900.0,
                            market_limit=250)
        self.assertTrue(r["ok"], r["text"])
        self.assertEqual(r["markets"], 250)
        self.assertEqual(net.keyset_cursors(), [None, "c100", "c200"])
        # The last page was short: the list ended, so the stored
        # position is the top again.
        self.assertEqual(cursor_meta(farm), "")

    def test_recorded_cursor_past_the_end_wraps_in_same_check(self):
        farm, net, wall = FakeFarm(), KeysetNet(), [NOW]
        seed_cursor(farm, "c250")   # exactly at the end: empty page
        lane = make_lane(farm, net, wall)
        r = lane.poll_cycle(now=NOW, deadline_ts=NOW + 600.0,
                            market_limit=100)
        self.assertTrue(r["ok"], r["text"])
        self.assertEqual(r["markets"], 100)
        self.assertEqual(net.keyset_cursors(), ["c250", None])
        self.assertEqual(cursor_meta(farm), "c100")


class TestResumedPageRecovery(unittest.TestCase):
    def test_422_on_resumed_page_recovers_in_same_check(self):
        # The XP deadlock's shape, on keyset: the stored cursor
        # is stale and Gamma answers 422 "invalid cursor". The
        # lane drops the position, fetches the top page in the
        # SAME check, and the check succeeds -- no deadlock.
        farm, net, wall = FakeFarm(), KeysetNet(fail_cursor=422), [NOW]
        seed_cursor(farm, "STALE")
        lane = make_lane(farm, net, wall)
        r = lane.poll_cycle(now=NOW, deadline_ts=NOW + 600.0,
                            market_limit=100)
        self.assertTrue(r["ok"], r["text"])
        self.assertEqual(r["markets"], 100)
        self.assertEqual(net.keyset_cursors(), ["STALE", None])
        # The stored position is the fresh one from the top page,
        # never the stale cursor again.
        self.assertEqual(cursor_meta(farm), "c100")

    def test_422_on_the_top_page_still_fails_the_check(self):
        # No recorded position: a 422 is a plain venue error.
        # The check fails, with exactly one request -- the
        # recovery never becomes a retry loop.
        farm, net, wall = FakeFarm(), KeysetNet(fail_all=422), [NOW]
        lane = make_lane(farm, net, wall)
        r = lane.poll_cycle(now=NOW, deadline_ts=NOW + 600.0,
                            market_limit=100)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], "error")
        self.assertEqual(len(net.keyset_cursors()), 1)

    def test_429_on_resumed_page_pauses_and_keeps_position(self):
        # A rate limit is not a stale position: the timed pause
        # stands, no top page is fetched around it, and the
        # recorded cursor is left exactly as it was.
        farm, net, wall = FakeFarm(), KeysetNet(fail_cursor=429), [NOW]
        seed_cursor(farm, "c100")
        lane = make_lane(farm, net, wall)
        r = lane.poll_cycle(now=NOW, deadline_ts=NOW + 600.0,
                            market_limit=100)
        self.assertEqual(r["status"], "paused")
        self.assertEqual(net.keyset_cursors(), ["c100"])
        self.assertGreater(lane.client.paused_until(), NOW)
        self.assertEqual(cursor_meta(farm), "c100")


if __name__ == "__main__":
    unittest.main()
