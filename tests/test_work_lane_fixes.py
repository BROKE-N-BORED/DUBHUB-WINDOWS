"""2026-12-15 evening work-lane audit: every finding, offline."""
import gzip
import json
import struct
import sys
import tempfile
import time
import unittest
import wave
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm.core import (Coordinator, Farm, Tools, approve,
                             approval_confirmation, capped_workers,
                             check_music_file, is_secret_name, plain_age,
                             reject_approval, template_selection,
                             verify_template_listing)


def make_wav(path, hz=8000, silent=False):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(hz)
        w.writeframes(b"\x00\x00" * (hz // 2) if silent else b"".join(
            struct.pack("<h", 8000 if i % 2 else -8000)
            for i in range(hz // 2)))
    return path


def make_als(path):
    path.write_bytes(gzip.compress(
        b'<?xml version="1.0"?><Ableton><LiveSet><Tempo>'
        b'<Manual Value="128"/></Tempo></LiveSet></Ableton>'))


def make_midi(path):
    track = b"\x00\xff\x51\x03\x07\xa1\x20\x00\xff\x2f\x00"
    path.write_bytes(b"MThd" + (6).to_bytes(4, "big")
                     + b"\x00\x01\x00\x01\x01\xe0" + b"MTrk"
                     + len(track).to_bytes(4, "big") + track)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data, self.source, self.out = (self.root / "data",
                                            self.root / "pack-one",
                                            self.root / "out")
        self.source.mkdir(parents=True)
        self.farm = Farm(self.data)
        qualify_test_strategies(self.farm)  # test proof fixture

    def tearDown(self):
        self.farm.close(); self.tmp.cleanup()


class TestRealFiles(Case):
    def test_audit_sample_cannot_pass(self):
        (self.source / "song.als").write_bytes(b"fake text bytes")
        make_wav(self.source / "silent.wav", silent=True)
        make_wav(self.source / "mysecret.wav")
        make_wav(self.source / "password123.wav")
        make_wav(self.source / "kick.wav")
        with zipfile.ZipFile(self.source / "bonus.zip", "w") as z:
            z.writestr("inner.wav", b"not audio")
        (self.source / "notes.txt").write_text(
            "api_key = abcdefghijklmnop\n")
        (self.source / "project.flp").write_bytes(
            b"FLhd" + b"\x00" * 10 + b"FLdt" + b"\x00" * 20)
        data = template_selection(self.source)
        included = {e["rel"] for e in data["included"]}
        self.assertEqual(included, {"kick.wav", "project.flp"})
        reasons = {e["rel"]: e["reason"] for e in data["left_out"]}
        self.assertIn("not a real Ableton", reasons["song.als"])
        self.assertIn("silent", reasons["silent.wav"])
        self.assertIn("nested zip", reasons["bonus.zip"])
        self.assertIn("key-shaped", reasons["notes.txt"])
        self.assertTrue(is_secret_name("mysecret.wav"))
        self.assertTrue(is_secret_name("password123.wav"))
        self.assertFalse(check_music_file(self.source / "song.als")["ok"])

    def test_bpm_and_checklist(self):
        make_als(self.source / "a.als"); make_midi(self.source / "b.mid")
        (self.source / "readme.txt").write_text("hello buyers\n")
        data = self.farm.template_checklist(self.source)
        checks = {e["rel"]: e["check"] for e in data["files"]}
        self.assertEqual(checks["a.als"]["bpm"], 128)
        self.assertEqual(checks["b.mid"]["bpm"], 120)
        self.assertEqual(data["needs"], ["title", "price", "licence"])
        self.farm.set_template_product(self.source,
                                       include=["readme.txt"])
        data = self.farm.template_checklist(self.source)
        self.assertIn("readme.txt", {e["rel"] for e in data["included"]})


class TestProductFlow(Case):
    def test_draft_rerun_version_supersede_and_ready(self):
        make_wav(self.source / "kick.wav")
        coord = Coordinator(self.farm)
        r1 = coord.submit("get my templates ready to sell",
                          self.source, self.out)
        out1 = Path(r1["out_dir"])
        item = self.farm.one("SELECT * FROM money_items WHERE "
                             "lane='templates'")
        self.assertEqual(item["status"], "draft")
        self.assertIn("DRAFT", (out1 / "template-pack" /
                                "LICENSE.txt").read_text())
        self.assertNotIn("Joshua:", (out1 / "template-pack" /
                                     "LICENSE.txt").read_text())
        self.assertFalse(verify_template_listing(out1 / "listing")["ok"])
        folders = set(self.out.iterdir())
        r2 = coord.submit("get my templates ready to sell",
                          self.source, self.out)
        self.assertTrue(r2.get("unchanged"))
        self.assertEqual(set(self.out.iterdir()), folders)
        self.assertEqual(len(self.farm.q(
            "SELECT * FROM approvals WHERE kind='outward'")), 1)
        # choices, then a changed pack: version moves, old superseded
        self.farm.set_template_product(
            self.source, title="Pack One", price="25",
            licence="use-in-your-music")
        make_midi(self.source / "bass.mid")
        r3 = coord.submit("get my templates ready to sell",
                          self.source, self.out)
        out3 = Path(r3["out_dir"])
        manifest = json.loads((out3 / "template-pack" /
                               "manifest.json").read_text())
        self.assertEqual(manifest["version"], "1.0.1")
        self.assertEqual(manifest["title"], "Pack One")
        statuses = [a["status"] for a in self.farm.q(
            "SELECT * FROM approvals WHERE kind='outward' ORDER BY id")]
        self.assertEqual(statuses, ["superseded", "waiting"])
        self.assertTrue((out3 / "listing" / "cover.png").read_bytes()
                        .startswith(b"\x89PNG"))
        self.assertTrue((out3 / "listing" / "preview.wav").is_file())
        self.assertTrue(verify_template_listing(out3 / "listing")["ok"])
        self.assertEqual(self.farm.one(
            "SELECT * FROM money_items WHERE lane='templates'")["status"],
            "ready to sell")

    def test_two_products_do_not_collide(self):
        make_wav(self.source / "kick.wav")
        other = self.root / "second" / "pack-one"; other.mkdir(parents=True)
        make_wav(other / "kick.wav", hz=16000)
        for src in (self.source, other):
            Tools(self.farm, "t", src,
                  self.root / ("o-" + src.parent.name),
                  "templates").package_templates()
        names = {r["name"] for r in self.farm.q(
            "SELECT * FROM money_items WHERE lane='templates'")}
        self.assertEqual(len(names), 2)

    def test_leads_symlink_and_blank_service_copy(self):
        outside = self.root / "leads.csv"
        outside.write_text("business,contact\nX,x@example.com\n")
        (self.source / "leads.csv").symlink_to(outside)
        tools = Tools(self.farm, "t", self.source, self.out, "services")
        _p, report = tools.outreach_drafts()
        self.assertIn("No leads invented", report)
        path, _r = tools.service_sheet()
        text = Path(path).read_text()
        self.assertNotIn("finished", text.lower().replace(
            "none is described here as finished", ""))
        self.assertIn("blank", text)


class TestMoney(Case):
    def test_reconcile_split_freshness_periods(self):
        now = time.time()
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                     "state,pnl,fee,outcome_ts) VALUES(?,?,?,?,?,?,?)",
                     (now, "kalshi-15m", "BTC", "settled", -20.31, 1.0, now))
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,state) "
                     "VALUES(?,?,?)", (now, "kalshi-15m", "refused"))
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,state) "
                     "VALUES(?,?,?)", (now, "kalshi-15m", "no_fill"))
        self.farm.ex("INSERT INTO kalshi_paper(entry_ts,exit_ts,pnl,"
                     "entry_fee,state) VALUES(?,?,?,?,?)",
                     (now, now, 1.82, 0.1, "settled"))
        # heartbeat bumped now, prices fetched 97 minutes ago
        self.farm.ex("INSERT INTO kalshi_snapshots(ticker,ts) VALUES(?,?)",
                     ("BTC", now - 97 * 60))
        self.farm.trading.heartbeat("kalshi-15m", "ok", "not due",
                                    now=now, ok=True)
        data = self.farm.money_board_data(now)
        lanes = {l["key"]: l for l in data["lanes"]}
        self.assertEqual(lanes["kalshi-15m"]["net"], -20.31)
        self.assertEqual(lanes["older-test"]["net"], 1.82)
        self.assertEqual(data["headline"]["fake_pnl"], -20.31)
        self.assertTrue(data["headline"]["reconciles"])
        self.assertEqual(lanes["kalshi-15m"]["skipped_safety"], 1)
        self.assertEqual(lanes["kalshi-15m"]["could_not_buy"], 1)
        self.assertIn("97 minutes", lanes["kalshi-15m"]["freshness"])
        self.assertEqual(lanes["kalshi-15m"]["periods"]["today"], -20.31)
        self.assertIn("finished trades only",
                      lanes["kalshi-15m"]["fees_note"])
        for key in ("services", "products", "games", "funding"):
            self.assertNotIn(key, lanes)
        self.assertEqual(data["headline"]["needs_you"],
                         sum(l["needs_you"] for l in data["lanes"]))
        self.assertEqual(plain_age(97 * 60), "97 minutes")
        self.assertEqual(plain_age(1), "1 second")

    def test_income_duplicate_edit_delete_refund_listed(self):
        first = self.farm.record_income_result("templates", 25, "sale")
        self.assertTrue(first["clear_fields"])
        self.assertIn("Saved $25.00", first["text"])
        again = self.farm.record_income_result("templates", 25, "sale")
        self.assertTrue(again["duplicate"])
        self.assertEqual(self.farm.income_total(), 25)
        row = first["row"]
        self.assertEqual(self.farm.income_form_data(row["id"])["amount"], 25)
        with self.assertRaises(ValueError):
            self.farm.record_income("templates", -5)
        with self.assertRaises(ValueError):
            self.farm.record_income("templtaes", 5)
        self.farm.edit_income(row["id"], amount=30, lane="services",
                              day="2026-12-01", note="fixed")
        self.assertEqual(self.farm.income_total(), 30)
        self.assertFalse(self.farm.delete_income(row["id"])["ok"])
        self.assertTrue(self.farm.delete_income(row["id"],
                                                confirm=True)["ok"])
        self.assertGreaterEqual(len(self.farm.income_audit_rows()), 3)
        # No seeded funding rows any more (2026-12-16 audit); the
        # user adding one is the only way it exists.
        self.assertIsNone(self.farm.one(
            "SELECT * FROM money_items WHERE lane='funding'"))
        fid = self.farm.upsert_money("funding", "Mine", "draft")
        funding = self.farm.one("SELECT * FROM money_items WHERE id=?",
                                (fid,))
        self.assertFalse(self.farm.mark_item_listed(
            funding["id"], confirm=True)["ok"])
        pid = self.farm.upsert_money("products", "Thing", "draft",
                                     blocked_on="price")
        self.assertTrue(self.farm.mark_item_listed(pid)
                        ["needs_confirmation"])
        self.farm.mark_item_listed(pid, confirm=True)
        back = self.farm.unmark_item_listed(pid)["row"]
        self.assertEqual((back["status"], back["blocked_on"]),
                         ("draft", "price"))


