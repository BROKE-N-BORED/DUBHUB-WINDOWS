"""Storage tests: the records crew's tiered pass (v2.4.2 build).

Fixture DBs only, at scaled-down realistic proportions: the same
families, the same evidence/exhaust split the live profile showed.
Proves the rollup is lossless against the evidence standard, the
analysts read identical values off rolled-up data, every slice is
bounded, the verification rotation covers the whole record and
catches planted corruption, and the retired person-set retention
settings no longer move a single row.
"""

import gzip
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from agent_farm import architecture, edge, learning, packets, visual_data
from agent_farm.core import Farm
from agent_farm.records import RecordsKeeper, record_hash

DAY = 86400.0
NOW = 1_800_000_000.0

FIXTURE_DDL = """
CREATE TABLE IF NOT EXISTS polymarket_snapshots(
 id INTEGER PRIMARY KEY, ts REAL, market_id TEXT,
 price_0 REAL, price_1 REAL, best_bid REAL, best_ask REAL,
 spread REAL, liquidity REAL, volume REAL, volume24hr REAL,
 last_trade_price REAL, clean INTEGER, score REAL,
 skip_reasons_json TEXT, source TEXT DEFAULT 'gamma');
CREATE TABLE IF NOT EXISTS polymarket_shadow(
 id INTEGER PRIMARY KEY, market_id TEXT, day_ts REAL, ts REAL,
 variant_id TEXT, state TEXT DEFAULT 'watching',
 price_0 REAL, best_bid REAL, best_ask REAL, spread REAL,
 fee_rate REAL, reason TEXT, outcome REAL, brier REAL,
 graded_ts REAL, UNIQUE(market_id, day_ts));
CREATE TABLE IF NOT EXISTS polymarket_candidate_history(
 market_id TEXT, ts REAL, question TEXT, side TEXT,
 model_prob REAL, ask REAL, edge REAL, verdict TEXT,
 reason TEXT, numbers TEXT);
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
CREATE TABLE IF NOT EXISTS learning_outcomes(
 outcome_key TEXT PRIMARY KEY, variant_id TEXT, lane TEXT,
 symbol TEXT, instrument TEXT, market_key TEXT, source_kind TEXT,
 outcome_kind TEXT, state TEXT, side TEXT, signal_ts REAL,
 decision_ts REAL, exit_ts REAL, regime TEXT, price REAL,
 price_band TEXT, edge REAL, edge_band TEXT, vol REAL,
 vol_band TEXT, spread REAL, spread_band TEXT, seconds_left REAL,
 time_band TEXT, band_key TEXT, refusal_reason TEXT,
 fill_ts REAL, fill_price REAL, latency_seconds REAL,
 fill_quality TEXT, quantity REAL, dollars REAL, fee REAL,
 pnl REAL, pnl_fraction REAL, model_prob REAL, base_edge_bar REAL,
 features TEXT, record_ids TEXT, first_seen REAL, updated REAL);
"""


def table_hashes(farm, table):
    cols = [r[1] for r in farm.db.execute(
        "PRAGMA table_info(%s)" % table)]
    rows = farm.db.execute("SELECT * FROM %s" % table).fetchall()
    return sorted(record_hash(table, dict(zip(cols, r))) for r in rows)


def count(farm, table, where="", params=()):
    return farm.db.execute(
        "SELECT COUNT(*) FROM %s %s" % (table, where),
        params).fetchone()[0]


