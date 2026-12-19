"""One clock for everything a person can see.

Storage stays Unix time (and explicit ISO strings stay UTC with a
Z).  Display and day boundaries use the computer's own local
timezone at call time, so the same program is correct on the PC it
runs on and a test/runtime can set TZ without product code naming
a person's timezone.
"""
import re
import time
from datetime import datetime, timedelta, timezone


# Abbreviations this program itself can have written (core.now()
# stamps local text with the zone word).  Honouring the saved word
# matters when a database is read on a computer in another
# timezone: dropping "EST" and reading the wall time as UTC shifts
# it five hours.  Only fixed-offset words are listed; anything
# else falls through to the local reading below.
#
# Windows spells the same zone long: %Z there is "Eastern Standard
# Time", not "EST" (Linux gives the abbreviation).  Saved text
# written on Windows therefore ended in words this parser could
# not read back at all, and every screen showed the long form.
# zone_abbrev() below is the one place that turns whatever the
# system calls the zone into the short word, so display and saved
# text are identical on both systems; the parser also accepts the
# long Windows spellings, for text v2.3.0 already saved.
_ZONE_OFFSETS = {"UTC": 0, "GMT": 0, "Z": 0, "EST": -5, "EDT": -4,
                 "CST": -6, "CDT": -5, "MST": -7, "MDT": -6,
                 "PST": -8, "PDT": -7, "AKST": -9, "AKDT": -8,
                 "HST": -10, "HAST": -10, "HADT": -9, "SST": -11,
                 "CHST": 10}
_LONG_ZONE_WORDS = {
    "Eastern Standard Time": "EST",
    "Eastern Daylight Time": "EDT",
    "Central Standard Time": "CST",
    "Central Daylight Time": "CDT",
    "Mountain Standard Time": "MST",
    "Mountain Daylight Time": "MDT",
    "Pacific Standard Time": "PST",
    "Pacific Daylight Time": "PDT",
    "Alaskan Standard Time": "AKST",
    "Alaskan Daylight Time": "AKDT",
    "Hawaiian Standard Time": "HST",
    "Hawaii-Aleutian Standard Time": "HAST",
    "Hawaii-Aleutian Daylight Time": "HADT",
    "Samoa Standard Time": "SST",
    "Chamorro Standard Time": "CHST",
    "GMT Standard Time": "GMT",
    "Coordinated Universal Time": "UTC",
}


def zone_abbrev(dt=None):
    """The short zone word for a local datetime: 'EST', never the
    long Windows spelling.  A long name not in the table falls
    back to its initials ('New Zealand Standard Time' -> 'NZST'),
    which is still short and still round-trips through the parser
    as a local reading; an abbreviation passes through unchanged.
    """
    if dt is None:
        dt = local_datetime()
    name = dt.tzname() or time.tzname[0] or ""
    if name in _LONG_ZONE_WORDS:
        return _LONG_ZONE_WORDS[name]
    if " " in name:
        initials = "".join(word[0] for word in
                           name.replace("-", " ").split()
                           if word and word[0].isalpha())
        return initials.upper() or name
    return name


