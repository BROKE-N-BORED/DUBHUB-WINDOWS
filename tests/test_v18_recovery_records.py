"""v1.8 recovery + Records Keeper hierarchy. Paper only, no network.

The fifteen live coin picks of 2026-12-15 died inside a batch that
committed every role on its own and left survivors 'judging' until
the whole batch was sized. These tests hold the fix: a batch lands
whole in one commit or not at all (exception, deadline and a real
killed process), interrupted work is recovered at the next cycle
with no half-judged money, every trade however small has its own
Records Keeper with a complete ordered record, the main keeper
indexes it without touching the evidence, and the watcher's keeper
runs bounded beside the minute, never in it.
"""
import fcntl
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm import watcher
from agent_farm.core import Farm
from agent_farm.picks import CORE_PICK_CREW, ROLES
from agent_farm.records import MAIN_RECORDS_KEEPER, RecordsKeeper

LIMITS = {"allowance": 1000, "per_trade": 200, "exposure": 400,
          "trade_loss_pct": 35, "profit_pct": 40,
          "correlation": 150, "vault_pct": 25}


def cand(**kw):
    c = {"lane": "kalshi", "symbol": "W1", "rule": "Rule", "side": "yes",
         "group_key": "g1", "price": 0.40, "model_prob": 0.65,
         "calibrated_prob": 0.62, "edge": 0.23, "min_edge": 0.05,
         "calibrated_edge": 0.20, "uncertainty": 0.02, "evidence_n": 200,
         "calibration_error": 0.01, "liquidity": 10000, "spread": 0.01,
         "age_seconds": 5, "feeds": 3, "market_state": "15m window",
         "asset": "BTC", "timeframe": "15m", "timeframe_seconds": 900,
         "seconds_left": 600, "volatility": 0.001}
    c.update(kw)
    return c


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        qualify_test_strategies(self.farm)  # test proof fixture
        self.p = self.farm.trading.picks
        self.p.save_settings({k: str(v) for k, v in LIMITS.items()})
        self.p.set_enabled(True)
        self.k = RecordsKeeper(self.farm)
        self.now = time.time()

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def count(self, table):
        return self.farm.one("SELECT COUNT(*) c FROM %s" % table)["c"]

    def nothing_judged(self):
        self.assertEqual((self.count("dynamic_picks"),
                          self.count("dynamic_roles"),
                          self.count("trade_keepers"),
                          self.count("trade_records")), (0, 0, 0, 0))
        self.assertEqual(self.p.summary(self.now)["cash"], 1000.0)
        self.assertEqual(self.p.summary(self.now)["working"], 0.0)


