"""5-minute Kalshi scout, cross-process recording lock, and
interrupted-pick recovery. Fake public data only, paper only."""
import fcntl
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from test_scouting import ScoutCase, ScoutFake, scout_market


class FastFake(ScoutFake):
    def __init__(self, now):
        super().__init__(now)
        self.series.append(
            {"ticker": "KXBTC5M", "title": "Bitcoin 5 minutes",
             "category": "Crypto", "frequency": "one_off"})
        self.fast_open = [
            # Closer, but a range with a cap: never directional.
            scout_market("KXBTC5M-RANGE", now - 240, now + 60, 64000,
                         cap=66000, kind="between"),
            # The current market: 3 minutes left, so the longer
            # scout's 10-minute rule would wrongly refuse it.
            scout_market("KXBTC5M-CUR", now - 120, now + 180, 65000,
                         kind="greater_or_equal"),
            scout_market("KXBTC5M-NEXT", now + 180, now + 480, 65100,
                         kind="greater_or_equal")]
        self.fast_settled = []

    def markets_series(self, series, status="open", limit=1000, **kw):
        if series != "KXBTC5M":
            return super().markets_series(series, status, limit, **kw)
        self.calls.append(("markets", series, status, limit,
                           tuple(kw.get("tickers") or ())))
        return {"markets": self.fast_open if status == "open"
                else self.fast_settled}


class FastCase(ScoutCase):
    def setUp(self):
        super().setUp()
        self.client = FastFake(self.now)
        self.t.client = self.client
        self.farm.ex("INSERT INTO scout_series(ticker,title,category,"
                     "frequency,asset,last_seen) VALUES('KXBTC5M',"
                     "'Bitcoin 5 minutes','Crypto','one_off','BTC',?)",
                     (self.now,))


class TestFast(FastCase):
    def test_open_current_book_and_5m_chain_then_paced(self):
        seen = {}
        self.t.picks.enabled = lambda: True
        self.t.picks.process_kalshi = (
            lambda snap, window, book, now, **kw:
            seen.update(snap=snap, window=window, book=book,
                        now=now, **kw) or ["judged"])
        r = self.t.scout_fast_kalshi(self.now, self.snap)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.client.calls, [
            ("markets", "KXBTC5M", "open", 10, ()),
            ("book", "KXBTC5M-CUR")])  # one page, at most one book
        self.assertEqual(r["candidate"], "KXBTC5M-CUR")
        self.assertEqual((seen["asset"], seen["timeframe"],
                          seen["series"]), ("BTC", "5m", "KXBTC5M"))
        self.assertAlmostEqual(seen["snap"]["seconds_left"], 180, delta=2)
        self.assertEqual(seen["window"]["strike_type"],
                         "greater_or_equal")
        self.assertIsNone(seen["window"]["cap_strike"])
        self.assertEqual(seen["window"]["target"], 65000)
        self.assertIsNotNone(self.farm.one(
            "SELECT * FROM scout_snapshots WHERE ticker='KXBTC5M-CUR'"))
        self.assertIsNotNone(self.t.window("KXBTC5M-CUR"))
        lane = {x["lane"]: x for x in self.t.lane_status(self.now)}
        self.assertFalse(lane["kalshi-5m"]["stale"])
        self.assertIn("real book", lane["kalshi-5m"]["detail"])
        # Under two minutes: zero requests. Due again at two.
        calls = list(self.client.calls)
        r = self.t.scout_fast_kalshi(self.now + 60, self.snap)
        self.assertIn("under two minutes", r["skipped"])
        self.assertEqual(self.client.calls, calls)
        self.t.scout_fast_kalshi(self.now + 120, self.snap)
        self.assertEqual(self.client.calls[len(calls):], [
            ("markets", "KXBTC5M", "open", 10, ()),
            ("book", "KXBTC5M-CUR")])

    def test_real_chain_judges_it_as_5m(self):
        self.t.picks.save_settings(
            {"allowance": "1000", "per_trade": "200", "exposure": "400",
             "trade_loss_pct": "35", "profit_pct": "40",
             "correlation": "150", "vault_pct": "25"})
        self.t.picks.set_enabled(True)
        r = self.t.scout_fast_kalshi(self.now, self.snap)
        self.assertTrue(r["ok"], r)
        picks = self.t.picks.picks()
        self.assertEqual(len(picks), 1, picks)
        self.assertEqual(picks[0]["symbol"], "KXBTC5M-CUR")
        self.assertEqual(picks[0]["numbers"]["timeframe"], "5m")
        self.assertNotEqual(picks[0]["state"], "judging")

    def test_waiting_pick_gets_the_one_book(self):
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,state) "
                     "VALUES(?,'kalshi','KXBTC5M-NEXT','pending')",
                     (self.now,))
        r = self.t.scout_fast_kalshi(self.now, self.snap)
        self.assertEqual(r["candidate"], "KXBTC5M-NEXT")
        self.assertEqual(self.client.calls[-1], ("book", "KXBTC5M-NEXT"))

    def test_listed_but_none_open_invents_nothing(self):
        self.client.fast_open = []
        r = self.t.scout_fast_kalshi(self.now, self.snap)
        self.assertTrue(r["ok"], r)
        self.assertIn("series KXBTC5M", r["detail"])
        self.assertIn("0 still open", r["detail"])
        self.assertEqual(self.client.calls,
                         [("markets", "KXBTC5M", "open", 10, ())])
        self.assertEqual(self.t.counts()["scout_markets"], 0)
        lane = {x["lane"]: x for x in self.t.lane_status(self.now)}
        self.assertEqual(lane["kalshi-5m"]["detail"], r["detail"])
        self.assertFalse(lane["kalshi-5m"]["stale"])  # check itself worked

    def test_not_in_catalog_and_429_pause_make_zero_requests(self):
        self.farm.ex("DELETE FROM scout_series WHERE ticker='KXBTC5M'")
        r = self.t.scout_fast_kalshi(self.now, self.snap)
        self.assertIn("does not list", r["skipped"])
        self.assertEqual(self.client.calls, [])
        self.setUp_catalog()
        self.farm.set_setting("trading_kalshi_paused_until",
                              repr(self.now + 900))
        r = self.t.scout_fast_kalshi(self.now, self.snap, force=True)
        self.assertIn("paused", r["skipped"])
        self.assertEqual(self.client.calls, [])

    def setUp_catalog(self):
        self.farm.ex("INSERT OR REPLACE INTO scout_series(ticker) "
                     "VALUES('KXBTC5M')")

    def test_settled_only_tracked_unresolved_and_paced(self):
        old = scout_market("KXBTC5M-OLD", self.now - 600,
                           self.now - 300, 65000,
                           kind="greater_or_equal")
        self.t._store_scout_market(old, "KXBTC5M", self.now - 400, 65000)
        self.t.upsert_window({"ticker": "KXBTC5M-OLD",
                              "open_ts": self.now - 600,
                              "close_ts": self.now - 300,
                              "target": 65000, "source": "scout"})
        self.client.fast_open = []
        self.t.scout_fast_kalshi(self.now, self.snap)  # not settled yet
        self.assertEqual(self.client.calls, [
            ("markets", "KXBTC5M", "open", 10, ()),
            ("markets", "KXBTC5M", "settled", 10, ("KXBTC5M-OLD",))])
        self.client.fast_settled = [scout_market(
            "KXBTC5M-OLD", self.now - 600, self.now - 300, 65000, "yes",
            kind="greater_or_equal")]
        self.t.scout_fast_kalshi(self.now + 120, self.snap)
        self.assertEqual(len(self.client.calls), 3)  # open only, paced
        r = self.t.scout_fast_kalshi(self.now + 300, self.snap)
        self.assertEqual(r["settled"], 1)
        self.assertEqual(self.t.window("KXBTC5M-OLD")["result"], "yes")
        calls = len(self.client.calls)
        self.t.scout_fast_kalshi(self.now + 600, self.snap)
        self.assertEqual(self.client.calls[calls:],
                         [("markets", "KXBTC5M", "open", 10, ())])

    def test_poll_runs_fast_before_longer(self):
        r = self.t.poll_once(now=self.now)
        self.assertTrue(r.fast["ok"], r.errors)
        self.assertEqual(r.fast["candidate"], "KXBTC5M-CUR")
        self.assertIs(r.scout["fast"], r.fast)
        self.assertEqual([c[:3] for c in self.client.calls], [
            ("main-open",), ("book", "KXBTC15M-LIVE"),
            ("markets", "KXBTC5M", "open"), ("book", "KXBTC5M-CUR"),
            ("series",), ("markets", "KXBTCD", "open"),
            ("book", "KXBTCD-HOUR"),
            ("book", "KXBTCD-DAY"), ("book", "KXBTCD-HOUR-FAR")])