class StorageFixture(unittest.TestCase):
    """One farm with evidence and exhaust at realistic proportions."""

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
        self._build()

    # -- fixture rows -------------------------------------------------

    def _ex(self, sql, params=()):
        return self.farm.ex(sql, params)

    def _build(self):
        f, now = self.farm, self.now
        # Evidence: picks with roles and synced trade records.
        for i in range(6):
            pid = self._ex(
                "INSERT INTO dynamic_picks(created,lane,symbol,rule,"
                "side,state,price,dollars,filled,pnl,outcome_ts,reason,"
                "numbers,plan) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now - i * 1000, "kalshi", "KX-%d" % i,
                 "Careful Learner", "yes", "settled", 0.4, 5.0, 12.0,
                 2.0 if i % 2 else -5.0, now - i * 1000 + 600,
                 "settled", json.dumps({"edge": 0.05}),
                 json.dumps({"stop": 0.3})))
            self.assertTrue(pid)
            self._ex(
                "INSERT INTO dynamic_roles(pick_id,seq,role,verdict,"
                "reason,numbers,ts) VALUES(?,?,?,?,?,?,?)",
                (pid, 1, "Risk", "pass", "Inside every cap.", "{}",
                 now - i * 1000))
            self._ex(
                "INSERT INTO trade_records(pick_id,seq,kind,"
                "source_table,source_id,ts,summary,payload,recorded_ts)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (pid, 1, "settled", "dynamic_picks", pid,
                 now - i * 1000, "settled",
                 json.dumps({"pick": pid, "seq": 1}), now - i * 1000))
        for i in range(4):
            self._ex("INSERT INTO learning_outcomes(outcome_key,"
                     "variant_id,lane,signal_ts,pnl) VALUES(?,?,?,?,?)",
                     ("ok-%d" % i, "v1", "kalshi", now - i * 500, 1.5))
        # Snapshots / scans / books: old (outside 14d) + recent.
        for i in range(120):
            self._ex("INSERT INTO scout_snapshots(ts,ticker,source)"
                     " VALUES(?,?,?)", (now - 20 * DAY - i, "KX", "live"))
            self._ex("INSERT INTO polymarket_snapshots(ts,market_id,"
                     "clean) VALUES(?,?,1)", (now - 20 * DAY - i, "m1"))
            self._ex("INSERT INTO spot_scans(ts,product,state) "
                     "VALUES(?,?,?)", (now - 20 * DAY - i, "BTC", "ok"))
            self._ex("INSERT INTO arb_scans(ts,book,product,net) "
                     "VALUES(?,?,?,?)",
                     (now - 20 * DAY - i, "spot", "BTC", (i % 7) * 0.5))
            if i < 10:
                self._ex("INSERT INTO arb_scans(ts,book,product,net) "
                         "VALUES(?,?,?,?)",
                         (now - 20 * DAY - i, "spot", "BTC-USD",
                          (i % 3) * 0.25))
            self._ex("INSERT INTO spot_orderbooks(ts,venue,product,"
                     "bids_json,asks_json) VALUES(?,?,?,?,?)",
                     (now - 20 * DAY - i, "coinbase", "BTC", "[]", "[]"))
        for i in range(5):
            # The latest Polymarket snapshot is operational data:
            # on a live farm it is always inside the window.
            self._ex("INSERT INTO polymarket_snapshots(ts,market_id,"
                     "clean) VALUES(?,?,1)", (now - 3600 + i * 60, "m1"))
        for i in range(10):
            self._ex("INSERT INTO scout_snapshots(ts,ticker,source)"
                     " VALUES(?,?,?)", (now - i * 60, "KX", "live"))
            self._ex("INSERT INTO kalshi_snapshots(ts,ticker,source,"
                     "yes_bid,yes_ask,last_price) VALUES(?,?,?,?,?,?)",
                     (now - 20 * DAY - i, "KX-OLD", "live", .4, .42, .41))
        for i in range(30):
            # Historical Kalshi rows: evidence by law, never moved.
            self._ex("INSERT INTO kalshi_snapshots(ts,ticker,source,"
                     "yes_bid,yes_ask,last_price) VALUES(?,?,?,?,?,?)",
                     (now - 40 * DAY - i, "KX-HIST", "historical", .4,
                      .42, .41))
        # Request ledger: old (3 days) + inside the 2-hour read window.
        for i in range(150):
            self._ex("INSERT INTO provider_request_ledger(ts,host,"
                     "lane,path,outcome) VALUES(?,?,?,?,?)",
                     (now - 3 * DAY - i, "api.kalshi.com", "live",
                      "/markets", "ok"))
        for i in range(20):
            self._ex("INSERT INTO provider_request_ledger(ts,host,"
                     "lane,path,outcome) VALUES(?,?,?,?,?)",
                     (now - 1800 - i, "api.kalshi.com", "live",
                      "/markets", "rate_limited" if i < 3 else "ok"))
        # Decisions: old + recent; compilations old + newest kept.
        for i in range(120):
            self._ex("INSERT INTO picker_decisions(ts,platform,"
                     "market_key,decision,reason,payload) "
                     "VALUES(?,?,?,?,?,?)",
                     (now - 10 * DAY - i, "kalshi", "KX", "pass", "",
                      "{}"))
            self._ex("INSERT INTO pick_team_checks(ts,pick_id,"
                     "decision,reason,numbers_json) VALUES(?,?,?,?,?)",
                     (now - 10 * DAY - i, "pick-x", "ok", "", "{}"))
        for i in range(10):
            self._ex("INSERT INTO picker_decisions(ts,platform,"
                     "market_key,decision,reason,payload) "
                     "VALUES(?,?,?,?,?,?)",
                     (now - i * 60, "kalshi", "KX", "pass", "", "{}"))
        for i in range(40):
            self._ex("INSERT INTO coord_compilations(ts,summary,"
                     "payload) VALUES(?,?,?)",
                     (now - 10 * DAY - i, "s", "{}"))
            self._ex("INSERT INTO coord_distributions(ts,platform,"
                     "target_role,payload) VALUES(?,?,?,?)",
                     (now - 10 * DAY - i, "kalshi", "picker",
                      '{"workers": 2}'))
        self._ex("INSERT INTO coord_distributions(ts,platform,"
                 "target_role,payload) VALUES(?,?,?,?)",
                 (now - 60, "kalshi", "picker", '{"workers": 9}'))
        # Candidate history: 3 markets x 3 closed days x 3 judgements,
        # graded shadow outcomes for each market-day.
        for m in range(3):
            mid = "pm-%d" % m
            for d in range(3):
                base = now - (5 - d) * DAY
                self._ex("INSERT INTO polymarket_shadow(market_id,"
                         "day_ts,ts,variant_id,state,outcome,graded_ts)"
                         " VALUES(?,?,?,?,?,?,?)",
                         (mid, base, base, "v1", "graded",
                          1.0 if m % 2 else 0.0, base + 3600))
                for j in range(3):
                    refused = (j == 0)
                    self._ex(
                        "INSERT INTO polymarket_candidate_history"
                        "(market_id,ts,question,side,model_prob,ask,"
                        "edge,verdict,reason,numbers) VALUES(?,?,?,?,?,"
                        "?,?,?,?,?)",
                        (mid, base + j * 600, "q?", "yes", 0.6,
                         0.5 + j * 0.01, 0.05,
                         "refused" if refused else "passed",
                         "thin book" if refused else "",
                         json.dumps({"fee_rate": 0.0,
                                     "liquidity": 5000.0})))
            # A recent judgement (inside the 2-day live window).
            self._ex("INSERT INTO polymarket_candidate_history"
                     "(market_id,ts,question,side,model_prob,ask,edge,"
                     "verdict,reason,numbers) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (mid, now - 3600, "q?", "yes", 0.6, 0.5, 0.05,
                      "passed", "", json.dumps({"fee_rate": 0.0,
                                                 "liquidity": 5000.0})))
        # Swarm crew: 30 finished jobs + workers, 3 still queued.
        self.keeper._set_param("swarm_keep_jobs", "10",
                               "fixture scale", self.now)
        self.keeper._set_param("swarm_keep_workers", "5",
                               "fixture scale", self.now)
        for i in range(30):
            cur = self.farm.db.execute(
                "INSERT INTO swarm_jobs(lead,kind,status,created,"
                "finished) VALUES(?,?,?,?,?)",
                ("scout", "scan", "done", now - 9 * DAY - i,
                 now - 9 * DAY - i + 5))
            jid = cur.lastrowid
            for w in range(2):
                self.farm.db.execute(
                    "INSERT INTO swarm_workers(job_id,lead,role,status,"
                    "created,finished) VALUES(?,?,?,?,?,?)",
                    (jid, "scout", "price-watcher", "done",
                     now - 9 * DAY - i, now - 9 * DAY - i + 4))
        for i in range(3):
            self.farm.db.execute(
                "INSERT INTO swarm_jobs(lead,kind,status,created)"
                " VALUES(?,?,?,?)", ("scout", "scan", "queued", now - 60))
        self.farm.db.commit()
        # Provider cache: a day past expiry vs still live.
        for i in range(8):
            self._ex("INSERT INTO provider_cache(cache_key,host,url,"
                     "fetched_ts,expires_ts,payload_json) "
                     "VALUES(?,?,?,?,?,?)",
                     ("old-%d" % i, "api.kalshi.com", "/markets",
                      now - 3 * DAY, now - 90000, "{}"))
        for i in range(4):
            self._ex("INSERT INTO provider_cache(cache_key,host,url,"
                     "fetched_ts,expires_ts,payload_json) "
                     "VALUES(?,?,?,?,?,?)",
                     ("live-%d" % i, "api.kalshi.com", "/markets",
                      now - 60, now + 3600, "{}"))
        self.farm.db.commit()

    # -- helpers ------------------------------------------------------

    def drain(self, start):
        """Run storage passes (past the throttle) until nothing moves."""
        now, total = start, None
        for _ in range(80):
            now += 601
            out = self.keeper.storage_pass(now)
            moved = out.get("moved", 0) if out.get("ran") else 0
            total = out
            if out.get("ran") and not moved and not out.get("deferred"):
                break
        return total, now

    def sources(self, now):
        self.farm._recorded_sources_cache = None
        return learning.recorded_sources(self.farm, now)

    # -- tests --------------------------------------------------------

    def test_rollup_preserves_evidence_and_reader_values(self):
        f = self.farm
        evidence = {t: table_hashes(f, t) for t in (
            "dynamic_picks", "dynamic_roles", "trade_records",
            "learning_outcomes", "polymarket_shadow")}
        before_sources = self.sources(self.now)
        before_counts = visual_data.polymarket_counts(f)
        before_candidates = edge._candidate_rows(f)
        before_refused = visual_data._refused(f)
        gap_keys = ("scans", "best", "last", "trades", "coin_scans",
                    "kalshi_scans")
        before_gaps = {k: visual_data._gaps(f)[k] for k in gap_keys}
        self.assertTrue(before_candidates)
        out, end = self.drain(self.now)
        self.assertTrue(out["ran"], out)
        # Evidence: byte-for-byte the same rows, hashes and all.
        for table, hashes in evidence.items():
            self.assertEqual(hashes, table_hashes(f, table), table)
        # Kalshi snapshots never move in the automatic pass:
        # learning's market baseline reads every live one, so the
        # whole table -- historical and live alike -- stays live.
        self.assertEqual(30, count(f, "kalshi_snapshots",
                                   "WHERE source='historical'"))
        self.assertEqual(40, count(f, "kalshi_snapshots"))
        # Live windows hold: only recent snapshot rows remain.
        horizon = self.now - 14 * DAY - DAY
        for table in ("scout_snapshots", "polymarket_snapshots",
                      "spot_scans", "arb_scans", "spot_orderbooks"):
            self.assertEqual(0, count(f, table, "WHERE ts<?",
                                      (horizon,)), table)
        self.assertEqual(10, count(f, "scout_snapshots"))
        self.assertEqual(20, count(f, "provider_request_ledger"))
        self.assertEqual(10, count(f, "picker_decisions",
                                   "WHERE ts>?", (self.now - 7 * DAY,)))
        # The newest distribution and compilation survive untouched.
        self.assertEqual(1, count(f, "coord_distributions"))
        self.assertEqual(self.now - 60, f.db.execute(
            "SELECT ts FROM coord_distributions").fetchone()[0])
        self.assertEqual(1, count(f, "coord_compilations"))
        # Candidate reduction kept the latest judgement per market-day.
        self.assertEqual(3 * 3 + 3, count(f, "polymarket_candidate_history"))
        # Swarm keeps: newest 10 finished jobs, workers of kept jobs,
        # queued jobs untouched.
        self.assertEqual(13, count(f, "swarm_jobs"))
        self.assertEqual(3, count(f, "swarm_jobs",
                                  "WHERE status='queued'"))
        # Provider cache: only the writer's own day-past-expiry rule.
        self.assertEqual(4, count(f, "provider_cache"))
        # Reader values identical to before the pass.
        self.assertEqual(before_sources, self.sources(self.now))
        self.assertEqual(before_counts, visual_data.polymarket_counts(f))
        self.assertEqual(before_candidates, edge._candidate_rows(f))
        self.assertEqual(before_refused, visual_data._refused(f))
        after_gaps = {k: visual_data._gaps(f)[k] for k in gap_keys}
        self.assertEqual(before_gaps, after_gaps)
        # Archives verify: ledger rows == rows that left, and every
        # gz archive re-reads to exactly its recorded count.
        ledger = f.db.execute(
            "SELECT kind, archive_path, rows FROM records_archive_ledger"
        ).fetchall()
        self.assertTrue(ledger)
        total_gz = 0
        for kind, path, rows in ledger:
            if kind != "jsonl.gz":
                continue
            total_gz += rows
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                lines = [json.loads(x) for x in fh if x.strip()]
            self.assertEqual(rows, len(lines), path)
        self.assertGreater(total_gz, 0)
        counted = f.db.execute(
            "SELECT COALESCE(SUM(rows),0) FROM records_rollup_counts"
        ).fetchone()[0]
        self.assertGreater(counted, 0)

    def test_slices_are_bounded_and_drain_over_passes(self):
        k = self.keeper
        k._set_param("slice_row_budget", "25", "fixture scale",
                     self.now)
        first = k._slice_snapshots(self.now)
        self.assertLessEqual(sum(first.values()), 25)
        self.assertGreater(count(self.farm, "scout_snapshots"), 10)
        # Repeated bounded slices drain the family to its window.
        for _ in range(30):
            moved = k._slice_snapshots(self.now)
            self.assertLessEqual(sum(moved.values()), 25)
            if not moved:
                break
        self.assertEqual(10, count(self.farm, "scout_snapshots"))

    def test_slice_budget_shrinks_to_the_measured_cost(self):
        # v2.4.2 merge (XP stall evidence): the row budget is a
        # prior, not a law -- when the crew's own measured record
        # says a slice of that size overruns its share of the pass
        # budget on this database, the next slices are sized to
        # the measured fit. A measurement too small to time
        # reliably changes nothing.
        k = self.keeper
        before = k._param_int("slice_row_budget")
        self.assertIsNone(k._resize_slice_budget(
            {"ledger": 0.01}, {"ledger": 500}, 25.0, 7, self.now))
        self.assertEqual(before, k._param_int("slice_row_budget"))
        sizing = k._resize_slice_budget(
            {"ledger": 30.0}, {"ledger": 20000}, 25.0, 7, self.now)
        self.assertIsNotNone(sizing)
        # 30s for 20,000 rows = 0.0015 s/row; one slice's share of
        # a 25s pass across 7 steps + vacuum is 3.125s -> 2,083.
        self.assertEqual(2083, sizing["after"])
        self.assertEqual(2083, k._param_int("slice_row_budget"))

    def test_data_pack_worker_verifies_claims_against_sources(self):
        # v2.4.2 merge (S14): the records crew's data-verification
        # worker re-checks the program's data-pack claims against
        # the source files and raises a records_failure alert on
        # a mismatch. Here the only source on disk is a fixture
        # packet file; the row-level and coins sources are absent
        # on this "machine", so they are not checked and claim
        # nothing.
        import os
        old_path = packets._DATA_PATH
        payload = {"version": packets.VERSION, "fits": [],
                   "base_rates": [
                       {"lane": "kalshi", "band_lo": 0.1,
                        "band_hi": 0.2, "category": "all",
                        "horizon": "all", "vol_tier": "all",
                        "n": 500, "wins": 60, "rate": 0.12,
                        "price_mean": 0.15, "brier": 0.13,
                        "source": "fixture"}],
                   "coin_reference": {"months": 1}}
        try:
            path = os.path.join(self.tmp.name, "packets_v1.json")
            with open(path, "w") as fh:
                json.dump(payload, fh)
            packets._DATA_PATH = path
            packets.ensure_packets(self.farm)
            out = self.keeper.verify_data_packs(self.now)
            self.assertTrue(out["ok"], out)
            self.assertEqual(
                out["checked"][packets.VERSION]["cells"], 1)
            self.assertEqual(
                out["checked"][packets.VERSION]["samples"], 500)
            # Tamper with the imported claim: one invented row.
            self.farm.ex(
                "INSERT INTO base_rates(lane,band_lo,band_hi,"
                "category,horizon,vol_tier,n,wins,rate,version) "
                "VALUES('kalshi',0.3,0.4,'all','all','all',7,1,"
                "0.14,?)", (packets.VERSION,))
            out = self.keeper.verify_data_packs(self.now + 60)
            self.assertFalse(out["ok"])
            self.assertTrue(any("claims 1 cells" in issue
                                for issue in out["issues"]))
            alerts = self.farm.q(
                "SELECT * FROM process_events WHERE "
                "decision='alert'")
            self.assertTrue(any("records_failure" in
                                (r.get("payload") or "")
                                for r in alerts))
            audits = self.farm.q(
                "SELECT * FROM records_audit WHERE "
                "kind='data_pack_verify'")
            self.assertEqual(len(audits), 2)
        finally:
            packets._DATA_PATH = old_path

    def test_retired_settings_move_nothing(self):
        f = self.farm
        # Rows one hour old: far outside the retired 0.001-day
        # retention setting, inside every worker window.
        self._ex("INSERT INTO scout_snapshots(ts,ticker,source) "
                 "VALUES(?,?,?)", (self.now - 3600, "KX", "live"))
        f.set_setting("records_retention_days", "0.001")
        f.set_setting("records_retention_remove", "1")
        f.set_setting("records_compact", "1")
        f.set_setting("records_backup_keep", "1")
        out = self.keeper.maintenance(self.now + 601)
        self.assertIn("storage", out)
        # Under the retired settings, that one call would have
        # archived everything older than ~86 seconds, the hour-old
        # row included. Under the crew's own windows, repeated
        # passes archive the 20-day rows and the hour-old row is
        # still live at the end.
        self.drain(self.now + 601)
        self.assertEqual(11, count(f, "scout_snapshots"))
        self.assertEqual(1, count(f, "scout_snapshots",
                                  "WHERE ts=?", (self.now - 3600,)))
        params = f.db.execute("SELECT COUNT(*) FROM records_params"
                              ).fetchone()[0]
        self.assertGreaterEqual(params, 10)