class AtomicBatch(Case):
    def test_one_batch_is_one_commit(self):
        statements = []
        self.farm.db.set_trace_callback(statements.append)
        try:
            rows = self.p.evaluate(
                [cand(symbol="W%d" % i, group_key="g%d" % i)
                 for i in range(6)], self.now)
        finally:
            self.farm.db.set_trace_callback(None)
        self.assertEqual(len(rows), 6)
        self.assertGreater(self.count("dynamic_roles"), 60)
        # Not a commit a role: that was the live batch's minute.
        self.assertEqual(
            [q for q in statements if q.strip().upper() == "COMMIT"],
            ["COMMIT"])

    def test_exception_mid_batch_leaves_no_pick_and_no_money(self):
        real = self.p._learning
        seen = []

        def boom(c, now):
            seen.append(c["symbol"])
            if len(seen) == 3:      # two survivors already judged
                raise RuntimeError("disk hiccup")
            return real(c, now)
        self.p._learning = boom
        with self.assertRaises(RuntimeError):
            self.p.evaluate([cand(symbol="W%d" % i, group_key="g%d" % i)
                             for i in range(5)], self.now)
        self.nothing_judged()
        # The next check is not wedged by the rollback.
        self.p._learning = real
        self.assertTrue(self.p.evaluate([cand()], self.now))

    def test_deadline_puts_the_whole_batch_back(self):
        with self.assertRaises(TimeoutError) as caught:
            self.p.evaluate([cand()], self.now,
                            deadline=time.monotonic() - 1)
        self.assertIn("no half-judged trade", str(caught.exception))
        self.nothing_judged()
        # A minute whose earlier lanes already spent it: judging
        # starting at second 55 refuses cleanly instead of being
        # killed inside the batch.
        with self.assertRaises(TimeoutError):
            self.p.evaluate([cand()], time.time() - 55)
        self.nothing_judged()

    def test_a_killed_process_leaves_no_half_judged_pick(self):
        self.farm.close()
        script = Path(self.tmp.name) / "die_mid_batch.py"
        script.write_text(
            "import os, sys, time\n"
            "sys.path.insert(0, %r)\n"
            "from agent_farm.core import Farm\n"
            "farm = Farm(%r)\n"
            "p = farm.trading.picks\n"
            "real = p._role\n"
            "def role(pid, name, *a, **kw):\n"
            "    real(pid, name, *a, **kw)\n"
            "    if name == 'Strategy':\n"
            "        os._exit(9)   # the minute kill, mid-batch\n"
            "p._role = role\n"
            "c = %r\n"
            "p.evaluate([dict(c, symbol='W%%d' %% i, group_key='g%%d' %% i)"
            " for i in range(6)], time.time())\n"
            % (str(Path(__file__).parent.parent), str(self.dir), cand()))
        out = subprocess.run([sys.executable, str(script)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 9, out.stderr)
        self.farm = Farm(self.dir)
        qualify_test_strategies(self.farm)  # test proof fixture
        self.p = self.farm.trading.picks
        self.k = RecordsKeeper(self.farm)
        self.nothing_judged()


class Recovery(Case):
    def add(self, **row):
        row.setdefault("created", self.now - 91)
        row.setdefault("lane", "coins")
        row.setdefault("symbol", "BTC-USD")
        cols = list(row)
        return self.farm.ex(
            "INSERT INTO dynamic_picks(%s) VALUES(%s)"
            % (",".join(cols), ",".join("?" * len(cols))),
            [row[c] for c in cols])

    def test_next_cycle_not_ten_minutes_and_young_work_left_alone(self):
        old = self.add(state="judging", price=44901.25)
        young = self.add(state="judging", symbol="ETH-USD",
                         created=self.now - 60)
        self.assertEqual(self.p.recover_stale_judging(self.now), 1)
        row = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (old,))
        self.assertEqual((row["state"], row["dollars"] or 0),
                         ("refused", 0))
        self.assertIn("no money moved", row["reason"])
        self.assertEqual(self.farm.one(
            "SELECT state FROM dynamic_picks WHERE id=?",
            (young,))["state"], "judging")
        # Recovered work gets its keeper and a plain record too.
        record = self.k.trade_record(old, self.now)
        self.assertIn("Interrupted", record["entries"][-1]["summary"]
                      + json.dumps(record["entries"]))
        self.assertEqual(self.p.recover_stale_judging(self.now), 0)

    def test_pending_coin_without_campaign_closed_kalshi_untouched(self):
        coin = self.add(state="pending", dollars=80.0, price=100.0)
        kalshi = self.add(state="pending", lane="kalshi", symbol="W1",
                          dollars=25.0, price=0.4)
        self.assertEqual(self.p.recover_stale_judging(self.now), 1)
        row = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (coin,))
        self.assertEqual(row["state"], "refused")
        self.assertIn("campaign never started", row["reason"])
        self.assertEqual(self.p.summary(self.now)["working"], 25.0)
        self.assertEqual(self.farm.one(
            "SELECT state FROM dynamic_picks WHERE id=?",
            (kalshi,))["state"], "pending")   # waiting for a real book

    def test_a_campaign_that_really_started_is_linked_not_dumped(self):
        created = self.now - 120
        coin = self.add(state="pending", dollars=80.0, price=100.0,
                        created=created)
        campaign = self.farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "start_money,cash,vault,realized,fees,started,params,lots) "
            "VALUES('spot-paper','BTC-USD','CYCLE_GRID','ACTIVE',80,80,"
            "0,0,0.1,?,'{}','[]')", (created,))
        self.assertEqual(self.p.recover_stale_judging(self.now), 1)
        row = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (coin,))
        self.assertEqual((row["state"], row["external_id"]),
                         ("open", campaign))
        self.assertIn("no new money went in", row["reason"])