def parse_saved_time(value, naive="local"):
    """Unix seconds from anything DUBHUB or a provider saved.

    One parser, so no screen can invent its own reading: Unix
    seconds (the normal storage), ISO text with Z or an offset,
    the program's own "2026-12-17 10:08:52 EST" text, or a bare
    date/time.  A bare time written by this program was local
    wall time, so ``naive="local"`` is the default; provider
    text passes ``naive="utc"`` because their clocks are UTC
    even when a field forgets its Z.  Returns None, never a
    guess, for text that is not a time.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    zone = None
    # Long Windows zone spelling first ("... Eastern Standard
    # Time"), then the short word.  Either way the offset the
    # writer meant is honoured, not re-read as local or UTC.
    for long_name, abbrev in _LONG_ZONE_WORDS.items():
        if text.endswith(" " + long_name):
            zone = timezone(
                timedelta(hours=_ZONE_OFFSETS[abbrev]), abbrev)
            text = text[:-(len(long_name) + 1)].rstrip()
            break
    if zone is None:
        m = re.search(r"\s([A-Z]{1,5})$", text)
        if m and m.group(1) in _ZONE_OFFSETS:
            zone = timezone(
                timedelta(hours=_ZONE_OFFSETS[m.group(1)]),
                m.group(1))
            text = text[:m.start()].rstrip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00")
                                    if text.endswith("Z") else text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = (dt.replace(tzinfo=zone) if zone is not None
              else dt.replace(tzinfo=timezone.utc)
              if naive == "utc" else dt.astimezone())
    return dt.timestamp()


def local_datetime(ts=None):
    if ts is None:
        return datetime.now().astimezone()
    if isinstance(ts, str):
        parsed = parse_saved_time(ts)
        if parsed is None:
            raise ValueError("not a saved time: %r" % ts)
        ts = parsed
    return datetime.fromtimestamp(float(ts), timezone.utc).astimezone()


def timezone_name(ts=None):
    return zone_abbrev(local_datetime(ts))


def hour12(dt):
    """The 12-hour-clock hour with no leading zero, computed in
    Python. The strftime flag that spells this on Linux (%-I) is
    invalid in Windows' C runtime and raises ValueError there --
    it crashed DUBHUB's second-ever Windows launch at startup --
    so no format string in this codebase may use %- flags; build
    the hour here instead. tests/test_strftime_windows.py guards
    the whole tree against the class."""
    return dt.hour % 12 or 12


def clock_text(dt, seconds=False, with_zone=False):
    """'3:04 PM' -- optionally with ':05' seconds and the zone
    name -- composed in Python for the reason in hour12()."""
    text = "%d:%s" % (hour12(dt), dt.strftime(
        "%M:%S %p" if seconds else "%M %p"))
    return text + (" " + zone_abbrev(dt) if with_zone else "")


def format_time(ts, with_date=False, with_zone=False):
    if ts is None or ts == "":
        return "not saved"
    try:
        dt = local_datetime(ts)
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)
    text = (dt.strftime("%b") + " %d, " % dt.day + clock_text(dt)
            if with_date else clock_text(dt))
    return text + (" " + zone_abbrev(dt) if with_zone else "")


def format_clock(ts=None, seconds=False, with_zone=False):
    dt = local_datetime(ts)
    text = clock_text(dt, seconds=seconds)
    return text + (" " + zone_abbrev(dt) if with_zone else "")


def format_datetime(ts=None, with_zone=True):
    dt = local_datetime(ts)
    text = dt.strftime("%Y-%m-%d") + " " + clock_text(dt)
    return text + (" " + zone_abbrev(dt) if with_zone else "")


def format_day(ts):
    if ts is None or ts == "":
        return "not saved"
    try:
        return local_datetime(ts).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)[:10]


def local_date(ts=None):
    return local_datetime(ts).date()


def local_midnight(day):
    """The aware local datetime at the start of one calendar day.

    Built from the bare date so the offset is that day's own --
    replacing the hour on an aware 'now' keeps today's fixed
    offset and lands an hour off on a daylight-saving day.
    """
    return datetime(day.year, day.month, day.day).astimezone()


def saved_stamp(ts=None):
    """'2026-12-18 18:30:00 EST' -- the saved-text stamp, with the
    short zone word on every system so parse_saved_time can always
    read back what this program wrote."""
    dt = local_datetime(ts)
    return dt.strftime("%Y-%m-%d %H:%M:%S") + " " + zone_abbrev(dt)


def day_bounds(day):
    """[start, end) Unix times for one local calendar day.

    Constructing both midnights locally keeps 23/25-hour daylight
    saving days correct instead of adding a fixed 86,400 seconds.
    """
    start = datetime(day.year, day.month, day.day).astimezone()
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day).astimezone()
    return start.timestamp(), end.timestamp()


def stamp(ts=None, pattern="%Y%m%d-%H%M%S"):
    return local_datetime(ts).strftime(pattern)
