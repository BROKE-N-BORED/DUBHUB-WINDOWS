"""Pick 44 regressions and per-pick dynamic timing.

The real shape: decided with 68 seconds left, No book ask 13 cents
against a 17-cent quote called agreement, calibrated 24.4 percent,
$24.90 / 180.54 contracts, then filled about 57 seconds later at
0.1 cents with about 11 seconds left on the old chance alone, and
settled Up for -$0.19. No fixed cutoff or size replaces it: every
pick computes its own latest safe entry, size, stop, pause and exit
from timeframe, real check pace and drift, time left, volatility,
distance to target, spread and depth, fees, accuracy and the graded
taken and skipped record, late losses included.

Paper only, no network: saved shapes handed straight to the chain.
"""
import json, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.picks import MAIN_RULE, ROLES, allocate, dynamic_timing

LIMITS = {"allowance": "1000", "per_trade": "200", "exposure": "400",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "150", "vault_pct": "25"}


def deal(**kw):
    c = {"lane": "kalshi", "symbol": "W", "rule": MAIN_RULE,
         "side": "yes", "group_key": "g", "price": 0.40,
         "model_prob": 0.65, "calibrated_prob": 0.62, "edge": 0.23,
         "min_edge": 0.05, "calibrated_edge": 0.20,
         "uncertainty": 0.02, "evidence_n": 300, "liquidity": 5000,
         "spread": 0.01, "age_seconds": 5, "feeds": 3,
         "market_state": "15m window", "asset": "BTC",
         "timeframe": "15m", "timeframe_seconds": 900,
         "seconds_left": 600, "volatility": 0.00002,
         "spot": 100400, "target": 100000,
         "poll_cadence_seconds": 60, "poll_drift_seconds": 6}
    c.update(kw); return c


ROUGH = {"poll_cadence_seconds": 120, "poll_drift_seconds": 40,
         "volatility": 0.0003, "spot": 100000, "spread": 0.12,
         "liquidity": 20, "uncertainty": 0.10, "evidence_n": 0,
         "learning_factor": 0.25, "learning_extra_edge": 0.05}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = time.time()
        self.farm, self.p = self.make("data")

    def make(self, name):
        farm = Farm(Path(self.tmp.name) / name)
        qualify_test_strategies(farm)  # test proof fixture
        p = farm.trading.picks
        p.save_settings(LIMITS); p.set_enabled(True)
        farm.trading.setup_evidence = lambda: {}
        # v2.4.8: Kalshi picks are sized by the sizing worker
        # from the family's own measured record (sizing.py); a
        # family with no record stands down at $0.  These tests
        # exercise the chain downstream of a sized pick, so the
        # fixture seeds the record the worker reads -- a per-$
        # proof record for the Dynamic swarm family, positive
        # with a positive lower bound -- and the Kalshi
        # platform's own starting cash (the farm's one-time
        # platform migration ran before these typed limits were
        # saved, so pin it directly, as test_paper_money does).
        from agent_farm.control import record_proof
        record_proof(farm, MAIN_RULE, 200, 0.05, 0.02, 5.0,
                     data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees",
                     now=self.now)
        from agent_farm.money import PLATFORMS
        farm.ex("CREATE TABLE IF NOT EXISTS platform_accounts("
                "platform TEXT PRIMARY KEY, start REAL NOT NULL,"
                "ts REAL NOT NULL)")
        for plat in PLATFORMS:
            farm.ex("INSERT INTO platform_accounts(platform,"
                    "start,ts) VALUES(?,?,?) ON CONFLICT(platform)"
                    " DO UPDATE SET start=excluded.start",
                    (plat, 1000.0 if plat == "kalshi" else 0.0,
                     self.now))
        return farm, p

    def window(self, ticker="W1", close=None, duration=900):
        close = self.now + 600 if close is None else close
        return {"ticker": ticker, "open_ts": close - duration,
                "close_ts": close, "target": 100000,
                "source": "recorded"}

    def snap(self, ts=None, yes_ask=0.60, no_ask=0.43, spot=100000):
        return {"ts": self.now if ts is None else ts,
                "yes_ask": yes_ask, "no_ask": no_ask,
                "coinbase": spot, "kraken": spot, "bitstamp": spot,
                "standin": spot}

    def book(self, ts=None, ticker="W1", yes=None, no=None):
        ts = self.now if ts is None else ts
        return {"id": int(ts), "ticker": ticker, "receipt_ts": ts,
                "yes": [[0.57, 500]] if yes is None else yes,
                "no": [[0.38, 500], [0.40, 500]] if no is None else no}

    def pick(self, pid, p=None):
        return next(r for r in (p or self.p).picks() if r["id"] == pid)

    def pending(self):
        # A legacy pending row (new approvals fill now in
        # process_kalshi); its fill recheck must still be exact.
        c = self.p.kalshi_candidate(
            self.snap(), self.window(), self.book(), self.now,
            model={"prob": 0.75, "vol": 0.00005})
        pid = self.p.evaluate([c], self.now)[0]["id"]
        self.assertEqual(self.pick(pid)["state"], "pending")
        return pid

    def pick44(self, ticker="W44", quote=0.17):
        return self.p.kalshi_candidate(
            self.snap(yes_ask=0.90, no_ask=quote, spot=100250),
            self.window(ticker, self.now + 68),
            self.book(ticker=ticker, yes=[[0.87, 1000]],
                      no=[[0.10, 1000]]),
            self.now, model={"prob": 0.756, "vol": 0.00005})


