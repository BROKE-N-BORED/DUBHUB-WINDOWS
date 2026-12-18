"""XP 2026-12-17: GUI minute checks died 'database is locked' when
another process held the WAL writer past busy_timeout, and the
heartbeat / data-gap handlers died the same way on the stale
transaction the failed write left behind. Synthetic DB, no network.
"""
import sqlite3
import tempfile
import threading
import unittest

from agent_farm.core import Farm


class DbLockRetryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.farm = Farm(self.dir)
        # Scale the real 15s busy timeout down; the holder below
        # still outlasts it, exactly as a 20s judging batch does.
        self.farm.db.execute("PRAGMA busy_timeout=200")
        self.holder = sqlite3.connect(
            "%s/agent-farm.db" % self.dir, check_same_thread=False)

    def tearDown(self):
        self.holder.rollback(); self.holder.close()
        self.farm.db.close()

    def hold(self, seconds=None):
        self.holder.execute("BEGIN IMMEDIATE")
        self.holder.execute(
            "INSERT INTO settings(key,value) VALUES('holder','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'")
        if seconds is not None:
            t = threading.Timer(seconds, self.holder.commit)
            t.start(); return t

    def test_coins_setting_and_heartbeat_survive_long_writer(self):
        t = self.hold(0.9)
        self.farm.set_setting("spot_scan_judge_retry", "")
        self.farm.trading.heartbeat("coins", "error", "probe", {})
        t.join()
        self.assertEqual(self.farm.get_setting("holder"), "1")
        self.assertIsNotNone(self.farm.one(
            "SELECT * FROM lane_heartbeat WHERE lane='coins'"))
        self.assertFalse(self.farm.db.in_transaction)

    def test_orderbook_write_and_data_gap_survive_long_writer(self):
        t = self.hold(0.9)
        self.farm.ex("INSERT INTO settings(key,value) "
                     "VALUES('book','1')")
        self.farm.trading.record_data_gap(
            "kalshi-open", "error", expected="probe", detail="x")
        t.join()
        self.assertEqual(self.farm.get_setting("book"), "1")
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM data_gap_ledger")), 1)

    def test_persistent_lock_still_raises_and_leaves_no_stale_txn(self):
        self.farm.DB_LOCK_RETRY_SECONDS = 0.5
        self.hold()
        with self.assertRaises(sqlite3.OperationalError):
            self.farm.set_setting("x", "1")
        self.assertFalse(self.farm.db.in_transaction)
        self.holder.commit()
        self.farm.set_setting("x", "1")   # fresh snapshot, works
        self.assertEqual(self.farm.get_setting("holder"), "1")


if __name__ == "__main__":
    unittest.main()
