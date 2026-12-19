"""The sizing governor: fractions earned from the graded
record, a smooth drawdown taper, a short cooldown after three
straight losses, a lockout only when bad graded chances and a
real drawdown arrive together -- and no daily-loss stop, ever.
Offline, synthetic records only."""
import sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm import governor as G


def seed_polymarket_skill(farm, now, n, model_prob, market_price,
                          win_count):
    """Graded Polymarket chances the sampler in learning.py reads:
    a graded shadow row carries the market's own price, a signal
    on the same market carries the model's chance.  The first
    ``win_count`` of ``n`` markets came up Yes."""
    from agent_farm.polymarket import ensure_schema
    ensure_schema(farm)
    base = now - 30000
    for i in range(n):
        mid = "M%d" % i
        won = 1.0 if i < win_count else 0.0
        ts = base + i * 50
        farm.ex("INSERT INTO polymarket_markets(market_id,"
                "outcomes_json) VALUES(?,?)", (mid, '["Yes","No"]'))
        farm.ex("INSERT INTO polymarket_shadow(market_id,outcome,"
                "graded_ts,price_0) VALUES(?,?,?,?)",
                (mid, won, ts, market_price))
        farm.ex("INSERT INTO polymarket_signals(market_id,outcome,"
                "model_prob,ts) VALUES(?,?,?,?)",
                (mid, "Yes", model_prob, ts))


def seed_pick(farm, lane, pnl, ts, symbol="S"):
    farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,state,"
            "price,dollars,pnl,outcome_ts) VALUES(?,?,?,"
            "'settled',0.5,10,?,?)", (ts, lane, symbol, pnl, ts))


class GovernorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        self.now = time.time()
        # The $1,000 whole these tests measure drawdown against,
        # recorded the way a real farm's money setup records it.
        # (The governor's old invented-1000 fallback is gone --
        # v2.4.2; an unrecorded allowance now skips the governor
        # with a records_failure alert instead.)
        self.farm.set_setting("dyn_allowance", "1000")

    def test_fraction_floor_with_no_record(self):
        out = G.evaluate(self.farm, "kalshi", self.now)
        self.assertEqual(out["fraction"], 0.10)
        self.assertEqual(G.kelly_fraction(self.farm, "kalshi", self.now),
                         0.10)
        self.assertFalse(out["blocked"])
        self.assertEqual(out["multiplier"], 1.0)
        self.assertIsNone(out["skill"])
        self.assertTrue(out["plain"])
        row = self.farm.one("SELECT * FROM governor_state WHERE "
                            "lane='kalshi'")
        self.assertIsNotNone(row)
        self.assertEqual(row["fraction"], 0.10)

    def test_missing_allowance_skips_with_alert_no_invented_number(self):
        # A farm whose money setup never recorded an allowance
        # and whose ledger states no whole: the governor must
        # SKIP (fraction 0, reason recorded) and fire a
        # records_failure alert -- never judge against the old
        # invented $1,000 fallback (removed in v2.4.2).
        import json as _json
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        farm2 = Farm(Path(tmp2.name) / "data")
        self.addCleanup(farm2.close)
        out = G.evaluate(farm2, "kalshi", self.now)
        self.assertTrue(out["blocked"])
        self.assertEqual(out["fraction"], 0.0)
        self.assertIn("Governor skipped", out["reason"])
        from agent_farm import architecture as arch
        arch.ensure_schema(farm2)
        hits = []
        for r in farm2.q("SELECT * FROM process_events ORDER BY id"):
            if r["decision"] != "alert":
                continue
            try:
                body = _json.loads(r["payload"] or "{}")
            except Exception:
                body = {}
            if body.get("kind") == "records_failure":
                hits.append(r)
        self.assertEqual(len(hits), 1, hits)
        # A second evaluation does not re-alert (transition only).
        G.evaluate(farm2, "kalshi", self.now)
        n = 0
        for r in farm2.q("SELECT * FROM process_events ORDER BY id"):
            if r["decision"] != "alert":
                continue
            try:
                body = _json.loads(r["payload"] or "{}")
            except Exception:
                body = {}
            if body.get("kind") == "records_failure":
                n += 1
        self.assertEqual(n, 1)

    def test_fraction_rises_when_model_beats_market(self):
        # Model said 80% and was right 80 of 100 times (miss 0.16);
        # the market price said 50% on the same record (miss 0.25).
        # Skill is +0.36, past the +0.10 that earns the ceiling.
        seed_polymarket_skill(self.farm, self.now, n=100,
                              model_prob=0.8, market_price=0.5,
                              win_count=80)
        out = G.evaluate(self.farm, "polymarket", self.now)
        self.assertIsNotNone(out["skill"])
        self.assertGreater(out["skill"], 0.10)
        self.assertEqual(out["samples"], 100)
        self.assertEqual(out["fraction"], 0.25)
        self.assertFalse(out["blocked"])

    def test_drawdown_taper_is_smooth_and_bottoms_at_point_four(self):
        base = self.now - 20000
        # Peak +$200, then -$60 back: 6% of the $1,000 allowance
        # below the peak; the taper starts at the first dollar of
        # drawdown, so 6% is 60% down the taper -> 0.64.
        seed_pick(self.farm, "kalshi", 200, base)
        seed_pick(self.farm, "kalshi", -60, base + 100)
        out = G.evaluate(self.farm, "kalshi", self.now)
        self.assertAlmostEqual(out["drawdown"], 0.06)
        self.assertAlmostEqual(out["multiplier"], 0.64)
        self.assertFalse(out["blocked"])
        # Another -$60: 12% below the peak, past the 10% end of
        # the taper, so the multiplier sits at its 0.4 floor.
        seed_pick(self.farm, "kalshi", -60, base + 200)
        out = G.evaluate(self.farm, "kalshi", self.now)
        self.assertAlmostEqual(out["drawdown"], 0.12)
        self.assertEqual(out["multiplier"], 0.4)

    def test_cooldown_blocks_after_three_losses_and_lifts(self):
        base = self.now - 5000
        for i in range(3):
            seed_pick(self.farm, "coins", -5, base + i * 10)
        out = G.evaluate(self.farm, "coins", base + 100)
        self.assertTrue(out["blocked"])
        self.assertEqual(out["fraction"], 0.0)
        self.assertIn("Cooldown", out["reason"])
        # 30 minutes after the third loss in the streak (the
        # oldest of the three), the lane resumes by itself.
        out = G.evaluate(self.farm, "coins", base + 1801)
        self.assertFalse(out["blocked"])
        self.assertEqual(out["fraction"], 0.10)

    def test_lockout_needs_skill_and_drawdown_together(self):
        base = self.now - 40000
        # Bad graded chances alone: model said 90%, right only
        # 20% of the time, while the market price said 20%.
        seed_polymarket_skill(self.farm, self.now, n=250,
                              model_prob=0.9, market_price=0.2,
                              win_count=50)
        out = G.evaluate(self.farm, "polymarket", self.now)
        self.assertLessEqual(out["skill"], -0.02)
        self.assertGreaterEqual(out["samples"], 200)
        self.assertFalse(out["blocked"])      # no drawdown yet
        # A real drawdown alone is not enough either: a second
        # lane with the same fall but no graded record stays open.
        for lane in ("polymarket", "coins"):
            seed_pick(self.farm, lane, 200, base)
            seed_pick(self.farm, lane, -160, base + 100)
        out = G.evaluate(self.farm, "coins", self.now)
        self.assertIsNone(out["skill"])
        self.assertGreater(out["drawdown"], 0.05)
        self.assertFalse(out["blocked"])
        # Both together lock the lane out, with the reason said.
        out = G.evaluate(self.farm, "polymarket", self.now)
        self.assertTrue(out["blocked"])
        self.assertEqual(out["fraction"], 0.0)
        self.assertIn("worse than the market price", out["reason"])

    def test_no_daily_loss_stop(self):
        # $900 lost today sounds like a lot, but against a typed
        # $100,000 allowance the lane is under 1% below its peak
        # and its graded record is fine: nothing pauses it.  There
        # is no calendar rule in the governor to trip.
        self.farm.set_setting("dyn_allowance", "100000")
        for i in range(3):
            seed_pick(self.farm, "kalshi", -300,
                      self.now - 3700 + i * 100)
        out = G.evaluate(self.farm, "kalshi", self.now)
        self.assertEqual(out["net_pnl"], -900)
        self.assertLess(out["drawdown"], 0.02)
        self.assertFalse(out["blocked"])
        # Not blocked and still at the floor fraction: the only
        # effect is the drawdown taper itself (0.9% down -> 0.946),
        # which is peak-based, not calendar-based.
        self.assertAlmostEqual(out["multiplier"], 0.946)
        self.assertEqual(out["fraction"], 0.10)

    def test_evaluate_all_and_caps(self):
        outs = G.evaluate_all(self.farm, self.now)
        self.assertEqual([o["lane"] for o in outs],
                         ["kalshi", "polymarket", "coins"])
        # v2.4.0: the fixed 5% / 10% caps are GONE as governing
        # constants (Joshua's order). They survive only as the
        # allocation analyst's starting priors in allocation.py,
        # adjustable per platform from graded evidence.
        self.assertFalse(hasattr(G, "PER_TRADE_CAP"))
        self.assertFalse(hasattr(G, "EVENT_GROUP_CAP"))
        from agent_farm import allocation as A
        self.assertEqual(A.PRIOR_MAX_RISK_FRACTION, 0.05)
        self.assertEqual(A.PRIOR_GROUP_FRACTION, 0.10)
        rows = self.farm.q("SELECT lane FROM governor_state "
                           "ORDER BY lane")
        self.assertEqual(len(rows), 3)


if __name__ == "__main__":
    unittest.main()
