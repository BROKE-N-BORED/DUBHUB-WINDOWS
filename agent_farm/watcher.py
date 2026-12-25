"""Background watcher for DUBHUB on a Mint PC. Click only.

The app window does not have to stay open for recording to keep
going: from the GUI the watcher can be installed, turned on, turned
off and removed. you never opens a terminal for any of it -- the
GUI calls the functions here, and they talk to the computer's own
per-user service manager (``systemctl --user``, no password, no
system-wide change) or, when that is not available, to the ordinary
XDG autostart folder the desktop already reads at login.

Nothing is pre-picked: installing the app does not install the
watcher, and installing the watcher does not turn it on. Only an
explicit on from the GUI starts it, and an explicit off stops it
now and at future logins. Reinstalling (an app update) keeps
whatever on/off choice was already made.

The watcher itself is deliberately small. Once a minute it makes
exactly one ``trading.recording_poll`` call -- the same call the app
timer makes -- and nothing else:

* ``trading_recording`` off stops ONLY Kalshi. The minute check
  still runs coins on their own budget, and records and learning
  keep running too.
* ``farm_stopped`` (Emergency Stop) on: the minute check STILL runs.
  your rule is that the stop blocks new trades and work without
  sabotaging trades already open -- they stay watched, protected,
  settled and graded, and only the kinds he marked auto-kill OK may
  be ended for him. That new-versus-existing gate lives in the
  trading check itself, which is the only place that can tell them
  apart; a watcher that simply went silent would abandon open
  trades, so this module never does that. The heartbeat says the
  stop is on, every minute, until he resumes.
* A 429 pause is trading's own business: the poll makes zero Kalshi
  requests while paused and resumes by itself when the pause ends.
  The saved pause is re-read before every poll, so a pause the app
  window earned is honoured here too, even though this process is
  long-lived.
* One recording check at a time is trading's cross-process lock; a
  duplicate here, in the window, or anywhere else is skipped by it.
  This module adds one more lock so two watcher processes cannot
  both run.
* A gap (computer off, asleep, watcher crashed) is written into the
  heartbeat with its real length. There is never a catch-up burst:
  one check now, then back to one a minute.
* A failed check is a heartbeat error, not a dead watcher; the next
  minute tries again. The service also restarts the process itself
  if it ever dies outright.
* The Records Keeper runs here too, so the record stays in order
  with the window closed -- but never inside the minute check. It
  has its own thread, its own database connection (the poll's lock
  is never touched, WAL reads do not block its writes), its own
  cross-process lock, a quarter-hour cadence and a row and time
  budget, with a verified backup before any exact copy goes.
* Between checks, only when the check left plainly enough of its
  minute, one small due slice of fast and longer history may run
  in this same process -- same paced getter, same saved pause, so
  the rate can never double -- bounded to end a whole hung
  request before the next minute. A heavy minute skips it and it
  stays due.
* After that one check, the live engine alerts sync
  (``agent_farm.alerts``): broken records and other real engine
  events stay loud in this heartbeat until they resolve, and a
  notification problem never fails the check.

No account, no key, no secret exists to put in a service file, and
none is written: the generated files carry only the app, data and
python paths, quoted so folders with spaces (or stranger) work.

GUI use (paths default to this app, this python, the app data folder):

    watcher_status(data_dir)                 -> dict, plain "text"
    install_watcher(app_dir, data_dir, python)
    set_watcher(True/False, app_dir, data_dir, python)
    uninstall_watcher(data_dir)

On Windows the same switch talks to the Task Scheduler instead
(schtasks): a per-user task that starts at login, restarts when it
fails and ignores a second copy -- the systemd unit's behaviour in
that system's own mechanism. The data folder there is
%LOCALAPPDATA%\\agent-farm, with the same layout inside it.
"""
import argparse
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    from .timeutil import format_time as _local_time
    from .platform_layer import (IS_WINDOWS, default_data_dir,
                                 lock_handle, process_exe_path,
                                 spawn_detached, terminate_process,
                                 unlock_handle)
except ImportError:  # run as a plain script by the service
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agent_farm.timeutil import format_time as _local_time
    from agent_farm.platform_layer import (IS_WINDOWS, default_data_dir,
                                           lock_handle, process_exe_path,
                                           spawn_detached,
                                           terminate_process,
                                           unlock_handle)

SERVICE = "agent-farm-watcher.service"
AUTOSTART = "agent-farm-watcher.desktop"
POLL_SECONDS = 60
# One check a minute, and a check itself can take most of a minute,
# so only a silence well past that is called a gap.
GAP_SECONDS = 150
# The keeper's BACKSTOP cadence, nothing to do with the minute:
# its passes are triggered by events (an in-process alert wakes
# the records loop the moment work lands -- _on_program_event);
# these numbers only bound how long the loop may sleep before
# a pass that catches whatever arrived without an event. First
# pass half a minute after the watcher is up (the first poll
# goes first), then a bounded pass at most every three minutes
# (a quarter hour left 19 new picks behind their keeper live);
# the daily integrity pass rides inside it only when due and
# only while the budget has room.
RECORDS_FIRST_SECONDS = 30
RECORDS_SECONDS = 180
RECORDS_BUDGET_SECONDS = 30.0
RECORDS_PICKS_PER_PASS = 100
# Fast and longer history, between minutes, never in one. The
# slice itself is due at most every ten minutes and makes zero
# requests while paused or stopped (history.py); this gate is
# only about the minute. A light check (7-15 seconds live) leaves
# room, a heavy scout or coin minute does not and simply skips --
# the slice stays due for the next light minute. The budget ends
# a whole hung request before the next check: no new request
# starts past it, and the reserve covers one call hanging to the
# 15-second HTTP timeout, its 2-second pacing and the save.
HISTORY_MIN_LEFT_SECONDS = 30.0
HISTORY_RESERVE_SECONDS = 18.0
HISTORY_MAX_BUDGET_SECONDS = 20.0
HISTORY_REQUESTS_PER_SLICE = 6
# Sub-minute open-trade slots are anchored to the minute start
# (+20s, +40s), not to whenever history happened to finish -- the
# old loop ran history first and then set the first slot 20 seconds
# later, so it usually never fired. A slot only starts with 12
# seconds still in hand; the trading ledger decides if a book may
# actually be requested. No websocket exists in this code.
OPEN_CHECK_SECONDS = 20.0
OPEN_CHECK_RESERVE_SECONDS = 12.0
# Polymarket paper, in a quiet slot after the minute check:
# due every five minutes (polymarket.POLL_SECONDS), at most six
# paced requests, and only when at least this much of the minute is
# still in hand. Its deadline keeps the reserve for the save and
# the next minute; a heavy minute simply leaves it due. Kalshi off
# or paused never stops it, and its own pause never stops anything
# else.
POLYMARKET_MIN_LEFT_SECONDS = 20.0
POLYMARKET_RESERVE_SECONDS = 8.0
# The guaranteed turn: when a due lane was crowded out of the
# minute tail above (a heavy minute left less than the minimum
# still in hand), the watcher loop itself offers it one run with
# this much room outright -- see polymarket_guaranteed_turn. This
# changes when the lane is offered, never what it may spend: the
# lane's deadline is this window minus the same reserve, and its
# pacing, request budget and timed pause decide the rest, exactly
# as they do for a tail run.
POLYMARKET_GUARANTEED_SECONDS = 50.0
PROC_ROOT = Path("/proc")
_systemd_cache = None


# -- paths -----------------------------------------------------------------

def _abs(path):
    # absolute(), never resolve(): the app python is a venv symlink
    # and resolving it would point the service at the system python,
    # which does not have the app's toolkit.
    return Path(path).expanduser().absolute()


def _is_farm(value):
    return hasattr(value, "data_dir") and hasattr(value, "get_setting")


def _data_dir(data_dir=None, home=None):
    if _is_farm(data_dir):               # a Farm is a fine answer too
        data_dir = data_dir.data_dir
    if data_dir:
        return _abs(data_dir)
    env = os.environ.get("AGENT_FARM_DATA")
    if env and home is None:
        return _abs(env)
    if home is not None:
        return _abs(home) / ".local" / "share" / "agent-farm"
    return default_data_dir()


def _config_home(home=None):
    if home is None:
        env = os.environ.get("XDG_CONFIG_HOME") or ""
        if env and Path(env).is_absolute():
            return Path(env)
        return Path.home() / ".config"
    return _abs(home) / ".config"


def _service_path(home=None):
    return _config_home(home) / "systemd" / "user" / SERVICE


