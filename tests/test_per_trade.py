"""Per-trade plans, same-book judging, every poll, learning.

Paper only, no network: every book, model and campaign below is a
saved shape handed straight to the chain. Two of them are the real
shapes that exposed the old bug -- pick 5 (quote 57, book ask 60,
judged at the quote and found $0 depth) and pick 11 (quote 47, book
ask 76 -- the quote lagged, and the book's own price was no deal).
"""
import json, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import Farm
from agent_farm.picks import MAIN_RULE, dynamic_edge_bar, timeframe_info

LIMITS = {"allowance": "1000", "per_trade": "200", "exposure": "400",
          "trade_loss_pct": "35", "profit_pct": "40",
          "correlation": "150", "vault_pct": "25"}


def cand(**kw):
    c = {"lane": "kalshi", "symbol": "W1", "rule": MAIN_RULE,
         "side": "yes", "group_key": "g1", "price": 0.40,
         "model_prob": 0.65, "calibrated_prob": 0.62, "edge": 0.23,
         "min_edge": 0.05, "calibrated_edge": 0.20,
         "uncertainty": 0.02, "evidence_n": 200, "liquidity": 10000,
         "spread": 0.01, "age_seconds": 5, "feeds": 3,
         "market_state": "15m window", "asset": "BTC",
         "timeframe": "15m", "timeframe_seconds": 900,
         "seconds_left": 600}
    c.update(kw); return c


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir); self.p = self.farm.trading.picks
        qualify_test_strategies(self.farm)  # test proof fixture
        self.p.save_settings(LIMITS); self.p.set_enabled(True)
        self.now = time.time()
        # Recorded shape: the model said 70 and won 60, in two setups.
        def trades(tag):
            return [{"ticker": "%s%d" % (tag, i), "decision_ts": i,
                     "side": "yes", "chance": 0.70, "won": i < 60,
                     "close_ts": self.now - 86400} for i in range(100)]
        self.farm.trading.setup_evidence = lambda: {
            "Careful Learner": {"trades": trades("A")},
            "Balanced Tester": {"trades": trades("B")}}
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
        record_proof(self.farm, MAIN_RULE, 200, 0.05, 0.02, 5.0,
                     data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees",
                     now=self.now)
        from agent_farm.money import PLATFORMS
        self.farm.ex("CREATE TABLE IF NOT EXISTS "
                     "platform_accounts(platform TEXT PRIMARY "
                     "KEY, start REAL NOT NULL, ts REAL NOT NULL)")
        for p in PLATFORMS:
            self.farm.ex(
                "INSERT INTO platform_accounts(platform,start,"
                "ts) VALUES(?,?,?) ON CONFLICT(platform) DO "
                "UPDATE SET start=excluded.start",
                (p, 1000.0 if p in ("kalshi", "coins") else 0.0,
                 self.now))

    def window(self, ticker="W1", close=None, duration=900, **kw):
        close = self.now + 600 if close is None else close
        return dict({"ticker": ticker, "open_ts": close - duration,
                     "close_ts": close, "target": 100000,
                     "source": "recorded"}, **kw)

    def snap(self, ts=None, yes_ask=0.60, no_ask=0.43, **kw):
        return dict({"ts": self.now if ts is None else ts,
                     "yes_ask": yes_ask, "no_ask": no_ask,
                     "coinbase": 100000, "kraken": 100000,
                     "bitstamp": 100000, "standin": 100000}, **kw)

    def book(self, ts=None, ticker="W1", yes=None, no=None):
        # Bids a side, ascending, as recorded: a No bid at 40 is a
        # Yes ask at 60.
        return {"id": 1 if ts is None else int(ts), "ticker": ticker,
                "receipt_ts": self.now if ts is None else ts,
                "yes": [[0.57, 500]] if yes is None else yes,
                "no": [[0.38, 500], [0.40, 500]] if no is None else no}

    def pick(self, pid=None):
        rows = self.p.picks()
        return next(r for r in rows if pid is None or r["id"] == pid)

    def open_pick(self, symbol="M1"):
        self.farm.trading.upsert_window(self.window(symbol))
        pid = self.p.evaluate([cand(symbol=symbol)], self.now)[0]["id"]
        plan = {"dollars": 41.7, "stop_loss_dollars": 10.0,
                "profit_dollars": 10.0, "stop_chance": 0.38,
                "exit_seconds_left": 60}
        self.farm.ex(
            "UPDATE dynamic_picks SET state='open',dollars=41.7,"
            "filled=100,remaining=100,avg_price=0.40,fee=1.7,pnl=NULL,"
            "fill_ts=?,plan=?,monitor_state='HOLD' WHERE id=?",
            (self.now, json.dumps(plan), pid))
        return pid

    def monitor(self, pid, yes, no, quote, prob=0.75, at=None, snap=None):
        at = self.now + 60 if at is None else at
        return self.p.monitor_one(
            snap or self.snap(at, yes_ask=quote), self.window("M1"),
            self.book(at, "M1", yes=yes, no=no), at,
            model={"prob": prob, "vol": 0.00005})


