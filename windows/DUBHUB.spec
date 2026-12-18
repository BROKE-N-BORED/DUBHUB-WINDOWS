# Canonical-route alternative: PyInstaller build of DUBHUB for
# Windows. The shipped Dec 18 installer used the portable layout +
# NSIS route (windows/build_windows.py) because no Windows machine
# or Wine was available in the build VM. This spec is the equivalent
# one-file-per-exe route for a build run ON Windows:
#
#   pyinstaller windows\DUBHUB.spec
#
# Produces dist\DUBHUB\DUBHUB.exe (GUI, no console) and
# dist\DUBHUB\DUBHUBWatcher.exe (windowless watcher entry). Feed the
# dist folder to windows\DUBHUB.iss for an Inno Setup installer.
# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for pkg in ("PySide6", "cryptography", "py_clob_client_v2"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

gui = Analysis(
    ["..\\agent_farm\\__main__.py"],
    pathex=[".."],
    binaries=binaries,
    datas=datas + [("..\\icon.png", "."),
                   ("..\\agent_farm\\data", "agent_farm\\data")],
    hiddenimports=hiddenimports + ["agent_farm.app"],
    noarchive=False,
)
watcher = Analysis(
    ["watcher_entry.py"],
    pathex=[".."],
    binaries=[],
    datas=[],
    hiddenimports=["agent_farm.watcher"],
    noarchive=False,
)

gui_pyz = PYZ(gui.pure)
watcher_pyz = PYZ(watcher.pure)

gui_exe = EXE(
    gui_pyz, gui.scripts, [], exclude_binaries=True,
    name="DUBHUB", console=False, icon="icon.ico",
)
watcher_exe = EXE(
    watcher_pyz, watcher.scripts, [], exclude_binaries=True,
    name="DUBHUBWatcher", console=False, icon="icon.ico",
)
COLLECT(
    gui_exe, gui.binaries, gui.datas,
    watcher_exe, watcher.binaries, watcher.datas,
    name="DUBHUB",
)