class Hierarchy(Case):
    def test_small_trade_own_keeper_complete_ordered_main_indexes(self):
        # v2.4.8: Kalshi picks are sized by the sizing worker
        # from the family's own measured record (sizing.py); a
        # family with no record stands down at $0.  Seed the
        # per-$ proof record the worker reads for the "Rule"
        # family (a proof record, not settled picks, so the
        # keeper index counts below still see exactly one
        # pick) and the Kalshi platform's own cash, throwaway
        # database only.
        from agent_farm.control import record_proof
        record_proof(self.farm, "Rule", 200, 0.05, 0.02, 5.0,
                     data_snapshot_id="test-snapshot",
                     fee_schedule_version="test-fee-v1",
                     notes="per-$ sizing fixture: returns per "
                     "$1 staked after fees", now=self.now)
        from agent_farm.money import PLATFORMS
        self.farm.ex("CREATE TABLE IF NOT EXISTS "
                     "platform_accounts(platform TEXT PRIMARY "
                     "KEY, start REAL NOT NULL, ts REAL NOT NULL)")
        for plat in PLATFORMS:
            self.farm.ex(
                "INSERT INTO platform_accounts(platform,start,"
                "ts) VALUES(?,?,?) ON CONFLICT(platform) DO "
                "UPDATE SET start=excluded.start",
                (plat, 1000.0 if plat == "kalshi" else 0.0,
                 self.now))
        rows = self.p.evaluate([cand(liquidity=120)], self.now)
        pid = rows[0]["id"]
        self.assertGreater(rows[0]["dollars"], 0)
        # Real depth binds, no invented half-depth share (2026-12-17):
        # never more than the $120 actually for sale.
        self.assertLessEqual(rows[0]["dollars"], 120)
        self.assertIn("Records Keeper", CORE_PICK_CREW)
        record = self.k.trade_record(pid, self.now)
        keeper, entries = record["keeper"], record["entries"]
        self.assertEqual(keeper["keeper"], "Records Keeper (pick %d)" % pid)
        self.assertEqual(keeper["reports_to"], MAIN_RECORDS_KEEPER)
        self.assertEqual([e["seq"] for e in entries],
                         list(range(1, len(entries) + 1)))
        self.assertEqual(entries[0]["kind"], "data")
        self.assertEqual(entries[0]["payload"]["symbol"], "W1")
        roles = [e["payload"]["role"] for e in entries
                 if e["kind"] == "role"]
        self.assertEqual(roles, list(ROLES))      # every gate
        self.assertIn("plan", [e["kind"] for e in entries])
        self.assertEqual(entries[-1]["kind"], "pick")
        prev = ""
        for e in entries:                              # one hash chain
            self.assertEqual(e["prev_hash"], prev)
            prev = e["hash"]
        self.assertTrue(all("No numbers" in g for g in record["gaps"]), record["gaps"])
        index = self.k.trade_index()
        self.assertEqual((index["indexed"], index["unindexed"]), (1, 0))
        self.assertEqual(index["items"][0]["head_hash"], prev)
        self.assertEqual(index["items"][0]["keeper"], keeper["keeper"])
        # Idempotent: reading again adds nothing, evidence unmoved.
        again = self.k.trade_record(pid, self.now + 60)
        self.assertEqual([e["hash"] for e in again["entries"]],
                         [e["hash"] for e in entries])

    def test_outcome_lesson_and_alerts_join_the_same_record(self):
        pid = self.p.evaluate([cand()], self.now)[0]["id"]
        out = self.k.record_alert(
            pid, "Ask me first: its plan says exit.", ts=self.now + 60,
            payload={"id": 7, "level": "ask"})
        self.assertTrue(out["alert_added"])
        same = self.k.record_alert(
            pid, "Ask me first: its plan says exit.", ts=self.now + 60,
            payload={"id": 7, "level": "ask"})
        self.assertFalse(same["alert_added"])          # exact copy
        self.farm.ex("UPDATE dynamic_picks SET state='open',fill_ts=?,"
                     "filled=50,avg_price=0.4,fee=0.35 WHERE id=?",
                     (self.now + 60, pid))
        row = self.farm.one("SELECT * FROM dynamic_picks WHERE id=?",
                            (pid,))
        row["pnl"] = 12.5
        self.p._finish(row, self.now + 600, "Window went yes.")
        record = self.k.trade_record(pid, self.now + 600)
        kinds = [e["kind"] for e in record["entries"]]
        self.assertEqual(kinds.count("alert"), 1)
        roles = [e["payload"]["role"] for e in record["entries"]
                 if e["kind"] == "role"]
        self.assertIn("Grader", roles)
        self.assertIn("Memory/Dreaming", roles)        # the lesson
        last = [e for e in record["entries"] if e["kind"] == "pick"][-1]
        self.assertEqual((last["payload"]["state"],
                          last["payload"]["pnl"],
                          last["payload"]["fee"]),
                         ("settled", 12.5, 0.35))
        self.assertTrue(all("No numbers" in g for g in record["gaps"]), record["gaps"])
        report = self.k.daily_trade_report(self.now)
        self.assertEqual((report["judged"], report["pnl"]), (1, 12.5))

    def test_exact_copy_inside_a_trade_ignored_distinct_check_kept(self):
        pid = self.p.evaluate([cand()], self.now)[0]["id"]
        before = self.k.trade_record(pid, self.now)["entries"]
        role = self.farm.one("SELECT * FROM dynamic_roles WHERE pick_id=? "
                             "AND role='Risk'", (pid,))
        cols = [c for c in role if c != "id"]
        self.farm.ex("INSERT INTO dynamic_roles(%s) VALUES(%s)"
                     % (",".join(cols), ",".join("?" * len(cols))),
                     [role[c] for c in cols])          # an exact copy
        self.p._role(pid, "Exit Manager", "hold",
                     "Holding: checked again a minute later.", {},
                     self.now + 60)                    # distinct evidence
        entries = self.k.trade_record(pid, self.now + 60)["entries"]
        self.assertEqual(len(entries), len(before) + 1)
        self.assertIn("checked again", entries[-1]["summary"])

    def test_gaps_flagged_by_its_keeper_and_seen_by_the_main_one(self):
        pid = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,state,price,"
            "dollars,filled,pnl,numbers) VALUES(?,'kalshi','W9',"
            "'settled',0.4,20,50,3,'{}')", (self.now,))
        record = self.k.trade_record(pid, self.now)
        self.assertTrue(any("Grader" in g for g in record["gaps"]))
        self.assertTrue(any("lesson" in g for g in record["gaps"]))
        self.assertTrue(any("fill time" in g for g in record["gaps"]))
        self.assertIn(pid, self.k.trade_index()["gaps"])
        self.assertIn(pid, self.k.daily_trade_report(self.now)["gaps"])


