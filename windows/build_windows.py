"""One-click Windows build for DUBHUB (run ON a Windows PC, or in
CI on a Windows runner):

    python windows\\build_windows.py

What it does, end to end, no terminal knowledge needed afterwards:
1. Downloads the pinned build assets (Python 3.12 embeddable,
   PySide6-Essentials wheel, cryptography, py-clob-client-v2 + deps)
   into windows\\build-assets\\ -- skipped for anything already there.
2. Assembles the portable layout in windows\\staging\\DUBHUB\\
   (runtime + Lib\\site-packages). The PySide6 package ships
   COMPLETE, exactly as its wheel provides it: Qt loads its
   plugins and modules at runtime, not by import, so trimming it
   by import analysis once removed files the app needs without
   ever importing them by name -- and the sibling shiboken6
   package the bindings cannot start without was missing from
   the download set entirely, which shipped an installer whose
   app could not open at all (dubhub44). The build now verifies
   the staged payload before compiling and fails loudly instead.
3. Compiles the NSIS installer (makensis must be on PATH; NSIS is a
   free download from nsis.sourceforge.io) to
   DUBHUB-Setup-v<VERSION>.exe in the repo root and prints its
   SHA-256.

The installer the Dec 18 build shipped was produced by exactly this
layout in a Linux VM (makensis runs cross-platform); building on a
real Windows PC is the same steps with the same files.
"""
import hashlib
import pathlib
import shutil
import subprocess
import sys
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
WIN = ROOT / "windows"
ASSETS = WIN / "build-assets"
STAGING = WIN / "staging" / "DUBHUB"

PYTHON_EMBED_URL = ("https://www.python.org/ftp/python/3.12.10/"
                    "python-3.12.10-embed-amd64.zip")
SKIP_WHEELS = ("pytest", "pygments", "iniconfig", "pluggy")
# The wheels the app cannot start without. shiboken6 is the binding
# runtime PySide6 imports before any Qt module loads; it is a
# separate wheel and MUST be named explicitly -- the dubhub44 build
# shipped without it and the installed app could not open at all.
REQUIRED_WHEELS = ("pyside6_essentials", "shiboken6", "cryptography",
                   "py_clob_client_v2", "certifi")
DOWNLOAD_SPECS = ("PySide6-Essentials==6.12.1", "shiboken6==6.12.1",
                  "cryptography", "py-clob-client-v2", "certifi")

# The launcher the shortcuts run (through pythonw.exe, windowless).
# It must never fail silently: any startup exception is written to
# logs\\startup-error.log in the data folder and shown in a message
# box, and the console streams pythonw does not provide are pointed
# at a log file so a stray print() can never kill the app either.
LAUNCHER = '''import os
import sys
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)


def _data_dir():
    env = os.environ.get("AGENT_FARM_DATA")
    if env:
        return env
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        base = os.path.join(os.path.expanduser("~"),
                            "AppData", "Local")
    return os.path.join(base, "agent-farm")


def _log_dir():
    path = os.path.join(_data_dir(), "logs")
    os.makedirs(path, exist_ok=True)
    return path


def _report_failure():
    text = traceback.format_exc()
    log_path = None
    try:
        log_path = os.path.join(_log_dir(), "startup-error.log")
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(text + "\\n")
    except Exception:
        log_path = None
    try:
        import ctypes
        lines = [line for line in text.strip().splitlines()
                 if line.strip()]
        message = "DUBHUB could not start."
        if lines:
            message += "\\n\\n" + lines[-1]
        if log_path:
            message += "\\n\\nDetails were written to:\\n" + log_path
        ctypes.windll.user32.MessageBoxW(None, message, "DUBHUB",
                                         0x10)
    except Exception:
        pass


# pythonw.exe provides no console: sys.stdout / sys.stderr are None
# and any print() would raise. Point them at a log file instead.
try:
    if sys.stdout is None or sys.stderr is None:
        _sink = open(os.path.join(_log_dir(), "gui-output.log"),
                     "a", buffering=1, encoding="utf-8",
                     errors="replace")
        if sys.stdout is None:
            sys.stdout = _sink
        if sys.stderr is None:
            sys.stderr = _sink
except Exception:
    pass

try:
    from agent_farm.app import main
    raise SystemExit(main())
except SystemExit:
    raise
except BaseException:
    _report_failure()
    raise SystemExit(1)
'''

