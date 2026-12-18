"""Click-only Remove DUBHUB. Nothing is preselected, ever.

Three separate choices: the app (program, toolkit folder and buttons),
the background watcher, and the saved data. Ticking none removes
nothing. Saved data is never bundled in with the app.
"""
import os
import shutil
import signal
import subprocess
import sys

PREFIX = os.environ.get("AGENT_FARM_PREFIX") or os.path.expanduser(
    "~/.local/share/agent-farm-app")
CHOICES = [
    ("app", "The app", "Program, window toolkit folder and buttons"),
    ("watcher", "Background watcher", "Stop it and remove its files"),
    ("data", "Saved data", "Chats, income, trades and records -- gone"),
]


def perform_uninstall(choices, prefix=None, home=None, data_dir=None):
    choices = set(choices or ())
    prefix = prefix or PREFIX
    home = home or os.path.expanduser("~")
    data = data_dir or os.environ.get("AGENT_FARM_DATA") or os.path.join(
        home, ".local", "share", "agent-farm")
    done = []
    if "watcher" in choices:
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now",
                            "agent-farm-watcher.service"],
                           capture_output=True, timeout=20)
        try:
            pid = int(open(os.path.join(data, "watcher.pid")).read())
            cmd = open("/proc/%d/cmdline" % pid, "rb").read()
            if b"watcher.py" in cmd:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        for path in (
                os.path.join(home, ".config", "systemd", "user",
                             "agent-farm-watcher.service"),
                os.path.join(home, ".config", "systemd", "user",
                             "default.target.wants",
                             "agent-farm-watcher.service"),
                os.path.join(home, ".config", "autostart",
                             "agent-farm-watcher.desktop"),
                os.path.join(data, "watcher-install.json"),
                os.path.join(data, "watcher.pid")):
            try:
                os.unlink(path)
            except OSError:
                pass
        done.append("background watcher")
    if "app" in choices:
        for name in ("app", "app.previous", "app.new", "venv"):
            shutil.rmtree(os.path.join(prefix, name), ignore_errors=True)
        for place in (os.path.join(home, ".local", "share",
                                   "applications"),
                      os.path.join(home, "Desktop")):
            for name in ("agent-farm.desktop",
                         "remove-agent-farm.desktop"):
                try:
                    os.unlink(os.path.join(place, name))
                except OSError:
                    pass
        done.append("app and toolkit")
    if "data" in choices:
        shutil.rmtree(data, ignore_errors=True)
        done.append("saved data")
    return {"removed": done,
            "text": ("Removed: %s." % ", ".join(done) if done else
                     "Nothing was picked, so nothing was removed.")}


def main():
    if os.environ.get("AGENT_FARM_NO_DIALOG") == "1" \
            or not shutil.which("zenity"):
        print("Remove DUBHUB needs its click window; nothing was "
              "removed.")
        return 1
    args = ["zenity", "--list", "--checklist", "--title=Remove DUBHUB",
            "--width=480", "--height=280",
            "--text=Tick only what you want gone. Nothing is picked "
            "for you.", "--column=", "--column=Choice",
            "--column=What it is", "--column=key",
            "--hide-column=4", "--print-column=4", "--separator=,"]
    for key, label, detail in CHOICES:
        args += ["FALSE", label, detail, key]
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        subprocess.run(["zenity", "--info", "--title=Remove DUBHUB",
                        "--text=Nothing was removed."])
        return 0
    choices = [c for c in proc.stdout.strip().split(",") if c]
    labels = ", ".join(label for key, label, _d in CHOICES
                       if key in choices)
    confirm = subprocess.run(
        ["zenity", "--question", "--title=Remove DUBHUB",
         "--ok-label=Remove", "--cancel-label=Keep everything",
         "--text=Remove: %s?\n\nThis cannot be undone." % labels])
    if confirm.returncode != 0:
        return 0
    result = perform_uninstall(choices)
    subprocess.run(["zenity", "--info", "--title=Remove DUBHUB",
                    "--text=" + result["text"]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
