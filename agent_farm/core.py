"""DUBHUB core: coordinator, swarm runner, real file tools, money board.

The shape you asked for: one main coordinator chat (the main base),
bases / production spots under it, drones and swarm agents under those.
He says what he wants in the main chat; the coordinator breaks it into
subtasks, creates or assigns drones, runs the swarm, and brings back
one result. Agents do real work on real files in folders he picks.
Anything destructive, any shell command, and anything outward-facing
waits for his click in Approvals. Nothing is ever sent, posted, listed
or sold automatically, and no income is ever promised or invented.
"""
from .timeutil import format_datetime as _local_datetime_text, format_time as _local_time, local_date, local_datetime, parse_saved_time, saved_stamp, stamp as _local_stamp
import aifc
import contextlib
import datetime
import gzip
import csv
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
import xml.etree.ElementTree as _ET
import zlib
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import https_ctx
from .platform_layer import is_link, lock_handle, memory_info, unlock_handle
from .spot import SpotLanes
from .swarm import Swarm
from .trading import TradingHive

APP_NAME = "DUBHUB"
VERSION = "2.4.19"

TEMPLATE_EXTS = {".als", ".alp", ".adg", ".adv", ".alc", ".wav", ".aif",
                 ".aiff", ".mp3", ".flac", ".mid", ".midi", ".fxp", ".zip",
                 ".flp", ".rpp", ".song", ".dawproject", ".bwproject",
                 ".cpr", ".ptx", ".logicx", ".aup3", ".reason", ".mmp",
                 ".xrns", ".ogg", ".m4a"}
# The lanes money is ever filed under. One list, so a typo can never
# invent a lane and every screen can show the same rows.
MONEY_LANES = ("templates", "services", "products", "games", "funding",
               "content", "other")
INCOME_LANES = MONEY_LANES
KNOWN_EXTS = TEMPLATE_EXTS | {
    ".py", ".md", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf",
    ".html", ".css", ".js", ".json", ".csv", ".blend", ".obj", ".stl",
    ".mp4", ".mov", ".desktop", ".toml", ".sh"}

HIVE_BASES = [
    ("Eyes Base", "eyes",
     "Public market recording and data quality. No account, no key.",
     [("Kalshi Recorder Drone", "15-minute windows, snapshots and settlement"),
      ("Freshness Drone", "Stale data, gaps and feed disagreement mean stop")]),
    ("Trading Base", "trading",
     "Paper first. Strategies propose, Risk disposes, the Grader settles "
     "every paper trade against what really happened, fees counted.",
     [("15-Minute Edge Drone", "Fair chance against the ask after fees; proposes only"),
      ("Risk Drone", "Can refuse anything: stale data, limits, cost, vault"),
      ("Paper Execution Drone", "Local paper rows, fees and the untouched vault"),
      ("Grader Drone", "Settles and explains every paper result"),
      ("Coin Scanner Drone", "Public coins, market state, cost stack; cash is valid"),
      ("Campaign Drone", "Paper grid and pullback campaigns, own money and limits"),
      ("Arbitrage Drone", "Both books, both fees, separate paper money")]),
    ("Memory Base", "memory",
     "Memory files you can open, and offline Dreaming that only proposes.",
     [("Librarian Drone", "Memory files, hashes and versions"),
      ("Dreaming Drone", "Offline review of the graded record; proposals only"),
      ("Reporter Drone", "Plain reports back to the main chat")]),
]

# No shell bases. The 2026-12-16 audit found seeded Studio, Products,
# Grants, Games and Music bases with no work in them. The one visible
# hive is agent_farm/coordinator.py: a lead exists only for a real
# process. Existing databases keep their old rows; nothing shows them.
SEED_BASES = []

# No seeded funding rows: unverified funders shown as "needs you" were
# an audit defect. A funding row exists only when the user adds one.
GRANT_ROWS = []

GUARD = ("Plain facts only. No ad copy. No promised income. No invented "
         "numbers, prices, sales or people. Nothing outward-facing is "
         "sent, posted, listed or sold; those land as drafts for "
         "you to approve. ")

# Names that never belong in a scan, a sellable pack, or a backup.
# This is deliberately name-based and boring: the farm does not open
# a suspected secret to decide whether it really is one.
_SECRET_EXTS = {".pem", ".key", ".p12", ".pfx", ".kdbx", ".keystore"}
_SECRET_NAMES = {".env", ".netrc", ".npmrc", ".pypirc", ".ssh", ".aws",
                 ".gnupg", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
# No separator is required around the dangerous words: the audit's
# mysecret.wav and password123.wav walked straight past the old
# separator-bound pattern into a "ready to sell" pack.
_SECRET_NAME_RE = re.compile(
    r"api[-_]?key|access[-_]?key|secret|private[-_]?key|"
    r"client[-_]?secret|access[-_]?token|auth[-_]?token|"
    r"refresh[-_]?token|credentials?|password|passwd|"
    r"(?:^|[-_.])tokens?(?:$|[-_.0-9])|"
    r"id[-_]?(?:rsa|dsa|ecdsa|ed25519)", re.I)
# Ordinary-named text can still carry a real key. Patterns are for
# key shapes and assignments, never for the mere word "key" in a song
# note; a hit is reported by file name only, the text is never echoed.
_SECRET_CONTENT_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bsk-[A-Za-z0-9_-]{16,}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"(?i:\b(?:api[_-]?key|access[_-]?key|client[_-]?secret|"
    r"auth[_-]?token|access[_-]?token|password|passwd|secret)\s*[:=]\s*"
    r"['\"]?[^\s'\"#,]{6,})|"
    r"(?i:\bbearer\s+[A-Za-z0-9._-]{16,})")
_TEXT_EXTS = {".txt", ".md", ".json", ".csv", ".toml", ".ini", ".cfg",
              ".yaml", ".yml", ".xml", ".html", ".js", ".py", ".sh",
              ".env", ".rpp", ".mmp"}
_SECRET_SETTING_RE = re.compile(
    r"api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret|"
    r"token|secret|password|passwd|credential|authorization|"
    r"auth[_-]?key", re.I)
_BACKUP_FORMAT = "agent-farm-backup"
_BACKUP_VERSION = 1
_CORE_TABLES = {"bases", "agents", "chats", "messages", "runs", "tasks",
                "settings", "money_items", "income", "approvals"}


def is_secret_name(name):
    """True for .env files, keys, tokens, credentials and the like."""
    text = str(name or "").strip()
    low = text.lower()
    if low in _SECRET_NAMES or low.startswith(".env."):
        return True
    if Path(low).suffix in _SECRET_EXTS:
        return True
    return bool(_SECRET_NAME_RE.search(low))


def is_secret_path(path):
    return any(is_secret_name(part) for part in Path(path).parts
               if part not in ("/", "\\"))


def _excluded_parts(parts):
    return any(part.startswith(".") or part == "__pycache__"
               or is_secret_name(part) for part in parts if part)


def _is_within(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, RuntimeError):
        return False


_WINDOWS_RESERVED = (
    {"con", "prn", "aux", "nul"}
    | {"com%d" % n for n in range(1, 10)}
    | {"lpt%d" % n for n in range(1, 10)})


def _safe_archive_path(name):
    """A zip entry as a safe relative Path, or None.

    Absolute paths, drive paths, backslashes, empty parts and
    ``..`` are refused before anything is extracted -- and so is
    every component Windows cannot create: illegal characters
    (``<>:"|?*`` and controls, which also kills ``name:stream``
    ADS syntax), reserved device stems with any extension
    (``CON.txt``), and trailing dots/spaces (``notes.`` and
    ``notes`` are the same file there).  A backup made on Linux
    must not verify clean and then fail -- or silently lose a
    file -- restoring on Windows.
    """
    text = str(name or "")
    if (not text or text.startswith(("/", "\\")) or "\\" in text
            or re.match(r"^[A-Za-z]:", text)):
        return None
    parts = text.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            return None
        if part != part.rstrip(". "):
            return None
        if any(c in '<>:"|?*' or ord(c) < 32 for c in part):
            return None
        if part.split(".")[0].lower() in _WINDOWS_RESERVED:
            return None
    return Path(*parts)


def _hash_stream(stream):
    digest = hashlib.sha256()
    size = 0
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _zip_is_safe(source, depth=0):
    """A zip may not smuggle hidden, secret or linked files inside."""
    try:
        with zipfile.ZipFile(source) as archive:
            for info in archive.infolist():
                mode = info.external_attr >> 16
                name = info.filename.rstrip("/")
                if not name:
                    continue
                relative = _safe_archive_path(name)
                if (relative is None or _excluded_parts(relative.parts)
                        or info.flag_bits & 0x1
                        or (mode & 0o170000) == 0o120000):
                    return False
                if (depth < 2 and not info.is_dir()
                        and name.lower().endswith(".zip")
                        and not _zip_is_safe(
                            io.BytesIO(archive.read(info)), depth + 1)):
                    return False
    except Exception:
        return False
    return True


def _file_is_safe(path):
    path = Path(path)
    return path.suffix.lower() != ".zip" or _zip_is_safe(path)


def content_secret_hit(path, body=None):
    """True when an ordinary-named text file carries a key shape.

    Reads at most 2 MB of text-like files. The matched text is never
    returned or logged -- only the yes/no, so a report can name the
    file without repeating the secret.
    """
    path = Path(path)
    if body is None:
        if path.suffix.lower() not in _TEXT_EXTS or not path.is_file():
            return False
        try:
            with open(path, "rb") as stream:
                body = stream.read(2 << 20)
        except OSError:
            return False
    if b"\x00" in body[:4096]:
        return False
    return bool(_SECRET_CONTENT_RE.search(
        body.decode("utf-8", errors="ignore")))


def _check_result(ok, detail, **meta):
    out = {"ok": bool(ok), "detail": detail, "bpm": None, "key": "",
           "daw": "", "dependencies": [], "missing_dependencies": []}
    out.update(meta)
    return out