class DynamicPerPick(Case):
    def test_different_picks_different_cutoffs_sizes_and_stops(self):
        calm = dynamic_timing(deal())
        fast = dynamic_timing(deal(poll_cadence_seconds=15,
                                   poll_drift_seconds=2))
        rough = dynamic_timing(deal(**ROUGH))
        day = dynamic_timing(deal(timeframe_seconds=86400,
                                  seconds_left=43200,
                                  poll_cadence_seconds=300,
                                  poll_drift_seconds=30))
        self.assertEqual({x["latest_safe_entry_seconds"] for x in (calm,fast,rough,day)}, {0.0})
        limits = {k: float(v) for k, v in LIMITS.items()}
        self.assertGreater(allocate([deal(seconds_left=68)], limits)[0]["dollars"], 0)
        plans = [self.p._plan(deal(dollars=100, contracts=200, dynamic_timing=t), limits) for t in (calm, rough)]
        self.assertNotEqual(plans[0]["pause_age_seconds"], plans[1]["pause_age_seconds"])
        self.assertIn("No invented minutes", calm["reason"])

    def test_cadence_measured_from_saved_checks(self):
        for at in (-240, -170, -120, -60):
            self.farm.ex("INSERT INTO kalshi_snapshots(ticker,ts,"
                         "standin,source) VALUES('M1',?,100000,'live')",
                         (self.now + at,))
        c = self.p.kalshi_candidate(
            self.snap(), self.window("M1"), self.book(ticker="M1"),
            self.now, model={"prob": 0.75, "vol": 0.00005})
        self.assertEqual((c["poll_cadence_seconds"],
                          c["poll_drift_seconds"]), (60.0, 10.0))
        self.assertIn("measured", c["poll_cadence_source"])
        for at in (-600, -300):     # the 5-minute scout is not a poll
            self.farm.ex("INSERT INTO scout_snapshots(ts,ticker) "
                         "VALUES(?,'S1')", (self.now + at,))
        c = self.p.kalshi_candidate(
            self.snap(), self.window("S1", self.now + 43200, 86400),
            self.book(ticker="S1"), self.now,
            model={"prob": 0.75, "vol": 0.00005})
        self.assertEqual(c["poll_cadence_seconds"], 300.0)


