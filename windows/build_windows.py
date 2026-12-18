"""One-click Windows build for DUBHUB (run ON a Windows PC, or in
CI on a Windows runner):

    python windows\\build_windows.py

What it does, end to end, no terminal knowledge needed afterwards:
1. Downloads the pinned build assets (Python 3.12 embeddable,
   PySide6-Essentials wheel, cryptography, py-clob-client-v2 + deps)
   into windows\\build-assets\\ -- skipped for anything already there.
2. Assembles the portable layout in windows\\staging\\DUBHUB\\
   (runtime + Lib\\site-packages trimmed to what the app imports:
   QtCore/QtGui/QtWidgets only + plugins they need).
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
TRIM_PYSIDE = {
    "dirs": ["qml", "translations", "resources", "designer",
             "qmltooling", "sqldrivers", "tls", "networkinformation",
             "platforminputcontexts", "vectorimageformats", "generic"],
    "keep_pyd": {"QtCore.pyd", "QtGui.pyd", "QtWidgets.pyd"},
    "keep_dll_prefixes": ("Qt6Core", "Qt6Gui", "Qt6Widgets", "Qt6Svg",
                          "opengl32sw"),
}


def download_assets():
    ASSETS.mkdir(parents=True, exist_ok=True)
    embed = ASSETS / "python-embed.zip"
    if not embed.exists():
        print("downloading Python embeddable ...")
        urllib.request.urlretrieve(PYTHON_EMBED_URL, embed)
    if not list(ASSETS.glob("*.whl")):
        print("downloading wheels (win_amd64, cp312) ...")
        subprocess.check_call([
            sys.executable, "-m", "pip", "download",
            "--only-binary=:all:", "--platform", "win_amd64",
            "--python-version", "312", "--implementation", "cp",
            "--abi", "cp312", "-d", str(ASSETS),
            "PySide6-Essentials==6.12.1", "cryptography",
            "py-clob-client-v2"])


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
    pyside = site / "PySide6"
    for d in TRIM_PYSIDE["dirs"]:
        shutil.rmtree(pyside / d, ignore_errors=True)
    for pyd in pyside.glob("Qt*.pyd"):
        if pyd.name not in TRIM_PYSIDE["keep_pyd"]:
            pyd.unlink()
    for dll in pyside.glob("Qt6*.dll"):
        if not dll.name.startswith(TRIM_PYSIDE["keep_dll_prefixes"]):
            dll.unlink()
    (STAGING / "python312._pth").write_text(
        "python312.zip\n.\nLib\\site-packages\napp\nimport site\n")
    shutil.copytree(ROOT / "agent_farm", STAGING / "app" / "agent_farm",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (STAGING / "app" / "run.py").write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "from agent_farm.app import main\n"
        "raise SystemExit(main())\n")
    shutil.copy(WIN / "firstrun.py", STAGING / "app" / "firstrun.py")
    shutil.copy(ROOT / "icon.png", STAGING / "app" / "icon.png")
    shutil.copy(WIN / "icon.ico", STAGING / "icon.ico")


def version():
    import re
    text = (ROOT / "agent_farm" / "core.py").read_text()
    return re.search(r'VERSION\s*=\s*"([^"]+)"', text).group(1)


def compile_installer():
    out = ROOT / ("DUBHUB-Setup-v%s.exe" % version())
    script = WIN / "dubhub.nsi"
    text = script.read_text().replace(
        "..\\DUBHUB-Setup-v2.2.0.exe",
        str(out).replace("/", "\\"))
    tmp_script = WIN / "dubhub-build.nsi"
    tmp_script.write_text(text)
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
