"""The one place in DUBHUB that knows which operating system it is on.

Everything platform-shaped in the app routes through here, so the
rest of the code -- screens, trading, records, learning -- stays one
codebase with identical behaviour on Linux and Windows:

* where the data folder lives (``~/.local/share/agent-farm`` on
  Linux, ``%LOCALAPPDATA%\\agent-farm`` on Windows, with the exact
  same layout inside it, so the SQLite database file is the same
  file format on both and a copy opens on either);
* the cross-process file lock the recording poll, the Records
  Keeper, the watcher and the state files all share (``flock`` on
  POSIX, ``msvcrt.locking`` on Windows);
* opening a folder in the computer's file manager;
* starting a detached background process and checking on one;
* how much memory the computer really has;
* a Windows desktop toast, for the alert route.

``AGENT_FARM_DATA`` still wins over every default, on both systems,
exactly as it always has.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_POSIX = os.name == "posix"


# -- paths -----------------------------------------------------------------

def default_data_dir(home=None):
    """The app's data folder, no Farm required.

    With an explicit ``home`` the historic layout under that home is
    kept (that is how the Linux tests point the app at a scratch
    home). Without one, the platform default applies and
    ``AGENT_FARM_DATA`` wins, as it always has.
    """
    if home is not None:
        return (Path(home).expanduser().absolute()
                / ".local" / "share" / "agent-farm")
    env = os.environ.get("AGENT_FARM_DATA")
    if env:
        return Path(env).expanduser().absolute()
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "agent-farm"
        return Path.home() / "AppData" / "Local" / "agent-farm"
    return Path.home() / ".local" / "share" / "agent-farm"


# -- the shared cross-process file lock -------------------------------------
#
# POSIX flock locks the whole file and blocks until it is free.
# Windows msvcrt.locking locks a byte range from the current file
# position: byte 0 is locked here, which is the same single-writer
# guarantee for these lock files (they hold no data, they are only
# ever used as mutexes). The blocking Windows call (LK_LOCK) gives
# up after about ten seconds and raises OSError, where flock waits
# as long as it takes -- and some holders here are NOT short: the
# Kalshi state lock is held across a budget sleep and a network
# call, and restore waits on the recording-poll lock for a whole
# poll. So the blocking form retries the non-blocking call until
# it lands, which is flock's behaviour spelled in Windows. A
# holder that dies frees the lock on both systems.

def lock_handle(handle, nonblocking=False):
    """Take the exclusive lock on an open file handle.

    With ``nonblocking=True`` a held lock raises BlockingIOError,
    exactly what the POSIX call sites already catch. The blocking
    form waits indefinitely on both systems.
    """
    if IS_WINDOWS:
        import msvcrt
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if nonblocking:
                    raise BlockingIOError(
                        "the lock is held by another process")
                time.sleep(0.05)
    import fcntl
    fcntl.flock(handle, fcntl.LOCK_EX
                | (fcntl.LOCK_NB if nonblocking else 0))


def unlock_handle(handle):
    """Release a lock taken with lock_handle. Safe in finally blocks
    on both systems: an unheld Windows byte lock unlock is a no-op
    error, swallowed here the way flock's would be."""
    if IS_WINDOWS:
        import msvcrt
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except (OSError, ValueError):
            pass
        return
    import fcntl
    fcntl.flock(handle, fcntl.LOCK_UN)


# -- processes ---------------------------------------------------------------

def spawn_detached(cmd, log_handle=None, popen=None):
    """Start a background process that outlives this one and has no
    console/terminal of its own: a new session on POSIX, a detached
    process with its own group on Windows."""
    kwargs = dict(stdin=subprocess.DEVNULL, close_fds=True)
    if log_handle is not None:
        kwargs.update(stdout=log_handle, stderr=log_handle)
    if IS_WINDOWS:
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return (popen or subprocess.Popen)(cmd, **kwargs)


def terminate_process(pid):
    """Ask a process to stop: SIGTERM on both systems (on Windows
    os.kill with SIGTERM ends the process; the watcher treats it as
    its stop signal through its own handler where it can)."""
    import signal
    os.kill(pid, signal.SIGTERM)


