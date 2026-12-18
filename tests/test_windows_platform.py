"""Windows platform layer: data dir, locks, Task Scheduler watcher.

No Windows machine is used: the platform flag is simulated and
schtasks is a fake runner, the same way test_watcher fakes
systemctl. What is proved is the commands, the XML, the file
shapes, and that the Linux paths are untouched.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_farm import platform_layer, watcher


class DataDirTests(unittest.TestCase):
    def test_windows_uses_localappdata_same_layout(self):
        env = {"LOCALAPPDATA": r"C:\Users\X\AppData\Local"}
        with mock.patch.object(platform_layer, "IS_WINDOWS", True), \
                mock.patch.dict(os.environ, env, clear=False):
            out = platform_layer.default_data_dir()
        self.assertEqual(out, Path(r"C:\Users\X\AppData\Local")
                         / "agent-farm")

    def test_explicit_home_keeps_historic_layout(self):
        home = Path(tempfile.mkdtemp())
        out = platform_layer.default_data_dir(home)
        self.assertEqual(out, home / ".local" / "share" / "agent-farm")

    def test_env_var_wins(self):
        with mock.patch.dict(os.environ,
                             {"AGENT_FARM_DATA": "/tmp/xyz-farm"}):
            self.assertEqual(platform_layer.default_data_dir(),
                             Path("/tmp/xyz-farm"))


class LockTests(unittest.TestCase):
    def test_posix_lock_round_trip(self):
        fd, path = tempfile.mkstemp()
        try:
            platform_layer.lock_handle(fd, nonblocking=True)
            with self.assertRaises(BlockingIOError):
                fd2 = os.open(path, os.O_RDWR)
                try:
                    platform_layer.lock_handle(fd2, nonblocking=True)
                finally:
                    os.close(fd2)
            platform_layer.unlock_handle(fd)
        finally:
            os.close(fd)
            os.unlink(path)


class FakeSchtasks:
    """The runner contract: one list starting with 'schtasks',
    returns (rc, stdout, stderr)."""

    def __init__(self):
        self.calls = []
        self.exists = False
        self.enabled = False
        self.running = False

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        joined = " ".join(args)
        if "/Query" in args:
            if not self.exists:
                return 1, "", "ERROR: The system cannot find the file"
            return 0, ("TaskName: \\%s\nStatus: %s\n"
                       "Scheduled Task State: %s\n"
                       % (watcher.TASK_NAME,
                          "Running" if self.running else "Ready",
                          "Enabled" if self.enabled else "Disabled")), ""
        if "/Create" in args:
            self.exists = True
            return 0, "SUCCESS", ""
        if "/Change" in args:
            self.enabled = "/ENABLE" in joined
            return 0, "SUCCESS", ""
        if "/Run" in args:
            self.running = True
            return 0, "SUCCESS", ""
        if "/End" in args:
            self.running = False
            return 0, "SUCCESS", ""
        if "/Delete" in args:
            self.exists = False
            return 0, "SUCCESS", ""
        return 0, "", ""


class SchtasksTests(unittest.TestCase):
    def test_cmdline_quote_rules(self):
        q = watcher._cmdline_quote
        self.assertEqual(q(r"C:\plain\a.exe"), r"C:\plain\a.exe")
        self.assertEqual(q(r"C:\a b\a.exe"), r'"C:\a b\a.exe"')
        self.assertEqual(q('a"b'), r'"a\"b"')
        self.assertEqual(q("a b\\"), r'"a b\\"')

    def test_task_xml_shape(self):
        app = Path(r"C:\Apps\DUBHUB")
        xml = watcher.task_xml(app, Path(r"C:\Data\farm"),
                               Path(r"C:\Apps\DUBHUB\DUBHUBWatcher.exe"),
                               enabled=False)
        self.assertIn("<Enabled>false</Enabled>", xml)
        self.assertIn("PT15S", xml)          # logon delay
        self.assertIn("RestartOnFailure", xml)
        self.assertIn("<Count>3</Count>", xml)
        self.assertIn("DUBHUBWatcher.exe", xml)
        xml_on = watcher.task_xml(app, Path(r"C:\Data\farm"),
                                  Path(r"C:\Apps\DUBHUB\python.exe"),
                                  enabled=True)
        self.assertIn("<Enabled>true</Enabled>", xml_on)
        self.assertIn("watcher.py", xml_on)

    def test_install_and_toggle_with_fake_runner(self):
        fake = FakeSchtasks()
        root = Path(tempfile.mkdtemp())
        app = root / "app"
        (app / "agent_farm").mkdir(parents=True)
        (app / "agent_farm" / "watcher.py").write_text("# watcher\n")
        data = root / "data"
        home = root / "home"
        which = lambda name: "schtasks"
        with mock.patch.object(watcher, "IS_WINDOWS", True):
            st = watcher.install_watcher(
                app, data, Path(sys.executable), home=home,
                runner=fake, which=which)
            self.assertTrue(st["installed"], st)
            self.assertEqual(st["method"], "schtasks")
            # fresh install: task exists but starts DISABLED
            self.assertFalse(st["enabled"])
            xml_path = data / watcher.TASK_XML_NAME
            self.assertTrue(xml_path.exists())
            raw = xml_path.read_bytes()
            self.assertTrue(raw.startswith(b"\xff\xfe"))  # UTF-16 LE
            st = watcher.set_watcher(True, home=home, runner=fake,
                                     which=which)
            self.assertTrue(fake.enabled)
            st = watcher.set_watcher(False, home=home, runner=fake,
                                     which=which)
            self.assertFalse(fake.enabled)
            watcher.uninstall_watcher(home=home, runner=fake,
                                      which=which)
            self.assertFalse(fake.exists)


class PidFileTests(unittest.TestCase):
    def test_windows_pid_json_round_trip(self):
        import os as _os
        data = Path(tempfile.mkdtemp())
        with mock.patch.object(watcher, "IS_WINDOWS", True):
            watcher._write_pid_file(data)
            raw = json.loads((data / "watcher.pid").read_text())
            self.assertEqual(raw["pid"], _os.getpid())
            self.assertIn("exe", raw)
            self.assertTrue(watcher._pid_file_is_mine(data))


class AlertsWindowsTests(unittest.TestCase):
    def test_windows_delivery_state(self):
        from agent_farm import alerts
        with mock.patch.object(alerts, "IS_WINDOWS", True), \
                mock.patch.object(alerts, "toast_available",
                                  lambda which=None: True), \
                mock.patch.dict(alerts.os.environ, {}, clear=False) as _e:
            _e.pop(alerts.DISABLE_ENV, None)
            state = alerts.alert_delivery_state()
            self.assertEqual(state["route"], "desktop_and_in_app")
            self.assertTrue(state["desktop"])


if __name__ == "__main__":
    unittest.main()
