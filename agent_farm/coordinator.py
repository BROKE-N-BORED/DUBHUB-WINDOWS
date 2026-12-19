"""DUBHUB's one coordinator and one visible hive.

This replaces, for everything the window shows, the four overlapping
organisations the 2026-12-16 audit found (old bases/drones/chats, the
21-lead swarm registry, the separate hidden hive, and pick-role labels).
The window should read the hive ONLY from here.

Shape: one coordinator -> a lead for each real process that exists in
this program -> a fundamental core crew that is always there ->
duplicate workers when a job is big enough to split.

Honesty rules built in:

- Work/file, template and records jobs are executed HERE. A worker row
  is written before that worker starts, the worker does a real part of
  the job (in parallel when the job splits), and the row is closed with
  what it actually produced. No rows are invented after the fact.
- Trading, coins, price gaps and learning run in the trading backend,
  not in this file. Their activity here is read from the backend's own
  check and trade rows and labelled as exactly that. This file never
  claims a crew of separate agents made a trade. Backend code that
  wants its cycle run as a real coordinator job can call
  ``run_backend_job`` and the workers will do that work for real.
- A question never trades, never starts file work and never writes a
  job. Emergency Stop blocks every new job. Destructive and
  outward-facing work is never done automatically. Nothing is sent,
  posted, published or sold from here, and no income is claimed.
- Deterministic code first: folder summaries, search, organising
  copies, duplicate finding, template packs, documents from the
  user's own words and trading reports all finish with no model at
  all. A local model is used only when the user has picked one;
  nothing is preselected silently.
"""
from .timeutil import local_datetime, stamp as _local_stamp, zone_abbrev
import csv
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import https_ctx
from .platform_layer import is_link
from .core import (classify_request, content_secret_hit,
                   is_secret_name, slug)

# The real processes in this program. No shell bases: a lead exists
# only where code that does that work exists.
LEADS = (
    ("trading", "Trading",
     "Kalshi and Polymarket checks and fake-money trades."),
    ("coins", "Coins", "Coin checks and fake-money coin trades."),
    ("price_gaps", "Price gaps",
     "Price-gap scans and fake-money gap trades."),
    ("work", "Work and files",
     "Real jobs on folders you pick: summaries, search, organising, "
     "documents and reports."),
    ("templates", "Templates",
     "Clean packs made from a folder you pick."),
    ("records", "Records",
     "The main Records Keeper and a keeper for every trade."),
    ("learning", "Learning",
     "What finished and skipped trades taught the program."),
)
LEAD_NAMES = {key: name for key, name, _ in LEADS}

# The fundamental crew, always present under every lead. For jobs run
# here each of these is a real step with its own worker row.
CORE_CREW = (
    ("intake", "Intake", "Reads the job and checks it can run safely."),
    ("worker", "Worker", "Does the actual work. Duplicates join when "
                          "the job is big enough to split."),
    ("checker", "Checker", "Checks the finished output is real."),
    ("records_keeper", "Records Keeper",
     "Writes down what was done, with no gaps."),
    ("reporter", "Reporter", "Brings the result back in plain words."),
)

# Backend lanes (lane_heartbeat / dynamic_picks names) per lead.
_BACKEND_LANES = {
    "trading": ("kalshi-15m", "kalshi-5m", "kalshi-longer",
                "kalshi-history", "polymarket", "kalshi",
                "shadow-kalshi"),
    "coins": ("coins",),
    "price_gaps": ("gaps", "price_gaps", "arbitrage"),
}
_LANE_PLAIN = {
    "kalshi-15m": "Kalshi 15-minute", "kalshi-5m": "Kalshi 5-minute",
    "kalshi-longer": "Kalshi longer markets",
    "kalshi-history": "Kalshi history", "polymarket": "Polymarket",
    "kalshi": "Kalshi", "shadow-kalshi": "Kalshi test picks",
    "coins": "Coins", "gaps": "Price gaps", "price_gaps": "Price gaps",
    "arbitrage": "Price gaps", "watcher": "Background watcher",
}

_TEXT_EXTS = {".txt", ".md", ".py", ".js", ".json", ".csv", ".html",
              ".css", ".toml", ".ini", ".cfg", ".yaml", ".yml", ".xml",
              ".sh", ".rpp", ".log", ".rst"}
_CATEGORIES = (
    ("Documents", {".txt", ".md", ".pdf", ".doc", ".docx", ".odt",
                   ".rtf", ".rst"}),
    ("Pictures", {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
                  ".bmp"}),
    ("Music and sound", {".wav", ".mp3", ".flac", ".aif", ".aiff",
                         ".ogg", ".m4a", ".mid", ".midi", ".als", ".alp",
                         ".flp", ".rpp", ".song", ".aup3", ".mmp"}),
    ("Video", {".mp4", ".mov", ".mkv", ".webm", ".avi"}),
    ("3D and design", {".blend", ".obj", ".stl", ".fbx", ".xcf",
                       ".psd", ".kra", ".svg"}),
    ("Code", {".py", ".js", ".html", ".css", ".json", ".toml", ".sh",
              ".gd", ".c", ".cpp", ".h"}),
    ("Data", {".csv", ".db", ".sqlite", ".xlsx", ".ods"}),
    ("Archives", {".zip", ".tar", ".gz", ".7z"}),
)
_MAX_TEXT = 262144          # read at most 256 KB of one file as text
_FILES_PER_WORKER = 8       # a job splits past this many files
_MAX_WORKERS = 4            # kind to an 8 GB computer

_DESTRUCTIVE = re.compile(
    r"\b(delete|erase|wipe|remove all|trash|shred|overwrite)\b", re.I)
_OUTWARD = re.compile(
    r"\b(send|email|publish|post|upload|list it|sell it|ship it|"
    r"push to|tweet|message)\b", re.I)


def _plain_time(ts):
    if not ts:
        return ""
    try:
        from .plain import format_time
        return format_time(float(ts), with_date=True)
    except (TypeError, ValueError, OSError):
        return ""


def _size_text(n):
    n = float(n or 0)
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%s %s" % (int(n) if unit == "bytes" else "%.1f" % n,
                              unit)
        n /= 1024.0


def _plain_symbol(symbol, lane=""):
    try:
        from .plain import plain_symbol
        text = plain_symbol(symbol)
    except Exception:
        text = str(symbol or "Trade")
    # Never show a raw market code or id as if it were words.
    if re.fullmatch(r"[A-Z0-9][A-Z0-9\-_]{9,}", text or ""):
        return _LANE_PLAIN.get(lane, "Market") + " trade"
    return text[:90]


def _clean_text(text, limit=240):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    text = re.sub(r"\bKX[A-Z0-9]{2,}(?:-[A-Z0-9.]+)*\b|\b[A-Z0-9]{6,}-[A-Z0-9\-]{4,}\b", "the market", text)
    return text[:limit]


