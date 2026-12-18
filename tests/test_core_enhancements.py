"""Core enhancements: safe questions, backup, stop state and packs."""
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm.core import (Coordinator, Farm, Tools, approve,
                             classify_request, plan_request, scan_files,
                             verify_template_listing)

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




class CoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.source = self.root / "templates"
        self.out = self.root / "out"
        (self.source / "kits").mkdir(parents=True)
        _real_als(self.source / "song-template.als")
        _wav = _real_wav(self.source / "kits" / "drums.wav")
        _real_midi(self.source / "kits" / "bass.mid")
        (self.source / "copy-of-drums.wav").write_bytes(_wav)
        (self.source / "notes.md").write_text("not part of the pack\n")
        (self.source / "art.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)
        (self.source / ".env").write_text("SECRET=never\n")
        (self.source / "api_token.txt").write_text("never\n")
        (self.source / "credentials.json").write_text("{}\n")
        (self.source / "private.key").write_text("never\n")
        (self.source / "secret.txt").write_text("never\n")
        (self.source / ".hidden.wav").write_bytes(b"hidden")
        (self.source / ".hidden").mkdir()
        (self.source / ".hidden" / "inside.wav").write_bytes(b"hidden")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "linked.wav").write_bytes(b"outside")
        (self.source / "linked.wav").symlink_to(outside / "linked.wav")
        (self.source / "linked-folder").symlink_to(
            outside, target_is_directory=True)
        with zipfile.ZipFile(self.source / "old-pack.zip", "w") as archive:
            archive.writestr("song.wav", b"song")
            archive.writestr(".env", b"never")
        self.farm = Farm(self.data)

    def tearDown(self):
        self.farm.close()
        self.tmp.cleanup()

    def counts(self):
        tables = ("runs", "tasks", "approvals", "bases", "kalshi_paper",
                  "kalshi_paper_orders", "kalshi_snapshots",
                  "dynamic_picks", "spot_scans", "spot_campaigns",
                  "arb_scans")
        return {table: self.farm.one(
            "SELECT COUNT(*) c FROM %s" % table)["c"] for table in tables}


class TestSafeRouting(CoreCase):
    def test_classification_and_planner(self):
        for request in (
                "what is the hive doing?", "show templates", "list coins",
                "help", "trading status", "backup?", "export status",
                "can you scan coins", "why did we lose",
                "how much real income?", "is it running"):
            self.assertEqual(classify_request(request), "read_only", request)
            self.assertEqual(plan_request(request), (None, []), request)
        self.assertEqual(classify_request("backup to /tmp/farm.zip"),
                         "backup")
        self.assertEqual(classify_request("export everything to /tmp/x.zip"),
                         "backup")
        self.assertEqual(classify_request("stop everything"), "stop")
        self.assertEqual(classify_request("resume everything"), "resume")
        self.assertEqual(classify_request("get my templates ready to sell"),
                         "action")
        self.assertEqual(plan_request("backup to /tmp/farm.zip"), (None, []))

    def test_questions_never_trade_scan_or_start_work(self):
        self.farm.record_income("templates", 25, "real sale")
        self.farm.upsert_money("templates", "Template Pack", "ready")
        before = self.counts()
        coord = Coordinator(self.farm)
        messages = self.farm.one("SELECT COUNT(*) c FROM messages")["c"]
        direct = coord.answer_read_only("what is the hive doing?")
        self.assertIn("separate from production money", direct)
        self.assertEqual(self.farm.one(
            "SELECT COUNT(*) c FROM messages")["c"], messages)

        for request in (
                "what is the hive doing?", "show templates", "list coins",
                "help", "trading status", "backup?", "export status",
                "can you scan coins?", "what paper trades are open?",
                "how much real income?", "list approvals", "show tasks"):
            result = coord.submit(request, self.source, self.out)
            self.assertTrue(result["read_only"], request)
            self.assertEqual(result["tasks"], [], request)
            self.assertIsNone(result["run_id"], request)
        self.assertEqual(self.counts(), before)
        self.assertFalse(self.out.exists())

    def test_explicit_folder_and_backup_routing(self):
        coord = Coordinator(self.farm)
        for source in ("", None, self.root / "missing"):
            result = coord.submit("get my templates ready to sell",
                                  source, self.out)
            self.assertTrue(result["needs_folder"])
            self.assertEqual(result["tasks"], [])
        self.assertEqual(self.counts()["runs"], 0)
        self.assertFalse(self.out.exists())

        result = coord.submit("backup", self.source, self.out)
        self.assertTrue(result["needs_path"])
        ambiguous = self.root / "templates.zip"
        result = coord.submit("export templates to %s" % ambiguous,
                              self.source, self.out)
        self.assertTrue(result["needs_path"])
        self.assertFalse(ambiguous.exists())

        backup = self.root / "my farm backup.zip"
        result = coord.submit("backup to %s" % backup,
                              self.source, self.out)
        self.assertTrue(backup.is_file())
        self.assertTrue(result["backup"]["verified"])
        self.assertEqual(self.counts()["runs"], 0)
        self.assertEqual(self.counts()["tasks"], 0)
        self.assertFalse(self.out.exists())

        result = coord.submit("restore from %s" % backup,
                              self.source, self.out)
        self.assertEqual(result["kind"], "restore")
        self.assertIn("Nothing was restored from chat", result["summary"])


