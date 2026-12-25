"""Move 3 tests (v2.4.19): retention gains an owner, the cycle
log names its slow step, and the hot path pays less.

- watcher_cycle_log and kalshi_orderbooks come under the
  records keeper's existing archive path; an unfinished cycle
  row (the stall watchdog's evidence) never moves.
- kalshi_snapshots stays OUT of the rotation: learning's
  baseline reads every live row (the hard limit).
- watcher_cycle records per-step seconds into its own log
  row, under plain field names.
- The Farm connection carries the cache/autocheckpoint
  pragmas, and a coordinator distribution lands as one unit
  of work (a failure mid-distribution leaves none of it).
"""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.proof_fixture import qualify_test_strategies
from agent_farm import architecture, watcher
from agent_farm.core import Farm
from agent_farm.records import (RecordsKeeper, archived_rows_before)

DAY = 86400.0
NOW = 1_800_000_000.0

ORDERBOOK_DDL = """
CREATE TABLE IF NOT EXISTS kalshi_orderbooks(
 id INTEGER PRIMARY KEY, ticker TEXT, receipt_ts REAL,
 depth INTEGER, yes_bids_json TEXT, no_bids_json TEXT);
"""

CYCLE_LOG_DDL = """
CREATE TABLE IF NOT EXISTS watcher_cycle_log(
 id INTEGER PRIMARY KEY, started REAL, finished REAL,
 status TEXT DEFAULT '');
"""


def count(farm, table, where="", params=()):
    return farm.db.execute(
        "SELECT COUNT(*) FROM %s %s" % (table, where),
        params).fetchone()[0]


class RetentionFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        self.keeper = RecordsKeeper(self.farm)
        self.farm.db.executescript(ORDERBOOK_DDL + CYCLE_LOG_DDL)
        self.now = NOW

    def _book(self, ticker, ts):
        return self.farm.ex(
            "INSERT INTO kalshi_orderbooks(ticker,receipt_ts,"
            "depth,yes_bids_json,no_bids_json) VALUES(?,?,?,?,?)",
            (ticker, ts, 3, "[[0.80, 10]]", "[[0.18, 5]]"))

    def _cycle(self, started, finished, status="ok"):
        return self.farm.ex(
            "INSERT INTO watcher_cycle_log(started,finished,"
            "status) VALUES(?,?,?)", (started, finished, status))


class OrderbookRetentionTests(RetentionFixture):
    def test_old_orderbooks_archive_and_counts_stay_true(self):
        for i in range(5):
            self._book("OLD-%d" % i, self.now - 20 * DAY + i)
        for i in range(2):
            self._book("NEW-%d" % i, self.now - 3600 + i)
        moved = {}
        for _ in range(6):
            moved = self.keeper._slice_snapshots(self.now) or moved
            if count(self.farm, "kalshi_orderbooks",
                     "WHERE receipt_ts<?",
                     (self.now - 14 * DAY,)) == 0:
                break
        self.assertEqual(moved.get("kalshi_orderbooks"), 5)
        self.assertEqual(count(self.farm, "kalshi_orderbooks"), 2)
        # The per-day rollup carries the count, so a reader
        # counting history before a time gets the same total.
        self.assertEqual(
            archived_rows_before(self.farm, "kalshi_orderbooks",
                                 self.now - 14 * DAY), 5)
        # And the rows themselves sit in a verified archive db.
        folder = Path(self.tmp.name) / "data" / "records-archive"
        archives = list(folder.glob("*kalshi_orderbooks*.db"))
        self.assertEqual(len(archives), 1)
        saved = sqlite3.connect(str(archives[0]))
        try:
            self.assertEqual(saved.execute(
                "SELECT COUNT(*) FROM kalshi_orderbooks"
            ).fetchone()[0], 5)
        finally:
            saved.close()

    def test_recent_orderbooks_never_move(self):
        self._book("NEW-0", self.now - 3600)
        self.keeper._slice_snapshots(self.now)
        self.assertEqual(count(self.farm, "kalshi_orderbooks"), 1)


