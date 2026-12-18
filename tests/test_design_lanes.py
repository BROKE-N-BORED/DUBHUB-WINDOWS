"""Design lanes: Kalshi reserves that cannot starve each other,
the 5m none-open proof, and arbitrage in every recording cycle.

Fake HTTP and fake clients only; no network, paper only.
"""
import json
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from agent_farm.trading import (ARBITRAGE_HARD_DEADLINE_SECONDS,
                                FAST_SERIES, KALSHI_BASE, KALSHI_BUDGETS,
                                KALSHI_INTERVAL, KALSHI_LANE_BUDGETS,
                                KALSHI_LANE_RESERVES, PollResult,
                                PublicDataError, RateLimitedGetter,
                                TradingHive, taker_fee)
from test_v18_kalshi import Case, NOW

allowed = RateLimitedGetter._budget_allowed


def ledger(at, **lanes):
    return [[at, lane] for lane, n in lanes.items() for _ in range(n)]


class Arithmetic(unittest.TestCase):
    def test_schedules_fit_with_reserves_and_spacing(self):
        self.assertEqual(KALSHI_INTERVAL, 5.0)  # serialized, no burst
        self.assertEqual(KALSHI_BUDGETS, ((45, 9), (600, 74), (3600, 420)))
        for window, total in KALSHI_BUDGETS:
            reserves = sum(dict(r)[window]
                           for r in KALSHI_LANE_RESERVES.values())
            self.assertLessEqual(reserves, total, window)
            for lane in KALSHI_LANE_RESERVES:
                self.assertLessEqual(dict(KALSHI_LANE_RESERVES[lane])[window],
                                     dict(KALSHI_LANE_BUDGETS[lane])[window])
        hour = {k: dict(v)[3600] for k, v in KALSHI_LANE_RESERVES.items()}
        # Main 2/min, one priority quote+book a minute, 5m page+book
        # every 2 min, longer page+3 books every 5 min.
        self.assertEqual(hour, {"essential": 120, "priority": 120,
                                "fast": 60, "longer": 48, "history": 12,
                                "surplus": 0})  # history reserve, not starved
        self.assertEqual(dict(KALSHI_LANE_BUDGETS["surplus"])[3600], 16)

    def test_history_and_priority_can_never_eat_broad_reserves(self):
        # A reachable crowded 45 seconds: main and priority reserves
        # met, history at its surplus cap. More history is denied
        # even though the total cap has room; 5m still gets page+book
        # and longer its page.
        rows = ledger(NOW, essential=2, priority=2, history=2)
        self.assertFalse(allowed(NOW, "history", rows))
        self.assertFalse(allowed(NOW, "download", rows))
        for lane in ("fast", "fast", "longer"):
            self.assertTrue(allowed(NOW, lane, rows), lane)
            rows.append([NOW, lane])
        # Priority rotation surplus stops at the same line.
        rows = ledger(NOW, essential=2, priority=4)
        self.assertFalse(allowed(NOW, "priority", rows))
        self.assertFalse(allowed(NOW, "history", rows))
        for lane in ("fast", "fast", "longer"):
            self.assertTrue(allowed(NOW, lane, rows), lane)
            rows.append([NOW, lane])
        # An hour where every other lane is at its cap (history
        # included) still leaves 5m its whole reserve, and longer
        # its own when the roles swap.
        old = NOW - 1800
        rows = ledger(old, essential=126, priority=144, longer=60,
                      history=16)
        for _ in range(60):
            self.assertTrue(allowed(NOW, "fast", rows))
            rows.append([old, "fast"])
        rows = ledger(old, essential=126, priority=144, fast=76,
                      history=16)
        for _ in range(48):
            self.assertTrue(allowed(NOW, "longer", rows))
            rows.append([old, "longer"])

    def test_429_pauses_only_kalshi_silently_then_auto_resumes(self):
        wall, calls, fail = [NOW], [], [True]

        def http(url):
            calls.append(url)
            if fail[0] and "kalshi" in url:
                raise urllib.error.HTTPError(url, 429, "x", {}, None)
            return {"ok": True}
        with tempfile.TemporaryDirectory() as tmp:
            g = RateLimitedGetter(
                http, sleeper=lambda n: wall.__setitem__(0, wall[0] + n),
                clock=lambda: wall[0], wall_clock=lambda: wall[0],
                jitter=lambda: 0, state_path=Path(tmp) / "state.json")
            with self.assertRaises(PublicDataError):
                with g.kalshi_lane("fast"):
                    g(KALSHI_BASE + "/markets?x=1")
            self.assertEqual(g("https://api.kraken.com/x"), {"ok": True})
            before = len(calls)
            for lane in ("essential", "priority", "fast", "longer",
                         "history"):
                with self.assertRaises(PublicDataError):
                    with g.kalshi_lane(lane):
                        g(KALSHI_BASE + "/markets?x=2")
            self.assertEqual(len(calls), before)  # zero in the pause
            fail[0] = False
            wall[0] = g.kalshi_paused_until + 1
            with g.kalshi_lane("fast"):
                self.assertEqual(g(KALSHI_BASE + "/markets?x=3"),
                                 {"ok": True})  # resumed by itself


