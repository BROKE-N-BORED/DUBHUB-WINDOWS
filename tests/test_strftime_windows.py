"""Windows strftime guard (dubhub47).

On 2026-12-18 the cert-fix Windows build crashed at startup on a
real Windows PC with "ValueError: Invalid format string". Cause:
glibc-only strftime flags (%-I, %-d -- the no-pad '-'), which
Windows' C runtime rejects outright. They sat in timeutil and two
call sites in core/daily_report; the startup one was guarded by
"if ts", so the first Windows launch (no saved timestamps yet)
survived and the second launch crashed.

These tests scan every strftime/strptime format string in the
codebase (agent_farm/ and windows/) and fail if any directive is
outside the Windows-legal set, and pin the portable replacements'
output so the displayed formats cannot drift.
"""
import ast
import pathlib
import re
import unittest
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Directives in Microsoft's CRT/UCRT strftime. '%#' is also legal
# (it strips leading zeros); anything else -- %-x, %e, %P, %k, %l,
# %s, %D, %F, %R, %T, %_x, %0x -- raises ValueError on Windows.
WINDOWS_LEGAL = set("aAbBcdHIjmMpSUwWxXyYZz%")


def _directives(fmt):
    for m in re.finditer(r"%(#?)(.)", fmt):
        yield m.group(0), m.group(2)


def _const_strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    for child in ast.iter_child_nodes(node):
        yield from _const_strings(child)


def _all_format_strings():
    """Every format the tree can hand to strftime, however spelled.

    Recursive glob (a future subpackage is scanned too); stamp()
    under any import alias (_local_stamp is the real caller
    spelling) and as a bare name; stamp()'s own default pattern;
    and a non-literal format is reported as an offender in its
    own right -- a variable/f-string format cannot be proven
    Windows-legal by this scan, so it does not ship.
    """
    found = []
    for folder in ("agent_farm", "windows"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if "__pycache__" in path.parts or "staging" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            stamp_names = {"stamp"}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "stamp":
                            stamp_names.add(alias.asname or alias.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) \
                        and node.name == "stamp":
                    for default in node.args.defaults:
                        for s in _const_strings(default):
                            found.append((path, node.lineno, s))
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                attr = func.attr if isinstance(func, ast.Attribute) \
                    else None
                name = func.id if isinstance(func, ast.Name) else None
                if attr in ("strftime", "strptime"):
                    # stamp()'s own body forwards its pattern
                    # parameter; that one non-literal is guarded
                    # at every call site and by its default above.
                    if (path.name == "timeutil.py" and node.args
                            and isinstance(node.args[0], ast.Name)
                            and node.args[0].id == "pattern"):
                        continue
                    # The format is the first positional argument
                    # for both spellings used here.
                    if node.args:
                        strings = list(_const_strings(node.args[0]))
                        if strings:
                            for s in strings:
                                found.append((path, node.lineno, s))
                        else:
                            found.append((path, node.lineno,
                                          "%<non-literal format>"))
                if attr in stamp_names or name in stamp_names:
                    for kw in node.keywords:
                        if kw.arg == "pattern":
                            strings = list(_const_strings(kw.value))
                            if strings:
                                for s in strings:
                                    found.append((path, node.lineno, s))
                            else:
                                found.append(
                                    (path, node.lineno,
                                     "%<non-literal format>"))
    return found


class WindowsStrftimeGuardTests(unittest.TestCase):
    def test_no_windows_invalid_directives_anywhere(self):
        found = _all_format_strings()
        self.assertGreater(len(found), 10,
                           "scan found suspiciously few formats")
        offenders = []
        for path, lineno, fmt in found:
            for full, ch in _directives(fmt):
                if ch not in WINDOWS_LEGAL:
                    offenders.append(
                        "%s:%s %r uses %s" % (path.name, lineno,
                                              fmt, full))
        self.assertEqual(offenders, [])

    def test_no_dash_or_underscore_flags_in_any_source(self):
        # Belt and braces: a %- or %_ flag inside ANY string in the
        # package source is a smell -- strftime is the only place
        # they could hide, and the AST scan above is the authority;
        # this catches a format built by concatenation of literals.
        bad = []
        for folder in ("agent_farm", "windows"):
            for path in sorted((ROOT / folder).glob("*.py")):
                for i, line in enumerate(
                        path.read_text().splitlines(), 1):
                    if "strftime(" in line and re.search(
                            r"%[-_]", line):
                        bad.append("%s:%d %s" % (path.name, i,
                                                 line.strip()))
        self.assertEqual(bad, [])


class PortableFormatOutputTests(unittest.TestCase):
    """The replacements must print exactly what the old Linux-only
    formats printed (no-pad 12-hour clock, no-pad day)."""

    def _dt(self, *args):
        return datetime(*args).astimezone()

    def test_clock_text(self):
        from agent_farm.timeutil import clock_text
        self.assertEqual(clock_text(self._dt(2026, 12, 5, 15, 4)),
                         "3:04 PM")
        self.assertEqual(clock_text(self._dt(2026, 12, 5, 0, 7)),
                         "12:07 AM")
        self.assertEqual(clock_text(self._dt(2026, 12, 5, 12, 0)),
                         "12:00 PM")
        self.assertEqual(
            clock_text(self._dt(2026, 12, 5, 9, 5, 3), seconds=True),
            "9:05:03 AM")

    def test_format_time_with_date(self):
        from agent_farm.timeutil import format_time
        ts = self._dt(2026, 12, 5, 15, 4).timestamp()
        self.assertEqual(format_time(ts, with_date=True),
                         "Dec 5, 3:04 PM")

    def test_format_datetime(self):
        from agent_farm.timeutil import format_datetime
        ts = self._dt(2026, 2, 9, 9, 5).timestamp()
        self.assertEqual(format_datetime(ts, with_zone=False),
                         "2026-02-09 9:05 AM")


if __name__ == "__main__":
    unittest.main()