class SameBook(Case):
    def test_pick5_judged_on_the_book_with_real_depth(self):
        c = self.p.kalshi_candidate(
            self.snap(yes_ask=0.57), self.window(), self.book(),
            self.now, model={"prob": 0.85, "vol": 0.00005})
        self.assertEqual((c["side"], c["price"], c["quote_ask"]),
                         ("yes", 0.60, 0.57))
        self.assertEqual(c["liquidity"], 610.0)   # 500 at 60 + 500 at 62
        self.assertEqual((c["book_bid"], c["spread"]), (0.57, 0.03))
        self.assertEqual(c["evidence_n"], 200)    # both setups pooled
        self.assertIn("pooled", c["evidence_source"])
        # Calibration and market anchoring are separate facts:
        # 85% model corrected by the pooled record to 77%, then
        # proven-work p_used gives the 60c market 40% weight.
        self.assertAlmostEqual(c["calibrated_prob"], 0.77, places=6)
        self.assertAlmostEqual(c["p_used"], 0.702, places=6)
        self.assertEqual(c["model_weight"], 0.6)
        self.assertEqual(c["min_edge"], 0.0)
        self.assertGreater(c["calibrated_edge"], c["min_edge"])
        rows = self.p.evaluate([c], self.now)
        self.assertGreater(rows[0]["dollars"], 0)  # a compatible trade
        roles = {r["role"]: r for r in self.p.role_records(rows[0]["id"])}
        self.assertIn("book's real 60.0-cent ask",
                      roles["Data Check"]["reason"])
        self.assertIn("NEXT real book",
                      roles["Paper Execution"]["reason"])

    def test_pick11_lagging_quote_named_book_price_refused(self):
        book = self.book(yes=[[0.24, 500]], no=[[0.40, 500]])
        c = self.p.kalshi_candidate(
            self.snap(yes_ask=0.60, no_ask=0.47), self.window(), book,
            self.now, model={"prob": 0.30, "vol": 0.00005})
        self.assertEqual((c["side"], c["price"]), ("no", 0.76))
        # v1.8: a fresh book and spot are not killed for a lagging
        # shown quote. The 29-cent lag is named, the book is
        # judged, and its own 76 cents is no deal after fees.
        self.assertIsNone(c["data_check_error"])
        self.assertIn("lagged the real book by 29.0 cents",
                      c["data_check_reason"])
        self.assertEqual(self.p.evaluate([c], self.now), [])
        row = self.pick()
        self.assertEqual(row["state"], "refused")
        self.assertTrue(any(r["role"] == "Strategy"
                            and r["verdict"] == "refuse"
                            for r in self.p.role_records(row["id"])))
        # $0 depth is never a mystery: the book's real total is saved.
        self.assertEqual(row["numbers"]["ask_depth_total"], 380.0)

    def test_stale_and_apart_prices_pause_at_data_check(self):
        c = self.p.kalshi_candidate(
            self.snap(self.now - 200), self.window(), self.book(),
            self.now, model={"prob": 0.75})
        self.assertIn("over 90 seconds old", c["data_check_error"])
        self.assertIn("seconds apart", c["data_check_error"])
        self.p.evaluate([c], self.now)
        self.assertTrue(any(r["role"] == "Data Check"
                            and r["verdict"] == "refuse"
                            for r in self.p.role_records(self.pick()["id"])))

    def test_dynamic_bar_is_a_bar_not_a_ban(self):
        bar, parts = dynamic_edge_bar(0.06, 600, 900, 0.00005, 0.02, 500)
        self.assertTrue(0.02 < bar < 0.04, bar)
        self.assertIn("fees", parts)
        bad, _ = dynamic_edge_bar(0.15, 30, 900, 0.001, 0.25, 1)
        self.assertLessEqual(bad, 0.06)
        self.assertEqual(timeframe_info("25 hours"), ("25h", 90000.0))
        self.assertEqual(timeframe_info("1 minute"), ("1m", 60.0))
        self.assertEqual(timeframe_info("daily"), ("1d", 86400.0))

    def test_every_poll_no_fixed_minute_no_once_rule(self):
        window = self.window(close=self.now + 800)  # before every old rule
        for at in (self.now, self.now + 60):
            out = self.p.process_kalshi(
                self.snap(at), window, self.book(at), at,
                model={"prob": 0.65, "vol": 0.00005})
            self.assertIsNotNone(out["candidate"])
        rows = self.p.picks()
        self.assertEqual(len(rows), 2)              # judged both polls
        self.assertEqual({r["rule"] for r in rows}, {MAIN_RULE})
        self.assertIn("Careful Learner",
                      {r["name"] for r in self.p.rules()})

    def test_approved_fill_now_duplicate_and_restart(self):
        model = {"prob": 0.85, "vol": 0.00005}
        first = self.p.process_kalshi(self.snap(yes_ask=0.57),
                                      self.window(), self.book(),
                                      self.now, model=model)
        pid = first["picks"][0]["id"]
        # Joshua, 2026-12-16: approved buys now on the real book,
        # queue haircut and every gate rechecked.
        self.assertEqual(first["executed"], [pid])
        row = self.pick(pid)
        self.assertEqual(row["state"], "open")
        self.assertGreater(row["filled"], 0)
        again = self.p.process_kalshi(self.snap(yes_ask=0.57),
                                      self.window(), self.book(),
                                      self.now, model=model)
        self.assertIsNone(again["candidate"])   # open, not duplicated
        self.assertEqual(self.pick(pid)["state"], "open")
        again = Farm(self.dir).trading.picks
        self.assertEqual(again.picks()[0]["state"], "open")
        self.assertIsNotNone(again.picks()[0]["plan"])
        self.assertIn("Exit Manager",
                      [r["role"] for r in again.role_records(pid)])
    def test_extra_coin_and_longer_market(self):
        snap = {"ts": self.now, "yes_ask": 0.50, "no_ask": 0.52,
                "standin": 3000}
        book = self.book(ticker="E1", yes=[[0.48, 500]], no=[[0.50, 500]])
        out = self.p.process_kalshi(
            snap, self.window("E1", self.now + 1800, 3600), book,
            self.now, asset="ETH", series="KXETH", model={"prob": 0.70})
        c = out["candidate"]
        self.assertEqual((c["asset"], c["timeframe"], c["group_key"],
                          c["evidence_n"], c["speed"]),
                         ("ETH", "1h", "kalshi-eth-yes", 0, "fast"))
        # Evidence 0 on the lane's own record -- but this
        # price sits in the packets' proven-negative Kalshi
        # band (0.50-0.60 measured prices overstating the win
        # rate), and since v2.4.5 the packet correction
        # reaches the picker even with an empty own record:
        # the 70% model chance arrives corrected to 66.3%,
        # its after-fee edge is gone, and no pick opens.
        # (Before the fix the correction was discarded on an
        # empty own record and this opened at reduced size;
        # see tests/test_family_stand_down.py.)
        self.assertAlmostEqual(c["calibrated_prob"], 0.662858,
                               places=5)
        self.assertEqual(len(out["picks"]), 0)
        self.assertIsNone(c["shadow_only"])
        self.assertIn("Unproven", c["evidence_note"])
        day = self.p.kalshi_candidate(
            self.snap(yes_ask=0.50, no_ask=0.52),
            self.window("D1", self.now + 43200, 86400),
            self.book(ticker="D1", yes=[[0.48, 500]], no=[[0.50, 500]]),
            self.now, model={"prob": 0.70})
        self.assertEqual((day["timeframe"], day["speed"],
                          day["evidence_n"]), ("1d", "longer", 0))