def _autostart_path(home=None):
    return _config_home(home) / "autostart" / AUTOSTART


def _wants_link(home=None):
    return (_config_home(home) / "systemd" / "user" /
            "default.target.wants" / SERVICE)


def _app_dir(app_dir=None):
    return _abs(app_dir) if app_dir else Path(__file__).resolve().parent.parent


def _write(path, text, mode=0o644):
    """Whole file at once: a half-written service is never seen."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _saved(data):
    try:
        out = json.loads((data / "watcher-install.json").read_text(encoding="utf-8"))
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


# -- quoting: spaces, dollars, percents and quotes in folder names --------

def _check_path(path):
    if any(c in str(path) for c in "\n\r\0"):
        raise ValueError("A folder name here contains a line break, "
                         "so a background watcher file cannot be "
                         "written for it safely: %r" % str(path))
    return str(path)


def systemd_quote(value):
    """One ExecStart argument. % is a systemd specifier and $ starts
    a variable, so both are doubled; backslash and quote are escaped
    inside the double quotes."""
    s = _check_path(value)
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("%", "%%").replace("$", "$$")
    return '"%s"' % s


def desktop_quote(value):
    """One .desktop Exec argument, per the desktop entry spec: the
    Exec quoting escapes \\ " ` $, the general string rule then
    escapes every backslash again (a literal backslash is four),
    and % would be a field code."""
    s = _check_path(value)
    for c in ('\\', '"', '`', '$'):
        s = s.replace(c, "\\" + c)
    s = s.replace("\\", "\\\\").replace("%", "%%")
    return '"%s"' % s


def _command(app, data, python):
    # The watcher file itself, not -m: no PYTHONPATH or working
    # folder to get wrong, and it finds its own app from its path.
    if IS_WINDOWS:
        return _win_command(app, data, python)
    return [str(python), "-u", str(app / "agent_farm" / "watcher.py"),
            "--data-dir", str(data)]


def _win_command(app, data, python):
    """The Windows form of the watcher command. A windowless python
    (pythonw.exe) is preferred when one sits beside the python the
    install recorded, so no console ever flashes; the packaged
    watcher program (DUBHUBWatcher.exe) takes the data folder as its
    only argument, exactly the role watcher.py plays on Linux."""
    exe = Path(python)
    if exe.name.lower() == "python.exe":
        windowless = exe.with_name("pythonw.exe")
        if windowless.exists():
            exe = windowless
    if exe.name.lower().startswith("dubhubwatcher"):
        return [str(exe), "--data-dir", str(data)]
    return [str(exe), "-u", str(app / "agent_farm" / "watcher.py"),
            "--data-dir", str(data)]


def service_text(app, data, python):
    return (
        "[Unit]\n"
        "Description=DUBHUB background watcher "
        "(fake-money recording, one check a minute)\n"
        "After=default.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "ExecStart=%s\n"
        "Restart=on-failure\n"
        "RestartSec=30\n"
        # A stop asked for mid-check lets that one check finish
        # cleanly instead of being killed half-judged.
        "TimeoutStopSec=90\n"
        "Nice=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
        % " ".join(systemd_quote(a) for a in _command(app, data, python)))


def autostart_text(app, data, python, enabled=False):
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=DUBHUB background watcher\n"
        "Comment=Fake-money recording, one check a minute, "
        "while the app window is closed\n"
        "Exec=%s\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "Hidden=%s\n"
        "X-GNOME-Autostart-enabled=%s\n"
        "X-GNOME-Autostart-Delay=15\n"
        % (" ".join(desktop_quote(a) for a in _command(app, data, python)),
           "false" if enabled else "true",
           "true" if enabled else "false"))


# -- talking to systemctl --user (the GUI's hands, never a terminal) ------

def _default_runner(cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=20)
        return p.returncode, p.stdout or "", p.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def _systemctl(args, runner=None):
    return (runner or _default_runner)(["systemctl", "--user"] + list(args))


def systemd_available(runner=None, which=None):
    """Really reachable, not just a binary on disk: the per-user
    manager must answer. Cached for the app's own calls so a status
    line can refresh without probing every time."""
    global _systemd_cache
    if runner is None and which is None and _systemd_cache is not None:
        return _systemd_cache
    found = (which or shutil.which)("systemctl")
    ok = bool(found) and _systemctl(
        ["show", "--property=Version"], runner)[0] == 0
    if runner is None and which is None:
        _systemd_cache = ok
    return ok


def _systemd_state(home, runner):
    enabled = _systemctl(["is-enabled", SERVICE], runner)[1].strip()
    active = _systemctl(["is-active", SERVICE], runner)[1].strip()
    return {"enabled": enabled in ("enabled", "enabled-runtime",
                                    "linked", "linked-runtime", "static")
            or _wants_link(home).exists(),
            "running": active in ("active", "activating", "reloading"),
            "state": active or "unknown"}


def _autostart_enabled(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    seen = {}
    for line in lines:
        if "=" in line and not line.startswith("["):
            k, _, v = line.partition("=")
            seen[k.strip()] = v.strip().lower()
    return seen.get("Hidden") != "true" and \
        seen.get("X-GNOME-Autostart-enabled", "true") != "false"


def _set_autostart_enabled(path, enabled):
    out, done = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        key = line.partition("=")[0].strip()
        if key == "Hidden":
            line, _ = "Hidden=%s" % ("false" if enabled else "true"), done.add(key)
        elif key == "X-GNOME-Autostart-enabled":
            line = "X-GNOME-Autostart-enabled=%s" % (
                "true" if enabled else "false")
            done.add(key)
        out.append(line)
    if "Hidden" not in done:
        out.append("Hidden=%s" % ("false" if enabled else "true"))
    if "X-GNOME-Autostart-enabled" not in done:
        out.append("X-GNOME-Autostart-enabled=%s"
                   % ("true" if enabled else "false"))
    _write(path, "\n".join(out) + "\n", 0o755)


# -- talking to the Windows Task Scheduler (the GUI's hands there) --------

TASK_NAME = "DUBHUB Background Watcher"
TASK_XML_NAME = "watcher-task.xml"
_schtasks_cache = None


def _schtasks(args, runner=None):
    return (runner or _default_runner)(["schtasks"] + list(args))


def schtasks_available(runner=None, which=None):
    """schtasks ships with Windows, so presence is the whole check;
    its answers are read per call, the way systemctl's are."""
    global _schtasks_cache
    if runner is None and which is None and _schtasks_cache is not None:
        return _schtasks_cache
    ok = bool((which or shutil.which)("schtasks"))
    if runner is None and which is None:
        _schtasks_cache = ok
    return ok


def _cmdline_quote(value):
    """One Windows command-line argument (CommandLineToArgvW rules):
    quoted when it holds a space or quote, backslashes doubled only
    where they would escape a quote or the closing quote."""
    s = _check_path(value)
    if s and not any(c in s for c in ' \t"'):
        return s
    out, backslashes = ['"'], 0
    for ch in s:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            out.append("\\" * (2 * backslashes + 1) + '"')
            backslashes = 0
        else:
            out.append("\\" * backslashes + ch)
            backslashes = 0
    out.append("\\" * (2 * backslashes))
    out.append('"')
    return "".join(out)


def _xml_text(value):
    from xml.sax.saxutils import escape
    return escape(str(value), {'"': "&quot;"})


def task_xml(app, data, python, enabled=False):
    """The Task Scheduler definition of the watcher: starts at
    login after a short delay, restarts when it fails, ignores a
    second copy, starts when available after sleep -- the systemd
    unit's behaviour in the other system's own words. ``enabled``
    carries the person's saved choice; a fresh install writes the
    task disabled, because installing is not turning on."""
    app, data = Path(app), Path(data)
    cmd = _win_command(app, data, python)
    args = " ".join(_cmdline_quote(a) for a in cmd[1:])
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" '
        'xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>DUBHUB background watcher "
        "(fake-money recording, one check a minute)</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Delay>PT15S</Delay>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew"
        "</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false"
        "</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>%s</Enabled>\n"
        "    <Hidden>true</Hidden>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "    <RestartOnFailure>\n"
        "      <Interval>PT1M</Interval>\n"
        "      <Count>3</Count>\n"
        "    </RestartOnFailure>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        "      <Command>%s</Command>\n"
        "      <Arguments>%s</Arguments>\n"
        "      <WorkingDirectory>%s</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
        % ("true" if enabled else "false",
           _xml_text(cmd[0]), _xml_text(args), _xml_text(str(app))))


