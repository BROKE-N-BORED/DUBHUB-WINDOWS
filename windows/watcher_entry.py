"""PyInstaller watcher entry point (see DUBHUB.spec).

The portable NSIS build runs the watcher as
``pythonw.exe agent_farm\\watcher.py --data-dir ...``; a frozen
DUBHUBWatcher.exe instead dispatches here, and watcher.py's own
_win_command already gives a DUBHUBWatcher.exe the ``--data-dir``
only argument list this expects.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from agent_farm import watcher  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(watcher.main(sys.argv[1:]))
