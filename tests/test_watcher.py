"""Background watcher: click-only install/on/off, one poll a minute.

No network, no real service manager, no real home: systemctl is a
fake that remembers enable/start, the home is a temp folder, and the
recording poll is a counter. What is proved here is the files, the
commands the GUI would run, the switches, and the loop's manners.
"""
import fcntl
import importlib.util
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.proof_fixture import qualify_test_strategies
from agent_farm import watcher
from agent_farm.core import Farm


class FakeSystemctl:
    """systemctl --user, remembering only what the watcher asks."""

    def __init__(self, available=True):
        self.available, self.enabled, self.active = available, False, False
        self.calls, self.fail = [], set()

    def __call__(self, cmd):
        assert cmd[:2] == ["systemctl", "--user"], cmd
        args = cmd[2:]
        self.calls.append(args)
        if not self.available:
            return 1, "", "Failed to connect to bus"
        if args[0] in self.fail:
            return 1, "", "refused: %s" % args[0]
        if args[0] == "show":
            return 0, "Version=255\n", ""
        if args[0] == "daemon-reload":
            return 0, "", ""
        if args[0] == "is-enabled":
            return (0, "enabled\n", "") if self.enabled else (1, "disabled\n", "")
        if args[0] == "is-active":
            return (0, "active\n", "") if self.active else (3, "inactive\n", "")
        if args[0] == "enable":
            self.enabled = True
            self.active = self.active or "--now" in args
            return 0, "", ""
        if args[0] == "disable":
            self.enabled = False
            if "--now" in args:
                self.active = False
            return 0, "", ""
        raise AssertionError(args)

    def verbs(self):
        return [c[0] for c in self.calls]


class WatcherFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        # Spaces and a dollar in the app folder, on purpose.
        self.app = root / "Agent Farm $app"
        (self.app / "agent_farm").mkdir(parents=True)
        (self.app / "agent_farm" / "watcher.py").write_text("# watcher\n")
        self.data = root / "data folder"
        self.python = root / "venv bin" / "python"
        self.ctl = FakeSystemctl()
        self.kw = dict(home=self.home, runner=self.ctl,
                       which=lambda name: "/usr/bin/systemctl")

    def tearDown(self):
        self.tmp.cleanup()

    def install(self, **kw):
        return watcher.install_watcher(self.app, self.data, self.python,
                                       **{**self.kw, **kw})

    def test_fresh_install_is_off_and_starts_nothing(self):
        s = self.install()
        self.assertTrue(s["ok"] and s["installed"])
        self.assertEqual(s["method"], "systemd")
        self.assertFalse(s["enabled"] or s["running"] or s["on"])
        self.assertNotIn("enable", self.ctl.verbs())
        self.assertNotIn("start", self.ctl.verbs())
        self.assertIn("daemon-reload", self.ctl.verbs())
        self.assertIn("off", s["text"])
        text = Path(s["service_path"]).read_text()
        self.assertIn("WantedBy=default.target", text)
        self.assertIn("Restart=on-failure", text)
        self.assertIn("TimeoutStopSec=90", text)
        # Quoted paths, dollar doubled for systemd, no terminal, and
        # nothing that could be a secret.
        self.assertIn('"%s"' % self.python, text)
        self.assertIn("Agent Farm $$app/agent_farm/watcher.py", text)
        self.assertIn('"--data-dir" "%s"' % self.data, text)
        # The random temp folder name itself can contain "key".
        bare = text.replace(self.tmp.name, "/tmp")
        for word in ("key", "token", "password", "secret", "Terminal"):
            self.assertNotIn(word, bare)
        saved = json.loads((self.data / "watcher-install.json").read_text())
        self.assertEqual(set(saved),
                         {"app_dir", "data_dir", "python", "method"})

    def test_on_off_and_remove_are_gui_calls(self):
        self.install()
        s = watcher.set_watcher(True, self.app, self.data, self.python,
                                **self.kw)
        self.assertTrue(s["ok"] and s["enabled"] and s["running"])
        self.assertIn(["enable", "--now", watcher.SERVICE], self.ctl.calls)
        s = watcher.set_watcher(False, data_dir=self.data, **self.kw)
        self.assertTrue(s["installed"])
        self.assertFalse(s["enabled"] or s["running"])
        self.assertIn(["disable", "--now", watcher.SERVICE], self.ctl.calls)
        s = watcher.uninstall_watcher(self.data, **self.kw)
        self.assertFalse(s["installed"])
        self.assertFalse(Path(s["service_path"]).exists())
        self.assertFalse((self.data / "watcher-install.json").exists())

    def test_switch_on_installs_first_and_refusal_is_plain(self):
        s = watcher.set_watcher(True, self.app, self.data, self.python,
                                **self.kw)
        self.assertTrue(s["installed"] and s["running"])
        self.ctl.fail = {"disable"}
        s = watcher.set_watcher(False, data_dir=self.data, **self.kw)
        self.assertFalse(s["ok"])
        self.assertIn("could not be turned off", s["text"])

    def test_reinstall_keeps_the_choice_already_made(self):
        watcher.set_watcher(True, self.app, self.data, self.python, **self.kw)
        s = self.install()          # an app update, same switch
        self.assertTrue(s["enabled"] and s["running"])

    def test_no_systemd_falls_back_to_autostart_off_then_on_now(self):
        ctl = FakeSystemctl(available=False)
        kw = dict(home=self.home, runner=ctl, which=lambda n: "/usr/bin/systemctl")
        s = watcher.install_watcher(self.app, self.data, self.python, **kw)
        self.assertEqual(s["method"], "autostart")
        self.assertFalse(s["enabled"] or s["running"])
        path = Path(s["autostart_path"])
        text = path.read_text()
        self.assertIn("Terminal=false", text)
        self.assertIn("Hidden=true", text)
        self.assertIn(r"Agent Farm \\$app/agent_farm/watcher.py", text)
        self.assertTrue(os.access(path, os.X_OK))

        launched = []
        s = watcher.set_watcher(
            True, self.app, self.data, self.python, popen=lambda cmd, **k:
            launched.append((cmd, k)), **kw)
        self.assertTrue(s["enabled"])
        self.assertIn("Hidden=false", path.read_text())
        # Started now as an argument list -- no shell, no quoting to
        # get wrong -- and detached from the app window.
        self.assertEqual(launched[0][0],
                         [str(self.python), "-u",
                          str(self.app / "agent_farm" / "watcher.py"),
                          "--data-dir", str(self.data)])
        self.assertTrue(launched[0][1]["start_new_session"])

        # Off hides it at login and stops only a process that really
        # is this watcher.
        proc = Path(self.tmp.name) / "proc" / "4242"
        proc.mkdir(parents=True)
        (proc / "cmdline").write_bytes(
            b"\0".join(a.encode() for a in launched[0][0]) + b"\0")
        (self.data / "watcher.pid").write_text("4242\n")
        killed = []
        with mock.patch.object(watcher, "PROC_ROOT", proc.parent):
            self.assertTrue(watcher.watcher_status(
                self.data, **kw)["running"])
            s = watcher.set_watcher(False, data_dir=self.data,
                                    _kill=lambda p, sig: killed.append((p, sig)),
                                    **kw)
        self.assertFalse(s["enabled"])
        self.assertEqual(killed, [(4242, signal.SIGTERM)])
        # A reused pid belonging to something else is never signalled.
        (proc / "cmdline").write_bytes(b"/usr/bin/other\0")
        with mock.patch.object(watcher, "PROC_ROOT", proc.parent):
            self.assertIsNone(watcher._watcher_pid(self.data))

    def test_the_windows_own_call_shapes_work(self):
        # app.py calls install_watcher(farm) and set_watcher(farm, on)
        # without assuming this lane's exact signature.
        farm = Farm(self.data)
        qualify_test_strategies(farm)  # test proof fixture
        try:
            s = watcher.install_watcher(farm, **self.kw)
            self.assertTrue(s["installed"] and not s["enabled"])
            s = watcher.set_watcher(farm, True, **self.kw)
            self.assertTrue(s["enabled"] and s["running"])
            s = watcher.set_watcher(farm, False, **self.kw)
            self.assertFalse(s["enabled"] or s["running"])
        finally:
            farm.db.close()

    def test_missing_systemctl_and_missing_watcher_file(self):
        s = watcher.install_watcher(self.app, self.data, self.python,
                                    home=self.home, runner=self.ctl,
                                    which=lambda n: None)
        self.assertEqual(s["method"], "autostart")
        s = watcher.install_watcher(self.home / "nowhere", self.data,
                                    self.python, **self.kw)
        self.assertFalse(s["ok"])
        self.assertIn("not in the app folder", s["text"])

    def test_status_look_creates_nothing_and_quoting(self):
        s = watcher.watcher_status(self.data, **self.kw)
        self.assertFalse(s["installed"])
        self.assertFalse(self.data.exists())
        self.assertEqual(watcher.systemd_quote('/a b/$x%y"z'),
                         '"/a b/$$x%%y\\"z"')
        self.assertEqual(watcher.desktop_quote("/a b/$x%y"),
                         r'"/a b/\\$x%%y"')
        with self.assertRaises(ValueError):
            watcher.systemd_quote("/a\nb")


class WatcherLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.farm = Farm(self.data)
        qualify_test_strategies(self.farm)  # test proof fixture
        self.now = 1_800_000_000.0
        self.polls = []
        self.result = SimpleNamespace(skipped="", errors=[],
                                      snapshot={"ts": self.now})
        self.farm.trading.recording_poll = self._poll
        # History between minutes is faked too: no watcher test
        # may ever reach a network for it.
        self.history = []
        self.farm.trading.history_due_slice = (
            lambda **kw: self.history.append(kw)
            or {"kalshi_requests": 0, "skipped": True,
                "detail": "not due"})

    def tearDown(self):
        self.farm.db.close()
        self.tmp.cleanup()

    def _poll(self, now=None):
        self.polls.append(now)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def on(self):
        self.farm.set_setting("trading_recording", "1")

    def beat(self):
        return self.farm.one(
            "SELECT * FROM lane_heartbeat WHERE lane='watcher'")

    def test_kalshi_off_still_polls_coins_then_resumes_by_itself(self):
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(r["polled"])   # coins are not Kalshi
        self.assertEqual(self.polls, [self.now])
        self.on()
        r = watcher.watcher_cycle(self.farm, self.now + 60)
        self.assertTrue(r["ok"] and r["polled"])
        self.assertEqual(self.polls, [self.now, self.now + 60])

    def test_emergency_stop_never_abandons_open_trades(self):
        # The stop blocks what is new inside the trading check; a
        # silent watcher would leave open trades unwatched.
        self.on()
        self.farm.set_setting("farm_stopped", "1")
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(r["polled"])
        self.assertEqual(r["status"], "stopped")
        self.assertIn("Coins stay watched", r["detail"])
        # Never claimed for a lane that cannot be reached.
        self.assertNotIn("watched and protected", r["detail"])
        self.assertTrue(json.loads(self.beat()["counts_json"])["farm_stopped"])
        # Kalshi explicitly off never shuts down the other lanes.
        self.farm.set_setting("trading_recording", "0")
        watcher.watcher_cycle(self.farm, self.now + 60)
        self.assertEqual(len(self.polls), 2)

    def test_gap_is_recorded_once_with_no_catch_up_burst(self):
        self.on()
        watcher.watcher_cycle(self.farm, self.now)
        r = watcher.watcher_cycle(self.farm, self.now + 3 * 3600)
        self.assertEqual(len(self.polls), 2)     # one check, not 180
        self.assertEqual(r["counts"]["gaps"], 1)
        self.assertEqual(r["counts"]["last_gap_seconds"], 3 * 3600)
        self.assertIn("no catch-up burst", r["detail"])
        r = watcher.watcher_cycle(self.farm, self.now + 3 * 3600 + 60)
        self.assertEqual(r["counts"]["gaps"], 1)

    def test_429_pause_and_errors_keep_the_watcher_alive(self):
        self.on()
        self.result = SimpleNamespace(
            skipped="Kalshi asked us to slow down (429), so recording "
                    "is paused until 1:05 PM.", errors=[], snapshot=None)
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertEqual(r["status"], "kalshi-paused")
        self.result = RuntimeError("database hiccup")
        r = watcher.watcher_cycle(self.farm, self.now + 60)
        self.assertEqual(r["status"], "error")
        self.assertIn("next minute tries again", r["detail"])
        self.result = SimpleNamespace(skipped="", errors=[],
                                      snapshot={"ts": 1})
        r = watcher.watcher_cycle(self.farm, self.now + 120)
        self.assertTrue(r["ok"])                 # resumed by itself
        self.assertEqual(len(self.polls), 3)

    def test_a_lane_error_is_not_a_watcher_error(self):
        # A completed cycle is a working watcher even when one lane
        # has nothing: Kalshi listing no 15-minute window marked
        # the watcher itself in error while every other lane ran.
        self.on()
        self.result = SimpleNamespace(
            skipped="",
            errors=["Market feed returned no open 15-minute window"],
            snapshot=None)
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "ok")
        self.assertIn("no open 15-minute window", r["detail"])
        self.assertEqual(self.beat()["status"], "ok")
        self.assertEqual(self.beat()["last_ok"], self.now)
        # A cycle that really fails still says so.
        self.result = RuntimeError("database hiccup")
        r = watcher.watcher_cycle(self.farm, self.now + 60)
        self.assertEqual(r["status"], "error")
        self.assertFalse(r["ok"])

    def test_a_pause_the_window_earned_binds_this_process(self):
        self.on()
        until = self.now + 900
        self.farm.set_setting("trading_kalshi_paused_until", repr(until))
        self.farm.set_setting("trading_kalshi_429_streak", "2")
        watcher.watcher_cycle(self.farm, self.now)
        getter = self.farm.trading.client.getter
        self.assertEqual(getter.kalshi_paused_until, until)
        self.assertEqual(getter.kalshi_429_streak, 2)

    def test_duplicate_minute_is_the_lock_working_not_a_gap(self):
        self.on()
        self.result = SimpleNamespace(
            skipped="Another recording check is still running, so "
                    "this one was skipped.", errors=[], snapshot=None)
        r = watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(r["ok"])

    def test_loop_is_one_poll_a_minute(self):
        self.on()
        self.farm.set_setting("polymarket_off", "1")  # offline test
        clock = [self.now]
        out = watcher.run_watcher(
            farm=self.farm, clock=lambda: clock[0],
            sleeper=lambda s: clock.__setitem__(0, clock[0] + s),
            max_cycles=3)
        self.assertEqual(out["cycles"], 3)
        self.assertEqual(self.polls,
                         [self.now, self.now + 60, self.now + 120])
        self.assertFalse((self.data / "watcher.pid").exists())

    def test_second_watcher_and_once(self):
        self.on()
        handle = open(self.data / "watcher.lock", "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            out = watcher.run_watcher(farm=self.farm, once=True)
            self.assertFalse(out["ran"])
            self.assertEqual(self.polls, [])
        finally:
            handle.close()
        out = watcher.run_watcher(farm=self.farm, once=True,
                                  clock=lambda: self.now)
        self.assertEqual((out["cycles"], len(self.polls)), (1, 1))

    def test_status_reads_the_heartbeat_plainly(self):
        self.on()
        watcher.watcher_cycle(self.farm, self.now)
        ctl = FakeSystemctl()
        s = watcher.watcher_status(self.farm, home=Path(self.tmp.name),
                                   runner=ctl, which=lambda n: "x",
                                   now=self.now + 30)
        self.assertTrue(s["recording"])
        self.assertEqual(s["age_seconds"], 30)
        self.assertEqual(s["last_check"], self.now)

    def test_watcher_owns_cycles_only_while_its_heartbeat_is_fresh(self):
        # One owner per cycle (v2.4.2 merge): the app window asks
        # this before running farm work in-process. A fresh
        # heartbeat means the watcher is the worker; a stale one
        # (or none) means the window keeps its standalone manners.
        self.assertFalse(watcher.watcher_owns_cycles(
            self.farm, now=self.now))
        watcher.watcher_cycle(self.farm, self.now)
        self.assertTrue(watcher.watcher_owns_cycles(
            self.farm, now=self.now + 30))
        self.assertFalse(watcher.watcher_owns_cycles(
            self.farm, now=self.now + 10000))


class PolymarketGuaranteedTurn(unittest.TestCase):
    """The watcher loop owes a due Polymarket lane its turn.

    The minute tail offers the lane only a quiet slot with at
    least POLYMARKET_MIN_LEFT_SECONDS still in hand, so a minute
    check that eats the whole minute, every minute, starved the
    lane outright -- live on XP 2026-12-19, zero attempts in over
    three hours while due the whole time. These tests drive the
    real loop with a hungry fake poll and a fake
    polymarket_between_polls that keeps the real function's gate
    (too little room is no offer at all) and, when offered room,
    answers like a completed check and advances the lane's own
    last_check. No network anywhere: the fake never runs the
    lane, it only records the offers.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.farm = Farm(self.data)
        qualify_test_strategies(self.farm)  # test proof fixture
        self.now = 1_800_000_000.0
        self.clock = [self.now]
        self.polls = []
        self.result = SimpleNamespace(skipped="", errors=[],
                                      snapshot={"ts": self.now})
        self.farm.trading.recording_poll = self._poll
        # History between minutes is faked too: no watcher test
        # may ever reach a network for it.
        self.farm.trading.history_due_slice = (
            lambda **kw: {"kalshi_requests": 0, "skipped": True,
                          "detail": "not due"})
        self.farm.set_setting("trading_recording", "1")
        self.calls = []
        self.offers = []
        patcher = mock.patch.object(
            watcher, "polymarket_between_polls", self._between)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.farm.db.close()
        self.tmp.cleanup()

    def _poll(self, now=None):
        self.polls.append(now)
        return self.result

    def _hungry_poll(self, now=None):
        # A minute check that eats the whole minute and more, so
        # the tail that follows it has nothing left to offer.
        self.polls.append(now)
        self.clock[0] += 75.0
        return self.result

    def _between(self, farm, seconds_left, now=None, lane=None):
        self.calls.append(seconds_left)
        if seconds_left < watcher.POLYMARKET_MIN_LEFT_SECONDS:
            return None
        self.offers.append(seconds_left)
        self._lane_state(last_check=now)
        return {"lane": "polymarket", "ok": True, "requests": 1,
                "status": "ok", "text": "fake Polymarket check"}

    def _lane_state(self, **fields):
        from agent_farm.polymarket import PolymarketLane
        PolymarketLane(self.farm)     # ensure the state row exists
        for key, value in fields.items():
            self.farm.ex(
                "UPDATE polymarket_state SET %s=? WHERE id=1" % key,
                (value,))

    def _run(self, cycles):
        return watcher.run_watcher(
            farm=self.farm, clock=lambda: self.clock[0],
            sleeper=lambda s: self.clock.__setitem__(
                0, self.clock[0] + s),
            max_cycles=cycles)

    def test_hungry_minutes_still_offer_the_lane_its_turn(self):
        # (a) Every minute check eats the whole minute, so the
        # tail can never afford the lane -- yet a due lane is
        # still offered its run, at its own five-minute cadence:
        # nine tailed 75-second cycles (the tenth breaks before
        # its tail, as the loop's last cycle always does) carry
        # exactly three offers, each with the guaranteed window,
        # none from the tail.
        self.farm.trading.recording_poll = self._hungry_poll
        out = self._run(10)
        self.assertEqual(out["cycles"], 10)
        self.assertEqual(len(self.calls), 12)   # 9 tail + 3 turns
        tail_calls = [c for c in self.calls
                      if c != watcher.POLYMARKET_GUARANTEED_SECONDS]
        self.assertTrue(tail_calls)
        self.assertTrue(all(
            c < watcher.POLYMARKET_MIN_LEFT_SECONDS
            for c in tail_calls))
        self.assertEqual(
            self.offers,
            [watcher.POLYMARKET_GUARANTEED_SECONDS] * 3)

    def test_a_paused_lane_is_never_offered_a_run(self):
        # (b) Inside its own timed pause the lane is not due, so
        # the guaranteed turn offers nothing -- the pause is the
        # lane's, and no scheduling change routes around it.
        self._lane_state(paused_until=self.now + 3600)
        self.assertIsNone(watcher.polymarket_guaranteed_turn(
            self.farm, now=self.now))
        self.farm.trading.recording_poll = self._hungry_poll
        self._run(3)
        self.assertEqual(self.offers, [])
        self.assertTrue(all(
            c < watcher.POLYMARKET_MIN_LEFT_SECONDS
            for c in self.calls))

    def test_emergency_stop_and_lane_off_block_the_turn(self):
        # (c) Stopped is stopped: neither the farm-wide Emergency
        # Stop nor the lane's own switch off is offered a turn,
        # however hungry the minutes around it are.
        self.farm.set_setting("farm_stopped", "1")
        self.assertIsNone(watcher.polymarket_guaranteed_turn(
            self.farm, now=self.now))
        self.farm.trading.recording_poll = self._hungry_poll
        self._run(3)
        self.assertEqual(self.offers, [])
        self.farm.set_setting("farm_stopped", "0")
        self.farm.set_setting("polymarket_off", "1")
        self.assertIsNone(watcher.polymarket_guaranteed_turn(
            self.farm, now=self.now))

    def test_a_tail_offer_is_not_doubled_and_not_due_is_none(self):
        # (d) A light minute: the tail offers the lane itself, as
        # it always has, and the loop adds no second offer on top.
        out = self._run(3)   # two tailed cycles, then the break
        self.assertEqual(out["cycles"], 3)
        self.assertEqual(self.offers, [60.0, 60.0])
        self.assertNotIn(watcher.POLYMARKET_GUARANTEED_SECONDS,
                         self.calls)
        # And a lane that is not due is owed nothing, directly.
        self._lane_state(last_check=self.now)
        calls_before = len(self.calls)
        self.assertIsNone(watcher.polymarket_guaranteed_turn(
            self.farm, now=self.now + 60))
        self.assertEqual(len(self.calls), calls_before)


class InstallerWatcher(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).parent.parent / "installer.py"
        spec = importlib.util.spec_from_file_location("farm_installer", path)
        self.inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.inst)
        self.calls = []

    def fake(self, active, restart=(0, "")):
        def run(cmd, timeout=None):
            self.calls.append((cmd, timeout))
            return active if "is-active" in cmd else restart
        return mock.patch.multiple(self.inst, run=run,
                                   shutil=mock.Mock(which=lambda n: "x"))

    def test_only_a_really_running_watcher_is_restarted(self):
        # A failed check whose message merely contains the word is
        # not a running watcher, and neither is an inactive one.
        for active in ((1, "Failed: unit not active\n"), (3, "inactive\n"),
                       (0, "inactive\n")):
            self.calls = []
            with self.fake(active):
                self.assertEqual(self.inst.restart_watcher_if_running(), "")
            self.assertEqual(len(self.calls), 1)
        self.calls = []
        with self.fake((0, "active\n")):
            self.assertEqual(self.inst.restart_watcher_if_running(), "")
        self.assertEqual(self.calls[1][0][:3],
                         ["systemctl", "--user", "restart"])
        # Same limit as the service's TimeoutStopSec, never unbounded.
        self.assertEqual(self.calls[1][1], 90)

    def test_failed_restart_is_said_plainly_with_the_fix(self):
        with self.fake((0, "active\n"), restart=(1, "job failed")):
            note = self.inst.restart_watcher_if_running()
        self.assertIn("could not be restarted", note)
        self.assertIn("turn the background watcher off and on again", note)
        self.assertIn("job failed", note)

    def test_watcher_ships_but_is_never_enabled_by_the_installer(self):
        source = (Path(__file__).parent.parent / "installer.py").read_text()
        self.assertIn("import agent_farm.watcher", source)
        self.assertIn('copytree(os.path.join(HERE, "agent_farm")', source)
        for verb in ('"enable"', '"start"', "install_watcher",
                     "set_watcher"):
            self.assertNotIn(verb, source)
        # Autostart is read only, to warn an old watcher is running.
        self.assertIn("autostart_watcher_note", source)
        self.assertNotIn("autostart_text", source)


if __name__ == "__main__":
    unittest.main()