def _schtasks_state(runner=None):
    """{enabled, running, state} from the scheduler's own answer, or
    None when the task is not there.

    Enabled comes from the task XML (<Settings><Enabled>), which
    is the same in every Windows language; the verbose list's
    labels are translated, and reading only those meant a
    non-English Windows reported the watcher off and an upgrade
    rewrote the task disabled.  The list is still read for
    "running" where its English labels exist, and the pid file's
    own evidence covers running everywhere else.
    """
    rc, out, _ = _schtasks(
        ["/Query", "/TN", TASK_NAME, "/XML"], runner)
    enabled = None
    if rc == 0 and out:
        m = re.search(r"<Settings>.*?<Enabled>(true|false)</Enabled>",
                      out, re.S)
        if m:
            enabled = m.group(1) == "true"
    rc, out, _ = _schtasks(
        ["/Query", "/TN", TASK_NAME, "/FO", "LIST", "/V"], runner)
    if rc != 0:
        if enabled is None:
            return None
        return {"enabled": enabled, "running": False,
                "state": "unknown"}
    fields = {}
    for line in (out or "").splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip().lower()] = value.strip()
    state = fields.get("scheduled task state", "")
    status = fields.get("status", "")
    if enabled is None:
        enabled = state.lower() == "enabled"
    return {"enabled": enabled,
            "running": status.lower() == "running",
            "state": status or state or "unknown"}


# -- the watcher process itself, for the autostart fallback ---------------

def _watcher_pid(data):
    """The saved pid only if that process really is this watcher:
    pid numbers get reused, and nothing else is ever signalled."""
    if IS_WINDOWS:
        # The pid file records the program the watcher started as;
        # the live process must be running that same program.
        try:
            saved = json.loads((data / "watcher.pid").read_text(encoding="utf-8"))
            pid, exe = int(saved["pid"]), str(saved["exe"])
        except Exception:
            return None
        running = process_exe_path(pid)
        if running and os.path.normcase(running) == os.path.normcase(exe):
            return pid
        return None
    try:
        pid = int((data / "watcher.pid").read_text(encoding="utf-8").strip())
        cmd = (PROC_ROOT / str(pid) / "cmdline").read_bytes()
    except Exception:
        return None
    parts = [p.decode(errors="replace") for p in cmd.split(b"\0") if p]
    if any(p.endswith("agent_farm/watcher.py") or p == "watcher.py"
           for p in parts) and str(data) in parts:
        return pid
    return None


def _write_pid_file(data):
    if IS_WINDOWS:
        (data / "watcher.pid").write_text(json.dumps(
            {"pid": os.getpid(),
             "exe": str(Path(sys.executable).absolute())}) + "\n", encoding="utf-8")
    else:
        (data / "watcher.pid").write_text(
            str(os.getpid()) + "\n", encoding="utf-8")


def _pid_file_is_mine(data):
    try:
        raw = (data / "watcher.pid").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if IS_WINDOWS:
        try:
            return int(json.loads(raw)["pid"]) == os.getpid()
        except Exception:
            return False
    return raw == str(os.getpid())


def _launch(data, popen=None):
    saved = _saved(data)
    app = _app_dir(saved.get("app_dir"))
    python = saved.get("python") or sys.executable
    data.mkdir(parents=True, exist_ok=True)
    log = open(data / "watcher.log", "a", encoding="utf-8")
    try:
        if popen is None and IS_WINDOWS:
            spawn_detached(_command(app, data, python), log)
        else:
            (popen or subprocess.Popen)(
                _command(app, data, python), stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, start_new_session=True,
                close_fds=True)
    finally:
        log.close()


def _stop_process(data, kill=None):
    pid = _watcher_pid(data)
    if pid and pid != os.getpid():
        try:
            if kill is not None:
                kill(pid, signal.SIGTERM)
            else:
                terminate_process(pid)
        except OSError:
            pass
    return pid


# -- status ------------------------------------------------------------------

def _db_facts(data):
    """Settings and the watcher heartbeat, read only. A status look
    never creates a farm, and a missing or old database is a plain
    empty answer, not an error."""
    facts = {"recording": False, "farm_stopped": False,
             "heartbeat": None, "lanes": {}, "gaps_ledger": [],
             "kalshi_paused_until": 0.0}
    db = data / "agent-farm.db"
    if not db.exists():
        return facts
    try:
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        try:
            rows = {r[0]: r[1] for r in con.execute(
                "SELECT key,value FROM settings WHERE key IN "
                "('trading_recording','farm_stopped')")}
            facts["recording"] = rows.get("trading_recording") == "1"
            facts["farm_stopped"] = rows.get("farm_stopped") == "1"
            try:
                facts["kalshi_paused_until"] = float(
                    rows.get("trading_kalshi_paused_until") or 0)
            except ValueError:
                pass
            # Split truth: each lane's own heartbeat, and freshness
            # from prices actually saved, never a bumped heartbeat.
            try:
                beats = {r["lane"]: dict(r) for r in con.execute(
                    "SELECT * FROM lane_heartbeat")}
            except Exception:
                beats = {}
            def fetched(*queries):
                best = None
                for sql in queries:
                    try:
                        value = con.execute(sql).fetchone()[0]
                    except Exception:
                        value = None
                    if value:
                        best = max(best or 0, float(value))
                return best
            for key, queries in {
                    "coins": ("SELECT MAX(ts) FROM spot_scans",
                              "SELECT MAX(last_ts) FROM spot_campaigns"),
                    "kalshi-15m": ("SELECT MAX(ts) FROM kalshi_snapshots",),
                    "kalshi-longer": (
                        "SELECT MAX(ts) FROM scout_snapshots",),
                    # Coin rows only; a Kalshi Yes+No row in the
                    # same table is not a coin price-gap check.
                    "gaps": ("SELECT MAX(ts) FROM arb_scans "
                             "WHERE COALESCE(direction,'') NOT LIKE '%Kalshi%'",)}.items():
                beat = beats.get(key) or {}
                ts = fetched(*queries)
                facts["lanes"][key] = {
                    "status": beat.get("status") or "never checked",
                    "detail": beat.get("detail") or "",
                    "last_check": beat.get("last_check"),
                    "last_fetch_ts": ts,
                    "last_fetch": (_local_time(ts, with_zone=True) if ts else ""),
                    "text": ("%s prices last fetched %s"
                             % (key, _local_time(ts, with_zone=True))
                             if ts else "%s: no prices fetched yet" % key)}
            try:
                facts["gaps_ledger"] = [dict(r) for r in con.execute(
                    "SELECT * FROM watcher_gaps ORDER BY id DESC "
                    "LIMIT 20")]
            except Exception:
                pass
            r = con.execute("SELECT * FROM lane_heartbeat WHERE lane='watcher'"
                            ).fetchone()
            if r:
                beat = dict(r)
                try:
                    beat["counts"] = json.loads(beat.get("counts_json") or "{}")
                except Exception:
                    beat["counts"] = {}
                facts["heartbeat"] = beat
        finally:
            con.close()
    except Exception:
        pass
    return facts


def _status_head(data, home, runner, which):
    """The installed / enabled / running head of the status: the
    same three questions on every system, answered by systemd or
    the autostart folder on Linux and by the Task Scheduler on
    Windows."""
    if IS_WINDOWS:
        out = {"ok": True, "installed": False, "enabled": False,
               "on": False, "running": False, "method": None,
               "systemd_available": False,
               "service_path": TASK_NAME, "autostart_path": "",
               "data_dir": str(data), "state": "not installed"}
        state = (_schtasks_state(runner)
                 if schtasks_available(runner, which) else None)
        if state is not None:
            pid = _watcher_pid(data)
            out.update(installed=True, method="schtasks",
                       enabled=state["enabled"],
                       running=state["running"] or bool(pid),
                       pid=pid, state=state["state"])
        elif _saved(data).get("method") == "schtasks":
            # Installed, but the scheduler is not answering right
            # now. Say so; do not claim it is running.
            out.update(installed=True, method="schtasks",
                       state="task scheduler not answering")
        out["on"] = out["enabled"]
        return out
    service, auto = _service_path(home), _autostart_path(home)
    have_systemd = systemd_available(runner, which)
    out = {"ok": True, "installed": False, "enabled": False, "on": False,
           "running": False, "method": None,
           "systemd_available": have_systemd,
           "service_path": str(service), "autostart_path": str(auto),
           "data_dir": str(data), "state": "not installed"}
    if have_systemd and service.exists():
        out.update(installed=True, method="systemd",
                   **_systemd_state(home, runner))
    elif auto.exists():
        pid = _watcher_pid(data)
        out.update(installed=True, method="autostart",
                   enabled=_autostart_enabled(auto), running=bool(pid),
                   pid=pid, state="active" if pid else "inactive")
    elif service.exists():
        # Installed for the service manager, which is not answering
        # right now. Say so; do not claim it is running.
        out.update(installed=True, method="systemd",
                   enabled=_wants_link(home).exists(),
                   state="service manager not answering")
    out["on"] = out["enabled"]
    return out


