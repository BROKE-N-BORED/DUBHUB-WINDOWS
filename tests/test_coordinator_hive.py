"""One coordinator, one hive: real jobs on real files, honest rows.

Function checks only. Nothing here claims how any person would drive
the window; the real-PC verdict is the user's.
"""
import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from agent_farm.coordinator import Coordinator, LEADS
from agent_farm.core import Farm


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.farm = Farm(root / "data")
        self.coord = Coordinator(self.farm)
        self.folder = root / "project"
        self.folder.mkdir()
        for i in range(20):
            (self.folder / ("note%02d.md" % i)).write_text(
                "# Note %d\nThe blue lantern idea number %d.\n" % (i, i))
        (self.folder / "song.wav").write_bytes(b"RIFF" + b"\0" * 100)
        (self.folder / "copy-of-note00.md").write_text(
            "# Note 0\nThe blue lantern idea number 0.\n")
        (self.folder / ".env").write_text("SECRET=not-real\n")
        (self.folder / "my-password.txt").write_text("nope\n")

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def test_hive_is_one_real_set_no_shells_no_seeded_funding(self):
        hive = self.coord.hive()
        self.assertEqual([l["key"] for l in hive["leads"]],
                         [k for k, _, _ in LEADS])
        names = " ".join(l["name"] for l in hive["leads"]).lower()
        for shell in ("studio", "grants", "games", "music", "products"):
            self.assertNotIn(shell, names)
        for lead in hive["leads"]:
            self.assertEqual(len(lead["crew"]), 5)  # core crew always
        self.assertEqual(self.farm.q("SELECT * FROM money_items"), [])
        lanes = {r["lane"] for r in self.farm.q("SELECT lane FROM bases")}
        self.assertFalse(lanes & {"services", "funding", "games",
                                  "content", "products", "templates"})

    def test_real_folder_job_duplicates_and_checked_output(self):
        job = self.coord.submit_job("Summarise this folder",
                                    folder=self.folder)
        self.assertEqual(job["status"], "done", job)
        report = Path(job["outputs"][0]).read_text()
        self.assertIn("22 files", report)
        self.assertIn("blue lantern", report.lower())
        self.assertIn("left alone: .env, my-password.txt", report)
        self.assertNotIn("SECRET=", report)
        # 22 files split past 8 per worker: duplicate workers really ran
        workers = [w for w in job["workers"] if w["role"] == "worker"]
        self.assertGreaterEqual(len(workers), 3)
        self.assertTrue(all(w["status"] == "done" and w["detail"]
                            for w in job["workers"]))
        self.assertEqual({w["role"] for w in job["workers"]},
                         {"intake", "worker", "checker",
                          "records_keeper", "reporter"})
        feed = self.coord.activity()
        self.assertTrue(any(a["job_id"] == job["id"] for a in feed))

    def test_search_organize_duplicates(self):
        job = self.coord.submit_job('Search for "blue lantern"',
                                    folder=self.folder)
        self.assertIn("21 line(s)", job["result"])
        job = self.coord.submit_job("Organise this folder",
                                    folder=self.folder)
        self.assertEqual(job["status"], "done")
        self.assertTrue((Path(job["outputs"][0]) / "Documents").is_dir())
        self.assertTrue((self.folder / "note00.md").exists())  # untouched
        job = self.coord.submit_job("Find duplicates", folder=self.folder)
        self.assertIn("1 set(s)", job["result"])

    def test_template_pack_is_clean_and_verified(self):
        job = self.coord.submit_job("Make a template pack from this",
                                    folder=self.folder)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["lead"], "templates")
        archive = Path(job["outputs"][0])
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            self.assertIsNone(zf.testzip())
        self.assertFalse(any(".env" in n or "password" in n
                             for n in names))
        manifest = json.loads(Path(job["outputs"][2]).read_text())
        self.assertEqual(len(manifest["files"]), 22)
        self.assertTrue(all(len(f["sha256"]) == 64
                            for f in manifest["files"]))

    def test_question_never_trades_or_starts_work(self):
        before = (self.coord._count("SELECT COUNT(*) FROM coord_jobs"),
                  self.coord._count("SELECT COUNT(*) FROM dynamic_picks"),
                  self.coord._count("SELECT COUNT(*) FROM tasks"))
        got = self.coord.submit_job("How are my trades doing?")
        self.assertEqual(got["kind"], "answer")
        self.assertIn("Fake money", got["text"])
        after = (self.coord._count("SELECT COUNT(*) FROM coord_jobs"),
                 self.coord._count("SELECT COUNT(*) FROM dynamic_picks"),
                 self.coord._count("SELECT COUNT(*) FROM tasks"))
        self.assertEqual(before, after)

    def test_stop_blocks_and_destructive_needs_you(self):
        job = self.coord.submit_job("Delete everything in this folder",
                                    folder=self.folder)
        self.assertEqual(job["status"], "needs_you")
        self.assertTrue((self.folder / "note00.md").exists())
        self.farm.set_setting("farm_stopped", "1")
        got = self.coord.submit_job("Summarise this folder",
                                    folder=self.folder)
        self.assertEqual(got["status"], "stopped")
        with self.assertRaises(RuntimeError):
            self.coord.run_backend_job("coins", "Coin check",
                                       lambda: {"text": "x"})

    def test_unknown_is_honest_and_document_works_without_model(self):
        job = self.coord.submit_job("Frobnicate the wizzle")
        self.assertEqual(job["status"], "needs_you")
        self.assertIn("do not know", job["needs"])
        job = self.coord.submit_job(
            "Make a checklist: mix the track, master it, export it")
        self.assertEqual(job["status"], "done")
        self.assertIn("- [ ] mix the track",
                      Path(job["outputs"][0]).read_text())
        status = self.coord.model_status(base="http://127.0.0.1:9")
        self.assertEqual(status["chosen"], "")
        self.assertEqual(status["available"], [])

    def test_backend_job_workers_do_the_work_and_feed_shows_it(self):
        done = []
        got = self.coord.run_backend_job(
            "coins", "Coin check", None,
            parts=[("First half", lambda: done.append(1) or "a"),
                   ("Second half", lambda: done.append(2) or "b")])
        self.assertEqual(sorted(done), [1, 2])
        self.assertEqual(got, {"First half": "a", "Second half": "b"})
        self.assertTrue(any(a["lead"] == "coins"
                            for a in self.coord.activity()))

    def test_activity_and_records_from_real_backend_rows(self):
        now = time.time()
        self.farm.ex("INSERT INTO lane_heartbeat(lane,last_check,"
                     "last_ok,status,detail,counts_json) VALUES"
                     "(?,?,?,?,?,?)",
                     ("coins", now, now, "ok", "10 coins checked.", "{}"))
        pick = self.farm.ex(
            "INSERT INTO dynamic_picks(created,lane,symbol,state,"
            "dollars,fee,pnl,reason,outcome_ts) VALUES(?,?,?,?,?,?,?,?,?)",
            (now - 60, "coins", "BTC-USD", "settled", 50.0, 0.3, 2.5,
             "Gate passed.", now))
        self.farm.ex("INSERT INTO trade_keepers(pick_id,role,keeper,"
                     "reports_to) VALUES(?,?,?,?)",
                     (pick, "records_keeper", "k", "main"))
        self.farm.ex("INSERT INTO trade_records(pick_id,seq,kind,ts,"
                     "summary,content_hash) VALUES(?,?,?,?,?,?)",
                     (pick, 1, "fill", now - 60, "Bought at the real "
                      "price.", "abc"))
        feed = self.coord.activity()
        self.assertTrue(any("Coins checked" in a["text"] for a in feed))
        self.assertTrue(any("finished: $+2.50" in a["text"]
                            for a in feed))
        self.assertFalse(any("BTC-USD" in a["text"] for a in feed))
        story = self.coord.trade_story(pick)
        self.assertIn("Finished: $+2.50", story["text"])
        self.assertEqual(len(story["entries"]), 1)
        health = self.coord.records_health()
        self.assertEqual(health["keepers"], 1)
        self.assertEqual(health["trades_without_keeper"], 0)
        lead = [l for l in self.coord.hive()["leads"]
                if l["key"] == "coins"][0]
        self.assertIn("backend's own", lead["evidence"])


if __name__ == "__main__":
    unittest.main()