class WatcherKeeper(Case):
    def picks(self, n):
        for i in range(n):
            self.farm.ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,state,"
                "numbers) VALUES(?,'kalshi',?,'refused','{}')",
                (self.now - i, "W%d" % i))

    def test_bounded_rows_time_and_lock(self):
        self.picks(6)
        out = self.k.background_pass(self.now, seconds=30, picks=2,
                                     daily=False)
        self.assertEqual(out["trades"]["synced"], 6)  # batches of 2, converged
        self.assertEqual(out["trades"]["left"], 0)
        self.assertEqual(self.count("trade_record_index"), 6)
        out = self.k.background_pass(self.now, seconds=0, picks=100)
        self.assertEqual(out["trades"]["synced"], 0)
        self.assertIsNone(out["daily"])    # put off, still due
        self.assertTrue(self.k.due(self.now))
        handle = open(self.dir / "records-keeper.lock", "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertTrue(self.k.background_pass(self.now)["skipped"])
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()

    def test_daily_dedupe_still_backs_up_first(self):
        row = (self.now, 100.0)
        for _ in range(2):
            self.farm.ex("INSERT INTO kalshi_snapshots(ticker,ts,standin,"
                         "source) VALUES('W1',?,?,'live')", row)
        out = self.k.background_pass(self.now, seconds=60, picks=10)
        self.assertTrue(out["ran"], out)
        self.assertEqual(out["daily"]["removed"], 1)
        self.assertEqual(self.count("kalshi_snapshots"), 1)
        self.assertTrue(list((self.dir / "records-backups").glob("*.db")))

    def test_keeper_beside_the_poll_never_in_it(self):
        self.farm.set_setting("trading_recording", "1")
        ran, threads = threading.Event(), {}

        def runner():
            threads["records"] = threading.current_thread().name
            ran.set()

        def poll(now=None):
            threads["poll"] = threading.current_thread().name
            # The keeper pass happens while this poll is running, on
            # its own thread: the minute never waits inside it.
            self.assertTrue(ran.wait(5))
            return SimpleNamespace(skipped="", errors=[],
                                   snapshot={"ts": now})
        self.farm.trading.recording_poll = poll
        out = watcher.run_watcher(farm=self.farm, max_cycles=1,
                                  clock=lambda: self.now,
                                  _records_runner=runner,
                                  _records_initial=0)
        self.assertEqual(out["cycles"], 1)
        self.assertEqual(threads["records"], "agent-farm-records")
        self.assertNotEqual(threads["records"], threads["poll"])
        # And a bare cycle runs no keeper at all.
        ran.clear()
        self.farm.trading.recording_poll = lambda now=None: \
            SimpleNamespace(skipped="", errors=[], snapshot={"ts": now})
        watcher.watcher_cycle(self.farm, self.now + 60)
        self.assertFalse(ran.is_set())


if __name__ == "__main__":
    unittest.main()