class TestActivityApprovals(Case):
    def test_activity_retry_stop_and_caps(self):
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,symbol,"
                     "state) VALUES(?,?,?,?)",
                     (time.time(), "coins", "BTC-USD", "refused"))
        data = self.farm.activity_data()
        self.assertEqual(data["picks"], 1)
        self.assertTrue(data["timeline"])
        self.assertIn("stopped", data["counts"])
        self.assertLessEqual(capped_workers(999, 8_000_000_000), 4)
        self.assertEqual(capped_workers(999, 1_000_000_000), 1)
        make_wav(self.source / "kick.wav")
        coord = Coordinator(self.farm)
        r = coord.submit("get my templates ready to sell",
                         self.source, self.out)
        listing = [t for t in r["tasks"] if t["tool"] == "listing_pack"][0]
        other = self.root / "elsewhere"; other.mkdir()
        retried = coord.retry_task(listing["id"], other, self.out)
        self.assertEqual(retried["status"], "done")
        self.assertFalse((Path(r["out_dir"]) / "listing" /
                          "listing").exists())
        self.farm.stop_all("test")
        refused = coord.retry_task(listing["id"], other, self.out)
        self.assertIn("Emergency Stop", refused["message"])
        self.farm.resume_all()
        self.assertIn("text", coord.stop_swarm())

    def test_approval_state_shell_archive_trash(self):
        aid = self.farm.ex(
            "INSERT INTO approvals(kind,detail,payload,created) "
            "VALUES('shell','run','echo hi',datetime('now'))")
        self.assertTrue(approve(self.farm, aid, self.source, self.out)
                        ["needs_confirmation"])
        self.assertIn("echo hi", approval_confirmation(
            self.farm, aid, self.source)["text"])
        done = approve(self.farm, aid, self.source, self.out,
                       confirmed=True)
        self.assertEqual(done["status"], "approved")
        self.assertFalse(reject_approval(self.farm, aid)["ok"])
        self.assertEqual(self.farm.one(
            "SELECT * FROM approvals WHERE id=?", (aid,))["status"],
            "approved")
        self.assertTrue(self.farm.archive_approval(aid)["ok"])
        self.assertEqual(self.farm.approvals_data("all"), [])
        for _ in range(2):
            target = self.source / "same.txt"; target.write_text("x")
            tid = self.farm.ex(
                "INSERT INTO approvals(kind,detail,payload,created) "
                "VALUES('destructive','trash',?,datetime('now'))",
                (str(target),))
            approve(self.farm, tid, self.source, self.out)
        self.assertEqual(len(list((self.out / "trash").iterdir())), 2)