def watcher_status(data_dir=None, *, home=None, runner=None, which=None,
                   now=None):
    now = time.time() if now is None else now
    data = _data_dir(data_dir, home)
    out = _status_head(data, home, runner, which)
    out.update(_db_facts(data))
    beat = out["heartbeat"] or {}
    out["last_check"] = beat.get("last_check")
    out["last_ok"] = beat.get("last_ok")
    out["detail"] = beat.get("detail") or ""
    out["age_seconds"] = (None if not beat.get("last_check")
                          else max(0.0, now - beat["last_check"]))
    out["gaps"] = (beat.get("counts") or {}).get("gaps", 0)
    out["last_gap_seconds"] = (beat.get("counts") or {}).get(
        "last_gap_seconds", 0)
    out["can_turn_on"] = not out["running"]
    out["can_turn_off"] = bool(out["installed"]
                               and (out["enabled"] or out["running"]))
    out["can_uninstall"] = bool(out["installed"])
    out["kalshi_paused"] = out.get("kalshi_paused_until", 0) > now
    lanes = out.get("lanes") or {}
    if lanes:
        out["lanes_text"] = " · ".join(
            lanes[k]["text"] for k in ("coins", "kalshi-15m",
                                       "kalshi-longer", "gaps")
            if k in lanes)
        if out["kalshi_paused"]:
            out["lanes_text"] += (" · Kalshi paused until %s, coins "
                                  "keep running" % _local_time(
                                          out["kalshi_paused_until"], with_zone=True))
    else:
        out["lanes_text"] = ""
    out["last_check_clock"] = (_local_time(out["last_check"], with_zone=True)
        if out["last_check"] else "")
    out["text"] = _status_text(out)
    if out["lanes_text"]:
        out["text"] += " " + out["lanes_text"] + "."
    return out


def _status_text(s):
    if not s["installed"]:
        return ("Background watcher is not installed. Recording only "
                "runs while the app is open. Turn watcher on "
                "installs it and starts it in that one click.")
    if not s["enabled"]:
        return ("Background watcher is installed but off. Recording "
                "only runs while the app is open.")
    if not s["running"]:
        return ("Background watcher is on, but it is not running "
                "right now. It starts by itself at login, or turn "
                "it off and on here to start it now.")
    if s["farm_stopped"] and s["recording"]:
        return ("Background watcher is running with Emergency Stop "
                "on: no new trades or work. Coins stay watched; "
                "Kalshi only while its price feed answers -- the "
                "lane line below says which.")
    if not s["recording"]:
        return ("Background watcher is running. Kalshi recording "
                "is off; coins and records keep their own checks.")
    age = s["age_seconds"]
    when = ("just now" if age is not None and age < 90 else
            "about %d minutes ago" % round(age / 60) if age else
            "not yet")
    text = ("Background watcher is on and running. Last check %s, "
            "one check a minute, app open or closed." % when)
    if s["last_gap_seconds"]:
        text += (" Last gap was about %d minutes (computer off or "
                 "asleep); it checked once and carried on, with no "
                 "catch-up burst." % round(s["last_gap_seconds"] / 60))
    return text


# -- install / on / off / remove, all from a click -------------------------

def install_watcher(app_dir=None, data_dir=None, python=None, *, home=None,
                    runner=None, which=None):
    """Write the watcher file. A fresh install is OFF; a reinstall
    keeps the choice already made. Returns the status dict. A Farm
    alone also works: the app folder and python are this file's own."""
    if _is_farm(app_dir):
        app_dir, data_dir = None, data_dir or app_dir
    app, data = _app_dir(app_dir), _data_dir(data_dir, home)
    python = _abs(python) if python else Path(sys.executable)
    try:
        for p in (app, data, python):
            _check_path(p)
        if not (app / "agent_farm" / "watcher.py").exists():
            raise ValueError("The watcher file is not in the app "
                             "folder (%s), so nothing was installed."
                             % (app / "agent_farm"))
        data.mkdir(parents=True, exist_ok=True)
        service, auto = _service_path(home), _autostart_path(home)
        was_on = (auto.exists() and _autostart_enabled(auto)) or \
            _wants_link(home).exists()
        method = None
        if IS_WINDOWS:
            prior = _schtasks_state(runner)
            xml_path = data / TASK_XML_NAME
            xml_path.write_bytes(task_xml(
                app, data, python,
                enabled=bool(prior and prior["enabled"])
            ).encode("utf-16"))
            rc, _, err = _schtasks(
                ["/Create", "/TN", TASK_NAME, "/XML", str(xml_path),
                 "/F"], runner)
            if rc == 0:
                method = "schtasks"
            else:
                raise ValueError(
                    "the task scheduler refused the watcher task: %s"
                    % (err or "no reason given").strip()[-400:])
        if method is None and systemd_available(runner, which):
            _write(service, service_text(app, data, python))
            rc, _, err = _systemctl(["daemon-reload"], runner)
            if rc == 0:
                method = "systemd"
                if auto.exists():
                    # One watcher, one owner. A choice already made
                    # in autostart is carried over, never dropped
                    # and never invented.
                    carried = _autostart_enabled(auto)
                    auto.unlink()
                    if carried and not _systemd_state(home, runner)["enabled"]:
                        _systemctl(["enable", "--now", SERVICE], runner)
            else:
                service.unlink(missing_ok=True)
        if method is None:
            method = "autostart"
            _write(auto, autostart_text(app, data, python,
                                        enabled=bool(was_on)), 0o755)
        _write(data / "watcher-install.json", json.dumps(
            {"app_dir": str(app), "data_dir": str(data),
             "python": str(python), "method": method}, indent=1) + "\n")
    except Exception as e:
        s = watcher_status(data, home=home, runner=runner, which=which)
        s.update(ok=False, error=str(e),
                 text="The background watcher was not installed: %s" % e)
        return s
    return watcher_status(data, home=home, runner=runner, which=which)


def set_watcher(on, app_dir=None, data_dir=None, python=None, *, home=None,
                runner=None, which=None, popen=None, _kill=None):
    """The GUI switch. On installs first if needed, starts it now
    and at every login. Off stops it now and at future logins; the
    file stays, so on again is one click. Neither touches the
    recording or farm-stop choices -- those stay yours, separately.
    ``set_watcher(farm, on)`` works too, the way the window calls it."""
    if _is_farm(on):
        on, app_dir, data_dir = app_dir, None, data_dir or on
    data = _data_dir(data_dir, home)
    status = watcher_status(data, home=home, runner=runner, which=which)
    if on and (not status["installed"] or app_dir is not None
               or python is not None):
        status = install_watcher(app_dir, data, python, home=home, runner=runner, which=which)
        if not status["ok"] or not status["installed"]:
            return status
    if not status["installed"]:
        status.update(ok=True, text="The background watcher is not "
                      "installed, so there is nothing to turn off.")
        return status
    error = ""
    try:
        if status["method"] == "schtasks":
            if on:
                rc, _, err = _schtasks(
                    ["/Change", "/TN", TASK_NAME, "/ENABLE"], runner)
                if rc != 0:
                    error = (err or "the task scheduler refused"
                             ).strip()[-400:]
                else:
                    rc, _, err = _schtasks(["/Run", "/TN", TASK_NAME],
                                           runner)
                    if rc != 0 and not _watcher_pid(data):
                        _launch(data, popen)  # now, not only at login
                        for _ in range(40):
                            if _watcher_pid(data):
                                break
                            time.sleep(0.05)
            else:
                _schtasks(["/End", "/TN", TASK_NAME], runner)
                rc, _, err = _schtasks(
                    ["/Change", "/TN", TASK_NAME, "/DISABLE"], runner)
                _stop_process(data, _kill)
                if rc != 0:
                    error = (err or "the task scheduler refused"
                             ).strip()[-400:]
        elif status["method"] == "systemd" and status["systemd_available"]:
            args = (["enable", "--now", SERVICE] if on
                    else ["disable", "--now", SERVICE])
            rc, _, err = _systemctl(args, runner)
            if rc != 0:
                error = (err or "the service manager refused").strip()[-400:]
        elif status["method"] == "autostart":
            _set_autostart_enabled(_autostart_path(home), bool(on))
            if on and not _watcher_pid(data):
                _launch(data, popen)       # now, not only at login
                # Wait for the process to say who it is, so the first
                # answer is never "on but not running" a second early.
                for _ in range(40):
                    if _watcher_pid(data):
                        break
                    time.sleep(0.05)
            elif not on:
                _stop_process(data, _kill)
        else:
            error = ("the computer's service manager is not answering, "
                     "so the switch could not be changed right now")
    except Exception as e:
        error = str(e)
    out = watcher_status(data, home=home, runner=runner, which=which)
    if error:
        out.update(ok=False, error=error,
                   text="The background watcher could not be turned %s: %s"
                        % ("on" if on else "off", error))
    return out