class TestDatabaseAndMoney(CoreCase):
    def test_wal_integrity_startup_and_recovery(self):
        status = self.farm.database_status(check=True)
        self.assertEqual(status["journal_mode"], "wal")
        self.assertEqual(status["busy_timeout"], 15000)
        self.assertTrue(status["integrity"]["ok"])
        self.assertGreater(status["startup_seconds"], 0)
        self.assertTrue({"database", "trading", "spot", "seed", "total"}
                        <= set(status["startup_timings"]))
        self.assertTrue(self.farm.check_integrity()["ok"])

        self.farm.record_income("templates", 25, "real sale")
        destination = self.root / "recovered.db"
        recovered = self.farm.recover_database(destination)
        self.assertTrue(recovered["ok"])
        self.assertEqual(recovered["method"], "sqlite_backup")
        db = sqlite3.connect(destination)
        try:
            self.assertEqual(db.execute(
                "SELECT amount FROM income").fetchone()[0], 25)
        finally:
            db.close()
        self.assertEqual(self.farm.income_total(), 25)  # live farm untouched
        with self.assertRaises(ValueError):
            self.farm.recover_database(destination)

    def test_income_undo_and_correct(self):
        first = self.farm.record_income("templates", 25, "first")
        second = self.farm.record_income("services", 40, "second")
        corrected = self.farm.correct_income(first, 30, "corrected")
        self.assertEqual((corrected["amount"], corrected["note"],
                          corrected["income_total"]),
                         (30, "corrected", 70))
        corrected = self.farm.correct_income(first, 31)
        self.assertEqual(corrected["note"], "corrected")
        undone = self.farm.undo_last_income()
        self.assertEqual((undone["id"], undone["income_total"]), (second, 31))
        self.assertEqual(self.farm.undo_last_income()["id"], first)
        self.assertIsNone(self.farm.undo_last_income())
        with self.assertRaises(ValueError):
            self.farm.correct_income(999, 1)
        with self.assertRaises(ValueError):
            self.farm.record_income("templates", float("nan"))

    def test_emergency_stop_preserves_watching_switches(self):
        for key in ("trading_recording", "trading_auto",
                    "spot_continuous", "dyn_enabled"):
            self.farm.set_setting(key, "1")
        self.farm.set_setting("trading_stopped", "0")
        pending = self.farm.ex(
            "INSERT INTO kalshi_paper_orders(book,ticker,side,requested,"
            "decision_ts,state) VALUES('paper','T','yes',1,1,'pending')")
        state = self.farm.stop_all("test stop")
        self.assertTrue(state["stopped"])
        self.assertTrue(state["new_trades_stopped"])
        self.assertTrue(state["recording"])
        self.assertFalse(state["trading_auto"])  # remembered for Resume
        self.assertTrue(state["coins_continuous"])
        self.assertTrue(state["dynamic_picks"])
        self.assertTrue(self.farm.cancel_flag.is_set())
        self.assertEqual(self.farm.one(
            "SELECT state FROM kalshi_paper_orders WHERE id=?",
            (pending,))["state"], "no_fill")
        self.farm.stop_all("again")  # does not lose the old gate

        coord = Coordinator(self.farm)
        result = coord.submit("get my templates ready to sell",
                              self.source, self.out)
        self.assertEqual(result["kind"], "stopped")
        self.assertEqual(self.counts()["tasks"], 0)
        self.assertFalse(self.out.exists())
        self.assertTrue(coord.submit(
            "what is happening?", self.source, self.out)["read_only"])

        state = self.farm.resume_all()
        self.assertFalse(state["stopped"])
        self.assertFalse(state["new_trades_stopped"])
        self.assertTrue(state["trading_auto"])
        self.assertTrue(state["recording"])

        self.farm.set_setting("trading_stopped", "1")
        self.farm.stop_all()
        self.assertTrue(self.farm.resume_all()["new_trades_stopped"])


