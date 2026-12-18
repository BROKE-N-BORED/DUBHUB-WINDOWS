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
# stamps local text with %Z).  Honouring the saved word matters
# when a database is read on a computer in another timezone:
# dropping "EST" and reading the wall time as UTC shifts it five
# hours.  Only fixed-offset words are listed; anything else falls
# through to the local reading below.
_ZONE_OFFSETS = {"UTC": 0, "GMT": 0, "Z": 0, "EST": -5, "EDT": -4,
                 "CST": -6, "CDT": -5, "MST": -7, "MDT": -6,
                 "PST": -8, "PDT": -7, "AKST": -9, "AKDT": -8,
                 "HST": -10}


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
    m = re.search(r"\s([A-Z]{1,4})$", text)
    if m and m.group(1) in _ZONE_OFFSETS:
        zone = timezone(timedelta(hours=_ZONE_OFFSETS[m.group(1)]),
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
    return local_datetime(ts).strftime("%Z") or time.tzname[0]


def format_time(ts, with_date=False, with_zone=False):
    if ts is None or ts == "":
        return "not saved"
    try:
        dt = local_datetime(ts)
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)
    text = dt.strftime("%b %-d, %-I:%M %p" if with_date
                       else "%-I:%M %p")
    return text + (" " + dt.strftime("%Z") if with_zone else "")


def format_clock(ts=None, seconds=False, with_zone=False):
    dt = local_datetime(ts)
    text = dt.strftime("%-I:%M:%S %p" if seconds else "%-I:%M %p")
    return text + (" " + dt.strftime("%Z") if with_zone else "")


def format_datetime(ts=None, with_zone=True):
    dt = local_datetime(ts)
    text = dt.strftime("%Y-%m-%d %-I:%M %p")
    return text + (" " + dt.strftime("%Z") if with_zone else "")


def format_day(ts):
    if ts is None or ts == "":
        return "not saved"
    try:
        return local_datetime(ts).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)[:10]


def local_date(ts=None):
    return local_datetime(ts).date()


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