def uninstall_watcher(data_dir=None, *, home=None, runner=None, which=None,
                      _kill=None):
    """Stop it, remove its files, keep every recorded row."""
    data = _data_dir(data_dir, home)
    if IS_WINDOWS:
        if schtasks_available(runner, which):
            _schtasks(["/End", "/TN", TASK_NAME], runner)
            _schtasks(["/Delete", "/TN", TASK_NAME, "/F"], runner)
        _stop_process(data, _kill)
        for path in (data / "watcher-install.json", data / "watcher.pid",
                     data / TASK_XML_NAME):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        out = watcher_status(data, home=home, runner=runner, which=which)
        out["text"] = ("Background watcher removed. Every recorded row "
                       "is kept; recording now runs only while the app "
                       "is open.")
        return out
    if systemd_available(runner, which) and _service_path(home).exists():
        _systemctl(["disable", "--now", SERVICE], runner)
    _stop_process(data, _kill)
    for path in (_service_path(home), _autostart_path(home),
                 _wants_link(home), data / "watcher-install.json",
                 data / "watcher.pid"):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if systemd_available(runner, which):
        _systemctl(["daemon-reload"], runner)
    out = watcher_status(data, home=home, runner=runner, which=which)
    out["text"] = ("Background watcher removed. Every recorded row "
                   "is kept; recording now runs only while the app "
                   "is open.")
    return out


# -- the loop ------------------------------------------------------------------

def _make_farm(data):
    if __package__:
        from .core import Farm
    else:   # run as the file itself, the way the service starts it
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_farm.core import Farm
    return Farm(data)


def _refresh_pause(farm):
    """A 429 pause earned by the app window binds this process too."""
    getter = getattr(getattr(farm.trading, "client", None), "getter", None)
    if hasattr(getter, "set_kalshi_pause"):
        def num(key):
            try:
                return float(farm.get_setting(key, "") or 0)
            except ValueError:
                return 0.0
        getter.set_kalshi_pause(num("trading_kalshi_paused_until"),
                                num("trading_kalshi_429_streak"))


def _sync_alerts(farm, now, notifier=None):
    """The live engine-alert sync, found the same way the farm is:
    this file also runs as itself, with no package around it.
    Broken records stay loud: the records chain is re-verified and
    every unresolved engine alert rides in the heartbeat until it
    resolves. (The old exit-approval alert sync was removed with
    its apparatus in the v2.4.2 merge; planned sells need no
    alert, and the only manual close is his Kill button.)"""
    if __package__:
        from .alerts import engine_alerts, sync_record_alerts
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_farm.alerts import engine_alerts, sync_record_alerts
    sync_record_alerts(farm, now=now)
    rows = engine_alerts(farm, now=now)
    return {"new": [], "count": len(rows), "urgent": bool(rows),
            "banner": rows[0]["text"] if rows else "",
            "alerts": rows}


def _real_cycle(farm):
    """realexec.real_cycle, found the same way. It no-ops instantly
    off Windows / in paper mode; the import is the only cost here."""
    if __package__:
        from .realexec import real_cycle
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_farm.realexec import real_cycle
    return real_cycle(getattr(farm, "data_dir"))


def watcher_owns_cycles(farm, now=None):
    """True when a live watcher is the worker for this farm's
    cycles, from its own heartbeat row: the watcher beats once a
    cycle, and GAP_SECONDS is the program's own bound for calling
    that silence a gap. The app window reads this before running
    any farm cycle in-process (v2.4.2 merge, XP stall evidence):
    while the watcher owns the cycles the window is a viewer of
    the watcher's record, not a second worker racing it for the
    same database on the same disk. No heartbeat row, a stale
    one, or any read problem means the watcher is not the owner
    and the window keeps its standalone behaviour."""
    now = time.time() if now is None else now
    try:
        row = farm.one(
            "SELECT * FROM lane_heartbeat WHERE lane='watcher'")
    except Exception:
        return False
    if not row or not row.get("last_check"):
        return False
    try:
        age = float(now) - float(row["last_check"])
    except (TypeError, ValueError):
        return False
    return -GAP_SECONDS <= age <= GAP_SECONDS


