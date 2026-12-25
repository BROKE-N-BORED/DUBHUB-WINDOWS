"""v2.4.18, Move 2 (gap audit #5 / Part 2 P4): the two
money-state hazards.

(i) Farm.ex committed after EVERY statement, including inside
a caller's open unit of work (picks._evaluate_chunk runs its
whole judging slice under BEGIN IMMEDIATE precisely so the
slice is atomic; the first inner ex() used to commit it
early, and a later rollback silently rolled back nothing).
The fix: ex() commits only a transaction it owns, and
Farm.transaction() is the explicit scope a caller opens when
a batch must land -- or fail -- as one unit.

(ii) architecture.execute_picker_takes handed a take to its
lane -- creating the trade -- and only THEN wrote the
picker_executions row that marks the take executed.  The
dedupe against double execution is that row, so the window
between trade and record could double-execute a take (a
concurrent pass) or re-execute it after a crash.  The fix:
the execution record is claimed (outcome "executing") BEFORE
the lane is handed the take -- decision_id is the table's
primary key, so the claim itself is the guard -- and the
lane's outcome replaces the claim when the lane answers.  A
claim that never finished (crash) is closed as interrupted,
never re-executed: the pick records, not the claim, are the
truth about what traded.
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_farm import architecture as arch  # noqa: E402
from agent_farm.core import Farm  # noqa: E402

NOW = 1_800_000_000.0


def bare_farm(tmp):
    farm = Farm(Path(tmp.name) / "data")
    _ = farm.trading.picks  # creates the dynamic_picks schema
    return farm


def seen_elsewhere(farm, key):
    """What a SECOND connection can see: committed rows only."""
    con = sqlite3.connect(str(farm.data_dir / "agent-farm.db"))
    try:
        rows = con.execute(
            "SELECT value FROM settings WHERE key=?",
            (key,)).fetchall()
        return [r[0] for r in rows]
    finally:
        con.close()


class ExOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = bare_farm(self.tmp)

    def test_ex_commits_when_it_owns_the_transaction(self):
        self.farm.ex(
            "INSERT INTO settings(key,value) VALUES(?,?)",
            ("own_tx_probe", "1"))
        self.assertEqual(seen_elsewhere(self.farm,
                                        "own_tx_probe"), ["1"])

    def test_ex_does_not_commit_a_callers_transaction(self):
        farm = self.farm
        with farm.lock:
            farm.db.execute("BEGIN IMMEDIATE")
            try:
                farm.ex(
                    "INSERT INTO settings(key,value) "
                    "VALUES(?,?)", ("caller_tx_probe", "1"))
                # The caller has not committed: nobody outside
                # this connection may see the row yet.
                self.assertEqual(
                    seen_elsewhere(farm, "caller_tx_probe"), [])
            finally:
                farm.db.rollback()
        # And the caller's rollback really rolls it back --
        # the row is gone everywhere, not silently committed
        # by the inner ex().
        self.assertIsNone(farm.one(
            "SELECT value FROM settings WHERE key=?",
            ("caller_tx_probe",)))
        self.assertEqual(seen_elsewhere(farm,
                                        "caller_tx_probe"), [])


class TransactionScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = bare_farm(self.tmp)

    def _put(self, key, value):
        self.farm.ex(
            "INSERT INTO settings(key,value) VALUES(?,?)",
            (key, value))

    def test_clean_batch_commits_as_one_unit(self):
        with self.farm.transaction():
            self._put("batch_a", "1")
            self._put("batch_b", "2")
            self.assertEqual(seen_elsewhere(self.farm,
                                            "batch_a"), [])
        self.assertEqual(seen_elsewhere(self.farm, "batch_a"),
                         ["1"])
        self.assertEqual(seen_elsewhere(self.farm, "batch_b"),
                         ["2"])

    def test_mid_batch_failure_leaves_no_partial_commit(self):
        with self.assertRaises(RuntimeError):
            with self.farm.transaction():
                self._put("partial_a", "1")
                self._put("partial_b", "2")
                raise RuntimeError("the batch dies halfway")
        self.assertEqual(seen_elsewhere(self.farm, "partial_a"),
                         [])
        self.assertEqual(seen_elsewhere(self.farm, "partial_b"),
                         [])
        self.assertIsNone(self.farm.one(
            "SELECT value FROM settings WHERE key='partial_a'"))

    def test_nested_scope_joins_the_outer_unit(self):
        with self.farm.transaction():
            self._put("outer_a", "1")
            with self.farm.transaction():
                self._put("inner_b", "2")
            # The inner scope did not commit on its own.
            self.assertEqual(seen_elsewhere(self.farm,
                                            "inner_b"), [])
        self.assertEqual(seen_elsewhere(self.farm, "outer_a"),
                         ["1"])
        self.assertEqual(seen_elsewhere(self.farm, "inner_b"),
                         ["2"])

    def test_immediate_scope_is_a_real_transaction(self):
        with self.assertRaises(RuntimeError):
            with self.farm.transaction(immediate=True):
                self._put("imm_a", "1")
                raise RuntimeError("die")
        self.assertEqual(seen_elsewhere(self.farm, "imm_a"), [])


# ------------------------------------------------------------------
# (ii) The execution record precedes the trade.
# ------------------------------------------------------------------

def seed_take(farm, platform, market_key, ts):
    arch.ensure_schema(farm)
    return farm.ex(
        "INSERT INTO picker_decisions(platform, market_key, ts,"
        " analysis_id, compilation_id, decision, reason, payload)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (platform, market_key, ts, None, None, "take",
         "test take", json.dumps({"prob": 0.9, "market": 0.6})))


class ClaimFirstTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = bare_farm(self.tmp)
        self.now = time.time()
        self.calls = []
        self.seen_in_lane = []
        self.original = arch._execute_kalshi_take
        self.addCleanup(self._restore)

    def _restore(self):
        arch._execute_kalshi_take = self.original

    def _install_lane(self, behaviour):
        def fake_lane(farm, take, now):
            self.calls.append(take["id"])
            row = farm.one(
                "SELECT * FROM picker_executions WHERE "
                "decision_id=?", (take["id"],))
            self.seen_in_lane.append(
                None if row is None else row["outcome"])
            return behaviour(farm, take, now)
        arch._execute_kalshi_take = fake_lane

    def test_execution_record_exists_before_the_lane_trades(self):
        def trade(farm, take, now):
            pid = farm.ex(
                "INSERT INTO dynamic_picks(created, lane, rule,"
                " state, symbol, dollars) VALUES(?,?,?,?,?,?)",
                (now, "kalshi", "fixture-rule", "open",
                 take["market_key"], 10.0))
            return ("executed", "the fake lane took it", pid)
        self._install_lane(trade)
        did = seed_take(self.farm, "kalshi", "CLAIM1", self.now)
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(out["executed"], 1, out)
        # While the lane was creating the trade, the execution
        # record already existed, claiming the take.
        self.assertEqual(self.seen_in_lane, ["executing"])
        rows = self.farm.q(
            "SELECT * FROM picker_executions WHERE "
            "decision_id=?", (did,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "executed")
        picks = self.farm.q(
            "SELECT * FROM dynamic_picks WHERE lane='kalshi'")
        self.assertEqual(len(picks), 1)
        self.assertEqual(rows[0]["pick_id"], picks[0]["id"])
        # A second pass never hands the take to a lane again.
        out2 = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(self.calls, [did])
        self.assertEqual(
            (out2["executed"], out2["refused"], out2["closed"]),
            (0, 0, 0))

    def test_lane_failure_closes_the_claim_not_retries(self):
        def die(farm, take, now):
            raise RuntimeError("the lane blew up")
        self._install_lane(die)
        did = seed_take(self.farm, "kalshi", "CLAIM2", self.now)
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(out["closed"], 1, out)
        rows = self.farm.q(
            "SELECT * FROM picker_executions WHERE "
            "decision_id=?", (did,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "closed")
        self.assertIn("blew up", rows[0]["reason"])
        out2 = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(self.calls, [did])
        self.assertEqual(out2["closed"], 0)

    def test_interrupted_claim_is_closed_never_reexecuted(self):
        # A claim left at "executing" by a crash, on a take now
        # past its freshness: the lane may or may not have
        # traded before the crash, so the take is closed as
        # interrupted -- handing it to a lane again is exactly
        # the duplicate this fix exists to prevent.
        def trade(farm, take, now):
            raise AssertionError(
                "an interrupted claim must never reach a lane")
        self._install_lane(trade)
        old = self.now - arch.FRESH_SECONDS - 60
        did = seed_take(self.farm, "kalshi", "CLAIM3", old)
        self.farm.ex(
            "INSERT INTO picker_executions(decision_id, ts, "
            "outcome, reason, pick_id, platform, market_key) "
            "VALUES(?,?,?,?,?,?,?)",
            (did, old, "executing",
             "Execution claimed: the lane is being handed this "
             "take now.", None, "kalshi", "CLAIM3"))
        out = arch.execute_picker_takes(self.farm, self.now)
        self.assertEqual(self.calls, [])
        self.assertEqual(out["closed"], 1, out)
        row = self.farm.one(
            "SELECT * FROM picker_executions WHERE "
            "decision_id=?", (did,))
        self.assertEqual(row["outcome"], "closed")
        self.assertIn("claim", row["reason"].lower())


if __name__ == "__main__":
    unittest.main()
