"""Click-only installer for DUBHUB.

Proven pattern from your other apps: check the real condition
(ensurepip, not `venv --help`), one password window for missing free
system pieces, a broken app folder is removed and recreated, the GUI
toolkit is a core dependency, the install is verified before success
is claimed, and the .desktop entry has the real app folder baked in.
"""
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = os.environ.get("AGENT_FARM_PREFIX") or os.path.expanduser(
    "~/.local/share/agent-farm-app")
SKIP = os.environ.get("AGENT_FARM_SKIP_DEPS") == "1"
# Pinned to the version proven in the v1.8 installed check;
# an upgrade that already has a toolkit downloads nothing.
TOOLKIT = "PySide6-Essentials==6.12.1"


def say(text, error=False):
    print(text, flush=True)
    if os.environ.get("AGENT_FARM_NO_DIALOG") == "1":
        return
    if shutil.which("zenity"):
        subprocess.run(["zenity", "--error" if error else "--info",
                        "--title=DUBHUB", "--width=420",
                        "--text=" + text])
        return
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk(); root.withdraw()
        (messagebox.showerror if error else messagebox.showinfo)(
            "DUBHUB", text)
        root.destroy()
    except Exception:
        log = os.path.expanduser("~/agent-farm-install.txt")
        with open(log, "w") as f:
            f.write(text + "\n")
        subprocess.run(["xdg-open", log])