def watcher_cycle(farm, now=None, notifier=None):
    """One minute of the watcher: at most one recording poll, always
    one heartbeat. Never raises for a poll problem."""
    now = time.time() if now is None else now
    _cycle_t0 = time.monotonic()
    old = farm.one("SELECT * FROM lane_heartbeat WHERE lane='watcher'")
    counts = {}
    if old:
        try:
            counts = json.loads(old.get("counts_json") or "{}")
        except Exception:
            counts = {}
    gap = 0.0
    if old and old.get("last_check") and now - old["last_check"] > GAP_SECONDS:
        gap = now - old["last_check"]
        counts["gaps"] = int(counts.get("gaps") or 0) + 1
        counts["last_gap_seconds"] = round(gap)
        try:
            farm.ex("CREATE TABLE IF NOT EXISTS watcher_gaps("
                    "id INTEGER PRIMARY KEY, started REAL, ended REAL, "
                    "seconds REAL, note TEXT DEFAULT '')")
            farm.ex("INSERT INTO watcher_gaps(started,ended,seconds,note) "
                    "VALUES(?,?,?,?)",
                    (old["last_check"], now, gap,
                     "computer off, asleep, or watcher not running"))
        except Exception:
            pass
    counts["cycles"] = int(counts.get("cycles") or 0) + 1
    # Cycle watchdog (v2.4.7, audit §2.4): the 2026-12-20 stall
    # (17:27-17:55, SIGTERM-resistant) left no record of WHERE the
    # cycle stopped -- only a gap noticed afterwards. Each cycle
    # now writes its start here first and stamps its finish at the
    # end; a cycle that starts and never finishes leaves an open
    # row with its exact start time, so the next stall is
    # self-evident in the record instead of inferred from a gap.
    cycle_log_id = None
    steps = {}
    try:
        farm.ex("CREATE TABLE IF NOT EXISTS watcher_cycle_log("
                "id INTEGER PRIMARY KEY, started REAL, finished REAL, "
                "status TEXT DEFAULT '', "
                "coordinator_seconds REAL, poll_seconds REAL, "
                "alerts_seconds REAL, real_seconds REAL, "
                "bookkeeping_seconds REAL, total_seconds REAL)")
        # Step columns (v2.4.19, audit P3): a cycle that takes
        # minutes must name its slow step in its own record. An
        # older log gains the columns in place and keeps every
        # row -- added, never rebuilt, like every migration here.
        have_cols = [r[1] for r in farm.db.execute(
            "PRAGMA table_info(watcher_cycle_log)")]
        for col in ("coordinator_seconds", "poll_seconds",
                    "alerts_seconds", "real_seconds",
                    "bookkeeping_seconds", "total_seconds"):
            if col not in have_cols:
                farm.db.execute(
                    "ALTER TABLE watcher_cycle_log ADD COLUMN "
                    "%s REAL" % col)
        cycle_log_id = farm.ex(
            "INSERT INTO watcher_cycle_log(started) VALUES(?)", (now,))
        counts["cycle_started_ts"] = now
    except Exception:
        cycle_log_id = None
    gap_text = ("" if not gap else
                " Gap of about %d minutes before this check (computer "
                "off, asleep, or the watcher not running); no "
                "catch-up burst was made." % round(gap / 60))

    stopped = farm.trading.is_stopped()
    counts["farm_stopped"] = stopped
    # Recording off is off, with the one exception the trading
    # check itself makes: a stop with a trade already in still
    # watches that trade, app open or closed. Nothing new is
    # scanned or judged, and nothing open means no requests.
    # The Records Keeper is never run here: a daily integrity
    # pass inside the minute check is how a poll times out. It has
    # its own thread and connection below.
    watching = bool(stopped and farm.trading.open_trades()["total"])
    skipped = ""
    counts["watching_open"] = watching
    if False:   # Kalshi off never shuts down coins or records
        pass
    else:
        polled = True
        counts["polls"] = int(counts.get("polls") or 0) + 1
        _poll_t0 = None
        try:
            # Level 1 first (architecture.py): the coordinator
            # compiles every platform and trade and distributes
            # the snapshot to the analyzer teams and pickers,
            # THEN the lanes pick from it. Throttled to one
            # compile a minute across app and watcher.
            _coord_t0 = time.monotonic()
            try:
                if __package__:
                    from .architecture import coordinator_cycle
                else:
                    from agent_farm.architecture import (
                        coordinator_cycle)
                coordinator_cycle(farm, now)
            except Exception as e:
                # Never silent (v2.4.7, audit §4.3): a dead
                # coordinator used to be swallowed here, so the
                # watcher quietly fell back to the recording poll
                # alone and its heartbeat still read ok. The
                # failure is now in this cycle's counts and detail
                # and on the coordinator's own heartbeat row, where
                # the monitor reads lane errors.
                coordinator_error = "%s: %s" % (type(e).__name__, e)
                counts["coordinator_error"] = coordinator_error
                try:
                    farm.trading.heartbeat(
                        "coordinator", "error",
                        "Coordinator cycle failed (%s). The watcher "
                        "fell back to the recording poll alone for "
                        "this check." % coordinator_error,
                        {"error": coordinator_error},
                        now=now, ok=False)
                except Exception:
                    pass
            steps["coordinator_seconds"] = round(
                time.monotonic() - _coord_t0, 2)
            counts["coordinator_seconds"] = steps[
                "coordinator_seconds"]
            _refresh_pause(farm)
            _poll_t0 = time.monotonic()
            r = farm.trading.recording_poll(now=now)
            counts["cycle_seconds"] = round(
                time.monotonic() - _poll_t0, 2)
        except Exception as e:
            status, ok, skipped = "error", False, "that check failed"
            detail = ("That check hit a problem (%s: %s). Everything "
                      "saved stays saved and the next minute tries "
                      "again." % (type(e).__name__, e))
        else:
            skipped = getattr(r, "skipped", "") or ""
            errors = list(getattr(r, "errors", None) or [])
            counts["snapshot"] = bool(getattr(r, "snapshot", None))
            counts["errors"] = len(errors)
            if "429" in skipped or "paused" in skipped.lower():
                # Only Kalshi is paused; the coin check in the same
                # poll and the records thread kept running.
                status, ok, detail = "kalshi-paused", True, skipped
            elif skipped:
                # The window (or a slow check) already has this
                # minute. That is the lock doing its job, not a gap.
                status, ok, detail = "ok", True, skipped
            else:
                # The poll returned, so the watcher cycle itself
                # completed. A lane with nothing (Kalshi listing no
                # 15-minute window, live 2026-12-17) keeps its own
                # honest lane error; inheriting it here marked a
                # running watcher broken while every other lane ran.
                # Only a poll that raises, above, is a watcher error.
                status, ok = "ok", True
                detail = ("Checked once, app open or closed. "
                          "Next check in a minute."
                          + (" Lane problem: " + "; ".join(errors)
                             if errors else ""))
        steps["poll_seconds"] = round(
            time.monotonic() - _poll_t0, 2) if _poll_t0 is not None \
            else 0.0
        counts["poll_seconds"] = steps["poll_seconds"]
    if counts.get("coordinator_error"):
        # The coordinator failure stays visible in the watcher's
        # own heartbeat text too, not only in counts (v2.4.7).
        detail += (" Coordinator problem: %s."
                   % counts["coordinator_error"])
    if stopped and polled:
        # Emergency Stop blocks what is new inside the trading
        # check; this poll exists so open trades are never abandoned.
        if status == "ok":
            status = "stopped"
        detail = ("Emergency Stop is on -- no new trades or work. "
                  "Coins stay watched; Kalshi cannot be checked "
                  "while its pause lasts. "
                  + detail)
    detail += gap_text
    # Engine alerts sync here, app open or closed: broken records
    # and other real engine events stay loud in the heartbeat until
    # they resolve. The sync swallows its own problems; this guard
    # is for the import.
    _alerts_t0 = time.monotonic()
    try:
        alerts = _sync_alerts(farm, now, notifier)
    except Exception as e:
        alerts = {"new": [], "count": 0, "urgent": False, "banner": "",
                  "error": "%s: %s" % (type(e).__name__, e)}
    steps["alerts_seconds"] = round(time.monotonic() - _alerts_t0, 2)
    counts["alerts_seconds"] = steps["alerts_seconds"]
    counts["engine_alerts_waiting"] = alerts.get("count", 0)
    counts["engine_alerts_new"] = len(alerts.get("new") or [])
    if alerts.get("urgent"):
        detail = alerts["banner"] + " " + detail
    # Real-money pass (Windows build only): refresh open real
    # orders and run planned exits. realexec refuses instantly
    # anywhere but Windows with a real lane on, so on Linux and in
    # paper mode this costs one import check and does nothing.
    _real_t0 = time.monotonic()
    try:
        real_summary = _real_cycle(farm)
        if real_summary:
            counts["real_refreshed"] = real_summary.get("refreshed", 0)
            counts["real_exits"] = real_summary.get("exits_sent", 0)
    except Exception:
        pass
    steps["real_seconds"] = round(time.monotonic() - _real_t0, 2)
    counts["real_seconds"] = steps["real_seconds"]
    # The bookkeeping tail: everything from here to the log
    # finish (the heartbeat write rides after it, inside the
    # total). A slow tail now names itself too.
    _book_t0 = time.monotonic()
    if cycle_log_id is not None:
        try:
            finished_ts = time.time()
            steps["bookkeeping_seconds"] = round(
                time.monotonic() - _book_t0, 2)
            counts["bookkeeping_seconds"] = steps[
                "bookkeeping_seconds"]
            steps["total_seconds"] = round(
                time.monotonic() - _cycle_t0, 2)
            counts["total_seconds"] = steps["total_seconds"]
            farm.ex("UPDATE watcher_cycle_log SET finished=?, "
                    "status=?, coordinator_seconds=?, "
                    "poll_seconds=?, alerts_seconds=?, "
                    "real_seconds=?, bookkeeping_seconds=?, "
                    "total_seconds=? WHERE id=?",
                    (finished_ts, status,
                     steps.get("coordinator_seconds"),
                     steps.get("poll_seconds"),
                     steps.get("alerts_seconds"),
                     steps.get("real_seconds"),
                     steps.get("bookkeeping_seconds"),
                     steps.get("total_seconds"), cycle_log_id))
            counts["cycle_finished_ts"] = finished_ts
        except Exception:
            pass
    farm.trading.heartbeat("watcher", status, detail, counts,
                           now=now, ok=ok)
    return {"ts": now, "status": status, "ok": ok, "polled": polled,
            "gap_seconds": gap, "detail": detail, "counts": counts,
            "alerts": alerts, "skipped": skipped}


def history_between_polls(farm, seconds_left, now=None):
    """One small due history slice, if this minute can afford it.

    Shared by the watcher loop and the app window's poll thread,
    so both keep the same manners: recording on, at least
    HISTORY_MIN_LEFT_SECONDS of the minute still in hand, a time
    budget that ends HISTORY_RESERVE_SECONDS before the next
    check, and a small request cap. Emergency Stop and a saved
    429 pause are the slice's own business and make zero
    requests; not due is zero too. Never raises -- a history
    problem must not kill recording -- and returns the slice
    result, or None when this minute could not afford it. Honest
    bound: projections cannot make a hung feed answer, which is
    what the reserve is for; a feed that keeps retrying past its
    own timeout can still eat into the next minute, and the loop
    then checks once, with no catch-up burst."""
    if farm.get_setting("trading_recording") != "1" \
            or seconds_left < HISTORY_MIN_LEFT_SECONDS:
        return None
    budget = min(HISTORY_MAX_BUDGET_SECONDS,
                 seconds_left - HISTORY_RESERVE_SECONDS)
    if budget <= 0:
        return None
    plan = farm.trading.open_trade_check_plan(now) \
        if hasattr(farm.trading, "open_trade_check_plan") else {}
    if plan.get("busy"):
        return {"kalshi_requests": 0, "skipped": True,
                "detail": "A Kalshi trade is pending or open, so "
                          "history yields this minute to it."}
    try:
        _refresh_pause(farm)
        out = farm.trading.history_due_slice(
            now=now, max_kalshi_requests=HISTORY_REQUESTS_PER_SLICE,
            budget_seconds=budget)
        if out:
            try:
                farm.swarm.record_live_work("history_download", out,
                                            started=now)
            except Exception:
                pass
        return out
    except Exception as e:
        return {"kalshi_requests": 0, "error": "%s: %s"
                % (type(e).__name__, e),
                "detail": "The history slice between checks hit a "
                          "problem (%s: %s). Recording carries on "
                          "and a later light minute tries again."
                          % (type(e).__name__, e)}


