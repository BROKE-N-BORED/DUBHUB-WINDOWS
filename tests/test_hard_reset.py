"""v2.4.15: the hard reset, and fresh builds starting fresh.

Joshua's order (2026-12-24): the program was missing a way to
reset everything and start fresh, and every fresh build put on
the machine must start with a fresh book.

The contract under test:

- The reset -- by the Settings control or by a version change --
  archives the current database first (SQLite backup API, into
  the backups folder beside the data folder), proves the archive
  opens and reconciles to the book it was taken from, and only
  then wipes. A fresh book is the first-install one-click setup
  itself: one $20 allowance (Joshua's order, 2026-12-24: the
  fresh start is $20, not $1,000), 0 finished, $0 set-aside,
  mismatch 0, no proof records, no learned parameters.
- A book carries the stamp of the version that created it
  (money.start_fake_money writes it). The version-change check
  fires once per change -- a downgrade counts too -- and a
  same-version restart never wipes.
- If the archive cannot be proven, nothing is wiped: the check
  stops the farm and records the refusal instead of trading on
  the wrong book.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_farm import watcher  # noqa: E402
from agent_farm.control import (record_per_dollar_proof,  # noqa: E402
                                register_variant)
from agent_farm.core import VERSION, Farm  # noqa: E402
from agent_farm.money import start_fake_money, unified_money  # noqa: E402

NOW = 1_800_000_000.0
POSITIVE_SAMPLE = [0.10] * 150 + [-0.05] * 50


def add_pick(farm, pid, pnl, vault=0.0):
    farm.ex(
        "INSERT INTO dynamic_picks(id, created, lane, rule, "
        "state, filled, avg_price, fee, pnl, dollars, vault) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (pid, NOW - 1000 + pid, "kalshi", "fixture-rule",
         "settled", 10, 0.5, 0.0, pnl, 5.0, vault))


def started_farm(tmp):
    """A book with history: started at $1,000, three settled
    picks (net +$5, $2.50 swept to the set-aside), one proof
    record, and one learned setting a fresh book must not keep."""
    farm = Farm(Path(tmp.name) / "data")
    result = start_fake_money(farm, 1000, start_watcher=False)
    assert result["ok"], result
    add_pick(farm, 101, 5.0, vault=2.5)
    add_pick(farm, 102, -5.0)
    add_pick(farm, 103, 5.0)
    register_variant(
        farm, "fixture-family-v1", "kalshi", "test-hash",
        {"fixture": 1}, "test universe", "15m", "minute",
        "test-fee-v1", "test-snapshot", now=NOW)
    record_per_dollar_proof(
        farm, "fixture-family-v1", POSITIVE_SAMPLE, 5.0,
        data_snapshot_id="test-snapshot",
        fee_schedule_version="test-fee-v1",
        notes="fixture proof", now=NOW)
    farm.set_setting("learned_fixture_param", "must-not-survive")
    return farm


def money_of(db):
    money = unified_money(db)
    if money is None:
        return None
    return {key: money.get(key) for key in (
        "started", "cash", "vault", "worth", "finished_count",
        "finished_result", "open_count", "reconciliation_mismatch")}


def archives(farm):
    folder = farm.backups_dir()
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.db"))


class HardResetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = started_farm(self.tmp)

    def tearDown(self):
        try:
            self.farm.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_button_reset_returns_the_first_install_book(self):
        pre = money_of(self.farm.db)
        self.assertEqual(pre["finished_count"], 3)
        self.assertEqual(pre["vault"], 2.5)
        result = self.farm.hard_reset("button")
        self.assertTrue(result["ok"], result)
        # The fresh book is the first-install state, read by the
        # app's own money truth.
        post = money_of(self.farm.db)
        self.assertEqual(post, {
            "started": 20.0, "cash": 20.0, "vault": 0.0,
            "worth": 20.0, "finished_count": 0,
            "finished_result": 0.0, "open_count": 0,
            "reconciliation_mismatch": 0.0})
        # No proof records, no learned parameters survive.
        self.assertEqual(self.farm.q(
            "SELECT id FROM strategy_proof_records"), [])
        self.assertEqual(
            self.farm.get_setting("learned_fixture_param", ""),
            "")
        # The new book is stamped by its creator and the reset
        # itself is on the record.
        self.assertEqual(self.farm.book_version(), VERSION)
        record = json.loads(self.farm.get_setting("last_hard_reset"))
        self.assertEqual(record["reason"], "button")
        self.assertEqual(record["before"], pre)
        events = self.farm.q(
            "SELECT * FROM process_events WHERE process='hard_reset'")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["decision"], "reset")
        # The archive exists, is labelled, and reconciles to the
        # book it was taken from.
        found = archives(self.farm)
        self.assertEqual(len(found), 1)
        self.assertIn("hardreset", found[0].name)
        self.assertEqual(str(found[0]), result["archive"])
        check = sqlite3.connect(
            "file:%s?mode=ro" % found[0].as_posix(), uri=True)
        try:
            self.assertEqual(money_of(check), pre)
        finally:
            check.close()

    def test_unprovable_archive_wipes_nothing(self):
        pre = money_of(self.farm.db)

        def empty_snapshot(dest, scrub_secrets=True):
            sqlite3.connect(str(dest)).close()

        self.farm._snapshot_database = empty_snapshot
        with self.assertRaises(ValueError):
            self.farm.hard_reset("button")
        self.assertEqual(money_of(self.farm.db), pre)
        self.assertEqual(len(self.farm.q(
            "SELECT id FROM dynamic_picks "
            "WHERE state='settled'")), 3)


class VersionChangeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.farm = started_farm(self.tmp)

    def tearDown(self):
        try:
            self.farm.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_version_change_fires_exactly_once(self):
        self.farm.set_setting("book_version", "2.4.14")
        out = self.farm.ensure_book_matches_version()
        self.assertTrue(out["reset"], out)
        post = money_of(self.farm.db)
        self.assertEqual(post["started"], 20.0)
        self.assertEqual(post["finished_count"], 0)
        self.assertEqual(self.farm.book_version(), VERSION)
        found = archives(self.farm)
        self.assertEqual(len(found), 1)
        self.assertIn("versionchange-2.4.14-to-%s"
                      % VERSION, found[0].name)
        # A marker written into the fresh book survives the next
        # check: the same version never fires twice.
        add_pick(self.farm, 201, 5.0)
        self.farm.set_setting("learned_fixture_param", "kept")
        out = self.farm.ensure_book_matches_version()
        self.assertFalse(out["reset"], out)
        self.assertEqual(money_of(self.farm.db)["finished_count"], 1)
        self.assertEqual(
            self.farm.get_setting("learned_fixture_param"), "kept")
        self.assertEqual(len(archives(self.farm)), 1)

    def test_downgrade_is_a_change_too(self):
        self.farm.set_setting("book_version", "9.9.9")
        out = self.farm.ensure_book_matches_version()
        self.assertTrue(out["reset"], out)
        self.assertEqual(money_of(self.farm.db)["finished_count"], 0)

    def test_unstamped_started_book_resets(self):
        # The live deploy case: a book created before stamps
        # existed (2.4.14 and earlier) has no book_version row.
        self.farm.ex("DELETE FROM settings WHERE key='book_version'")
        self.assertEqual(self.farm.book_version(), "")
        out = self.farm.ensure_book_matches_version()
        self.assertTrue(out["reset"], out)
        self.assertEqual(money_of(self.farm.db)["finished_count"], 0)
        self.assertIn("versionchange-unknown-to-",
                      archives(self.farm)[0].name)

    def test_same_version_restart_never_wipes(self):
        # start_fake_money already stamped this book with the
        # running build's version.
        self.assertEqual(self.farm.book_version(), VERSION)
        out = self.farm.ensure_book_matches_version()
        self.assertFalse(out["reset"], out)
        self.assertEqual(money_of(self.farm.db)["finished_count"], 3)
        self.assertEqual(archives(self.farm), [])

    def test_unstarted_book_is_only_stamped(self):
        bare = Farm(Path(self.tmp.name) / "bare")
        try:
            bare.set_setting("book_version", "0.0.1")
            out = bare.ensure_book_matches_version()
            self.assertFalse(out["reset"], out)
            self.assertEqual(bare.book_version(), VERSION)
            self.assertIsNone(unified_money(bare.db))
            self.assertEqual(archives(bare), [])
        finally:
            bare.close()

    def test_failed_archive_stops_the_farm_and_keeps_the_book(self):
        pre = money_of(self.farm.db)
        self.farm.set_setting("book_version", "2.4.14")

        def empty_snapshot(dest, scrub_secrets=True):
            sqlite3.connect(str(dest)).close()

        self.farm._snapshot_database = empty_snapshot
        out = self.farm.ensure_book_matches_version()
        self.assertFalse(out["reset"], out)
        self.assertEqual(out["reason"], "failed")
        self.assertEqual(money_of(self.farm.db), pre)
        self.assertEqual(self.farm.get_setting("farm_stopped"), "1")
        events = self.farm.q(
            "SELECT * FROM process_events WHERE process='hard_reset'")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["decision"], "refused")

    def test_watcher_start_fires_the_version_change(self):
        # The service entry: run_watcher given only the data
        # folder builds its own farm, and that start is what
        # checks the book. (A caller handing in a farm of its
        # own owns that book and is not checked.)
        data_dir = self.farm.data_dir
        self.farm.set_setting("book_version", "2.4.14")
        self.farm.close()
        real_cycle = watcher.watcher_cycle
        watcher.watcher_cycle = lambda farm, now=None: {
            "status": "ok", "detail": "stub cycle",
            "polled": False, "skipped": True}
        try:
            out = watcher.run_watcher(
                str(data_dir), once=True, records=False)
        finally:
            watcher.watcher_cycle = real_cycle
        self.assertTrue(out["ran"], out)
        self.farm = Farm(data_dir)
        self.assertEqual(money_of(self.farm.db)["finished_count"], 0)
        self.assertEqual(self.farm.book_version(), VERSION)


if __name__ == "__main__":
    unittest.main()