class Coordinator:
    """The one coordinator the window talks to. See module docstring."""

    def __init__(self, farm):
        self.farm = farm
        with farm.lock:
            farm.db.executescript("""
CREATE TABLE IF NOT EXISTS coord_jobs(
  id INTEGER PRIMARY KEY, created REAL, started REAL, finished REAL,
  lead TEXT, kind TEXT, title TEXT, request TEXT, folder TEXT,
  status TEXT, result TEXT DEFAULT '', output_dir TEXT DEFAULT '',
  outputs_json TEXT DEFAULT '[]', needs TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS coord_workers(
  id INTEGER PRIMARY KEY, job_id INTEGER, lead TEXT, role TEXT,
  copy INTEGER DEFAULT 1, part TEXT DEFAULT '', status TEXT,
  started REAL, finished REAL, detail TEXT DEFAULT '');
""")
            farm.db.commit()

    # -- small database helpers (defensive: backend tables may move) --
    def _rows(self, sql, args=()):
        try:
            with self.farm.lock:
                return [dict(r) for r in self.farm.db.execute(sql, args)]
        except sqlite3.Error:
            return []

    def _count(self, sql, args=()):
        rows = self._rows(sql, args)
        return int(list(rows[0].values())[0] or 0) if rows else 0

    def _ex(self, sql, args=()):
        with self.farm.lock:
            cur = self.farm.db.execute(sql, args)
            self.farm.db.commit()
            return cur.lastrowid

    def stopped(self):
        return self.farm.get_setting("farm_stopped") == "1"

    # ------------------------------------------------------------- hive
    def hive(self):
        """The one visible hive.

        Returns {"coordinator": {...}, "leads": [ {key, name, does,
        status, status_text, last_activity, last_activity_text,
        working_now, crew: [{role, name, does, copies, last_did}],
        evidence} ]}. ``status`` is working / ready / stopped /
        waiting. Trading-side leads carry evidence saying their
        activity comes from the backend's own check and trade rows.
        """
        stopped = self.stopped()
        leads = []
        for key, name, does in LEADS:
            running = self._rows(
                "SELECT * FROM coord_jobs WHERE lead=? AND "
                "status='running' ORDER BY id DESC LIMIT 1", (key,))
            last_job = self._rows(
                "SELECT * FROM coord_jobs WHERE lead=? AND finished "
                "IS NOT NULL ORDER BY finished DESC LIMIT 1", (key,))
            last_ts, last_text, evidence = None, "", ""
            if last_job:
                last_ts = last_job[0]["finished"]
                last_text = last_job[0]["result"] or last_job[0]["title"]
            if key in _BACKEND_LANES:
                evidence = ("From the trading backend's own check and "
                            "trade rows. The crew stages run inside "
                            "that code, not as separate agents.")
                beats = [b for b in self._rows(
                    "SELECT * FROM lane_heartbeat")
                    if b["lane"] in _BACKEND_LANES[key]]
                for beat in beats:
                    if beat.get("last_check") and (
                            last_ts is None
                            or beat["last_check"] > last_ts):
                        last_ts = beat["last_check"]
                        last_text = "%s checked. %s" % (
                            _LANE_PLAIN.get(beat["lane"], beat["lane"]),
                            _clean_text(beat.get("detail"), 140))
            elif key == "learning":
                evidence = "From saved past results."
                last_text = self._learning_text()
            elif key == "records":
                evidence = "From the trade record book itself."
                if not last_text:
                    last_text = self.records_health()["text"]
            else:
                evidence = ("Jobs run here, worker by worker, and are "
                            "written down as they run.")
            copies = {}
            for w in self._rows(
                    "SELECT role, MAX(copy) c, MAX(finished) f FROM "
                    "coord_workers WHERE lead=? GROUP BY role", (key,)):
                copies[w["role"]] = w
            crew = []
            for role, cname, cdoes in CORE_CREW:
                seen = copies.get(role) or {}
                last = self._rows(
                    "SELECT detail FROM coord_workers WHERE lead=? AND "
                    "role=? AND detail<>'' ORDER BY id DESC LIMIT 1",
                    (key, role))
                crew.append({
                    "role": role, "name": cname, "does": cdoes,
                    "copies_used": int(seen.get("c") or 1),
                    "last_did": last[0]["detail"] if last else ""})
            if running:
                status, status_text = "working", running[0]["title"]
            elif stopped:
                status, status_text = "stopped", "Emergency Stop is on."
            elif last_ts or last_text:
                status, status_text = "ready", "Ready."
            else:
                status = "waiting"
                status_text = ("Nothing yet. It starts when there is "
                               "real work for it.")
            leads.append({
                "key": key, "name": name, "does": does,
                "status": status, "status_text": status_text,
                "working_now": bool(running),
                "last_activity": last_ts,
                "last_activity_text": _clean_text(last_text),
                "last_activity_when": _plain_time(last_ts),
                "crew": crew, "evidence": evidence})
        return {"coordinator": {
                    "name": "Coordinator",
                    "does": "You say what you want. It sends the job to "
                            "the right lead and brings the finished "
                            "work back.",
                    "stopped": stopped},
                "leads": leads}

    # ------------------------------------------------------------ model
    def model_status(self, base=None):
        """Local model, honestly. Nothing is preselected silently.

        {"available": [names], "chosen": name-or-"", "proposed":
        name-or-"", "text": plain words}. ``proposed`` is set only
        when exactly one model is installed and none is chosen yet, so
        the window can offer one plain click; the choice is still the
        user's and is remembered only after choose_model().
        """
        base = (base or self.farm.get_setting("ollama_base")
                or self.farm.get_setting("ollama_url")
                or "http://127.0.0.1:11434").rstrip("/")
        names = []
        try:
            with https_ctx.urlopen(base + "/api/tags",
                                        timeout=2) as r:
                data = json.loads(r.read().decode("utf-8"))
            names = sorted(m.get("name", "")
                           for m in data.get("models", [])
                           if m.get("name"))
        except Exception:
            names = []
        chosen = self.farm.get_setting("coord_model")
        if chosen and names and chosen not in names:
            chosen = ""
        proposed = names[0] if len(names) == 1 and not chosen else ""
        if chosen:
            text = "Local model in use: %s." % chosen
        elif proposed:
            text = ("One local model is installed: %s. Use it if you "
                    "want it; file work finishes without it." % proposed)
        elif names:
            text = ("%d local models installed, none picked. File work "
                    "finishes without one." % len(names))
        else:
            text = ("No local model answering. File work, packs, "
                    "search and reports still finish without one.")
        if not re.match(r"https?://(127\.0\.0\.1|localhost|\[::1\])"
                        r"(:|/|$)", base):
            text += (" Warning: this model address is not on this "
                     "computer, so words sent to it would leave "
                     "this computer.")
        return {"available": names, "chosen": chosen,
                "proposed": proposed, "text": text}

    def choose_model(self, name):
        self.farm.set_setting("coord_model", str(name or ""))
        return self.model_status()

    def _model_text(self, prompt):
        model = self.farm.get_setting("coord_model")
        if not model:
            return ""
        from .core import OllamaClient
        base = (self.farm.get_setting("ollama_base")
                or self.farm.get_setting("ollama_url")
                or "http://127.0.0.1:11434")
        return OllamaClient(base).chat(
            model,
            "Plain facts only. No invented numbers, prices, sales or "
            "people. No promised income. Say plainly when something "
            "is not known.",
            prompt)

    # ------------------------------------------------------------- jobs
    def submit_job(self, text, folder=None, output_dir=None,
                   background=False):
        """Give the coordinator a job in plain words.

        A question is answered, never run: returns {"kind": "answer",
        "text": ...}. A real job returns the job dict (see job()).
        With background=True the job runs on its own thread and the
        returned job may still be running; poll job(id).
        """
        text = str(text or "").strip()
        if not text:
            return {"kind": "answer",
                    "text": "Tell me what you want made or checked."}
        low = text.lower().strip(" .! ")
        if low in ("hello", "hi", "hey", "thanks", "thank you"):
            return {"kind": "answer", "text":
                    "Hello. Ask what the fake money or trades are "
                    "doing, or give me a real file job."}
        if classify_request(text) == "shell" or re.match(
                r"(run|execute)\b.*\b(command|shell|terminal)\b", low):
            return {"kind": "answer", "text":
                    "Nothing ran. DUBHUB does not run terminal "
                    "commands from chat."}
        if re.search(r"\b(kill|stop this trade|stop the trade|"
                     r"sell this trade)\b", low):
            return {"kind": "answer", "text":
                    "Nothing was sold from chat. Open Trades, tap "
                    "the exact trade, then Stop this trade so you "
                    "see what it could sell for first."}
        lane_off = re.search(
            r"\bturn (kalshi|coins|polymarket|price gaps?) "
            r"(off|on)\b", low)
        if lane_off:
            return {"kind": "answer", "text":
                    "Nothing changed from chat. Settings has the "
                    "on/off switch for %s, so the change is clear "
                    "before you make it." % lane_off.group(1).title()}
        if classify_request(text) == "read_only":
            return {"kind": "answer", "text": self.answer_question(text)}
        if self.stopped():
            return {"kind": "blocked", "status": "stopped",
                    "text": "Emergency Stop is on, so no new job was "
                            "started. Existing trades keep their plans."}
        lead, kind = self._route(text, folder)
        job_id = self._ex(
            "INSERT INTO coord_jobs(created,lead,kind,title,request,"
            "folder,status,output_dir) VALUES(?,?,?,?,?,?,?,?)",
            (time.time(), lead, kind, _clean_text(text, 90), text,
             str(folder or ""), "queued", str(output_dir or "")))
        if background:
            threading.Thread(target=self._run_job, args=(job_id,),
                             daemon=True).start()
            return self.job(job_id)
        self._run_job(job_id)
        return self.job(job_id)

    def _route(self, text, folder):
        low = text.lower()
        if _DESTRUCTIVE.search(low) or _OUTWARD.search(low):
            return "work", "needs_you"
        if re.search(r"\b(template|pack|zip)\b", low) and folder:
            return "templates", "template_pack"
        if re.search(r"\b(records?|record keeper|duplicate logs?|"
                     r"gaps in the records)\b", low) and not folder:
            return "records", "records_pass"
        if re.search(r"\b(trading|trades|coins|kalshi|polymarket|"
                     r"price gaps?)\b.*\b(report|summary)\b|"
                     r"\b(report|summary)\b.*\b(trading|trades|coins)\b",
                     low):
            return "work", "trading_report"
        if folder:
            if re.search(r"\b(organis|organiz|sort|tidy)", low):
                return "work", "organize"
            if re.search(r"\b(duplicate|copies of the same)", low):
                return "work", "duplicates"
            if re.search(r"\b(search|find|look for|grep)\b", low):
                return "work", "search"
            if re.search(r"\b(checklist|to-?do)\b", low):
                return "work", "checklist"
            if re.search(r"\b(make|write|draft)\b.*\b(document|"
                         r"draft|notes?)\b", low):
                return "work", "document"
            if re.search(r"\b(summar|report|inventory|catalog|list|"
                         r"what.s in)", low):
                return "work", "folder_report"
            return "work", "unknown"
        if re.search(r"\b(checklist|to-?do)\b", low):
            return "work", "checklist"
        if re.search(r"\b(document|write|draft|plan|notes?)\b", low):
            return "work", "document"
        return "work", "unknown"

    def job(self, job_id):
        rows = self._rows("SELECT * FROM coord_jobs WHERE id=?",
                          (job_id,))
        if not rows:
            return None
        return self._job_dict(rows[0])

    def jobs(self, limit=30):
        return [self._job_dict(r) for r in self._rows(
            "SELECT * FROM coord_jobs ORDER BY id DESC LIMIT ?",
            (int(limit),))]

    def _job_dict(self, r):
        workers = self._rows(
            "SELECT role,copy,part,status,detail FROM coord_workers "
            "WHERE job_id=? ORDER BY id", (r["id"],))
        names = {role: name for role, name, _ in CORE_CREW}
        for w in workers:
            w["name"] = names.get(w["role"], w["role"])
            if w["copy"] and w["copy"] > 1:
                w["name"] += " %d" % w["copy"]
        try:
            outputs = json.loads(r.get("outputs_json") or "[]")
        except ValueError:
            outputs = []
        return {"id": r["id"], "kind": r["kind"], "lead": r["lead"],
                "lead_name": LEAD_NAMES.get(r["lead"], r["lead"]),
                "title": r["title"], "request": r["request"],
                "folder": r["folder"], "status": r["status"],
                "result": r["result"], "needs": r["needs"],
                "output_dir": r["output_dir"], "outputs": outputs,
                "created": r["created"], "finished": r["finished"],
                "when": _plain_time(r["finished"] or r["created"]),
                "workers": workers,
                "worker_copies": max([w["copy"] or 1 for w in workers]
                                     or [1])}

    # -- job execution: the crew, doing the work, row before work -----
    def _worker(self, job_id, lead, role, copy=1, part=""):
        return self._ex(
            "INSERT INTO coord_workers(job_id,lead,role,copy,part,"
            "status,started) VALUES(?,?,?,?,?,'working',?)",
            (job_id, lead, role, copy, part, time.time()))

    def _close_worker(self, worker_id, detail, status="done"):
        self._ex("UPDATE coord_workers SET status=?,finished=?,"
                 "detail=? WHERE id=?",
                 (status, time.time(), _clean_text(detail, 300),
                  worker_id))

    def _run_job(self, job_id):
        r = self._rows("SELECT * FROM coord_jobs WHERE id=?", (job_id,))[0]
        lead, kind, text = r["lead"], r["kind"], r["request"]
        self._ex("UPDATE coord_jobs SET status='running',started=? "
                 "WHERE id=?", (time.time(), job_id))
        intake = self._worker(job_id, lead, "intake")
        try:
            if self.stopped():
                raise _NeedsYou("Emergency Stop came on before this "
                                "job started, so it did not run.")
            folder = Path(r["folder"]).expanduser() if r["folder"] else None
            if kind in ("template_pack", "organize", "duplicates",
                        "search", "folder_report",
                        "folder_report_unknown") or (
                            kind == "checklist" and folder):
                if not folder or not folder.is_dir():
                    raise _NeedsYou("Pick a real folder first, then "
                                    "give me the job again.")
            if kind == "needs_you":
                raise _NeedsYou(
                    "That job would delete something or send something "
                    "outward, so it was not done automatically. "
                    "Nothing was changed. Ask for the safe version "
                    "(a copy, a pack, or a draft file) and it will be "
                    "made here for you to check.")
            if kind == "unknown":
                raise _NeedsYou(
                    "I do not know how to do that one, so nothing "
                    "was made instead. I can do these for real: "
                    "summarise or search a folder you pick, organise "
                    "copies of it, find duplicates, make a clean pack, "
                    "make a document or checklist from your words, or "
                    "make a trading report.")
            if r["output_dir"]:
                base = Path(r["output_dir"]).expanduser()
                out = base / ("job-%d-%s" % (
                    job_id, slug(text, "job")[:40]))
                n = 2
                while out.exists():
                    out = base / ("job-%d-%s-%d" % (
                        job_id, slug(text, "job")[:40], n))
                    n += 1
            else:
                out = self._new_output_dir(text)
            if folder:
                src = folder.resolve()
                dst = out.resolve()
                if dst == src or src in dst.parents or dst in src.parents:
                    raise _NeedsYou(
                        "The output folder is inside the folder being "
                        "read, or the other way around. Pick a "
                        "separate output folder so the job cannot "
                        "read or overwrite itself.")
            out.mkdir(parents=True, exist_ok=False)
            self._close_worker(intake, "Job checked: %s%s." % (
                kind.replace("_", " "),
                ", folder %s" % folder.name if folder else ""))
            fn = getattr(self, "_do_" + kind)
            result, outputs = fn(job_id, lead, text, folder, out)
            checker = self._worker(job_id, lead, "checker")
            missing = [p for p in outputs if not Path(p).exists()
                       or (Path(p).is_file()
                           and Path(p).stat().st_size == 0)]
            if missing or not outputs:
                self._close_worker(checker, "Output missing or empty.",
                                   "failed")
                raise RuntimeError("The job did not produce a real "
                                   "output, so it is not called done.")
            self._close_worker(checker, "Checked %d output(s): all "
                               "there and not empty." % len(outputs))
            keeper = self._worker(job_id, lead, "records_keeper")
            self._ex("UPDATE coord_jobs SET output_dir=?,"
                     "outputs_json=? WHERE id=?",
                     (str(out), json.dumps([str(p) for p in outputs]),
                      job_id))
            self._close_worker(keeper, "Job and its outputs written "
                               "into the record.")
            reporter = self._worker(job_id, lead, "reporter")
            self._close_worker(reporter, result)
            self._ex("UPDATE coord_jobs SET status='done',finished=?,"
                     "result=? WHERE id=?",
                     (time.time(), result, job_id))
        except _NeedsYou as need:
            self._close_worker(intake, str(need), "needs_you")
            self._ex("UPDATE coord_jobs SET status='needs_you',"
                     "finished=?,needs=?,result=? WHERE id=?",
                     (time.time(), str(need), str(need), job_id))
        except Exception as error:      # honest failure, never fake done
            self._ex("UPDATE coord_jobs SET status='failed',finished=?,"
                     "result=? WHERE id=?",
                     (time.time(),
                      "This job failed: %s. Nothing was claimed done."
                      % _clean_text(error, 200), job_id))

    def _new_output_dir(self, text):
        base = Path(self.farm.data_dir) / "output"
        stamp = _local_stamp(pattern="%Y-%m-%d-%H%M%S")
        out = base / ("%s-%s" % (stamp, slug(text, "job")[:40]))
        n = 2
        while out.exists():
            out = base / ("%s-%s-%d" % (stamp, slug(text, "job")[:40], n))
            n += 1
        return out

    def run_backend_job(self, lead, title, work, parts=None):
        """Contract for the trading backend: run a real cycle as a
        coordinator job so its workers do the work and show in the
        same hive and activity feed.

        ``work`` is a callable, or ``parts`` is a list of
        (part_name, callable) run in parallel by duplicate workers.
        Returns the callable's result (or {part: result}). Raises
        RuntimeError when Emergency Stop is on; the backend keeps its
        own stop rules for existing trades.
        """
        if lead not in LEAD_NAMES:
            raise ValueError("Unknown lead: %s" % lead)
        if self.stopped():
            raise RuntimeError("Emergency Stop is on; no new job.")
        job_id = self._ex(
            "INSERT INTO coord_jobs(created,started,lead,kind,title,"
            "request,status) VALUES(?,?,?,?,?,?,'running')",
            (time.time(), time.time(), lead, "backend", title, title))
        intake = self._worker(job_id, lead, "intake")
        self._close_worker(intake, "Cycle checked and sent to %s."
                           % LEAD_NAMES[lead])
        try:
            if parts:
                result = self._parallel(
                    job_id, lead,
                    [(name, (lambda fn=fn: (fn(), ""))) for name, fn
                     in parts])
                result = {name: value for name, value in result}
                detail = "%s: %d part(s) done." % (title, len(parts))
            else:
                w = self._worker(job_id, lead, "worker")
                result = work()
                detail = _clean_text(
                    result.get("text") if isinstance(result, dict)
                    else title + " done.", 200)
                self._close_worker(w, detail)
            for role, note in (("checker", "Cycle finished without an "
                                           "error."),
                               ("records_keeper", "Cycle written into "
                                                  "the record."),
                               ("reporter", detail)):
                self._close_worker(self._worker(job_id, lead, role), note)
            self._ex("UPDATE coord_jobs SET status='done',finished=?,"
                     "result=? WHERE id=?", (time.time(), detail, job_id))
            return result
        except Exception as error:
            self._ex("UPDATE coord_jobs SET status='failed',finished=?,"
                     "result=? WHERE id=?",
                     (time.time(), "%s failed: %s" % (
                         title, _clean_text(error, 160)), job_id))
            raise

    def _parallel(self, job_id, lead, parts):
        """Run [(part_name, fn)] with one worker row each, written
        before the work. fn returns (value, detail)."""
        def run(index_name_fn):
            index, (name, fn) = index_name_fn
            w = self._worker(job_id, lead, "worker", copy=index + 1,
                             part=name)
            try:
                value, detail = fn()
            except Exception as error:
                self._close_worker(w, "%s failed: %s" % (
                    name, _clean_text(error, 140)), "failed")
                raise
            self._close_worker(w, detail or "%s done." % name)
            return name, value
        if len(parts) == 1:
            return [run((0, parts[0]))]
        with ThreadPoolExecutor(min(_MAX_WORKERS, len(parts))) as pool:
            return list(pool.map(run, enumerate(parts)))

    # ------------------------------------------------------- file work
    def _scan_full(self, folder):
        """Real files only, bounded. Secret-shaped content is kept
        out by name only; its words are never copied or shown."""
        found, withheld, total = [], [], 0
        root_resolved = Path(folder).resolve()
        for root, dirs, names in os.walk(folder):
            dirs[:] = sorted(d for d in dirs
                             if not d.startswith(".")
                             and d != "__pycache__"
                             and not is_secret_name(d)
                             and not is_link(Path(root, d)))
            for name in sorted(names):
                path = Path(root, name)
                rel = str(path.relative_to(folder))
                if (name.startswith(".") or is_secret_name(name)
                        or is_link(path) or not path.is_file()
                        or root_resolved not in path.resolve().parents
                        or content_secret_hit(path)):
                    withheld.append(rel)
                    continue
                total += path.stat().st_size
                found.append(path)
                if len(found) > 5000 or total > 2 * 1024 ** 3:
                    raise _NeedsYou(
                        "That folder is too big for one safe job "
                        "(more than 5,000 files or 2 GB). Pick a "
                        "smaller folder; nothing was copied.")
        return found, withheld

    def _scan(self, folder):
        found, withheld = self._scan_full(folder)
        return found, len(withheld)

    @staticmethod
    def _safe_copy(folder, path, dest):
        root = Path(folder).resolve()
        real = Path(path).resolve()
        if (is_link(path) or root not in real.parents
                or is_secret_name(Path(path).name)
                or content_secret_hit(path)):
            raise RuntimeError(
                "A file changed into a link, left the picked folder, "
                "or looked secret-shaped, so it was not copied.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(real, dest)

    def _chunks(self, files):
        if not files:
            return [[]]
        n = min(_MAX_WORKERS,
                max(1, math.ceil(len(files) / _FILES_PER_WORKER)))
        size = math.ceil(len(files) / n)
        return [files[i:i + size] for i in range(0, len(files), size)]

    @staticmethod
    def _read_text(path):
        try:
            with open(path, "rb") as fh:
                return fh.read(_MAX_TEXT).decode("utf-8", "replace")
        except OSError:
            return ""

    @staticmethod
    def _sha256(path):
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()

    def _describe(self, folder, path):
        stat = path.stat()
        row = {"path": str(path.relative_to(folder)),
               "name": path.name, "kind": path.suffix.lower() or "(none)",
               "bytes": stat.st_size,
               "changed": _plain_time(stat.st_mtime), "about": ""}
        if path.suffix.lower() in _TEXT_EXTS:
            body = self._read_text(path)
            lines = [ln.strip(" #\t") for ln in body.splitlines()
                     if ln.strip()]
            row["about"] = _clean_text(" — ".join(lines[:2]), 180) \
                if lines else ""
            row["words"] = len(body.split())
        return row

    def _do_folder_report(self, job_id, lead, text, folder, out,
                          unknown=False):
        files, withheld = self._scan_full(folder)
        skipped = len(withheld)
        if not files:
            raise _NeedsYou("No usable files in %s (hidden and "
                            "secret-shaped files are left alone)."
                            % folder.name)
        parts = []
        for i, chunk in enumerate(self._chunks(files)):
            parts.append(("Part %d: %d files" % (i + 1, len(chunk)),
                          (lambda c=chunk: (
                              [self._describe(folder, p) for p in c],
                              "Read %d file(s)." % len(c)))))
        rows = [r for _, got in self._parallel(job_id, lead, parts)
                for r in got]
        rows.sort(key=lambda r: r["path"].lower())
        kinds = {}
        for r in rows:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        lines = ["# %s" % folder.name, "",
                 "%d files, %s in all. %s" % (
                     len(rows), _size_text(sum(r["bytes"] for r in rows)),
                     " ".join("%s %s." % (n, k) for k, n in
                              sorted(kinds.items()))),
                 ""]
        if skipped:
            lines += ["%d hidden or secret-shaped file(s) were "
                      "left alone: %s." % (
                          skipped, ", ".join(withheld[:30])), ""]
        if unknown:
            lines += ["Note: the exact job was not one I know, so this "
                      "real report of the folder was made instead of "
                      "pretending. Ask for a summary, search, "
                      "organised copies, duplicates or a pack and it "
                      "will be done exactly.", ""]
        for r in rows:
            lines.append("- **%s** (%s, changed %s)%s" % (
                r["path"], _size_text(r["bytes"]), r["changed"],
                " — " + r["about"] if r["about"] else ""))
        report = out / "folder-report.md"
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
        inventory = out / "inventory.csv"
        with open(inventory, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["file", "kind", "bytes", "changed", "about"])
            for r in rows:
                w.writerow([r["path"], r["kind"], r["bytes"],
                            r["changed"], r["about"]])
        return ("Report on %s done: %d files read and listed, with an "
                "inventory file." % (folder.name, len(rows)),
                [report, inventory])

    def _do_folder_report_unknown(self, *args):
        return self._do_folder_report(*args, unknown=True)

    def _do_search(self, job_id, lead, text, folder, out):
        quoted = re.search(r"[\"'“](.+?)[\"'”]", text)
        after = re.search(r"\b(?:for|find)\s+(.+?)(?:\s+in\b.*)?$",
                          text, re.I)
        term = (quoted.group(1) if quoted
                else after.group(1).strip() if after else "")
        term = re.sub(r"\b(in|the|folder|files?)\b.*$", "", term,
                      flags=re.I).strip() if not quoted else term
        if not term:
            raise _NeedsYou("Tell me the word to search for, like: "
                            "search for \"invoice\" in this folder.")
        files, _ = self._scan(folder)
        texts = [p for p in files if p.suffix.lower() in _TEXT_EXTS]

        def hunt(chunk):
            hits = []
            for path in chunk:
                with open(path, encoding="utf-8",
                          errors="replace") as fh:
                 for n, line in enumerate(fh, 1):
                    if term.lower() in line.lower():
                        hits.append((str(path.relative_to(folder)), n,
                                     _clean_text(line, 180)))
            return hits, "Searched %d file(s), %d hit(s)." % (
                len(chunk), len(hits))
        parts = [("Part %d: %d files" % (i + 1, len(c)),
                  (lambda c=c: hunt(c)))
                 for i, c in enumerate(self._chunks(texts))]
        hits = [h for _, got in self._parallel(job_id, lead, parts)
                for h in got]
        name_hits = [str(p.relative_to(folder)) for p in files
                     if term.lower() in p.name.lower()]
        lines = ["# Search for \"%s\" in %s" % (term, folder.name), "",
                 "%d line(s) in %d text files searched; %d file "
                 "name(s) match." % (len(hits), len(texts),
                                     len(name_hits)), ""]
        lines += ["- %s, line %d: %s" % h for h in sorted(hits)]
        lines += ["", "File names:"] + ["- %s" % n for n in name_hits] \
            if name_hits else []
        result = out / "search-results.md"
        result.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return ("Searched %s for \"%s\": %d line(s) and %d file "
                "name(s) found." % (folder.name, term, len(hits),
                                    len(name_hits)), [result])

    def _do_organize(self, job_id, lead, text, folder, out):
        files, skipped = self._scan(folder)
        if not files:
            raise _NeedsYou("No usable files in %s." % folder.name)
        root = out / "organised"

        def copy_chunk(chunk):
            done = []
            for path in chunk:
                cat = next((name for name, exts in _CATEGORIES
                            if path.suffix.lower() in exts), "Other")
                dest_dir = root / cat
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest, n = dest_dir / path.name, 2
                while dest.exists():
                    dest = dest_dir / ("%s (%d)%s" % (
                        path.stem, n, path.suffix))
                    n += 1
                self._safe_copy(folder, path, dest)
                done.append((str(path.relative_to(folder)),
                             str(dest.relative_to(root))))
            return done, "Copied %d file(s) into place." % len(done)
        # Copies only, originals untouched; chunks may race on a name,
        # so organising runs its parts one at a time under one worker
        # per part only when names are unique.
        names = [p.name.lower() for p in files]
        chunks = self._chunks(files) if len(set(names)) == len(names) \
            else [files]
        parts = [("Part %d: %d files" % (i + 1, len(c)),
                  (lambda c=c: copy_chunk(c)))
                 for i, c in enumerate(chunks)]
        moved = [m for _, got in self._parallel(job_id, lead, parts)
                 for m in got]
        note = out / "what-was-done.md"
        note.write_text(
            "# Organised copy of %s\n\n%d files copied into folders by "
            "kind. Your originals were not moved, renamed or deleted."
            "%s\n\n%s\n" % (
                folder.name, len(moved),
                " %d hidden or secret-named file(s) left alone."
                % skipped if skipped else "",
                "\n".join("- %s -> %s" % m for m in sorted(moved))),
            encoding="utf-8")
        return ("Organised copy of %s done: %d files copied by kind. "
                "Originals untouched." % (folder.name, len(moved)),
                [root, note])

    def _do_duplicates(self, job_id, lead, text, folder, out):
        files, _ = self._scan(folder)
        by_size = {}
        for p in files:
            by_size.setdefault(p.stat().st_size, []).append(p)
        candidates = [p for group in by_size.values() if len(group) > 1
                      for p in group]

        def hash_chunk(chunk):
            return ([(self._sha256(p), str(p.relative_to(folder)),
                      p.stat().st_size) for p in chunk],
                    "Checked %d file(s) by content." % len(chunk))
        parts = [("Part %d: %d files" % (i + 1, len(c)),
                  (lambda c=c: hash_chunk(c)))
                 for i, c in enumerate(self._chunks(candidates))]
        groups = {}
        for _, got in self._parallel(job_id, lead, parts):
            for digest, rel, size in got:
                groups.setdefault(digest, []).append((rel, size))
        dupes = [sorted(g) for g in groups.values() if len(g) > 1]
        wasted = sum(g[0][1] * (len(g) - 1) for g in dupes)
        lines = ["# Duplicates in %s" % folder.name, "",
                 "%d files checked by content. %d set(s) of exact "
                 "duplicates, %s in extra copies. Nothing was "
                 "deleted." % (len(files), len(dupes),
                               _size_text(wasted)), ""]
        for group in dupes:
            lines += ["- " + "  =  ".join(rel for rel, _ in group)]
        result = out / "duplicates.md"
        result.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return ("Duplicates in %s: %d set(s) found, %s in extra "
                "copies. Nothing deleted." % (folder.name, len(dupes),
                                              _size_text(wasted)),
                [result])

    def _do_template_pack(self, job_id, lead, text, folder, out):
        files, withheld = self._scan_full(folder)
        skipped = len(withheld)
        if not files:
            raise _NeedsYou("No usable files in %s, so no pack was "
                            "faked." % folder.name)
        pack = out / (slug(folder.name, "pack") + "-pack")
        content = pack / "files"

        def copy_chunk(chunk):
            done = []
            for path in chunk:
                rel = path.relative_to(folder)
                dest = content / rel
                self._safe_copy(folder, path, dest)
                done.append({"file": str(rel),
                             "bytes": path.stat().st_size,
                             "sha256": self._sha256(dest)})
            return done, "Packed and hashed %d file(s)." % len(done)
        parts = [("Part %d: %d files" % (i + 1, len(c)),
                  (lambda c=c: copy_chunk(c)))
                 for i, c in enumerate(self._chunks(files))]
        manifest = sorted(
            (m for _, got in self._parallel(job_id, lead, parts)
             for m in got), key=lambda m: m["file"].lower())
        (pack / "MANIFEST.json").write_text(
            json.dumps({"pack": folder.name,
                        "made": local_datetime().strftime("%Y-%m-%d %H:%M")
                        + " " + zone_abbrev(),
                        "files": manifest}, indent=2), encoding="utf-8")
        (pack / "README.md").write_text(
            "# %s\n\n%d files, %s.\n\n%s\n" % (
                folder.name, len(manifest),
                _size_text(sum(m["bytes"] for m in manifest)),
                "\n".join("- %s (%s)" % (m["file"],
                                         _size_text(m["bytes"]))
                          for m in manifest)), encoding="utf-8")
        archive = out / (pack.name + ".zip")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(pack.rglob("*")):
                if path.is_file():
                    zf.write(path, str(Path(pack.name)
                                       / path.relative_to(pack)))
        with zipfile.ZipFile(archive) as zf:
            bad = zf.testzip()
            count = len(zf.namelist())
        if bad or count != len(manifest) + 2:
            raise RuntimeError("The pack zip did not check out, so it "
                               "is not called done.")
        return ("Clean pack of %s done: %d files, a contents list with "
                "checksums, and a checked zip.%s Nothing was uploaded "
                "or listed anywhere." % (
                    folder.name, len(manifest),
                    " %d hidden or secret-shaped file(s) kept "
                    "out: %s." % (skipped, ", ".join(withheld[:20]))
                    if skipped else ""),
                [archive, pack / "README.md", pack / "MANIFEST.json"])

    def _do_checklist(self, job_id, lead, text, folder, out):
        w = self._worker(job_id, lead, "worker")
        if folder:
            files, _ = self._scan(folder)
            items = ["Check %s" % p.relative_to(folder) for p in files]
            title = "Checklist for %s" % folder.name
        else:
            body = re.split(r"[:\n]", text, maxsplit=1)
            rest = body[1] if len(body) > 1 else text
            items = [i.strip(" .") for i in re.split(r"[,;]|\band\b",
                                                     rest)
                     if len(i.strip()) > 2]
            title = "Checklist"
        if not items:
            raise _NeedsYou("Give me the items after a colon, like: "
                            "make a checklist: mix, master, export.")
        path = out / "checklist.md"
        path.write_text("# %s\n\n%s\n" % (
            title, "\n".join("- [ ] %s" % i for i in items)),
            encoding="utf-8")
        self._close_worker(w, "Wrote %d checklist item(s)." % len(items))
        return "Checklist done: %d items." % len(items), [path]

    def _do_document(self, job_id, lead, text, folder, out):
        w = self._worker(job_id, lead, "worker")
        model = ""
        try:
            model = self._model_text(
                "Write the document asked for. Use only what is in the "
                "request; mark anything not known as not known.\n\n"
                + text)
        except Exception:
            model = ""
        if model:
            body, how = model, "written by your picked local model"
        else:
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+",
                                                     text) if s.strip()]
            body = "\n\n".join(sentences)
            how = ("your own words, cleaned up; no local model is "
                   "picked, so nothing was invented")
        path = out / "document.md"
        path.write_text("# Document\n\n%s\n" % body, encoding="utf-8")
        self._close_worker(w, "Document %s." % how)
        return "Document done (%s)." % how, [path]

    def _do_unknown(self, job_id, lead, text, folder, out):
        # Only reached with a picked local model.
        w = self._worker(job_id, lead, "worker")
        answer = self._model_text(text)
        if not answer:
            raise _NeedsYou("Your local model did not answer, so "
                            "nothing was faked.")
        path = out / "result.md"
        path.write_text("# %s\n\n%s\n" % (_clean_text(text, 90), answer),
                        encoding="utf-8")
        self._close_worker(w, "Local model did the writing; saved as a "
                              "file to check.")
        return ("Done by your picked local model and saved as a file "
                "for you to check.", [path])

    def _do_trading_report(self, job_id, lead, text, folder, out):
        w = self._worker(job_id, lead, "worker")
        body = self._trading_text()
        path = out / "trading-report.md"
        path.write_text("# Trading report\n\n%s\n\n## Latest activity\n\n"
                        "%s\n" % (body, "\n".join(
                            "- %s %s" % (a["when"], a["text"])
                            for a in self.activity(25))),
                        encoding="utf-8")
        self._close_worker(w, "Report built from saved checks and trades.")
        return "Trading report done, from saved checks and trades.", [path]

    def _do_records_pass(self, job_id, lead, text, folder, out):
        w = self._worker(job_id, lead, "worker")
        health = self.records_health()
        path = out / "records-report.md"
        path.write_text("# Records\n\n%s\n" % health["text"],
                        encoding="utf-8")
        self._close_worker(w, health["text"])
        return health["text"], [path]

    # -------------------------------------------------------- questions
    def _learning_text(self):
        closed = self._count(
            "SELECT COUNT(*) FROM learning_outcomes WHERE state='closed'")
        active = self._rows(
            "SELECT kind,size_factor,extra_edge,train_n,oos_n,reason "
            "FROM learning_adjustments WHERE status='active' "
            "AND (COALESCE(extra_edge,0)<>0 OR "
            "COALESCE(size_factor,1)<>1 OR kind LIKE '%bench%') "
            "ORDER BY id DESC")
        if not active:
            return ("Learning has not changed a trade setting yet. "
                    "%d separate past result(s) are saved; rejected, "
                    "old and no-change ideas do not count." % closed)
        bits = []
        for r in active[:6]:
            if "bench" in str(r.get("kind") or ""):
                bits.append("one kind of pick is benched")
            elif r.get("extra_edge"):
                bits.append("one kind of pick needs a deal about "
                            "%.1f cents better"
                            % (100 * float(r["extra_edge"])))
            elif r.get("size_factor") is not None:
                bits.append("one kind of pick uses %.0f%% of the "
                            "usual amount"
                            % (100 * float(r["size_factor"])))
        return ("Learning changed this: " + "; ".join(bits)
                + ". Each change was checked on later results. "
                "%d separate past result(s) are saved." % closed)

    def _lane_text(self, wanted):
        beats = {r["lane"]: r for r in self._rows(
            "SELECT * FROM lane_heartbeat")}
        keys = {"kalshi": ("kalshi-15m", "kalshi-5m",
                            "kalshi-longer", "kalshi-history"),
                "coins": ("coins",), "polymarket": ("polymarket",),
                "price gaps": ("gaps",)}[wanted]
        lines = []
        for key in keys:
            b = beats.get(key)
            if not b or not b.get("last_check"):
                lines.append("%s has not checked yet."
                             % _LANE_PLAIN.get(key, key))
            else:
                lines.append("%s last checked %s. %s" % (
                    _LANE_PLAIN.get(key, key),
                    _plain_time(b["last_check"]),
                    _clean_text(b.get("detail"), 180)))
        return "\n".join(lines)

    def answer_question(self, text):
        """Read-only, always. Never trades, never starts work."""
        low = str(text or "").lower()
        if low.strip(" .!?") in ("hello", "hi", "hey"):
            return ("Hello. Ask what the fake money or trades are "
                    "doing, or give me a real file job.")
        if "daily report" in low or re.search(
                r"\b(today|yesterday).*(report|happened)\b", low):
            from .daily_report import daily_report
            return daily_report(self.farm)["text"]
        if re.search(r"\b(learn|dream)", low):
            return self._learning_text()
        if re.search(r"\b(record|keeper)\b", low):
            return self.records_health()["text"]
        if re.search(r"\b(set aside|set-aside|vault|sweeps?)\b", low):
            return self._vault_text()
        for lane in ("polymarket", "price gaps", "kalshi", "coins"):
            if lane in low and re.search(
                    r"\b(doing|working|status|checked|broken|paused)\b",
                    low):
                return self._lane_text(lane)
        if re.search(r"\b(open|holding|bought|waiting)\b", low) \
                and "trade" in low:
            truth = self.farm.trading.picks.money_truth()
            rows = truth.get("trades") or []
            if not rows:
                return "No trade is open and none is waiting to buy."
            lines = []
            for t in rows:
                name = _plain_symbol(t.get("symbol"), t.get("lane"))
                if not t.get("bought"):
                    lines.append("%s is waiting to buy — $0 bought, "
                                 "$%.2f set aside for it."
                                 % (name, t.get("waiting") or 0))
                else:
                    lines.append(
                        "%s is open: $%.2f bought, carried at $%.2f. %s"
                        % (name, t["bought"], t.get("worth") or 0,
                           _clean_text(t.get("valuation_note"), 160)))
            return "\n".join(lines)
        if re.search(r"\b(why.*los|lost|finished|win|profit|made)\b",
                     low):
            rows = self._rows(
                "SELECT * FROM dynamic_picks WHERE state='settled' "
                "ORDER BY COALESCE(outcome_ts,created) DESC LIMIT 8")
            truth = self.farm.trading.picks.money_truth()
            if not rows:
                return "No fake trade has finished yet."
            lines = ["Finished trades are $%+.2f after fees. "
                     "Newest first:" % (truth.get("realized") or 0)]
            for r in rows:
                lines.append("- %s $%+.2f. %s" % (
                    _plain_symbol(r.get("symbol"), r.get("lane")),
                    r.get("pnl") or 0,
                    _clean_text(r.get("reason"), 150)))
            return "\n".join(lines)
        if re.search(r"\b(trad|coin|kalshi|polymarket|money|fake|"
                     r"price gap|pick|bought|sold|worth|cash)", low):
            return self._trading_text()
        if re.search(r"\b(job|work|done|hive|crew|lead|working)\b", low):
            feed = self.activity(6)
            if not feed:
                return ("No jobs or checks on record yet. Give me a job "
                        "or start the fake money and it will show here.")
            return "Latest work:\n" + "\n".join(
                "- %s %s" % (a["when"], a["text"]) for a in feed)
        if re.search(r"\b(model|ollama)\b", low):
            return self.model_status()["text"]
        return ("I can answer from the real record about money, open "
                "and finished trades, each lane, today, records and "
                "learning, and I can do real file work: summarise or "
                "search a folder, organise copies, find duplicates, "
                "make a clean pack, a document or a checklist.")

    def _vault_text(self):
        """Set-aside questions answered from the vault record
        itself: sweeps on/off, the percent, where the percent
        came from, and the dollars locked.  Read-only; changing
        it is a settings job, never something an answer does."""
        from .money import vault_status
        try:
            status = vault_status(self.farm)
        except Exception:
            status = {}
        if not status:
            return ("The set-aside record could not be read just "
                    "now. Nothing was changed.")
        locked = status["locked_dollars"]
        return (f"{status['plain']} ${locked:,.2f} is set aside "
                "right now, and it stays set aside. To change it, "
                "say 'set aside 10%', 'pause set aside' or "
                "'unpause set aside'.")

    def _trading_text(self):
        lines = []
        try:
            truth = self.farm.trading.picks.money_truth()
        except Exception:
            truth = {}
        if truth.get("allowance") is not None:
            lines.append(
                "Fake money: put in $%.2f, worth now $%.2f = "
                "$%.2f cash free + $%.2f waiting to buy + $%.2f "
                "in trades, still yours + $%.2f set aside from "
                "wins. Finished $%+.2f, fees actually paid $%.2f."
                % (truth["allowance"], truth.get("worth") or 0,
                   truth.get("cash") or 0, truth.get("waiting") or 0,
                   truth.get("in_trades") or 0,
                   truth.get("vault") or 0,
                   truth.get("realized") or 0, truth.get("fees") or 0))
        else:
            lines.append("Fake money has not been started yet.")
        states = {r["state"]: r["n"] for r in self._rows(
            "SELECT state, COUNT(*) n FROM dynamic_picks GROUP BY state")}
        open_n = sum(1 for t in truth.get("trades") or []
                     if t.get("bought"))
        waiting_n = sum(1 for t in truth.get("trades") or []
                        if not t.get("bought"))
        lines.append("Trades: %d open, %d waiting to buy, %d "
                     "finished. %d checks were passed on and %d "
                     "approved trades never filled." % (
                         open_n, waiting_n, truth.get("finished_count",
                                              states.get("settled", 0)),
                         states.get("refused", 0),
                         states.get("no_fill", 0)))
        for beat in self._rows("SELECT * FROM lane_heartbeat ORDER BY "
                               "last_check DESC"):
            if beat["lane"] == "watcher":
                continue
            lines.append("%s: last checked %s. %s" % (
                _LANE_PLAIN.get(beat["lane"], beat["lane"]),
                _plain_time(beat.get("last_check")) or "never",
                _clean_text(beat.get("detail"), 70)))
        return "\n".join(lines)

    # --------------------------------------------------------- activity
    def activity(self, limit=40):
        """One feed: real backend checks and trades plus coordinator
        jobs. [{ts, when, lead, lead_name, kind, text, job_id}],
        newest first, plain words, no raw ids in the text."""
        items = []
        for r in self._rows("SELECT * FROM coord_jobs ORDER BY id DESC "
                            "LIMIT ?", (int(limit),)):
            items.append({
                "ts": r["finished"] or r["created"], "lead": r["lead"],
                "kind": "job", "job_id": r["id"],
                "text": _clean_text(r["result"] or r["title"], 200)})
        lane_lead = {lane: lead for lead, lanes in _BACKEND_LANES.items()
                     for lane in lanes}
        for beat in self._rows("SELECT * FROM lane_heartbeat"):
            if not beat.get("last_check") or beat["lane"] == "watcher":
                continue
            items.append({
                "ts": beat["last_check"],
                "lead": lane_lead.get(beat["lane"], "trading"),
                "kind": "check", "job_id": None,
                "text": "%s checked. %s" % (
                    _LANE_PLAIN.get(beat["lane"], beat["lane"]),
                    _clean_text(beat.get("detail"), 150))})
        for r in self._rows(
                "SELECT * FROM dynamic_picks WHERE state IN "
                "('open','pending','settled') ORDER BY id DESC LIMIT ?",
                (int(limit),)):
            name = _plain_symbol(r.get("symbol"), r.get("lane"))
            if r["state"] == "settled":
                text = "%s finished: $%+.2f after fees." % (
                    name, r.get("pnl") or 0)
                ts = r.get("outcome_ts") or r.get("created")
            else:
                text = "%s: $%.2f of fake money in, plan watching it." \
                    % (name, r.get("dollars") or 0)
                ts = r.get("fill_ts") or r.get("created")
            items.append({"ts": ts,
                          "lead": lane_lead.get(r.get("lane"), "trading"),
                          "kind": "trade", "job_id": None, "text": text})
        refused = self._rows(
            "SELECT COUNT(*) n, MAX(created) ts FROM dynamic_picks "
            "WHERE state='refused'")
        if refused and refused[0]["n"]:
            items.append({"ts": refused[0]["ts"], "lead": "trading",
                          "kind": "check", "job_id": None,
                          "text": "%d checks passed on so far — a check is "
                                  "not a trade." % refused[0]["n"]})
        for r in self._rows("SELECT * FROM arb_trades ORDER BY id DESC "
                            "LIMIT 10"):
            items.append({"ts": r.get("ts"), "lead": "price_gaps",
                          "kind": "trade", "job_id": None,
                          "text": "Price gap trade on %s: $%+.2f after "
                                  "fees." % (_plain_symbol(
                                      r.get("product")),
                                      r.get("net_after_fees") or 0)})
        items = [i for i in items if i["ts"]]
        items.sort(key=lambda i: i["ts"], reverse=True)
        for i in items:
            i["when"] = _plain_time(i["ts"])
            i["lead_name"] = LEAD_NAMES.get(i["lead"], i["lead"])
        return items[:int(limit)]

    # ---------------------------------------------------------- records
    def records_health(self):
        """Trade records, including the saved gaps and dirty queue."""
        entries = self._count("SELECT COUNT(*) FROM trade_records")
        keepers = self._count("SELECT COUNT(*) FROM trade_keepers")
        trades = self._count("SELECT COUNT(*) FROM dynamic_picks")
        dupes = self._count(
            "SELECT COUNT(*) FROM (SELECT content_hash FROM "
            "trade_records WHERE content_hash IS NOT NULL AND "
            "content_hash<>'' GROUP BY pick_id, content_hash "
            "HAVING COUNT(*)>1)")
        without = self._count(
            "SELECT COUNT(*) FROM dynamic_picks p WHERE NOT EXISTS "
            "(SELECT 1 FROM trade_keepers k WHERE k.pick_id=p.id)")
        gap_ids = set()
        for table in ("trade_keepers", "trade_record_index"):
            for r in self._rows(
                    "SELECT pick_id,gaps_json FROM %s" % table):
                try:
                    gaps = json.loads(r.get("gaps_json") or "[]")
                except Exception:
                    gaps = ["unreadable"]
                if gaps:
                    gap_ids.add(r["pick_id"])
        for r in self._rows(
                "SELECT pick_id, COUNT(*) n, MAX(seq) m, MIN(seq) lo "
                "FROM trade_records GROUP BY pick_id"):
            if r["m"] is not None and r["m"] - (r["lo"] or 0) + 1 != r["n"]:
                gap_ids.add(r["pick_id"])
        dirty = self._count("SELECT COUNT(*) FROM trade_record_dirty")
        contaminated = self._count(
            "SELECT COUNT(DISTINCT p.id) FROM dynamic_picks p "
            "JOIN trade_records r ON r.pick_id=p.id WHERE "
            "p.lane<>'coins' AND (lower(COALESCE(r.summary,'')) "
            "LIKE '%coin campaign%' OR lower(COALESCE(r.kind,'')) "
            "LIKE '%campaign%')")
        gaps = len(gap_ids)
        if gaps or dirty or without or contaminated:
            text = ("Trade records need repair: %d trade(s) have a "
                    "missing piece, %d are waiting to be rebuilt, "
                    "%d have no record yet, and %d old record(s) "
                    "mixed in the wrong lane. Nothing is called "
                    "complete until those are fixed."
                    % (gaps, dirty, without, contaminated))
        else:
            text = ("Trade records are complete for %d checked "
                    "trade(s). Real history is never deleted." % trades)
        return {"entries": entries, "trades": trades,
                "keepers": keepers, "duplicate_sets": dupes,
                "trades_with_gaps": gaps, "dirty": dirty,
                "contaminated": contaminated,
                "trades_without_keeper": without, "text": text}

    def trade_stories(self, limit=50):
        """Trades a person can open: [{pick_id, name, state, text,
        when}]. pick_id is for the window's click, not for display."""
        out = []
        for r in self._rows("SELECT * FROM dynamic_picks WHERE state "
                            "IN ('open','pending','settled') ORDER BY "
                            "id DESC LIMIT ?", (int(limit),)):
            name = _plain_symbol(r.get("symbol"), r.get("lane"))
            out.append({
                "pick_id": r["id"], "name": name, "state": r["state"],
                "when": _plain_time(r.get("outcome_ts")
                                    or r.get("created")),
                "text": ("%s — finished $%+.2f" % (name, r.get("pnl") or 0)
                         if r["state"] == "settled" else
                         "%s — $%.2f in, still open" % (
                             name, r.get("dollars") or 0))})
        return out

    def trade_story(self, pick_id):
        """One trade's full story from its own Records Keeper."""
        rows = self._rows("SELECT * FROM dynamic_picks WHERE id=?",
                          (pick_id,))
        if not rows:
            return None
        r = rows[0]
        name = _plain_symbol(r.get("symbol"), r.get("lane"))
        lines = ["%s, %s." % (name, _LANE_PLAIN.get(r.get("lane"),
                                                    "Trading"))]
        if r.get("reason"):
            lines.append("Why: " + _clean_text(r["reason"], 300))
        if r.get("dollars"):
            lines.append("Fake money in: $%.2f. Fees: $%.2f." % (
                r["dollars"], (r.get("fee") or 0)
                + (r.get("exit_fee") or 0)))
        if r["state"] == "settled":
            lines.append("Finished: $%+.2f after fees." % (r.get("pnl")
                                                           or 0))
        entries = []
        for e in self._rows("SELECT ts, kind, summary FROM "
                            "trade_records WHERE pick_id=? ORDER BY seq",
                            (pick_id,)):
            entries.append({"when": _plain_time(e.get("ts")),
                            "kind": str(e.get("kind") or "").replace(
                                "_", " "),
                            "text": _clean_text(e.get("summary"), 240)})
        keeper = self._rows("SELECT * FROM trade_keepers WHERE "
                            "pick_id=?", (pick_id,))
        return {"pick_id": r["id"], "name": name, "state": r["state"],
                "text": "\n".join(lines), "entries": entries,
                "keeper": ("This trade has its own Records Keeper, "
                           "%d entries." % len(entries) if keeper else
                           "No keeper row yet for this trade.")}


class _NeedsYou(Exception):
    pass


def coordinator(farm):
    """The farm's one coordinator, made once."""
    got = getattr(farm, "_coordinator", None)
    if got is None:
        got = farm._coordinator = Coordinator(farm)
    return got