class FastNoneOpen(Case):
    def test_none_open_heartbeat_proves_series_zero_and_next(self):
        self.client.open_rows[FAST_SERIES] = []
        out = self.t.scout_fast_kalshi(now=NOW, force=True)
        self.assertTrue(out["ok"])
        self.assertIn(FAST_SERIES, out["detail"])
        self.assertIn("0 still open", out["detail"])
        self.assertIn("next check in 2 minutes", out["detail"])
        self.assertEqual([c[0] for c in self.client.calls], ["markets"])
        row = self.farm.one("SELECT * FROM lane_heartbeat "
                            "WHERE lane='kalshi-5m'")
        counts = json.loads(row["counts_json"])
        self.assertEqual(row["last_ok"], NOW)  # checked, so fresh
        self.assertEqual((counts["series"], counts["open"],
                          counts["returned"], counts["next_check_ts"]),
                         (FAST_SERIES, 0, 0, NOW + 120))

    def test_budget_denial_keeps_the_due_time(self):
        self.farm.set_setting("trading_fast_markets_ts", repr(NOW - 1000))

        def denied(*a, **kw):
            raise PublicDataError("shared request budget is spent",
                                  budget=True)
        self.client.markets_series = denied
        out = self.t.scout_fast_kalshi(now=NOW)
        self.assertTrue(out["error"])
        self.assertEqual(float(self.farm.get_setting(
            "trading_fast_markets_ts")), NOW - 1000)

    def test_history_gets_bounded_share_while_broad_lane_due(self):
        # 2026-12-16: zero reserve + due-next-minute deferral left
        # 0 candles. Reserves protect the trading lanes now.
        self.farm.set_setting("trading_recording", "1")
        self.farm.set_setting("trading_scout_markets_ts", repr(NOW - 9999))
        out = self.t.history_due_slice(now=NOW)
        self.assertTrue(0 < out["kalshi_requests"] <= 4)


class Arbitrage(Case):
    def spot(self, fail=False):
        seen = []

        def cycle(now=None, deadline=None):
            seen.append((now, deadline))
            if fail:
                raise RuntimeError("books down")
            return {"ran": True, "rows": [], "detail": "checked"}
        self.farm.spot = types.SimpleNamespace(
            arbitrage_cycle=cycle,
            continuous_poll=lambda now, **kw: {"skipped": True})
        return seen

    def test_arbitrage_runs_every_cycle_with_local_yes_no_scan(self):
        seen = self.spot()
        self.farm.set_setting("trading_recording", "1")
        self.lanes_not_due()
        r1 = self.t.recording_poll(now=NOW)
        r2 = self.t.recording_poll(now=NOW + 60)
        self.assertEqual([n for n, _d in seen], [NOW, NOW + 60])
        self.assertTrue(r1.arbitrage["ran"] and r2.arbitrage["ran"])
        scan = r1.arbitrage["kalshi_yes_no"][0]
        # Fixture book: Yes bid .57, No bid .40, so asks .60 + .43.
        fees = taker_fee(1, .60) + taker_fee(1, .43)
        self.assertEqual(scan["combined_vwap"], 1.03)
        self.assertAlmostEqual(scan["net"], 1 - 1.03 - fees, places=6)
        self.assertFalse(scan["executable"])  # no trade forced
        rows = self.farm.q("SELECT * FROM arb_scans WHERE product=?",
                           (scan["ticker"],))
        self.assertTrue(rows)
        self.assertIn("no legs placed", rows[0]["reason"])

    def test_minute_deadline_and_error_isolation(self):
        seen = self.spot()
        self.farm.set_setting("trading_recording", "1")
        started = self.clock[0]

        def slow(now=None, started=None):
            self.clock[0] = started + 50  # Kalshi hung past its slot
            return PollResult(ts=now)
        self.t.poll_once = slow
        r = self.t.recording_poll(now=NOW)
        self.assertEqual(len(seen), 1)  # still called, not starved
        self.assertEqual(seen[0][1], started + 62)  # minimum slot
        self.assertGreater(seen[0][1], started + 50)
        self.spot(fail=True)
        r = self.t.recording_poll(now=NOW + 60)
        self.assertIn("books down", r.arbitrage["error"])
        self.assertIsNotNone(r.coins)  # the minute carried on

    def test_yes_no_gap_walks_depth_and_charges_both_fees(self):
        book = {"yes": [[.55, 10], [.60, 10]],
                "no": [[.40, 10], [.50, 4]]}
        gap = TradingHive._yes_no_gap(book)
        # Best pair .50 + .40 for the 4 deep; the next level is
        # .60 + .40 and loses the fees, so size stops at 4.
        self.assertEqual(gap["quantity"], 4)
        fees = taker_fee(4, .50) + taker_fee(4, .40)
        self.assertAlmostEqual(gap["fees"], fees, places=6)
        self.assertAlmostEqual(gap["net"], 4 - 4 * .90 - fees, places=6)
        self.assertIsNone(TradingHive._yes_no_gap(
            {"yes": [], "no": [[.4, 1]]}))


if __name__ == "__main__":
    unittest.main()