class TestBackupRestore(CoreCase):
    def test_verified_backup_and_restore_without_secrets(self):
        self.farm.record_income("templates", 25, "real sale")
        self.farm.set_setting("normal_setting", "keep me")
        self.farm.set_setting("api_token", "never-in-backup")
        self.farm.set_setting("trading_recording", "1")
        self.farm.set_setting("trading_stopped", "0")
        (self.data / "memory" / "custom.md").write_text("original\n")
        (self.data / "files").mkdir()
        (self.data / "files" / "note.txt").write_text("note\n")
        (self.data / ".env").write_text("never\n")
        (self.data / "api_token.txt").write_text("never\n")
        (self.data / "credentials.json").write_text("{}\n")
        (self.data / ".hidden.txt").write_text("never\n")
        (self.data / "agent-farm.log").write_text("log\n")
        (self.data / "recording-poll.lock").write_text("lock\n")
        (self.data / "backups").mkdir()
        (self.data / "backups" / "old.zip").write_bytes(b"old")
        (self.data / "linked.txt").symlink_to(self.source / "notes.md")

        backup = self.root / "farm-backup.zip"
        result = self.farm.backup_to(backup)
        self.assertTrue(result["verified"])
        with zipfile.ZipFile(backup) as archive:
            names = archive.namelist()
            self.assertIn("manifest.json", names)
            self.assertIn("database/agent-farm.db", names)
            self.assertIn("data/memory/custom.md", names)
            self.assertIn("data/files/note.txt", names)
            joined = "\n".join(names).lower()
            for banned in (".env", "token", "credentials", ".hidden",
                           ".log", ".lock", "backups/", "linked"):
                self.assertNotIn(banned, joined)
            manifest = json.loads(archive.read("manifest.json"))
            for entry in manifest["entries"]:
                body = archive.read(entry["path"])
                self.assertEqual(entry["bytes"], len(body))
                self.assertEqual(entry["sha256"],
                                 hashlib.sha256(body).hexdigest())
            snapshot = self.root / "snapshot.db"
            snapshot.write_bytes(archive.read("database/agent-farm.db"))
        db = sqlite3.connect(snapshot)
        try:
            settings = dict(db.execute("SELECT key,value FROM settings"))
        finally:
            db.close()
        self.assertEqual(settings["normal_setting"], "keep me")
        self.assertNotIn("api_token", settings)

        self.farm.record_income("services", 100, "after backup")
        self.farm.set_setting("normal_setting", "changed")
        (self.data / "memory" / "custom.md").write_text("changed\n")
        (self.data / "files" / "extra.txt").write_text("extra\n")
        restored = self.farm.restore_from(backup)
        self.assertTrue(restored["stopped"])
        self.assertTrue(Path(restored["safety_backup"]).is_file())
        self.assertTrue(self.farm.verify_backup(
            restored["safety_backup"])["ok"])
        self.assertEqual(self.farm.income_total(), 25)
        self.assertEqual(self.farm.get_setting("normal_setting"), "keep me")
        self.assertEqual((self.data / "memory" / "custom.md").read_text(),
                         "original\n")
        self.assertFalse((self.data / "files" / "extra.txt").exists())
        self.assertTrue((self.data / ".env").exists())  # local excluded file
        state = self.farm.stop_state()
        self.assertTrue(state["stopped"])
        self.assertTrue(state["recording"])
        self.assertFalse(self.farm.resume_all()["new_trades_stopped"])

        tampered = self.root / "tampered.zip"
        with zipfile.ZipFile(backup) as source, zipfile.ZipFile(
                tampered, "w", zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                body = source.read(name)
                if name == "data/files/note.txt":
                    body = b"tampered\n"
                target.writestr(name, body)
        with self.assertRaisesRegex(ValueError, "hash check"):
            self.farm.verify_backup(tampered)


class TestTemplatePack(CoreCase):
    def test_scan_pack_listing_and_approval_are_one_product(self):
        scanned = {row["rel"] for row in scan_files(self.source)}
        self.assertEqual(scanned, {
            "song-template.als", "kits/drums.wav", "kits/bass.mid",
            "copy-of-drums.wav", "notes.md", "art.png"})

        self.farm.set_setting("template_pack_version", "2.1.0")
        self.farm.set_template_product(
            self.source, title="My Pack", price="25",
            licence="use-in-your-music")
        self.farm.set_setting("concurrency", "4")
        result = Coordinator(self.farm).submit(
            "get my templates ready to sell", self.source, self.out)
        self.assertEqual([task["status"] for task in result["tasks"]],
                         ["done"] * 4)
        out = Path(result["out_dir"])
        with zipfile.ZipFile(out / "template-pack.zip") as archive:
            names = set(archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
        expected_files = {"files/song-template.als", "files/kits/drums.wav",
                          "files/kits/bass.mid"}
        self.assertEqual({item["path"] for item in manifest["files"]},
                         expected_files)
        self.assertEqual(names, expected_files | {
            "README.md", "LICENSE.txt", "contents.csv", "manifest.json",
            "cover.svg", "cover.png", "preview.txt"})
        self.assertEqual(manifest["version"], "2.1.0")
        self.assertEqual(manifest["file_count"], 3)

        listing = out / "listing"
        storefront = json.loads((listing / "storefront.json").read_text())
        approval = json.loads((listing / "approval.json").read_text())
        self.assertEqual(storefront["files"], manifest["files"])
        self.assertEqual(storefront["version"], "2.1.0")
        self.assertEqual(storefront["price"], "25.00")
        self.assertEqual(storefront["cover"], "cover.png")
        self.assertEqual(storefront["previews"],
                         ["preview.svg", "preview.txt", "preview.wav"])
        self.assertTrue(storefront["approval_required"])
        self.assertEqual(approval["content_sha256"],
                         manifest["content_sha256"])
        self.assertIn("<svg", (listing / "cover.svg").read_text())
        self.assertIn("2.1.0", (listing / "cover.svg").read_text())
        self.assertIn("<svg", (listing / "preview.svg").read_text())
        for item in manifest["files"]:
            self.assertIn(item["path"],
                          (listing / "listing.txt").read_text())
            self.assertIn(item["path"],
                          (listing / "preview.txt").read_text())
        self.assertTrue(verify_template_listing(listing)["ok"])

        row = self.farm.one("SELECT * FROM approvals WHERE id=?",
                            (approval["approval_id"],))
        self.assertEqual(row["status"], "waiting")
        approved = approve(self.farm, row["id"], self.source, self.out)
        self.assertEqual(approved["status"], "approved")
        self.assertIn("zip hashes checked", approved["result"])

    def test_mismatched_listing_stays_waiting(self):
        out = self.root / "direct"
        tools = Tools(self.farm, "templates", self.source, out, "templates")
        tools.package_templates()
        tools.listing_pack()
        listing = out / "listing"
        storefront = json.loads((listing / "storefront.json").read_text())
        storefront["file_count"] = 999
        (listing / "storefront.json").write_text(json.dumps(storefront))
        approval = json.loads((listing / "approval.json").read_text())
        self.assertFalse(verify_template_listing(listing)["ok"])
        row = approve(self.farm, approval["approval_id"],
                      self.source, self.out)
        self.assertEqual(row["status"], "waiting")
        self.assertIn("Not approved", row["result"])


if __name__ == "__main__":
    unittest.main()
