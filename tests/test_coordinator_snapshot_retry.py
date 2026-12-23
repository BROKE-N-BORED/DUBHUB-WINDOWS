"""v2.4.11: the coordinator step of every watcher cycle died from
2026-12-23 00:01 EST on XP. The watcher holds TWO Farms on one
WAL database: the main cycle's Farm and the records keeper
thread's own Farm (watcher._records_loop builds it via
_make_farm), each with its own connection and its own lock, so
keeper commits are not serialized with the coordinator's reads.
The coordinator's compile reads across the record; when a keeper
commit lands inside that window, this connection's snapshot is
stale and the compile's first write fails SQLITE_BUSY_SNAPSHOT
("database is locked") instantly -- busy_timeout never applies,
and Farm.ex cannot retry a write inside a transaction it does
not own, so the cycle recorded coordinator_error and the compile
never landed. The keeper's daily pass came due at midnight and
its commit cadence rose until a commit landed inside EVERY
compile window.

The fix lives in architecture.coordinator_cycle: the pass is
rolled back and run ONCE more from the fresh snapshot, with the
retry, the recovery and any second failure written to the
process-event record, and a recovered pass carrying
'snapshot_recovery' in its result.

These tests reproduce the mechanism with two real Farms on one
database. The sabotage stands in for the compile's own in-flight
reads (a cursor held mid-read on the main connection -- the
state the compile's read stretch leaves it in) and commits
through the keeper's Farm mid-compile, deterministically. The
held cursor is closed as the sabotaged compile unwinds, exactly
as the real compile's own read statements finalize when its
failure propagates: a read statement left active would pin the
stale snapshot past any rollback (rollback alone does not
release a snapshot an active statement is holding -- verified
against sqlite3 directly), which is a state the production
failure never leaves behind. Synthetic DB, no network.
"""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_farm.core import Farm
from agent_farm import architecture as arch


