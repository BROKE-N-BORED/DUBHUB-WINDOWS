"""Continuous paper coins: pacing, pauses, speeds, no live network."""
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone

from agent_farm.spot import PacedGetter, make_campaign
from test_spot import CFG, SpotCase, candles, scan_row

NOW = 1_800_000_000.0          # exactly on an hour
SOURCE = candles("range", 320)


def _ts(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc).timestamp()


class FakeGetter:
    """Coinbase-shaped public answers, counted. Never a network."""

    def __init__(self):
        self.calls, self.fail, self.bad_coins = [], None, set()

    def __call__(self, url):
        self.calls.append(url)
        if self.fail == "429":
            raise urllib.error.HTTPError(url, 429, "slow", {}, None)
        coin = url.split("/products/")[1].split("-USD")[0]
        if coin in self.bad_coins:
            raise ValueError("bad coin data")
        if url.endswith("/ticker"):
            return {"bid": "99.95", "ask": "100.05", "price": "100",
                    "volume": "100000"}
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        g = int(q["granularity"][0])
        start, end = _ts(q["start"][0]), _ts(q["end"][0])
        n = int((end - start) // g)
        # Faster real candles move less per candle, as they should.
        scale = {60: 0.05, 300: 0.15, 900: 0.35, 3600: 1.0}[g]
        rows = []
        for i, r in enumerate(SOURCE[-n:]):
            close = 100 + (r["close"] - 100) * scale
            rows.append([start + i * g, close * (1 - 0.003 * scale),
                         close * (1 + 0.003 * scale), close, close, 1000])
        return rows


class FakePicks:
    def __init__(self):
        self.calls, self.syncs = [], []

    def enabled(self):
        return True

    def coin_candidates(self, rows, now=None, start=False,
                        deadline=None):
        self.calls.append((list(rows), now, start, deadline))
        return []

    def sync_coin_picks(self, now=None):
        self.syncs.append(now)


class ContinuousCase(SpotCase):
    def setUp(self):
        super().setUp()
        self.getter = FakeGetter()
        self.s.get = self.getter
        self.picks = FakePicks()
        self.farm.trading.picks = self.picks
        self.beats = []
        self.farm.trading.heartbeat = (
            lambda lane, now=None, note="", ok=True:
            self.beats.append((lane, now, note, ok)))

    def on(self):
        self.typed()
        self.farm.set_setting("spot_continuous", "1")


class TestContinuousCoins(ContinuousCase):
    def test_blank_off_and_unpicked_make_zero_calls(self):
        self.assertFalse(self.s.continuous_poll(NOW)["ran"])
        self.farm.set_setting("spot_continuous", "1")
        self.assertIn("Still needed", self.s.continuous_poll(NOW)["reason"])
        self.s.save_settings({k: v for k, v in CFG.items()
                              if k != "loss_policy"})
        # Every number typed, loss rule still blank as shipped: no call.
        self.assertIn("hold for profit or cut losses",
                      self.s.continuous_poll(NOW)["reason"])
        self.assertEqual(self.getter.calls, [])

    def test_five_minute_scan_rotating_speeds_and_cooldown(self):
        self.on()
        first = self.s.continuous_poll(NOW)
        self.assertTrue(first["scanned"])
        self.assertEqual(len(first["rows"]), 10)
        # 10 hourly + 10 tickers + 3 rotating coins at 3 faster speeds.
        self.assertEqual(len(self.getter.calls), 29)
        self.assertEqual(len(first["timeframes"]), 19)
        self.assertEqual(len(self.picks.calls), 1)
        self.assertTrue(self.picks.calls[0][2])       # start=True
        for r in self.picks.calls[0][0]:
            self.assertIn(r["timeframe"],
                          ("1 minute", "5 minutes", "15 minutes", "1 hour"))
            self.assertTrue(r["timeframe_reason"])
        status = self.s.continuous_status(NOW)
        self.assertEqual((status["fast"], status["fifteen_minute"],
                          status["longer"], status["hourly"]), (3, 3, 10, 10))
        self.assertEqual(status["candles_by_timeframe"]["1 minute"], 600)
        self.assertEqual(len(self.s.candles_tf("BTC-USD", 60)), 200)
        self.assertEqual(len(self.s.candles_tf("BTC-USD", 3600)), 200)
        fast = self.farm.one(
            "SELECT * FROM spot_timeframes WHERE product='BTC-USD' "
            "AND granularity=60")
        self.assertEqual(fast["fees_clear"], 0)
        self.assertIn("does not clear", fast["reason"])
        self.assertEqual(self.beats[-1][0], "coins")

        calls = len(self.getter.calls)
        self.assertFalse(self.s.continuous_poll(NOW + 299)["ran"])
        self.assertEqual(len(self.getter.calls), calls)   # not due
        second = self.s.continuous_poll(NOW + 300)
        self.assertTrue(second["scanned"])
        # 10 tickers + 9 faster speeds: the newest closed hourly
        # candle is already saved, so twelve days for ten coins
        # are not downloaded again inside the recording minute.
        self.assertEqual(len(self.getter.calls) - calls, 19)
        # Next three coins scouted; hourly readings not refetched.
        self.assertEqual(len(second["timeframes"]), 9)
        self.assertEqual(len(self.s.candles_tf("XRP-USD", 900)), 200)
        self.assertEqual(self.s.continuous_status(NOW + 300)["fast"], 6)
        # Same product, state and reason refused inside an hour:
        # the pick chain is not spammed every five minutes.
        self.assertEqual(second["candidates"], [])
        self.assertEqual(len(self.picks.calls), 1)

    def test_429_pause_is_saved_escalates_and_resumes_itself(self):
        self.on()
        self.getter.fail = "429"
        self.s.get = PacedGetter(getter=self.getter, interval=0)
        first = self.s.continuous_poll(NOW)
        self.assertTrue(first["paused"])
        self.assertEqual(first["paused_until"], NOW + 900)
        self.assertEqual(len(self.getter.calls), 1)
        self.s.continuous_poll(NOW + 100)
        self.assertEqual(len(self.getter.calls), 1)       # zero calls
        again = self.s.continuous_poll(NOW + 900)
        # PacedGetter's in-run stop was cleared by the saved pause
        # ending, so a real retry happened and the pause escalated.
        self.assertEqual(len(self.getter.calls), 2)
        self.assertEqual(again["paused_until"], NOW + 900 + 1800)
        self.getter.fail = None
        resumed = self.s.continuous_poll(NOW + 2700)
        self.assertTrue(resumed["scanned"])
        self.assertFalse(resumed["paused"])
        self.assertEqual(self.farm.get_setting("spot_pause_level"), "0")

    def test_fast_speed_rejected_when_fees_do_not_clear(self):
        rows = [
            {"granularity": 60, "label": "1 minute", "move_pct": 0.2,
             "volatility_pct": 0.05, "candles": 200, "fees_clear": 0,
             "spread_pct": 0.1, "volume_usd": 10_000_000},
            {"granularity": 900, "label": "15 minutes", "move_pct": 0.8,
             "volatility_pct": 0.2, "candles": 200, "fees_clear": 0,
             "spread_pct": 0.1, "volume_usd": 10_000_000},
            {"granularity": 3600, "label": "1 hour", "move_pct": 3.0,
             "volatility_pct": 0.7, "candles": 200, "fees_clear": 1,
             "spread_pct": 0.1, "volume_usd": 10_000_000}]
        chosen = self.s.choose_timeframe(rows, CFG)
        self.assertEqual(chosen["label"], "1 hour")
        self.assertIn("clears", chosen["reason"])
        rows[1].update(move_pct=2.6, fees_clear=1, volatility_pct=1.0)
        self.assertEqual(self.s.choose_timeframe(rows, CFG)["label"],
                         "15 minutes")
        self.assertEqual(self.s.choose_timeframe([], CFG)["label"],
                         "1 hour")

    def test_open_campaign_each_minute_sync_and_not_a_candidate(self):
        self.on()
        c = make_campaign("BTC-USD", "CYCLE_GRID", dict(CFG), scan_row(),
                          NOW - 3600)
        self.s._store(c)
        self.farm.set_setting("spot_continuous_last_scan", repr(NOW))
        first = self.s.continuous_poll(NOW)
        self.assertTrue(first["updated"])
        self.assertEqual(len(self.getter.calls), 1)       # its ticker
        self.assertEqual(self.picks.syncs, [NOW])
        self.s.continuous_poll(NOW + 30)
        self.assertEqual(len(self.getter.calls), 2)  # every cycle
        self.assertTrue(self.s.continuous_poll(NOW + 60)["updated"])
        self.assertEqual(len(self.getter.calls), 3)
        scan = self.s.continuous_poll(NOW + 300)
        self.assertTrue(scan["scanned"])
        self.assertNotIn("BTC-USD",
                         [r["product"] for r in scan["candidates"]])

    def test_partial_scan_judges_no_new_pick(self):
        self.on()
        self.getter.bad_coins = {"ADA"}
        result = self.s.continuous_poll(NOW)
        self.assertEqual(len(result["rows"]), 9)
        self.assertIn("partial scan", result["reason"])
        self.assertEqual(self.picks.calls, [])

    def test_passes_plus_best_three_skips_only(self):
        self.on()
        rows = [{"product": "C%d-USD" % i, "state": "RANGE",
                 "passed": 1 if i == 0 else 0, "score": i / 10,
                 "reasons": "passes" if i == 0 else "thin 24h volume",
                 "spread_pct": 0.1, "volume_usd": 10_000_000}
                for i in range(8)]
        out, _cooldowns = self.s._candidates(rows, NOW, CFG)
        self.assertEqual([r["product"] for r in out],
                         ["C0-USD", "C7-USD", "C6-USD", "C5-USD"])
        self.assertTrue(all(r["timeframe"] == "1 hour" for r in out))

    def test_real_lane_heartbeat_if_present(self):
        del self.farm.trading.heartbeat
        if not callable(getattr(self.farm.trading, "heartbeat", None)):
            self.skipTest("no lane heartbeat in this tree")
        self.on()
        self.assertTrue(self.s.continuous_poll(NOW)["scanned"])
        lanes = {r["lane"]: r for r in self.farm.trading.lane_status(NOW)}
        self.assertFalse(lanes["coins"]["stale"])
        self.assertEqual(lanes["coins"]["counts"]["coins_watched"], 10)

    def test_backfill_two_hundred_candles_each_speed(self):
        self.on()
        self.s.backfill_timeframes(NOW, coins=["BTC"])
        for g in (60, 300, 900, 3600):
            self.assertEqual(len(self.s.candles_tf("BTC-USD", g)), 200, g)
        self.assertEqual(self.s.continuous_status(NOW)["readings"], 4)


if __name__ == "__main__":
    unittest.main()
