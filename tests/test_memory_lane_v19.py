"""Lane B audit fixes: swarm live work, Dreaming v2, keepers, daily,
data health.  Offline; no provider is ever called."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.daily_report import (daily_report, load_daily_report,
                                     past_daily_reports, save_daily_report)
from agent_farm.dreaming import (append_transcript,
                                 approved_learning_adjustments, dreaming_due)
from agent_farm.records import RecordsKeeper, mark_trade_dirty
from agent_farm.swarm import LEADS, ORG_CHART, Swarm


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.k = RecordsKeeper(self.farm)
        self.now = datetime(2026, 12, 15, 18, 0).timestamp()

    def tearDown(self):
        self.tmp.cleanup()

    def pick(self, **kw):
        d = {"created": self.now - 3600, "lane": "kalshi", "symbol": "W1",
             "rule": "Dynamic swarm", "side": "yes", "state": "refused",
             "price": .4, "model_prob": .6, "calibrated_prob": .58,
             "edge": .05, "dollars": 0, "filled": 0, "numbers": "{}",
             "reason": "Edge after fees is -1.25%."}
        d.update(kw)
        cols = list(d)
        return self.farm.ex(
            "INSERT INTO dynamic_picks(%s) VALUES(%s)"
            % (",".join(cols), ",".join("?" * len(cols))),
            [d[c] for c in cols])


class SwarmLive(Case):
    def test_one_org_chart_and_all_leads(self):
        for x in ("history", "gaps", "alerts", "settings", "report",
                  "approvals", "eyes", "services", "products", "funding",
                  "games", "content"):
            self.assertIn(x, LEADS)
        drones = [d for v in ORG_CHART.values() for d in v["former_drones"]]
        self.assertEqual(len(drones), len(set(drones)))
        chart = self.farm.swarm.org_chart()
        self.assertEqual(len(chart["leads"]), len(LEADS))

    def test_duplicates_queue_not_capped(self):
        s = Swarm(self.farm, resources={"cpu": 4, "total_bytes": 8 << 30,
                                        "available_bytes": 2 << 30,
                                        "max_concurrent": 1})
        s.register_executor("file_check", lambda i, c: {}, lead="files",
                            scope="per_item")
        plan = s.plan({"kind": "file_check",
                       "items": ["f%d" % i for i in range(40)]})
        self.assertEqual((plan["work_workers"], plan["max_concurrent"]),
                         (10, 1))

    def test_poll_cycle_real_jobs_no_second_call(self):
        calls = []
        poll = {"ts": self.now, "errors": [], "graded": 2,
                "coins": {"scanned": 10}, "scout": {"markets": 3}}
        jobs = self.farm.swarm.record_poll_cycle(
            poll, started=self.now, finished=self.now + 5,
            alerts={"count": 0}, history={"rows": 4}, gaps={"checks": 1})
        kinds = [j["kind"] for j in jobs]
        for x in ("recording_poll", "coins_scan", "trading_longer_scout",
                  "history_download", "price_gaps", "alerts_check",
                  "approvals_check"):
            self.assertIn(x, kinds)
        for j in jobs:
            self.assertEqual(len(j["workers"]), 7)
            self.assertTrue(all(w["decision"] and w["outcome"]
                                for w in j["workers"]))
        again = self.farm.swarm.record_poll_cycle(
            poll, started=self.now, finished=self.now + 5)
        self.assertTrue(again[0]["duplicate"])
        self.assertEqual(calls, [])
        # settings + records + daily + dreaming kinds route to leads
        for kind, lead in (("settings_record", "settings"),
                           ("records_pass", "watcher"),
                           ("daily_report", "report"),
                           ("memory_dreaming", "memory")):
            j = self.farm.swarm.record_live_work(
                kind, {"ok": True}, started=self.now + 9,
                finished=self.now + 10)
            self.assertEqual(j["lead"], lead)

    def test_run_live_runs_once_and_errors_fail(self):
        calls = []
        out = self.farm.swarm.run_live(
            "coins_scan", lambda: calls.append(1) or {"scanned": 10},
            now=self.now)
        self.assertEqual((out["scanned"], len(calls)), (10, 1))
        j = self.farm.swarm.record_live_work(
            "coins_scan", {"errors": ["feed down"]},
            started=self.now + 60, finished=self.now + 61)
        self.assertEqual(j["status"], "failed")


class Keepers(Case):
    def test_dirty_stale_converges_honest_left_and_gaps(self):
        old = self.pick(created=self.now - 90000, symbol="OLD")
        for i in range(5):
            self.pick(symbol="W%d" % i)
        out = self.k.sync_trade_records(self.now, limit=2)
        self.assertEqual((out["synced"], out["left"], out["keepers"]),
                         (6, 0, 6))
        # Grade the OLD pick after newer picks exist: found anyway.
        self.farm.ex("UPDATE dynamic_picks SET shadow_pnl=-.1,"
                     "outcome_ts=? WHERE id=?", (self.now, old))
        self.farm.ex("INSERT INTO dynamic_roles(pick_id,seq,role,verdict,"
                     "reason,numbers,ts) VALUES(?,99,'Grader','pass',"
                     "'graded','{\"shadow_pnl\":-.1}',?)", (old, self.now))
        out = self.k.sync_trade_records(self.now, limit=2)
        self.assertEqual((out["synced"], out["left"]), (1, 0))
        rec = self.k.trade_record(old, self.now, read_only=True)
        self.assertTrue(any("Core crew incomplete" in g
                            for g in rec["gaps"]))
        self.assertIn("keeper", [e["kind"] for e in rec["entries"]])
        self.assertEqual([e["ts"] or 0 for e in rec["timeline"]],
                         sorted(e["ts"] or 0 for e in rec["timeline"]))

    def test_daily_trade_report_never_partial_index(self):
        self.pick(state="settled", pnl=-20.31, dollars=25, filled=50)
        self.pick(symbol="W2")
        r = self.k.daily_trade_report(self.now)
        self.assertEqual((r["judged"], r["pnl"], r["missing_keepers"]),
                         (2, -20.31, 2))
        self.assertIn("-$20.31", r["text"])
        self.assertNotIn("every one", r["text"])

    def test_chain_legacy_prefix_loud_classified_once(self):
        for i in range(3):
            self.farm.trading.audit("x", "entry %d" % i, {}, ts=self.now + i)
        self.farm.ex("UPDATE trading_audit SET reason='old format' "
                     "WHERE id=(SELECT MIN(id) FROM trading_audit)")
        c1 = self.k.check(self.now)
        self.assertFalse(c1["audit_chain"]["ok"])
        self.assertEqual(c1["audit_chain"]["classification"],
                         "legacy_prefix_unprovable")
        self.assertIn("NOT proven", c1["audit_chain"]["plain"])
        self.k.check(self.now + 60)
        n = self.farm.one("SELECT COUNT(*) c FROM records_audit WHERE "
                          "kind='chain_classification'")["c"]
        self.assertEqual(n, 1)
        self.assertIn("NOT proven", daily_report(self.farm, now=self.now)["text"])

    def test_status_live_not_cached_and_search_health_retention(self):
        pid = self.pick(symbol="BTC-USD", lane="coins")
        self.k.check(self.now)
        self.k.sync_trade_records(self.now)
        st = self.k.status(self.now)
        self.assertEqual(st["trade_records"]["missing"], 0)
        self.assertFalse(any("without keeper" in i for i in st["issues"]))
        self.assertTrue(self.k.search_records("BTC")["items"])
        self.farm.trading.heartbeat("coins", "ok", "x", {},
                                    now=self.now - 7200, ok=True)
        h = self.k.data_health(self.now)
        self.assertTrue(h["gap_ledger"])
        self.assertGreater(h["database_bytes"], 0)
        self.k.watcher_heartbeat(self.now)
        self.assertIsNotNone(self.farm.one(
            "SELECT * FROM lane_heartbeat WHERE lane='watcher'"))
        # Maintenance is the records crew's storage pass now; the
        # old "retention is not set" wording went with the retired
        # person-set settings (see records.py maintenance()).
        self.assertIn("Storage pass",
                      self.k.maintenance(self.now)["text"])
        mark_trade_dirty(self.farm.db, pid, "test", self.now)
        self.farm.db.commit()
        self.assertEqual(self.k.sync_trade_records(self.now)["left"], 0)


class DreamingDaily(Case):
    def seed(self):
        for i in range(4):
            self.pick(symbol="W%d" % i, state="settled", pnl=-5.0775,
                      dollars=10, filled=20, fee=.2,
                      outcome_ts=self.now - 1000 + i,
                      numbers=json.dumps({"timeframe": "15m"}))
        for i in range(8):   # independent graded skips, replayable
            self.pick(symbol="S%d" % i, shadow_pnl=.05 if i >= 4 else -.05,
                      edge=.06 if i >= 4 else .005,
                      outcome_ts=self.now - 500 + i * 1000,
                      numbers=json.dumps({"timeframe": "15m",
                                          "min_edge": 0}))
        cid = self.farm.ex(
            "INSERT INTO spot_campaigns(book,product,strategy,state,"
            "start_money,cash,vault,fees,started,last_ts,params,lots) "
            "VALUES('spot','BTC-USD','grid','ACTIVE',38,38,0,0,?,?,"
            "'{}','[]')", (self.now - 3600, self.now))
        self.pick(lane="coins", symbol="BTC-USD", state="open", dollars=38,
                  external_id=cid,
                  numbers=json.dumps({"timeframe": "1h"}))
        self.farm.ex("INSERT INTO kalshi_paper(book,ticker,side,contracts,"
                     "entry_ts,entry_price,entry_fee,exit_ts,pnl,state) "
                     "VALUES('old','W0','yes',10,?,.5,.08,?,1.82,'settled')",
                     (self.now - 90000, self.now - 89000))

    def test_dreaming_real_book_dedupe_approved_read(self):
        self.seed()
        path = self.farm.trading.dreaming(now=self.now)
        text = Path(path).read_text()
        self.assertIn("4 settled", text)
        self.assertIn("-$20.31", text)
        self.assertIn("never the headline", text)
        self.assertIn("Calibration", text)
        self.assertIn("Entry/exit", text)
        self.assertIn("PROPOSED PARAMETER", text)
        self.assertNotIn("Edge after fees is -1 x", text)
        self.assertEqual(self.farm.trading.dreaming(now=self.now), path)
        n = self.farm.one("SELECT COUNT(*) c FROM approvals WHERE "
                          "kind='dreaming'")["c"]
        self.assertEqual(n, 0)  # no-change Dreaming is a report, not an approval
        self.assertIn("dynamic book", self.farm.trading.memory_status()["text"])
        self.assertFalse(dreaming_due(self.farm, self.now)["due"])

    def test_daily_coins_taken_plain_saved_dst(self):
        self.seed()
        self.farm.set_setting("trading_recording", "1")
        for lane in ("kalshi-15m", "kalshi-history"):
            self.farm.trading.heartbeat(
                lane, "paused", "PublicDataError: paused until 10:02 PM.",
                {"resume_ts": self.now + 3600}, now=self.now, ok=False)
        r = daily_report(self.farm, now=self.now)
        self.assertEqual(r["by_lane"]["coins"]["taken"], 1)
        self.assertEqual(r["skipped"], 8)
        self.assertNotIn("PublicDataError", r["text"])
        self.assertEqual(r["text"].count("paused until"), 1)  # collapsed
        saved = save_daily_report(self.farm, now=self.now)
        self.assertTrue(Path(saved["path"]).exists())
        self.assertTrue(past_daily_reports(self.farm))
        self.assertTrue(load_daily_report(self.farm, saved["date"])["saved"])
        if os.environ.get("TZ") == "America/New_York":
            dst = daily_report(self.farm, day="2026-03-08")
            self.assertEqual(dst["end"] - dst["start"], 23 * 3600)
            rec = self.k.daily_trade_report(day="2026-11-01")
            self.assertEqual(rec["end"] - rec["start"], 25 * 3600)

    def test_transcript_lock_rotation_and_scopes(self):
        p = self.dir / "memory" / "transcripts" / "t.md"
        append_transcript(p, "x" * 50, self.now, max_bytes=10)
        append_transcript(p, "next", self.now + 1, max_bytes=10)
        self.assertGreater(len(list(p.parent.glob("t*.md"))), 1)
        self.assertTrue((self.dir / "memory" / "leads" / "history").is_dir())
        self.assertTrue((self.dir / "memory" / "lanes" / "coins").is_dir())


if __name__ == "__main__":
    unittest.main()