class Monitor(Case):
    def test_hold(self):
        pid = self.open_pick()
        out = self.monitor(pid, [[0.45, 500]], [[0.52, 500]], 0.48)
        self.assertEqual(out, [(pid, "HOLD")])
        self.assertEqual(self.pick(pid)["monitor_state"], "HOLD")

    def test_pause_on_old_prices(self):
        pid = self.open_pick()
        out = self.monitor(pid, [[0.45, 500]], [[0.52, 500]], 0.48,
                           snap=self.snap(self.now - 300, yes_ask=0.48))
        self.assertEqual(out, [(pid, "PAUSE")])
        self.assertEqual(self.pick(pid)["state"], "open")
        self.assertIn("Data Check",
                      [r["role"] for r in self.p.role_records(pid)])

    def test_exit_on_its_own_loss_and_profit(self):
        # Planned exits execute on the trade's own plan; there
        # is no permission left to select (v2.4.2 merge).
        pid = self.open_pick()
        self.monitor(pid, [[0.20, 500]], [[0.75, 500]], 0.25)
        row = self.pick(pid)
        self.assertEqual((row["state"], row["remaining"]), ("settled", 0))
        self.assertAlmostEqual(row["pnl"], -22.82, places=4)
        self.assertIsNotNone(row["outcome_ts"])

        pid = self.open_pick("M2")
        self.p.monitor_one(self.snap(self.now + 60, yes_ask=0.68),
                           self.window("M2"),
                           self.book(self.now + 60, "M2",
                                     yes=[[0.65, 500]], no=[[0.32, 500]]),
                           self.now + 60, model={"prob": 0.75})
        row = self.pick(pid)
        self.assertEqual(row["state"], "settled")
        self.assertAlmostEqual(row["pnl"], 21.7075, places=4)
        self.assertAlmostEqual(row["vault"], 21.7075 * 0.25, places=4)

    def test_part_exit_then_grade_only_what_is_left(self):
        pid = self.open_pick()
        self.monitor(pid, [[0.65, 30]], [[0.32, 500]], 0.68)
        row = self.pick(pid)
        self.assertEqual((row["state"], row["remaining"]), ("open", 70))
        self.assertAlmostEqual(row["pnl"], 6.5122, places=4)
        self.farm.ex("UPDATE kalshi_windows SET result='yes' "
                     "WHERE ticker='M1'")
        self.assertEqual(self.p.grade(self.now + 700), 1)
        row = self.pick(pid)
        self.assertEqual((row["state"], row["remaining"]), ("settled", 0))
        self.assertAlmostEqual(row["pnl"], 47.3222, places=4)
        self.assertIn("70 of 100", row["reason"])
        roles = [r["role"] for r in self.p.role_records(pid)]
        self.assertEqual(roles[-2:], ["Grader", "Memory/Dreaming"])

    def test_no_buyer_cannot_get_out_yet(self):
        pid = self.open_pick()
        out = self.monitor(pid, [], [[0.75, 500]], 0.25, prob=0.20)
        self.assertEqual(out, [(pid, "EXIT")])
        row = self.pick(pid)
        self.assertEqual((row["state"], row["remaining"],
                          row["monitor_state"]), ("open", 100, "EXIT"))
        self.assertIn("Nobody was buying", row["reason"])

    def test_skipped_pick_graded_with_no_money(self):
        self.farm.trading.upsert_window(self.window("S1"))
        self.p.evaluate([cand(symbol="S1", edge=0.01)], self.now)
        self.farm.ex("UPDATE kalshi_windows SET result='yes' "
                     "WHERE ticker='S1'")
        self.assertEqual(self.p.grade_skipped(self.now + 700), 1)
        row = self.pick()
        self.assertAlmostEqual(row["shadow_pnl"], 0.57543, places=4)
        self.assertEqual(row["outcome_ts"], self.now + 700)


