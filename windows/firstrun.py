"""Installer helper for the Windows build, run by the NSIS
installer (and its uninstaller) with the bundled Python:

    python.exe firstrun.py install     -> create the watcher task
    python.exe firstrun.py uninstall   -> remove the watcher task

It only calls the app's own watcher functions -- the same code the
Settings screen's watcher switch uses -- so the task the installer
creates is exactly the task the app would create: Task Scheduler,
logon trigger, restart on failure, and DISABLED on a fresh install
(turning the watcher on stays one click in Settings, like Linux).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main(argv):
    # Status text can carry a path the console codepage cannot
    # encode; a print crash must not turn a finished install
    # into a failed one.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    from agent_farm import watcher
    app_dir = os.path.dirname(os.path.abspath(__file__))
    install_root = os.path.dirname(app_dir)
    pythonw = os.path.join(install_root, "pythonw.exe")
    action = argv[1] if len(argv) > 1 else "install"
    if action == "install":
        status = watcher.install_watcher(app_dir, None, pythonw)
        print(status.get("text") or status)
        return 0 if status.get("ok", True) else 1
    if action == "uninstall":
        try:
            watcher.uninstall_watcher()
        except Exception as exc:  # best effort at uninstall time
            print("watcher removal skipped: %s" % exc)
        return 0
    print("unknown action: %s" % action)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