def run(cmd, timeout=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def restart_watcher_if_running():
    """An update never installs or switches on the background
    watcher -- that choice is your, in the app. But a watcher he
    already had running is still holding the old version in memory,
    so that one, and only that one, is restarted onto the new files.
    Returns a plain note for the closing dialog when the restart
    fails, and nothing when there is nothing to say."""
    if not shutil.which("systemctl"):
        return ""
    service = "agent-farm-watcher.service"
    rc, out = run(["systemctl", "--user", "is-active", service],
                  timeout=10)
    # Running means the check itself succeeded and said so -- never
    # a word found somewhere in an error message.
    if rc != 0 or out.strip() != "active":
        return ""
    # The service lets one minute check finish cleanly for up to 90
    # seconds (TimeoutStopSec in agent_farm/watcher.py); waiting any
    # less here would call a clean stop a failure, and waiting
    # without a limit could hang the installer.
    rc, out = run(["systemctl", "--user", "restart", service],
                  timeout=90)
    if rc == 0:
        return ""
    return ("\n\nOne thing did not finish: the background watcher "
            "you had running could not be restarted with the new "
            "version, so it may still be running the old one. Open "
            "DUBHUB and turn the background watcher off and on "
            "again -- that restarts it. The exact error:\n\n"
            + out[-400:])


def venv_package():
    return "python3.%d-venv" % sys.version_info.minor


def ensurepip_ok():
    return run([sys.executable, "-m", "ensurepip", "--version"])[0] == 0


def venv_has_pip(python):
    return os.path.exists(python) and \
        run([python, "-m", "pip", "--version"])[0] == 0


def install_system_pieces(packages):
    if not shutil.which("pkexec"):
        return ("Some free system pieces are missing (%s) and this "
                "computer has no password window. Install them in "
                "Software Manager, then run this installer again."
                % ", ".join(packages))
    say("DUBHUB needs a few free system pieces: %s. The computer "
        "will ask for your password next." % ", ".join(packages))
    cmd = ("apt-get update && DEBIAN_FRONTEND=noninteractive "
           "apt-get install -y " + " ".join(packages))
    pkg = venv_package()
    if pkg in packages:
        alt = ["python3-venv" if p == pkg else p for p in packages]
        cmd += (" || DEBIAN_FRONTEND=noninteractive apt-get install -y "
                + " ".join(alt))
    rc, out = run(["pkexec", "sh", "-c", cmd])
    if rc != 0:
        return ("The free system pieces did not install, so DUBHUB "
                "was not installed. Run this installer again and allow "
                "it when asked.\n\n" + out[-800:])
    return None


def ensure_venv(venv):
    python = os.path.join(venv, "bin", "python")
    if venv_has_pip(python):
        return None
    if not ensurepip_ok():
        err = install_system_pieces([venv_package()])
        if err:
            return err
    if os.path.isdir(venv):
        shutil.rmtree(venv)  # a failed run's folder is never trusted
    rc, out = run([sys.executable, "-m", "venv", venv])
    if not venv_has_pip(python):
        return ("The app folder could not be set up (%s). This is not "
                "an internet problem. Run the installer again.\n\n%s"
                % (venv_package(), out[-800:]))
    return None



def app_version(here=None):
    try:
        text = open(os.path.join(here or HERE, "agent_farm",
                                 "core.py")).read()
        match = re.search(r'^VERSION = "([^"]+)"', text, re.M)
        return match.group(1) if match else "unknown"
    except OSError:
        return "unknown"


class Progress:
    """A window that moves, so a double-click never looks dead."""

    def __init__(self):
        self.proc = None
        if (os.environ.get("AGENT_FARM_NO_DIALOG") != "1"
                and shutil.which("zenity")):
            try:
                self.proc = subprocess.Popen(
                    ["zenity", "--progress", "--title=DUBHUB",
                     "--width=420", "--no-cancel", "--auto-close",
                     "--text=Installing DUBHUB..."],
                    stdin=subprocess.PIPE, text=True)
            except OSError:
                self.proc = None

    def step(self, percent, text):
        print("%d%% %s" % (percent, text), flush=True)
        if self.proc and self.proc.stdin:
            try:
                self.proc.stdin.write("%d\n# %s\n" % (percent, text))
                self.proc.stdin.flush()
            except OSError:
                self.proc = None

    def close(self):
        if self.proc and self.proc.stdin:
            try:
                self.proc.stdin.write("100\n")
                self.proc.stdin.close()
            except OSError:
                pass
        self.proc = None


def desktop_quote(value):
    s = str(value)
    for c in ("\\", '"', "`", "$"):
        s = s.replace(c, "\\" + c)
    return '"' + s.replace("\\", "\\\\").replace("%", "%%") + '"'


def toolkit_present(python):
    """The toolkit version already in the venv, or ''."""
    if not os.path.exists(python):
        return ""
    rc, out = run([python, "-c",
                   "import importlib.metadata as m; "
                   "names=[(d.metadata['Name'] or '').lower()"
                   ".replace('_','-') for d in m.distributions()]; "
                   "print(m.version('PySide6-Essentials') if "
                   "'pyside6-essentials' in names else '')"])
    return out.strip().splitlines()[-1] if rc == 0 and out.strip() else ""


def verify_app(python, app_dir):
    return run([python, "-c",
                "import importlib.metadata as m, sys; "
                "names=[(d.metadata['Name'] or '').lower()"
                ".replace('_','-') for d in m.distributions()]; "
                "print(m.version('PySide6-Essentials') if "
                "'pyside6-essentials' in names "
                "else m.version('PySide6')); "
                "sys.path.insert(0, %r); import agent_farm.core; "
                "import agent_farm.watcher; import agent_farm.app; "
                "import PySide6.QtWidgets" % app_dir])


def autostart_watcher_note(home=None):
    home = home or os.path.expanduser("~")
    auto = os.path.join(home, ".config", "autostart",
                        "agent-farm-watcher.desktop")
    pid_file = os.path.join(home, ".local", "share", "agent-farm",
                            "watcher.pid")
    running = False
    try:
        pid = int(open(pid_file).read().strip())
        running = os.path.exists("/proc/%d/cmdline" % pid)
    except Exception:
        pass
    if os.path.exists(auto) and running:
        return ("\n\nThe background watcher is still running the old "
                "version (it starts at login, so the installer cannot "
                "restart it). Open DUBHUB and turn the watcher "
                "off and on once.")
    return ""


def write_desktop_entries(python, app_dir, home=None):
    """Menu entry is required and loud; desktop copy is reported."""
    home = home or os.path.expanduser("~")
    icon = os.path.join(app_dir, "icon.png")
    if not os.path.exists(icon):
        icon = "utilities-system-monitor"
    entry = ("[Desktop Entry]\nType=Application\nName=DUBHUB\n"
             "Comment=Fake-money trading test and real file work on this computer\n"
             "Exec=%s %s\nIcon=%s\nTerminal=false\n"
             "Categories=Utility;\nStartupWMClass=agent-farm\n"
             % (desktop_quote(python),
                desktop_quote(os.path.join(app_dir, "run.py")), icon))
    remove = ("[Desktop Entry]\nType=Application\n"
              "Name=Remove DUBHUB\n"
              "Comment=Remove the app, watcher or saved data -- "
              "nothing is picked for you\n"
              "Exec=%s %s\nIcon=%s\nTerminal=false\n"
              "Categories=Utility;\n"
              % (desktop_quote(sys.executable),
                 desktop_quote(os.path.join(app_dir, "uninstaller.py")),
                 icon))
    problems = []
    places = [(os.path.join(home, ".local", "share", "applications"),
               True),
              (os.path.join(home, "Desktop"), False)]
    for place, required in places:
        try:
            os.makedirs(place, exist_ok=True)
            for name, text in (("agent-farm.desktop", entry),) + (
                    (("remove-agent-farm.desktop", remove),)
                    if required else ()):
                path = os.path.join(place, name)
                with open(path, "w") as f:
                    f.write(text)
                os.chmod(path, 0o755)
        except OSError as e:
            problems.append((required, "%s: %s" % (place, e)))
    return problems


def offer_open_now(text, python, app_dir):
    print(text, flush=True)
    if os.environ.get("AGENT_FARM_NO_DIALOG") == "1":
        return False
    if shutil.which("zenity"):
        rc = subprocess.run(
            ["zenity", "--question", "--title=DUBHUB",
             "--width=440", "--ok-label=Open Now",
             "--cancel-label=Close", "--text=" + text]).returncode
        if rc == 0:
            subprocess.Popen([python, os.path.join(app_dir, "run.py")],
                             start_new_session=True)
            return True
        return False
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk(); root.withdraw()
        yes = messagebox.askyesno("DUBHUB", text + "\n\nOpen it now?")
        root.destroy()
        if yes:
            subprocess.Popen([python, os.path.join(app_dir, "run.py")],
                             start_new_session=True)
            return True
        return False
    except Exception:
        say(text)
        return False


def main():
    version = app_version()
    progress = Progress()
    try:
        os.makedirs(PREFIX, exist_ok=True)
        progress.step(5, "Checking this computer...")
        if SKIP:
            python = sys.executable
        else:
            venv = os.path.join(PREFIX, "venv")
            python = os.path.join(venv, "bin", "python")
            err = ensure_venv(venv)
            if err:
                progress.close(); say(err, error=True); return 1
            present = toolkit_present(python)
            if present:
                # An upgrade with the toolkit already here needs no
                # internet at all.
                progress.step(35, "Window toolkit %s is already "
                              "here; no download needed." % present)
            else:
                progress.step(15, "Downloading the window toolkit "
                              "(%s). This is the slow part." % TOOLKIT)
                rc, out = run([python, "-m", "pip", "install",
                               "--quiet", TOOLKIT])
                if rc != 0:
                    progress.close()
                    say("The app folder is set up, but the window "
                        "toolkit did not download. Check the internet "
                        "and run this installer again.\n\n" + out[-800:],
                        error=True)
                    return 1
        progress.step(50, "Copying DUBHUB %s..." % version)
        app_dir = os.path.join(PREFIX, "app")
        new_dir = os.path.join(PREFIX, "app.new")
        old_dir = os.path.join(PREFIX, "app.previous")
        if os.path.isdir(new_dir):
            shutil.rmtree(new_dir)
        shutil.copytree(os.path.join(HERE, "agent_farm"),
                        os.path.join(new_dir, "agent_farm"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("icon.png", "README.md", "uninstaller.py"):
            if os.path.exists(os.path.join(HERE, name)):
                shutil.copy(os.path.join(HERE, name),
                            os.path.join(new_dir, name))
        with open(os.path.join(new_dir, "run.py"), "w") as f:
            f.write("import os, sys\n"
                    "sys.path.insert(0, os.path.dirname("
                    "os.path.abspath(__file__)))\n"
                    "from agent_farm.app import main\n"
                    "raise SystemExit(main())\n")
        progress.step(70, "Checking the new version really opens...")
        rc, out = verify_app(python, new_dir)
        if rc != 0:
            shutil.rmtree(new_dir, ignore_errors=True)
            progress.close()
            say("The new version did not pass its check, so the old "
                "version was left exactly as it was. Nothing was "
                "lost. The exact error:\n\n" + out[-800:], error=True)
            return 1
        # Only a verified new version replaces the old, and the old
        # is kept beside it for a rollback.
        if os.path.isdir(old_dir):
            shutil.rmtree(old_dir)
        if os.path.isdir(app_dir):
            os.rename(app_dir, old_dir)
        try:
            os.rename(new_dir, app_dir)
            rc, out = verify_app(python, app_dir)
            if rc != 0:
                raise OSError(out[-800:])
        except Exception as e:
            shutil.rmtree(app_dir, ignore_errors=True)
            if os.path.isdir(old_dir):
                os.rename(old_dir, app_dir)
            progress.close()
            say("The update failed after copying, so the old version "
                "was put back.\n\n%s" % e, error=True)
            return 1
        progress.step(88, "Making the menu and desktop buttons...")
        watcher_note = (restart_watcher_if_running()
                        + autostart_watcher_note())
        problems = write_desktop_entries(python, app_dir)
        fatal = [text for required, text in problems if required]
        if fatal:
            progress.close()
            say("DUBHUB %s is copied and checked, but its menu "
                "button could not be written, so this is not claimed "
                "as installed:\n\n%s" % (version, "\n".join(fatal)),
                error=True)
            return 1
        note = ""
        if problems:
            note = ("\n\nThe desktop copy of the button could not be "
                    "written (%s); the app menu button works."
                    % "; ".join(t for _r, t in problems))
        progress.step(100, "Done.")
        progress.close()
        offer_open_now(
            "DUBHUB %s is installed and checked. Fake money "
            "only: no real money, no trading account, no keys, and "
            "no terminal.\n\nPress Open Now. A new test asks "
            "how much fake money to start with; an update keeps "
            "your saved money and trades. Later, open it "
            "from the app menu or your desktop.%s Remove DUBHUB "
            "is in the menu too, with nothing picked for you.%s%s"
            % (version,
               " The old version is kept beside it in case."
               if os.path.isdir(old_dir) else "",
               watcher_note, note), python, app_dir)
        return 0
    finally:
        progress.close()


if __name__ == "__main__":
    sys.exit(main())