class TestLockAndRecovery(FastCase):
    def test_overlapping_recording_makes_zero_requests(self):
        self.farm.set_setting("trading_recording", "1")
        coins = []
        self.farm.spot = SimpleNamespace(continuous_poll=lambda now:
            coins.append(now) or {"ran": True, "rows": [1]})
        # Another process, as far as the lock file is concerned.
        handle = open(self.farm.data_dir / "recording-poll.lock", "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            r = self.t.recording_poll(now=self.now)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN); handle.close()
        self.assertIn("still running", r.skipped)
        self.assertIn("No requests were made, coins included", r.skipped)
        self.assertEqual((self.client.calls, coins, r.errors), ([], [], []))
        self.assertIsNone(r.snapshot)
        # Freed lock: the next check really runs, coins and all.
        r = self.t.recording_poll(now=self.now)
        self.assertIsNotNone(r.snapshot, r.errors)
        self.assertEqual(coins, [self.now])

    def test_stale_judging_refused_fresh_left_alone(self):
        old = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,state,price) "
            "VALUES(?,'coins','BTC-USD','judging',65000)",
            (self.now - 601,))
        self.t.picks._role(old, "Strategy", "pass", "edge cleared", {},
                           self.now - 601)
        fresh = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,state) "
            "VALUES(?,'coins','ETH-USD','judging')", (self.now - 60,))
        self.t.picks.evaluate([], self.now)  # recovery runs at the start
        row = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (old,))
        self.assertEqual(row["state"], "refused")
        self.assertIn("Interrupted", row["reason"])
        self.assertIn("no money moved", row["reason"])
        roles = self.t.picks.role_records(old)
        self.assertEqual((roles[-1]["role"], roles[-1]["verdict"]),
                         ("Coordinator", "refuse"))
        self.assertEqual(self.farm.one(
            "SELECT state FROM dynamic_picks WHERE id=?",
            (fresh,))["state"], "judging")
        self.assertEqual(self.t.picks.recover_stale_judging(self.now), 0)


if __name__ == "__main__":
    unittest.main()
