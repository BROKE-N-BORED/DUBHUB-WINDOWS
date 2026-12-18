"""The Records Keeper: exact copies go, real evidence never does."""
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.records import RecordsKeeper, record_hash

DAY = 86400


class Records(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.k = RecordsKeeper(self.farm)
        self.now = time.time()

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def add(self, table, **row):
        cols = list(row)
        return self.farm.ex(
            "INSERT INTO %s(%s) VALUES(%s)"
            % (table, ",".join(cols), ",".join("?" * len(cols))),
            [row[c] for c in cols])

    def count(self, table, where="", args=()):
        return self.farm.one("SELECT COUNT(*) c FROM %s %s"
                             % (table, where), args)["c"]

    def window(self, ticker="W1"):
        self.add("kalshi_windows", ticker=ticker, event_ticker="E",
                 open_ts=self.now - 900, close_ts=self.now, target=100.0,
                 status="closed", result="yes", source="live")

    def market(self, ticker="S1"):
        self.add("scout_markets", ticker=ticker, series="KXBTCD",
                 asset="BTC", open_ts=self.now - 3600,
                 close_ts=self.now + 3600, status="open",
                 last_seen=self.now)

    def pick(self, **kw):
        row = {"created": self.now, "lane": "kalshi", "symbol": "W1",
               "rule": "Careful Learner", "side": "yes", "state": "settled",
               "price": 0.40, "dollars": 10.0, "filled": 25.0,
               "pnl": 2.0, "outcome_ts": self.now + 600,
               "reason": "settled yes", "numbers": "{}"}
        row.update(kw)
        return self.add("dynamic_picks", **row)

    def role(self, pick_id, **kw):
        row = {"pick_id": pick_id, "seq": 12, "role": "Risk",
               "verdict": "pass", "reason": "Inside every cap.",
               "numbers": '{"dollars": 10}', "ts": self.now}
        row.update(kw)
        return self.add("dynamic_roles", **row)

    def snapshot(self, **kw):
        row = {"ticker": "W1", "ts": self.now, "standin": 100.0,
               "coinbase": 100.0, "kraken": None, "bitstamp": 100.1,
               "feeds_json": "{}", "yes_bid": 0.39, "yes_ask": 0.40,
               "no_bid": 0.59, "no_ask": 0.61, "last_price": 0.40,
               "seconds_left": 600.0, "source": "live"}
        row.update(kw)
        return self.add("kalshi_snapshots", **row)

    def test_hash_is_typed_stable_and_table_bound(self):
        self.assertEqual(record_hash("t", {"a": 1, "b": "x"}),
                         record_hash("t", {"b": "x", "a": 1}))
        self.assertNotEqual(record_hash("t", {"a": None}),
                            record_hash("t", {"a": ""}))
        self.assertNotEqual(record_hash("t", {"a": 1}),
                            record_hash("t", {"a": 1.0}))
        self.assertNotEqual(record_hash("t", {"a": 1}),
                            record_hash("other", {"a": 1}))

    def test_exact_copies_gone_and_every_real_record_intact(self):
        self.window(); self.market()
        first = self.pick()
        twin_pick = self.pick()          # exact-looking trade: a person
        kept_role = self.role(first)     # judges it, the keeper never does
        self.role(first); self.role(first)
        self.role(first, reason="A different reason.")
        self.role(first, ts=self.now + 1)
        self.role(first, numbers='{"dollars": 11}')
        self.role(first, seq=13)
        self.role(twin_pick)

        kept_snap = self.snapshot()      # NULL kraken and all
        self.snapshot()
        self.snapshot(yes_ask=0.41)
        self.snapshot(ts=self.now + 60)
        self.snapshot(source="historical")
        scout = {"ts": self.now, "ticker": "S1", "yes_bid": 0.4,
                  "yes_ask": 0.42, "no_bid": 0.57, "no_ask": 0.60,
                  "spot": 100.0, "source": "open"}
        self.add("scout_snapshots", **scout)
        self.add("scout_snapshots", **scout)
        self.add("scout_snapshots", **dict(scout, spot=101.0))
        scan = {"ts": self.now, "product": "BTC-USD", "state": "RANGE",
                "passed": 1, "price": 100.0, "bid": 99.9, "ask": 100.1,
                "score": 3.0, "reasons": "fresh", "detail": "{}"}
        self.add("spot_scans", **scan); self.add("spot_scans", **scan)
        self.add("spot_scans", **dict(scan, price=100.5))
        arb = {"ts": self.now, "book": "arbitrage-paper",
               "product": "BTC-USD", "direction": "a-b", "quantity": 1.0,
               "net": -0.5, "executable": 0, "reason": "fees"}
        self.add("arb_scans", **arb); self.add("arb_scans", **arb)
        self.add("arb_scans", **dict(arb, net=-0.4))

        paper = {"book": "kalshi-15m-paper", "ticker": "W1", "side": "yes",
                 "contracts": 5.0, "entry_ts": self.now, "entry_price": 0.4,
                 "state": "open", "reason": "same-looking trade"}
        self.add("kalshi_paper", **paper); self.add("kalshi_paper", **paper)
        book = {"ticker": "W1", "receipt_ts": self.now, "depth": 50,
                "yes_bids_json": "[]", "no_bids_json": "[]"}
        self.add("kalshi_orderbooks", **book)
        self.add("kalshi_orderbooks", **book)
        chat = self.farm.main_chat_id()
        for _ in range(2):
            self.add("messages", chat_id=chat, speaker="joshua",
                     text="same words", created="2026-12-15 12:00:00")
        for _ in range(2):
            self.farm.trading.audit("note", "the same entry", {"a": 1},
                                    ts=self.now, book="b")

        before = {t: self.count(t) for t in
                  ("dynamic_picks", "kalshi_paper", "kalshi_orderbooks",
                   "messages", "trading_audit", "dynamic_roles",
                   "kalshi_snapshots")}
        checked = self.k.check(self.now)
        self.assertTrue(checked["ok"], checked["issues"])
        self.assertTrue(checked["audit_chain"]["ok"])
        self.assertEqual(checked["extra_rows"], 6)   # 2 roles, 1 each log
        self.assertEqual(checked["duplicates"]["dynamic_roles"]["extra"], 2)
        for table in ("trading_audit", "messages", "dynamic_picks",
                      "kalshi_paper"):
            self.assertEqual(
                checked["flagged_duplicates"][table]["extra"], 1, table)
            self.assertEqual(
                checked["flagged_duplicates"][table]["removed"], "never")

        cleaned = self.k.clean(now=self.now)
        self.assertEqual((cleaned["ok"], cleaned["removed"]), (True, 6))
        self.assertEqual(cleaned["by_table"]["dynamic_roles"], 2)
        backup = Path(cleaned["backup"])
        self.assertEqual(backup.parent, self.dir / "records-backups")
        self.assertTrue(backup.exists())

        # One true copy stayed, the lowest id, and every row that
        # differed in any field stayed beside it.
        self.assertEqual(self.count("dynamic_roles"),
                         before["dynamic_roles"] - 2)
        self.assertIsNotNone(self.farm.one(
            "SELECT id FROM dynamic_roles WHERE id=?", (kept_role,)))
        self.assertEqual(self.count("kalshi_snapshots"),
                         before["kalshi_snapshots"] - 1)
        self.assertIsNotNone(self.farm.one(
            "SELECT id FROM kalshi_snapshots WHERE id=?", (kept_snap,)))
        self.assertEqual(self.count("scout_snapshots"), 2)
        self.assertEqual(self.count("spot_scans"), 2)
        self.assertEqual(self.count("arb_scans"), 2)
        for table in ("dynamic_picks", "kalshi_paper", "kalshi_orderbooks",
                      "messages", "trading_audit"):
            self.assertEqual(self.count(table), before[table], table)

        # The backup really holds what was removed, and the audit
        # names the hash, the row kept, the ids and the record.
        saved = sqlite3.connect(backup.resolve().as_uri() + "?mode=ro",
                                uri=True)
        try:
            self.assertEqual(saved.execute(
                "SELECT COUNT(*) FROM dynamic_roles").fetchone()[0],
                before["dynamic_roles"])
            self.assertEqual(saved.execute(
                "PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            saved.close()
        rows = self.farm.q("SELECT * FROM records_audit "
                           "WHERE kind='duplicate_removed' ORDER BY id")
        self.assertEqual(len(rows), 5)
        role_row = next(r for r in rows if r["table_name"] == "dynamic_roles")
        self.assertEqual(role_row["kept_id"], kept_role)
        self.assertEqual(len(json.loads(role_row["removed_ids"])), 2)
        self.assertEqual(role_row["backup_path"], str(backup))
        record = json.loads(role_row["record"])
        self.assertEqual(role_row["record_hash"],
                         record_hash("dynamic_roles", record))
        self.assertEqual(record["reason"], "Inside every cap.")

        again = self.k.clean(now=self.now + 1)
        self.assertEqual((again["removed"], again["backup"]), (0, None))
        self.assertTrue(self.k.check(self.now + 1)["clean"])

    def test_a_column_added_later_is_part_of_exact(self):
        pick = self.pick()
        with self.farm.lock:
            self.farm.db.execute(
                "ALTER TABLE dynamic_roles ADD COLUMN worker TEXT")
            self.farm.db.commit()
        self.role(pick, worker="risk-1")
        self.role(pick, worker="risk-2")   # same words, another worker
        self.role(pick, worker="risk-1")
        self.assertEqual(self.k.clean(now=self.now)["removed"], 1)
        self.assertEqual({r["worker"] for r in self.farm.q(
            "SELECT worker FROM dynamic_roles")}, {"risk-1", "risk-2"})

    def test_cleanup_without_a_backup_is_refused(self):
        self.window(); self.snapshot(); self.snapshot()
        out = self.k.clean(backup=False, now=self.now)
        self.assertFalse(out["ok"])
        self.assertEqual(self.count("kalshi_snapshots"), 2)

    def test_orphans_gaps_and_stale_lanes_are_flagged_not_deleted(self):
        self.role(999)
        lonely = self.pick(symbol="LONELY")
        coin = self.pick(lane="coins", symbol="BTC-USD", external_id=999,
                         state="open")
        self.role(coin)
        self.snapshot(ticker="MISSING")
        self.add("scout_snapshots", ts=self.now, ticker="MISSING",
                 source="open")
        self.add("kalshi_paper_orders", book="b", ticker="W1", side="yes",
                 state="filled", orderbook_id=999, trade_id=888)
        self.add("spot_fills", campaign_id=999, ts=self.now, side="buy",
                 price=1.0, quantity=1.0, fee=0.0, reason="grid")
        self.add("messages", chat_id=999, speaker="agent", text="lost",
                 created="2026-12-15 12:00:00")
        t = self.farm.trading
        t.heartbeat("kalshi-15m", "ok", "checked", {}, now=self.now - 3600)
        t.heartbeat("kalshi-longer", "gap", "no longer markets answered",
                    {}, now=self.now, ok=False)
        t.heartbeat("coins", "ok", "scanned", {}, now=self.now)

        out = self.k.check(self.now)
        for name in ("roles_without_pick", "picks_without_roles",
                     "snapshots_without_window",
                     "scout_snapshots_without_market",
                     "orders_without_orderbook", "orders_without_trade",
                     "fills_without_campaign",
                     "coin_picks_without_campaign", "messages_without_chat"):
            self.assertEqual(out["orphans"][name]["count"], 1, name)
        self.assertEqual(out["orphans"]["picks_without_roles"]["ids"],
                         [lonely])
        self.assertIn("kalshi-5m", [x["lane"] for x in out["gaps"]])
        self.assertIn("kalshi-longer", [x["lane"] for x in out["gaps"]])
        self.assertIn("kalshi-15m", [x["lane"] for x in out["stale"]])
        self.assertNotIn("coins", [x["lane"] for x in out["stale"]])
        self.assertTrue(any("no longer markets" in i
                            for i in out["issues"]))
        self.k.clean(now=self.now)
        self.assertEqual(self.count("dynamic_roles"), 2)   # orphans stay
        self.assertEqual(self.count("spot_fills"), 1)

    def test_broken_audit_chain_is_flagged_and_never_cut(self):
        self.farm.trading.audit("one", "first", {}, ts=self.now, book="b")
        self.farm.trading.audit("two", "second", {}, ts=self.now + 1,
                                book="b")
        self.assertTrue(self.k.check(self.now)["audit_chain"]["ok"])
        self.farm.ex("UPDATE trading_audit SET reason='changed' "
                     "WHERE kind='one'")
        out = self.k.check(self.now)
        self.assertFalse(out["ok"])
        self.assertEqual(out["audit_chain"]["break_count"], 1)
        self.assertIn("chain is broken", out["text"])
        self.assertEqual(self.count("trading_audit"), 2)

    def test_damaged_database_is_left_exactly_as_it_is(self):
        self.window(); self.snapshot(); self.snapshot()
        self.k._integrity = lambda: {"ok": False,
                                     "messages": ["row 1 missing"],
                                     "foreign_key_problems": []}
        for out in (self.k.clean(now=self.now), self.k.compact(self.now),
                    self.k.archive(older_than_days=1, remove=True,
                                   now=self.now + 10 * DAY)):
            self.assertFalse(out["ok"])
        ran = self.k.run_due(self.now)
        self.assertEqual((ran["ran"], ran["ok"], ran["removed"]),
                         (True, False, 0))
        self.assertFalse(self.k.run_due(self.now + 60)["ran"])
        self.assertTrue(self.k.due(self.now + 3601))
        self.assertEqual(self.count("kalshi_snapshots"), 2)
        self.assertFalse((self.dir / "records-backups").exists())

    def test_organize_indexes_and_views_without_unique_traps(self):
        self.window()
        pick = self.pick(); self.role(pick)
        self.snapshot()
        self.add("spot_scans", ts=self.now, product="BTC-USD",
                 state="RANGE", passed=1, price=100.0)
        out = self.k.organize(self.now)
        self.assertTrue(out["indexes_made"])
        # The farm builds its swarm at startup, so its workers are
        # organised with everything else.
        self.assertEqual(out["views"], ["records_lane_heartbeat",
                                        "records_market_times",
                                        "records_pick_roles",
                                        "records_swarm_workers",
                                        "records_trade_outcomes"])
        row = self.farm.one("SELECT * FROM records_pick_roles "
                            "WHERE lane='kalshi' AND market='W1' "
                            "AND role='Risk'")
        self.assertEqual((row["pick_id"], row["verdict"]), (pick, "pass"))
        self.assertEqual(self.farm.one(
            "SELECT outcome FROM records_trade_outcomes "
            "WHERE pick_id=?", (pick,))["outcome"], "win")
        self.assertEqual({r["lane"] for r in self.farm.q(
            "SELECT lane FROM records_market_times")}, {"kalshi", "coins"})
        sql = [r["sql"] or "" for r in self.farm.q(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name LIKE 'records_%'")]
        self.assertTrue(sql)
        self.assertFalse(any("UNIQUE" in s.upper() for s in sql))
        # A duplicate insert after organising still works; the keeper
        # cleans it later instead of crashing a poll.
        self.snapshot()
        self.assertEqual(self.k.organize(self.now)["indexes_made"], [])
        self.assertEqual(self.k.clean(now=self.now)["removed"], 1)

    def test_archive_copies_first_and_removes_only_when_told(self):
        self.window(); self.market()
        old = self.now - 100 * DAY
        pick = self.pick(created=old); self.role(pick, ts=old)
        self.snapshot(ts=old)
        self.snapshot(ts=old + 60, source="historical")
        self.snapshot()
        self.add("scout_snapshots", ts=old, ticker="S1", source="open")
        self.add("spot_scans", ts=old, product="BTC-USD", state="RANGE",
                 passed=1, price=100.0)
        with self.assertRaises(ValueError):
            self.k.archive(now=self.now)               # no assumed age
        with self.assertRaises(ValueError):
            self.k.archive(older_than_days=90, tables=["dynamic_picks"],
                           now=self.now)

        copied = self.k.archive(older_than_days=90, now=self.now)
        self.assertEqual((copied["copied"], copied["removed"]), (4, 0))
        self.assertEqual(self.count("kalshi_snapshots"), 3)
        saved = sqlite3.connect(
            Path(copied["archive"]).resolve().as_uri() + "?mode=ro",
            uri=True)
        try:
            self.assertEqual(saved.execute(
                "SELECT COUNT(*) FROM records_archive_manifest"
            ).fetchone()[0], 4)
            self.assertEqual(saved.execute(
                "SELECT COUNT(*) FROM kalshi_snapshots").fetchone()[0], 2)
        finally:
            saved.close()

        out = self.k.archive(older_than_days=90, remove=True, now=self.now)
        self.assertEqual((out["removed"], out["kept_historical"]), (3, 1))
        self.assertTrue(Path(out["backup"]).exists())
        self.assertEqual({r["source"] for r in self.farm.q(
            "SELECT source FROM kalshi_snapshots")}, {"historical", "live"})
        self.assertEqual(self.count("kalshi_snapshots"), 2)
        self.assertEqual(self.count("dynamic_roles"), 1)   # roles stay
        self.assertEqual(self.count("dynamic_picks"), 1)
        last = self.k.archive(older_than_days=90, remove=True,
                              include_historical=True, now=self.now)
        self.assertEqual(last["removed"], 1)
        self.assertEqual(self.count("kalshi_snapshots"), 1)

    def test_compact_is_explicit_backed_up_and_keeps_everything(self):
        self.window(); pick = self.pick(); self.role(pick); self.snapshot()
        out = self.k.compact(self.now)
        self.assertTrue(out["ok"])
        self.assertTrue(Path(out["backup"]).exists())
        self.assertEqual(self.count("dynamic_picks"), 1)
        self.assertEqual(self.count("kalshi_snapshots"), 1)
        self.assertTrue(self.k.check(self.now)["integrity"]["ok"])

    def test_daily_pass_and_cheap_status(self):
        self.window(); self.snapshot(); self.snapshot()
        self.assertFalse(self.k.status(self.now)["checked"])
        ran = self.k.run_due(self.now)
        self.assertEqual((ran["ran"], ran["ok"], ran["removed"]),
                         (True, True, 1))
        self.assertTrue(ran["check"]["clean"])
        self.assertTrue(ran["organize"]["indexes"])
        self.assertFalse(self.k.run_due(self.now + 60)["ran"])
        status = self.k.status(self.now + 60)
        self.assertEqual((status["due"], status["duplicate_rows"],
                          status["backups"]), (False, 0, 1))
        self.assertIn("Records checked", status["text"])
        self.snapshot()                     # a fresh exact copy
        self.assertFalse(self.k.run_due(self.now + DAY - 1)["ran"])
        self.assertEqual(self.k.run_due(self.now + DAY)["removed"], 1)
        self.assertEqual(self.count("kalshi_snapshots"), 1)

    def test_swarm_record_unreadable_rows_and_log_tails(self):
        from agent_farm.swarm import SCHEMA as SWARM_SCHEMA
        with self.farm.lock:
            self.farm.db.executescript(SWARM_SCHEMA)
            self.farm.db.commit()
        job = {"kind": "coin_check", "lead": "coins", "status": "queued",
               "items": "[]", "payload": "{}", "fingerprint": "same",
               "created": self.now}
        one = self.add("swarm_jobs", **job)
        self.add("swarm_jobs", **job)              # waiting twice, no crew
        stuck = self.add("swarm_jobs", **dict(
            job, status="running", fingerprint="other",
            started=self.now - 7200))
        for job_id in (one, stuck, 999):           # 999 has no job
            self.add("swarm_workers", job_id=job_id, lead="coins",
                     role="records", name="Records Keeper", items="[]",
                     created=self.now)
        pick = self.pick()
        self.role(pick, numbers="not json at all")
        (self.dir / "agent-farm.log").write_text(
            "all quiet\nERROR a poll failed\nTraceback follows\n")

        out = self.k.check(self.now)
        self.assertFalse(out["ok"])                # the unreadable row
        self.assertEqual(out["unreadable"][0]["table"], "dynamic_roles")
        self.assertEqual(len(out["swarm"]["duplicate_jobs"]), 1)
        self.assertEqual(out["swarm"]["stuck_jobs"], [stuck])
        self.assertEqual(out["orphans"]["swarm_workers_without_job"]
                         ["count"], 1)
        self.assertEqual(out["orphans"]["swarm_jobs_without_crew"]
                         ["count"], 1)
        self.assertEqual(out["logs"]["errors"], 2)
        self.k.clean(now=self.now)
        self.assertEqual(self.count("swarm_jobs"), 3)   # flagged, kept
        self.assertEqual(self.count("dynamic_roles"), 1)
        organised = self.k.organize(self.now)
        self.assertIn("records_swarm_workers", organised["views"])
        self.assertEqual(self.count("records_swarm_workers"), 3)

    def test_a_bare_database_needs_no_trading_hive(self):
        folder = Path(self.tmp.name) / "bare"
        folder.mkdir()
        db = sqlite3.connect(str(folder / "agent-farm.db"),
                             check_same_thread=False)
        keeper = RecordsKeeper(SimpleNamespace(
            data_dir=folder, db=db, lock=threading.RLock()))
        self.assertTrue(keeper.check(self.now)["ok"])
        self.assertEqual(keeper.organize(self.now)["views"], [])
        self.assertEqual(keeper.clean(now=self.now)["removed"], 0)
        self.assertTrue(keeper.status(self.now)["checked"])
        db.close()


if __name__ == "__main__":
    unittest.main()
