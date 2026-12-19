"""Whole-class Windows-assumption guards (REPORT48 audit).

The strftime crash that shipped in v2.2.0 was one member of a
class: code written and tested on Linux, where the defaults are
forgiving, running on Windows, where they are not.  These tests
ban the classes the audit found, the same way
test_strftime_windows.py bans invalid format directives:

* text file IO without encoding= (cp1252 is the Windows default;
  market names and tracebacks carry characters it cannot write)
* subprocess text mode without errors= (OEM-codepage output can
  raise UnicodeDecodeError in the reader)
* %Z in a format string (Windows spells it "Eastern Standard
  Time"; saved text then cannot be parsed back)
* the watcher writing its pid file in the Linux form on Windows,
  and printing into pythonw's missing stdout
* blocking file locks that give up where flock waits
* restore replacing a database the watcher still has open
* schtasks state read from translated labels
* raw-path SQLite URIs, junction-following scans, phone-deck
  SO_REUSEADDR double-bind
"""
import ast
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
ROOT = Path(__file__).parent.parent


def _sources():
    for folder in ("agent_farm", "windows"):
        for path in sorted((ROOT / folder).glob("*.py")):
            yield path, ast.parse(path.read_text(encoding="utf-8"))


class EncodingGuardTests(unittest.TestCase):
    def test_text_io_always_names_its_encoding(self):
        offenders = []
        for path, tree in _sources():
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if isinstance(func, ast.Name) and func.id == "open":
                    name = "open"
                elif (isinstance(func, ast.Attribute)
                        and func.attr in ("read_text", "write_text")):
                    name = func.attr
                else:
                    continue
                if any(k.arg == "encoding" for k in node.keywords):
                    continue
                mode = ""
                if name == "open" and len(node.args) > 1 and isinstance(
                        node.args[1], ast.Constant):
                    mode = str(node.args[1].value)
                if "b" in mode:
                    continue
                offenders.append("%s:%d %s" % (path.name, node.lineno,
                                               name))
        self.assertEqual(offenders, [])

    def test_subprocess_text_mode_never_crashes_on_decode(self):
        offenders = []
        for path, tree in _sources():
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if not (isinstance(func, ast.Attribute)
                        and func.attr in ("run", "Popen",
                                          "check_output",
                                          "check_call", "call")):
                    continue
                kws = {k.arg: k.value for k in node.keywords}
                text = kws.get("text")
                if (isinstance(text, ast.Constant) and text.value
                        and "errors" not in kws
                        and "encoding" not in kws):
                    offenders.append("%s:%d" % (path.name,
                                                node.lineno))
        self.assertEqual(offenders, [])

    def test_no_percent_z_in_any_format(self):
        # %Z is Windows-legal but spells the zone long there.
        # timeutil.zone_abbrev is the one spelling, both systems.
        offenders = []
        for path, tree in _sources():
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("strftime", "strptime")):
                    for arg in node.args:
                        for sub in ast.walk(arg):
                            if (isinstance(sub, ast.Constant)
                                    and isinstance(sub.value, str)
                                    and "%Z" in sub.value):
                                offenders.append(
                                    "%s:%d %r" % (path.name,
                                                  node.lineno,
                                                  sub.value))
        self.assertEqual(offenders, [])


class ZoneWordTests(unittest.TestCase):
    def test_long_windows_zone_names_parse_back(self):
        from agent_farm.timeutil import parse_saved_time
        short = parse_saved_time("2026-12-18 18:00:00 EST")
        self.assertIsNotNone(short)
        self.assertEqual(
            parse_saved_time(
                "2026-12-18 18:00:00 Eastern Standard Time"), short)
        self.assertEqual(
            parse_saved_time(
                "2026-07-18 18:00:00 Eastern Daylight Time"),
            parse_saved_time("2026-07-18 18:00:00 EDT"))

    def test_zone_abbrev_shortens_long_names(self):
        from agent_farm import timeutil
        fake = types.SimpleNamespace(
            tzname=lambda: "Eastern Standard Time")
        self.assertEqual(timeutil.zone_abbrev(fake), "EST")
        fake = types.SimpleNamespace(
            tzname=lambda: "New Zealand Standard Time")
        self.assertEqual(timeutil.zone_abbrev(fake), "NZST")
        fake = types.SimpleNamespace(tzname=lambda: "EST")
        self.assertEqual(timeutil.zone_abbrev(fake), "EST")

    def test_saved_stamp_round_trips(self):
        from agent_farm.timeutil import parse_saved_time, saved_stamp
        ts = 1797636000.0
        self.assertAlmostEqual(parse_saved_time(saved_stamp(ts)), ts,
                               delta=1.0)