def process_exe_path(pid):
    """The full path of the program a process is running, or None.

    Windows only (ctypes, no extra dependency): this is how the
    watcher proves a saved pid really is the watcher before anything
    is signalled -- pid numbers get reused on every system.
    """
    if not IS_WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        ok = kernel32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(size))
        return buf.value if ok else None
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid):
    """True when a process with this pid exists right now."""
    if not pid:
        return False
    if IS_WINDOWS:
        return process_exe_path(pid) is not None
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def is_link(path):
    """True for a symlink OR a Windows directory junction.

    The scans that refuse to follow links out of a picked folder
    checked is_symlink() only; a junction is not a symlink and
    os.walk(followlinks=False) still descends into one, so on
    Windows a junction could pull outside files into a backup or
    zip. os.path.isjunction exists on Python 3.12+ (both builds);
    the getattr keeps older interpreters answering False.
    """
    if Path(path).is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


# -- opening things and telling the person -----------------------------------

def open_path(path):
    """Open a file or folder the way a double-click would."""
    target = str(path)
    if IS_WINDOWS:
        os.startfile(target)            # noqa: S606 - the user's own folder
        return True
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, target])
    return True


# A Windows toast through PowerShell's WinRT access. Title and body
# travel through environment variables, never through the command
# text, so nothing in a market name can become script. Any failure
# comes back as a plain (False, detail): the in-app banner is always
# the other half of the route, exactly as on a Linux box with no
# notify-send.
_TOAST_SCRIPT = (
    "$ErrorActionPreference = 'Stop';"
    "[Windows.UI.Notifications.ToastNotificationManager,"
    " Windows.UI.Notifications, ContentType = WindowsRuntime]"
    " | Out-Null;"
    "$template = [Windows.UI.Notifications.ToastTemplateType]::"
    "ToastText02;"
    "$xml = [Windows.UI.Notifications.ToastNotificationManager]::"
    "GetTemplateContent($template);"
    "$texts = $xml.GetElementsByTagName('text');"
    "$texts.Item(0).AppendChild($xml.CreateTextNode("
    "$env:DUBHUB_TOAST_TITLE)) | Out-Null;"
    "$texts.Item(1).AppendChild($xml.CreateTextNode("
    "$env:DUBHUB_TOAST_BODY)) | Out-Null;"
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
    "[Windows.UI.Notifications.ToastNotificationManager]::"
    "CreateToastNotifier('DUBHUB').Show($toast);"
)


def windows_toast(title, body, runner=None):
    """One Windows desktop toast. Returns (sent, detail)."""
    env = dict(os.environ)
    env["DUBHUB_TOAST_TITLE"] = title
    env["DUBHUB_TOAST_BODY"] = body
    try:
        done = (runner or subprocess.run)(
            ["powershell", "-NoProfile", "-NonInteractive",
             "-Command", _TOAST_SCRIPT],
            capture_output=True, text=True, errors="replace",
            timeout=20, env=env)
    except Exception as e:
        return False, "the desktop notification did not run (%s)" \
            % type(e).__name__
    if getattr(done, "returncode", 1) == 0:
        return True, "Desktop notification sent."
    return False, "the desktop refused the notification"


def toast_available(which=None):
    if not IS_WINDOWS:
        return False
    return bool((which or _which)("powershell"))


def _which(name):
    import shutil
    return shutil.which(name)


# -- memory -------------------------------------------------------------------

def memory_info():
    """(total_bytes, available_bytes); (0, 0) when the system will
    not say -- the caller's own fallback, unchanged."""
    if IS_WINDOWS:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(stat)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(
                    ctypes.byref(stat)):
                return int(stat.ullTotalPhys), int(stat.ullAvailPhys)
        except Exception:
            pass
        return 0, 0
    total = available = 0
    try:
        for line in Path("/proc/meminfo").read_text(
                encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            if key == "MemTotal":
                total = int(value.strip().split()[0]) * 1024
            elif key == "MemAvailable":
                available = int(value.strip().split()[0]) * 1024
    except Exception:
        pass
    return total, available
