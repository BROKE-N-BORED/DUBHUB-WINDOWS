"""Real-loop tests: sample files, mock model server, real file work."""
import csv
import json
import os
import sys
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import tempfile

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import (Coordinator, Farm, OllamaClient, OllamaError,
                             approve, detect_lane, plan_request, ram_status)

def _real_wav(path, hz=8000):
    import struct, wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(hz)
        w.writeframes(b"".join(struct.pack("<h", 8000 if i % 2 else -8000)
                                for i in range(hz // 2)))
    return path.read_bytes()


def _real_als(path):
    import gzip
    path.write_bytes(gzip.compress(
        b'<?xml version="1.0"?><Ableton><LiveSet><Tempo>'
        b'<Manual Value="128"/></Tempo></LiveSet></Ableton>'))


def _real_midi(path):
    track = b"\x00\xff\x51\x03\x07\xa1\x20\x00\xff\x2f\x00"
    path.write_bytes(b"MThd" + (6).to_bytes(4, "big") + b"\x00\x01\x00\x01\x01\xe0"
                     + b"MTrk" + len(track).to_bytes(4, "big") + track)




class MockOllama(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        self._json({"models": [{"name": "small:2b"}, {"name": "coder:1.5b"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._json({"message": {"content": "Plain draft from the local model."}})


class FarmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.data, self.source, self.out = root/"data", root/"templates", root/"out"
        (self.source/"kits").mkdir(parents=True)
        _real_als(self.source/"song-template.als")
        _wav = _real_wav(self.source/"kits"/"drums.wav")
        _real_midi(self.source/"kits"/"bass.mid")
        (self.source/"copy-of-drums.wav").write_bytes(_wav)  # dupe
        (self.source/"empty.wav").write_bytes(b"")
        self.farm = Farm(self.data)

    def tearDown(self):
        self.farm.db.close(); self.tmp.cleanup()


class TestRealMoneyLoop(FarmCase):
    def test_templates_end_to_end_and_persistence(self):
        server = HTTPServer(("127.0.0.1", 0), MockOllama)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        client = OllamaClient("http://127.0.0.1:%d" % server.server_address[1])
        self.assertEqual(client.list_models(), ["coder:1.5b", "small:2b"])
        result = Coordinator(self.farm, client, "small:2b").submit(
            "get my templates ready to sell", self.source, self.out)
        server.shutdown()
        self.assertEqual([t["status"] for t in result["tasks"]], ["done"] * 4)
        out = Path(result["out_dir"])
        z = out / "template-pack.zip"
        self.assertTrue(z.is_file())
        with zipfile.ZipFile(z) as zz:
            names = zz.namelist()
            self.assertIsNone(zz.testzip())
            self.assertIn("files/song-template.als", names)
            self.assertIn("files/kits/drums.wav", names)
            self.assertNotIn("files/copy-of-drums.wav", names)  # dupe out
            self.assertNotIn("files/empty.wav", names)
            self.assertEqual(zz.read("files/kits/drums.wav"), (self.source/"kits"/"drums.wav").read_bytes())
            for i in zz.infolist():
                self.assertIn(i.external_attr >> 16, (0o100755, 0o100644))
        self.assertTrue((self.source/"kits"/"drums.wav").exists())  # copied
        for rel in ("inventory.csv", "catalog.csv", "template-pack/README.md",
                    "template-pack/LICENSE.txt", "listing/listing.txt",
                    "listing/pricing.csv", "listing/checklist.md",
                    "listing/NEXT-STEP.txt"):
            self.assertTrue((out/rel).is_file(), rel)
        self.assertTrue(list((out/"agent-notes").glob("*.md")))  # model ran
        item = self.farm.one("SELECT * FROM money_items WHERE name='Templates'")
        self.assertEqual(item["status"], "draft")  # no title/price/licence yet
        self.assertEqual(item["price"], "")  # never invented
        self.assertTrue(self.farm.q(
            "SELECT * FROM approvals WHERE kind='outward' AND status='waiting'"))
        main = self.farm.q("SELECT text FROM messages WHERE chat_id=?",
                           (self.farm.main_chat_id(),))
        self.assertIn("Done: 4 of 4", main[-1]["text"])
        # restart: everything persists
        self.farm.db.close()
        self.farm = Farm(self.data)
        self.assertEqual(len(self.farm.q("SELECT * FROM tasks WHERE status='done'")), 4)
        self.assertIsNotNone(self.farm.one(
            "SELECT * FROM money_items WHERE name='Templates'"))

    def test_no_model_still_works(self):
        r = Coordinator(self.farm).submit(
            "get my templates ready to sell", self.source, self.out)
        self.assertTrue(all(t["status"] == "done" for t in r["tasks"]))

    def test_services_leads_are_real_or_none(self):
        r = Coordinator(self.farm).submit(
            "set up studio services for businesses", self.source, self.out)
        self.assertIn("No leads invented", r["summary"])
        with open(self.source/"leads.csv", "w", newline="") as f:
            w = csv.writer(f); w.writerow(["business", "contact", "what they need"])
            w.writerow(["Real Shop", "shop@example.com", "a booking program"])
        r = Coordinator(self.farm).submit(
            "studio services outreach", self.source, self.out)
        drafts = list(Path(r["out_dir"]).glob("outreach/draft-*.txt"))
        self.assertEqual(len(drafts), 1)
        self.assertIn("DRAFT. Not sent.", drafts[0].read_text())

    def test_funding_rule_and_income(self):
        Coordinator(self.farm).submit(
            "update the grants and funding tracker", self.source, self.out)
        # No seeded funding rows (2026-12-16 audit): unverified funders
        # are never shown as work waiting.
        self.assertEqual(self.farm.q("SELECT * FROM money_items "
                                     "WHERE lane='funding'"), [])
        self.assertEqual(self.farm.income_total(), 0)
        self.farm.record_income("templates", 25, "first sale, recorded by Joshua")
        self.assertEqual(self.farm.income_total(), 25)

    def test_release_and_page(self):
        (self.source/"README.md").write_text("# App\n")
        r = Coordinator(self.farm).submit(
            "make a release pack for this product", self.source, self.out)
        out = Path(r["out_dir"])
        self.assertIn("missing", (out/"release-checklist.md").read_text().lower()
                      + r["summary"].lower())
        self.assertTrue((out/"product-page.html").is_file())

    def test_shell_waits_for_his_click(self):
        r = Coordinator(self.farm).submit(
            "run command: echo farm-ok", self.source, self.out)
        self.assertIn("waiting for your click", r["summary"])
        a = self.farm.one("SELECT * FROM approvals WHERE kind='shell'")
        done = approve(self.farm, a["id"], self.source, self.out, confirmed=True)
        self.assertIn("farm-ok", done["result"])

    def test_promote_search_and_new_base(self):
        agent = self.farm.one("SELECT * FROM agents ORDER BY id")
        bid = self.farm.promote_agent(agent["id"])
        self.assertEqual(self.farm.one("SELECT base_id FROM agents WHERE id=?",
                                       (agent["id"],))["base_id"], bid)
        r = Coordinator(self.farm).submit(
            "sort out the workshop notes", self.source, self.out)
        self.assertIn("Production Spot", r["base"]["name"])
        self.assertTrue(self.farm.search("workshop"))

    def test_planner_and_ram_and_down_ollama(self):
        self.assertEqual(detect_lane("sell my templates"), "templates")
        self.assertEqual(detect_lane("I need money"), "templates")
        lane, plan = plan_request("something general")
        self.assertEqual(len(plan), 3)
        self.assertIn("Memory:", ram_status()["text"])
        with self.assertRaises(OllamaError):
            OllamaClient("http://127.0.0.1:9").list_models()

    def test_seeded_hive(self):
        lanes = {b["lane"] for b in self.farm.q("SELECT lane FROM bases")}
        self.assertFalse(lanes & {"templates", "services", "products",
                                  "funding", "games", "content"})
        self.assertTrue(self.farm.q("SELECT * FROM agents"))
        self.assertEqual(self.farm.get_setting("concurrency", "1"), "1")


@unittest.skipUnless(os.environ.get("AGENT_FARM_QT_TESTS") == "1", "Qt env")
class TestWindow(unittest.TestCase):
    def test_window_tree_no_default_model_and_labels(self):
        from PySide6.QtWidgets import QApplication, QPushButton, QTabWidget
        app = QApplication.instance() or QApplication([])
        from agent_farm.app import STYLE, Window
        app.setStyleSheet(STYLE)
        with tempfile.TemporaryDirectory() as tmp:
            w = Window(Farm(Path(tmp)/"data"))
            w.resize(1366, 768); w.show(); app.processEvents()
            self.assertEqual(w.model_box.currentIndex(), -1)  # select nothing
            main = w.tree.topLevelItem(0)
            self.assertIn("MAIN BASE", main.text(0))
            self.assertGreaterEqual(main.childCount(), 6)  # bases under it
            self.assertGreater(main.child(0).childCount(), 1)  # drones/chats
            tabs = w.findChild(QTabWidget)
            self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                             ["Start Here", "Main Chat", "Trading Base", "Polymarket",
                              "Creep Board", "Money Board",
                              "Approvals", "Search", "Settings"])
            for b in w.findChildren(QPushButton):
                self.assertNotIn("&", b.text())
            self.assertLessEqual(w.width(), 1366)
            # The 3D hive carries the real bases and rests when idle.
            self.assertEqual(len(w.hive.bases), main.childCount())
            self.assertFalse(w.hive._timer.isActive())
            self.assertFalse(w.hive_mini._timer.isActive())
            w.close()


if __name__ == "__main__":
    unittest.main()
