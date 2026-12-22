"""v2.4.10 records-keeper fixes: slice-budget starvation and the
duplicate sweep's gate. Both defects were measured on XP during
the 2026-12-22 database prune.

(a) Starvation: the slice-size worker fitted the archive slice
budget from the crew's measured seconds-per-row record but only
ever shrank it -- fitted down to 282 rows under load on XP, it
never grew back -- and each storage pass ran one slice per
family, so a 371,986-row backlog of finished swarm/hive work
logs outran the passes for days. These tests pin the budget in
its starved state with a slow measured record on file, then
prove one pass drains the backlog to caught-up and the budget
refits upward from the measurement.

(b) The sweep gate: keeper.clean() demanded a full-database
integrity_check plus a full foreign_key_check before removing
anything; on the 2.3 GB record that gate read over 14 GB
without finishing in twenty minutes, so the sweep never ran.
On a large record the sweep now gates on the rotating
verification, scoped to the tables it can touch -- the same
gate the daily pass (run_due) already used. These tests prove
the full check does not run on a large record, the sweep still
removes exact copies behind the rotation gate, and it stands
down with the refusal recorded when a swept table's rotation
verdict is bad.

On the v2.4.9 code every test here fails: the backlog test's
pass moves one starved slice and the budget never refits up,
and clean() calls the full _integrity() the tests forbid.
"""

import tempfile
import unittest
from pathlib import Path

from agent_farm import architecture
from agent_farm.core import Farm
from agent_farm.records import RecordsKeeper

DAY = 86400.0
NOW = 1_800_000_000.0

# The storage fixture's extra tables (same DDL as
# tests/test_records_storage.py): hive logs at fixture scale.
FIXTURE_DDL = """
CREATE TABLE IF NOT EXISTS hive_jobs(
 id INTEGER PRIMARY KEY, lead TEXT, job TEXT, state TEXT,
 started REAL, finished REAL, seconds REAL, items INTEGER,
 accepted INTEGER, copies INTEGER, cpu_cap INTEGER,
 reason TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS hive_workers(
 id INTEGER PRIMARY KEY, job_id INTEGER, lead TEXT, role TEXT,
 copy_index INTEGER, item_key TEXT, state TEXT, reason TEXT,
 seconds REAL, thread_name TEXT, written_by TEXT,
 inputs TEXT, output TEXT);
"""


def count(farm, table, where="", params=()):
    return farm.db.execute(
        "SELECT COUNT(*) FROM %s %s" % (table, where),
        params).fetchone()[0]


class SliceStarvationTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.addCleanup(self.farm.close)
        self.keeper = RecordsKeeper(self.farm)
        architecture.ensure_schema(self.farm)
        self.farm.db.executescript(FIXTURE_DDL)
        self.now = NOW
        k = self.keeper
        # The starved state, as measured on XP: the standing
        # slice budget fitted down to a few rows by a slow
        # measured record (282 rows / ~3.2 s of slice time on
        # file), and it never refits up on the old code.
        k._set_param("slice_row_budget", "50",
                     "starved state, as measured on XP", self.now)
        k._set_param("storage_measured_rows", "282",
                     "XP's measured record", self.now)
        k._set_param("storage_measured_seconds", "3.2",
                     "XP's measured record", self.now)
        # The backlog: 3,000 finished workers for one lead and
        # role, of which the crew's window keeps the newest 5.
        # (Thousands, so the pass's own measured slice time
        # clears the crew's too-small-to-time floor, the same
        # floor the shrink test in test_records_storage.py
        # relies on.)
        k._set_param("swarm_keep_workers", "5",
                     "fixture scale", self.now)
        self.farm.db.executemany(
            "INSERT INTO swarm_workers(job_id,lead,role,status,"
            "created,finished) VALUES(?,?,?,?,?,?)",
            [(0, "scout", "price-watcher", "done",
              self.now - 9 * DAY - i, self.now - 9 * DAY - i + 4)
             for i in range(3000)])
        self.farm.db.commit()

    def test_backlog_drains_in_one_pass_and_budget_refits_up(self):
        k = self.keeper
        self.assertEqual(3000, count(self.farm, "swarm_workers"))
        out = k.storage_pass(self.now)
        self.assertTrue(out["ran"], out)
        self.assertEqual([], out["errors"], out)
        # One pass drained the family to its kept window: the
        # pass kept slicing while rows remained instead of
        # stopping at one starved slice of 50.
        self.assertGreater(out["rounds"], 1, out)
        self.assertEqual(5, count(self.farm, "swarm_workers"))
        self.assertEqual(2995, out["archive"]["swarm"]
                         ["swarm_workers"])
        # The moved rows are counted, not lost: the swarm
        # rollup carries exactly the 2,995 that left.
        rolled = self.farm.db.execute(
            "SELECT COALESCE(SUM(n),0) FROM swarm_rollup WHERE "
            "table_name='swarm_workers'").fetchone()[0]
        self.assertEqual(2995, rolled)
        # And the standing budget refitted UP from the crew's
        # measured record -- the fit is no longer shrink-only.
        self.assertGreater(k._param_int("slice_row_budget"), 50)

    def test_caught_up_pass_moves_nothing_and_stays_one_round(self):
        k = self.keeper
        k.storage_pass(self.now)
        self.assertEqual(5, count(self.farm, "swarm_workers"))
        out = k.storage_pass(self.now + 601)
        self.assertTrue(out["ran"], out)
        self.assertEqual(0, out["moved"], out)
        self.assertEqual(1, out["rounds"], out)
        self.assertEqual(5, count(self.farm, "swarm_workers"))


class SweepGateTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.addCleanup(self.farm.close)
        self.keeper = RecordsKeeper(self.farm)
        self.now = NOW

    def _plant_duplicate(self):
        for _ in range(2):
            self.farm.ex(
                "INSERT INTO kalshi_snapshots(ts,ticker,source,"
                "yes_bid,yes_ask,last_price) VALUES(?,?,?,?,?,?)",
                (self.now - 100, "KX-DUP", "live", .4, .42, .41))
        self.farm.db.commit()

    def _forbid_full_check(self):
        self.keeper._page_count = lambda: 10 ** 9
        self.keeper._integrity = lambda: (
            _ for _ in ()).throw(
                AssertionError("full check ran on a large record"))

    def test_sweep_runs_under_rotation_gate_on_large_record(self):
        k = self.keeper
        self._plant_duplicate()
        done = k.verify_slice(self.now, 100000)
        self.assertTrue(done["ok"], done)
        state = self.farm.db.execute(
            "SELECT last_ok FROM records_verify_state WHERE "
            "table_name='kalshi_snapshots'").fetchone()
        self.assertEqual(1, state[0])
        self._forbid_full_check()
        gate = k._sweep_gate(self.now + 5)
        self.assertTrue(gate["ok"], gate)
        self.assertEqual("rotation", gate["gate"])
        out = k.clean(now=self.now + 10)
        self.assertTrue(out["ok"], out)
        self.assertEqual(1, out["removed"])
        self.assertEqual(1, count(self.farm, "kalshi_snapshots"))
        self.assertTrue(Path(out["backup"]).exists())

    def test_sweep_stands_down_when_a_swept_table_failed(self):
        k = self.keeper
        self._plant_duplicate()
        done = k.verify_slice(self.now, 100000)
        self.assertTrue(done["ok"], done)
        # A standing bad verdict on a table the sweep touches.
        self.farm.db.execute(
            "INSERT OR REPLACE INTO records_verify_state"
            "(table_name,rotation,last_ok,ok_ts,detail)"
            " VALUES('kalshi_snapshots',1,0,?,?)",
            (self.now, "planted"))
        self.farm.db.commit()
        self._forbid_full_check()
        # The planted verdict stands for this pass (the gate's
        # own bounded slice is stubbed, as in the run_due gate
        # test, so the verdict under test is the planted one).
        k.verify_slice = lambda now: {
            "ok": True, "tables": [], "bad": [],
            "rotation_done": False}
        out = k.clean(now=self.now + 10)
        self.assertFalse(out["ok"], out)
        self.assertEqual("integrity", out["reason"])
        self.assertEqual(0, out["removed"])
        # Nothing was removed, and the stand-down is on the
        # records audit with its reason -- not a silent skip.
        self.assertEqual(2, count(self.farm, "kalshi_snapshots"))
        audits = self.farm.q(
            "SELECT * FROM records_audit WHERE kind='clean'")
        refused = [a for a in audits
                   if '"refused": "integrity"' in (a.get("detail")
                                                   or "")]
        self.assertTrue(refused, audits)


if __name__ == "__main__":
    unittest.main()