class CoordinatorSnapshotRetryTests(unittest.TestCase):
    def setUp(self):
        # Instance attribute on purpose: a plain function stored
        # on the class would bind to the test instance instead.
        self._orig_compile = arch.CoordinatorCompiler.compile
        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name) / "data"
        self.farm = Farm(data)
        # The records thread's own Farm: a second connection to
        # the same database, exactly as _make_farm builds it.
        self.keeper = Farm(data)
        self.held = []
        self.now = time.time()
        prime = arch.coordinator_cycle(self.farm, self.now)
        self.assertIn("compilation_id", prime)
        self.addCleanup(self._restore)

    def _restore(self):
        arch.CoordinatorCompiler.compile = self._orig_compile
        for cur in self.held:
            try:
                cur.close()
            except Exception:
                pass
        for f in (self.farm, self.keeper):
            try:
                f.db.rollback()
            except Exception:
                pass
            try:
                f.db.close()
            except Exception:
                pass
        self.tmp.cleanup()

    def _sabotage(self, arm):
        """Wrap CoordinatorCompiler.compile: on each armed call,
        hold a read cursor open on the main connection (the
        compile's in-flight snapshot), commit through the
        keeper's connection, then run the real compile -- whose
        coord_compilations write now faces the stale snapshot.
        arm(n) decides per call number whether to sabotage."""
        farm, keeper, held = self.farm, self.keeper, self.held
        orig = self._orig_compile
        calls = {"n": 0}

        def compile_with_keeper_commit(comp, now=None):
            calls["n"] += 1
            if not arm(calls["n"]):
                return orig(comp, now)
            cur = farm.db.cursor()
            cur.execute("SELECT name FROM sqlite_master")
            cur.fetchone()   # statement left mid-read: the
            # compile's in-flight snapshot, held open while the
            # keeper's commit lands inside the window
            held.append(cur)
            keeper.set_setting("keeper_mid_compile",
                               "commit-%d" % calls["n"])
            try:
                return orig(comp, now)
            finally:
                # The compile's own reads finalize as it unwinds;
                # the recovery downstream starts from a connection
                # whose only remaining state is the transaction
                # the rollback ends.
                try:
                    cur.close()
                except Exception:
                    pass

        arch.CoordinatorCompiler.compile = compile_with_keeper_commit
        return calls

    def _retry_events(self):
        return self.farm.q(
            "SELECT decision FROM process_events "
            "WHERE process='coordinator_cycle.snapshot_retry' "
            "ORDER BY id")

    def test_keeper_commit_mid_compile_recovers_on_fresh_snapshot(self):
        calls = self._sabotage(lambda n: n == 1)
        out = arch.coordinator_cycle(self.farm, self.now + 120)
        self.assertEqual(calls["n"], 2)      # one retry, no more
        self.assertIn("compilation_id", out)
        recovery = out.get("snapshot_recovery") or {}
        self.assertEqual(recovery.get("attempts"), 2)
        self.assertIn("locked", recovery.get("error", ""))
        # The retry's compilation is on the record at this ts.
        rows = self.farm.q(
            "SELECT id FROM coord_compilations WHERE ts=?",
            (self.now + 120,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], out["compilation_id"])
        # The recovery is recorded, not silent.
        decisions = [r["decision"] for r in self._retry_events()]
        self.assertEqual(decisions, ["retrying", "recovered"])
        # The retry compiled from the fresh snapshot: the
        # keeper's mid-compile commit is visible to this Farm now.
        self.assertEqual(
            self.farm.get_setting("keeper_mid_compile"), "commit-1")
        # The records path itself is unwedged by the recovery.
        self.keeper.set_setting("keeper_after", "1")
        self.assertEqual(self.keeper.get_setting("keeper_after"), "1")

    def test_non_lock_failure_surfaces_without_retry(self):
        calls = {"n": 0}

        def boom(comp, now=None):
            calls["n"] += 1
            raise ValueError("compile boom")

        arch.CoordinatorCompiler.compile = boom
        with self.assertRaises(ValueError):
            arch.coordinator_cycle(self.farm, self.now + 120)
        self.assertEqual(calls["n"], 1)      # never retried
        self.assertEqual(self._retry_events(), [])

    def test_second_stale_snapshot_still_surfaces(self):
        calls = self._sabotage(lambda n: True)
        with self.assertRaises(sqlite3.OperationalError):
            arch.coordinator_cycle(self.farm, self.now + 120)
        # The bound is one retry: two attempts, then the failure
        # surfaces exactly as it did before the fix.
        self.assertEqual(calls["n"], 2)
        decisions = [r["decision"] for r in self._retry_events()]
        self.assertEqual(decisions, ["retrying", "failed"])

    def test_keeper_commits_unimpeded_while_coordinator_recovers(self):
        # The records keeper committing from its own thread for
        # the whole cycle: the coordinator's rollback + retry
        # takes no lock the keeper needs, so the keeper is never
        # blocked or starved, and nothing deadlocks. The stream's
        # cadence is a commit every quarter second -- the real
        # keeper's passes commit slice by slice on a far slower
        # cadence than that; a much denser stream would just
        # measure WAL writer contention, not coexistence. The
        # retry itself may win or lose its race against the
        # stream -- either outcome is accepted here; what this
        # test proves is coexistence and that the NEXT cycle,
        # once the stream stops, compiles clean.
        stop = threading.Event()
        errors = []
        ticks = {"n": 0}

        def keeper_stream():
            try:
                while not stop.is_set():
                    ticks["n"] += 1
                    self.keeper.set_setting(
                        "keeper_tick", str(ticks["n"]))
                    stop.wait(0.25)
            except Exception as e:   # pragma: no cover - failure path
                errors.append(e)

        thread = threading.Thread(target=keeper_stream)
        thread.start()
        try:
            self._sabotage(lambda n: n == 1)
            try:
                arch.coordinator_cycle(self.farm, self.now + 120)
            except sqlite3.OperationalError:
                pass   # lost the retry race too; not a deadlock
            ticks_during = ticks["n"]
        finally:
            stop.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())  # nothing deadlocked
        self.assertEqual(errors, [])
        self.assertGreater(ticks_during, 0)  # keeper kept working
        self.assertEqual(
            self.keeper.get_setting("keeper_tick"), str(ticks["n"]))
        # And with the stream stopped, the next cycle compiles.
        out = arch.coordinator_cycle(self.farm, self.now + 240)
        self.assertIn("compilation_id", out)


if __name__ == "__main__":
    unittest.main()