class WatcherWindowsTests(unittest.TestCase):
    def test_run_watcher_uses_platform_pid_writer(self):
        # The plain-integer write bypassed the Windows JSON form;
        # _watcher_pid then always answered None on Windows.
        src = (ROOT / "agent_farm" / "watcher.py").read_text(
            encoding="utf-8")
        body = src.split("def run_watcher", 1)[1]
        self.assertIn("_write_pid_file(data)", body)
        self.assertNotIn(
            '(data / "watcher.pid").write_text(str(os.getpid())',
            body)

    def test_none_streams_sink_to_watcher_log(self):
        # pythonw: sys.stdout is None and print() raises.
        from agent_farm import watcher
        data = Path(tempfile.mkdtemp())
        old_out, old_err = sys.stdout, sys.stderr
        try:
            sys.stdout = sys.stderr = None
            sink = watcher._sink_none_streams(data)
            self.assertIsNotNone(sink)
            print("watcher detail with an em dash — and · dot")
            sink.flush()
            sink.close()
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        text = (data / "watcher.log").read_text(encoding="utf-8")
        self.assertIn("em dash", text)

    def test_real_streams_are_left_alone(self):
        from agent_farm import watcher
        data = Path(tempfile.mkdtemp())
        self.assertIsNone(watcher._sink_none_streams(data))
        self.assertFalse((data / "watcher.log").exists())

    def test_schtasks_enabled_comes_from_xml_not_labels(self):
        from agent_farm import watcher
        xml = ("<Task><Settings><Enabled>true</Enabled>"
               "</Settings></Task>")

        def runner(args):
            if "/XML" in args:
                return 0, xml, ""
            # A non-English list: labels the old parser missed.
            return 0, "Status: Bereit\nGeplanter Taskstatus: "\
                      "Deaktiviert\n", ""
        state = watcher._schtasks_state(runner)
        self.assertTrue(state["enabled"])


class LockRetryTests(unittest.TestCase):
    def test_blocking_windows_lock_waits_like_flock(self):
        from agent_farm import platform_layer
        calls = []

        def locking(fd, mode, nbytes):
            calls.append(mode)
            if len(calls) < 4:
                raise OSError("locked")
        fake_msvcrt = types.SimpleNamespace(
            LK_NBLCK=2, LK_LOCK=1, LK_UNLCK=0, locking=locking)
        handle = types.SimpleNamespace(
            seek=lambda pos: None, fileno=lambda: 7)
        with mock.patch.object(platform_layer, "IS_WINDOWS", True), \
                mock.patch.dict(sys.modules,
                                {"msvcrt": fake_msvcrt}), \
                mock.patch.object(platform_layer.time, "sleep",
                                  lambda s: None):
            platform_layer.lock_handle(handle)  # must not raise
            with self.assertRaises(BlockingIOError):
                calls.clear()
                fake_msvcrt.locking = (
                    lambda fd, mode, n: (_ for _ in ()).throw(
                        OSError("locked")))
                platform_layer.lock_handle(handle, nonblocking=True)
        # non-blocking form raised instead of waiting


class RestoreGuardTests(unittest.TestCase):
    def test_restore_refuses_while_watcher_running(self):
        from agent_farm import watcher
        from agent_farm.core import Farm
        tmp = tempfile.mkdtemp()
        farm = Farm(Path(tmp) / "data")
        try:
            backup = Path(tmp) / "backup.zip"
            farm.backup_to(backup)
            before = farm.get_setting("trading_recording")
            with mock.patch.object(watcher, "_watcher_pid",
                                   lambda data: 424242):
                with self.assertRaises(ValueError) as caught:
                    farm.restore_from(backup)
            self.assertIn("background watcher is running",
                          str(caught.exception))
            self.assertEqual(farm.get_setting("trading_recording"),
                             before)
        finally:
            farm.db.close()


class MiscWindowsTests(unittest.TestCase):
    def test_sqlite_uri_paths_with_question_mark(self):
        from agent_farm import money, swarm
        folder = Path(tempfile.mkdtemp())
        db_path = folder / "odd?name.db"
        con = sqlite3.connect(str(db_path))
        con.execute("CREATE TABLE t (x)")
        con.commit()
        con.close()
        conn, close_it = money.connect(str(db_path))
        try:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM t").fetchone()[0],
                0)
        finally:
            if close_it:
                conn.close()
        self.assertTrue(swarm._database_ok(db_path))

    def test_is_link_covers_junctions(self):
        from agent_farm import platform_layer
        plain = Path(tempfile.mkdtemp()) / "plain"
        plain.mkdir()
        self.assertFalse(platform_layer.is_link(plain))
        with mock.patch.object(os.path, "isjunction",
                               lambda p: True, create=True):
            self.assertTrue(platform_layer.is_link(plain))

    def test_phone_deck_reuse_matches_platform(self):
        from agent_farm.phone_deck import _DeckServer
        self.assertEqual(_DeckServer.allow_reuse_address,
                         os.name != "nt")

    def test_slug_never_a_windows_reserved_name(self):
        from agent_farm.core import slug
        for word in ("Con", "PRN", "aux", "NUL", "com1", "LPT9"):
            self.assertNotIn(slug(word),
                             {"con", "prn", "aux", "nul", "com1",
                              "lpt9"})
        self.assertEqual(slug("Hello World!"), "hello-world")

    def test_ram_status_uses_platform_memory(self):
        from agent_farm import core
        with mock.patch.object(core, "memory_info",
                               lambda: (8_000_000_000,
                                        4_000_000_000)):
            out = core.ram_status()
        self.assertEqual(out["total"], 8_000_000_000)
        self.assertIn("4.0 GB free of 8.0 GB", out["text"])


class ArchivePathWindowsTests(unittest.TestCase):
    def test_illegal_and_reserved_components_refused(self):
        from agent_farm.core import _safe_archive_path
        for bad in ("data/CON.txt", "data/nul", "data/a:b",
                    "data/name:stream", "data/notes.",
                    "data/notes ", "data/a<b", "data/COM1.md",
                    "data/lpt9", "../x", "data//x"):
            self.assertIsNone(_safe_archive_path(bad), bad)
        for good in ("data/report.md", "database/agent-farm.db",
                     "data/con-notes.md", "data/auxiliary.txt"):
            self.assertIsNotNone(_safe_archive_path(good), good)


if __name__ == "__main__":
    unittest.main()