class Learning(Case):
    def finished(self, n, pnl, tf="15m", outcome=None, created=None):
        base_i = len(self.farm.q("SELECT id FROM dynamic_picks"))
        for i in range(base_i, base_i + n):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
                "state,dollars,pnl,numbers,outcome_ts) "
                "VALUES(?,'kalshi',?,?,'yes','settled',100,?,?,?)",
                (self.now - 10000 if created is None else created,
                 "H%s%d-%s" % (tf, i, pnl), MAIN_RULE, pnl,
                 json.dumps({"timeframe": tf}),
                 self.now - 5000 if outcome is None else outcome))

    def test_losing_pattern_shrinks_and_raises_the_bar(self):
        self.finished(5, -20)
        learned = self.p._learning(cand(), self.now)
        self.assertEqual((learned["learning_factor"],
                          learned["learning_extra_edge"]), (0.25, 0.05))
        rows = self.p.evaluate([cand()], self.now)
        # 2026-12-17: Kalshi is no longer exempt from the bar.
        self.assertAlmostEqual(self.pick()["numbers"]["min_edge"], 0.10)
        self.assertAlmostEqual(
            self.pick()["numbers"]["learning_extra_edge"], 0.05)
        sizing = next(r for r in self.p.role_records(rows[0]["id"])
                      if r["role"] == "Sizing/Allocator")
        self.assertEqual(sizing["numbers"]["learning_factor"], 0.25)

    def test_winning_is_not_chased(self):
        # Earned and continuous (2026-12-17): three wins barely
        # move size, ten move a little more, caps and cash still
        # bind. No cliff and no chasing a hot streak.
        self.finished(3, 20)
        small = self.p._learning(cand(), self.now)["learning_factor"]
        self.assertEqual(small, 1.0261)
        self.finished(7, 20)
        bigger = self.p._learning(cand(), self.now)["learning_factor"]
        self.assertEqual(bigger, 1.0667)
        self.assertLess(bigger, 1.10)

    def test_no_lookahead_and_timeframes_learn_apart(self):
        self.finished(5, -20, outcome=self.now + 1000)   # not known yet
        self.finished(5, -20, tf="1h")                   # another length
        learned = self.p._learning(cand(), self.now)
        self.assertEqual((learned["learning_factor"],
                          learned["learning_taken"]), (1.0, 0))
        self.finished(3, -20)
        patterns = self.p.learning_patterns()
        self.assertEqual({x["timeframe"] for x in patterns}, {"15m", "1h"})


