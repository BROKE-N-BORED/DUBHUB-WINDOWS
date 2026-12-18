"""The swarm: permanent core crews, dynamic duplicates inside an
8 GB computer, Joshua's gates, and a graded record that changes
future plans. No network anywhere: polls are stubbed at the farm's
own method, everything else is local files and the real database."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import Farm
from agent_farm.swarm import CORE_ROLES, LEADS, Swarm, _concurrency

GB = 1024 ** 3
ROOMY = {"cpu": 4, "total_bytes": 8 * GB, "available_bytes": 5 * GB,
         "max_concurrent": 4}
TIGHT = {"cpu": 4, "total_bytes": 8 * GB, "available_bytes": 2 * GB,
         "max_concurrent": 1}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class SwarmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "data"
        self.farm = Farm(self.dir)
        self.swarm = Swarm(self.farm, resources=dict(ROOMY))

    def tearDown(self):
        self.tmp.cleanup()

    def coins(self, fn=None):
        self.swarm.register_executor(
            "coin_check", fn or (lambda item, c: {"coin": item, "ok": True}),
            lead="coins", scope="per_item", title="Check coins")

    def test_every_lead_always_has_a_permanent_core_crew(self):
        leads = self.swarm.leads()
        self.assertEqual([l["key"] for l in leads], list(LEADS))
        for lead in leads:
            self.assertEqual([r["role"] for r in lead["core_crew"]],
                             list(CORE_ROLES))
            names = [r["name"] for r in lead["core_crew"]]
            self.assertIn("Records Keeper", names)
            self.assertTrue(all(r["permanent"] and r["gate"]
                                for r in lead["core_crew"]))
        saved = self.farm.q("SELECT * FROM swarm_crew")
        self.assertEqual(len(saved), len(LEADS) * len(CORE_ROLES) + 2)
        status = self.swarm.status()
        self.assertEqual(status["coordinator"]["name"], "Main Coordinator")
        self.assertTrue(status["records_keeper"]["global"])
        self.assertIn("one coordinator", status["line"])

    def test_small_job_gets_the_full_core_crew_and_every_role_acts(self):
        calls = []
        self.coins(lambda item, c: calls.append(item) or {"coin": item})
        job = self.swarm.submit("coin_check", ["BTC"])
        self.assertEqual([w["role"] for w in job["workers"] if w["core"]],
                         list(CORE_ROLES))
        self.assertEqual(len(job["workers"]), len(CORE_ROLES))
        done = self.swarm.run_next()
        self.assertEqual(done["status"], "done")
        self.assertEqual(calls, ["BTC"])
        for w in done["workers"]:
            self.assertEqual(w["status"], "done", w)
            self.assertTrue(w["input"], w)       # real inputs
            self.assertTrue(w["decision"], w)    # a real decision
            self.assertIn(w["gate"], ("pass", "warn"), w)
            self.assertTrue(w["outcome"], w)     # a recorded outcome
            self.assertIsNotNone(w["seconds"], w)
        keeper = [w for w in done["workers"] if w["role"] == "records"][0]
        self.assertIn("full core crew", keeper["outcome"])

    def test_big_job_adds_duplicates_helpers_and_a_specialist(self):
        seen, lock, live = [], threading.Lock(), [0, 0]

        def work(item, c):
            with lock:
                live[0] += 1
                live[1] = max(live[1], live[0])
            time.sleep(0.02)
            with lock:
                live[0] -= 1
                seen.append(item)
            return {"coin": item}

        self.coins(work)
        items = ["COIN%02d" % i for i in range(16)]
        plan = self.swarm.plan({"kind": "coin_check", "items": items})
        self.assertEqual([w["role"] for w in plan["workers"] if w["core"]],
                         list(CORE_ROLES))       # core never shrinks
        self.assertEqual(plan["work_workers"], 4)
        self.assertEqual(plan["duplicates"], 3)
        roles = [w["role"] for w in plan["workers"]]
        self.assertIn("specialist", roles)
        self.assertEqual(roles.count("verify"), 2)   # grader + helper
        shares = [w["items"] for w in plan["workers"]
                  if w["role"] == "work"]
        self.assertEqual(sorted(i for s in shares for i in s), items)
        self.assertTrue(all(len(s) == 4 for s in shares))
        self.swarm.submit("coin_check", items)
        done = self.swarm.run_next()
        self.assertEqual(done["status"], "done")
        self.assertEqual(sorted(seen), items)    # no coin twice
        self.assertLessEqual(live[1], 4)         # inside the limit

    def test_batch_duplicates_keep_their_own_results(self):
        self.swarm.register_executor(
            "folder_batch", lambda items, c: {"mine": items},
            lead="files", scope="batch")
        items = ["place%d" % i for i in range(12)]
        self.swarm.submit("folder_batch", items)
        done = self.swarm.run_next()
        self.assertEqual(done["status"], "done")
        shares = [r["mine"] for r in done["result"]["results"].values()]
        self.assertEqual(len(shares), 3)
        self.assertEqual(sorted(i for s in shares for i in s), sorted(items))

    def test_eight_gig_limits_queue_instead_of_swallowing_the_pc(self):
        self.assertEqual(_concurrency(4, 8 * GB, 5 * GB), 4)
        self.assertEqual(_concurrency(4, 8 * GB, 2 * GB), 1)
        self.assertEqual(_concurrency(2, 8 * GB, 6 * GB), 2)
        self.assertEqual(_concurrency(8, 8 * GB, 7 * GB), 4)
        tight = Swarm(self.farm, resources=dict(TIGHT))
        tight.register_executor("coin_check", lambda i, c: {},
                                lead="coins", scope="per_item")
        plan = tight.plan({"kind": "coin_check",
                           "items": ["C%d" % i for i in range(30)]})
        self.assertEqual(plan["max_concurrent"], 1)
        self.assertEqual(plan["work_workers"], 8)  # RAM queues, never caps duplicates
        self.assertEqual(len([w for w in plan["workers"] if w["core"]]),
                         len(CORE_ROLES))

    def test_only_joshua_gates_and_approval(self):
        calls = []
        kinds = {"delete_files": "destructive",
                 "send_email": "outward",
                 "live_trade": "spending",
                 "api_key_setup": "credentials",
                 "kill_trade": "kill",
                 "shell_command": "admin",
                 "choose_limit": "choice"}
        for kind, gate in kinds.items():
            self.swarm.register_executor(
                kind, lambda items, c: calls.append(c["kind"]) or {},
                lead="files", scope="singleton")
            job = self.swarm.submit(kind, payload={"password": "never"})
            self.assertEqual(job["status"], "waiting_joshua", kind)
            self.assertEqual(job["gate"], gate, kind)
            self.assertNotIn("password", job["payload"])
            self.assertEqual(len([w for w in job["workers"] if w["core"]]),
                             len(CORE_ROLES))
        self.assertIsNone(self.swarm.run_next())
        self.assertEqual(calls, [])
        waiting = self.swarm.status()["waiting_joshua"]
        self.assertEqual(len(waiting), len(kinds))
        first = waiting[0]
        self.swarm.approve(first["id"])
        self.assertEqual(self.swarm.run_next()["status"], "done")
        self.assertEqual(len(calls), 1)
        with self.assertRaises(PermissionError):
            self.swarm.cancel(waiting[1]["id"])

    def test_auto_kill_only_where_joshua_marked_it(self):
        self.swarm.register_executor("kill_trade", lambda i, c: {"ok": 1},
                                     lead="coins", scope="singleton")
        job = self.swarm.submit("kill_trade", payload={"auto_kill_ok": True})
        self.assertEqual(job["status"], "queued")
        self.assertEqual(self.swarm.run_next()["status"], "done")

    def test_unregistered_work_is_never_invented_and_dupes_are_one_job(self):
        job = self.swarm.submit("mystery_work", ["a", "a", "b"])
        self.assertEqual(job["items"], ["a", "b"])
        self.assertIn("nothing was invented", job["blocked_reason"])
        self.assertIsNone(self.swarm.run_next())
        twin = self.swarm.submit("mystery_work", ["a", "b"])
        self.assertTrue(twin["duplicate"])
        self.assertEqual(twin["id"], job["id"])

    def test_graded_time_changes_future_duplicates(self):
        clock = Clock()
        swarm = Swarm(self.farm, resources=dict(ROOMY), timer=clock)

        def slow(item, c):
            clock.t += 10.0
            return {"coin": item}

        swarm.register_executor("coin_check", slow, lead="coins",
                                scope="per_item")
        before = swarm.plan({"kind": "coin_check",
                             "items": ["C%d" % i for i in range(8)]})
        self.assertEqual(before["work_workers"], 2)
        swarm.submit("coin_check", ["BTC"])
        self.assertEqual(swarm.run_next()["status"], "done")
        after = swarm.plan({"kind": "coin_check",
                            "items": ["C%d" % i for i in range(8)]})
        self.assertEqual(after["items_per_worker"], 1)
        self.assertEqual(after["work_workers"], 8)   # concurrency bounds running, not workers
        self.assertIn("10 seconds an item", " ".join(after["learned"]))
        self.assertIn("10 seconds an item",
                      " ".join(swarm.status()["changed"]))

    def test_repeated_failure_slows_down_and_adds_a_checker(self):
        def broken(item, c):
            raise ValueError("the lane is broken")

        self.coins(broken)
        for coin in ("BTC", "ETH"):
            self.swarm.submit("coin_check", [coin])
            failed = self.swarm.run_next()
            self.assertEqual(failed["status"], "failed")
            verify = [w for w in failed["workers"]
                      if w["role"] == "verify"][0]
            self.assertIn("failure, not a success", verify["outcome"])
        plan = self.swarm.plan({"kind": "coin_check",
                                "items": ["C%d" % i for i in range(8)]})
        self.assertEqual(plan["max_concurrent"], 1)
        self.assertEqual(plan["work_workers"], 2)  # queued one at a time
        self.assertEqual(len([w for w in plan["workers"]
                              if w["role"] == "verify"]), 2)
        self.assertIn("failed 2 of", " ".join(plan["learned"]))
        self.assertEqual(len([w for w in plan["workers"] if w["core"]]),
                         len(CORE_ROLES))

    def test_emergency_stop_blocks_new_but_not_protective(self):
        self.coins()
        self.swarm.register_executor("watch_open", lambda i, c: {"ok": 1},
                                     lead="watcher", scope="singleton",
                                     protective=True)
        self.swarm.submit("coin_check", ["BTC"])
        self.swarm.submit("watch_open")
        self.farm.set_setting("farm_stopped", "1")
        ran = self.swarm.run_next()
        self.assertEqual(ran["kind"], "watch_open")
        self.assertIsNone(self.swarm.run_next())
        self.assertTrue(self.swarm.status()["emergency_stop"])
        self.farm.set_setting("farm_stopped", "0")
        self.assertEqual(self.swarm.run_next()["kind"], "coin_check")

    def test_paced_poll_is_one_worker_and_off_means_no_requests(self):
        calls = []
        self.farm.trading.recording_poll = lambda: calls.append(1) or {
            "snapshot": {"ticker": "W"}, "errors": [], "graded": 0}
        self.swarm.register_safe_executors(["recording_poll"])
        plan = self.swarm.plan({"kind": "recording_poll",
                                "items": ["M%d" % i for i in range(20)]})
        self.assertEqual(plan["work_workers"], 1)   # never double-call
        self.swarm.submit("recording_poll")
        off = self.swarm.run_next()
        self.assertEqual(off["status"], "skipped")
        self.assertEqual(calls, [])
        roles = {w["role"]: w for w in off["workers"]}
        self.assertEqual(roles["work"]["status"], "skipped")
        self.assertEqual(roles["records"]["status"], "done")
        self.assertEqual(roles["reporter"]["status"], "done")
        self.farm.set_setting("trading_recording", "1")
        self.swarm.submit("recording_poll")
        self.assertEqual(self.swarm.run_next()["status"], "done")
        self.assertEqual(calls, [1])

    def test_records_keeper_and_verified_backup_are_real(self):
        (self.dir / "agent-farm.log").write_text(
            "fine\nERROR something real\n", encoding="utf-8")
        report = self.swarm.records_check()
        self.assertTrue(report["plain"])
        self.swarm.register_safe_executors(["database_backup"])
        self.swarm.submit("database_backup")
        done = self.swarm.run_next()
        self.assertEqual(done["status"], "done", done["summary"])
        path = done["result"]["results"]["job"]["path"]
        self.assertTrue(Path(path).is_file())
        checker = [w for w in done["workers"] if w["role"] == "verify"][0]
        self.assertEqual(checker["status"], "done")

    def test_folder_duplicates_and_labels_setting(self):
        folders = []
        for name in ("one", "two"):
            folder = Path(self.tmp.name) / name
            folder.mkdir()
            (folder / "beat.wav").write_bytes(b"x" * 10)
            (folder / "notes.txt").write_text("real", encoding="utf-8")
            folders.append(str(folder))
        self.swarm.register_safe_executors(["template_inventory"])
        self.swarm.submit("template_inventory", folders)
        done = self.swarm.run_next()
        self.assertEqual(done["status"], "done")
        counts = [r["files"] for r in done["result"]["results"].values()]
        self.assertEqual(counts, [1, 1])         # templates, not notes
        self.coins()
        self.swarm.submit("coin_check", ["BTC"])
        self.swarm.set_labels_visible(False)
        again = Swarm(self.farm, resources=dict(ROOMY))
        status = again.status()
        self.assertFalse(status["labels_visible"])
        self.assertTrue(status["workers"])
        self.assertTrue(all(w["label"] == "" for w in status["workers"]))
        self.assertEqual(status["records_keeper"]["label"], "")

    def test_jobs_and_crew_survive_a_new_process(self):
        self.coins()
        job = self.swarm.submit("coin_check", ["BTC", "ETH"])
        again = Swarm(self.farm, resources=dict(ROOMY))
        status = again.status()
        self.assertEqual([j["id"] for j in status["jobs"]], [job["id"]])
        self.assertIsNone(again.run_next())      # executor not wired yet
        again.register_executor("coin_check", lambda i, c: {"coin": i},
                                lead="coins", scope="per_item")
        self.assertEqual(again.run_next()["status"], "done")


if __name__ == "__main__":
    unittest.main()