def polymarket_between_polls(farm, seconds_left, now=None, lane=None):
    """One due Polymarket paper check, if this minute can afford it.

    Shared by the watcher loop, the app window and the VM minute
    hook, so all keep the same manners: the minute check (Kalshi
    and coins) always goes first, a busy Kalshi trade keeps the
    minute, at least POLYMARKET_MIN_LEFT_SECONDS must still be in
    hand, and the lane's own deadline, five-minute cadence, request
    budget and timed pause decide the rest. Not due, paused,
    stopped or too little time is zero requests. Kalshi recording
    being off or paused does not stop Polymarket, and a Polymarket
    problem never raises into recording: it comes back as a plain
    dict and the next due minute tries again. Returns the lane
    result, or None when nothing was due or affordable."""
    if seconds_left < POLYMARKET_MIN_LEFT_SECONDS:
        return None
    now = time.time() if now is None else now
    try:
        plan = farm.trading.open_trade_check_plan(now) \
            if hasattr(farm.trading, "open_trade_check_plan") else {}
    except Exception:
        plan = {}
    busy = bool(plan.get("busy"))
    try:
        if lane is None:
            if __package__:
                from .polymarket import PolymarketLane
            else:
                sys.path.insert(
                    0, str(Path(__file__).resolve().parent.parent))
                from agent_farm.polymarket import PolymarketLane
            lane = PolymarketLane(farm)
        if not lane.due(now):
            return None
        if busy and not lane._paper_rows(("open",)):
            return {"lane": "polymarket", "ok": True, "requests": 0,
                    "status": "skipped",
                    "text": "A Kalshi trade is pending or open, so "
                            "Polymarket discovery yields this minute "
                            "and stays due."}
        return lane.poll_cycle(
            now=now, care_only=busy,
            deadline_ts=now + seconds_left - POLYMARKET_RESERVE_SECONDS)
    except Exception as e:
        return {"lane": "polymarket", "ok": False, "requests": None,
                "status": "error",
                "error": "%s: %s" % (type(e).__name__, e),
                "text": "The Polymarket check between minutes hit a "
                        "problem (%s: %s). Kalshi, coins and records "
                        "carry on and a later due minute tries again."
                        % (type(e).__name__, e)}


def polymarket_guaranteed_turn(farm, now=None, lane=None):
    """The Polymarket lane's guaranteed turn, owed by the watcher
    loop itself when the minute tail could not afford it.

    The tail offers the lane only a quiet slot with at least
    POLYMARKET_MIN_LEFT_SECONDS of the minute still in hand, so on
    a slow network -- the minute check eating the whole minute,
    every minute -- a due lane silently never runs: live on XP
    2026-12-19 it made zero attempts in over three hours while
    due() said due the whole time. This is the loop making good on
    the turn instead: when the lane is due and not stopped, it is
    offered one run with POLYMARKET_GUARANTEED_SECONDS of room
    outright, so a slow minute can delay its start but never skip
    it for hours. The offer itself spends nothing and changes no
    manners: due() already refuses while the lane's own timed
    pause lasts, a stopped lane (Emergency Stop, or the lane's
    own switch off) is not offered at all, and the run is
    polymarket_between_polls under the same deadline, budget and
    busy-yield rules as a tail run. Returns the lane result, or
    None when no turn was owed. Never raises."""
    now = time.time() if now is None else now
    try:
        if lane is None:
            if __package__:
                from .polymarket import PolymarketLane
            else:
                sys.path.insert(
                    0, str(Path(__file__).resolve().parent.parent))
                from agent_farm.polymarket import PolymarketLane
            lane = PolymarketLane(farm)
        if lane._stopped() or not lane.due(now):
            return None
    except Exception:
        return None
    return polymarket_between_polls(
        farm, POLYMARKET_GUARANTEED_SECONDS, now=now, lane=lane)


def phase2_between_polls(farm, seconds_left, now=None):
    """One maker-lane + cross-platform pass, if this minute can
    afford it.

    Local saved data only, plus the public PredictIt snapshot at
    most once an hour through its own persisted-pause fetch
    (maker_lane.predictit_observations). The maker lane quotes
    and fills from books already saved by the paced lanes; the
    cross-platform scan reads saved observations. Never raises
    into recording: a problem comes back as a plain dict and the
    next minute tries again."""
    if seconds_left < 15:
        return None
    now = time.time() if now is None else now
    try:
        if __package__:
            from . import maker_lane
        else:
            sys.path.insert(
                0, str(Path(__file__).resolve().parent.parent))
            from agent_farm import maker_lane
        obs, note = maker_lane.predictit_observations(farm, now)
        maker_out = maker_lane.MakerLane(farm).cycle(now)
        cross = maker_lane.cross_scan_cycle(farm, now, obs)
        return {"lane": "phase2", "ok": True, "maker": maker_out,
                "cross": cross, "predictit": note,
                "text": maker_out["text"] + " " + cross["text"]
                        + ((" " + note) if note else "")}
    except Exception as e:
        return {"lane": "phase2", "ok": False,
                "error": "%s: %s" % (type(e).__name__, e),
                "text": "The maker/cross-platform pass hit a "
                        "problem (%s: %s). Recording carries on "
                        "and a later minute tries again."
                        % (type(e).__name__, e)}


def _subminute_tail(farm, started, due, clock, wait, stop,
                    history=True, can_history=True):
    """Polymarket when due, then history only when no Kalshi trade
    is busy, then open-trade slots at started+20s/+40s. Bounded by
    ``due``; never a catch-up burst (missed slots collapse to one
    check)."""
    out = {"history": None, "polymarket": None, "open_checks": [],
           "phase2": None}
    if history and can_history and not stop.is_set():
        # Polymarket first: it is due one minute in five and bounded
        # to six requests, while history is due far more often and
        # keeps its own thirty-second gate on whatever is left.
        out["polymarket"] = polymarket_between_polls(
            farm, due - clock(), now=clock())
        if out["polymarket"] and (out["polymarket"].get("requests")
                                  or out["polymarket"].get("error")):
            print("DUBHUB polymarket: %s"
                  % out["polymarket"].get("text", ""), flush=True)
        out["history"] = history_between_polls(
            farm, due - clock(), now=clock())
        if out["history"] and (out["history"].get("kalshi_requests")
                               or out["history"].get("error")):
            print("DUBHUB history: %s"
                  % out["history"].get("detail", ""), flush=True)
        if not stop.is_set():
            out["phase2"] = phase2_between_polls(
                farm, due - clock(), now=clock())
            p2 = out["phase2"] or {}
            if p2.get("error") or (p2.get("maker") or {}).get(
                    "fills") or (p2.get("cross") or {}).get(
                    "trades"):
                print("DUBHUB phase2: %s" % p2.get("text", ""),
                      flush=True)
    next_open = started + OPEN_CHECK_SECONDS
    while not stop.is_set() and clock() < due:
        if clock() >= next_open:
            if clock() < due - OPEN_CHECK_RESERVE_SECONDS:
                try:
                    _refresh_pause(farm)
                    out["open_checks"].append(
                        farm.trading.open_trade_poll(now=clock()))
                except Exception:
                    pass
            while next_open <= clock():
                next_open += OPEN_CHECK_SECONDS
            continue
        step = min(5.0, due - clock(), next_open - clock())
        if step <= 0:
            break
        wait(step)
    return out


