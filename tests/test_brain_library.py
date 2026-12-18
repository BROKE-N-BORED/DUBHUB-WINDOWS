"""The brain library and the variables inventory: counted from the
real record per platform, versioned by the review that wrote the
patterns, and kept by a Librarian pass that does real checks and
logs a real job.  The Work headline names analysis/decision jobs;
settlement grading is one counted clause, never the headline."""
import os
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.test_all_data_learning_visible import make, cand  # noqa: E402
from agent_farm.learning import (record_learning_review,  # noqa: E402
                                 data_inventory, library_view,
                                 run_librarian)


class BrainLibraryTests(unittest.TestCase):
    def test_inventory_counts_what_exists_and_names_gaps(self):
        tmp, farm, p, now = make(True)
        try:
            inv = data_inventory(farm, now)
            kalshi = {e["variable"]: e for e in inv["lanes"]["kalshi"]}
            # The fixture records 60 settled windows.
            settle = [e for e in inv["lanes"]["kalshi"]
                      if "settlement outcome" in e["variable"]]
            self.assertTrue(settle and settle[0]["rows"] >= 60)
            poly = {e["variable"]: e for e in inv["lanes"]["polymarket"]}
            gap = [v for k, v in poly.items()
                   if "features table" in k]
            self.assertTrue(gap and gap[0]["status"] == "not recorded")
        finally:
            tmp.cleanup()

    def test_library_sections_are_attributed_and_librarian_logs(self):
        tmp, farm, p, now = make(True)
        try:
            from agent_farm.hive import ensure_schema
            ensure_schema(farm)
            p.evaluate([cand()], now)
            record_learning_review(farm, now, force=True)
            lib = library_view(farm, now)
            self.assertTrue(lib["entries"] >= 1)
            for s in lib["sections"]:
                self.assertTrue(s["attribution"])
                self.assertEqual(s["version_ts"], lib["review_ts"])
                self.assertIn(s["lane"], ("kalshi", "polymarket",
                                          "coins", "shared"))
            self.assertTrue(lib["packets"])
            report = run_librarian(farm, now)
            self.assertIn("Library:", report["plain"])
            self.assertEqual(report["entries"], lib["entries"])
            jobs = farm.q("SELECT * FROM hive_jobs WHERE "
                          "lead='librarian'")
            self.assertTrue(jobs)
            workers = farm.q("SELECT * FROM hive_workers WHERE "
                             "job_id=?", (jobs[-1]["id"],))
            self.assertEqual(len(workers), 5)
            logs = farm.q("SELECT * FROM brain_library_log")
            self.assertEqual(len(logs), 1)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