class VerifyRotationTests(unittest.TestCase):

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
        for i in range(40):
            self.farm.ex("INSERT INTO kalshi_snapshots(ts,ticker,"
                         "source) VALUES(?,?,?)",
                         (self.now - i, "KX-%d" % i, "live"))
            self.farm.ex("INSERT INTO scout_snapshots(ts,ticker,source)"
                         " VALUES(?,?,?)", (self.now - i, "KX", "live"))
        self.farm.db.commit()

    def rotate(self, budget=30):
        done = None
        for step in range(200):
            done = self.keeper.verify_slice(self.now + step, budget)
            if done["rotation_done"]:
                break
        return done

    def test_rotation_covers_every_table_and_records_it(self):
        done = self.rotate()
        self.assertTrue(done["rotation_done"], done)
        self.assertTrue(done["ok"], done)
        tables = {r[0] for r in self.farm.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")}
        states = {r[0]: r[1] for r in self.farm.db.execute(
            "SELECT table_name, last_ok FROM records_verify_state")}
        for table in tables:
            self.assertEqual(1, states.get(table), table)
        events = self.farm.db.execute(
            "SELECT COUNT(*) FROM process_events WHERE "
            "process='records_verify' AND decision='rotation_complete'"
        ).fetchone()[0]
        self.assertGreaterEqual(events, 1)

    def test_rotation_catches_planted_corruption(self):
        # A fixture-only table no program module reads at open
        # time, so the farm still starts on the damaged file and
        # the rotation itself is what catches the damage.
        self.farm.db.execute(
            "CREATE TABLE plant_target(id INTEGER PRIMARY KEY, "
            "pad TEXT)")
        for i in range(200):
            self.farm.ex("INSERT INTO plant_target(pad) VALUES(?)",
                         ("y" * 1000,))
        self.farm.db.commit()
        done = self.rotate()
        self.assertTrue(done["ok"], done)
        # Flip the b-tree type byte of a plant_target page.
        page = self.farm.db.execute(
            "SELECT MIN(pageno) FROM dbstat WHERE name="
            "'plant_target' AND pageno>1").fetchone()[0]
        self.assertIsNotNone(page)
        path = self.dir / "agent-farm.db"
        # Fold the WAL back into the main file first, or the
        # replay on reopen would overwrite the planted damage.
        self.farm.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.farm.close()
        with open(path, "r+b") as fh:
            fh.seek((page - 1) * 4096)
            fh.write(b"\xff")
        # The damage must be real before the farm sees the file.
        raw = sqlite3.connect(str(path))
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                raw.execute("SELECT COUNT(*) FROM plant_target").fetchone()
        finally:
            raw.close()
        farm2 = Farm(self.dir)
        self.addCleanup(farm2.close)
        keeper2 = RecordsKeeper(farm2)
        farm2.db.execute("DELETE FROM records_verify_state")
        farm2.set_setting("records_verify_cursor", "0")
        farm2.db.commit()
        bad_all = set()
        for step in range(200):
            out = keeper2.verify_slice(self.now + 1000 + step, 30)
            bad_all |= set(out["bad"])
            if out["rotation_done"]:
                break
        self.assertTrue(out["rotation_done"], out)
        self.assertIn("plant_target", bad_all)
        state = farm2.db.execute(
            "SELECT last_ok FROM records_verify_state WHERE "
            "table_name='plant_target'").fetchone()[0]
        self.assertEqual(0, state)
        events = farm2.db.execute(
            "SELECT COUNT(*) FROM process_events WHERE "
            "decision='corruption_found'").fetchone()[0]
        self.assertGreaterEqual(events, 1)
        self.assertFalse(keeper2._rotation_integrity()["ok"])

    def test_append_only_content_drift_is_caught(self):
        pid = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,rule,side,"
            "state,price,dollars,numbers,plan) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (self.now, "kalshi", "KX-D", "Careful Learner", "yes",
             "open", 0.4, 5.0, "{}", "{}"))
        self.assertTrue(pid)
        for seq in range(3):
            self.farm.ex(
                "INSERT INTO trade_records(pick_id,seq,kind,"
                "source_table,source_id,ts,summary,payload,recorded_ts)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (pid, seq, "open", "dynamic_picks", pid, self.now,
                 "opened", json.dumps({"seq": seq, "note": "original"}),
                 self.now))
        done = self.rotate()
        self.assertTrue(done["ok"], done)
        # Same rows, same ids -- different content. The rotation's
        # next pass over trade_records must call it what it is.
        self.farm.db.execute(
            "UPDATE trade_records SET payload='{\"tampered\": 1}'")
        self.farm.db.commit()
        self.farm.set_setting(
            "records_verify_rotation",
            str(int(self.farm.get_setting("records_verify_rotation", "1"))
                + 1))
        for step in range(200):
            out = self.keeper.verify_slice(self.now + 5000 + step, 30)
            if out["rotation_done"]:
                break
        state = self.farm.db.execute(
            "SELECT last_ok, detail FROM records_verify_state "
            "WHERE table_name='trade_records'").fetchone()
        self.assertEqual(0, state[0])
        self.assertIn("content changed", state[1] or "")


class VacuumAndGateTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.addCleanup(self.farm.close)
        self.keeper = RecordsKeeper(self.farm)
        self.now = NOW

    def test_enable_incremental_vacuum_then_bounded_reclaim(self):
        f = self.farm
        self.assertEqual(0, f.db.execute(
            "PRAGMA auto_vacuum").fetchone()[0])
        out = self.keeper.enable_incremental_vacuum(self.now)
        self.assertTrue(out["ok"], out)
        self.assertEqual(2, f.db.execute(
            "PRAGMA auto_vacuum").fetchone()[0])
        blob = "x" * 2000
        for i in range(3000):
            f.ex("INSERT INTO scout_snapshots(ts,ticker) "
                 "VALUES(?,?)", (self.now - i, blob))
        f.ex("DELETE FROM scout_snapshots")
        pages_before = f.db.execute("PRAGMA page_count").fetchone()[0]
        free_before = f.db.execute("PRAGMA freelist_count").fetchone()[0]
        self.assertGreater(free_before, 100)
        self.keeper._set_param("vacuum_page_budget", "50",
                               "fixture scale", self.now)
        freed = self.keeper._vacuum_slice(self.now)
        self.assertEqual(50, freed["freed_pages"])
        self.assertEqual(pages_before - 50, f.db.execute(
            "PRAGMA page_count").fetchone()[0])
        freed = self.keeper._vacuum_slice(self.now)
        self.assertGreater(freed["freed_pages"], 0)
        self.assertLess(f.db.execute("PRAGMA page_count").fetchone()[0],
                        pages_before)

    def test_run_due_gates_on_rotation_for_a_large_record(self):
        f = self.farm
        # An exact duplicate pair for the clean step to remove.
        for _ in range(2):
            f.ex("INSERT INTO kalshi_snapshots(ts,ticker,source,"
                 "yes_bid,yes_ask,last_price) VALUES(?,?,?,?,?,?)",
                 (self.now - 100, "KX-DUP", "live", .4, .42, .41))
        self.keeper.verify_slice(self.now, 100000)
        self.keeper._integrity = lambda: (_ for _ in ()).throw(
            AssertionError("full check ran on a large record"))
        self.keeper._page_count = lambda: 10 ** 9
        self.keeper.verify_slice = lambda now: {
            "ok": True, "tables": 0, "checked": [], "bad": [],
            "rotation_done": False}
        out = self.keeper.run_due(self.now + 10)
        self.assertTrue(out["ran"], out)
        self.assertEqual(1, out["removed"])
        # A standing bad verdict from the rotation refuses the pass.
        f.db.execute("INSERT OR REPLACE INTO records_verify_state"
                     "(table_name,rotation,last_ok,ok_ts,detail)"
                     " VALUES('kalshi_snapshots',1,0,?,?)",
                     (self.now, "planted"))
        f.db.commit()
        out = self.keeper.run_due(self.now + 10 + DAY)
        self.assertFalse(out["ok"], out)
        self.assertEqual(0, out["removed"])
        self.assertIn("damaged", out["text"])


if __name__ == "__main__":
    unittest.main()
