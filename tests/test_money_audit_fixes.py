"""Regression tests for the 2026-12-20 money audit fixes.

1. Polymarket discovery RESUMES from its recorded position
   instead of restarting at the top of the list every check
   (agent_farm/polymarket.py). On v245 every cycle fetched
   offset 0; on a slow connection the request room ran out at
   the same place each cycle, so markets past the first pages
   were never scanned -- the lane looked busy for 16+ hours on
   XP while judging the same head of the list forever. The
   position was an offset until v2.4.6, when Gamma's offset
   wall (HTTP 422 at offset 2100) deadlocked the lane on XP
   and discovery moved to keyset cursors; the legacy offset
   row is retired on the first keyset check.

2. A failing edge analyst review is RECORDED in the result,
   never silently an empty move list (agent_farm/edge.py
   review_all). On v245 a platform whose review raised came
   back as [], indistinguishable from a healthy analyst that
   chose not to move.
"""
import sys
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import edge, polymarket as pm
from tests.test_polymarket import FakeFarm, market, book, NOW

UNIVERSE = 250


class UniverseNet:
    """A Gamma-shaped getter over a fixed 250-market list.

    Discovery is keyset since v2.4.6: /markets/keyset takes an
    after_cursor and answers {"markets": [...], "next_cursor":
    ...}; the fake's cursor names the position it points at
    ("c<pos>"), and the plain /markets call keeps honoring
    limit/offset for the one tag page that still uses it."""

    def __init__(self):
        self.calls = []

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
        limit = int(query.get("limit", ["100"])[0])
        if "/keyset" in url:
            raw = query.get("after_cursor", [""])[0]
            pos = int(raw[1:]) if raw.startswith("c") else 0
            end = min(pos + limit, UNIVERSE)
            return {"markets": [market(str(i + 1))
                                for i in range(pos, end)],
                    "next_cursor": ("c%d" % end) if end < UNIVERSE
                    else None}
        offset = int(query.get("offset", ["0"])[0])
        return [market(str(i + 1))
                for i in range(offset, min(offset + limit, UNIVERSE))]

    def page_cursors(self):
        out = []
        for url in self.calls:
            query = urllib.parse.parse_qs(
                urllib.parse.urlparse(url).query)
            if "/keyset" in url:
                out.append(query.get("after_cursor", [None])[0])
        return out


class TestPolymarketDiscoveryResumes(unittest.TestCase):
    def make_lane(self, farm, net, wall):
        return pm.PolymarketLane(
            farm, getter=net, clock=lambda: wall[0],
            sleeper=lambda s: None)

    def meta(self, farm, key):
        row = farm.one("SELECT value FROM polymarket_meta "
                       "WHERE key=?", (key,))
        return None if row is None else row["value"]

    def test_cycles_rotate_through_the_list_and_wrap(self):
        farm, net, wall = FakeFarm(), UniverseNet(), [NOW]
        lane = self.make_lane(farm, net, wall)
        r1 = lane.poll_cycle(now=NOW, deadline_ts=NOW + 600.0,
                             market_limit=100)
        self.assertEqual(r1["markets"], 100)
        self.assertEqual(self.meta(farm, "discovery_cursor"), "c100")
        net.calls.clear()
        wall[0] = NOW + 3600
        r2 = lane.poll_cycle(now=NOW + 3600,
                             deadline_ts=NOW + 4200.0,
                             market_limit=100)
        # The second check starts where the first stopped --
        # markets 101..200, not the same 1..100 again.
        self.assertEqual(net.page_cursors()[0], "c100")
        self.assertEqual(r2["markets"], 100)
        self.assertEqual(self.meta(farm, "discovery_cursor"), "c200")
        net.calls.clear()
        wall[0] = NOW + 7200
        r3 = lane.poll_cycle(now=NOW + 7200,
                             deadline_ts=NOW + 7800.0,
                             market_limit=100)
        self.assertEqual(net.page_cursors()[0], "c200")
        self.assertEqual(r3["markets"], 50)
        # A short page proved the list ended: back to the top
        # (an empty stored cursor).
        self.assertEqual(self.meta(farm, "discovery_cursor"), "")

    def test_legacy_offset_row_is_retired(self):
        # A farm upgraded from the offset lane carries a recorded
        # offset -- 9999 here, past the end of the list and past
        # Gamma's wall. The first keyset check ignores it, starts
        # at the top, and removes the row.
        farm, net, wall = FakeFarm(), UniverseNet(), [NOW]
        pm.ensure_schema(farm)
        farm.ex("INSERT OR REPLACE INTO polymarket_meta VALUES(?,?)",
                ("discovery_offset", "9999"))
        lane = self.make_lane(farm, net, wall)
        r = lane.poll_cycle(now=NOW, deadline_ts=NOW + 600.0,
                            market_limit=100)
        self.assertEqual(r["markets"], 100)
        self.assertIsNone(self.meta(farm, "discovery_offset"))
        self.assertEqual(self.meta(farm, "discovery_cursor"), "c100")


class TestEdgeReviewFailureIsRecorded(unittest.TestCase):
    def test_raising_analyst_surfaces_as_error_not_empty_list(self):
        import tempfile
        from agent_farm.core import Farm
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        farm = Farm(Path(tmp.name) / "data")
        edge.ensure_schema(farm)
        original = edge.EdgeAnalyst

        class Boom:
            def __init__(self, *a):
                pass

            def review(self, now):
                raise RuntimeError("analyst broke")

        edge.EdgeAnalyst = Boom
        try:
            out = edge.review_all(farm, NOW, force=True)
        finally:
            edge.EdgeAnalyst = original
        for platform in ("kalshi", "polymarket", "coins"):
            self.assertIsInstance(out[platform], dict)
            self.assertIn("analyst broke", out[platform]["error"])


if __name__ == "__main__":
    unittest.main()