# Files the staged payload must contain before an installer is
# compiled from it. If any is missing the build stops and names it:
# a broken installer must fail here, on the build machine, never on
# the user's computer as a silent no-open.
REQUIRED_PAYLOAD = (
    "python.exe",
    "pythonw.exe",
    "python312._pth",
    "Lib/site-packages/shiboken6/__init__.py",
    "Lib/site-packages/shiboken6/shiboken6.abi3.dll",
    "Lib/site-packages/PySide6/__init__.py",
    "Lib/site-packages/PySide6/Qt6Core.dll",
    "Lib/site-packages/PySide6/Qt6Gui.dll",
    "Lib/site-packages/PySide6/Qt6Widgets.dll",
    "Lib/site-packages/PySide6/QtCore.pyd",
    "Lib/site-packages/PySide6/QtGui.pyd",
    "Lib/site-packages/PySide6/QtWidgets.pyd",
    "Lib/site-packages/PySide6/msvcp140.dll",
    "Lib/site-packages/PySide6/vcruntime140.dll",
    "Lib/site-packages/PySide6/plugins/platforms/qwindows.dll",
    # certifi: the embeddable Python ships no CA bundle and does not
    # read the Windows cert store, so without this every HTTPS feed
    # fails with CERTIFICATE_VERIFY_FAILED (dubhub46, first real-PC
    # run: app opened, all market feeds broken). agent_farm's shared
    # https_ctx builds its SSL context from this bundle.
    "Lib/site-packages/certifi/__init__.py",
    "Lib/site-packages/certifi/cacert.pem",
    "app/run.py",
    "app/firstrun.py",
    "app/agent_farm/app.py",
    "app/agent_farm/platform_layer.py",
    "app/agent_farm/https_ctx.py",
    "icon.ico",
)


def download_assets():
    ASSETS.mkdir(parents=True, exist_ok=True)
    embed = ASSETS / "python-embed.zip"
    if not embed.exists():
        print("downloading Python embeddable ...")
        urllib.request.urlretrieve(PYTHON_EMBED_URL, embed)
    have = {w.name.lower() for w in ASSETS.glob("*.whl")}
    if not all(any(name.startswith(req) for name in have)
               for req in REQUIRED_WHEELS):
        print("downloading wheels (win_amd64, cp312) ...")
        subprocess.check_call([
            sys.executable, "-m", "pip", "download",
            "--only-binary=:all:", "--platform", "win_amd64",
            "--python-version", "312", "--implementation", "cp",
            "--abi", "cp312", "-d", str(ASSETS), *DOWNLOAD_SPECS])
    have = {w.name.lower() for w in ASSETS.glob("*.whl")}
    missing = [req for req in REQUIRED_WHEELS
               if not any(name.startswith(req) for name in have)]
    if missing:
        raise SystemExit(
            "build stopped: required wheels missing from %s: %s"
            % (ASSETS, ", ".join(missing)))


def assemble():
    if STAGING.exists():
        shutil.rmtree(STAGING)
    (STAGING / "Lib" / "site-packages").mkdir(parents=True)
    (STAGING / "app").mkdir(parents=True)
    with zipfile.ZipFile(ASSETS / "python-embed.zip") as z:
        z.extractall(STAGING)
    site = STAGING / "Lib" / "site-packages"
    for wheel in sorted(ASSETS.glob("*.whl")):
        if any(wheel.name.startswith(s) for s in SKIP_WHEELS):
            continue
        with zipfile.ZipFile(wheel) as z:
            z.extractall(site)
    # PySide6 ships complete, exactly as its wheel provides it.
    # Qt loads plugins (platforms, imageformats, styles, tls, ...)
    # and several of its own modules at runtime, not by import, so
    # nothing inside the package is trimmed by import analysis.
    (STAGING / "python312._pth").write_text(
        "python312.zip\n.\nLib\\site-packages\napp\nimport site\n", encoding="utf-8")
    shutil.copytree(ROOT / "agent_farm", STAGING / "app" / "agent_farm",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (STAGING / "app" / "run.py").write_text(LAUNCHER, encoding="utf-8")
    shutil.copy(WIN / "firstrun.py", STAGING / "app" / "firstrun.py")
    shutil.copy(ROOT / "icon.png", STAGING / "app" / "icon.png")
    shutil.copy(WIN / "icon.ico", STAGING / "icon.ico")
    verify_payload()


def verify_payload():
    missing = [rel for rel in REQUIRED_PAYLOAD
               if not (STAGING / pathlib.Path(rel)).exists()]
    if missing:
        raise SystemExit(
            "build stopped: the staged payload is missing files the "
            "app needs to start:\n  " + "\n  ".join(missing))


def version():
    import re
    text = (ROOT / "agent_farm" / "core.py").read_text(encoding="utf-8")
    return re.search(r'VERSION\s*=\s*"([^"]+)"', text).group(1)


def compile_installer():
    out = ROOT / ("DUBHUB-Setup-v%s.exe" % version())
    script = WIN / "dubhub.nsi"
    # Replace whatever version the .nsi currently names, not one
    # hardcoded release: a stale literal here silently produced a
    # wrongly-named installer on the next version bump.
    import re as _re
    text = _re.sub(r"\.\.\\DUBHUB-Setup-v[^\"]+\.exe",
                   str(out).replace("/", "\\").replace("\\", "\\\\"),
                   script.read_text(encoding="utf-8"))
    tmp_script = WIN / "dubhub-build.nsi"
    tmp_script.write_text(text, encoding="utf-8")
    try:
        subprocess.check_call(["makensis", str(tmp_script)], cwd=WIN)
    finally:
        tmp_script.unlink(missing_ok=True)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    print("installer:", out)
    print("size:", out.stat().st_size)
    print("sha256:", digest)


if __name__ == "__main__":
    download_assets()
    assemble()
    compile_installer()