class TestBackup(Case):
    def test_choices_output_progress_overwrite_restore_pending(self):
        make_wav(self.source / "kick.wav")
        Coordinator(self.farm).submit("get my templates ready to sell",
                                      self.source, self.out)
        (self.data / "ordinary-notes.txt").write_text(
            "password = hunter2hunter2\n")
        (self.data / "watcher-install.json").write_text("{}")
        self.farm.ex("INSERT INTO dynamic_picks(created,lane,state) "
                     "VALUES(?,?,?)", (time.time(), "coins", "pending"))
        steps = []
        backup = self.root / "b.zip"
        result = self.farm.backup_to(
            backup, include_output=True,
            progress=lambda a, b, t: steps.append(t))
        self.assertTrue(steps)
        self.assertIn("ordinary-notes.txt",
                      result["excluded_key_shaped_files"])
        self.assertIn("not encrypted", result["text"])
        with zipfile.ZipFile(backup) as z:
            names = z.namelist()
        self.assertTrue(any(n.startswith("output/") and
                            n.endswith("template-pack.zip") for n in names))
        self.assertFalse(any("watcher-install" in n for n in names))
        with self.assertRaises(ValueError):
            self.farm.backup_to(backup)
        self.assertTrue(self.farm.last_backup()["exists"])
        self.assertTrue(self.farm.list_backups(self.root))
        self.assertTrue(self.farm.verify_backup(backup)["ok"])
        self.assertIn("not encrypted",
                      self.farm.backup_choices()["privacy_warning"])
        restored = self.farm.restore_from(backup)
        self.assertEqual(restored["pending_cancelled"], 1)
        self.assertIn("cancelled", restored["text"])
        self.assertTrue(Path(restored["restored_output"]).is_dir())
        self.assertFalse(self.farm.automatic_backup_if_due()["ran"])


class TestInstallerBits(unittest.TestCase):
    def test_pin_quote_uninstall_nothing_preselected(self):
        sys.path.insert(0, str(Path(__file__).parent.parent))
        import installer, uninstaller
        self.assertIn("==", installer.TOOLKIT)
        self.assertIn("agent_farm.app", Path(
            installer.__file__).read_text())
        self.assertTrue(installer.desktop_quote(
            "/home/a b/run.py").startswith('"'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prefix" / "app").mkdir(parents=True)
            (root / "data").mkdir()
            out = uninstaller.perform_uninstall(
                [], prefix=str(root / "prefix"), home=str(root),
                data_dir=str(root / "data"))
            self.assertEqual(out["removed"], [])
            self.assertTrue((root / "data").exists())
            uninstaller.perform_uninstall(
                ["app"], prefix=str(root / "prefix"), home=str(root),
                data_dir=str(root / "data"))
            self.assertFalse((root / "prefix" / "app").exists())
            self.assertTrue((root / "data").exists())
        self.assertIn('"FALSE"', Path(uninstaller.__file__).read_text())


if __name__ == "__main__":
    unittest.main()