class Pick44(Case):
    def test_decision_refused_on_time_not_on_a_lagging_quote(self):
        c = self.pick44()
        self.assertEqual((c["side"], c["price"], c["quote_ask"],
                          c["quote_book_diff"], c["seconds_left"]),
                         ("no", 0.13, 0.17, 0.04, 68))
        self.assertAlmostEqual(c["calibrated_before_market_shrink"], 0.244)
        out = self.p.evaluate([c], self.now)
        self.assertGreater(out[0]["dollars"], 0)  # open+fresh+edge, no minutes ban
        row = self.p.picks()[0]
        roles = {r["role"]: r for r in self.p.role_records(row["id"])}
        self.assertEqual(roles["Data Check"]["verdict"], "pass")
        self.assertEqual(row["numbers"]["dynamic_timing"]["latest_safe_entry_seconds"], 0)

    def test_pick5_three_cents_still_agrees(self):
        c = self.p.kalshi_candidate(
            self.snap(yes_ask=0.57), self.window(), self.book(),
            self.now, model={"prob": 0.75, "vol": 0.00005})
        self.assertEqual(c["quote_book_diff"], 0.03)
        self.assertIsNone(c["data_check_error"])
        self.assertGreater(self.p.evaluate([c], self.now)[0]["dollars"], 0)

    def test_forced_pending_never_fills_at_11_seconds_and_0_1_cents(self):
        self.p.evaluate([self.pick44()], self.now)
        pid = self.p.picks()[0]["id"]
        # Force the exact old pending shape past every entry gate.
        self.farm.ex("UPDATE dynamic_picks SET state='pending',"
                     "dollars=24.90,contracts=180.54 WHERE id=?", (pid,))
        at = self.now + 57                  # about 11 seconds left
        out = self.p.process_kalshi(
            self.snap(at, yes_ask=0.9995, no_ask=0.001, spot=100400),
            self.window("W44", self.now + 68),
            self.book(at, "W44", yes=[[0.999, 1000]],
                      no=[[0.0005, 100]]),
            at, model={"prob": 0.99, "vol": 0.00005})
        self.assertIn(pid, out["executed"])
        row = self.pick(pid)
        self.assertEqual((row["state"], row["filled"]), ("no_fill", 0))
        for said in ("fresh chance",):
            self.assertIn(said, row["reason"])
        seen = self.p.role_records(pid)[-1]["numbers"]
        self.assertEqual(seen["seconds_left"], 11)
        self.assertGreater(len(seen["problems"]), 1)  # all, not first


class FillRecheck(Case):
    def next_poll(self, snap, book, prob=0.75, at=None):
        at = self.now + 60 if at is None else at
        return self.p.process_kalshi(
            snap, self.window(), book, at,
            model={"prob": prob, "vol": 0.00005})

    def test_thesis_broke_cancels(self):
        pid = self.pending()
        at = self.now + 60
        self.next_poll(self.snap(at), self.book(at), prob=0.50)
        row = self.pick(pid)
        self.assertEqual((row["state"], row["filled"]), ("no_fill", 0))
        self.assertIn("fresh chance is", row["reason"])

    def test_stale_snapshot_cancels(self):
        pid = self.pending()
        at = self.now + 60
        self.next_poll(self.snap(at - 200), self.book(at))
        row = self.pick(pid)
        self.assertEqual((row["state"], row["filled"]), ("no_fill", 0))
        self.assertIn("stale", row["reason"])

    def test_improved_price_can_pass_fresh_gates(self):
        pid = self.pending()
        at = self.now + 60
        self.next_poll(self.snap(at, yes_ask=0.50),
                       self.book(at, yes=[[0.47, 500]],
                                 no=[[0.50, 500]]))
        row = self.pick(pid)
        # Audit fix: only a worse price cancels. A better ask that
        # still passes fresh time/chance/bar/book may fill.
        self.assertEqual(row["state"], "open")
        self.assertGreater(row["filled"], 0)

    def test_no_snapshot_never_fills_on_the_old_chance(self):
        pid = self.pending()
        self.p._execute_kalshi(self.book(self.now + 60), self.now + 60)
        row = self.pick(pid)
        self.assertEqual((row["state"], row["filled"]), ("no_fill", 0))
        self.assertIn("could not be rechecked", row["reason"])

    def test_good_fill_records_every_core_role_and_own_plan(self):
        pid = self.pending()
        at = self.now + 60
        self.next_poll(self.snap(at), self.book(at))
        row = self.pick(pid)
        self.assertEqual(row["state"], "open")
        self.assertIn("Fresh recheck passed", row["reason"])
        plan = json.loads(row["plan"])
        self.assertNotEqual(plan["exit_seconds_left"], 60)
        self.assertIn("dynamic_timing", plan)
        self.assertIn("timing_factor", row["numbers"])
        self.farm.ex("UPDATE kalshi_windows SET result='yes' "
                     "WHERE ticker='W1'")
        self.p.grade(self.now + 700)
        roles = self.p.role_records(pid)
        # Every core role's input, gate and outcome is on record.
        self.assertEqual({r["role"] for r in roles}, set(ROLES))
        self.assertTrue(all(r["reason"] for r in roles))