class Coins(Case):
    def setUp(self):
        super().setUp()
        self.farm.spot.save_settings(
            {"fee_pct": "0.1", "slippage_pct": "0.1", "margin_pct": "0.2",
             "drawdown_pct": "6", "goal_pct": "3", "days": "7"})

    def row(self, **kw):
        r = {"product": "ETH-USD", "state": "UPTREND", "passed": 1,
             "ask": 100, "spread_pct": 0.05, "spacing_pct": 6.0,
             # Hourly ATR that really clears both fees, spread,
             # slippage and margin inside a 15m signal's 4 hours;
             # the old 1.2 only worked by borrowing seven days.
             "volume_usd": 50000000, "atr_pct": 1.63, "ts": self.now,
             "reasons": "passes", "timeframe": "15 minutes", "strategy_evidence": {"qualified": True, "benched": None,
                                  "strategy": "pullback",
                                  "granularity": 900,
                                  "expected_dollars_per_day": 5.0,
                                  "out_of_sample": {"trades": 12,
                                                    "avg_days_held": 0.5}},
             "timeframe_reason": "measured move clears costs"}
        r.update(kw); return r

    def test_timeframe_plan_volume_wording_and_no_duplicate(self):
        rows = self.p.coin_candidates([self.row()], self.now)
        # Exact taker+taker costs, not the old taker+maker
        # undercharge, earn this fixture $49.15.
        self.assertGreater(rows[0]["dollars"], 0)
        row = self.pick()
        self.assertEqual(row["numbers"]["timeframe"], "15m")
        plan = json.loads(row["plan"])
        # 15 minutes of signal, four hours of hold: goal and stop
        # from the measured move and full costs, typed 3%/6%/7d
        # numbers only ceilings, never the plan itself.
        horizon = plan["horizon_plan"]
        self.assertEqual(horizon["horizon_seconds"], 4 * 3600)
        self.assertEqual(plan["campaign_days"], horizon["days"])
        self.assertEqual(plan["profit_pct"],
                         round(horizon["goal_pct"], 2))
        self.assertEqual(plan["stop_loss_pct"],
                         round(horizon["drawdown_pct"], 2))
        self.assertGreater(plan["profit_pct"], 0.0)
        fees = next(r for r in self.p.role_records(row["id"])
                    if r["role"] == "Fees/Liquidity")
        self.assertIn("Not real order-book depth", fees["reason"])
        self.farm.ex("UPDATE dynamic_picks SET state='open' WHERE id=?",
                     (row["id"],))
        self.assertEqual(self.p.coin_candidates([self.row()], self.now), [])

    def test_campaign_hold_pause_and_settle_once_no_double_vault(self):
        pid = self.p.coin_candidates([self.row()], self.now)[0]["id"]
        cid = self.farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "loss_policy,start_money,cash,vault,realized,fees,hwm,started,"
            "ends,params,lots,last_price,last_ts,close_reason) VALUES("
            "'spot-paper','ETH-USD','CYCLE_GRID','ACTIVE','CUT_LOSSES',"
            "100,100,0,0,0.5,100,?,?,'{}','[]',100,?,'')",
            (self.now, self.now + 7 * 86400, self.now))
        self.farm.ex("UPDATE dynamic_picks SET state='open',external_id=?,"
                     "monitor_state='HOLD' WHERE id=?", (cid, pid))
        self.assertEqual(self.p.sync_coin_picks(self.now + 60)["held"], 1)
        self.farm.ex("UPDATE spot_campaigns SET state='SUSPENDED',"
                     "close_reason='drawdown' WHERE id=?", (cid,))
        self.assertEqual(self.p.sync_coin_picks(self.now + 120)["paused"], 1)
        self.assertEqual(self.pick(pid)["monitor_state"], "PAUSE")
        self.farm.ex("UPDATE spot_campaigns SET state='CLOSED',cash=105,"
                     "vault=5,realized=10,fees=1.2,close_reason='goal' "
                     "WHERE id=?", (cid,))
        self.assertEqual(self.p.sync_coin_picks(self.now + 180)["settled"], 1)
        row = self.pick(pid)
        self.assertEqual((row["pnl"], row["vault"], row["fee"]),
                         (10.0, 5.0, 1.2))   # campaign vault, not 25% again
        self.assertEqual(self.p.sync_coin_picks(self.now + 240)["settled"], 0)

    def test_skipped_coin_against_a_later_real_scan(self):
        self.p.coin_candidates(
            [self.row(atr_pct=0.1, spacing_pct=0.4, timeframe="1 hour")], self.now)
        self.assertEqual(self.pick()["state"], "refused")   # costs win
        self.farm.ex(
            "INSERT INTO spot_scans(ts,product,state,passed,price,bid,ask)"
            " VALUES(?,'ETH-USD','RANGE',1,103,103,103.1)",
            (self.now + 3600,))
        out = self.p.sync_coin_picks(self.now + 3600)
        # Ungraded, honestly (2026-12-17): saved scans do not carry
        # the exact pullback entry and exit path, and the old grid
        # replay manufactured evidence for a strategy that never ran.
        self.assertEqual(out["skipped"], 0)
        self.assertIsNone(self.pick()["shadow_pnl"])


if __name__ == "__main__":
    unittest.main()