class CycleLogRetentionTests(RetentionFixture):
    def test_old_finished_cycles_archive_unfinished_never_moves(self):
        for i in range(4):
            self._cycle(self.now - 10 * DAY + i * 60,
                        self.now - 10 * DAY + i * 60 + 45)
        stalled = self._cycle(self.now - 10 * DAY, None, "")
        self._cycle(self.now - 120, self.now - 60)
        moved = self.keeper._slice_cycle_log(self.now)
        self.assertEqual(moved.get("watcher_cycle_log"), 4)
        rows = self.farm.q("SELECT * FROM watcher_cycle_log "
                           "ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertIn(stalled, [r["id"] for r in rows])
        self.assertEqual(
            archived_rows_before(self.farm, "watcher_cycle_log",
                                 self.now - 7 * DAY), 4)

    def test_storage_pass_owns_the_cycle_log(self):
        for i in range(3):
            self._cycle(self.now - 9 * DAY + i * 60,
                        self.now - 9 * DAY + i * 60 + 40)
        out = self.keeper.storage_pass(self.now)
        self.assertTrue(out["ran"])
        self.assertEqual(
            out["archive"].get("cycle_log", {}).get(
                "watcher_cycle_log"), 3)
        self.assertEqual(count(self.farm, "watcher_cycle_log"), 0)


class SnapshotExclusionStandsTests(RetentionFixture):
    def test_kalshi_snapshots_stays_out_of_the_rotation(self):
        from agent_farm.records import SNAPSHOT_ARCHIVE_TABLES
        self.assertNotIn("kalshi_snapshots", SNAPSHOT_ARCHIVE_TABLES)
        self.assertIn("kalshi_orderbooks", SNAPSHOT_ARCHIVE_TABLES)


class CycleStepTimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)
        qualify_test_strategies(self.farm)
        self.now = NOW
        self.result = SimpleNamespace(
            skipped="", errors=[], snapshot={"ts": self.now})
        self.farm.trading.recording_poll = (
            lambda now=None: self.result)
        self.farm.trading.history_due_slice = (
            lambda **kw: {"kalshi_requests": 0, "skipped": True,
                          "detail": "not due"})

    def test_cycle_log_row_carries_plain_step_seconds(self):
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(r["ok"])
        rows = self.farm.q("SELECT * FROM watcher_cycle_log")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        for field in ("coordinator_seconds", "poll_seconds",
                      "alerts_seconds", "real_seconds",
                      "bookkeeping_seconds", "total_seconds"):
            self.assertIn(field, row)
            self.assertIsNotNone(row[field], field)
            self.assertGreaterEqual(row[field], 0.0, field)
        self.assertGreaterEqual(row["total_seconds"],
                                row["poll_seconds"])
        for field in ("coordinator_seconds", "poll_seconds",
                      "alerts_seconds", "bookkeeping_seconds"):
            self.assertIn(field, r["counts"])

    def test_old_log_table_gains_columns_and_keeps_its_rows(self):
        self.farm.db.executescript(CYCLE_LOG_DDL)
        self.farm.ex("INSERT INTO watcher_cycle_log(started,"
                     "finished,status) VALUES(?,?,?)",
                     (self.now - 3600, self.now - 3540, "ok"))
        self.farm.db.commit()
        watcher.watcher_cycle(self.farm, self.now)
        rows = self.farm.q("SELECT * FROM watcher_cycle_log "
                           "ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertIsNotNone(rows[1]["total_seconds"])


class HotPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.farm = Farm(Path(self.tmp.name) / "data")
        self.addCleanup(self.farm.close)

    def test_connection_carries_the_cache_pragmas(self):
        cache = self.farm.db.execute(
            "PRAGMA cache_size").fetchone()[0]
        self.assertEqual(cache, -65536)
        checkpoint = self.farm.db.execute(
            "PRAGMA wal_autocheckpoint").fetchone()[0]
        self.assertEqual(checkpoint, 1000)

    def test_distribution_lands_as_one_unit_of_work(self):
        architecture.ensure_schema(self.farm)
        compiler = architecture.CoordinatorCompiler(self.farm)
        compilation = {
            "id": 4242, "ts": NOW,
            "payload": {"ts": NOW, "platforms": {"kalshi": {},
                                      "polymarket": {}, "coins": {}},
                        "money": {}, "open_picks": 0}}
        made = compiler.distribute(compilation)
        self.assertEqual(made, 7)
        self.assertEqual(count(self.farm, "coord_distributions"), 7)

    def test_distribution_failure_leaves_no_partial_rows(self):
        architecture.ensure_schema(self.farm)
        compiler = architecture.CoordinatorCompiler(self.farm)
        compilation = {
            "id": 4243, "ts": NOW,
            "payload": {"ts": NOW, "platforms": {"kalshi": {},
                                      "polymarket": {}, "coins": {}},
                        "money": {}, "open_picks": 0}}
        real_ex = self.farm.ex
        calls = []

        def flaky(sql, args=()):
            calls.append(sql)
            if len(calls) >= 4:
                raise RuntimeError("simulated mid-distribution "
                                   "failure")
            return real_ex(sql, args)

        self.farm.ex = flaky
        try:
            with self.assertRaises(RuntimeError):
                compiler.distribute(compilation)
        finally:
            self.farm.ex = real_ex
        self.assertEqual(count(self.farm, "coord_distributions"), 0)


if __name__ == "__main__":
    unittest.main()