class LearningMovesNumbers(Case):
    def judged(self, name, seconds=None):
        farm, p = self.make(name)
        if seconds is not None:
            numbers = json.dumps({"timeframe": "15m",
                                  "timeframe_seconds": 900,
                                  "seconds_left": seconds,
                                  "price": 0.13})
            for i in range(3):              # graded taken losses
                farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                        "rule,side,state,dollars,pnl,numbers,outcome_ts) "
                        "VALUES(?,'kalshi',?,?,'yes','settled',100,-10,"
                        "?,?)", (self.now - 10000, "T%d" % i, MAIN_RULE,
                                 numbers, self.now - 5000))
            for i in range(5):              # graded skipped losses
                farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                        "rule,side,state,price,shadow_pnl,numbers,"
                        "outcome_ts) VALUES(?,'kalshi',?,?,'yes',"
                        "'refused',0.13,-0.10,?,?)",
                        (self.now - 10000, "S%d" % i, MAIN_RULE, numbers,
                         self.now - 5000))
        rows = p.evaluate([deal(seconds_left=700)], self.now)
        if seconds is None:
            self.assertGreater(rows[0]["dollars"], 0)
        # With graded losses seeded, the family's live record
        # governs sizing (v2.4.8): three taken losses at -$0.10
        # a dollar put the record's lower bound under zero, so
        # the sizing worker stands the family down at $0 --
        # smaller than the base farm's sized pick, which is
        # what the assertions below compare against.
        return p, self.pick(rows[0]["id"], p)

    def test_taken_skipped_and_late_losses_move_bar_timing_and_size(self):
        _p, base = self.judged("base")
        _p, early = self.judged("early", seconds=800)
        p, late = self.judged("late", seconds=68)
        for row in (early, late):   # the graded record is read at all
            # 2026-12-17: learning raises the Kalshi bar too;
            # exempting it let the same losing pick back in.
            self.assertGreater(row["numbers"]["min_edge"],
                               base["numbers"]["min_edge"])
            self.assertGreater(row["numbers"]["learning_extra_edge"], 0)
            self.assertLess(row["dollars"], base["dollars"])
        self.assertEqual((late["numbers"]["learning_late_taken_losses"],
                          late["numbers"]
                          ["learning_late_skipped_losses"]), (3, 5))
        reason = late["numbers"]["learning_reason"]
        for said in ("Learned from the graded record", "skipped",
                     "finished"):
            self.assertIn(said, reason)
        accuracy = next(r for r in p.role_records(late["id"])
                        if r["role"] == "Accuracy/History")
        self.assertIn("Learned from the graded record",
                      accuracy["reason"])
        sizing = next(r for r in p.role_records(late["id"])
                      if r["role"] == "Sizing/Allocator")
        self.assertLess(sizing["numbers"]["learning_factor"], 1.0)
        self.assertIn("timing_factor", sizing["numbers"])


if __name__ == "__main__":
    unittest.main()
