"""Item 3 proof: the sizing governor actually governs picks.

Through the real allocate() path with a real farm:
* two different picks in one batch get different sizes;
* a lane whose graded chances beat the market price sees its
  Kelly fraction rise from the 0.10 floor toward 0.25 -- the
  scale-up path fires (the old stack's never did);
* three straight losses pause the lane, so the NEXT similar
  pick sizes at $0 with the governor's reason on it -- a loss
  changes the next pick before it trades;
* a real drawdown tapers the next pick's size without any
  daily-loss stop.
"""
import json
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.test_all_data_learning_visible import make, cand  # noqa: E402
from agent_farm.picks import allocate, MAIN_RULE  # noqa: E402
from agent_farm import governor  # noqa: E402

LIMITS = {"allowance": 1000}


def _pin_kalshi(farm):
    """v2.4.0 per-platform accounts: both farms in a comparison
    must back Kalshi with the same starting balance, or the
    migration's volume split (not the governor) drives the
    sizes. Kalshi gets the whole pot; the others zero."""
    farm.ex("CREATE TABLE IF NOT EXISTS platform_accounts("
            "platform TEXT PRIMARY KEY, start REAL NOT NULL,"
            "ts REAL NOT NULL)")
    for p, amt in (("kalshi", 1000.0), ("polymarket", 0.0),
                   ("coins", 0.0)):
        farm.ex("INSERT INTO platform_accounts(platform,start,ts)"
                " VALUES(?,?,?) ON CONFLICT(platform) DO UPDATE"
                " SET start=excluded.start", (p, amt, 0.0))


def _seed_skill(farm, now, model_good=True):
    """60 settled windows: the market said 50% on every one
    (snapshot ask), half came up yes.  Our model's graded picks
    said 90% on the yes windows and 10% on the no windows when
    model_good -- Brier far under the market's 0.25 -- or the
    mirror image when not."""
    for i in range(60):
        t, close = "S%d" % i, now - 100000 + i * 900
        result = "yes" if i % 2 == 0 else "no"
        farm.ex("INSERT INTO kalshi_windows(ticker,open_ts,close_ts,"
                "target,result) VALUES(?,?,?,?,?)",
                (t, close - 900, close, 100000, result))
        farm.ex("INSERT INTO kalshi_snapshots(ticker,ts,yes_bid,"
                "yes_ask,no_bid,no_ask,seconds_left) "
                "VALUES(?,?,?,?,?,?,?)",
                (t, close - 600, .49, .50, .49, .51, 600))
        if model_good:
            prob = 0.90 if result == "yes" else 0.10
        else:
            prob = 0.10 if result == "yes" else 0.90
        farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,rule,"
                "side,state,price,dollars,pnl,numbers,outcome_ts,"
                "model_prob) VALUES(?,'kalshi',?,'r','yes','settled',"
                "0.5,10,0,?,?,?)",
                (close - 600, t, json.dumps({"timeframe": "15m"}),
                 close - 60, prob))


class GovernorSizingTests(unittest.TestCase):
    def test_two_picks_different_sizes(self):
        tmp, farm, _p, now = make(False)
        try:
            rows = allocate(
                [cand(),
                 cand(symbol="W2", group_key="g2",
                      calibrated_prob=0.62, price=0.40,
                      model_prob=0.68)],
                LIMITS, farm=farm, now=now)
            self.assertEqual(len(rows), 2)
            self.assertGreater(rows[0]["dollars"], 0)
            self.assertGreater(rows[1]["dollars"], 0)
            self.assertNotAlmostEqual(rows[0]["dollars"],
                                      rows[1]["dollars"], places=2)
        finally:
            tmp.cleanup()

    def test_winning_record_scales_up(self):
        tmp, farm, _p, now = make(False)
        tmp2, farm2, _p2, now2 = make(False)
        try:
            _seed_skill(farm, now, model_good=True)
            verdict = governor.evaluate(farm, "kalshi", now)
            self.assertIsNotNone(verdict["skill"])
            self.assertGreater(verdict["skill"], 0.10)
            self.assertAlmostEqual(verdict["fraction"], 0.25,
                                   places=6)
            base = allocate([cand()], LIMITS, farm=farm2, now=now2)[0]
            up = allocate([cand()], LIMITS, farm=farm, now=now)[0]
            self.assertGreater(up["dollars"], base["dollars"] * 2)
            self.assertEqual(
                up["sizing"]["governor"]["fraction"], 0.25)
        finally:
            tmp.cleanup()
            tmp2.cleanup()

    def test_losses_pause_the_next_pick(self):
        tmp, farm, _p, now = make(False)
        try:
            before = allocate([cand()], LIMITS, farm=farm, now=now)[0]
            self.assertGreater(before["dollars"], 0)
            for i in range(3):
                farm.ex("INSERT INTO dynamic_picks(created,lane,"
                        "symbol,rule,side,state,price,dollars,pnl,"
                        "numbers,outcome_ts) VALUES(?,'kalshi',?,"
                        "'r','yes','settled',0.10,10,-5,?,?)",
                        (now - 400 + i * 60, "L%d" % i,
                         json.dumps({"timeframe": "15m"}),
                         now - 300 + i * 60))
            after = allocate([cand()], LIMITS, farm=farm, now=now)[0]
            self.assertEqual(after["dollars"], 0.0)
            self.assertIn("governor", after["sizing"])
            self.assertTrue(after["sizing"]["governor"]["blocked"])
        finally:
            tmp.cleanup()

    def test_drawdown_tapers_without_a_daily_stop(self):
        tmp, farm, _p, now = make(False)
        _pin_kalshi(farm)
        try:
            # Peak +$100, then -$60 of losses: 6% drawdown on the
            # $1,000 allowance; the taper starts at the first
            # dollar of drawdown, so the multiplier is 0.64 and
            # the lane is NOT blocked.
            farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                    "rule,side,state,price,dollars,pnl,numbers,"
                    "outcome_ts) VALUES(?,'kalshi','P0','r','yes',"
                    "'settled',0.5,100,100,?,?)",
                    (now - 9000, json.dumps({"timeframe": "15m"}),
                     now - 8900))
            farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                    "rule,side,state,price,dollars,pnl,numbers,"
                    "outcome_ts) VALUES(?,'kalshi','P1','r','yes',"
                    "'settled',0.5,100,-60,?,?)",
                    (now - 8000, json.dumps({"timeframe": "15m"}),
                     now - 7900))
            verdict = governor.evaluate(farm, "kalshi", now)
            self.assertFalse(verdict["blocked"])
            self.assertAlmostEqual(verdict["multiplier"], 0.64,
                                   places=6)
            clean_tmp, clean, _cp, clean_now = make(False)
            _pin_kalshi(clean)
            try:
                full = allocate([cand()], LIMITS, farm=clean,
                                now=clean_now)[0]
                tapered = allocate([cand()], LIMITS, farm=farm,
                                   now=now)[0]
                self.assertAlmostEqual(
                    tapered["dollars"] / full["dollars"], 0.64,
                    places=1)
            finally:
                clean_tmp.cleanup()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