def _wav_check(stream, opener, label):
    try:
        with opener(stream) as audio:
            frames, rate = audio.getnframes(), audio.getframerate()
            width, channels = audio.getsampwidth(), audio.getnchannels()
            if not frames or not rate:
                return _check_result(
                    False, "%s header but no audio in it" % label)
            # Scan for actual sound, bounded: first/middle/last slices
            # plus a stride, so a silent file cannot pass and a huge
            # one is not read whole.
            loud = False
            for start in {0, max(0, frames // 2 - 4096),
                          max(0, frames - 8192)}:
                audio.setpos(min(start, frames))
                raw = audio.readframes(min(8192, frames))
                if width == 1:
                    loud = loud or any(abs(b - 128) > 1 for b in raw)
                else:
                    loud = loud or any(raw[i:i + width].strip(b"\x00")
                                       for i in range(0, len(raw) - width + 1,
                                                      width))
            if not loud:
                return _check_result(False, "%s is silent" % label)
            return _check_result(
                True, "%s, %d Hz, %d channel%s, %.1f seconds, has sound"
                % (label, rate, channels, "" if channels == 1 else "s",
                   frames / rate),
                seconds=round(frames / rate, 3), sample_rate=rate,
                channels=channels)
    except Exception as error:
        return _check_result(False, "not a readable %s (%s)"
                             % (label, type(error).__name__))


def _ableton_check(body, ext, base=None):
    try:
        xml = gzip.decompress(body)
    except Exception:
        return _check_result(
            False, "not a real Ableton file (an Ableton %s is gzipped "
                   "XML; this is not)" % ext)
    try:
        root = _ET.fromstring(xml[:64 << 20])
    except Exception:
        return _check_result(False, "Ableton XML inside will not parse")
    if root.tag.split("}")[-1] != "Ableton":
        return _check_result(False, "XML inside is not an Ableton project")
    bpm, deps = None, []
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag == "Manual" and bpm is None:
            try:
                bpm = float(node.get("Value"))
            except (TypeError, ValueError):
                pass
        if tag in ("Path", "RelativePath", "FileName"):
            value = node.get("Value") or (node.text or "").strip()
            if value and ("/" in value or "\\" in value
                          or "." in value):
                deps.append(value)
        if tag in ("PluginDesc", "PlugName", "Vst3PluginInfo"):
            value = node.get("Value") or ""
            if value:
                deps.append("plugin: " + value)
    deps = sorted(set(deps))[:200]
    missing = []
    if base is not None:
        for dep in deps:
            if dep.startswith("plugin:"):
                continue
            cand = Path(dep.replace("\\", "/"))
            if not cand.is_absolute():
                cand = Path(base) / cand
            if not cand.exists():
                missing.append(dep)
    return _check_result(
        True, "real Ableton %s (gzipped XML read%s%s)"
        % (ext, ", %g BPM" % bpm if bpm else "",
           ", %d referenced files/plugins" % len(deps) if deps else ""),
        bpm=bpm, daw="Ableton Live", dependencies=deps,
        missing_dependencies=missing)


def _midi_check(body):
    if len(body) < 14 or body[:4] != b"MThd":
        return _check_result(False, "not a MIDI file (no MThd header)")
    header = int.from_bytes(body[4:8], "big")
    tracks = int.from_bytes(body[10:12], "big")
    if header < 6 or not tracks or body.count(b"MTrk") < 1:
        return _check_result(False, "MIDI header but no track in it")
    bpm = key = None
    at = 0
    while True:
        at = body.find(b"\xff\x51\x03", at)
        if at < 0 or at + 6 > len(body):
            break
        micros = int.from_bytes(body[at + 3:at + 6], "big")
        if micros:
            bpm = round(60_000_000 / micros, 2)
            break
        at += 1
    at = body.find(b"\xff\x59\x02")
    if at >= 0 and at + 5 <= len(body):
        sharps = int.from_bytes(body[at + 3:at + 4], "big", signed=True)
        names = ["C", "G", "D", "A", "E", "B", "F#", "C#"]
        flats = ["C", "F", "Bb", "Eb", "Ab", "Db", "Gb", "Cb"]
        table = names if sharps >= 0 else flats
        if abs(sharps) < len(table):
            key = table[abs(sharps)] + (" minor" if body[at + 4] else " major")
    return _check_result(True, "real MIDI, %d track%s%s"
                         % (tracks, "" if tracks == 1 else "s",
                            ", %g BPM" % bpm if bpm else ""),
                         bpm=bpm, key=key or "")


def _zip_music_check(body, label="zip", depth=0, base=None):
    """A nested zip is opened and every file inside is checked the
    same way -- never waved through by its extension."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except Exception:
        return _check_result(False, "not a readable %s" % label)
    names = [i for i in archive.infolist() if not i.is_dir()]
    if not names:
        return _check_result(False, "%s is empty" % label)
    if archive.testzip():
        return _check_result(False, "%s is damaged" % label)
    checked = []
    for info in names:
        relative = _safe_archive_path(info.filename)
        if relative is None or _excluded_parts(relative.parts):
            return _check_result(False, "%s holds an unsafe or secret "
                                 "name: %s" % (label, info.filename))
        if not info.file_size:
            return _check_result(False, "%s holds an empty file: %s"
                                 % (label, info.filename))
        inner = archive.read(info)
        ext = Path(info.filename).suffix.lower()
        if ext in _TEXT_EXTS and content_secret_hit(info.filename, inner):
            return _check_result(False, "%s holds key-shaped text in %s"
                                 % (label, info.filename))
        if ext in TEMPLATE_EXTS:
            result = check_music_bytes(inner, ext, depth=depth + 1,
                                       base=base)
            if not result["ok"]:
                return _check_result(False, "%s: %s -- %s"
                                     % (label, info.filename,
                                        result["detail"]))
            checked.append(info.filename)
    return _check_result(True, "%s opened: %d files, %d music files "
                         "checked inside" % (label, len(names), len(checked)),
                         inside=checked)


def check_music_bytes(body, ext, depth=0, base=None):
    ext = str(ext or "").lower()
    if not body:
        return _check_result(False, "empty file")
    if depth > 2:
        return _check_result(False, "zips nested too deep to trust")
    if ext == ".wav":
        return _wav_check(io.BytesIO(body), wave.open, "WAV")
    if ext in (".aif", ".aiff"):
        return _wav_check(io.BytesIO(body), aifc.open, "AIFF")
    if ext in (".als", ".adg", ".adv", ".alc"):
        return _ableton_check(body, ext, base)
    if ext in (".mid", ".midi"):
        return _midi_check(body)
    if ext == ".flp":
        if body[:4] != b"FLhd" or b"FLdt" not in body[:4096]:
            return _check_result(False, "not a real FL Studio project "
                                 "(no FLhd/FLdt header)")
        return _check_result(True, "real FL Studio project header "
                             "(inside not fully readable here; open it "
                             "in FL Studio once before selling)",
                             daw="FL Studio", partial=True)
    if ext == ".rpp":
        text = body[:2 << 20].decode("utf-8", errors="ignore")
        if "<REAPER_PROJECT" not in text:
            return _check_result(False, "not a Reaper project")
        m = re.search(r"\bTEMPO\s+([\d.]+)", text)
        deps = sorted(set(re.findall(r'FILE\s+"([^"]+)"', text)))[:200]
        return _check_result(True, "real Reaper project", daw="Reaper",
                             bpm=float(m.group(1)) if m else None,
                             dependencies=deps)
    if ext == ".mp3":
        ok = body[:3] == b"ID3" or (len(body) > 2 and body[0] == 0xFF
                                    and body[1] & 0xE0 == 0xE0)
        return _check_result(ok, "MP3 header" if ok else "not an MP3")
    if ext == ".flac":
        return _check_result(body[:4] == b"fLaC",
                             "FLAC header" if body[:4] == b"fLaC"
                             else "not a FLAC")
    if ext == ".ogg":
        return _check_result(body[:4] == b"OggS",
                             "Ogg header" if body[:4] == b"OggS"
                             else "not an Ogg file")
    if ext == ".m4a":
        ok = body[4:8] == b"ftyp"
        return _check_result(ok, "M4A header" if ok else "not an M4A")
    if ext == ".fxp":
        return _check_result(body[:4] == b"CcnK",
                             "VST preset header" if body[:4] == b"CcnK"
                             else "not a VST preset")
    if ext == ".alp":
        result = _zip_music_check(body, "Ableton pack", depth, base)
        result["daw"] = "Ableton Live"
        return result
    if ext in (".song", ".dawproject", ".bwproject", ".xrns"):
        daw = {".song": "Studio One", ".dawproject": "DAWproject",
               ".bwproject": "Bitwig", ".xrns": "Renoise"}[ext]
        if body[:2] == b"PK":
            result = _zip_music_check(body, daw + " project", depth, base)
            result["daw"] = daw
            return result
        return _check_result(False, "%s project this farm cannot open "
                             "to check; export or zip it from the program"
                             % daw, daw=daw)
    if ext == ".zip":
        return _zip_music_check(body, "nested zip", depth, base)
    if ext in (".cpr", ".ptx", ".logicx", ".aup3", ".reason", ".mmp"):
        # Honest limit, said out loud instead of a fake check.
        return _check_result(
            False, "%s cannot be opened and checked on this computer "
            "yet, so it is not called ready; open it in its program "
            "and tick it in by hand if you want it in" % ext,
            unverifiable=True)
    if ext in (".png", ".jpg", ".jpeg", ".gif"):
        magic = {".png": b"\x89PNG", ".jpg": b"\xff\xd8",
                 ".jpeg": b"\xff\xd8", ".gif": b"GIF"}[ext]
        ok = body.startswith(magic)
        return _check_result(ok, "real image header" if ok
                             else "not a real image")
    return _check_result(True, "ordinary file, %d bytes" % len(body))


def check_music_file(path, base=None):
    """Real file check, by contents: WAV header and sound, Ableton
    gzip/XML, MIDI tracks, FL Studio header, Reaper text, nested zips
    opened. Extension alone never passes anything."""
    path = Path(path)
    try:
        size = path.stat().st_size
        with open(path, "rb") as stream:
            # WAV/AIFF are streamed by their readers; the rest of the
            # formats here are projects/presets, read with a cap.
            if path.suffix.lower() in (".wav",):
                return _wav_check(stream, wave.open, "WAV")
            if path.suffix.lower() in (".aif", ".aiff"):
                return _wav_check(stream, aifc.open, "AIFF")
            body = stream.read(256 << 20)
    except OSError as error:
        return _check_result(False, "cannot be read: %s" % error)
    if size > len(body) and path.suffix.lower() == ".zip":
        return _check_result(False, "zip too big to check safely here")
    return check_music_bytes(body, path.suffix, base=base or path.parent)


def plural(count, word):
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def plain_age(seconds):
    """97 minutes is 97 minutes, not a rounded '2 hours'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return plural(seconds, "second")
    if seconds < 7200:
        return plural(seconds // 60, "minute")
    if seconds < 172800:
        hours, minutes = seconds // 3600, (seconds % 3600) // 60
        return plural(hours, "hour") + (" %d min" % minutes if minutes
                                        else "")
    return plural(seconds // 86400, "day")


def _text_ts(value):
    # The one parser: the saved zone word counts, so text written
    # on a PC in one timezone never shifts when read in another.
    return parse_saved_time(value)


def _text_seconds_between(start, end):
    a, b = _text_ts(start), _text_ts(end)
    return None if a is None or b is None else max(0.0, b - a)


class _Cancelled(Exception):
    pass


def _finite_amount(amount):
    try:
        value = float(amount)
    except (TypeError, ValueError):
        raise ValueError("That amount is not a number.")
    if not math.isfinite(value):
        raise ValueError("That amount is not a real number.")
    return value


def classify_request(request):
    """The safe first sort for chat requests.

    Returns ``read_only``, ``backup``, ``restore``, ``stop``,
    ``resume``, ``shell`` or ``action``. A question is never an
    action, even when it names trading, coins, templates or a
    backup: it is answered from the saved record and starts no
    trade, scan, swarm, task or output folder.
    """
    low = re.sub(r"\s+", " ", str(request or "").strip().lower())
    low = re.sub(r"^(?:please|hey|hi|ok|okay)[, ]+", "", low)
    if low.startswith("run command:"):
        return "shell"
    if not low or "?" in low:
        return "read_only"
    match = re.match(r"[a-z']+", low)
    first = match.group(0) if match else ""
    if first in {
            "what", "what's", "whats", "how", "why", "when", "where",
            "who", "which", "is", "are", "am", "do", "does", "did",
            "can", "could", "would", "will", "should", "show", "list",
            "status", "help", "tell", "explain", "describe", "view",
            "display", "see", "any"}:
        return "read_only"
    if low.startswith(("give me a status", "give me the status",
                       "give me a list", "give me the list",
                       "give me a report", "give me the report",
                       "give me a summary", "give me the summary",
                       "i want to see", "i want to know", "let me see",
                       "check status", "check the status",
                       "why did we lose")):
        return "read_only"
    if (re.search(r"\bstatus\b", low)
            and not re.search(r"\b(update|change|set|mark|fix)\b", low)):
        return "read_only"
    if low in {"trading", "kalshi", "coins", "templates", "income",
               "money", "approvals", "tasks", "bases", "agents",
               "drones", "backup", "export"}:
        # Bare "backup"/"export" still goes to the backup lane below,
        # where it asks for a place to save instead of guessing one.
        if low not in {"backup", "export"}:
            return "read_only"
    if (low in {"stop", "stop now", "halt", "pause everything"}
            or re.match(r"^(emergency stop|stop (everything|all|"
                        r"the farm|farm|all work|new work))\b", low)):
        return "stop"
    if (low in {"resume", "resume now"}
            or re.match(r"^(resume (everything|all|the farm|farm|"
                        r"all work|new work)|turn off emergency stop|"
                        r"clear emergency stop)\b", low)):
        return "resume"
    if re.match(r"^(restore|import (a |the )?backup)\b", low):
        return "restore"
    if (low.startswith(("backup", "back up", "export"))
            or re.match(r"^(make|create|save|do|take)\b.*"
                        r"\b(backup|export)\b", low)):
        return "backup"
    # Settings jobs are jobs, not questions: "unpause set aside",
    # "pause set aside", "set aside 10%".  They change a setting
    # and confirm it; they never trade.
    if (("set aside" in low or "set-aside" in low or "vault" in low
         or "sweep" in low)
            and re.search(r"\b(unpause|pause|resume|turn|switch|"
                          r"start|stop|set|change)\b", low)):
        return "setting"
    return "action"


def now():
    return saved_stamp()


def slug(text, fallback="item"):
    """A filename-safe slug on both systems.  The character class
    already removes everything Windows forbids in a name; the
    reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9 --
    reserved even with an extension, so "con.md" cannot be
    created on Windows) get a suffix instead."""
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(text)).strip("-").lower()
    s = s[:60].strip("-") or fallback
    if s in _WINDOWS_RESERVED:
        s += "-file"
    return s


def ram_status():
    """Real headroom, in plain words, from the platform layer
    (which knows /proc/meminfo on Linux and the Windows memory
    status call there -- reading /proc directly meant Windows
    always answered "could not be read")."""
    total, avail = memory_info()
    if not total:
        return {"total": 0, "available": 0,
                "text": "Memory could not be read on this computer."}
    gb = lambda n: "%.1f GB" % (n / 1e9)
    if avail < 1_500_000_000:
        verdict = ("Tight. Close some programs before loading a model, "
                   "or run with no model; the file work still runs.")
    elif avail < 3_000_000_000:
        verdict = "Enough for one small local model at a time."
    else:
        verdict = "Good headroom for a local model."
    return {"total": total, "available": avail,
            "text": "Memory: %s free of %s. %s" % (gb(avail), gb(total), verdict)}


class OllamaError(Exception):
    pass


class OllamaClient:
    def __init__(self, base="http://127.0.0.1:11434", timeout=180):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _get(self, path):
        try:
            with https_ctx.urlopen(self.base + path, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            raise OllamaError(
                "Ollama is not answering at %s (%s). Start Ollama, then "
                "press Refresh models. The farm still does its file "
                "work with no model." % (self.base, e))

    def list_models(self):
        data = self._get("/api/tags")
        return sorted(m.get("name", "") for m in data.get("models", [])
                      if m.get("name"))

    def chat(self, model, system, user):
        body = json.dumps({
            "model": model, "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "options": {"temperature": 0.3}}).encode()
        req = urllib.request.Request(
            self.base + "/api/chat", data=body,
            headers={"Content-Type": "application/json"})
        try:
            with https_ctx.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            raise OllamaError(
                "The local model did not answer (%s). On an 8 GB "
                "computer that is usually memory: close some programs, "
                "pick a smaller model, or run with no model." % e)
        return (data.get("message") or {}).get("content", "").strip()


SCHEMA = """
CREATE TABLE IF NOT EXISTS bases(id INTEGER PRIMARY KEY, name TEXT, lane TEXT,
  description TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS agents(id INTEGER PRIMARY KEY, base_id INTEGER,
  name TEXT, role TEXT, status TEXT DEFAULT 'idle', created TEXT);
CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY, base_id INTEGER,
  agent_id INTEGER, title TEXT, kind TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, chat_id INTEGER,
  speaker TEXT, text TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, request TEXT,
  status TEXT, summary TEXT, created TEXT, finished TEXT);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, run_id INTEGER,
  base_id INTEGER, agent_id INTEGER, chat_id INTEGER, title TEXT,
  instruction TEXT, tool TEXT, status TEXT DEFAULT 'queued',
  output_path TEXT DEFAULT '', report TEXT DEFAULT '', error TEXT DEFAULT '',
  created TEXT, finished TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS money_items(id INTEGER PRIMARY KEY, lane TEXT,
  name TEXT, status TEXT, blocked_on TEXT DEFAULT '', path TEXT DEFAULT '',
  price TEXT DEFAULT '', updated TEXT);
CREATE TABLE IF NOT EXISTS income(id INTEGER PRIMARY KEY, day TEXT, lane TEXT,
  amount REAL, note TEXT);
CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, kind TEXT,
  detail TEXT, payload TEXT DEFAULT '', status TEXT DEFAULT 'waiting',
  result TEXT DEFAULT '', created TEXT);
CREATE TABLE IF NOT EXISTS income_audit(id INTEGER PRIMARY KEY, ts TEXT,
  income_id INTEGER, action TEXT, before_json TEXT DEFAULT '',
  after_json TEXT DEFAULT '', note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS template_products(source TEXT PRIMARY KEY,
  name TEXT, title TEXT DEFAULT '', price TEXT DEFAULT '',
  currency TEXT DEFAULT '', version TEXT DEFAULT '',
  pending_version TEXT DEFAULT '', content_sha256 TEXT DEFAULT '',
  output_dir TEXT DEFAULT '', description TEXT DEFAULT '',
  tags TEXT DEFAULT '', licence TEXT DEFAULT '',
  include_json TEXT DEFAULT '[]', exclude_json TEXT DEFAULT '[]',
  updated TEXT);
CREATE TABLE IF NOT EXISTS money_item_history(id INTEGER PRIMARY KEY,
  item_id INTEGER, ts TEXT, action TEXT, before_json TEXT DEFAULT '',
  after_json TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS watcher_gaps(id INTEGER PRIMARY KEY,
  started REAL, ended REAL, seconds REAL, note TEXT DEFAULT '');
"""


def _database_integrity(path):
    path = Path(path)
    try:
        with open(path, "rb") as stream:
            if stream.read(16) != b"SQLite format 3\x00":
                return {"ok": False,
                        "messages": ["not a SQLite database"]}
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            messages = [str(r[0]) for r in
                        db.execute("PRAGMA integrity_check")]
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
    except Exception as error:
        return {"ok": False, "messages": [str(error)], "tables": []}
    return {"ok": messages == ["ok"], "messages": messages,
            "tables": sorted(tables)}


def _scrub_secret_settings(db):
    """Drop secret-named settings from a snapshot, then vacuum them out."""
    try:
        keys = [r[0] for r in db.execute("SELECT key FROM settings")]
    except sqlite3.Error:
        return 0
    secret = [key for key in keys if _SECRET_SETTING_RE.search(str(key))]
    for key in secret:
        db.execute("DELETE FROM settings WHERE key=?", (key,))
    db.commit()
    if secret:
        db.execute("VACUUM")
        db.commit()
    return len(secret)


class _Rows:
    def __init__(self, cur):
        self._rows = cur.fetchall() if cur.description else []
        self.lastrowid, self.rowcount = cur.lastrowid, cur.rowcount
        self.description = cur.description
    def fetchone(self): return self._rows.pop(0) if self._rows else None
    def fetchall(self): rows, self._rows = self._rows, []; return rows
    def fetchmany(self, n=1): rows, self._rows = self._rows[:n], self._rows[n:]; return rows
    def __iter__(self): return iter(self.fetchall())
    def close(self): pass


class _LockedConnection(sqlite3.Connection):
    """Every statement+fetch under Farm's RLock, including direct
    UI db.execute calls. A batch holding the lock cannot be raced."""
    _farm_lock = None
    def execute(self, *a, **k):
        if self._farm_lock is None: return super().execute(*a, **k)
        with self._farm_lock: return _Rows(super().execute(*a, **k))
    def executemany(self, *a, **k):
        if self._farm_lock is None: return super().executemany(*a, **k)
        with self._farm_lock: return _Rows(super().executemany(*a, **k))
    def executescript(self, *a, **k):
        if self._farm_lock is None: return super().executescript(*a, **k)
        with self._farm_lock: return _Rows(super().executescript(*a, **k))
    def commit(self):
        if self._farm_lock is None: return super().commit()
        with self._farm_lock: return super().commit()
    def rollback(self):
        if self._farm_lock is None: return super().rollback()
        with self._farm_lock: return super().rollback()


class Farm:
    def __init__(self, data_dir):
        started = time.monotonic()
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.cancel_flag = threading.Event()
        self.db = None
        self.startup_timings = {}
        self._open_database()
        self.startup_timings["total"] = time.monotonic() - started
        self.startup_seconds = self.startup_timings["total"]

    def _connect_database(self):
        """One connection, WAL, and a patient busy timeout.

        WAL lets the window read while a poll writes; the timeout
        turns a short lock held by another process into a wait
        instead of a lost poll or a failed click.
        """
        db = sqlite3.connect(str(self.data_dir / "agent-farm.db"),
                             check_same_thread=False, timeout=15,
                             factory=_LockedConnection)
        db._farm_lock = self.lock
        db.row_factory = sqlite3.Row
        with self.lock:
            db.execute("PRAGMA busy_timeout=15000")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=15000")
            # The record is gigabytes; the default ~2 MiB page
            # cache re-reads pages from disk on every scan, and
            # on XP that disk is a spindle -- the seconds inside
            # each cycle were going there (v2.4.19, audit P2).
            # 64 MiB of cache is a size this machine class holds
            # easily. wal_autocheckpoint is SQLite's own default,
            # written out so it is a decision on the record, not
            # an accident. synchronous is NOT touched: it is a
            # durability setting, not a speed knob.
            db.execute("PRAGMA cache_size=-65536")
            db.execute("PRAGMA wal_autocheckpoint=1000")
            db.executescript(SCHEMA)
            # Columns older farms lack. Added, never rebuilt, so a
            # restored or long-lived database keeps every row.
            for table, column, kind in (
                    ("tasks", "source_path", "TEXT DEFAULT ''"),
                    ("tasks", "output_root", "TEXT DEFAULT ''"),
                    ("tasks", "out_dir", "TEXT DEFAULT ''"),
                    ("tasks", "started", "TEXT DEFAULT ''"),
                    ("runs", "source_path", "TEXT DEFAULT ''"),
                    ("runs", "out_dir", "TEXT DEFAULT ''"),
                    ("income", "source", "TEXT DEFAULT ''"),
                    ("approvals", "archived", "INTEGER DEFAULT 0"),
                    ("approvals", "decided", "TEXT DEFAULT ''")):
                have = {r[1] for r in db.execute(
                    "PRAGMA table_info(%s)" % table)}
                if have and column not in have:
                    db.execute("ALTER TABLE %s ADD COLUMN %s %s"
                               % (table, column, kind))
            db.commit()
        return db

    def _open_database(self):
        timings = {}
        mark = time.monotonic()
        self.db = self._connect_database()
        timings["database"] = time.monotonic() - mark
        mark = time.monotonic()
        self.trading = TradingHive(self)
        timings["trading"] = time.monotonic() - mark
        mark = time.monotonic()
        # One provider getter for the whole farm: spot, BTC feeds
        # and shadow daily bars share the persisted request ledger
        # and 429 pauses, so no lane can ignore another's stop.
        # Non-Kalshi spacing floor stays 1s a host (never faster
        # than the VM ran); Kalshi keeps its own hard budget.
        _shared = getattr(self.trading.client, "getter", None)
        if _shared is not None and hasattr(_shared, "min_interval"):
            _shared.min_interval = max(_shared.min_interval, 1.0)
        self.spot = SpotLanes(self, getter=_shared)
        timings["spot"] = time.monotonic() - mark
        mark = time.monotonic()
        self._seed()
        timings["seed"] = time.monotonic() - mark
        mark = time.monotonic()
        # One swarm for the farm, wired to the farm's own routine
        # work. Cheap on purpose: its small tables, the permanent
        # crew rows if they are missing, and executor names. No job
        # is queued or run here, no record is scanned, and nothing
        # is switched on -- recording stays the minute timer's and
        # the watcher's one call, never a second swarm poll.
        self.swarm = Swarm(self)
        self.swarm.register_safe_executors()
        timings["swarm"] = time.monotonic() - mark
        self.last_open_timings = timings
        if not self.startup_timings:
            self.startup_timings = dict(timings)
        if self.get_setting("farm_stopped") == "1":
            self.cancel_flag.set()
        else:
            self.cancel_flag.clear()
        return timings

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None

    def startup_timing(self):
        """Measured startup, in seconds. Nothing is estimated."""
        return dict(self.startup_timings)

    def check_integrity(self):
        started = time.monotonic()
        with self.lock:
            messages = [str(r[0]) for r in
                        self.db.execute("PRAGMA integrity_check")]
        return {"ok": messages == ["ok"], "messages": messages,
                "seconds": time.monotonic() - started,
                "path": str(self.data_dir / "agent-farm.db")}

    # The plainer name and the SQLite name mean the same check.
    integrity_check = check_integrity

    def database_status(self, check=False):
        path = self.data_dir / "agent-farm.db"
        with self.lock:
            mode = self.db.execute("PRAGMA journal_mode").fetchone()[0]
            timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        wal = Path(str(path) + "-wal")
        status = {
            "path": str(path),
            "bytes": path.stat().st_size if path.is_file() else 0,
            "wal_bytes": wal.stat().st_size if wal.is_file() else 0,
            "journal_mode": str(mode).lower(),
            "busy_timeout": int(timeout),
            "startup_seconds": self.startup_seconds,
            "startup_timings": self.startup_timing(),
        }
        if check:
            status["integrity"] = self.check_integrity()
        return status

    def recover_database(self, destination=None):
        """Make a separate recovered database; never replace the live one.

        A healthy database is copied with SQLite's backup API. If
        that copy fails its integrity check, readable tables are
        salvaged table by table into a new database and every table
        that could not be read is named in ``errors``.
        """
        if destination:
            destination = Path(destination).expanduser()
        else:
            stamp = _local_stamp()
            destination = (self.data_dir / "recovered" /
                           ("agent-farm-recovered-%s.db" % stamp))
            number = 2
            while destination.exists():
                destination = (self.data_dir / "recovered" /
                               ("agent-farm-recovered-%s-%d.db"
                                % (stamp, number)))
                number += 1
        if destination.resolve() == (self.data_dir /
                                     "agent-farm.db").resolve():
            raise ValueError("Recovery writes a separate database, "
                             "never over the live one.")
        if destination.exists():
            raise ValueError("That recovery file already exists: %s"
                             % destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=".agent-farm-recover-", suffix=".db",
            dir=str(destination.parent))
        os.close(handle)
        temp = Path(temp_name)
        errors = []
        method = "sqlite_backup"
        try:
            try:
                self._snapshot_database(temp, scrub_secrets=False)
                if not _database_integrity(temp)["ok"]:
                    raise sqlite3.DatabaseError(
                        "the backup copy failed its integrity check")
            except Exception as error:
                errors.append(str(error))
                method = "salvage"
                temp.unlink(missing_ok=True)
                errors.extend(self._salvage_database(temp))
            integrity = _database_integrity(temp)
            os.replace(temp, destination)
            return {"path": str(destination), "ok": integrity["ok"],
                    "method": method, "integrity": integrity,
                    "errors": errors}
        finally:
            temp.unlink(missing_ok=True)
            Path(str(temp) + "-wal").unlink(missing_ok=True)
            Path(str(temp) + "-shm").unlink(missing_ok=True)

    def _salvage_database(self, destination):
        errors = []
        recovered = sqlite3.connect(str(destination))
        try:
            with self.lock:
                objects = [dict(r) for r in self.db.execute(
                    "SELECT type,name,sql FROM sqlite_master "
                    "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name")]
                tables = []
                for item in objects:
                    if item["type"] != "table":
                        continue
                    try:
                        recovered.execute(item["sql"])
                        tables.append(item["name"])
                    except Exception as error:
                        errors.append("%s: %s" % (item["name"], error))
                recovered.commit()
                for table in tables:
                    quoted = '"%s"' % table.replace('"', '""')
                    try:
                        cursor = self.db.execute(
                            "SELECT * FROM %s" % quoted)
                        columns = [d[0] for d in cursor.description]
                        sql = "INSERT INTO %s (%s) VALUES (%s)" % (
                            quoted,
                            ",".join('"%s"' % c.replace('"', '""')
                                     for c in columns),
                            ",".join("?" for _ in columns))
                        while True:
                            rows = cursor.fetchmany(500)
                            if not rows:
                                break
                            recovered.executemany(
                                sql, [tuple(r) for r in rows])
                        recovered.commit()
                    except Exception as error:
                        recovered.rollback()
                        errors.append("%s: %s" % (table, error))
                for item in objects:
                    if item["type"] == "table":
                        continue
                    try:
                        recovered.execute(item["sql"])
                    except Exception as error:
                        errors.append("%s: %s" % (item["name"], error))
                recovered.commit()
        finally:
            recovered.close()
        return errors

    def _snapshot_database(self, destination, scrub_secrets=True):
        """SQLite backup API snapshot, optionally without secret settings."""
        destination = Path(destination)
        destination.unlink(missing_ok=True)
        snapshot = sqlite3.connect(str(destination))
        removed = 0
        try:
            with self.lock:
                self.db.backup(snapshot)
            if scrub_secrets:
                removed = _scrub_secret_settings(snapshot)
            snapshot.commit()
        finally:
            snapshot.close()
        return removed

    # -- storage helpers -------------------------------------------------
    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    # A judging batch may legally hold the one WAL writer for its
    # 20-second budget (records work has a 30-second budget), past
    # the connection's 15-second busy timeout. Single writes from
    # the other process therefore retry, bounded, instead of losing
    # a minute check. A lock still held after this is a real failure
    # and is raised, never hidden.
    DB_LOCK_RETRY_SECONDS = 60.0

    def ex(self, sql, args=()):
        """One write.  It commits only a transaction it owns:
        when a caller has a unit of work open (its own BEGIN),
        the statement joins that unit and the caller commits
        or rolls back the whole of it.  Before v2.4.18 this
        committed unconditionally, so the first ex() inside a
        caller's batch (the pick-judging slice in picks.py
        runs under BEGIN IMMEDIATE precisely to be atomic)
        committed the batch early and a later rollback
        silently rolled back nothing -- the audit's
        money-state hazard (gap #5).  The locked-retry below
        only ever applied to an owned transaction for the
        same reason: rolling back to retry is only safe when
        the transaction is this call's own."""
        with self.lock:
            own = not self.db.in_transaction
            deadline = time.monotonic() + self.DB_LOCK_RETRY_SECONDS
            while True:
                try:
                    cur = self.db.execute(sql, args)
                    if own:
                        self.db.commit()
                    return cur.lastrowid
                except sqlite3.OperationalError as e:
                    if not own or "locked" not in str(e).lower() \
                            and "busy" not in str(e).lower():
                        raise
                    # The failed write left this connection in a
                    # stale deferred transaction: without rolling
                    # it back, every later write (the heartbeat or
                    # data-gap handler included) fails locked at
                    # once and reads keep serving the old snapshot.
                    self.db.rollback()
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise
                    time.sleep(min(0.25, left))

    @contextlib.contextmanager
    def transaction(self, immediate=False):
        """An explicit unit of work: every write inside the
        block lands together at one commit, or none of them
        land.  This is the scope a caller opens when a batch
        must be atomic -- Farm.ex joins it instead of
        committing statement by statement (v2.4.18).  A scope
        opened inside a caller's transaction joins that unit:
        the outermost owner is the one who commits or rolls
        back, so nesting never splits a batch.  ``immediate``
        takes the writer lock up front (BEGIN IMMEDIATE), the
        shape the pick batch and the records keeper already
        open by hand."""
        with self.lock:
            if self.db.in_transaction:
                yield self
                return
            self.db.execute(
                "BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield self
            except BaseException:
                self.db.rollback()
                raise
            self.db.commit()

    def get_setting(self, key, default=""):
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key, value):
        self.ex("INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))

    def _ensure_hive_bases(self):
        for name, lane, desc, drones in HIVE_BASES:
            base = self.base_by_lane(lane)
            bid = base["id"] if base else self.create_base(name, lane, desc)
            have = {r["name"] for r in self.q(
                "SELECT name FROM agents WHERE base_id=?", (bid,))}
            for dname, role in drones:
                if dname not in have:
                    self.create_agent(bid, dname, role)

    def bases_ordered(self):
        return self.q(
            "SELECT * FROM bases ORDER BY CASE lane WHEN 'eyes' THEN 0 "
            "WHEN 'trading' THEN 1 WHEN 'memory' THEN 2 ELSE 3 END, id")

    def _seed(self):
        if self.one("SELECT id FROM chats WHERE kind='main'"):
            self._ensure_hive_bases()  # existing farms gain the trading hive
            return
        main = self.ex("INSERT INTO chats(base_id,agent_id,title,kind,created)"
                       " VALUES(NULL,NULL,'Main Chat - Coordinator','main',?)",
                       (now(),))
        self.add_message(main, "coordinator",
                         "Main base online. New here? The Start Here tab "
                         "always shows the one next click. Paper trading "
                         "starts with real history, then a named setup "
                         "in one click. Real file work starts by picking "
                         "a work folder and pressing a job button. I send "
                         "the swarm and report exactly what was made, "
                         "recorded or graded.")
        self._ensure_hive_bases()
        for name, lane, desc, drones in SEED_BASES:
            bid = self.create_base(name, lane, desc)
            for dname, role in drones:
                self.create_agent(bid, dname, role)
        for row in GRANT_ROWS:
            self.upsert_money("funding", row[0], "tracked",
                              blocked_on=row[4])

    # -- bases, drones, chats --------------------------------------------
    def main_chat_id(self):
        return self.one("SELECT id FROM chats WHERE kind='main'")["id"]

    def create_base(self, name, lane="general", description=""):
        bid = self.ex("INSERT INTO bases(name,lane,description,created) "
                      "VALUES(?,?,?,?)", (name, lane, description, now()))
        self.ex("INSERT INTO chats(base_id,agent_id,title,kind,created) "
                "VALUES(?,NULL,?,'base',?)", (bid, name + " chat", now()))
        return bid

    def create_agent(self, base_id, name, role=""):
        aid = self.ex("INSERT INTO agents(base_id,name,role,created) "
                      "VALUES(?,?,?,?)", (base_id, name, role, now()))
        self.ex("INSERT INTO chats(base_id,agent_id,title,kind,created) "
                "VALUES(?,?,?,'agent',?)",
                (base_id, aid, name + " chat", now()))
        return aid

    def create_chat(self, title, base_id=None, agent_id=None):
        return self.ex("INSERT INTO chats(base_id,agent_id,title,kind,created)"
                       " VALUES(?,?,?,'chat',?)",
                       (base_id, agent_id, title, now()))

    def promote_agent(self, agent_id):
        """A drone becomes a base / production spot of its own."""
        a = self.one("SELECT * FROM agents WHERE id=?", (agent_id,))
        if not a:
            raise ValueError("That drone does not exist.")
        bid = self.create_base(a["name"] + " Base", "general",
                               "Promoted from a drone. " + (a["role"] or ""))
        self.ex("UPDATE agents SET base_id=? WHERE id=?", (bid, agent_id))
        self.ex("UPDATE chats SET base_id=? WHERE agent_id=?", (bid, agent_id))
        return bid

    def add_message(self, chat_id, speaker, text):
        return self.ex("INSERT INTO messages(chat_id,speaker,text,created) "
                       "VALUES(?,?,?,?)", (chat_id, speaker, text, now()))

    def base_by_lane(self, lane):
        return self.one("SELECT * FROM bases WHERE lane=? ORDER BY id", (lane,))

    def agent_for(self, base_id, hint=""):
        agents = self.q("SELECT * FROM agents WHERE base_id=? ORDER BY id",
                        (base_id,))
        for a in agents:
            if hint and hint.lower() in (a["name"] + " " + a["role"]).lower():
                return a
        if agents:
            return agents[0]
        aid = self.create_agent(base_id, "Worker Drone", "General work")
        return self.one("SELECT * FROM agents WHERE id=?", (aid,))

    # -- money board -------------------------------------------------------
    def upsert_money(self, lane, name, status, blocked_on="", path="",
                     price=""):
        r = self.one("SELECT id FROM money_items WHERE lane=? AND name=?",
                     (lane, name))
        if r:
            self.ex("UPDATE money_items SET status=?,blocked_on=?,path=?,"
                    "updated=? WHERE id=?",
                    (status, blocked_on, path or self.one(
                        "SELECT path FROM money_items WHERE id=?",
                        (r["id"],))["path"], now(), r["id"]))
            return r["id"]
        return self.ex("INSERT INTO money_items(lane,name,status,blocked_on,"
                       "path,price,updated) VALUES(?,?,?,?,?,?,?)",
                       (lane, name, status, blocked_on, path, price, now()))

    # -- real income: one list, duplicates asked about, all audited ----
    @staticmethod
    def income_lanes():
        return list(MONEY_LANES)

    def _income_lane(self, lane):
        text = str(lane or "").strip().lower()
        aliases = {"template": "templates", "service": "services",
                   "product": "products", "game": "games",
                   "grant": "funding", "grants": "funding"}
        text = aliases.get(text, text)
        if text not in MONEY_LANES:
            raise ValueError("Pick one of these, so a typo cannot "
                             "invent a new row: %s."
                             % ", ".join(MONEY_LANES))
        return text

    @staticmethod
    def _income_day(day):
        text = str(day or "").strip() or local_datetime().strftime("%Y-%m-%d")
        try:
            datetime.date.fromisoformat(text)
        except ValueError:
            raise ValueError("That date is not a real date (use "
                             "YYYY-MM-DD): %s" % text)
        return text

    def _income_audit(self, income_id, action, before, after, note=""):
        self.ex("INSERT INTO income_audit(ts,income_id,action,"
                "before_json,after_json,note) VALUES(?,?,?,?,?,?)",
                (now(), income_id, action, json.dumps(before or {}),
                 json.dumps(after or {}), str(note or "")))

    def income_duplicate(self, lane, amount, note="", day=""):
        """The identical row already saved, or None. The window asks
        before a second click can silently double the money."""
        lane, day = self._income_lane(lane), self._income_day(day)
        return self.one(
            "SELECT * FROM income WHERE day=? AND lane=? AND amount=? "
            "AND COALESCE(note,'')=? ORDER BY id DESC",
            (day, lane, _finite_amount(amount), str(note or "")))

    def record_income(self, lane, amount, note="", day="", source="",
                      confirm_duplicate=False, refund=False):
        amount = _finite_amount(amount)
        lane, day = self._income_lane(lane), self._income_day(day)
        if amount == 0:
            raise ValueError("Zero is not income. Nothing was saved.")
        if amount < 0 and not (refund or re.search(
                r"refund|chargeback|paid back|returned",
                str(note), re.I)):
            raise ValueError(
                "Negative money means a refund or chargeback. Say "
                "which in the note (or tick refund), so the books "
                "explain themselves. Nothing was saved.")
        duplicate = self.income_duplicate(lane, amount, note, day)
        if duplicate and not confirm_duplicate:
            raise ValueError(
                "That exact entry is already saved (%s, $%.2f, %s). "
                "Nothing was saved twice. Confirm only if it really "
                "happened twice." % (day, amount, lane))
        income_id = self.ex(
            "INSERT INTO income(day,lane,amount,note,source) "
            "VALUES(?,?,?,?,?)",
            (day, lane, amount, str(note or ""), str(source or "")))
        self._income_audit(income_id, "record", None,
                           self.one("SELECT * FROM income WHERE id=?",
                                    (income_id,)))
        return income_id

    def record_income_result(self, lane, amount, note="", day="",
                             **kwargs):
        """What the window needs: saved words, and clear the fields."""
        try:
            income_id = self.record_income(lane, amount, note, day,
                                           **kwargs)
        except ValueError as error:
            return {"ok": False, "saved": False, "clear_fields": False,
                    "warning": str(error), "text": str(error),
                    "duplicate": "already saved" in str(error)}
        row = self.one("SELECT * FROM income WHERE id=?", (income_id,))
        return {"ok": True, "saved": True, "clear_fields": True,
                "duplicate": False, "row": row,
                "text": "Saved $%.2f to %s for %s."
                        % (row["amount"], row["lane"], row["day"])}

    def income_total(self):
        r = self.one("SELECT COALESCE(SUM(amount),0) t FROM income")
        return float(r["t"])

    def income_rows(self, lane=None):
        if lane:
            return self.q("SELECT * FROM income WHERE lane=? "
                          "ORDER BY day DESC, id DESC",
                          (self._income_lane(lane),))
        return self.q("SELECT * FROM income ORDER BY day DESC, id DESC")

    def income_form_data(self, income_id):
        """The correction dialog, starting from what is really there
        -- current amount, date, lane list, note and source."""
        row = self.one("SELECT * FROM income WHERE id=?", (income_id,))
        if not row:
            raise ValueError("That income row does not exist.")
        return dict(row, lanes=list(MONEY_LANES),
                    amount_text="%.2f" % row["amount"],
                    negative_note=("Negative means a refund or "
                                   "chargeback; say which in the note."))

    def edit_income(self, income_id, amount=None, lane=None, day=None,
                    note=None, source=None, refund=False):
        with self.lock:
            before = self.one("SELECT * FROM income WHERE id=?",
                              (income_id,))
            if not before:
                raise ValueError("That income row does not exist.")
            after = dict(before)
            if amount is not None:
                after["amount"] = _finite_amount(amount)
            if lane is not None:
                after["lane"] = self._income_lane(lane)
            if day is not None:
                after["day"] = self._income_day(day)
            if note is not None:
                after["note"] = str(note)
            if source is not None:
                after["source"] = str(source)
            if after["amount"] < 0 and not (refund or re.search(
                    r"refund|chargeback|paid back|returned",
                    str(after.get("note") or ""), re.I)):
                raise ValueError("Negative money means a refund or "
                                 "chargeback. Say which in the note.")
            self.ex("UPDATE income SET day=?,lane=?,amount=?,note=?,"
                    "source=? WHERE id=?",
                    (after["day"], after["lane"], after["amount"],
                     after["note"], after.get("source") or "", income_id))
            row = self.one("SELECT * FROM income WHERE id=?",
                           (income_id,))
            self._income_audit(income_id, "edit", before, row)
            row["income_total"] = self.income_total()
            return row

    def delete_income(self, income_id, confirm=False):
        if not confirm:
            row = self.one("SELECT * FROM income WHERE id=?",
                           (income_id,))
            return {"ok": False, "needs_confirmation": True, "row": row,
                    "text": ("Delete this entry? %s" % row if row else
                             "That income row does not exist.")}
        with self.lock:
            before = self.one("SELECT * FROM income WHERE id=?",
                              (income_id,))
            if not before:
                raise ValueError("That income row does not exist.")
            self.ex("DELETE FROM income WHERE id=?", (income_id,))
            self._income_audit(income_id, "delete", before, None)
            return {"ok": True, "row": before,
                    "income_total": self.income_total(),
                    "text": "Deleted. The audit list keeps what it was."}

    def income_audit_rows(self, limit=200):
        return self.q("SELECT * FROM income_audit ORDER BY id DESC "
                      "LIMIT ?", (int(limit),))

    def income_totals(self, today=None):
        today = today or local_date()
        if isinstance(today, str):
            today = datetime.date.fromisoformat(today)
        starts = {"today": today,
                  "week": today - datetime.timedelta(days=today.weekday()),
                  "month": today.replace(day=1)}
        out = {name: {"total": 0.0, "by_lane": {lane: 0.0
                                                 for lane in MONEY_LANES}}
               for name in ("today", "week", "month", "all")}
        for row in self.q("SELECT * FROM income"):
            try:
                day = datetime.date.fromisoformat(str(row["day"])[:10])
            except ValueError:
                continue
            lane = row["lane"] if row["lane"] in MONEY_LANES else "other"
            for name, start in list(starts.items()) + [("all", None)]:
                if start is None or start <= day <= today:
                    out[name]["total"] = round(
                        out[name]["total"] + float(row["amount"] or 0), 6)
                    out[name]["by_lane"][lane] = round(
                        out[name]["by_lane"][lane]
                        + float(row["amount"] or 0), 6)
        return out

    def undo_last_income(self):
        """Remove the newest income row and return it, or None."""
        with self.lock:
            row = self.one("SELECT * FROM income ORDER BY id DESC LIMIT 1")
            if not row:
                return None
            self.ex("DELETE FROM income WHERE id=?", (row["id"],))
            self._income_audit(row["id"], "undo", row, None)
            row["income_total"] = self.income_total()
            return row

    def correct_income(self, income_id, amount, note=None, **kwargs):
        """Fix one income row. ``note=None`` keeps the note already there."""
        return self.edit_income(income_id, amount=amount, note=note,
                                **kwargs)

    # -- listed / unlisted: products only, asked first, reversible -----
    def mark_item_listed(self, item_id, confirm=False):
        row = self.one("SELECT * FROM money_items WHERE id=?", (item_id,))
        if not row:
            raise ValueError("That item does not exist.")
        if row["lane"] not in ("templates", "products"):
            return {"ok": False, "row": row,
                    "text": "%s is %s, not a product, so it cannot be "
                            "marked listed and nothing changed."
                            % (row["name"], row["lane"])}
        if not confirm:
            return {"ok": False, "needs_confirmation": True, "row": row,
                    "text": "You listed %s yourself, outside the farm? "
                            "Confirm and it will be marked listed; you "
                            "can unmark it." % row["name"]}
        self.ex("INSERT INTO money_item_history(item_id,ts,action,"
                "before_json) VALUES(?,?,?,?)",
                (item_id, now(), "listed", json.dumps(row)))
        self.ex("UPDATE money_items SET status='listed',blocked_on='',"
                "updated=? WHERE id=?", (now(), item_id))
        return {"ok": True,
                "row": self.one("SELECT * FROM money_items WHERE id=?",
                                (item_id,)),
                "text": "Marked listed. Unmark puts it back as it was."}

    def unmark_item_listed(self, item_id):
        row = self.one("SELECT * FROM money_items WHERE id=?", (item_id,))
        if not row:
            raise ValueError("That item does not exist.")
        old = self.one("SELECT * FROM money_item_history WHERE item_id=? "
                       "AND action='listed' ORDER BY id DESC", (item_id,))
        before = {}
        if old:
            try:
                before = json.loads(old["before_json"] or "{}")
            except Exception:
                before = {}
        self.ex("UPDATE money_items SET status=?,blocked_on=?,updated=? "
                "WHERE id=?",
                (before.get("status") or "draft",
                 before.get("blocked_on") or "", now(), item_id))
        self.ex("INSERT INTO money_item_history(item_id,ts,action,"
                "before_json) VALUES(?,?,?,?)",
                (item_id, now(), "unlisted", json.dumps(row)))
        return {"ok": True,
                "row": self.one("SELECT * FROM money_items WHERE id=?",
                                (item_id,)),
                "text": "Put back as it was before listing."}

    # -- one reconciled money truth, and one activity truth -------------
    def _safe_q(self, sql, args=()):
        try:
            return self.q(sql, args)
        except Exception:
            return []

    def _fetch_ts(self, *queries):
        best = None
        for sql in queries:
            rows = self._safe_q(sql)
            value = rows[0].get("t") if rows else None
            if value:
                best = max(best or 0, float(value))
        return best

    def lane_freshness(self, now_ts=None):
        """Freshness from the last price actually saved, never from a
        heartbeat bumped by a cycle that fetched nothing."""
        now_ts = time.time() if now_ts is None else now_ts
        fetched = {
            "kalshi-15m": self._fetch_ts(
                "SELECT MAX(ts) t FROM kalshi_snapshots"),
            "kalshi-longer": self._fetch_ts(
                "SELECT MAX(ts) t FROM scout_snapshots"),
            "coins": self._fetch_ts(
                "SELECT MAX(ts) t FROM spot_scans",
                "SELECT MAX(last_ts) t FROM spot_campaigns"),
            # Coins only: the Kalshi Yes+No scan in the same table
            # must not make the coin lane look fresh.
            "gaps": self._fetch_ts(
                "SELECT MAX(ts) t FROM arb_scans "
                "WHERE COALESCE(direction,'') NOT LIKE '%Kalshi%'"),
        }
        beats = {r["lane"]: r for r in
                 self._safe_q("SELECT * FROM lane_heartbeat")}
        out = {}
        for key, ts in fetched.items():
            beat = beats.get(key) or {}
            out[key] = {
                "last_fetch_ts": ts,
                "last_fetch": (_local_datetime_text(ts) if ts else ""),
                "age_seconds": (None if not ts
                                else max(0.0, now_ts - ts)),
                "status": beat.get("status") or "",
                "detail": beat.get("detail") or "",
                "text": ("Prices last fetched %s ago"
                         % plain_age(now_ts - ts) if ts else
                         "No prices fetched yet"),
            }
        return out

    def money_board_data(self, now_ts=None):
        """Every row reconciles. The $1,000 book is the dynamic picks;
        the older separate test is its own row and never inside it.
        Blocked is split the way it means: skipped for safety, could
        not buy, needs you. Fees say finished and open apart."""
        now_ts = time.time() if now_ts is None else now_ts
        labels = [("kalshi-15m", "15-minute and faster (fake)"),
                  ("kalshi-longer", "Longer markets (fake)"),
                  ("coins", "Coins (fake)"),
                  ("polymarket", "Polymarket (fake)"),
                  ("gaps", "Price gaps (fake)"),
                  ("older-test", "Older separate test (fake, not in "
                                 "the main total)"),
                  ("templates", "Templates"), ("services", "Services"),
                  ("products", "Products"), ("games", "Games"),
                  ("funding", "Funding"), ("content", "Music and content"),
                  ("other", "Other"), ("income", "Real income")]
        lanes = {key: {"key": key, "label": label, "made": 0.0,
                       "lost": 0.0, "net": 0.0, "fees": 0.0,
                       "fees_finished": 0.0, "fees_open": 0.0,
                       "skipped_safety": 0, "could_not_buy": 0,
                       "needs_you": 0, "blocked": 0, "blocked_items": 0, "open": 0, "waiting": 0,
                       "finished": 0, "freshness": "", "note": "",
                       "items": [], "trade_ids": [],
                       "periods": {"today": 0.0, "week": 0.0,
                                   "month": 0.0}}
                 for key, label in labels}
        today = local_datetime(now_ts).date()
        starts = {"today": today,
                  "week": today - datetime.timedelta(days=today.weekday()),
                  "month": today.replace(day=1)}

        def add_periods(lane, ts, pnl):
            if not ts:
                return
            try:
                day = local_datetime(ts).date()
            except Exception:
                return
            for name, start in starts.items():
                if start <= day <= today:
                    lane["periods"][name] = round(
                        lane["periods"][name] + pnl, 6)

        def finished(key, pnl, ts=None, fees=0.0):
            if pnl is None:
                return
            lane = lanes[key]
            lane["finished"] += 1
            lane["made" if pnl > 0 else "lost"] += abs(float(pnl))
            lane["fees_finished"] += float(fees or 0)
            add_periods(lane, ts, float(pnl))

        def trade_key(row):
            lane = str(row.get("lane") or "").lower()
            if lane == "polymarket":
                return "polymarket"
            if "coin" in lane or "spot" in lane:
                return "coins"
            if "arb" in lane or "gap" in lane:
                return "gaps"
            seconds = None
            try:
                numbers = json.loads(row.get("numbers") or "{}")
                seconds = next((numbers.get(k) for k in
                                ("timeframe_seconds", "duration_seconds",
                                 "length_seconds", "window_seconds",
                                 "seconds") if numbers.get(k)), None)
                if not seconds:
                    m = re.search(r"(\d+)(m|h|d)$",
                                  str(row.get("symbol") or "").lower())
                    if m:
                        seconds = float(m.group(1)) * {
                            "m": 60, "h": 3600, "d": 86400}[m.group(2)]
            except Exception:
                pass
            if "longer" in lane or (seconds and float(seconds) > 960):
                return "kalshi-longer"
            return "kalshi-15m"

        campaigns = {r["id"]: r for r in
                     self._safe_q("SELECT * FROM spot_campaigns")}

        def campaign_qty(row):
            try:
                lots = json.loads((row or {}).get("lots") or "[]")
            except Exception:
                lots = []
            return sum(float(x.get("qty") or 0) for x in lots
                       if isinstance(x, dict))

        mirrored = set()
        dynamic_pnl = 0.0
        dynamic_net = {}
        for row in self._safe_q("SELECT * FROM dynamic_picks"):
            key = trade_key(row)
            lanes[key]["trade_ids"].append(row["id"])
            campaign = (campaigns.get(row.get("external_id"))
                        if row.get("lane") == "coins"
                        and row.get("external_kind") in
                        (None, "", "spot_campaign") else None)
            if campaign is not None:
                mirrored.add(campaign["id"])
            bought = bool(row.get("filled")) or bool(
                campaign and (campaign_qty(campaign)
                              or float(campaign.get("fees") or 0)))
            fees = (float(campaign.get("fees") or 0)
                    if campaign is not None else
                    float(row.get("fee") or 0)
                    + float(row.get("exit_fee") or 0))
            if not (row.get("state") == "settled" and bought
                    or row.get("state") == "open" and bought):
                fees = 0.0
            if row.get("state") == "settled":
                finished(key, row.get("pnl"),
                         row.get("outcome_ts") or row.get("created"), fees)
                dynamic_pnl += float(row.get("pnl") or 0)
                dynamic_net[key] = dynamic_net.get(key, 0.0) + float(
                    row.get("pnl") or 0)
            elif row.get("state") == "no_fill":
                lanes[key]["could_not_buy"] += 1
            elif row.get("state") == "refused":
                lanes[key]["skipped_safety"] += 1
            elif row.get("state") in ("open", "pending"):
                lanes[key]["open" if bought else "waiting"] += 1
                lanes[key]["fees_open"] += fees
        # Old risk refusals belong to the older test that made them.
        lanes["older-test"]["skipped_safety"] += len(self._safe_q(
            "SELECT id FROM trading_audit WHERE kind='risk_refusal'"))
        for row in self._safe_q("SELECT * FROM kalshi_paper"):
            fees = float(row.get("entry_fee") or 0) + float(
                row.get("exit_fee") or 0)
            if row.get("state") == "open":
                lanes["older-test"]["open"] += 1
                lanes["older-test"]["fees_open"] += fees
            else:
                finished("older-test", row.get("pnl"),
                         row.get("exit_ts") or row.get("entry_ts"), fees)
        lanes["older-test"]["note"] = (
            "Its own earlier test. It is not in the main fake-money "
            "total, so the rows add up.")
        separate_coins = 0
        for row in campaigns.values():
            if row["id"] in mirrored:
                continue
            separate_coins += 1
            if row.get("state") == "CLOSED":
                finished("coins", float(row.get("cash") or 0)
                         + float(row.get("vault") or 0)
                         - float(row.get("start_money") or 0),
                         row.get("last_ts"), row.get("fees"))
            else:
                lanes["coins"]["open" if campaign_qty(row)
                               else "waiting"] += 1
                lanes["coins"]["fees_open"] += float(row.get("fees") or 0)
        if separate_coins:
            lanes["coins"]["note"] = (
                "%s with no pick row, still inside the one allowance."
                % plural(separate_coins, "coin campaign"))
        # Automatic coin lane, the same fake-money allowance: its finished
        # fake legs are this row's money, its checks are not. The
        # Kalshi Yes+No rows in the same table are not coin checks.
        scans = self._safe_q("SELECT * FROM arb_scans")
        cleared = sum(1 for r in scans if r.get("executable"))
        lanes["gaps"]["skipped_safety"] += len(scans) - cleared
        gap_trades = self._safe_q("SELECT * FROM arb_trades")
        for row in gap_trades:
            if row.get("state") == "OPEN":
                lanes["gaps"]["open"] += 1
                lanes["gaps"]["fees_open"] += float(row.get("buy_fee") or 0)
            else:
                finished("gaps", float(row.get("net") or 0),
                         row.get("ts"),
                         float(row.get("buy_fee") or 0)
                         + float(row.get("sell_fee") or 0))
        try:
            gap_set_up = not self.spot.missing(arb=True)
        except Exception:
            gap_set_up = bool(scans)
        lanes["gaps"]["note"] = (
            "Automatic every minute, the same fake-money allowance. %s, %d "
            "cleared both fees, slippage and margin, %s finished. "
            "A check is not a trade."
            % (plural(len(scans), "price-gap check"), cleared,
               plural(len(gap_trades), "fake trade")) if scans else
            "Automatic every minute, the same fake-money allowance; no coin "
            "price-gap check saved yet." if gap_set_up else
            "Not set up: save its fake money, slippage and safety "
            "margin and it runs by itself every minute.")
        lanes["gaps"]["turned_on"] = bool(scans or gap_set_up)
        items = self._safe_q("SELECT * FROM money_items ORDER BY lane, id")
        for row in items:
            key = row["lane"] if row["lane"] in lanes else "other"
            lanes[key]["items"].append(row)
            if (str(row.get("blocked_on") or "").strip()
                    or row.get("status") in ("blocked", "draft")) \
                    and row.get("status") != "listed":
                lanes[key]["blocked_items"] += 1  # tracked item, not an approval
            if "ready" in str(row.get("status") or ""):
                lanes[key]["open"] += 1
        for key in MONEY_LANES:
            rows = lanes[key]["items"]
            if rows and not lanes[key]["note"]:
                lanes[key]["note"] = "%s, %d listed." % (
                    plural(len(rows), "item"),
                    sum(1 for r in rows if r["status"] == "listed"))
            elif not rows:
                lanes[key]["note"] = "Nothing here yet."
            stamps = sorted(str(r.get("updated") or "") for r in rows)
            lanes[key]["freshness"] = (
                "Last saved %s" % stamps[-1] if stamps and stamps[-1]
                else "Nothing saved yet")
        totals = self.income_totals(today)
        for row in self._safe_q("SELECT * FROM income"):
            finished("income", row.get("amount"), row.get("day"))
        lanes["income"]["note"] = (
            "Money you recorded yourself. Refunds are negative rows "
            "with their reason in the note.")
        lanes["income"]["freshness"] = (
            "Last entry %s" % max(
                (str(r["day"]) for r in self._safe_q(
                    "SELECT day FROM income")), default="")
            if lanes["income"]["finished"] else "Nothing recorded yet")
        fresh = self.lane_freshness(now_ts)
        for key, data in fresh.items():
            lanes[key].update(last_fetch_ts=data["last_fetch_ts"],
                              freshness=data["text"])
        for lane in lanes.values():
            lane["net"] = round(lane["made"] - lane["lost"], 6)
            lane["fees"] = round(lane["fees_finished"], 6)
            lane["fees_total"] = round(lane["fees_finished"]
                                       + lane["fees_open"], 6)
            lane["fees_note"] = (
                "Fees shown are finished trades only ($%.2f); open "
                "trades have paid $%.2f so far, not in that column."
                % (lane["fees_finished"], lane["fees_open"]))
            lane["blocked"] = lane["needs_you"] + lane["blocked_items"]
            for field in ("made", "lost", "fees_finished", "fees_open"):
                lane[field] = round(lane[field], 6)
        summary = {}
        try:
            summary = self.trading.picks.summary(now_ts) or {}
        except Exception:
            summary = {}
        started = summary.get("allowance")
        for key, value in dynamic_net.items():
            lanes[key]["main_book_net"] = round(value, 6)
        book_net = round(sum(lanes[k]["net"] for k in
                             ("kalshi-15m", "kalshi-longer", "coins",
                              "polymarket", "gaps")), 6)
        finished_total = (book_net if started is None
                          else summary.get("pnl", book_net))
        headline = {
            "started": started,
            "fake_pnl": finished_total,
            "now": summary.get("worth"),
            "worth_now": summary.get("worth"), "worth": summary.get("worth"),
            "waiting": summary.get("waiting"), "in_trades": summary.get("in_trades"),
            "bought": summary.get("bought"), "committed": summary.get("committed"),
            "unrealized": summary.get("unrealized"), "fees": summary.get("fees"),
            "free_cash": summary.get("cash"),
            "working": summary.get("working"),
            "set_aside": summary.get("vault"),
            "set_aside_note": ("Set aside from wins is win money "
                               "moved out of reach; free cash is what "
                               "new fake trades may use."),
            # Trade-exit approvals went with their apparatus
            # (v2.4.2 merge): a planned sell needs nobody, so the
            # count is the lanes' own needs_you, and blocked items
            # are tracked work, not approvals.
            "needs_you": sum(l["needs_you"] for l in lanes.values()),
            "needs_you_detail": "%d tracked blocked item(s) are not approvals" % sum(l["blocked_items"] for l in lanes.values()),
            "skipped_safety": sum(l["skipped_safety"]
                                  for l in lanes.values()),
            "could_not_buy": sum(l["could_not_buy"]
                                 for l in lanes.values()),
            "older_test_net": lanes["older-test"]["net"],
            "real_income": lanes["income"]["net"],
            "reconciles": abs(book_net - float(finished_total or 0)) < 0.005,
            "periods": totals,
        }
        trading_keys = ("kalshi-15m", "kalshi-longer", "coins",
                        "polymarket", "gaps")
        visible = [lanes[key] for key, _ in labels
                   if key in trading_keys
                   or (key == "older-test"
                       and (lanes[key]["finished"] or lanes[key]["open"]
                            or lanes[key]["skipped_safety"]))
                   or lanes[key]["items"]
                   or (key == "income" and lanes[key]["finished"])]
        return {"headline": headline, "lanes": visible,
                "all_lanes": [lanes[key] for key, _ in labels],
                "items": items, "freshness": fresh,
                "income_totals": totals}

    def activity_data(self, limit=200):
        """What the farm is really doing: trading, watcher, records,
        swarm, history, alerts and file tasks in one plain timeline.
        A farm with 358 picks can never say nothing has run."""
        tasks = self._safe_q("SELECT * FROM tasks ORDER BY id DESC")
        for task in tasks:
            task["duration_seconds"] = _text_seconds_between(
                task.get("started") or task.get("created"),
                task.get("finished"))
            task["duration"] = (plain_age(task["duration_seconds"])
                                if task["duration_seconds"] is not None
                                else "")
        counts = {name: sum(1 for t in tasks if t["status"] == name)
                  for name in ("running", "queued", "done", "failed",
                               "stopped")}
        events = []

        def event(ts, kind, text, status=""):
            if ts:
                events.append({"ts": float(ts) if not isinstance(ts, str)
                               else (_text_ts(ts) or 0), "kind": kind,
                               "text": text, "status": status,
                               "when": ts if isinstance(ts, str) else
                               _local_datetime_text(float(ts))})

        for t in tasks[:100]:
            event(t.get("finished") or t.get("created"), "file work",
                  "%s -- %s" % (t["title"], t["status"]), t["status"])
        picks = self._safe_q("SELECT * FROM dynamic_picks "
                             "ORDER BY id DESC LIMIT 100")
        for r in picks:
            event(r.get("outcome_ts") or r.get("created"), "trading",
                  "%s %s: %s" % (r.get("lane") or "trade",
                                 r.get("symbol") or "", r.get("state")),
                  r.get("state") or "")
        for r in self._safe_q("SELECT MAX(ts) ts, COUNT(*) c FROM "
                              "spot_scans"):
            if r.get("ts"):
                event(r["ts"], "coins", "Coin scans saved: %d rows, "
                      "latest check" % r["c"])
        for r in self._safe_q("SELECT * FROM lane_heartbeat"):
            event(r.get("last_check"), "watcher",
                  "%s: %s. %s" % (r["lane"], r.get("status"),
                                  r.get("detail") or ""),
                  r.get("status") or "")
        for r in self._safe_q("SELECT * FROM watcher_gaps "
                              "ORDER BY id DESC LIMIT 20"):
            event(r.get("ended"), "gap", "Gap of %s (%s)"
                  % (plain_age(r.get("seconds") or 0),
                     r.get("note") or "watcher not running"))
        for table, kind in (("records_audit", "records"),
                            ("kalshi_history_events", "history"),
                            ("trade_engine_alerts", "alerts")):
            for r in self._safe_q("SELECT * FROM %s ORDER BY id DESC "
                                  "LIMIT 30" % table):
                event(r.get("ts") or r.get("created") or r.get("ended"),
                      kind, str(r.get("detail") or r.get("reason")
                                or r.get("kind") or r.get("label")
                                or kind)[:240])
        jobs = self._safe_q("SELECT * FROM swarm_jobs ORDER BY id DESC "
                            "LIMIT 50")
        for r in jobs:
            event(r.get("finished") or r.get("created"), "swarm",
                  "%s -- %s" % (r.get("title") or r.get("kind"),
                                r.get("status")), r.get("status") or "")
        for r in self._safe_q("SELECT * FROM approvals "
                              "WHERE status='waiting' ORDER BY id DESC"):
            event(r.get("created"), "needs you",
                  str(r.get("detail") or "")[:240], "waiting")
        events = sorted((e for e in events if e["ts"]),
                        key=lambda e: e["ts"], reverse=True)[:int(limit)]
        failed = [t for t in tasks if t["status"] == "failed"]
        return {
            "counts": counts, "tasks": tasks, "timeline": events,
            "now": [t for t in tasks if t["status"] == "running"]
                   + [j for j in jobs if j.get("status") == "running"],
            "next": [t for t in tasks if t["status"] == "queued"],
            "needs_you": self._safe_q(
                "SELECT * FROM approvals WHERE status='waiting'"),
            "failed": failed,
            "picks": len(self._safe_q("SELECT id FROM dynamic_picks")),
            "text": ("%d running, %d queued, %d done, %d failed, "
                     "%d stopped; %s judged, %s in the timeline."
                     % (counts["running"], counts["queued"],
                        counts["done"], counts["failed"],
                        counts["stopped"],
                        plural(len(self._safe_q(
                            "SELECT id FROM dynamic_picks")), "pick"),
                        plural(len(events), "event"))),
        }

    def stop_swarm(self):
        """Stop with an answer: queued work stops now, a running tool
        is asked to stop at its next safe point, counts say which."""
        self.cancel_flag.set()
        queued = self._safe_q("SELECT id FROM tasks WHERE status='queued'")
        running = self._safe_q(
            "SELECT id,title FROM tasks WHERE status='running'")
        self.ex("UPDATE tasks SET status='stopped',finished=?,"
                "error='Stopped by you before it started.' "
                "WHERE status='queued'", (now(),))
        return {"stopped_queued": len(queued),
                "running_asked_to_stop": running,
                "text": ("Stopped %s that had not started. %s"
                         % (plural(len(queued), "task"),
                            "%s running was asked to stop at its next "
                            "safe point, so no half-written pack is "
                            "claimed." % plural(len(running), "task")
                            if running else "Nothing was running."))}

    def approvals_data(self, status="waiting", include_archived=False,
                       limit=300):
        rows = self._safe_q("SELECT * FROM approvals ORDER BY id DESC")
        kinds = {"outward": "Something to send or list yourself",
                 "shell": "Command on this computer",
                 "destructive": "Move a file to trash",
                 "dreaming": "Memory note", "trade_exit": "Fake trade"}
        out = []
        for row in rows:
            if row.get("archived") and not include_archived:
                continue
            if status not in (None, "all") and row["status"] != status:
                continue
            row = dict(row, plain_kind=kinds.get(row["kind"], row["kind"]),
                       can_decide=row["status"] == "waiting",
                       can_archive=row["status"] != "waiting")
            out.append(row)
        return out[:int(limit)]

    def archive_approval(self, approval_id):
        row = self.one("SELECT * FROM approvals WHERE id=?",
                       (approval_id,))
        if not row or row["status"] == "waiting":
            return {"ok": False, "row": row,
                    "text": "Only a finished decision can be archived."}
        self.ex("UPDATE approvals SET archived=1 WHERE id=?",
                (approval_id,))
        return {"ok": True, "text": "Archived. It is kept, not deleted."}

    # -- emergency stop ----------------------------------------------------
    def stop_state(self):
        stopped = self.get_setting("farm_stopped") == "1"
        reason = self.get_setting("farm_stopped_reason")
        trading_state = {}
        fn = getattr(getattr(self, "trading", None), "stop_state", None)
        if callable(fn):
            try:
                trading_state = fn() or {}
            except Exception:
                trading_state = {}
        # Honest split: a Kalshi pause returns before its trades can
        # be checked, so "watched and protected" is never claimed
        # for a lane that cannot be reached.
        try:
            paused_until = float(self.get_setting(
                "trading_kalshi_paused_until", "") or 0)
        except ValueError:
            paused_until = 0.0
        kalshi_paused = paused_until > time.time()
        fresh = self.lane_freshness()
        banner_lanes = {
            "coins": dict(fresh["coins"], watched=True,
                          text="Coins stay watched. "
                               + fresh["coins"]["text"] + "."),
            "kalshi": {
                "watched": not kalshi_paused,
                "paused_until": paused_until or None,
                "text": ("Kalshi cannot be checked until %s (the "
                         "price feed asked it to slow down), so its "
                         "open trades are not being watched until then."
                         % _local_time(paused_until, with_zone=True)
                         if kalshi_paused else
                         "Kalshi trades already open stay checked. "
                         + fresh["kalshi-15m"]["text"] + ".")},
        }
        text = ("Emergency Stop is on. No new trades or work will "
                "start, and nothing was dumped. "
                + banner_lanes["coins"]["text"] + " "
                + banner_lanes["kalshi"]["text"]
                + " Recording income by hand still works."
                if stopped else
                "Emergency Stop is off. New work may start; every "
                "safety check still applies.")
        return {
            "stopped": stopped,
            "farm_stopped": stopped,
            "stopped_at": self.get_setting("farm_stopped_at"),
            "since": trading_state.get("since") if stopped else None,
            "reason": reason if stopped else "",
            "detail": reason if stopped else "",
            "text": text,
            "recording": self.get_setting("trading_recording") == "1",
            "new_trades_stopped":
                self.get_setting("trading_stopped") == "1",
            "trading_stopped":
                self.get_setting("trading_stopped") == "1",
            "trading_auto": self.get_setting("trading_auto") == "1",
            "coins_continuous":
                self.get_setting("spot_continuous") == "1",
            "dynamic_picks": self.get_setting("dyn_enabled") == "1",
            "open": trading_state.get("open") or {},
            "monitoring": bool(stopped
                               and trading_state.get("monitoring")),
            "banner": text if stopped else "",
            "banner_lanes": banner_lanes,
            "kalshi_paused": kalshi_paused,
            "income_still_works": True,
        }

    def is_stopped(self):
        return self.get_setting("farm_stopped") == "1"

    def stop_all(self, reason=""):
        """Block new work without sabotaging trades already open.

        ``farm_stopped`` is the canonical switch. Trading's own stop
        is called so unfilled fake entries are cancelled and open
        trades keep their plans, but recording, coin watching and
        the dynamic crew are left exactly as you set them. The
        old trade gate and edge-rule switch are remembered for
        Resume. Queued file tasks are cancelled; a tool already
        running finishes its own file instead of leaving half a pack.
        """
        with self.lock:
            already = self.is_stopped()
            if not already:
                self.set_setting(
                    "farm_stopped_previous_trading_stopped",
                    self.get_setting("trading_stopped", "0") or "0")
                self.set_setting(
                    "farm_stopped_previous_trading_auto",
                    self.get_setting("trading_auto", "0") or "0")
                self.set_setting("farm_stopped_at", now())
            cancelled = {}
            fn = getattr(getattr(self, "trading", None), "stop_all", None)
            if callable(fn):
                cancelled = (fn(reason=str(reason or "")) or {}).get(
                    "cancelled") or {}
            else:
                self.set_setting("farm_stopped", "1")
                self.set_setting("trading_stopped", "1")
                self.set_setting("trading_auto", "0")
                self.set_setting("farm_stopped_ts",
                                 repr(float(time.time())))
            self.set_setting("farm_stopped", "1")
            self.set_setting("trading_stopped", "1")
            self.set_setting("farm_stopped_reason", str(reason or ""))
            self.cancel_flag.set()
            return dict(self.stop_state(), cancelled=cancelled)

    def resume_all(self):
        """Clear the emergency stop and put the old trade gate back.

        If new trades were already stopped before the emergency
        stop, they stay stopped; the edge rule goes back to the
        switch you had set. Recording and watching switches were
        never touched, and cancelled entries stay cancelled.
        """
        with self.lock:
            previous = self.get_setting(
                "farm_stopped_previous_trading_stopped", "")
            previous_auto = self.get_setting(
                "farm_stopped_previous_trading_auto", "")
            fn = getattr(getattr(self, "trading", None),
                         "resume_all", None)
            if callable(fn):
                fn()
            self.set_setting("farm_stopped", "0")
            self.set_setting("farm_stopped_at", "")
            self.set_setting("farm_stopped_ts", "")
            self.set_setting("farm_stopped_reason", "")
            if previous in ("0", "1"):
                self.set_setting("trading_stopped", previous)
            if previous_auto in ("0", "1"):
                self.set_setting("trading_auto", previous_auto)
            self.set_setting(
                "farm_stopped_previous_trading_stopped", "")
            self.set_setting("farm_stopped_previous_trading_auto", "")
            self.cancel_flag.clear()
            return self.stop_state()

    # -- backup, export and restore ----------------------------------------
    @staticmethod
    def _backup_relative_ok(relative):
        parts = Path(relative).parts
        if (not parts or _excluded_parts(parts)
                or parts[0] == "backups"
                or Path(relative).as_posix() == "watcher-install.json"
                or parts[-1] == "watcher.pid"):
            # watcher-install.json holds this computer's absolute
            # paths; restored elsewhere it would only confuse.
            return False
        low = parts[-1].lower()
        if low.endswith((".db", ".db-wal", ".db-shm", ".db-journal",
                         ".sqlite", ".sqlite3", ".lock", ".tmp",
                         ".temp", "~")):
            return False
        return not re.search(r"\.log(?:\.\d+)?$", low)

    def _backup_files(self):
        files = []
        for root, dirs, names in os.walk(self.data_dir, followlinks=False):
            root = Path(root)
            relative_root = root.relative_to(self.data_dir)
            dirs[:] = sorted(
                name for name in dirs
                if not _excluded_parts((relative_root / name).parts)
                and not is_link(root / name)
                and not (not relative_root.parts and name == "backups"))
            for name in sorted(names):
                relative = relative_root / name
                path = root / name
                if (self._backup_relative_ok(relative)
                        and path.is_file() and not is_link(path)
                        and _file_is_safe(path)):
                    files.append(relative)
        return sorted(files, key=lambda path: path.as_posix())

    def backup_choices(self):
        """The choice and the privacy warning, in plain words."""
        return {
            "choices": [
                {"key": "database", "label": "Database only",
                 "detail": "The saved record and its data files. "
                           "Finished packs and listings are not in it."},
                {"key": "database+output",
                 "label": "Database + finished output",
                 "detail": "The record plus the finished output "
                           "folders the farm made. Bigger."}],
            "privacy_warning": (
                "A backup is not encrypted. It holds your chats, "
                "income and everything in the database, including "
                "anything you typed into it. Secret-named and hidden "
                "files and files with key-shaped text are left out, "
                "but no scan can promise a database holds no private "
                "words. Keep the zip somewhere private."),
            "last_backup": self.last_backup(),
        }

    def last_backup(self):
        path = self.get_setting("last_backup_path")
        return {"path": path, "at": self.get_setting("last_backup_at"),
                "scope": self.get_setting("last_backup_scope"),
                "exists": bool(path and Path(path).is_file()),
                "text": ("Last backup %s: %s"
                         % (self.get_setting("last_backup_at"), path)
                         if path else "No backup made yet.")}

    def list_backups(self, folder=None):
        roots = [Path(folder).expanduser()] if folder else [
            self.data_dir / "backups"]
        last = self.get_setting("last_backup_path")
        if last:
            roots.append(Path(last).parent)
        seen, out = set(), []
        for root in roots:
            for path in sorted(root.glob("*.zip")) if root.is_dir() else []:
                if str(path) in seen:
                    continue
                seen.add(str(path))
                out.append({"path": str(path),
                            "bytes": path.stat().st_size,
                            "modified": saved_stamp(
                                path.stat().st_mtime)})
        return sorted(out, key=lambda r: r["modified"], reverse=True)

    def automatic_backup_if_due(self, folder=None, now_ts=None,
                                progress=None):
        """Off unless you turned it on; then one database backup
        when the saved interval has passed, never a burst."""
        now_ts = time.time() if now_ts is None else now_ts
        if self.get_setting("automatic_backup_enabled") != "1":
            return {"ran": False, "reason": "Automatic backup is off."}
        try:
            days = max(1.0, float(self.get_setting(
                "automatic_backup_days", "7") or 7))
            last = float(self.get_setting("last_backup_ts", "") or 0)
        except ValueError:
            days, last = 7.0, 0.0
        if last and now_ts - last < days * 86400:
            return {"ran": False, "reason": "Not due yet.",
                    "next_ts": last + days * 86400}
        target = Path(folder).expanduser() if folder else (
            self.data_dir / "backups")
        target.mkdir(parents=True, exist_ok=True)
        result = self.backup_to(target, progress=progress)
        return dict(result, ran=True)

    def _finished_output_roots(self, given=None):
        roots = []
        for value in given or []:
            if Path(value).expanduser().is_dir():
                roots.append(Path(value).expanduser())
        if not roots:
            for row in self._safe_q(
                    "SELECT DISTINCT out_dir FROM tasks "
                    "WHERE COALESCE(out_dir,'')<>''"):
                if Path(row["out_dir"]).is_dir():
                    roots.append(Path(row["out_dir"]))
            for row in self._safe_q(
                    "SELECT output_dir FROM template_products "
                    "WHERE COALESCE(output_dir,'')<>''"):
                if Path(row["output_dir"]).is_dir():
                    roots.append(Path(row["output_dir"]))
        seen, out = set(), []
        for root in roots:
            if str(root.resolve()) not in seen and not _is_within(
                    root, self.data_dir):
                seen.add(str(root.resolve())); out.append(root)
        return out

    def backup_to(self, path, include_output=False,
                  output_roots=None, progress=None, overwrite=False,
                  database_only=False):
        """Write and verify one zip backup of the database and data files.

        The database is copied with SQLite's backup API, secret-named
        settings are removed from that copy, and hidden files,
        symlinks, keys, tokens, credentials, logs, locks, caches and
        older backups never enter the zip. ``manifest.json`` carries
        the size and SHA-256 of every payload entry, measured from
        the zip itself. A directory path gets a timestamped zip in it.
        """
        if not str(path or "").strip():
            raise ValueError("Pick where the backup should be saved.")
        destination = Path(path).expanduser()
        if destination.is_dir():
            stamp = _local_stamp()
            destination = destination / ("agent-farm-backup-%s.zip" % stamp)
            number = 2
            while destination.exists():
                destination = (destination.parent /
                               ("agent-farm-backup-%s-%d.zip"
                                % (stamp, number)))
                number += 1
        if (_is_within(destination, self.data_dir)
                and not _is_within(destination, self.data_dir / "backups")):
            raise ValueError(
                "Save the backup outside the farm data folder, or in "
                "its backups folder, so it cannot replace live data.")
        if destination.exists() and not overwrite:
            raise ValueError("That backup file is already there, so it "
                             "was not overwritten: %s. Pick a new name "
                             "or confirm replacing it." % destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        flagged = []
        handle, temp_name = tempfile.mkstemp(
            prefix=".agent-farm-backup-", suffix=".zip",
            dir=str(destination.parent))
        os.close(handle)
        temp = Path(temp_name)
        try:
            with tempfile.TemporaryDirectory(
                    prefix="agent-farm-snapshot-") as folder:
                snapshot = Path(folder) / "agent-farm.db"
                removed = self._snapshot_database(snapshot)
                integrity = _database_integrity(snapshot)
                if not integrity["ok"]:
                    raise ValueError(
                        "The database copy failed its integrity check, "
                        "so no backup was claimed: %s"
                        % "; ".join(integrity["messages"]))
                entries = [{"path": "database/agent-farm.db",
                            "kind": "database"}]
                with zipfile.ZipFile(temp, "w",
                                     zipfile.ZIP_DEFLATED) as archive:
                    archive.write(snapshot, "database/agent-farm.db")
                    plan = []
                    if not database_only:
                        plan += [("file", self.data_dir / r, r)
                                 for r in self._backup_files()]
                    if include_output:
                        for number, root in enumerate(
                                self._finished_output_roots(output_roots)):
                            label = "%02d-%s" % (number + 1,
                                                 slug(root.name, "output"))
                            for row in scan_files(root):
                                plan.append(("output", row["path"],
                                             Path(label) / row["rel"]))
                    for number, (kind, source, relative) in enumerate(plan):
                        if progress:
                            progress(number, len(plan) + 1,
                                     "Backing up %s" % relative)
                        if (not source.is_file() or is_link(source)
                                or (kind == "file" and not
                                    self._backup_relative_ok(relative))):
                            continue
                        if content_secret_hit(source):
                            flagged.append(str(relative))
                            continue
                        archive_path = (("data/" if kind == "file"
                                         else "output/")
                                        + relative.as_posix())
                        if any(e["path"] == archive_path for e in entries):
                            continue
                        archive.write(source, archive_path)
                        entries.append({
                            "path": archive_path, "kind": kind,
                            "relative_path": relative.as_posix()})
                    if progress:
                        progress(len(plan) + 1, len(plan) + 1,
                                 "Checking the backup")
            with zipfile.ZipFile(temp) as archive:
                for entry in entries:
                    with archive.open(entry["path"]) as stream:
                        entry["sha256"], entry["bytes"] = _hash_stream(stream)
            manifest = {
                "format": _BACKUP_FORMAT,
                "version": _BACKUP_VERSION,
                "app_version": VERSION,
                "created": now(),
                "database": "database/agent-farm.db",
                "file_count": len(entries) - 1,
                "excluded_secret_settings": removed,
                "excluded_key_shaped_files": flagged,
                "scope": ("database+output" if include_output else
                          "database"),
                "entries": entries,
            }
            with zipfile.ZipFile(temp, "a", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            verified = self._validate_backup(temp)
            os.replace(temp, destination)
            self.set_setting("last_backup_path", str(destination))
            self.set_setting("last_backup_at", now())
            self.set_setting("last_backup_ts", repr(time.time()))
            self.set_setting("last_backup_scope", manifest["scope"])
            return {
                "path": str(destination),
                "bytes": destination.stat().st_size,
                "file_count": manifest["file_count"],
                "entries": entries,
                "manifest": manifest,
                "integrity": verified["integrity"],
                "verified": True,
                "scope": manifest["scope"],
                "excluded_key_shaped_files": flagged,
                "privacy_warning": self.backup_choices()[
                    "privacy_warning"],
                "text": ("Backup checked and saved: %s (%s plus the "
                         "database, %s). Secret-named, hidden and "
                         "key-shaped files were left out%s. It is not "
                         "encrypted and the database holds your chats "
                         "and income, so keep it private."
                         % (destination,
                            plural(manifest["file_count"], "file"),
                            "finished output included" if include_output
                            else "finished packs not included",
                            " (%s)" % ", ".join(flagged) if flagged
                            else "")),
            }
        finally:
            temp.unlink(missing_ok=True)

    @classmethod
    def _validate_backup(cls, path):
        path = Path(path).expanduser()
        if not path.is_file():
            raise ValueError("That backup is not there: %s" % path)
        try:
            archive = zipfile.ZipFile(path)
        except Exception as error:
            raise ValueError("That is not a readable backup zip: %s"
                             % error)
        with archive:
            names = archive.namelist()
            # Case-insensitive too: Report.md + report.md are two
            # files on Linux and one silently-overwritten file on
            # Windows, so that backup is refused here, plainly.
            if len(names) != len({n.lower() for n in names}):
                raise ValueError("That backup has duplicate entries.")
            bad = archive.testzip()
            if bad:
                raise ValueError("That backup is damaged at %s." % bad)
            for info in archive.infolist():
                mode = info.external_attr >> 16
                if (_safe_archive_path(info.filename) is None
                        or info.is_dir() or info.flag_bits & 0x1
                        or (mode & 0o170000) == 0o120000):
                    raise ValueError(
                        "That backup has an unsafe entry: %s"
                        % info.filename)
            if "manifest.json" not in names:
                raise ValueError("That zip has no DUBHUB manifest.")
            try:
                manifest = json.loads(archive.read("manifest.json"))
            except Exception:
                raise ValueError("That backup manifest cannot be read.")
            if (not isinstance(manifest, dict)
                    or manifest.get("format") != _BACKUP_FORMAT
                    or manifest.get("version") != _BACKUP_VERSION
                    or not isinstance(manifest.get("entries"), list)):
                raise ValueError("That is not an DUBHUB backup.")
            entries = manifest["entries"]
            paths = [entry.get("path") for entry in entries
                     if isinstance(entry, dict)]
            if (len(paths) != len(entries)
                    or len(paths) != len({str(p).lower()
                                          for p in paths})
                    or set(names) != {"manifest.json"} | set(paths)):
                raise ValueError(
                    "That backup does not match its own manifest.")
            databases = [entry for entry in entries
                         if entry.get("kind") == "database"]
            if (len(databases) != 1
                    or databases[0].get("path")
                    != "database/agent-farm.db"):
                raise ValueError("That backup has no single farm database.")
            for entry in entries:
                if _safe_archive_path(entry["path"]) is None:
                    raise ValueError("That backup has an unsafe path.")
                if entry.get("kind") == "file":
                    relative = _safe_archive_path(
                        entry.get("relative_path"))
                    if (relative is None
                            or entry["path"] != "data/" + relative.as_posix()
                            or not cls._backup_relative_ok(relative)):
                        raise ValueError(
                            "That backup has a file that may not be "
                            "restored: %s" % entry["path"])
                elif entry.get("kind") == "output":
                    relative = _safe_archive_path(
                        entry.get("relative_path"))
                    if (relative is None
                            or entry["path"] != "output/"
                            + relative.as_posix()
                            or _excluded_parts(relative.parts)):
                        raise ValueError(
                            "That backup has output that may not be "
                            "restored: %s" % entry["path"])
                elif entry.get("kind") != "database":
                    raise ValueError("That backup has an unknown entry.")
                with archive.open(entry["path"]) as stream:
                    digest, size = _hash_stream(stream)
                if (digest != entry.get("sha256")
                        or size != entry.get("bytes")):
                    raise ValueError(
                        "That backup failed its hash check at %s."
                        % entry["path"])
                if (entry.get("kind") in ("file", "output")
                        and entry["path"].lower().endswith(".zip")
                        and not _zip_is_safe(io.BytesIO(
                            archive.read(entry["path"])))):
                    raise ValueError(
                        "That backup has an unsafe zip inside it: %s"
                        % entry["path"])
            if manifest.get("file_count") != len(entries) - 1:
                raise ValueError("That backup file count does not match.")
            with tempfile.TemporaryDirectory(
                    prefix="agent-farm-check-") as folder:
                database = Path(folder) / "agent-farm.db"
                with archive.open("database/agent-farm.db") as source, \
                        open(database, "wb") as target:
                    shutil.copyfileobj(source, target)
                integrity = _database_integrity(database)
            if not integrity["ok"]:
                raise ValueError(
                    "That backup database failed its integrity check: %s"
                    % "; ".join(integrity["messages"]))
            missing = _CORE_TABLES - set(integrity.get("tables") or [])
            if missing:
                raise ValueError(
                    "That backup database is missing farm tables: %s"
                    % ", ".join(sorted(missing)))
        return {"path": str(path), "manifest": manifest,
                "integrity": integrity, "ok": True}

    def verify_backup(self, path):
        """Check a backup zip without restoring anything."""
        return self._validate_backup(path)

    @staticmethod
    def _extract_backup(path, manifest, destination):
        destination = Path(destination)
        with zipfile.ZipFile(path) as archive:
            for entry in manifest["entries"]:
                target = destination / _safe_archive_path(entry["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry["path"]) as source, \
                        open(target, "wb") as output:
                    shutil.copyfileobj(source, output)

    def _apply_backup(self, extracted, manifest):
        eligible = self._backup_files()
        removed = 0
        with self.lock:
            self.close()
            try:
                for relative in eligible:
                    (self.data_dir / relative).unlink(missing_ok=True)
                database = self.data_dir / "agent-farm.db"
                for suffix in ("", "-wal", "-shm", "-journal"):
                    Path(str(database) + suffix).unlink(missing_ok=True)
                shutil.copy2(extracted / "database" / "agent-farm.db",
                             database)
                db = sqlite3.connect(str(database))
                try:
                    removed = _scrub_secret_settings(db)
                finally:
                    db.close()
                for entry in manifest["entries"]:
                    if entry.get("kind") not in ("file", "output"):
                        continue
                    relative = _safe_archive_path(entry["relative_path"])
                    if entry["kind"] == "output":
                        # Never written back over an old absolute path
                        # from another computer.
                        target = (self.data_dir / "restored-output"
                                  / relative)
                        origin = extracted / "output" / relative
                    else:
                        target = self.data_dir / relative
                        origin = extracted / "data" / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(origin, target)
                for root, _dirs, _files in os.walk(self.data_dir,
                                                   topdown=False):
                    relative = Path(root).relative_to(self.data_dir)
                    if (relative.parts
                            and not _excluded_parts(relative.parts)
                            and relative.parts[0] != "backups"):
                        try:
                            Path(root).rmdir()
                        except OSError:
                            pass
            finally:
                if self.db is None:
                    self._open_database()
        return removed

    def restore_from(self, path, progress=None):
        """Restore a verified backup, after backing up the current farm.

        Hashes, paths, the database integrity and the farm tables
        are checked before anything changes. The current farm is
        saved under ``backups/`` first and put back if applying the
        restore fails. Hidden files, secrets, symlinks, logs and
        older backups already on this computer are left alone. The
        restored farm comes back with Emergency Stop on, so no new
        work starts by surprise; recording switches are preserved
        and Resume puts the old trade gate back.
        """
        source = Path(path).expanduser()
        verified = self._validate_backup(source)
        # The watcher holds its own database connection.  Restoring
        # unlinks and replaces the database file: Linux lets that
        # happen under a running watcher (which then keeps writing
        # the old, unlinked copy) and Windows refuses outright,
        # halfway through, after data files are already removed.
        # Refuse plainly, before anything changes, on both.
        from . import watcher as _watcher
        if _watcher._watcher_pid(self.data_dir):
            raise ValueError(
                "The background watcher is running, so the restore "
                "was not started and nothing was changed. Turn the "
                "background watcher off in Settings, restore, then "
                "turn it back on.")
        self.stop_all("Restore starting. New work is stopped.")
        if progress:
            progress(1, 4, "Backup checked")
        with self._recording_lock():
            return self._restore_locked(source, verified, progress)

    @contextlib.contextmanager
    def _recording_lock(self):
        """The same cross-process lock recording polls use."""
        handle = open(self.data_dir / "recording-poll.lock", "a+", encoding="utf-8")
        try:
            lock_handle(handle)
            try:
                yield
            finally:
                unlock_handle(handle)
        finally:
            handle.close()

    def _restore_locked(self, source, verified, progress=None):
        manifest = verified["manifest"]
        stamp = _local_stamp()
        safety = self.data_dir / "backups" / (
            "pre-restore-%s.zip" % stamp)
        number = 2
        while safety.exists():
            safety = self.data_dir / "backups" / (
                "pre-restore-%s-%d.zip" % (stamp, number))
            number += 1
        self.backup_to(safety)
        if progress:
            progress(2, 4, "Current farm saved first")
        with tempfile.TemporaryDirectory(
                prefix=".agent-farm-restore-",
                dir=str(self.data_dir.parent)) as folder:
            extracted = Path(folder) / "backup"
            self._extract_backup(source, manifest, extracted)
            try:
                removed = self._apply_backup(extracted, manifest)
            except Exception as error:
                try:
                    safety_manifest = self._validate_backup(
                        safety)["manifest"]
                    safety_folder = Path(folder) / "safety"
                    self._extract_backup(safety, safety_manifest,
                                         safety_folder)
                    self._apply_backup(safety_folder, safety_manifest)
                except Exception as rollback_error:
                    raise RuntimeError(
                        "Restore failed (%s) and putting the current "
                        "farm back also failed (%s). The safety backup "
                        "is still here: %s"
                        % (error, rollback_error, safety)) from error
                raise ValueError(
                    "Restore failed, so the current farm was put back. "
                    "Safety backup: %s. Problem: %s"
                    % (safety, error)) from error
        if progress:
            progress(3, 4, "Backup put in place")
        pending = (len(self._safe_q(
            "SELECT id FROM dynamic_picks WHERE state='pending'"))
            + len(self._safe_q(
                "SELECT id FROM kalshi_paper_orders "
                "WHERE state='pending'")))
        state = self.stop_all(
            "Restore finished. Press Resume when new work may start.")
        if progress:
            progress(4, 4, "Done")
        return {
            "path": str(source),
            "safety_backup": str(safety),
            "file_count": manifest["file_count"],
            "manifest": manifest,
            "integrity": verified["integrity"],
            "excluded_secret_settings": removed,
            "stopped": True,
            "stop_state": state,
            "pending_cancelled": pending,
            "restored_output": str(self.data_dir / "restored-output")
            if any(e.get("kind") == "output"
                   for e in manifest["entries"]) else "",
            "text": ("Restored %s plus the database. Emergency Stop "
                     "is on until you press Resume.%s The farm from "
                     "before is saved in the safety backup."
                     % (plural(manifest["file_count"], "file"),
                        " %s that had not bought yet %s cancelled by "
                        "the stop, so nothing buys by surprise."
                        % (plural(pending, "pending entry"),
                           "was" if pending == 1 else "were")
                        if pending else "")),
        }

    # -- hard reset: start completely fresh ------------------------------
    #
    # Joshua's rule (2026-12-24): the program was missing a way to
    # reset everything and start fresh, and every fresh build put
    # on the machine starts with a fresh book. Two doors, one
    # machinery:
    #   * the Hard Reset control in Settings -- his hand, with one
    #     plain-words confirm in the window before it runs;
    #   * a version change -- when the program first runs under a
    #     version different from the one that created the book on
    #     disk, the book starts fresh on its own, no confirm.
    # Either way the current database is archived first, with the
    # SQLite backup API, into the backups folder beside the data
    # folder, and the archive must open and reconcile to the book
    # it was taken from before anything is wiped. The fresh book
    # is the first-install one-click setup itself
    # (money.start_fake_money at the first-install amount), never
    # a parallel invention.
    #
    # The amount itself is Joshua's word: $1,000 from the first
    # install until 2026-12-24, when he ordered "reset it 20 not
    # 1000" -- a fresh book now starts with $20. This constant is
    # the one place the amount lives: the reset paths below, the
    # first-run screen's lead offer and the Settings copy all
    # read it, so the births of a book can never disagree.

    FRESH_START_AMOUNT = 20

    def backups_dir(self):
        """Where reset archives live: beside the data folder (on
        Joshua's PC, ~/.local/share/agent-farm-backups)."""
        return self.data_dir.parent / "agent-farm-backups"

    def book_version(self):
        """The program version that created the book on disk, or
        "" when the book predates version stamps (before 2.4.15)."""
        return self.get_setting("book_version", "")

    def _money_snapshot(self, db=None):
        """The reconciliation tuple of a book: the numbers two
        reads of the same book must agree on, exactly."""
        from .money import unified_money
        money = unified_money(db or self.db)
        if money is None:
            return None
        return {key: money.get(key) for key in (
            "started", "cash", "vault", "worth", "finished_count",
            "finished_result", "open_count",
            "reconciliation_mismatch")}

    def archive_book_before_reset(self, label):
        """Snapshot the live database into the backups folder and
        prove the copy: it must open, pass its integrity check,
        and read back the same money as the live book. Returns
        (path, money). Raises before anything is wiped when the
        archive cannot be proven."""
        pre = self._money_snapshot()
        folder = self.backups_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = _local_stamp()
        dest = folder / ("dubhub-%s-%s-pre.db" % (label, stamp))
        number = 2
        while dest.exists():
            dest = folder / ("dubhub-%s-%s-%d-pre.db"
                             % (label, stamp, number))
            number += 1
        self._snapshot_database(dest, scrub_secrets=False)
        check = sqlite3.connect(
            "file:%s?mode=ro" % dest.as_posix(), uri=True)
        try:
            integrity = [str(r[0]) for r in
                         check.execute("PRAGMA integrity_check")]
            archived = self._money_snapshot(check)
        finally:
            check.close()
        if integrity != ["ok"]:
            raise ValueError(
                "The pre-reset archive failed its integrity check "
                "(%s), so nothing was wiped. The book is unchanged."
                % "; ".join(integrity))
        if archived != pre:
            raise ValueError(
                "The pre-reset archive does not reconcile with the "
                "live book, so nothing was wiped. The book is "
                "unchanged.")
        return dest, pre

    def _wipe_book_tables(self):
        """Every row of every table goes; the schema stays, so
        what remains is the database a first install creates,
        ready for the seed and the one-click setup to refill.
        Tables are enumerated from the database itself, so a
        table added by any module is wiped too -- no hand-kept
        list to drift out of date."""
        with self.lock:
            tables = [r[0] for r in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")]
            for table in tables:
                self.db.execute('DELETE FROM "%s"' % table)
            if self.db.execute(
                    "SELECT name FROM sqlite_master WHERE "
                    "name='sqlite_sequence'").fetchone():
                self.db.execute("DELETE FROM sqlite_sequence")
            self.db.commit()

    def hard_reset(self, reason, old_version=None):
        """Archive the book, wipe it, and start the fresh one.

        ``reason`` is "button" (Joshua pressed Hard Reset) or
        "version-change" (a fresh build's first run). Raises
        before anything is wiped when the archive cannot be
        proven; the book is then exactly as it was. Callers own
        cross-process quiet (the window stops the watcher first;
        the version-change check runs before any cycle starts),
        the way restore_from hands its locked half to
        _restore_locked.
        """
        old_version = self.book_version() if old_version is None \
            else old_version
        if reason == "version-change":
            label = "versionchange-%s-to-%s" % (
                old_version or "unknown", VERSION)
        else:
            label = "hardreset"
        archive, pre = self.archive_book_before_reset(label)
        self._wipe_book_tables()
        # Rebuild the farm on the emptied database: schema, seed
        # rows and lane objects come back the way a first install
        # builds them, on this same Farm object (the restore
        # path's own pattern).
        self.close()
        self._open_database()
        from .money import start_fake_money
        started = start_fake_money(self, self.FRESH_START_AMOUNT,
                                   start_watcher=False)
        if not started.get("ok"):
            raise RuntimeError(
                "The book was archived to %s and wiped, but the "
                "fresh setup did not start: %s"
                % (archive, started.get("reason")))
        record = {
            "ts": time.time(), "when": now(), "reason": reason,
            "from_version": old_version or "",
            "to_version": VERSION, "archive": str(archive),
            "before": pre,
        }
        self.set_setting("last_hard_reset", json.dumps(record))
        try:
            from .architecture import record_process_event
            record_process_event(
                self, "hard_reset", "reset",
                "Book reset to a fresh start (%s). Previous book "
                "archived at %s; before the wipe it read %s."
                % (reason, archive,
                   "no started book" if pre is None else
                   "cash %s, set-aside %s, worth %s, %s finished"
                   % (pre["cash"], pre["vault"], pre["worth"],
                      pre["finished_count"])),
                payload=record)
        except Exception:
            pass
        return {"ok": True, "reason": reason,
                "archive": str(archive), "before": pre,
                "after": self._money_snapshot(),
                "text": "Started fresh with $%s fake money. The "
                        "book from before is archived at %s."
                        % (format(self.FRESH_START_AMOUNT, ","),
                           archive)}

    def ensure_book_matches_version(self):
        """The version-change door, called by the program's entry
        points (the watcher's run and the window's start) before
        any work happens.

        A book stamped with this build's version is left exactly
        as it is -- same-version restarts never wipe. A book with
        no started money is a first install: stamp it, nothing to
        wipe. A started book stamped by any other version (a
        downgrade counts too), or by a build old enough to
        predate stamps, starts fresh, once: hard_reset archives
        it first, and the fresh book it creates carries this
        build's stamp, so the next start matches and does not
        fire again. If the archive cannot be proven, nothing is
        wiped: the farm is stopped instead of trading on the
        wrong book, and the refusal is recorded.
        """
        try:
            with self._recording_lock():
                stamp = self.book_version()
                if stamp == VERSION:
                    return {"reset": False, "reason": "current"}
                if self._money_snapshot() is None:
                    self.set_setting("book_version", VERSION)
                    return {"reset": False, "reason": "stamped"}
                result = self.hard_reset(
                    "version-change", old_version=stamp)
                return {"reset": True, "result": result}
        except Exception as error:
            try:
                self.set_setting("farm_stopped", "1")
                self.cancel_flag.set()
                from .architecture import record_process_event
                record_process_event(
                    self, "hard_reset", "refused",
                    "The fresh start for version %s did not "
                    "happen: %s. The farm is stopped; the book "
                    "on disk is unchanged." % (VERSION, error))
            except Exception:
                pass
            return {"reset": False, "reason": "failed",
                    "error": str(error)}

    def run_in_background(self, fn, on_done=None, *args, **kwargs):
        """Backup, restore and retries never freeze the window."""
        def work():
            try:
                result = fn(*args, **kwargs)
            except Exception as error:
                result = {"ok": False, "error": str(error),
                          "text": str(error)}
            if on_done:
                on_done(result)
            return result
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread

    # -- template products: name, title, price and choices are his ------
    def template_product_row(self, source):
        return self.one("SELECT * FROM template_products WHERE source=?",
                        (str(Path(source).expanduser().resolve()),))

    def set_template_product(self, source, name=None, title=None,
                             price=None, currency=None, version=None,
                             description=None, tags=None, licence=None,
                             include=None, exclude=None):
        """your choices for one folder. Blank stays blank: no
        title, price or licence is ever invented for him."""
        key = str(Path(source).expanduser().resolve())
        row = self.template_product_row(source) or {
            "source": key, "name": "", "title": "", "price": "",
            "currency": "", "version": "", "pending_version": "",
            "content_sha256": "", "output_dir": "", "description": "",
            "tags": "", "licence": "", "include_json": "[]",
            "exclude_json": "[]"}
        for field, value in (("name", name), ("title", title),
                             ("currency", currency),
                             ("description", description),
                             ("licence", licence)):
            if value is not None:
                row[field] = str(value).strip()
        if price is not None:
            text = str(price).strip().lstrip("$")
            if text:
                value = _finite_amount(text)
                if value <= 0:
                    raise ValueError("A price must be more than zero, "
                                     "or blank while it is a draft.")
                text = "%.2f" % value
            row["price"] = text
        if version is not None:
            row["pending_version"] = str(version).strip()
        if tags is not None:
            row["tags"] = json.dumps(list(tags) if not isinstance(
                tags, str) else [t.strip() for t in tags.split(",")
                                 if t.strip()])
        if include is not None:
            row["include_json"] = json.dumps(list(include))
        if exclude is not None:
            row["exclude_json"] = json.dumps(list(exclude))
        if row["licence"] and row["licence"] not in LICENCE_CHOICES \
                and len(row["licence"]) < 20:
            raise ValueError("Pick a licence (%s) or write your own "
                             "in full." % ", ".join(LICENCE_CHOICES))
        self.ex(
            "INSERT INTO template_products(source,name,title,price,"
            "currency,version,pending_version,content_sha256,"
            "output_dir,description,tags,licence,include_json,"
            "exclude_json,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET name=excluded.name,"
            "title=excluded.title,price=excluded.price,"
            "currency=excluded.currency,"
            "pending_version=excluded.pending_version,"
            "description=excluded.description,tags=excluded.tags,"
            "licence=excluded.licence,include_json=excluded.include_json,"
            "exclude_json=excluded.exclude_json,updated=excluded.updated",
            (key, row["name"], row["title"], row["price"], row["currency"],
             row["version"], row["pending_version"],
             row["content_sha256"], row["output_dir"], row["description"],
             row["tags"], row["licence"], row["include_json"],
             row["exclude_json"], now()))
        return self.template_product_row(source)

    def template_checklist(self, source, output_root=None):
        row = self.template_product_row(source) or {}
        def saved(field):
            try:
                return json.loads(row.get(field) or "[]")
            except Exception:
                return []
        data = template_selection(source, output_root,
                                  saved("include_json"),
                                  saved("exclude_json"))
        data["product"] = row
        data["licence_choices"] = LICENCE_CHOICES
        data["needs"] = [name for name, value in
                         (("title", row.get("title")),
                          ("price", row.get("price")),
                          ("licence", row.get("licence"))) if not value]
        return data

    def search(self, text):
        like = "%" + text + "%"
        out = []
        for r in self.q("SELECT c.title,m.speaker,m.text,m.created FROM messages m "
                        "JOIN chats c ON c.id=m.chat_id WHERE m.text LIKE ? "
                        "ORDER BY m.id DESC LIMIT 100", (like,)):
            out.append("[chat] %s - %s: %s" % (r["title"], r["speaker"],
                                                r["text"][:200]))
        for r in self.q("SELECT * FROM tasks WHERE title LIKE ? OR report LIKE ? "
                        "OR instruction LIKE ? ORDER BY id DESC LIMIT 100",
                        (like, like, like)):
            out.append("[task] %s (%s) %s" % (r["title"], r["status"],
                                               r["output_path"]))
        for r in self.q("SELECT * FROM money_items WHERE name LIKE ? OR lane LIKE ?",
                        (like, like)):
            out.append("[money] %s / %s (%s)" % (r["lane"], r["name"], r["status"]))
        return out


# ----------------------------------------------------------------------
# Coordinator planning. Money lanes are deterministic on purpose: they
# must work the same with no model running, a small model, or a model
# that answers nonsense. A model, when you picks one, may plan
# general work; every plan is validated against real tools.
TOOLS = {"inventory", "catalog", "package_templates", "listing_pack",
         "service_sheet", "portfolio_pack", "outreach_drafts",
         "release_pack", "landing_page", "content_pack", "grants_tracker",
         "proofread", "organize", "write_document", "checklist"}

LANE_PLANS = {
    "templates": [
        ("Inventory the template folder", "inventory", "Inventory"),
        ("Pick what is sellable", "catalog", "Inventory"),
        ("Package the product pack and zip", "package_templates", "Packaging"),
        ("Listing text, pricing sheet and upload checklist", "listing_pack", "Listing"),
    ],
    "services": [
        ("Inventory the project folder", "inventory", "Service"),
        ("Service sheet", "service_sheet", "Service"),
        ("Portfolio pack", "portfolio_pack", "Portfolio"),
        ("Leads and outreach drafts for approval", "outreach_drafts", "Outreach"),
    ],
    "products": [
        ("Inventory the project folder", "inventory", "Release"),
        ("Release readiness and release pack", "release_pack", "Release"),
        ("Product and download page", "landing_page", "Page"),
        ("Content pack", "content_pack", "Content"),
    ],
    "funding": [
        ("Grants and funding tracker", "grants_tracker", "Tracker"),
        ("Facts sheet and proofread setup", "proofread", "Proofread"),
    ],
    "games": [
        ("Inventory the game folder", "inventory", "Build"),
        ("Build checklist and pack", "release_pack", "Build"),
        ("Game page", "landing_page", "Build"),
    ],
    "content": [
        ("Catalog the files", "catalog", "Catalog"),
        ("Organize copies by kind", "organize", "Catalog"),
        ("Content pack", "content_pack", "Catalog"),
    ],
}


def detect_lane(request):
    r = request.lower()
    rules = [
        ("templates", ("template", "ableton", "sample pack", "preset",
                       "beats", "loops")),
        ("funding", ("grant", "funding", "emergent", "nlnet", "awesome foundation",
                     "sponsor", "donation")),
        ("services", ("client", "service", "businesses", "outreach", "leads",
                      "portfolio", "freelance", "studio services")),
        ("games", ("meridian", "duel", "apex", "game")),
        ("products", ("release", "code forge", "stella", "skullpt", "reblend",
                      "pixel forge", "mimik", "multitooth", "app", "product",
                      "merch", "download page", "landing")),
        ("content", ("organize", "catalog", "music", "content", "video",
                     "rename", "tag")),
    ]
    for lane, words in rules:
        if any(w in r for w in words):
            return lane
    if any(w in r for w in ("sell", "money", "income", "store", "listing")):
        return "templates"  # his chosen first money lane
    return None


def plan_request(request, client=None, model=""):
    """Returns (lane_or_None, [(title, tool, agent_hint), ...]).

    Questions, status looks, backups, restores and stop/resume get
    no file-work plan at all, even if a caller forgets to sort the
    request first.
    """
    if classify_request(request) != "action":
        return None, []
    lane = detect_lane(request)
    if lane:
        return lane, list(LANE_PLANS[lane])
    if client is not None and model:
        try:
            raw = client.chat(
                model,
                "You break one request into at most 5 concrete file-work "
                "subtasks. Reply with JSON only: a list of objects with "
                "title and tool. Tool must be one of: "
                + ", ".join(sorted(TOOLS)) + ". " + GUARD,
                request)
            m = re.search(r"\[.*\]", raw, re.S)
            items = json.loads(m.group(0)) if m else []
            plan = [(str(i["title"])[:90], i["tool"], "")
                    for i in items if isinstance(i, dict)
                    and i.get("tool") in TOOLS and i.get("title")][:5]
            if plan:
                return None, plan
        except Exception:
            pass  # deterministic fallback below, always
    return None, [
        ("Look at the folder and list what is there", "inventory", ""),
        ("Do the work and write the result", "write_document", ""),
        ("Checklist of what is done and what is next", "checklist", ""),
    ]


# ----------------------------------------------------------------------
# Real file tools. Every tool writes checked files on disk and returns
# (main_output_path, plain_report). Sources are never moved or deleted;
# packs are copies.
def scan_files(source, output_root=None):
    """Real files under one picked folder, with no surprises.

    Hidden files and folders, symlinks (never followed), caches,
    .env files, keys, tokens, credentials and other secret names
    are left out before anything is inventoried or copied.
    """
    source = Path(source)
    rows = []
    if not source.is_dir():
        return rows
    skip = Path(output_root).resolve() if output_root else None
    if skip and skip == source.resolve():
        return rows
    for root, dirs, names in os.walk(source, followlinks=False):
        root = Path(root)
        relative_root = root.relative_to(source)
        dirs[:] = sorted(
            name for name in dirs
            if not _excluded_parts((relative_root / name).parts)
            and not is_link(root / name)
            and not (skip and _is_within(root / name, skip)))
        for name in sorted(names):
            path = root / name
            relative = relative_root / name
            if (_excluded_parts(relative.parts) or is_link(path)
                    or not path.is_file() or not _file_is_safe(path)
                    or (skip and _is_within(path, skip))):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            rows.append({
                "path": path, "rel": relative.as_posix(),
                "name": name, "ext": path.suffix.lower(),
                "size": stat.st_size,
                "modified": local_datetime(stat.st_mtime).strftime("%Y-%m-%d")})
    return sorted(rows, key=lambda row: row["rel"])


def write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_csv(path, header, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sellable(rows):
    """Verified by contents, not extension. Ordinary real files count
    as sellable here; the template checklist decides what buyers get."""
    seen, out, dupes = {}, [], []
    for r in sorted(rows, key=lambda r: (len(r["rel"]), r["rel"])):
        if (r["size"] == 0 or r["ext"] not in KNOWN_EXTS
                or _excluded_parts(Path(r["rel"]).parts)
                or is_link(Path(r["path"]))
                or not Path(r["path"]).is_file()
                or not _file_is_safe(r["path"])
                or content_secret_hit(r["path"])):
            continue
        if r["ext"] in TEMPLATE_EXTS or r["ext"] in (
                ".png", ".jpg", ".jpeg", ".gif"):
            if not check_music_file(r["path"])["ok"]:
                continue
        digest = sha256(r["path"])
        if digest in seen:
            dupes.append(dict(r, duplicate_of=seen[digest]))
            continue
        seen[digest] = r["rel"]
        out.append(r)
    return out, dupes

def make_zip(folder, zip_path):
    """Zip with real file-type bits, so GUI extractors keep permissions."""
    folder, zip_path = Path(folder), Path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(folder, followlinks=False):
            root = Path(root)
            relative_root = root.relative_to(folder)
            dirs[:] = sorted(
                name for name in dirs
                if not _excluded_parts((relative_root / name).parts)
                and not is_link(root / name))
            for name in sorted(names):
                p = root / name
                relative = relative_root / name
                if (_excluded_parts(relative.parts) or is_link(p)
                        or not p.is_file()
                        or p.resolve() == zip_path.resolve()):
                    continue
                info = zipfile.ZipInfo(relative.as_posix())
                # X_OK degrades to "exists" on Windows, which
                # would mark every file executable; the suffix
                # check is case-insensitive like every other.
                mode = 0o100755 if (
                    p.suffix.lower() in (".sh", ".desktop")
                    or (os.name != "nt"
                        and os.access(p, os.X_OK))) else 0o100644
                info.external_attr = mode << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(p, "rb") as source, z.open(info, "w") as target:
                    shutil.copyfileobj(source, target)
    with zipfile.ZipFile(zip_path) as z:  # checked, not assumed
        bad = z.testzip()
        names = z.namelist()
    if bad:
        raise IOError("The zip failed its own check at %s" % bad)
    return names


def _content_sha256(files):
    body = json.dumps(files, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _template_cover_svg(product):
    title = html.escape(str(product.get("title") or product.get("name") or "Template Pack"))
    return """<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="1200" viewBox="0 0 1200 1200" role="img" aria-label="%s">
  <rect width="1200" height="1200" fill="#14161a"/>
  <rect x="72" y="72" width="1056" height="1056" rx="36" fill="none" stroke="#8fd14f" stroke-width="6"/>
  <text x="120" y="230" fill="#8fd14f" font-family="sans-serif" font-size="42" font-weight="700">BROKE N' BORED STUDIO</text>
  <text x="120" y="540" fill="#f4f4f0" font-family="sans-serif" font-size="84" font-weight="800">%s</text>
  <text x="120" y="790" fill="#d8d8d0" font-family="sans-serif" font-size="48">%d files</text>
  <text x="120" y="880" fill="#a9aaa2" font-family="sans-serif" font-size="38">Version %s</text>
</svg>
""" % (title, html.escape(str(product.get("title")
             or product.get("name") or "Template Pack")[:40]),
       product["file_count"], html.escape(product["version"]))


def _template_kinds(product):
    kinds = {}
    for item in product["files"]:
        kind = item["kind"] or "(none)"
        kinds[kind] = kinds.get(kind, 0) + 1
    return sorted(kinds.items())


def _template_preview_svg(product):
    kinds = _template_kinds(product)
    height = max(800, 420 + len(kinds) * 56)
    lines = []
    for number, (kind, count) in enumerate(kinds):
        lines.append(
            '  <text x="100" y="%d" fill="#f4f4f0" '
            'font-family="sans-serif" font-size="38">%s — %d</text>'
            % (320 + number * 56, html.escape(kind), count))
    return """<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="%d" viewBox="0 0 1200 %d" role="img" aria-label="Template Pack contents preview">
  <rect width="1200" height="%d" fill="#1b1e24"/>
  <text x="100" y="130" fill="#8fd14f" font-family="sans-serif" font-size="38" font-weight="700">WHAT IS INSIDE</text>
  <text x="100" y="225" fill="#f4f4f0" font-family="sans-serif" font-size="64" font-weight="800">%d files · %.1f MB</text>
%s
  <text x="100" y="%d" fill="#a9aaa2" font-family="sans-serif" font-size="30">Version %s · Full file list in preview.txt</text>
</svg>
""" % (height, height, height, product["file_count"],
       product["total_bytes"] / 1e6, "\n".join(lines), height - 55,
       html.escape(product["version"]))


def _template_preview_text(product):
    return ("Template Pack preview\nVersion: %s\nFiles: %d\n"
            "Total: %d bytes\n\n%s\n\nThis is a contents preview, "
            "not an audio excerpt. Add your own audio preview before "
            "listing if you want one.\n"
            % (product["version"], product["file_count"],
               product["total_bytes"],
               "\n".join("- " + item["path"]
                         for item in product["files"])))


LICENCE_CHOICES = {
    "use-in-your-music": (
        "You may use these templates and sounds in your own music, "
        "including music you release and sell.\nYou may not resell, "
        "share or redistribute the pack itself, or the files in it, "
        "as templates or sounds.\n"),
    "all-rights-reserved": (
        "All rights reserved. No use, copying or redistribution "
        "except as the seller agrees in writing.\n"),
}


def scan_exclusions(source):
    """What was left out before anyone picked anything, and why."""
    source, out = Path(source), []
    if not source.is_dir():
        return out
    for root, dirs, names in os.walk(source, followlinks=False):
        root = Path(root)
        relative_root = root.relative_to(source)
        kept = []
        for name in sorted(dirs):
            relative = relative_root / name
            if is_link(root / name):
                out.append({"file": relative.as_posix(),
                            "reason": "linked folder, never followed"})
            elif _excluded_parts(relative.parts):
                out.append({"file": relative.as_posix(),
                            "reason": "hidden, cache or secret name"})
            else:
                kept.append(name)
        dirs[:] = kept
        for name in sorted(names):
            relative = relative_root / name
            path = root / name
            if is_link(path):
                reason = "linked file, never followed"
            elif _excluded_parts(relative.parts):
                reason = "hidden or secret name"
            elif not _file_is_safe(path):
                reason = "zip with hidden, secret or unsafe entries"
            else:
                continue
            out.append({"file": relative.as_posix(), "reason": reason})
    return out


def template_selection(source, output_root=None, include=(), exclude=()):
    """The include/exclude checklist, checked by contents.

    Every file gets a row and a plain reason. Music that really opens
    is in by default; notes and cover art are shown but not silently
    dropped or silently sold; a fake or silent file is never in; a
    format this computer cannot open is out unless you ticks it
    in by hand. Duplicates are exact copies only, and said so.
    """
    include, exclude = set(include or ()), set(exclude or ())
    rows = scan_files(source, output_root)
    entries = []
    for row in rows:
        entry = dict(row, included=False, reason="", check=None,
                     duplicate_of="")
        entries.append(entry)
        if row["size"] == 0:
            entry["reason"] = "empty file"
            continue
        if content_secret_hit(row["path"]):
            entry["reason"] = ("ordinary name, but key-shaped text "
                               "inside -- left out, text not shown")
            continue
        if row["ext"] in TEMPLATE_EXTS:
            check = check_music_file(row["path"], base=Path(source))
            entry["check"] = check
            if check["ok"]:
                entry.update(included=True, reason=check["detail"])
            elif check.get("unverifiable") and row["rel"] in include:
                entry.update(included=True,
                             reason="ticked in by you; " + check["detail"])
            else:
                entry["reason"] = check["detail"]
        elif row["ext"] in KNOWN_EXTS:
            check = check_music_file(row["path"]) \
                if row["ext"] in (".png", ".jpg", ".jpeg", ".gif") else None
            entry["check"] = check
            if check and not check["ok"]:
                entry["reason"] = check["detail"]
            elif row["rel"] in include:
                entry.update(included=True, reason="ticked in by you")
            else:
                entry["reason"] = ("real file, not a template or sound; "
                                   "tick it in if buyers should get it")
        else:
            entry["reason"] = "kind this farm does not know (%s)" % (
                row["ext"] or "no extension")
        if row["rel"] in exclude and entry["included"]:
            entry.update(included=False, reason="ticked out by you")
    by_hash = {}
    for entry in sorted((e for e in entries if e["included"]),
                        key=lambda e: (len(e["rel"]), e["rel"])):
        digest = sha256(entry["path"])
        entry["sha256"] = digest
        if digest in by_hash:
            entry.update(
                included=False, duplicate_of=by_hash[digest],
                reason="exact copy, byte for byte, of %s. The shorter "
                       "path was kept. A re-rendered or renamed "
                       "version is not an exact copy and is not "
                       "caught here." % by_hash[digest])
        else:
            by_hash[digest] = entry["rel"]
    chosen = [e for e in entries if e["included"]]
    left = [e for e in entries if not e["included"]]
    excluded = scan_exclusions(source)
    return {
        "files": entries, "included": chosen, "left_out": left,
        "excluded_before_picking": excluded,
        "duplicates": [e for e in left if e["duplicate_of"]],
        "text": ("%s in, %s left out (%s), %s never scanned "
                 "(hidden, secret or linked). Nothing is called "
                 "ready by extension alone."
                 % (plural(len(chosen), "file"),
                    plural(len(left), "file"),
                    "; ".join("%s: %s" % (e["rel"], e["reason"])
                              for e in left[:8]) or "none",
                    plural(len(excluded), "file"))),
    }


# A tiny 3x5 font, so the PNG cover carries the real title with no
# toolkit, no download and no system font to depend on.
_FONT = {
    "A": "010 101 111 101 101", "B": "110 101 110 101 110",
    "C": "011 100 100 100 011", "D": "110 101 101 101 110",
    "E": "111 100 110 100 111", "F": "111 100 110 100 100",
    "G": "011 100 101 101 011", "H": "101 101 111 101 101",
    "I": "111 010 010 010 111", "J": "001 001 001 101 010",
    "K": "101 110 100 110 101", "L": "100 100 100 100 111",
    "M": "101 111 111 101 101", "N": "101 111 111 111 101",
    "O": "010 101 101 101 010", "P": "110 101 110 100 100",
    "Q": "010 101 101 110 011", "R": "110 101 110 101 101",
    "S": "011 100 010 001 110", "T": "111 010 010 010 010",
    "U": "101 101 101 101 111", "V": "101 101 101 101 010",
    "W": "101 101 111 111 101", "X": "101 101 010 101 101",
    "Y": "101 101 010 010 010", "Z": "111 001 010 100 111",
    "0": "111 101 101 101 111", "1": "010 110 010 010 111",
    "2": "110 001 010 100 111", "3": "110 001 010 001 110",
    "4": "101 101 111 001 001", "5": "111 100 110 001 110",
    "6": "011 100 110 101 010", "7": "111 001 010 010 010",
    "8": "010 101 010 101 010", "9": "010 101 011 001 110",
    " ": "000 000 000 000 000", ".": "000 000 000 000 010",
    "'": "010 010 000 000 000", "-": "000 000 111 000 000",
    "&": "010 101 010 101 011", "!": "010 010 010 000 010",
    "/": "001 001 010 100 100", ":": "000 010 000 010 000",
    "$": "011 110 010 011 110", "+": "000 010 111 010 000",
}


def _cover_png(product, size=800):
    background, green, pale = (20, 22, 26), (143, 209, 79), (244, 244, 240)
    pixels = [[background] * size for _ in range(size)]

    def rect(x, y, w, h, colour):
        for yy in range(max(0, y), min(size, y + h)):
            pixels[yy][max(0, x):min(size, x + w)] = \
                [colour] * (min(size, x + w) - max(0, x))

    rect(40, 40, size - 80, 6, green); rect(40, size - 46, size - 80, 6, green)
    rect(40, 40, 6, size - 80, green); rect(size - 46, 40, 6, size - 80, green)

    def text(value, x, y, scale, colour):
        for char in str(value).upper():
            glyph = _FONT.get(char, _FONT[" "]).split()
            for r, line in enumerate(glyph):
                for c, bit in enumerate(line):
                    if bit == "1":
                        rect(x + c * scale, y + r * scale, scale, scale,
                             colour)
            x += 4 * scale
        return x

    text("BROKE N' BORED", 80, 90, 7, green)
    title = str(product.get("title") or product.get("name")
                or "Template Pack")
    words, lines, line = title.split(), [], ""
    for word in words:
        if len(line + " " + word) > 14 and line:
            lines.append(line); line = word
        else:
            line = (line + " " + word).strip()
    if line:
        lines.append(line)
    y = 240
    for line in lines[:4]:
        text(line[:16], 80, y, 11, pale); y += 85
    text("%d FILES" % product["file_count"], 80, size - 190, 7, pale)
    text("VERSION %s" % product["version"], 80, size - 125, 7, green)
    raw = b"".join(b"\x00" + b"".join(bytes(px) for px in row)
                   for row in pixels)

    def chunk(kind, body):
        return (len(body).to_bytes(4, "big") + kind + body
                + zlib.crc32(kind + body).to_bytes(4, "big"))

    header = (size.to_bytes(4, "big") + size.to_bytes(4, "big")
              + bytes((8, 2, 0, 0, 0)))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"tEXt", b"Title\x00" + title.encode("utf-8", "ignore"))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def _bump_version(version):
    parts = str(version or "1.0.0").split(".")
    try:
        numbers = [int(p) for p in parts[:3]]
    except ValueError:
        return "1.0.1"
    while len(numbers) < 3:
        numbers.append(0)
    numbers[2] += 1
    return ".".join(str(n) for n in numbers)


def verify_template_listing(listing_dir):
    """Prove the listing, approval record and zip are the same product."""
    listing = Path(listing_dir)
    errors = []
    try:
        approval = json.loads((listing / "approval.json").read_text(
            encoding="utf-8"))
        storefront = json.loads((listing / "storefront.json").read_text(
            encoding="utf-8"))
    except Exception as error:
        return {"ok": False,
                "errors": ["approval or storefront record cannot be "
                           "read: %s" % error]}
    download = Path(approval.get("download") or
                    listing.parent / "template-pack.zip")
    if not download.is_absolute():
        download = (listing / download).resolve()
    if not download.is_file():
        download = listing.parent / "template-pack.zip"
    for name in ("cover.svg", "cover.png", "preview.svg", "preview.txt",
                 "listing.txt", "pricing.csv"):
        if not (listing / name).is_file():
            errors.append("%s is missing" % name)
    manifest = None
    if not download.is_file():
        errors.append("template-pack.zip is missing")
    else:
        try:
            with zipfile.ZipFile(download) as archive:
                if archive.testzip():
                    errors.append("template-pack.zip is damaged")
                manifest = json.loads(archive.read("manifest.json"))
                files = manifest.get("files") or []
                expected = ({item["path"] for item in files}
                            | {"README.md", "LICENSE.txt", "contents.csv",
                               "manifest.json", "cover.svg", "cover.png",
                               "preview.txt"})
                if set(archive.namelist()) != expected:
                    errors.append("zip entries do not match the manifest")
                for item in files:
                    if item["path"] not in archive.namelist():
                        continue
                    with archive.open(item["path"]) as stream:
                        digest, size = _hash_stream(stream)
                    if digest != item.get("sha256") or size != item.get("bytes"):
                        errors.append("hash mismatch: %s" % item["path"])
                licence = archive.read("LICENSE.txt").decode(
                    "utf-8", errors="ignore")
                if "TODO:" in licence or "read this before" in licence:
                    errors.append("LICENSE.txt still holds an internal "
                                  "note buyers would receive")
                if licence.strip().upper().startswith("DRAFT"):
                    errors.append("no licence chosen yet")
                if not archive.read("cover.png").startswith(
                        b"\x89PNG"):
                    errors.append("cover.png is not a real PNG")
                for item in files:
                    ext = Path(item["path"]).suffix.lower()
                    if ext in TEMPLATE_EXTS and item["path"] in \
                            archive.namelist():
                        result = check_music_bytes(
                            archive.read(item["path"]), ext)
                        if not result["ok"] and not item.get(
                                "ticked_in_unverified"):
                            errors.append("not a real file: %s (%s)"
                                          % (item["path"],
                                             result["detail"]))
                rows = list(csv.DictReader(
                    archive.read("contents.csv").decode("utf-8").splitlines()))
                if [(r["file"], int(r["bytes"]), r["sha256"]) for r in rows] != [
                        (f["path"], f["bytes"], f["sha256"]) for f in files]:
                    errors.append("contents.csv does not match the manifest")
        except Exception as error:
            errors.append("template-pack.zip cannot be verified: %s" % error)
    # A draft is a draft: blank title, price or licence can never
    # verify as ready, however good the hashes are.
    if not str(storefront.get("title") or "").strip():
        errors.append("no title set yet")
    try:
        if float(str(storefront.get("price") or "").lstrip("$")) <= 0:
            errors.append("no price set yet")
    except ValueError:
        errors.append("no price set yet")
    if not str(storefront.get("licence") or "").strip():
        errors.append("no licence chosen yet")
    if manifest:
        files = manifest.get("files") or []
        if manifest.get("content_sha256") not in (
                _content_sha256(files),
                _content_sha256([{k: f[k] for k in
                                  ("path", "bytes", "sha256")}
                                 for f in files])):
            errors.append("manifest content hash does not match its files")
        for label, record in (("storefront", storefront),
                              ("approval", approval)):
            for key in ("version", "content_sha256", "file_count",
                        "total_bytes"):
                if record.get(key) != manifest.get(key):
                    errors.append("%s %s does not match the manifest"
                                  % (label, key))
        if storefront.get("files") != files:
            errors.append("storefront files do not match the manifest")
        try:
            listing_text = (listing / "listing.txt").read_text(
                encoding="utf-8")
            preview_text = (listing / "preview.txt").read_text(
                encoding="utf-8")
            for item in files:
                if item["path"] not in listing_text:
                    errors.append("listing.txt is missing %s" % item["path"])
                if item["path"] not in preview_text:
                    errors.append("preview.txt is missing %s" % item["path"])
        except Exception as error:
            errors.append("listing text cannot be checked: %s" % error)
    return {"ok": not errors, "errors": errors, "manifest": manifest,
            "storefront": storefront, "approval": approval,
            "download": str(download)}


class Tools:
    def __init__(self, farm, request, source, out_dir, lane,
                 output_root=None):
        self.farm, self.request = farm, request
        self.source, self.out, self.lane = Path(source), Path(out_dir), lane or "general"
        self.output_root = Path(output_root) if output_root else self.out
        self.out.mkdir(parents=True, exist_ok=True)

    def rows(self):
        return scan_files(self.source, self.output_root)

    def _check_cancel(self):
        if self.farm.cancel_flag.is_set():
            raise _Cancelled("Stopped by you at a safe point; no "
                             "half-written pack was claimed.")

    def _template_product(self):
        """The one checked selection package and listing both build
        from, with the product's own name, version and choices."""
        self.need_source()
        data = self.farm.template_checklist(self.source, self.output_root)
        selected = sorted(data["included"], key=lambda row: row["rel"])
        if not selected:
            raise ValueError(
                "No real template or sound file passed its contents "
                "check in %s, so no pack was faked. %s"
                % (self.source, data["text"]))
        files = []
        for row in selected:
            check = row.get("check") or {}
            files.append({
                "path": "files/" + row["rel"], "name": row["name"],
                "kind": row["ext"], "bytes": row["size"],
                "sha256": row.get("sha256") or sha256(row["path"]),
                "check": check.get("detail") or row["reason"],
                "bpm": check.get("bpm"), "key": check.get("key") or "",
                "daw": check.get("daw") or "",
                "dependencies": check.get("dependencies") or [],
                "missing_dependencies":
                    check.get("missing_dependencies") or [],
                "ticked_in_unverified": bool(
                    check.get("unverifiable"))})
        content = _content_sha256(
            [{k: f[k] for k in ("path", "bytes", "sha256")} for f in files])
        saved = data["product"] or {}
        name = (saved.get("name")
                or self.source.name.replace("-", " ").replace("_", " ")
                .strip().title() or "Template Pack")
        clash = self.farm.one(
            "SELECT source FROM template_products WHERE name=? "
            "AND source<>?",
            (name, str(self.source.resolve())))
        if clash and not saved.get("name"):
            name = "%s (%s)" % (name, self.source.parent.name
                                or content[:6])
        unchanged = bool(saved.get("content_sha256") == content
                         and saved.get("version"))
        if unchanged:
            version = saved["version"]
        elif saved.get("content_sha256"):
            version = saved.get("pending_version") or _bump_version(
                saved.get("version"))
        else:
            version = (saved.get("pending_version")
                       or saved.get("version")
                       or self.farm.get_setting("template_pack_version")
                       or "1.0.0").strip() or "1.0.0"
        try:
            tags = json.loads(saved.get("tags") or "[]")
        except Exception:
            tags = []
        product = {
            "format": "agent-farm-template-pack", "format_version": 2,
            "name": name, "title": saved.get("title") or "",
            "price": saved.get("price") or "",
            "currency": saved.get("currency") or "",
            "description": saved.get("description") or "",
            "tags": tags, "licence": saved.get("licence") or "",
            "version": version, "content_sha256": content,
            "file_count": len(files),
            "total_bytes": sum(f["bytes"] for f in files),
            "files": files, "readme": "README.md",
            "license": "LICENSE.txt", "cover": "cover.png",
            "previews": ["preview.txt"],
            "source": str(self.source.resolve()),
            "unchanged": unchanged,
            "existing_output": saved.get("output_dir") or "",
            "selection_text": data["text"],
            "left_out": [{"file": e["rel"], "reason": e["reason"]}
                         for e in data["left_out"]],
            "needs": data["needs"],
            "ready": not data["needs"],
            "checked_note": ("Checked means each file opened as its "
                             "real format here. It does not prove "
                             "sample licences or that a project sounds "
                             "right in its program."),
        }
        return product, selected, data["duplicates"]

    def _save_template_registry(self, product, output):
        self.farm.set_template_product(self.source, name=product["name"])
        self.farm.ex(
            "UPDATE template_products SET version=?,pending_version='',"
            "content_sha256=?,output_dir=?,updated=? WHERE source=?",
            (product["version"], product["content_sha256"], str(output),
             now(), str(self.source.resolve())))

    def _licence_text(self, product):
        choice = product.get("licence") or ""
        if choice in LICENCE_CHOICES:
            return "%s\n\n%s" % (product["title"] or product["name"],
                                 LICENCE_CHOICES[choice])
        if choice:
            return choice.rstrip() + "\n"
        return ("DRAFT LICENCE -- NOT CHOSEN YET. This pack is not "
                "ready to sell until a licence is picked in the farm. "
                "The plain draft on offer is:\n\n"
                + LICENCE_CHOICES["use-in-your-music"])

    def need_source(self):
        if not self.source.is_dir():
            raise ValueError(
                "No work folder is picked, or it is not there anymore: "
                "%s. Pick the folder in the main chat, then retry."
                % self.source)

    def inventory(self):
        self.need_source()
        rows = self.rows()
        csvp = write_csv(self.out / "inventory.csv",
                         ["file", "kind", "bytes", "modified"],
                         [[r["rel"], r["ext"], r["size"], r["modified"]]
                          for r in rows])
        kinds = {}
        for r in rows:
            kinds[r["ext"] or "(none)"] = kinds.get(r["ext"] or "(none)", 0) + 1
        md = write(self.out / "inventory.md",
                   "# Inventory\n\nFolder: %s\nFiles: %d\nTotal: %.1f MB\n\n"
                   "## By kind\n%s\n\n## Files\n%s\n" % (
                       self.source, len(rows),
                       sum(r["size"] for r in rows) / 1e6,
                       "\n".join("- %s: %d" % kv for kv in sorted(kinds.items())),
                       "\n".join("- %s (%d bytes)" % (r["rel"], r["size"])
                                 for r in rows) or "- nothing found"))
        return md, "Inventoried %d real files. %s and %s" % (len(rows), md, csvp)

    def catalog(self):
        self.need_source()
        rows = self.rows()
        good, dupes = sellable(rows)
        p = write_csv(self.out / "catalog.csv",
                      ["file", "kind", "bytes", "sellable", "note"],
                      [[r["rel"], r["ext"], r["size"], "yes", ""] for r in good]
                      + [[r["rel"], r["ext"], r["size"], "no", "exact duplicate"]
                         for r in dupes]
                      + [[r["rel"], r["ext"], r["size"], "no",
                          "empty, unknown kind, not a real file of "
                          "its kind, or key-shaped text inside"]
                         for r in rows
                         if r not in good and r not in dupes])
        md = write(self.out / "sellable.md",
                   "# Sellable\n\n%d of %d files are real, non-empty and not "
                   "exact duplicates.\n\n%s\n" % (
                       len(good), len(rows),
                       "\n".join("- %s" % r["rel"] for r in good)
                       or "- none yet. Point the farm at the real folder."))
        return md, "%d sellable files, %d duplicates set aside. %s" % (
            len(good), len(dupes), p)

    def package_templates(self):
        product, templates, _duplicates = self._template_product()
        if product["unchanged"] and product["existing_output"]:
            existing = Path(product["existing_output"]) / "template-pack.zip"
            if existing.is_file() and Path(
                    product["existing_output"]).resolve() != self.out.resolve():
                return existing, (
                    "Nothing changed, so no new pack was piled up: "
                    "%s version %s is still the pack. %s"
                    % (product["name"], product["version"],
                       product["selection_text"]))
        pack = self.out / "template-pack"
        if pack.exists():
            shutil.rmtree(pack)
        for row, item in zip(templates, product["files"]):
            self._check_cancel()
            dest = pack / item["path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(row["path"], dest)
            if (dest.stat().st_size != item["bytes"]
                    or sha256(dest) != item["sha256"]):
                raise ValueError(
                    "%s changed while it was being packaged, so the "
                    "pack was not claimed. Run it again." % row["rel"])
        manifest = {k: v for k, v in product.items()
                    if k not in ("unchanged", "existing_output", "source")}
        write(pack / "README.md",
              "# %s\n\nBy your studio.\n\nVersion: %s\n"
              "What is inside: %s.\n\n%s\n\n%s\n"
              "How to use: unzip, then open the template files in your "
              "music program. Samples and MIDI can be dragged into a "
              "project.\n" % (
                  product["title"] or product["name"], product["version"],
                  plural(product["file_count"], "file"),
                  "\n".join("- %s (%s%s%s)" % (
                      i["path"], i["check"],
                      ", %g BPM" % i["bpm"] if i["bpm"] else "",
                      ", " + i["key"] if i["key"] else "")
                      for i in product["files"]),
                  ("Referenced files not found next to the project: "
                   + ", ".join(sorted({d for i in product["files"]
                                       for d in
                                       i["missing_dependencies"]}))
                   + "\n") if any(i["missing_dependencies"]
                                  for i in product["files"]) else ""))
        write(pack / "LICENSE.txt", self._licence_text(product))
        write_csv(pack / "contents.csv", ["file", "bytes", "sha256"],
                  [[i["path"], i["bytes"], i["sha256"]]
                   for i in product["files"]])
        write(pack / "manifest.json",
              json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        write(pack / "cover.svg", _template_cover_svg(product))
        (pack / "cover.png").write_bytes(_cover_png(product))
        write(pack / "preview.txt", _template_preview_text(product))
        z = self.out / "template-pack.zip"
        names = make_zip(pack, z)
        self._save_template_registry(product, self.out)
        self.farm.upsert_money(
            "templates", product["name"],
            "ready to sell" if product["ready"] else "draft",
            blocked_on=("" if product["ready"] else
                        "Your %s, then your approval and your own "
                        "upload." % ", ".join(product["needs"])),
            path=str(z), price=product["price"])
        if product["price"]:
            self.farm.ex("UPDATE money_items SET price=? WHERE lane="
                         "'templates' AND name=?",
                         (product["price"], product["name"]))
        return z, ("Pack %s version %s built from %s checked by "
                   "contents, copied not moved, zip checked (%d "
                   "entries). %s %s: %s"
                   % (product["name"], product["version"],
                      plural(product["file_count"], "file"), len(names),
                      product["selection_text"],
                      "Ready" if product["ready"] else
                      "Draft, not ready -- needs your "
                      + ", ".join(product["needs"]), z))

    def listing_pack(self):
        product, templates, _duplicates = self._template_product()
        base = self.out.parent if self.out.name == "listing" else self.out
        if product["unchanged"] and product["existing_output"]:
            existing = Path(product["existing_output"])
            store = existing / "listing" / "storefront.json"
            if store.is_file() and existing.resolve() != base.resolve():
                try:
                    old = json.loads(store.read_text(encoding="utf-8"))
                except Exception:
                    old = {}
                if all(old.get(k) == product[k] for k in
                       ("title", "price", "licence", "version")):
                    return existing / "listing" / "NEXT-STEP.txt", (
                        "Nothing changed, so no new listing or approval "
                        "was piled up: %s version %s."
                        % (product["name"], product["version"]))
                base = existing  # choices changed: update in place
                # The zip carries the licence and cover, so rebuild it
                # in the same folder rather than listing a stale pack.
                keeper = self.out
                self.out = existing
                try:
                    saved = self.farm.template_product_row(self.source)
                    self.farm.ex("UPDATE template_products SET "
                                 "content_sha256='' WHERE source=?",
                                 (str(self.source.resolve()),))
                    self.package_templates()
                    product, templates, _d = self._template_product()
                finally:
                    self.out = keeper
        d = base / "listing"
        description = product["description"] or (
            "%s by your studio. You get a zip. Unzip it and "
            "open the templates in your music program. (Plain draft: "
            "replace with your own words.)"
            % plural(product["file_count"], "template and sound file"))
        facts = []
        for i in product["files"]:
            if i["bpm"] or i["key"] or i["daw"]:
                facts.append("- %s: %s" % (i["path"], ", ".join(
                    x for x in (i["daw"],
                                "%g BPM" % i["bpm"] if i["bpm"] else "",
                                i["key"]) if x)))
        write(d / "listing.txt",
              "TITLE: %s\n\nVersion: %s\nPrice: %s\n\nWhat it is: %s\n\n"
              "What is inside:\n%s\n\nRead from the files:\n%s\n\n"
              "Licence: %s\n\n%s Nothing has been listed.\n" % (
                  product["title"] or "(blank -- yours to set)",
                  product["version"],
                  product["price"] or "(blank -- yours to set)",
                  description,
                  "\n".join("- " + i["path"] for i in product["files"]),
                  "\n".join(facts) or "- no BPM, key or program read",
                  product["licence"] or "(not chosen yet)",
                  "DRAFT." if not product["ready"] else "Ready to check."))
        write_csv(d / "pricing.csv", ["item", "your price", "notes"],
                  [[product["name"], product["price"],
                    "You set the price. The farm does not invent "
                    "numbers."]])
        write(d / "checklist.md",
              "# Before it goes up\n\n- [ ] Open the zip and the projects "
              "in their own programs\n- [ ] Licence chosen\n"
              "- [ ] Title set\n- [ ] Price set\n"
              "- [ ] Check cover.png, cover.svg and the previews\n"
              "- [ ] Approve the exact pack in Approvals\n"
              "- [ ] Upload it yourself\n\n## Left out, and why\n%s\n"
              % ("\n".join("- %s: %s" % (e["file"], e["reason"])
                           for e in product["left_out"]) or "- nothing"))
        write(d / "cover.svg", _template_cover_svg(product))
        (d / "cover.png").parent.mkdir(parents=True, exist_ok=True)
        (d / "cover.png").write_bytes(_cover_png(product))
        write(d / "preview.svg", _template_preview_svg(product))
        write(d / "preview.txt", _template_preview_text(product))
        previews = ["preview.svg", "preview.txt"]
        for row in templates:  # a real audio excerpt where one exists
            if row["ext"] == ".wav":
                try:
                    with wave.open(str(row["path"])) as src, wave.open(
                            str(d / "preview.wav"), "wb") as dst:
                        dst.setparams(src.getparams())
                        dst.writeframes(src.readframes(
                            min(src.getnframes(),
                                src.getframerate() * 10)))
                    previews.append("preview.wav")
                except Exception:
                    pass
                break
        storefront = {
            "status": "ready" if product["ready"] else "draft",
            "name": product["name"], "title": product["title"],
            "version": product["version"], "description": description,
            "category": "Music templates", "tags": product["tags"],
            "price": product["price"], "currency": product["currency"],
            "cover": "cover.png", "covers": ["cover.png", "cover.svg"],
            "previews": previews, "download": "../template-pack.zip",
            "licence": product["licence"],
            "license": product["licence"],
            "content_sha256": product["content_sha256"],
            "file_count": product["file_count"],
            "total_bytes": product["total_bytes"],
            "files": product["files"], "approval_required": True,
            "needs": product["needs"],
        }
        write(d / "storefront.json",
              json.dumps(storefront, indent=2, sort_keys=True) + "\n")
        nxt = write(d / "NEXT-STEP.txt",
                    "No storefront is picked in the farm yet, so no "
                    "click-by-click for a named shop is invented. Pick "
                    "the shop and this can be written exactly.\n\n"
                    "1. Set title, price and licence in the farm if any "
                    "is blank (%s).\n2. Check cover.png and listing.txt.\n"
                    "3. Approve this exact pack in Approvals.\n"
                    "4. In your shop, add a product, paste listing.txt, "
                    "upload template-pack.zip and cover.png.\n"
                    "5. Publish only when it reads right, then mark it "
                    "listed on the Money Board.\n"
                    % (", ".join(product["needs"]) or "none blank"))
        # One current approval per product: older waiting ones are
        # superseded, never quietly approvable.
        for old in self.farm.q(
                "SELECT * FROM approvals WHERE kind='outward' "
                "AND status='waiting'"):
            record = Path(old["payload"] or "") / "approval.json"
            try:
                data = json.loads(record.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("source") == product["source"]:
                self.farm.ex(
                    "UPDATE approvals SET status='superseded',result=? "
                    "WHERE id=?",
                    ("Superseded by version %s. This older pack cannot "
                     "be approved." % product["version"], old["id"]))
        approval_id = self.farm.ex(
            "INSERT INTO approvals(kind,detail,payload,created) "
            "VALUES('outward',?,?,?)",
            ("%s version %s, %s%s. Nothing is listed until you approve "
             "this exact pack and upload it yourself."
             % (product["name"], product["version"],
                plural(product["file_count"], "file"),
                "" if product["ready"] else
                " -- DRAFT, needs your " + ", ".join(product["needs"])),
             str(d), now()))
        write(d / "approval.json", json.dumps({
            "approval_id": approval_id, "status": "waiting",
            "kind": "outward", "action": "list_template_pack",
            "name": product["name"], "title": product["title"],
            "version": product["version"], "source": product["source"],
            "content_sha256": product["content_sha256"],
            "file_count": product["file_count"],
            "total_bytes": product["total_bytes"],
            "download": str(base / "template-pack.zip"),
            "listing_dir": str(d), "storefront": "storefront.json",
            "cover": "cover.png", "previews": previews,
            "created": now(),
        }, indent=2, sort_keys=True) + "\n")
        return nxt, ("Listing %s version %s written from the same "
                     "checked manifest, PNG and SVG cover%s: %s"
                     % ("draft" if not product["ready"] else "ready",
                        product["version"],
                        ", audio preview" if "preview.wav" in previews
                        else "", d))

    def service_sheet(self):
        # your words only. His built projects are evidence of
        # skill, not a finished-product claim and not the deliverable
        # by default; services, prices and promises stay blank.
        p = write(self.out / "service-sheet.md",
                  "# Services\n\n"
                  "Draft made %s. Nothing here is your wording "
                  "yet.\n\n## What you offer\n"
                  "(blank -- you writes this)\n\n"
                  "## Evidence of work he has built\n"
                  "(blank -- you name the work you want to show)\n\n"
                  "## Prices\nLeft blank. you sets every price.\n\n"
                  "DRAFT for you to write and approve.\n"
                  % local_datetime().strftime("%Y-%m-%d"))
        self.farm.upsert_money("services", "Service sheet", "draft",
                               blocked_on="Your words, your prices and "
                                          "who it goes to",
                               path=str(p))
        return p, "Service sheet draft written, your words blank: %s" % p

    def portfolio_pack(self):
        self.need_source()
        rows = self.rows()
        shots = [r for r in rows if r["ext"] in
                 (".png", ".jpg", ".jpeg", ".gif", ".svg", ".mp4")]
        d = self.out / "portfolio"
        for r in shots:
            dest = d / "images" / r["rel"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(r["path"], dest)
        p = write(d / "portfolio.md",
                  "# Portfolio\n\nSource folder: %s\nFiles found: %d\n"
                  "Images and video copied in: %d\n\n%s\n" % (
                      self.source, len(rows), len(shots),
                      "\n".join("- " + r["rel"] for r in shots)
                      or "- no images in that folder yet"))
        return p, "Portfolio pack with %d real images/video copied: %s" % (
            len(shots), d)

    def outreach_drafts(self):
        d = self.out / "outreach"
        leads = []
        for cand in (self.source / "leads.csv", self.source / "clients.csv"):
            # The same protection the scan gives every other file: a
            # linked leads file is never followed.
            if (cand.is_file() and not is_link(cand)
                    and not _excluded_parts((cand.name,))
                    and _is_within(cand, self.source)
                    and not content_secret_hit(cand)):
                # utf-8-sig eats a spreadsheet BOM (else the first
                # header is "\ufeffbusiness" and every lead is
                # renamed); a cp1252-saved CSV falls back instead
                # of crashing on the first accented name.
                try:
                    with open(cand, newline="",
                              encoding="utf-8-sig") as f:
                        leads = [r for r in csv.DictReader(f)
                                 if any(r.values())]
                except UnicodeDecodeError:
                    with open(cand, newline="",
                              encoding="cp1252") as f:
                        leads = [r for r in csv.DictReader(f)
                                 if any(r.values())]
                break
        if not leads:
            write_csv(d / "leads.csv", ["business", "contact", "what they need"],
                      [])
            p = write(d / "NEXT-STEP.txt",
                      "No leads.csv was in the work folder, so no leads "
                      "were invented. Fill in leads.csv next to this file "
                      "(business, contact, what they need), copy it into "
                      "your work folder, and run this again. Drafts will "
                      "be written for each real lead and will wait for "
                      "your approval.\n")
            self.farm.upsert_money("services", "Outreach", "blocked",
                                   blocked_on="A real leads.csv from you",
                                   path=str(d))
            return p, "No leads invented. A blank leads.csv and the next step are in %s" % d
        made = []
        for lead in leads:
            name = (lead.get("business") or "business").strip()
            need = (lead.get("what they need") or "").strip()
            made.append(write(
                d / ("draft-" + slug(name) + ".txt"),
                "To: %s\nContact: %s\n\nHi. "
                "I design and build software and design "
                "work for businesses. (put what you offer, in "
                "your words, here.)\n%s\nIf it is useful, I can send my service "
                "sheet and portfolio.\n\nDRAFT. Not sent.\n" % (
                    name, lead.get("contact", ""),
                    ("I saw you may need: %s.\n" % need) if need else "")))
        self.farm.ex("INSERT INTO approvals(kind,detail,payload,created) "
                     "VALUES('outward',?,?,?)",
                     ("%d outreach drafts are ready. None are sent until "
                      "you approve and send them." % len(made), str(d), now()))
        self.farm.upsert_money("services", "Outreach drafts", "ready",
                               blocked_on="Your approval", path=str(d))
        return d, "%d outreach drafts written, none sent: %s" % (len(made), d)

    def release_pack(self):
        self.need_source()
        rows = self.rows()
        names = {r["rel"].lower() for r in rows}
        checks = [
            ("README", any(n.startswith("readme") for n in names)),
            ("License", any(n.startswith("license") for n in names)),
            ("Installer", any("installer" in n or n == "install.sh" for n in names)),
            ("Double-click launcher", any(n.endswith(".desktop") for n in names)),
            ("Icon", any("icon" in n and n.endswith(".png") for n in names)),
            ("Tests", any(n.startswith("tests") or "/test" in n for n in names)),
        ]
        p = write(self.out / "release-checklist.md",
                  "# Release readiness\n\nFolder: %s\nFiles: %d\n\n%s\n\n"
                  "Ship rule: GitHub only, on your approval, with a "
                  "release carrying an icon and a double-click installer. "
                  "The farm does not push or publish anything.\n" % (
                      self.source, len(rows),
                      "\n".join("- [%s] %s" % ("x" if ok else " ", n)
                                for n, ok in checks)))
        missing = [n for n, ok in checks if not ok]
        self.farm.upsert_money(
            self.lane if self.lane in ("products", "games") else "products",
            self.source.name or "Product",
            "blocked" if missing else "ready to release",
            blocked_on=(", ".join(missing) if missing else
                        "Your go-ahead to ship"), path=str(p))
        return p, ("Release check done: %s. %s" % (
            "all pieces present" if not missing
            else "missing " + ", ".join(missing), p))

    def landing_page(self):
        name = html.escape(self.source.name or "Product")
        rows = self.rows() if self.source.is_dir() else []
        p = write(self.out / "product-page.html",
                  "<!doctype html>\n<html lang=\"en\"><head><meta "
                  "charset=\"utf-8\"><meta name=\"viewport\" "
                  "content=\"width=device-width, initial-scale=1\">"
                  "<title>%s</title><style>body{font-family:system-ui;"
                  "margin:0;background:#14161a;color:#eee}main{max-width:"
                  "760px;margin:auto;padding:32px 20px}a{color:#8fd14f}"
                  "</style></head><body><main><h1>%s</h1>"
                  "<p>By your studio.</p>"
                  "<p>Files in the current build folder: %d.</p>"
                  "<p>you: replace this line with what it does, in "
                  "your words, and point the download button at the real "
                  "release when you ship it.</p>"
                  "<p><a href=\"#\">Download</a></p>"
                  "</main></body></html>\n" % (name, name, len(rows)))
        return p, "Product page written as a real file, not published: %s" % p

    def content_pack(self):
        rows = self.rows() if self.source.is_dir() else []
        media = [r for r in rows if r["ext"] in
                 (".png", ".jpg", ".jpeg", ".mp4", ".mov", ".wav", ".mp3")]
        d = self.out / "content"
        for r in media:
            dest = d / "media" / r["rel"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(r["path"], dest)
        p = write(d / "posts.md",
                  "# Content pack\n\n%d real media files copied in.\n\n%s\n\n"
                  "## Draft posts\nWrite these in your words, or pick a "
                  "local model and run it again for drafts. Nothing is "
                  "posted by the farm.\n" % (
                      len(media), "\n".join("- " + r["rel"] for r in media)))
        return p, "Content pack with %d media files: %s" % (len(media), d)

    def grants_tracker(self):
        d = self.out / "funding"
        p = write_csv(d / "grants.csv",
                      ["name", "amount", "deadline", "status", "rule"],
                      GRANT_ROWS)
        write(d / "funding.md",
              "# Grants and funding\n\nMade %s. Amounts and deadlines "
              "are NOT verified here and none are hardcoded: check the "
              "funder's own page on the day.\n\n%s\n\nHard rule: applications that "
              "reject AI-written proposals are written by you yourself. "
              "The farm organizes facts and proofreads only.\n" % (
                  local_datetime().strftime("%Y-%m-%d"),
                  "\n".join("- %s: %s %s (%s)"
                            % (r[0], r[1] or "amount not verified",
                               r[2] or "deadline not verified", r[3])
                            for r in GRANT_ROWS)))
        for r in GRANT_ROWS:
            self.farm.upsert_money("funding", r[0], "tracked",
                                   blocked_on=r[4], path=str(p))
        return p, "Funding tracker written with your writes-it-yourself rule intact: %s" % p

    def proofread(self):
        d = self.out / "funding"
        facts = write(d / "facts-sheet.md",
                      "# Facts you can use\n\n- Add your own facts here, in your own words.\n\n"
                      "These are facts, not a proposal. You write the "
                      "proposal in your own words.\n")
        drafts = [r for r in (self.rows() if self.source.is_dir() else [])
                  if r["ext"] in (".md", ".txt")]
        notes = []
        for r in drafts[:20]:
            text = r["path"].read_text(encoding="utf-8", errors="ignore")
            notes.append("- %s: %d words, %d double spaces, %d lines over "
                         "120 characters" % (
                             r["rel"], len(text.split()), text.count("  "),
                             sum(1 for ln in text.splitlines() if len(ln) > 120)))
        p = write(d / "proofread-notes.md",
                  "# Proofread notes\n\nYour words were not rewritten.\n\n%s\n"
                  % ("\n".join(notes) or
                     "- no draft text files in the work folder yet"))
        return facts, "Facts sheet and proofread notes written. No proposal was written for you."

    def organize(self):
        self.need_source()
        rows = self.rows()
        d = self.out / "organized"
        plan = []
        for r in rows:
            kind = (r["ext"].lstrip(".") or "other")
            if kind.lower() in _WINDOWS_RESERVED:
                kind += "-files"
            dest = d / kind / r["name"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            n = 2
            while dest.exists():
                dest = d / kind / ("%s-%d%s" % (Path(r["name"]).stem, n,
                                                r["ext"]))
                n += 1
            shutil.copy2(r["path"], dest)
            plan.append([r["rel"], str(dest.relative_to(d))])
        p = write_csv(self.out / "organize-map.csv", ["from", "copied to"], plan)
        return p, ("%d files copied into organized folders. Originals were "
                   "not moved or renamed." % len(plan))

    def write_document(self):
        p = write(self.out / "result.md",
                  "# %s\n\nWork folder: %s\n\nWhat was asked:\n%s\n\n"
                  "Files the swarm could see: %d\n\n%s\n" % (
                      self.request[:90], self.source, self.request,
                      len(self.rows()) if self.source.is_dir() else 0,
                      "Pick a local model in the main chat and run this "
                      "again if you want a model to write this out. The "
                      "file work, inventory and checklist are real either "
                      "way."))
        return p, "Result document written: %s" % p

    def checklist(self):
        p = write(self.out / "checklist.md",
                  "# Checklist\n\nRequest: %s\n\n- [x] Swarm ran\n"
                  "- [x] Files written to %s\n- [ ] you opens the "
                  "files and gives the verdict\n- [ ] Anything outward-"
                  "facing waits in Approvals for his click\n"
                  % (self.request, self.out))
        return p, "Checklist written: %s" % p


# ----------------------------------------------------------------------
def capped_workers(requested, available=None):
    """Drones at once, capped by real memory and cores. 999 on an
    8 GB computer was an invitation to swap, not a setting."""
    try:
        wanted = max(1, int(requested or 1))
    except (TypeError, ValueError):
        wanted = 1
    if available is None:
        available = ram_status()["available"]
    by_ram = max(1, int(available // 2_000_000_000)) if available else 1
    return max(1, min(wanted, by_ram, os.cpu_count() or 1, 4))


# Tools that must finish before another may start, same output folder.
_TOOL_DEPS = {"catalog": ("inventory",),
              "package_templates": ("inventory", "catalog"),
              "listing_pack": ("package_templates",),
              "checklist": ("write_document",),
              "organize": ("catalog",), "content_pack": ("catalog",)}


class Coordinator:
    def __init__(self, farm, client=None, model="", on_event=None,
                 trading=None):
        self.farm, self.client, self.model = farm, client, model
        self.trading = trading or farm.trading
        self.on_event = on_event or (lambda text: None)


    _TRADING_WORDS = ("kalshi", "trading base", "paper trade", "paper trades",
                      "15-minute", "15 minute", "recording", "dream",
                      "hive doing", "why did we lose", "stop new trades",
                      "sit in cash", "resume paper", "torus", "spiral",
                      "settled history", "history", "backtest", "setup",
                  "edge rule", "trading status", "scan coins", "arbitrage",
                      "spot", "campaign")

    def _chat_result(self, summary, kind, **extra):
        self.farm.add_message(self.farm.main_chat_id(),
                              "coordinator", summary)
        result = {"run_id": None, "summary": summary, "tasks": [],
                  "out_dir": "", "lane": None, "base": None,
                  "kind": kind, "read_only": kind == "read_only"}
        result.update(extra)
        return result

    def _plain_status(self):
        try:
            if self.trading is not self.farm.trading:
                raise ValueError("separate trading object")
            from .plain import plain_summary
            plain = plain_summary(self.farm)
        except Exception:
            return self.trading.status_text()
        lines = []
        if plain.get("stopped") and plain.get("stop_banner"):
            lines.append(plain["stop_banner"])
        lines.extend([
            "Running: %s" % plain.get("running", "unknown"),
            plain.get("money_line", ""),
            "Result: %s (%s)." % (plain.get("result", "$0.00"),
                                  plain.get("result_note", "")),
            "Trades taken: %s. Skipped: %s."
            % (plain.get("taken", "0"), plain.get("skipped", "0")),
            "Right now: %s" % plain.get("doing", ""),
            plain.get("watching", ""),
            "Need you? %s" % plain.get("need", ""),
            "Fake trading money is separate from production money.",
        ])
        return "\n".join(line for line in lines if line)

    def answer_read_only(self, request):
        """Answer from the saved record only.

        No model call, network request, folder scan, run, task,
        output folder or trade. ``submit`` adds the question and
        this answer to the chat transcript; calling this method by
        itself changes nothing.
        """
        farm = self.farm
        low = re.sub(r"\s+", " ", str(request or "").strip().lower())
        if any(word in low for word in ("backup", "export", "restore")):
            return ("A backup is one checked zip with the database and "
                    "the farm data files. Keys, tokens, credentials, "
                    "hidden files and symlinks stay out. To make one "
                    "here, type a real place, example: backup to "
                    "~/agent-farm-backup.zip. Restore checks the zip "
                    "first and saves the current farm before changing "
                    "anything. I did not make or restore anything from "
                    "that question.")
        if (low.startswith("help") or "what can you do" in low
                or low.startswith(("how do i", "how to"))):
            return ("Questions only look at the saved record. They never "
                    "trade, scan a folder or start work.\n\n"
                    "Ask: what is happening?  show templates  ·  list "
                    "approvals  ·  how much real income?\n"
                    "File work needs a picked work folder and a direct "
                    "command, example: get my templates ready to sell\n"
                    "Trading actions are direct too, example: start "
                    "recording  ·  scan coins  ·  download 3 days of "
                    "settled history\n"
                    "Backup: backup to ~/agent-farm-backup.zip\n"
                    "Emergency Stop: stop everything. Resume: resume "
                    "everything. Open trades stay watched and protected.\n"
                    "Nothing is sent, posted, listed or sold by the farm.")
        if "why did we lose" in low:
            return self.trading.why_last_loss()
        if "emergency" in low or "stopped" in low or "stop state" in low:
            return farm.stop_state()["text"]
        if any(word in low for word in
               ("database", "integrity", "startup", "start up")):
            status = farm.database_status()
            lines = ["Database: %s" % status["path"],
                     "Mode: %s. Lock wait: %d seconds. Startup measured "
                     "at %.3f seconds."
                     % (status["journal_mode"].upper(),
                        status["busy_timeout"] // 1000,
                        status["startup_seconds"])]
            if any(word in low for word in
                   ("integrity", "healthy", "ok", "check", "damaged")):
                check = farm.check_integrity()
                lines.append("Integrity: %s."
                             % ("ok" if check["ok"]
                                else "; ".join(check["messages"])))
            return "\n".join(lines)
        if "approval" in low:
            rows = farm.q("SELECT * FROM approvals WHERE status='waiting' "
                          "ORDER BY id DESC LIMIT 30")
            if not rows:
                return "Nothing is waiting in Approvals."
            return "Waiting in Approvals:\n" + "\n".join(
                "- #%d %s: %s" % (r["id"], r["kind"], r["detail"])
                for r in rows)
        if any(word in low for word in
               ("income", "real money", "earned", "real sale")):
            rows = farm.q("SELECT * FROM income ORDER BY id DESC LIMIT 20")
            lines = ["Real income recorded: $%.2f." % farm.income_total()]
            lines.extend(
                "- #%d %s · %s · $%.2f%s"
                % (r["id"], r["day"], r["lane"], r["amount"],
                   " · " + r["note"] if r["note"] else "")
                for r in rows)
            if not rows:
                lines.append("No income rows yet. Fake trading money is "
                             "not counted here.")
            return "\n".join(lines)
        if "money board" in low:
            rows = farm.q("SELECT * FROM money_items ORDER BY lane,name "
                          "LIMIT 50")
            return ("Real income recorded: $%.2f.\n" % farm.income_total()
                    + ("\n".join(
                        "- %s / %s: %s%s"
                        % (r["lane"], r["name"], r["status"],
                           " · blocked on " + r["blocked_on"]
                           if r["blocked_on"] else "") for r in rows)
                       or "No money items saved yet."))
        if "money" in low or "how much" in low:
            return ("Real income recorded: $%.2f.\n\nFake trading:\n%s"
                    % (farm.income_total(), self._plain_status()))
        if any(word in low for word in ("task", "runs", "working")):
            counts = farm.q("SELECT status,COUNT(*) c FROM tasks "
                            "GROUP BY status ORDER BY status")
            rows = farm.q("SELECT * FROM tasks ORDER BY id DESC LIMIT 20")
            lines = ["Tasks: " + (", ".join(
                "%s %d" % (r["status"], r["c"]) for r in counts)
                or "none yet") + "."]
            lines.extend("- #%d %s (%s)" % (r["id"], r["title"],
                                            r["status"]) for r in rows)
            return "\n".join(lines)
        if any(word in low for word in
               ("base", "agent", "drone", "chat", "crew")):
            agents = farm.q("SELECT * FROM agents ORDER BY base_id,id")
            lines = []
            for base in farm.bases_ordered():
                crew = [a["name"] for a in agents
                        if a["base_id"] == base["id"]]
                lines.append("- %s (%s): %s"
                             % (base["name"], base["lane"],
                                ", ".join(crew) or "no drones yet"))
            return "Bases and drones:\n" + "\n".join(lines)
        if any(word in low for word in
               ("coin", "spot", "arbitrage", "campaign", "price gap")):
            return (farm.spot.status_text()
                    + "\nThat was the saved record only. No coins were "
                      "scanned and no trade was started.")
        if any(word in low for word in
               ("trading", "kalshi", "bitcoin", "recording", "paper",
                "hive", "running", "happening", "doing", "status",
                "15-minute", "15 minute", "history", "backtest",
                "setup", "trade", "pick")):
            answer = self._plain_status()
            if any(word in low for word in
                   ("history", "backtest", "setup", "kalshi", "record")):
                answer += "\n\nSaved details:\n" + self.trading.status_text()
            return answer
        lane = detect_lane(request)
        if lane:
            items = farm.q("SELECT * FROM money_items WHERE lane=? "
                           "ORDER BY name", (lane,))
            base = farm.base_by_lane(lane)
            tasks = farm.q(
                "SELECT * FROM tasks WHERE base_id=? ORDER BY id DESC "
                "LIMIT 10", (base["id"],)) if base else []
            examples = {
                "templates": "get my templates ready to sell",
                "services": "set up studio services for businesses",
                "products": "make a release pack for this product",
                "funding": "update the grants and funding tracker",
                "games": "make a build pack for this game",
                "content": "organize and catalog the content",
            }
            lines = ["%s, from the saved record:"
                     % (base["name"] if base else lane.title())]
            lines.extend(
                "- %s: %s%s%s"
                % (r["name"], r["status"],
                   " · blocked on " + r["blocked_on"]
                   if r["blocked_on"] else "",
                   " · " + r["path"] if r["path"] else "")
                for r in items)
            if not items:
                lines.append("- No saved item yet.")
            if tasks:
                lines.append("Recent tasks: " + "; ".join(
                    "%s (%s)" % (r["title"], r["status"]) for r in tasks[:5]))
            lines.append(
                "I did not scan a folder or start work. Pick the work "
                "folder, then type a direct command, example: %s"
                % examples.get(lane, "do the work"))
            return "\n".join(lines)
        if any(word in low for word in ("file", "folder")):
            picked = farm.get_setting("source")
            return ("Picked work folder: %s. I did not scan it. "
                    "Questions never scan folders; pick the folder and "
                    "type a direct job when you want file work."
                    % (picked or "none"))
        stopwords = {"what", "whats", "show", "list", "tell", "about",
                     "the", "and", "for", "with", "this", "that", "have",
                     "has", "are", "is", "me", "my", "please", "status"}
        found = []
        for word in re.findall(r"[a-z0-9-]{3,}", low):
            if word not in stopwords:
                for item in farm.search(word):
                    if item not in found:
                        found.append(item)
        if found:
            return "From the saved record:\n" + "\n".join(found[:30])
        return self._plain_status()

    def _backup_submit(self, request):
        low = request.lower()
        if (any(word in low for word in
                ("template", "trading", "coin", "project", "folder"))
                and not any(word in low for word in
                            ("DUBHUB", "farm", "data", "everything"))):
            return self._chat_result(
                "Nothing was started, because that could mean the whole "
                "farm or one piece of work. Whole farm: backup to "
                "~/agent-farm-backup.zip. Templates: pick the template "
                "folder, then type: get my templates ready to sell.",
                "backup", needs_path=True)
        quoted = re.search(r'"([^"]+)"|\'([^\']+)\'', request)
        path = ""
        if quoted:
            path = quoted.group(1) or quoted.group(2)
        else:
            match = re.search(r"\bto\s+(.+)$", request.strip(), re.I)
            if match:
                path = match.group(1).strip()
            else:
                match = re.search(
                    r"(?:^|\s)(~/.*|/.*|[A-Za-z]:[\\/].*)$",
                    request.strip())
                path = match.group(1).strip() if match else ""
        path = path.rstrip(".")
        if not path:
            return self._chat_result(
                "No backup was made, because no place to save it was "
                "picked. Type a real place, example: backup to "
                "~/agent-farm-backup.zip.", "backup", needs_path=True)
        try:
            backup = self.farm.backup_to(path)
        except Exception as error:
            return self._chat_result(
                "Backup did not happen: %s" % error, "backup",
                error=str(error))
        return self._chat_result(backup["text"], "backup",
                                 out_dir=backup["path"], backup=backup)

    def _trading_task(self, request, lane, hint, title, summary, output=""):
        farm = self.farm
        base = farm.base_by_lane(lane)
        agent = farm.agent_for(base["id"], hint)
        chat = farm.one("SELECT id FROM chats WHERE agent_id=? ORDER BY id",
                        (agent["id"],))
        run_id = farm.ex("INSERT INTO runs(request,status,summary,created,"
                         "finished) VALUES(?,'done',?,?,?)",
                         (request, summary, now(), now()))
        tid = farm.ex(
            "INSERT INTO tasks(run_id,base_id,agent_id,chat_id,title,"
            "instruction,tool,status,output_path,report,created,finished) "
            "VALUES(?,?,?,?,?,?,'trading','done',?,?,?,?)",
            (run_id, base["id"], agent["id"], chat["id"] if chat else None,
             title, request, str(output), summary, now(), now()))
        if chat:
            farm.add_message(chat["id"], "agent", summary)
        farm.add_message(farm.main_chat_id(), "coordinator", summary)
        self.on_event("Trading base finished")
        return {"run_id": run_id, "summary": summary,
                "tasks": [farm.one("SELECT * FROM tasks WHERE id=?", (tid,))],
                "out_dir": str(output), "lane": lane, "base": base}

    def _trading_submit(self, request):
        low = request.lower()
        if classify_request(request) != "action":
            return None
        if not any(w in low for w in self._TRADING_WORDS):
            return None
        t, farm = self.trading, self.farm
        self.on_event("Trading base working")
        try:
            if "scan coins" in low or "spot scan" in low:
                r = farm.spot.scan()
                passed = [x["product"] for x in r["rows"] if x["passed"]]
                return self._trading_task(
                    request, "trading", "Coin Scanner", "Coin scan",
                    "Scanned %d coins on public prices. %s Full reasons "
                    "are in Trading Base, Coins."
                    % (len(r["rows"]), ", ".join(passed) + " pass."
                       if passed else
                       "Nothing qualifies; cash is a valid position."))
            if "arbitrage" in low:
                if "scan" in low or "check" in low:
                    rows = farm.spot.arbitrage_scan()
                    return self._trading_task(
                        request, "trading", "Arbitrage", "Arbitrage check",
                        "Checked %d coins on both books, both fees and "
                        "your margin counted: %d clear. Separate fake "
                        "money, no legs placed."
                        % (len(rows), sum(x["executable"] for x in rows)))
                return self._trading_task(request, "trading", "Arbitrage",
                                          "Spot and arbitrage report",
                                          farm.spot.status_text())
            if "spot" in low or "campaign" in low:
                return self._trading_task(request, "trading", "Campaign",
                                          "Spot campaign report",
                                          farm.spot.status_text())
            if "dream" in low:
                path = t.dreaming(self.client, self.model)
                return self._trading_task(
                    request, "memory", "Dreaming", "Dreaming report",
                    "Dreaming report written: %s\nIt only proposes one "
                    "memory note, waiting in Approvals. No rule, limit or "
                    "setting was changed." % path, path)
            if "why did we lose" in low:
                return self._trading_task(request, "memory", "Reporter",
                                          "Explain the last paper loss",
                                          t.why_last_loss())
            if "stop recording" in low:
                farm.set_setting("trading_recording", "0")
                return self._trading_task(
                    request, "eyes", "Recorder", "Stop recording",
                    "Recording is off. The record already saved stays saved.")
            if "stop new trades" in low or "sit in cash" in low:
                farm.set_setting("trading_stopped", "1")
                farm.set_setting("trading_auto", "0")
                return self._trading_task(
                    request, "trading", "Risk", "Stop new paper trades",
                    "New paper trades are stopped and the edge rule is off. "
                    "Open paper rows still settle and get graded; nothing "
                    "real was ever placed.")
            if "resume paper" in low:
                farm.set_setting("trading_stopped", "0")
                return self._trading_task(
                    request, "trading", "Risk", "Resume paper trades",
                    "New paper trades are allowed again. Risk can still "
                    "refuse anything.")
            if "history" in low or "backfill" in low:
                amount = re.search(r"(\d+(?:\.\d+)?)\s*days?", low)
                if not amount:
                    return self._trading_task(
                        request, "eyes", "Recorder", "Get real history",
                        "Pick how much, so nothing huge runs by surprise: "
                        "open Trading Base, 1 Get History, and press 1, "
                        "3, 7 or 14 days, or type here: download 3 days "
                        "of settled history. You get real in-window "
                        "prices, batched and paced, and a stopped "
                        "download resumes.")
                r = t.download_history(days=float(amount.group(1)))
                return self._trading_task(
                    request, "eyes", "Recorder", "Download settled history",
                    r["text"])
            if "backtest" in low or "test my setup" in low:
                if not t.setup_name() or not t.counts()["historical_windows"]:
                    return self._trading_task(
                        request, "trading", "Grader", "Test a setup",
                        t.status_text())
                r = t.backtest()
                farm.set_setting("trading_last_backtest", json.dumps(
                    {k: r[k] for k in ("windows", "trade_count", "net",
                                       "fees", "status")}))
                return self._trading_task(
                    request, "trading", "Grader", "Backtest",
                    "%s on %d judged windows: %d trades, $%.2f after "
                    "$%.2f fees, later half $%.2f. %s. Full graded "
                    "trades are in Trading Base, 3 Test It."
                    % (t.setup_name(), r["windows"], r["trade_count"],
                       r["net"], r["fees"], r["later"]["net"], r["status"]))
            if "paper trade" in low or "edge rule" in low:
                missing = t.missing(auto=True)
                if missing:
                    return self._trading_task(
                        request, "trading", "Risk", "Paper trade numbers",
                        "Nothing is pre-picked, and there is no manual "
                        "setup to figure out: open Trading Base, 2 Pick "
                        "Setup, and pick a named setup with one click. "
                        "Each card shows its numbers and tested evidence. "
                        "Missing until then: " + ", ".join(missing)
                        + ".")
                poll = t.poll_once()
                result = t.run_edge_rule()
                return self._trading_task(
                    request, "trading", "Edge", "15-Minute Edge paper rule",
                    result["reason"] + ("\nFeed problems: "
                    + "; ".join(poll.errors) if poll.errors else ""))
            if "recording" in low or "record" in low:
                farm.set_setting("trading_recording", "1")
                poll = t.poll_once()
                head = ("Recording is on, every minute while the farm "
                        "is open." if poll.snapshot else
                        "Recording is switched on, but this poll got no "
                        "live snapshot.")
                return self._trading_task(
                    request, "eyes", "Recorder", "Record live 15-minute window",
                    head + ("\nFeed problems: " + "; ".join(poll.errors)
                            if poll.errors else ""))
            return self._trading_task(request, "memory", "Reporter",
                                      "Trading base report", t.status_text())
        except Exception as e:
            return self._trading_task(
                request, "trading", "Risk", "Trading base problem",
                "The trading base hit a real problem and stopped: %s" % e)

    def submit(self, request, source, output_root):
        """Sort first, then do only the kind of thing that was asked.

        Questions are answered from the saved record with no run,
        task, output, scan or trade. Backups go to the backup lane.
        Emergency Stop blocks new work. File work runs only on a
        real folder that was explicitly picked.
        """
        farm = self.farm
        request = str(request or "").strip()
        main = farm.main_chat_id()
        farm.add_message(main, "joshua", request)
        kind = classify_request(request)
        if kind == "read_only":
            return self._chat_result(self.answer_read_only(request),
                                     "read_only")
        if kind == "backup":
            return self._backup_submit(request)
        if kind == "restore":
            return self._chat_result(
                "Nothing was restored from chat. Use the restore file "
                "picker so the exact zip is picked and confirmed. "
                "Restore checks its hashes and database first, saves "
                "the current farm, and comes back with Emergency Stop "
                "on.", "restore")
        if kind == "stop":
            state = farm.stop_all("Stopped from the main chat.")
            return self._chat_result(state["text"], "stop",
                                     stop_state=state)
        if kind == "resume":
            state = farm.resume_all()
            return self._chat_result(state["text"], "resume",
                                     stop_state=state)
        if farm.is_stopped():
            return self._chat_result(
                "Emergency Stop is on, so no new trade or work was "
                "started. " + farm.stop_state()["banner_lanes"][
                    "kalshi"]["text"]
                + " Questions and backups still work; type "
                "resume everything when new work may start.",
                "stopped", stop_state=farm.stop_state())
        if kind == "shell":
            cmd = request.split(":", 1)[1].strip()
            farm.ex("INSERT INTO approvals(kind,detail,payload,created) "
                    "VALUES('shell',?,?,?)",
                    ("Run this command in the work folder?", cmd, now()))
            return self._chat_result(
                "That is a shell command, so it is waiting for your "
                "click in Approvals. Nothing ran yet.", "shell")
        trading = self._trading_submit(request)
        if trading is not None:
            return trading
        source_text = str(source or "").strip()
        output_text = str(output_root or "").strip()
        source = Path(source_text).expanduser() if source_text else None
        if source is None or not source.is_dir():
            return self._chat_result(
                "No file work was started. Pick the real work folder "
                "first; the farm never guesses a folder or scans your "
                "home folder by itself.", "needs_folder",
                needs_folder=True)
        if not output_text:
            return self._chat_result(
                "No file work was started. Pick where finished files "
                "should go first.", "needs_folder", needs_output=True)
        output_root = Path(output_text).expanduser()
        if output_root.exists() and not output_root.is_dir():
            return self._chat_result(
                "No file work was started. The output place is a file, "
                "not a folder: %s" % output_root, "needs_folder",
                needs_output=True)
        if output_root.resolve() == source.resolve():
            return self._chat_result(
                "No file work was started. Finished files need their "
                "own output folder, not the work folder itself.",
                "needs_folder", needs_output=True)
        farm.cancel_flag.clear()
        lane, plan = plan_request(request, self.client, self.model)
        if not plan:
            return self._chat_result(self.answer_read_only(request),
                                     "read_only")
        if lane == "templates":
            try:
                probe = Tools(farm, request, source,
                              Path(output_root) / ".probe", lane,
                              output_root)
                product, _rows, _d = probe._template_product()
                existing = Path(product["existing_output"] or "")
                store = existing / "listing" / "storefront.json"
                if (product["unchanged"] and store.is_file()
                        and (existing / "template-pack.zip").is_file()):
                    old = json.loads(store.read_text(encoding="utf-8"))
                    if all(old.get(k) == product[k] for k in
                           ("title", "price", "licence", "version")):
                        return self._chat_result(
                            "Nothing changed, so no new folder, pack or "
                            "approval was piled up. %s version %s is "
                            "still in %s. %s"
                            % (product["name"], product["version"],
                               existing, product["selection_text"]),
                            "unchanged", out_dir=str(existing),
                            unchanged=True, product=product)
            except Exception:
                pass  # the real run will say it plainly in its task
            finally:
                probe_dir = Path(output_root) / ".probe"
                if probe_dir.is_dir() and not any(probe_dir.iterdir()):
                    probe_dir.rmdir()
        base = farm.base_by_lane(lane) if lane else None
        if base is None:
            bid = farm.create_base(
                (request[:40].strip() or "New") + " Production Spot",
                "general", "Created by the coordinator for: " + request)
            farm.create_agent(bid, "Worker Drone", "General work")
            base = farm.one("SELECT * FROM bases WHERE id=?", (bid,))
        stamp = _local_stamp()
        out_dir = Path(output_root) / ("%s-%s" % (stamp, slug(request, "run")))
        number = 2
        while out_dir.exists():  # two runs in one second never share
            out_dir = Path(output_root) / (
                "%s-%s-%d" % (stamp, slug(request, "run"), number))
            number += 1
        out_dir.mkdir(parents=True)
        run_id = farm.ex(
            "INSERT INTO runs(request,status,created,source_path,out_dir) "
            "VALUES(?,'running',?,?,?)",
            (request, now(), str(source), str(out_dir)))
        task_ids = []
        for title, tool, hint in plan:
            agent = farm.agent_for(base["id"], hint)
            chat = farm.one("SELECT id FROM chats WHERE agent_id=? ORDER BY id",
                            (agent["id"],))
            tid = farm.ex(
                "INSERT INTO tasks(run_id,base_id,agent_id,chat_id,title,"
                "instruction,tool,status,created,source_path,output_root,"
                "out_dir) VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?)",
                (run_id, base["id"], agent["id"], chat["id"] if chat else None,
                 title, request, tool, now(), str(source),
                 str(output_root), str(out_dir)))
            task_ids.append(tid)
            if chat:
                farm.add_message(chat["id"], "coordinator",
                                 "Task: %s\nRequest: %s" % (title, request))
        farm.add_message(
            main, "coordinator",
            "Swarm sent to %s: %s. Watch the Creep Board."
            % (base["name"], "; ".join(t for t, _, _ in plan)))
        self.on_event("Swarm running in %s" % base["name"])
        workers = capped_workers(farm.get_setting("concurrency", "1"))
        tool_of = {tid: plan[i][1] for i, tid in enumerate(task_ids)}
        done_tools, remaining = set(), list(task_ids)
        while remaining:
            ready = [tid for tid in remaining
                     if all(dep in done_tools or dep not in tool_of.values()
                            for dep in _TOOL_DEPS.get(tool_of[tid], ()))]
            if not ready:
                ready = remaining[:1]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(self._run_task, tid, request,
                                       source, out_dir, lane, output_root)
                           for tid in ready]
                for f in as_completed(futures):
                    f.result()
            for tid in ready:
                done_tools.add(tool_of[tid]); remaining.remove(tid)
        tasks = farm.q("SELECT * FROM tasks WHERE run_id=? ORDER BY id", (run_id,))
        done = [t for t in tasks if t["status"] == "done"]
        failed = [t for t in tasks if t["status"] not in ("done",)]
        lines = ["Done: %d of %d tasks." % (len(done), len(tasks)),
                 "Files are in: %s" % out_dir]
        lines += ["- %s: %s" % (t["title"], t["report"] or t["error"])
                  for t in tasks]
        if failed:
            lines.append("Failed or stopped tasks can be retried from the "
                         "Creep Board.")
        lines.append("Nothing was sent, posted, listed or sold. Anything "
                     "outward-facing is waiting in Approvals.")
        summary = "\n".join(lines)
        farm.ex("UPDATE runs SET status=?,summary=?,finished=? WHERE id=?",
                ("done" if not failed else "finished with problems",
                 summary, now(), run_id))
        farm.add_message(main, "coordinator", summary)
        self.on_event("Swarm finished")
        return {"run_id": run_id, "summary": summary, "tasks": tasks,
                "out_dir": str(out_dir), "lane": lane, "base": base}

    def _run_task(self, task_id, request, source, out_dir, lane,
                  output_root=None):
        farm = self.farm
        t = farm.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if farm.cancel_flag.is_set() or farm.is_stopped():
            farm.ex("UPDATE tasks SET status='stopped',finished=? WHERE id=?",
                    (now(), task_id))
            return
        farm.ex("UPDATE tasks SET status='running',started=? WHERE id=?",
                (now(), task_id))
        farm.ex("UPDATE agents SET status='working' WHERE id=?", (t["agent_id"],))
        self.on_event("Running: " + t["title"])
        try:
            tools = Tools(farm, request, source, out_dir, lane,
                          output_root=output_root)
            path, report = getattr(tools, t["tool"])()
            if self.client is not None and self.model:
                report += self._model_notes(t, request, out_dir)
            farm.ex("UPDATE tasks SET status='done',output_path=?,report=?,"
                    "error='',finished=? WHERE id=?",
                    (str(path), report, now(), task_id))
            if t["chat_id"]:
                farm.add_message(t["chat_id"], "agent", report)
        except _Cancelled as e:
            farm.ex("UPDATE tasks SET status='stopped',error=?,finished=? "
                    "WHERE id=?", (str(e), now(), task_id))
        except Exception as e:
            farm.ex("UPDATE tasks SET status='failed',error=?,finished=? "
                    "WHERE id=?", (str(e), now(), task_id))
        finally:
            farm.ex("UPDATE agents SET status='idle' WHERE id=?", (t["agent_id"],))
            self.on_event("Finished: " + t["title"])

    def _model_notes(self, task, request, out_dir):
        try:
            text = self.client.chat(
                self.model,
                "You are one drone in your local DUBHUB. Do the "
                "writing part of this subtask in plain words. " + GUARD,
                "Request: %s\nYour subtask: %s" % (request, task["title"]))
        except Exception as e:
            return " Model note skipped: %s" % e
        if not text:
            return ""
        p = write(Path(out_dir) / "agent-notes" /
                  (slug(task["title"]) + ".md"),
                  "# %s\n\n%s\n\nDraft by a local model. you approves "
                  "before anything leaves this computer.\n"
                  % (task["title"], text))
        return " Model draft: %s" % p

    def retry_task(self, task_id, source=None, output_root=None):
        """Retry in the task's own folder, on its own source. The
        currently picked folder and a listing/listing guess are how
        the audit got a broken approval."""
        t = self.farm.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not t:
            raise ValueError("That task does not exist.")
        if self.farm.is_stopped():
            return dict(t, refused=True,
                        message="Emergency Stop is on, so this was not "
                                "retried. Press Resume first.",
                        text="Emergency Stop is on, so this was not "
                             "retried. Press Resume first.")
        run = self.farm.one("SELECT * FROM runs WHERE id=?", (t["run_id"],))
        source = (t.get("source_path") or (run or {}).get("source_path")
                  or source)
        if not str(source or "").strip() or not Path(source).is_dir():
            raise ValueError("The original work folder is not there "
                             "anymore: %s" % source)
        out = t.get("out_dir") or (run or {}).get("out_dir")
        if not out and t.get("output_path"):
            path = Path(t["output_path"])
            out = str(path.parent.parent if path.parent.name in
                      ("listing", "template-pack", "outreach",
                       "portfolio", "content", "funding", "organized")
                      else path.parent)
        out = Path(out) if out else Path(output_root) / ("retry-%s"
                                                         % task_id)
        if out.name == "listing":
            out = out.parent
        base = self.farm.one("SELECT * FROM bases WHERE id=?",
                             (t["base_id"],))
        self.farm.cancel_flag.clear()
        self._run_task(task_id, run["request"] if run else t["instruction"],
                       source, out, base["lane"] if base else None,
                       t.get("output_root") or output_root)
        return self.farm.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def retry_task_background(self, task_id, source=None,
                              output_root=None, on_done=None):
        return self.farm.run_in_background(
            self.retry_task, on_done, task_id, source, output_root)

    def submit_background(self, request, source, output_root,
                          on_done=None):
        return self.farm.run_in_background(
            self.submit, on_done, request, source, output_root)

    def stop_swarm(self):
        return self.farm.stop_swarm()


def approval_confirmation(farm, approval_id, source=""):
    """Exactly what a yes does, for the final confirmation. A shell
    command is shown word for word and never runs without it."""
    a = farm.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not a:
        return {"ok": False, "text": "That decision does not exist."}
    if a["kind"] == "shell":
        return {"ok": a["status"] == "waiting", "row": a,
                "needs_confirmation": True, "command": a["payload"],
                "folder": str(source or ""),
                "text": ("Run this exact command on this computer, in "
                         "%s?\n\n%s\n\nIt runs for real, once, and "
                         "its output is saved. Nothing has run yet."
                         % (source or "the work folder", a["payload"])),
                "yes": "Run it", "no": "Do not run it"}
    return {"ok": a["status"] == "waiting", "row": a,
            "needs_confirmation": True,
            "text": "%s\n\nCreated %s. Yes does only this one thing; "
                    "nothing is sent, posted or listed by the farm."
                    % (a["detail"], a["created"]),
            "yes": "Yes", "no": "No"}


def reject_approval(farm, approval_id, reason=""):
    """Only a waiting decision can be rejected. An approved one can
    never silently become rejected with its old result still on it."""
    a = farm.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not a:
        return {"ok": False, "text": "That decision does not exist."}
    if a["status"] != "waiting":
        return dict(a, ok=False,
                    message="This is already %s, so it was not "
                            "changed." % a["status"],
                    text="This is already %s, so it was not changed."
                         % a["status"])
    farm.ex("UPDATE approvals SET status='rejected',result=?,decided=? "
            "WHERE id=?",
            (str(reason or "Rejected by you. Nothing was done."),
             now(), approval_id))
    return dict(farm.one("SELECT * FROM approvals WHERE id=?",
                         (approval_id,)), ok=True)


def approve(farm, approval_id, source, output_root, confirmed=False):
    """His click. Shell runs for real; outward stays his manual step."""
    a = farm.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not a:
        return {"ok": False, "text": "That decision does not exist."}
    if a["status"] != "waiting":
        return dict(a, ok=False,
                    message="This is already %s, so nothing was done "
                            "again." % a["status"],
                    text="This is already %s, so nothing was done "
                         "again." % a["status"])
    if a["kind"] == "shell" and not confirmed:
        return dict(a, ok=False, needs_confirmation=True,
                    confirmation=approval_confirmation(
                        farm, approval_id, source),
                    text="Nothing ran. Read the exact command and "
                         "confirm it first.")
    if farm.is_stopped():
        farm.ex("UPDATE approvals SET result=? WHERE id=?",
                ("Emergency Stop is on, so this was not approved or "
                 "run. It is still waiting.", approval_id))
        return farm.one("SELECT * FROM approvals WHERE id=?",
                        (approval_id,))
    if a["kind"] == "shell":
        p = subprocess.run(a["payload"], shell=True, cwd=str(source)
                           if Path(source).is_dir() else None,
                           capture_output=True, text=True, errors="replace",
                           timeout=300)
        result = "Exit %d\n%s%s" % (p.returncode, p.stdout[-4000:],
                                    p.stderr[-2000:])
        out = write(Path(output_root) / ("command-%d.txt" % approval_id),
                    a["payload"] + "\n\n" + result)
        result += "\nSaved to %s" % out
    elif a["kind"] == "destructive":
        target = Path(a["payload"])
        trash = Path(output_root) / "trash"
        trash.mkdir(parents=True, exist_ok=True)
        if target.exists():
            dest = trash / target.name
            number = 2
            while dest.exists():  # trash never overwrites trash
                dest = trash / ("%s-%d%s" % (target.stem, number,
                                             target.suffix))
                number += 1
            shutil.move(str(target), str(dest))
            result = ("Moved to %s. Reversible; nothing was deleted."
                      % dest)
        else:
            result = "That file was not there anymore."
    elif a["kind"] == "dreaming":
        result = farm.trading.apply_dream(a["payload"])
    else:
        listing = Path(a["payload"])
        if (listing / "approval.json").is_file():
            verified = verify_template_listing(listing)
            if not verified["ok"]:
                farm.ex(
                    "UPDATE approvals SET result=? WHERE id=?",
                    ("Not approved. The listing and zip do not prove "
                     "they are the same pack: %s. Build the pack and "
                     "listing again." % "; ".join(verified["errors"]),
                     approval_id))
                return farm.one("SELECT * FROM approvals WHERE id=?",
                                (approval_id,))
            manifest = verified["manifest"]
            result = ("Approved by you: %s version %s, %d "
                      "files, zip hashes checked against the listing. "
                      "The farm still does not list it: open %s and do "
                      "the storefront step yourself, then mark it on "
                      "the Money Board."
                      % (manifest.get("name") or "Template Pack",
                         manifest["version"], manifest["file_count"],
                         a["payload"]))
        else:
            result = ("Approved by you. The farm still does not send, "
                      "post or list it: open %s and do the outward step "
                      "yourself, then mark it on the Money Board."
                      % a["payload"])
    farm.ex("UPDATE approvals SET status='approved',result=?,decided=? "
            "WHERE id=?", (result, now(), approval_id))
    return farm.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