def vm_minute_tail(farm, started, deadline=None, clock=time.time,
                   sleeper=time.sleep, history=True):
    """Bounded tail for a fresh-process minute hook, IF the hook
    can stay alive inside its minute. Call after recording_poll
    with a deadline that still leaves the hook's own records and
    heartbeat time (default started+50s). It sleeps to the +20s/
    +40s open slots or runs one history slice when nothing is
    busy; it never starts a check inside the last 12 seconds and
    never exceeds the trading ledger. If the hook must exit right
    after the poll, do not call this: the VM is then honestly
    minute-cadence, and only the long-lived watcher/app gets
    sub-minute checks."""
    due = started + 50.0 if deadline is None else deadline
    return _subminute_tail(farm, started, due, clock, sleeper,
                           threading.Event(), history=history)


_RECORDS_WAKE = threading.Event()
_RECORDS_WAKE_KINDS = ("settlement", "grading", "lane_error",
                       "db_threshold", "records_failure")


def _on_program_event(kind, payload):
    """events.py subscriber: an alert fired in this process
    wakes the records thread at that moment.

    The keeper's pass is where the history crew and the
    maintenance workers live; their real trigger is the event
    (a settlement or grading landed, a lane errored, the
    database crossed its line), and this wake is how the
    sleeping thread hears it when it happens instead of at
    its cadence boundary. The cadence below remains only as
    the backstop for anything that arrived without an event
    (including alerts fired by the app process, whose thread
    this is not)."""
    if kind in _RECORDS_WAKE_KINDS:
        _RECORDS_WAKE.set()


def _records_wait(stop, seconds):
    """Wait out a records cadence, waking early on an event.

    Returns True when the watcher is stopping. Slices the wait
    so the wake flag is seen within a second of the alert."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return bool(stop.is_set())
        if stop.wait(min(remaining, 1.0)):
            return True
        if _RECORDS_WAKE.is_set():
            _RECORDS_WAKE.clear()
            return False


def _records_loop(data, stop, interval=RECORDS_SECONDS,
                  initial=RECORDS_FIRST_SECONDS, runner=None):
    """The Records Keeper, beside the minute check, never in it.

    Its own thread and its own Farm -- a separate database
    connection and lock, so a keeper pass cannot hold the poll's
    lock for a second -- with the bounded pass records.py owns
    (row and time budget, one short commit a trade, cross-process
    lock, verified backup before dedupe). The pass runs when its
    work arrives: an in-process alert wakes this loop at once
    (see _on_program_event); the three-minute cadence is the
    named backstop, not the trigger. A failed pass is said
    plainly and tried again next cadence; it never kills the
    watcher and never touches a trade."""
    try:
        if __package__:
            from . import events as _events
        else:
            from agent_farm import events as _events
        _events.subscribe(_on_program_event)
    except Exception:
        pass
    if _records_wait(stop, initial):
        return
    farm = None
    try:
        while not stop.is_set():
            try:
                if runner is not None:
                    runner()
                else:
                    if farm is None:
                        farm = _make_farm(data)
                    if __package__:
                        from .records import RecordsKeeper
                    else:
                        from agent_farm.records import RecordsKeeper
                    out = RecordsKeeper(farm).background_pass(
                        seconds=RECORDS_BUDGET_SECONDS,
                        picks=RECORDS_PICKS_PER_PASS)
                    print("DUBHUB records: %s" % out["text"],
                          flush=True)
            except Exception as e:
                print("DUBHUB records: that pass hit a problem "
                      "(%s: %s). Everything saved stays saved and "
                      "the next pass tries again."
                      % (type(e).__name__, e), flush=True)
            if _records_wait(stop, interval):
                break
    finally:
        if farm is not None:
            try:
                farm.db.close()
            except Exception:
                pass


def _sink_none_streams(data):
    """Point missing console streams at watcher.log.

    The Windows task runs pythonw.exe, which provides no console:
    sys.stdout/sys.stderr are None and the first print() in the
    loop raises, killing the watcher after one cycle (the GUI
    launcher already sinks its streams; the watcher never got the
    same treatment).  A real console is left exactly as it is.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return None
    try:
        data.mkdir(parents=True, exist_ok=True)
        sink = open(data / "watcher.log", "a", buffering=1,
                    encoding="utf-8", errors="replace")
    except Exception:
        return None
    if sys.stdout is None:
        sys.stdout = sink
    if sys.stderr is None:
        sys.stderr = sink
    return sink


def run_watcher(data_dir=None, once=False, *, interval=POLL_SECONDS, farm=None,
                clock=time.time, sleeper=None, stop_event=None,
                max_cycles=None, records=True, history=True,
                _records_runner=None,
                _records_initial=RECORDS_FIRST_SECONDS):
    """One poll a minute until stopped. A check that runs long never
    causes a burst: the next check is simply the next one."""
    data = _abs(farm.data_dir) if farm is not None else _data_dir(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    _sink_none_streams(data)
    handle = open(data / "watcher.lock", "a+", encoding="utf-8")
    try:
        lock_handle(handle, nonblocking=True)
    except BlockingIOError:
        handle.close()
        return {"ran": False, "cycles": 0,
                "reason": "Another background watcher is already "
                          "running, so this one stopped. One watcher, "
                          "one check a minute."}
    stop = stop_event or threading.Event()
    records_stop, records_thread = threading.Event(), None
    own_farm, old_handlers = farm is None, {}
    last, cycles, said = None, 0, None
    try:
        _write_pid_file(data)
        if farm is None:
            farm = _make_farm(data)
            # Joshua's rule (2026-12-24): a fresh build starts a
            # fresh book. Checked once, here, on the watcher's
            # own start (the service entry -- the only caller
            # that does not hand in a farm of its own), before
            # the records keeper or any cycle can touch the
            # book. A book created by this same build is left
            # exactly as it is, and the check never raises: a
            # fresh start that cannot prove its archive stops
            # the farm and records why, inside the check itself.
            _ensure_book = getattr(
                farm, "ensure_book_matches_version", None)
            if callable(_ensure_book):
                _ensure_book()
        if records and not once:
            # Beside the minute, never in it: see _records_loop.
            records_thread = threading.Thread(
                target=_records_loop,
                args=(data, records_stop),
                kwargs={"initial": _records_initial,
                        "runner": _records_runner},
                name="agent-farm-records", daemon=True)
            records_thread.start()
        if not once:
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    old_handlers[sig] = signal.signal(
                        sig, lambda *_: stop.set())
                except (ValueError, OSError):
                    pass        # not the main thread; the event still works
        while not stop.is_set():
            started = clock()
            last = watcher_cycle(farm, now=started)
            cycles += 1
            if (last["status"], last["detail"]) != said:
                print("DUBHUB watcher: %s" % last["detail"], flush=True)
                said = (last["status"], last["detail"])
            if once or (max_cycles and cycles >= max_cycles):
                break
            due = started + interval
            # History between minutes only when nothing Kalshi is
            # pending/open, never after a skipped check (another
            # process has this minute), then +20s/+40s open slots
            # anchored to the minute start. See _subminute_tail.
            tail = _subminute_tail(
                farm, started, due, clock,
                sleeper or stop.wait, stop, history=history,
                can_history=bool(last["polled"]
                                 and not last.get("skipped")))
            if history and not stop.is_set() \
                    and last["polled"] and not last.get("skipped") \
                    and not (tail or {}).get("polymarket"):
                # The tail never offered the Polymarket lane this
                # minute -- a heavy check left it too little room.
                # If the lane is due, the loop owes it its
                # guaranteed turn before the next minute, so slow
                # minutes delay it but can never starve it. A lane
                # the tail did offer (ran, yielded, or errored)
                # got its turn and is not offered twice.
                turn = polymarket_guaranteed_turn(farm, now=clock())
                if turn and (turn.get("requests")
                             or turn.get("error")):
                    print("DUBHUB polymarket: %s"
                          % turn.get("text", ""), flush=True)
        return {"ran": True, "cycles": cycles, "last": last}
    finally:
        records_stop.set()
        if records_thread is not None:
            # A pass already running is bounded and daemon; the
            # watcher never waits a minute on it to stop.
            records_thread.join(timeout=2)
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        try:
            if _pid_file_is_mine(data):
                (data / "watcher.pid").unlink()
        except OSError:
            pass
        if own_farm and farm is not None:
            try:
                farm.db.close()
            except Exception:
                pass
        unlock_handle(handle)
        handle.close()


def main(argv=None):
    p = argparse.ArgumentParser(
        description="DUBHUB background watcher. Started by the "
                    "app's own switch, never by hand.")
    p.add_argument("--data-dir", default=None)
    p.add_argument("--once", action="store_true")
    args = p.parse_args(argv)
    run_watcher(args.data_dir, once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
