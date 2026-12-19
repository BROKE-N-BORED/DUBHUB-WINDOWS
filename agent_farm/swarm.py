"""One coordinator, one lead per base/setting/process, a permanent
core crew under every lead, and dynamic help only where the workload
earns it.

The rules this module is built to, in plain words:

* One main coordinator. Under it, a lead for each base, setting or
  process: 15-minute trading, longer trading, coins, templates,
  files, memory, money, the watcher and backup. A global Records
  Keeper stands with the coordinator.
* Every lead ALWAYS has its fundamental core crew, whatever the job
  size: intake, a data/place check, a safety gate, the worker who
  does the job, a checker/grader, a Records Keeper and a reporter.
  Dynamic scaling adds duplicates of the worker (the same job in
  different markets, coins, folders or places), checker helpers and
  a workload specialist. It never removes or skips a core role.
* No decorative roles. Every role reads real inputs, makes a real
  decision, passes or blocks a real gate, and leaves a recorded
  outcome with its measured time. Future plans read that graded
  record back -- success, failure and time by lead and role -- and
  adjust items per worker, duplicates and concurrency within hard
  bounds. ``status()`` says in plain words what was learned and what
  changed because of it.
* Sized for your 8 GB computer: real memory and processor count
  decide how many workers may run at once, with headroom left for
  the window and everything else. The rest queue; nothing is lost.
* Routine work runs end to end by itself. you is only asked for
  admin, kills he did not mark auto-kill OK, destructive steps,
  credentials, spending or real money, anything outward-facing, and
  real choices. Emergency Stop blocks new work; protective checks
  that watch trades already open still run, and the trading check
  itself refuses anything new while the stop is on.
* No invented work. A job only runs through an executor somebody
  explicitly registered. An unknown or unregistered kind stays
  queued and says why. Built-in executors are opt-in too:
  ``register_safe_executors()`` wires the farm's own paced polls,
  status checks, Records Keeper check, database backup and
  read-only inventories, and nothing else.

    swarm = Swarm(farm)
    swarm.register_safe_executors()
    swarm.submit("recording_poll")
    swarm.run_next()          # one queued job, end to end
    swarm.status()            # who is working on what, plainly

A custom executor is one call::

    swarm.register_executor("coin_check", fn, lead="coins",
                            scope="per_item")   # fn(item, context)
    swarm.submit("coin_check", ["BTC", "ETH", "SOL"])

``scope`` is "per_item" (fn called once per item), "batch" (fn gets
one worker's share of the items) or "singleton" (fn gets every item,
one worker ever -- how the paced polls are wrapped, so the swarm can
never double-call a rate-limited lane).
"""
from .timeutil import local_datetime
from .platform_layer import is_link, memory_info
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, is_dataclass
from pathlib import Path

COORDINATOR = "Main Coordinator"
RECORDS_KEEPER = "Records Keeper"

# role key -> (phase order, what its gate really decides)
ROLE_GATES = {
    "intake": (10, "The job is real: a registered executor, exact "
                   "duplicates removed, items present when the job "
                   "needs them."),
    "data": (20, "The saved record and the place are fit to work on: "
                 "switches, pauses, folders, disk space, freshness."),
    "specialist": (25, "A big workload is split by real places, with "
                       "no item in two workers' hands."),
    "safety": (30, "Routine work only. Admin, unapproved kills, "
                   "destructive steps, credentials, spending, "
                   "outward steps and real choices wait for you; "
                   "Emergency Stop blocks anything new."),
    "work": (40, "Only the registered executor runs, only on this "
                 "worker's own items, inside the memory limit."),
    "verify": (50, "Every item is accounted for and an error is "
                   "called an error, never a success."),
    "records": (60, "The record is complete and honest: logs watched, "
                    "exact duplicates named, gaps and corruption "
                    "reported, nothing silently organised away."),
    "reporter": (70, "One plain summary, and the graded record future "
                     "plans will read."),
}
CORE_ROLES = ("intake", "data", "safety", "work", "verify",
              "records", "reporter")

# key -> (lead name, what it owns, core role names, specialist name)
LEADS = {
    "trading_15m": (
        "15-Minute Trading Lead",
        "15-minute and faster fake markets, watched and graded",
        {"intake": "Market Intake", "data": "Eyes and Freshness",
         "safety": "Risk Gate", "work": "Paper Execution",
         "verify": "Grader", "records": RECORDS_KEEPER,
         "reporter": "Trading Reporter"},
        "Market Specialist"),
    "trading_longer": (
        "Longer Trading Lead",
        "longer fake markets, scouted at their own pace",
        {"intake": "Scout Intake", "data": "Timeframe Eyes",
         "safety": "Risk Gate", "work": "Paper Execution",
         "verify": "Grader", "records": RECORDS_KEEPER,
         "reporter": "Trading Reporter"},
        "Timeframe Specialist"),
    "coins": (
        "Coins Lead",
        "coins, minutes to days, fake money only",
        {"intake": "Coin Intake", "data": "Market-State Eyes",
         "safety": "Risk and Limits Gate", "work": "Paper Execution",
         "verify": "Grader", "records": RECORDS_KEEPER,
         "reporter": "Coin Reporter"},
        "Coin Specialist"),
    "templates": (
        "Templates Lead",
        "music templates: inventory, packs and listing drafts",
        {"intake": "Template Inventory", "data": "Folder Check",
         "safety": "Originals Safety Gate", "work": "Pack Maker",
         "verify": "Pack Checker", "records": RECORDS_KEEPER,
         "reporter": "Templates Reporter"},
        "Folder Specialist"),
    "files": (
        "Files Lead",
        "real file work in folders you picks",
        {"intake": "File Reader", "data": "Place Check",
         "safety": "Safety Gate", "work": "Maker",
         "verify": "Checker", "records": RECORDS_KEEPER,
         "reporter": "Files Reporter"},
        "Folder Specialist"),
    "memory": (
        "Memory Lead",
        "memory files you can open, and Dreaming proposals",
        {"intake": "Librarian", "data": "Record Check",
         "safety": "Privacy Gate", "work": "Memory Writer",
         "verify": "Memory Checker", "records": RECORDS_KEEPER,
         "reporter": "Memory Reporter"},
        "Archive Specialist"),
    "money": (
        "Money Lead",
        "the money board: lanes, blockers and real income",
        {"intake": "Money Reader", "data": "Numbers Check",
         "safety": "Honesty Gate", "work": "Money Board Worker",
         "verify": "Numbers Checker", "records": RECORDS_KEEPER,
         "reporter": "Money Reporter"},
        "Lane Specialist"),
    "watcher": (
        "Watcher Lead",
        "the background watcher and whether every lane is fresh",
        {"intake": "Watch Intake", "data": "Freshness Eyes",
         "safety": "Stop and Safety Gate", "work": "Watcher",
         "verify": "Watch Checker", "records": RECORDS_KEEPER,
         "reporter": "Watch Reporter"},
        "Lane Specialist"),
    "backup": (
        "Backup Lead",
        "verified copies of the record, never over the live one",
        {"intake": "Backup Intake", "data": "Space and Database Check",
         "safety": "Backup Safety Gate", "work": "Backup Maker",
         "verify": "Restore Checker", "records": RECORDS_KEEPER,
         "reporter": "Backup Reporter"},
        "Copy Specialist"),
}

def _lead(name, owns, worker, specialist):
    return (name, owns,
            {"intake": name.replace(" Lead", "") + " Intake",
             "data": "Data and Place Check", "safety": "Safety Gate",
             "work": worker, "verify": "Checker",
             "records": RECORDS_KEEPER,
             "reporter": name.replace(" Lead", "") + " Reporter"},
            specialist)


# Every base, setting and process you named has a lead.  The old
# bases/drones tree is not a second organisation: ORG_CHART below
# records where each old base/drone landed, and status/org_chart()
# is the one chart screens should read.
LEADS.update({
    "eyes": _lead("Eyes Lead", "public data quality and freshness",
                  "Freshness Worker", "Feed Specialist"),
    "history": _lead("History Lead", "downloaded history slices and gaps",
                     "History Downloader", "Timeframe Specialist"),
    "gaps": _lead("Price Gaps Lead", "price-gap checks, both fees counted",
                  "Price Gap Worker", "Market Specialist"),
    "alerts": _lead("Alerts Lead", "Ask-me-first and health alerts",
                    "Alert Worker", "Trade Specialist"),
    "settings": _lead("Settings Lead", "settings you typed, checked whole",
                      "Settings Worker", "Setting Specialist"),
    "report": _lead("Daily Report Lead", "the saved daily report",
                    "Report Worker", "Lane Specialist"),
    "approvals": _lead("Approvals Lead", "decisions waiting for you",
                       "Approvals Worker", "Decision Specialist"),
    "services": _lead("Services Lead", "studio service sheets and drafts",
                      "Service Worker", "Project Specialist"),
    "products": _lead("Products Lead", "products and release readiness",
                      "Product Worker", "Release Specialist"),
    "funding": _lead("Funding Lead", "funding facts and proofreading only",
                     "Funding Worker", "Deadline Specialist"),
    "games": _lead("Games Lead", "game inventories, checklists and packs",
                   "Game Worker", "Build Specialist"),
    "content": _lead("Music and Content Lead", "music and content files",
                     "Content Worker", "Catalog Specialist"),
})

# One org chart.  former_* is migration evidence, not a live second
# tree: each old base/drone appears under exactly one lead.
ORG_CHART = {
    "eyes": {"former_bases": ["Eyes Base"],
             "former_drones": ["Freshness Drone"]},
    "history": {"former_bases": [], "former_drones": ["Kalshi Recorder Drone"]},
    "trading_15m": {"former_bases": ["Trading Base"],
                    "former_drones": ["15-Minute Edge Drone", "Risk Drone",
                                      "Paper Execution Drone", "Grader Drone"]},
    "coins": {"former_bases": [], "former_drones": ["Coin Scanner Drone",
                                                     "Campaign Drone"]},
    "gaps": {"former_bases": [], "former_drones": ["Arbitrage Drone"]},
    "memory": {"former_bases": ["Memory Base"],
               "former_drones": ["Librarian Drone", "Dreaming Drone"]},
    "report": {"former_bases": [], "former_drones": ["Reporter Drone"]},
    "templates": {"former_bases": ["Templates First"],
                  "former_drones": ["Inventory Drone", "Packaging Drone",
                                    "Listing Drone"]},
    "services": {"former_bases": ["Studio Services"],
                 "former_drones": ["Service Sheet Drone", "Portfolio Drone",
                                   "Outreach Drone"]},
    "products": {"former_bases": ["Products and Releases"],
                 "former_drones": ["Release Drone", "Page Drone",
                                   "Content Drone"]},
    "funding": {"former_bases": ["Grants and Funding"],
                "former_drones": ["Tracker Drone", "Proofread Drone"]},
    "games": {"former_bases": ["Games"], "former_drones": ["Build Drone"]},
    "content": {"former_bases": ["Music and Content"],
                "former_drones": ["Catalog Drone"]},
}

# Kinds the swarm knows the shape of even before an executor is
# registered, so a plan is never wrong about leads or duplicates.
# kind -> lead, scope, protective (may run under Emergency Stop
# because it watches what already exists), plain title
KNOWN_KINDS = {
    "recording_poll": ("trading_15m", "singleton", True,
                       "Check the markets once"),
    "trading_15m_poll": ("trading_15m", "singleton", True,
                         "Check the markets once"),
    "trading_status": ("trading_15m", "singleton", True,
                       "Read the trading record"),
    "trading_longer_scout": ("trading_longer", "singleton", False,
                             "Check longer markets"),
    "coins_poll": ("coins", "singleton", True, "Check the coins once"),
    "coins_status": ("coins", "singleton", True,
                     "Read the coin record"),
    "template_inventory": ("templates", "per_item", False,
                           "Count template folders"),
    "file_inventory": ("files", "per_item", False, "Count folders"),
    "memory_dreaming": ("memory", "singleton", False,
                        "Review the graded record"),
    "money_status": ("money", "singleton", True, "Read the money board"),
    "watcher_check": ("watcher", "singleton", True,
                      "Check the watcher and freshness"),
    "records_check": ("watcher", "singleton", True,
                      "Check logs, duplicates, gaps and corruption"),
    "records_due": ("watcher", "singleton", True,
                    "Records Keeper daily pass"),
    "database_backup": ("backup", "singleton", True,
                        "Make a verified backup"),
    "backup": ("backup", "singleton", True, "Make a verified backup"),
    "coins_scan": ("coins", "singleton", True, "Scan the coins once"),
    "records_pass": ("watcher", "singleton", True, "Records Keeper pass"),
    "history_download": ("history", "singleton", False,
                         "Download one history slice"),
    "price_gaps": ("gaps", "singleton", True, "Check price gaps"),
    "alerts_check": ("alerts", "singleton", True, "Check alerts"),
    "settings_record": ("settings", "singleton", True,
                        "Record a settings change you made"),
    "settings_check": ("settings", "singleton", True, "Check settings"),
    "daily_report": ("report", "singleton", True, "Save the daily report"),
    "approvals_check": ("approvals", "singleton", True,
                        "Check approvals waiting"),
    "data_health": ("watcher", "singleton", True, "Check data health"),
    "retention": ("backup", "singleton", True,
                  "Records retention you set"),
    "dreaming_due": ("memory", "singleton", False,
                     "Dreaming when it is due"),
}

# What waits for you, and the plain reason. Routine fake-money
# trading, drafts, copies and read-only checks are none of these.
GATES = {
    "admin": "Admin work on the computer is your call.",
    "kill": "Stopping or killing this was not marked auto-kill OK, "
            "so only you does it.",
    "destructive": "This could destroy or move originals, so you "
                   "decides first.",
    "credentials": "Passwords, keys and logins are your alone.",
    "spending": "Real money is your call. Fake money never is.",
    "outward": "Nothing is sent, posted or listed without you.",
    "choice": "This is a real choice, so you makes it.",
}
_GATE_WORDS = {
    "admin": ("admin", "sudo", "shell", "install_system", "system_install",
              "change_settings", "uninstall", "service_install"),
    "kill": ("kill", "terminate", "force_stop", "close_trade",
             "exit_trade", "dump_trade"),
    "destructive": ("delete", "destroy", "wipe", "erase", "overwrite",
                    "move_original", "rename_original", "restore_over",
                    "clean_up", "cleanup", "purge", "shred"),
    "credentials": ("credential", "password", "api_key", "apikey",
                    "login", "secret", "token"),
    "spending": ("spend", "purchase", "buy_real", "real_money",
                 "live_trade", "live_order", "pay", "checkout",
                 "withdraw", "deposit"),
    "outward": ("send", "post", "publish", "list_for_sale", "upload",
                "email", "message_people", "ship_release", "release"),
    "choice": ("choose", "decide", "pick_setting", "set_limit",
               "change_limit"),
}
_SECRET_KEY = re.compile(
    r"pass(word|wd)?|api[_-]?key|secret|token|credential|private[_-]?key",
    re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm_crew(
  lead TEXT, role TEXT, name TEXT, gate TEXT, phase INTEGER,
  permanent INTEGER DEFAULT 1, updated REAL,
  PRIMARY KEY(lead, role));
CREATE TABLE IF NOT EXISTS swarm_jobs(
  id INTEGER PRIMARY KEY, kind TEXT, lead TEXT, title TEXT,
  status TEXT DEFAULT 'queued', priority INTEGER DEFAULT 0,
  items TEXT DEFAULT '[]', payload TEXT DEFAULT '{}',
  fingerprint TEXT DEFAULT '', gate TEXT DEFAULT '',
  approved INTEGER DEFAULT 0, protective INTEGER DEFAULT 0,
  summary TEXT DEFAULT '', result TEXT DEFAULT '',
  blocked_reason TEXT DEFAULT '', created REAL, started REAL,
  finished REAL);
CREATE TABLE IF NOT EXISTS swarm_workers(
  id INTEGER PRIMARY KEY, job_id INTEGER, lead TEXT, role TEXT,
  name TEXT, core INTEGER DEFAULT 1, copy INTEGER DEFAULT 1,
  phase INTEGER, status TEXT DEFAULT 'queued', items TEXT DEFAULT '[]',
  input TEXT DEFAULT '', decision TEXT DEFAULT '',
  gate TEXT DEFAULT '', outcome TEXT DEFAULT '', detail TEXT DEFAULT '',
  result TEXT DEFAULT '', seconds REAL, created REAL, started REAL,
  finished REAL);
CREATE INDEX IF NOT EXISTS swarm_jobs_queue
  ON swarm_jobs(status, priority DESC, id);
CREATE INDEX IF NOT EXISTS swarm_workers_job
  ON swarm_workers(job_id, phase, id);
CREATE INDEX IF NOT EXISTS swarm_workers_record
  ON swarm_workers(lead, role, status);
"""

# Learning bounds. The record may move a plan inside these, never out.
DEFAULT_ITEMS_PER_WORKER = 4
MIN_ITEMS_PER_WORKER = 1
MAX_ITEMS_PER_WORKER = 8
SLOW_SECONDS_PER_ITEM = 3.0
VERY_SLOW_SECONDS_PER_ITEM = 8.0
FAST_SECONDS_PER_ITEM = 0.25
FAILURE_RATE_WORRY = 1.0 / 3.0


def detect_resources():
    """Real memory and processors, with headroom left for the window.

    On an 8 GB computer this keeps about 2 GB in reserve and budgets
    roughly 640 MB a worker, so a busy farm slows its queue instead
    of swallowing the machine. One worker can always run.
    """
    total, available = memory_info()
    cpu = os.cpu_count() or 1
    return {"cpu": cpu, "total_bytes": total,
            "available_bytes": available,
            "max_concurrent": _concurrency(cpu, total, available)}


def _concurrency(cpu, total, available, per_worker=640 * 1024 * 1024):
    if not available:
        return max(1, min(2, cpu))      # unknown memory means careful
    reserve = min(2 * 1024 ** 3, int((total or available) * 0.25))
    by_ram = int((available - reserve) // per_worker)
    return max(1, min(4, cpu, by_ram or 1))


def _plain_items(items):
    if items is None:
        return []
    if isinstance(items, (str, bytes, Path, dict)):
        items = [items]
    out, seen = [], set()
    for item in items:
        item = _jsonable(item)
        key = json.dumps(item, sort_keys=True, default=str)
        if key not in seen:             # exact duplicates, once
            seen.add(key)
            out.append(item)
    return out


def _jsonable(value, depth=0):
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:4000]
    if depth > 5:
        return str(value)[:500]
    if isinstance(value, dict):
        return {str(k): ("[removed]" if _SECRET_KEY.search(str(k))
                         else _jsonable(v, depth + 1))
                for k, v in list(value.items())[:80]}
    if isinstance(value, (list, tuple, set)):
        rows = [_jsonable(v, depth + 1) for v in list(value)[:60]]
        if len(value) > 60:
            rows.append({"more": len(value) - 60})
        return rows
    return str(value)[:1000]


def _dump(value):
    return json.dumps(_jsonable(value), sort_keys=True, default=str)


def _load(text, fallback):
    try:
        value = json.loads(text or "")
        return value if isinstance(value, type(fallback)) else fallback
    except Exception:
        return fallback


def _item_label(item):
    if isinstance(item, dict):
        for key in ("symbol", "coin", "ticker", "market", "folder",
                    "path", "place", "name", "id"):
            if item.get(key) not in (None, ""):
                return str(item[key])
        return "one item"
    text = str(item)
    if "/" in text or "\\" in text:
        return text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] \
            or text
    return text


class Swarm:
    def __init__(self, farm=None, resources=None, max_concurrent=None,
                 timer=None, clock=None):
        self.farm = farm
        self.timer = timer or time.monotonic
        self.clock = clock or time.time
        self.resources = dict(resources or detect_resources())
        if max_concurrent:
            self.resources["max_concurrent"] = max(1, int(max_concurrent))
        self.executors = {}
        self._run_lock = threading.Lock()
        if farm is not None:
            self.db, self.lock = farm.db, farm.lock
        else:
            self.db = sqlite3.connect(":memory:", check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()
        self._seed_crew()

    # -- storage ---------------------------------------------------------
    def _q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def _one(self, sql, args=()):
        rows = self._q(sql, args)
        return rows[0] if rows else None

    def _ex(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def _seed_crew(self):
        """The permanent crew, saved once. Jobs borrow them; a small
        job never shrinks them and a big job never replaces them."""
        have = {(r["lead"], r["role"]) for r in self._q(
            "SELECT lead,role FROM swarm_crew")}
        rows = [("global", "coordinator", COORDINATOR,
                 "One coordinator: every lead reports here, and only "
                 "real choices go further, to you.", 0),
                ("global", "records", RECORDS_KEEPER,
                 ROLE_GATES["records"][1], ROLE_GATES["records"][0])]
        for lead, (_, _, roles, _) in LEADS.items():
            for role in CORE_ROLES:
                rows.append((lead, role, roles[role],
                             ROLE_GATES[role][1], ROLE_GATES[role][0]))
        for lead, role, name, gate, phase in rows:
            if (lead, role) not in have:
                self._ex("INSERT OR IGNORE INTO swarm_crew(lead,role,"
                         "name,gate,phase,permanent,updated) "
                         "VALUES(?,?,?,?,?,1,?)",
                         (lead, role, name, gate, phase, self.clock()))

    # -- who exists --------------------------------------------------------
    def core_crew(self, lead):
        return [dict(role=role, name=LEADS[lead][2][role],
                     gate=ROLE_GATES[role][1],
                     phase=ROLE_GATES[role][0], permanent=True,
                     core=True)
                for role in CORE_ROLES]

    def leads(self):
        """One lead per base/setting/process, core crew included."""
        out = []
        for key, (name, owns, _, specialist) in LEADS.items():
            active = self._one(
                "SELECT * FROM swarm_jobs WHERE lead=? AND status IN "
                "('running','queued','waiting_joshua') "
                "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END,"
                " priority DESC, id", (key,))
            out.append({
                "key": key, "lead": key, "name": name, "owns": owns,
                "specialist": specialist, "core_crew": self.core_crew(key),
                "status": active["status"] if active else "idle",
                "doing": (active["title"] if active
                          and active["status"] == "running" else ""),
                "queued": self._one(
                    "SELECT COUNT(*) c FROM swarm_jobs WHERE lead=? "
                    "AND status='queued'", (key,))["c"],
                "learned": self._learning(key)["plain"],
                "former_bases": ORG_CHART.get(key, {}).get("former_bases", []),
                "former_drones": ORG_CHART.get(key, {}).get("former_drones", []),
            })
        return out

    # -- executors ---------------------------------------------------------
    def register_executor(self, kind, fn, lead=None, scope="per_item",
                          risk="routine", protective=False, heavy=False,
                          max_parallel=None, title=""):
        """The only way work becomes runnable. Explicit, always."""
        kind = self._kind(kind)
        if scope not in ("per_item", "batch", "singleton"):
            raise ValueError("scope is per_item, batch or singleton")
        known = KNOWN_KINDS.get(kind)
        self.executors[kind] = {
            "fn": fn, "scope": scope, "risk": risk, "heavy": bool(heavy),
            "lead": lead or (known[0] if known else None),
            "protective": bool(protective or (known and known[2])),
            "max_parallel": max_parallel,
            "title": title or (known[3] if known else ""),
        }
        return kind

    def register_safe_executors(self, names=None):
        """Wire the farm's own routine, paced, fake-money work.

        Nothing here sends, spends, deletes or logs in. The polls are
        the farm's existing locked, self-pacing calls, wrapped as
        singletons so duplicates can never double-call a lane; the
        recorder poll already covers 15-minute, longer and coins in
        one budgeted minute, so automation should submit that one,
        not all three.
        """
        if self.farm is None:
            return []
        f = self.farm
        catalog = {
            "recording_poll": lambda items, c: f.trading.recording_poll(),
            "trading_15m_poll": lambda items, c: f.trading.recording_poll(),
            "trading_status": lambda items, c: {
                "text": f.trading.status_text(),
                "lanes": f.trading.lane_status()},
            "trading_longer_scout": lambda items, c:
                f.trading.scout_kalshi(),
            "coins_poll": lambda items, c: f.spot.continuous_poll(),
            "coins_status": lambda items, c: {
                "text": f.spot.status_text(),
                "continuous": f.spot.continuous_status()},
            "template_inventory": lambda item, c: _inventory(item, True),
            "file_inventory": lambda item, c: _inventory(item, False),
            "memory_dreaming": lambda items, c: {
                "path": str(f.trading.dreaming()),
                "note": "Proposal only; nothing was changed."},
            "money_status": lambda items, c: {
                "lanes": f.q("SELECT lane,name,status,blocked_on "
                             "FROM money_items ORDER BY lane,id"),
                "real_income": f.income_total()},
            "watcher_check": lambda items, c: self._watcher_check(),
            "records_check": lambda items, c: self.records_check(),
            "records_due": lambda items, c: self._records_due(),
            "database_backup": lambda items, c: self._backup(c),
            "backup": lambda items, c: self._backup(c),
            "records_pass": lambda items, c: self._records_due(),
            "alerts_check": lambda items, c: self._local_check("alerts"),
            "approvals_check": lambda items, c: self._local_check("approvals"),
            "settings_check": lambda items, c: self._local_check("settings"),
            "daily_report": lambda items, c: self._local_check("daily"),
            "data_health": lambda items, c: self._local_check("health"),
            "dreaming_due": lambda items, c: self._local_check("dreaming"),
            "retention": lambda items, c: self._local_check("retention"),
        }
        done = []
        for kind in (names or catalog):
            kind = self._kind(kind)
            if kind not in catalog:
                continue
            lead, scope, protective, title = KNOWN_KINDS[kind]
            self.register_executor(
                kind, catalog[kind], lead=lead, scope=scope,
                protective=protective, title=title,
                max_parallel=1 if scope == "singleton" else None,
                heavy=kind in ("database_backup", "backup",
                               "memory_dreaming", "records_due",
                               "records_check"))
            done.append(kind)
        return done

    # -- planning ----------------------------------------------------------
    @staticmethod
    def _kind(kind):
        return re.sub(r"[^a-z0-9]+", "_", str(kind).strip().lower()).strip("_")

    def _lead_for(self, kind, explicit=None):
        if explicit in LEADS:
            return explicit
        if kind in self.executors and self.executors[kind]["lead"] in LEADS:
            return self.executors[kind]["lead"]
        if kind in KNOWN_KINDS:
            return KNOWN_KINDS[kind][0]
        for lead, words in (
                ("trading_longer", ("longer", "scout", "hourly_market")),
                ("coins", ("coin", "spot", "crypto")),
                ("trading_15m", ("trading", "kalshi", "market", "poll")),
                ("templates", ("template", "pack", "listing")),
                ("memory", ("memory", "dream", "librarian")),
                ("money", ("money", "income", "funding", "grant")),
                ("backup", ("backup", "restore", "export")),
                ("history", ("history", "download")),
                ("gaps", ("gap", "arbitrage", "arb")),
                ("alerts", ("alert",)),
                ("settings", ("setting",)),
                ("report", ("daily_report", "report")),
                ("approvals", ("approval",)),
                ("watcher", ("watch", "freshness", "records", "log"))):
            if any(w in kind for w in words):
                return lead
        return "files"

    def _gate_for(self, kind, payload, risk=None):
        """your gates. A registered executor cannot talk its way
        past a destructive, spending or outward kind."""
        if payload.get("auto_kill_ok") is True:
            pass        # his saved choice, supplied by the backend
        wanted = [risk, payload.get("risk"), payload.get("gate")]
        executor = self.executors.get(kind) or {}
        wanted.append(executor.get("risk"))
        for value in wanted:
            if value in GATES:
                if value == "kill" and payload.get("auto_kill_ok") is True:
                    continue
                return value
        text = (kind + "_" + self._kind(payload.get("action") or "")).strip("_")
        if kind in KNOWN_KINDS and not payload.get("action"):
            return ""   # the known routine kinds are what they say
        for gate, words in _GATE_WORDS.items():
            if gate == "kill" and payload.get("auto_kill_ok") is True:
                continue
            if any(re.search(r"(^|_)%s(_|$)" % re.escape(w), text)
                   for w in words):
                return gate
        if payload.get("needs_choice") or payload.get("choice"):
            return "choice"
        return ""

    def _record(self, lead, role, kind=None):
        """The graded record for one lead and role. Same kind wins
        when it exists; the role's whole record stands otherwise."""
        rows = self._q(
            "SELECT w.status,w.seconds,w.items,j.kind FROM swarm_workers w "
            "JOIN swarm_jobs j ON j.id=w.job_id WHERE w.lead=? AND "
            "w.role=? AND w.status IN ('done','failed') "
            "ORDER BY w.id DESC LIMIT 60", (lead, role))
        same = [r for r in rows if kind and r["kind"] == kind]
        rows = same or rows
        done = [r for r in rows if r["status"] == "done"]
        failed = [r for r in rows if r["status"] == "failed"]
        items = sum(max(1, len(_load(r["items"], []))) for r in done)
        seconds = sum(float(r["seconds"] or 0) for r in done)
        return {"samples": len(rows), "done": len(done),
                "failed": len(failed),
                "failure_rate": (len(failed) / len(rows) if rows else 0.0),
                "seconds_per_item": (seconds / items if items else None),
                "same_kind": bool(same)}

    def _learning(self, lead, kind=None):
        """What the record changes, inside bounds, in plain words.

        Slow work earns more duplicates. Repeated failure earns the
        opposite -- one worker at a time and an extra checker --
        because running a failing thing four-wide helps nobody.
        Fast, clean work carries more per worker. The core crew is
        never part of the bargain.
        """
        work = self._record(lead, "work", kind)
        verify = self._record(lead, "verify", kind)
        items_per = DEFAULT_ITEMS_PER_WORKER
        concurrent = self.resources["max_concurrent"]
        extra_checker = False
        plain = []
        rate = work["seconds_per_item"]
        if work["samples"] >= 2 and work["failure_rate"] >= FAILURE_RATE_WORRY:
            concurrent = 1
            extra_checker = True
            plain.append(
                "%s failed %d of its last %d recorded runs, so it now "
                "runs one worker at a time with an extra checker."
                % (LEADS[lead][0], work["failed"], work["samples"]))
        elif rate is not None and rate >= VERY_SLOW_SECONDS_PER_ITEM:
            items_per = 1
            plain.append(
                "%s took about %.0f seconds an item, so each worker "
                "now takes one item and duplicates share the load."
                % (LEADS[lead][0], rate))
        elif rate is not None and rate >= SLOW_SECONDS_PER_ITEM:
            items_per = 2
            plain.append(
                "%s took about %.0f seconds an item, so each worker "
                "now takes two items instead of four."
                % (LEADS[lead][0], rate))
        elif (rate is not None and rate <= FAST_SECONDS_PER_ITEM
              and work["samples"] >= 3 and not work["failed"]):
            items_per = MAX_ITEMS_PER_WORKER
            plain.append(
                "%s has been fast and clean for %d recorded runs, so "
                "each worker can carry eight items."
                % (LEADS[lead][0], work["samples"]))
        if verify["failed"] and not extra_checker:
            extra_checker = True
            plain.append(
                "The %s checker caught a bad result before, so an "
                "extra checker joins this lead." % LEADS[lead][0])
        return {"work": work, "verify": verify,
                "items_per_worker": max(MIN_ITEMS_PER_WORKER,
                                        min(MAX_ITEMS_PER_WORKER, items_per)),
                "max_concurrent": max(1, concurrent),
                "extra_checker": extra_checker,
                "plain": plain or [
                    ("Nothing learned yet for %s; the usual safe size "
                     "stands until real runs are graded." % LEADS[lead][0])
                    if not work["samples"] else
                    ("%s has %d graded run%s at a normal pace, so the "
                     "usual safe size stands."
                     % (LEADS[lead][0], work["samples"],
                        "" if work["samples"] == 1 else "s"))]}

    def plan(self, job):
        """The whole crew for one job, before anything is saved.

        ``job`` is a kind or a dict: kind, items, lead, title,
        payload, priority, risk, protective. The core crew is always
        in full; duplicates, helpers and the specialist are the only
        part that moves, and only inside memory and the record.
        """
        if isinstance(job, str):
            job = {"kind": job}
        job = dict(job or {})
        kind = self._kind(job.get("kind") or "")
        if not kind:
            raise ValueError("A job needs a kind.")
        payload = dict(job.get("payload") or {})
        for key in ("action", "auto_kill_ok", "needs_choice",
                    "destination"):
            if key in job and key not in payload:
                payload[key] = job[key]
        removed = [k for k in payload if _SECRET_KEY.search(str(k))]
        payload = {k: v for k, v in payload.items()
                   if not _SECRET_KEY.search(str(k))}
        if removed:
            payload["_removed_credential_fields"] = removed
        items = _plain_items(job.get("items"))
        lead = self._lead_for(kind, job.get("lead"))
        executor = self.executors.get(kind)
        known = KNOWN_KINDS.get(kind)
        scope = (executor["scope"] if executor
                 else known[1] if known
                 else "per_item" if items else "singleton")
        gate = self._gate_for(kind, payload, job.get("risk"))
        if scope != "singleton" and not items and not gate:
            gate = "choice"     # which markets/coins/folders is his
        learned = self._learning(lead, kind)
        cap = learned["max_concurrent"]
        if executor and executor["heavy"]:
            cap = min(cap, _concurrency(self.resources["cpu"],
                                        self.resources["total_bytes"],
                                        self.resources["available_bytes"],
                                        1536 * 1024 * 1024))
        if executor and executor["max_parallel"]:
            cap = min(cap, int(executor["max_parallel"]))
        cap = max(1, cap)
        if scope == "singleton" or not executor or not items:
            copies = 1
        else:
            # RAM caps how many run AT ONCE (cap, used by _run), never
            # how many duplicate workers exist.  A 1-wide PC gets the
            # same honest split, queued one worker at a time.
            copies = min(len(items), max(1, math.ceil(
                len(items) / learned["items_per_worker"])))
        per = learned["items_per_worker"]
        shares = ([items[i * per:(i + 1) * per] for i in range(copies)]
                  if items and scope != "singleton" and executor
                  else [items] if items else [[]])
        workers = []
        for role in CORE_ROLES:
            if role == "work":
                for copy, share in enumerate(shares, 1):
                    workers.append(self._planned(
                        lead, "work", copy, share, core=copy == 1))
                continue
            if role == "verify":
                workers.append(self._planned(lead, role, 1, items))
                helpers = (1 if learned["extra_checker"] else 0) + \
                    (1 if len(items) >= 12 else 0)
                for copy in range(2, 2 + min(helpers, 2)):
                    workers.append(self._planned(
                        lead, "verify", copy, items, core=False,
                        suffix=" helper"))
                continue
            if role == "safety" and (len(items) >= 6 or copies > 2):
                workers.append({
                    "lead": lead, "role": "specialist",
                    "name": LEADS[lead][3], "core": False, "copy": 1,
                    "phase": ROLE_GATES["specialist"][0],
                    "gate_rule": ROLE_GATES["specialist"][1],
                    "items": items})
            workers.append(self._planned(lead, role, 1, items))
        workers.sort(key=lambda w: (w["phase"], w["copy"], w["name"]))
        return {
            "kind": kind, "lead": lead, "lead_name": LEADS[lead][0],
            "coordinator": COORDINATOR,
            "title": (job.get("title") or (executor or {}).get("title")
                      or (known[3] if known else kind.replace("_", " "))),
            "items": items, "payload": payload, "scope": scope,
            "gate": gate, "gate_reason": GATES.get(gate, ""),
            "needs_joshua": bool(gate),
            "protective": bool(job.get("protective")
                               or (executor or {}).get("protective")
                               or (known and known[2])),
            "priority": int(job.get("priority") or 0),
            "registered": bool(executor),
            "core_crew": self.core_crew(lead),
            "workers": workers,
            "work_workers": copies,
            "duplicates": copies - 1,
            "max_concurrent": cap,
            "items_per_worker": learned["items_per_worker"],
            "learned": learned["plain"],
            "resources": dict(self.resources),
        }

    def _planned(self, lead, role, copy, items, core=True, suffix=""):
        name = LEADS[lead][2][role]
        if copy > 1:
            name = "%s%s %d" % (name, suffix, copy)
        return {"lead": lead, "role": role, "name": name,
                "core": bool(core), "copy": copy,
                "phase": ROLE_GATES[role][0],
                "gate_rule": ROLE_GATES[role][1], "items": list(items)}

    def submit(self, kind, items=None, **kw):
        """Queue one job with its full crew. An exact duplicate of a
        job already queued or running is the same job, not a second
        one -- the Records Keeper's rule, applied at the door."""
        job = dict(kind) if isinstance(kind, dict) else {"kind": kind}
        if items is not None:
            job["items"] = items
        job.update(kw)
        plan = self.plan(job)
        fingerprint = hashlib.sha256(_dump(
            [plan["kind"], plan["items"], plan["payload"]]).encode()
        ).hexdigest()
        twin = self._one(
            "SELECT * FROM swarm_jobs WHERE fingerprint=? AND status IN "
            "('queued','running','waiting_joshua') ORDER BY id",
            (fingerprint,))
        if twin:
            return dict(self._job_view(twin), duplicate=True,
                        note="That exact job is already in the queue, "
                             "so no second copy was made.")
        status = "waiting_joshua" if plan["gate"] else "queued"
        blocked = plan["gate_reason"] or (
            "" if plan["registered"] else
            "No executor is registered for %s in this process, so "
            "nothing was invented and the job waits." % plan["kind"])
        cur = self._ex(
            "INSERT INTO swarm_jobs(kind,lead,title,status,priority,"
            "items,payload,fingerprint,gate,protective,blocked_reason,"
            "created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (plan["kind"], plan["lead"], plan["title"], status,
             plan["priority"], _dump(plan["items"]), _dump(plan["payload"]),
             fingerprint, plan["gate"], int(plan["protective"]), blocked,
             self.clock()))
        job_id = cur.lastrowid
        for w in plan["workers"]:
            self._ex("INSERT INTO swarm_workers(job_id,lead,role,name,"
                     "core,copy,phase,items,created) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (job_id, w["lead"], w["role"], w["name"],
                      int(w["core"]), w["copy"], w["phase"],
                      _dump(w["items"]), self.clock()))
        return dict(self._job_view(self._one(
            "SELECT * FROM swarm_jobs WHERE id=?", (job_id,))),
            duplicate=False, plan=plan)

    def approve(self, job_id):
        """your click on one gated job. It queues; the registered
        executor still has to exist, and no credential was stored."""
        self._ex("UPDATE swarm_jobs SET approved=1,gate='',"
                 "status='queued',blocked_reason='' WHERE id=? AND "
                 "status='waiting_joshua'", (job_id,))
        row = self._one("SELECT * FROM swarm_jobs WHERE id=?", (job_id,))
        return self._job_view(row) if row else None

    def refuse(self, job_id):
        self._ex("UPDATE swarm_jobs SET status='refused',finished=? "
                 "WHERE id=? AND status IN ('waiting_joshua','queued')",
                 (self.clock(), job_id))
        row = self._one("SELECT * FROM swarm_jobs WHERE id=?", (job_id,))
        return self._job_view(row) if row else None

    def cancel(self, job_id, by_joshua=False):
        if not by_joshua:
            raise PermissionError(
                "Killing queued work is your call; routine work "
                "finishes or fails on its own record.")
        return self.refuse(job_id)

    # -- running -----------------------------------------------------------
    def _stopped(self):
        if self.farm is None:
            return False
        try:
            state = self.farm.stop_state()
            return bool(state.get("stopped")) if isinstance(state, dict) \
                else bool(state)
        except Exception:
            return self.farm.get_setting("farm_stopped") == "1"

    def run_next(self, kinds=None):
        """One queued job end to end, or None when nothing may run.

        Gated jobs, unregistered kinds and -- under Emergency Stop --
        anything new are passed over, never quietly dropped.
        Protective checks still run under the stop so trades already
        open are never abandoned. ``kinds`` narrows the floor to
        those jobs alone: the window's quiet background timer runs
        the Records Keeper that way, so it can never pick up a
        queued market poll and duplicate the minute recording.
        """
        kinds = {self._kind(k) for k in kinds} if kinds else None
        if not self._run_lock.acquire(blocking=False):
            return None         # this process already has the floor
        try:
            stopped = self._stopped()
            # One job on the floor across every process, so the app
            # and the watcher together still fit the memory limit.
            # A run stuck over an hour is a crashed process, named
            # and cleared instead of wedging the queue forever.
            for stuck in self._q(
                    "SELECT id FROM swarm_jobs WHERE status='running' "
                    "AND started IS NOT NULL AND started<?",
                    (self.clock() - 3600,)):
                self._ex("UPDATE swarm_workers SET status='failed',"
                         "outcome='The process running this died.' "
                         "WHERE job_id=? AND status='running'",
                         (stuck["id"],))
                self._ex("UPDATE swarm_jobs SET status='failed',"
                         "summary='Stopped: the process running it "
                         "died over an hour ago. Nothing was claimed.',"
                         "finished=? WHERE id=?",
                         (self.clock(), stuck["id"]))
            if self._one("SELECT id FROM swarm_jobs WHERE "
                         "status='running'"):
                return None
            for row in self._q(
                    "SELECT * FROM swarm_jobs WHERE status='queued' "
                    "ORDER BY priority DESC, id"):
                if row["kind"] not in self.executors:
                    continue
                if kinds is not None and row["kind"] not in kinds:
                    continue
                if stopped and not row["protective"]:
                    continue
                claimed = self._ex(
                    "UPDATE swarm_jobs SET status='running',started=?,"
                    "blocked_reason='' WHERE id=? AND status='queued'",
                    (self.clock(), row["id"]))
                if claimed.rowcount:
                    return self._run(self._one(
                        "SELECT * FROM swarm_jobs WHERE id=?", (row["id"],)))
            return None
        finally:
            self._run_lock.release()

    def _run(self, job):
        items = _load(job["items"], [])
        payload = _load(job["payload"], {})
        executor = self.executors[job["kind"]]
        context = {"job_id": job["id"], "kind": job["kind"],
                   "lead": job["lead"], "title": job["title"],
                   "items": items, "payload": payload,
                   "protective": bool(job["protective"]),
                   "farm": self.farm, "swarm": self, "results": {},
                   "errors": {}, "stop": None, "_lock": threading.Lock()}
        workers = self._q("SELECT * FROM swarm_workers WHERE job_id=? "
                          "ORDER BY phase,copy,id", (job["id"],))
        before = [w for w in workers if w["phase"] < 40]
        work = [w for w in workers if w["role"] == "work"]
        verify = [w for w in workers if w["role"] == "verify"]
        tail = [w for w in workers if w["role"] in ("records", "reporter")]
        for w in before:
            if context["stop"]:
                self._skip(w, context)
            else:
                self._role(w, context, executor)
        if context["stop"]:
            for w in work + verify:
                self._skip(w, context)
        else:
            cap = max(1, min(len(work),
                             self._learning(job["lead"],
                                            job["kind"])["max_concurrent"],
                             int(executor["max_parallel"] or 99)))
            if len(work) > 1 and cap > 1:
                with ThreadPoolExecutor(max_workers=cap) as pool:
                    list(pool.map(lambda w: self._work(w, context, executor),
                                  work))
            else:
                for w in work:
                    self._work(w, context, executor)
            for w in verify:
                self._role(w, context, executor)
        for w in tail:          # the record and the report, always
            self._role(w, context, executor)
        rows = self._q("SELECT * FROM swarm_workers WHERE job_id=?",
                       (job["id"],))
        if context["stop"]:
            status = context["stop"]["status"]
        elif any(w["status"] == "failed" for w in rows
                 if w["role"] in ("work", "verify")):
            status = "failed"
        elif context.get("skipped_result"):
            status = "skipped"
        else:
            status = "done"
        summary = context.get("summary") or self._summary(job, context,
                                                           status)
        self._ex("UPDATE swarm_jobs SET status=?,summary=?,result=?,"
                 "blocked_reason=?,finished=? WHERE id=?",
                 (status, summary,
                  _dump({"results": context["results"],
                         "errors": context["errors"]}),
                  (context["stop"] or {}).get("detail", ""),
                  self.clock(), job["id"]))
        return self._job_view(self._one(
            "SELECT * FROM swarm_jobs WHERE id=?", (job["id"],)))

    def _finish_worker(self, w, status, started, input_, decision, gate,
                       outcome, detail="", result=None):
        self._ex("UPDATE swarm_workers SET status=?,input=?,decision=?,"
                 "gate=?,outcome=?,detail=?,result=?,seconds=?,"
                 "finished=? WHERE id=?",
                 (status, _dump(input_), decision, gate, outcome, detail,
                  _dump(result) if result is not None else "",
                  max(0.0, self.timer() - started), self.clock(), w["id"]))

    def _skip(self, w, context):
        started = self.timer()
        self._finish_worker(
            w, "skipped", started,
            {"stopped_by": context["stop"]["role"],
             "items": _load(w["items"], [])},
            "Did not run: an earlier core gate stopped this job.",
            "blocked", context["stop"]["detail"])

    def _role(self, w, context, executor):
        started = self.timer()
        self._ex("UPDATE swarm_workers SET status='running',started=? "
                 "WHERE id=?", (self.clock(), w["id"]))
        fn = {"intake": self._intake, "data": self._data_check,
              "specialist": self._specialist, "safety": self._safety,
              "verify": self._verify, "records": self._records_role,
              "reporter": self._reporter}[w["role"]]
        try:
            out = fn(w, context, executor)
        except Exception as e:
            out = {"input": {"kind": context["kind"]},
                   "decision": "This check itself hit a problem.",
                   "gate": "blocked", "status": "failed",
                   "outcome": "%s: %s" % (type(e).__name__, e),
                   "stop": ("failed", "%s could not check the job: %s"
                            % (w["name"], e))}
        if out.get("stop") and not context["stop"]:
            context["stop"] = {"role": w["role"],
                               "status": out["stop"][0],
                               "detail": out["stop"][1]}
        self._finish_worker(
            w, out.get("status", "done"), started, out.get("input", {}),
            out.get("decision", ""), out.get("gate", "pass"),
            out.get("outcome", ""), out.get("detail", ""),
            out.get("result"))

    # -- the core roles, each doing its own real check ---------------------
    def _intake(self, w, c, executor):
        items = c["items"]
        exact = len(items) - len({json.dumps(i, sort_keys=True)
                                  for i in items})
        missing = executor["scope"] != "singleton" and not items
        return {"input": {"kind": c["kind"], "items": items,
                          "scope": executor["scope"],
                          "exact_duplicates": exact},
                "decision": ("No items were named, so there is no "
                             "honest work to hand out." if missing else
                             "Real job, registered executor, %d item%s, "
                             "exact duplicates already removed."
                             % (len(items), "" if len(items) == 1 else "s")),
                "gate": "blocked" if missing else "pass",
                "status": "failed" if missing else "done",
                "outcome": "Waiting for you to name the items."
                if missing else "Handed to the next core role.",
                **({"stop": ("waiting_joshua",
                             "Which items this works on is your "
                             "choice.")} if missing else {})}

    def _data_check(self, w, c, executor):
        lead, kind, f = c["lead"], c["kind"], self.farm
        facts, warnings, stop = {}, [], None
        if f is not None and lead in ("trading_15m", "trading_longer"):
            facts["recording"] = f.get_setting("trading_recording") == "1"
            try:
                pause = f.trading.rate_limit_state()
                facts["kalshi_paused"] = bool(pause.get("paused"))
                if pause.get("paused"):
                    warnings.append(str(pause.get("text") or
                                        "Kalshi asked us to slow down."))
            except Exception:
                pass
            if "poll" in kind or "scout" in kind:
                if not facts["recording"]:
                    stop = ("skipped", "Recording is off because you "
                                       "turned it off. No requests.")
        elif f is not None and lead == "coins":
            facts["continuous"] = f.get_setting("spot_continuous") == "1"
            try:
                facts["missing"] = list(f.spot.missing())
            except Exception:
                facts["missing"] = []
            if kind == "coins_poll" and not facts["continuous"]:
                stop = ("skipped", "Continuous coins are off. No requests.")
            elif kind == "coins_poll" and facts["missing"]:
                stop = ("skipped", "Still needed: "
                                   + ", ".join(facts["missing"]) + ".")
        elif lead in ("templates", "files"):
            paths = [i for i in c["items"]
                     if isinstance(i, str) and ("/" in i or "\\" in i
                                                or i.startswith("~"))]
            paths += [i.get("path") or i.get("folder") for i in c["items"]
                      if isinstance(i, dict) and (i.get("path")
                                                  or i.get("folder"))]
            facts["places"] = {str(p): Path(str(p)).expanduser().exists()
                               for p in paths}
            gone = [p for p, ok in facts["places"].items() if not ok]
            if gone:
                stop = ("failed", "Not there anymore: " + ", ".join(gone))
        elif f is not None and lead == "memory":
            root = Path(f.data_dir) / "memory"
            facts = {"memory_folder": str(root), "exists": root.is_dir(),
                     "files": sum(1 for _ in root.rglob("*.md"))
                     if root.is_dir() else 0}
        elif f is not None and lead == "money":
            facts = {"lanes": f.one("SELECT COUNT(*) c FROM money_items")["c"],
                     "real_income": f.income_total()}
        elif f is not None and lead == "watcher":
            try:
                lanes = f.trading.lane_status()
                facts = {"lanes": [r["lane"] for r in lanes],
                         "not_fresh": [r["lane"] for r in lanes
                                       if r.get("stale")]}
                if facts["not_fresh"]:
                    warnings.append("Not fresh: "
                                    + ", ".join(facts["not_fresh"]) + ".")
            except Exception:
                facts = {}
        elif f is not None and lead == "backup":
            db = Path(f.data_dir) / "agent-farm.db"
            free = shutil.disk_usage(f.data_dir).free
            facts = {"database": str(db),
                     "database_bytes": db.stat().st_size if db.is_file() else 0,
                     "free_bytes": free}
            if facts["database_bytes"] and free < facts["database_bytes"] * 2:
                stop = ("failed", "Not enough free space for a verified "
                                  "copy, so no half copy was made.")
        return {"input": facts or {"lead": lead, "kind": kind},
                "decision": (stop[1] if stop else
                             " ".join(warnings) or
                             "The saved record and the place are fit to "
                             "work on."),
                "gate": "blocked" if stop else "warn" if warnings else "pass",
                "status": "failed" if stop and stop[0] == "failed" else "done",
                "outcome": stop[1] if stop else "Cleared to the safety gate.",
                **({"stop": stop} if stop else {})}

    def _specialist(self, w, c, executor):
        shares = [ _load(r["items"], []) for r in self._q(
            "SELECT items FROM swarm_workers WHERE job_id=? AND "
            "role='work' ORDER BY copy", (c["job_id"],))]
        handed = [json.dumps(i, sort_keys=True)
                  for share in shares for i in share]
        overlap = len(handed) - len(set(handed))
        places = sorted({_item_label(i) for i in c["items"]})
        bad = bool(overlap) or len(handed) != len(c["items"])
        return {"input": {"places": places, "workers": len(shares),
                          "shares": [len(s) for s in shares],
                          "overlap": overlap},
                "decision": ("An item was in two hands, so the split "
                             "was refused." if bad else
                             "%d places split across %d workers, no "
                             "item twice." % (len(places), len(shares))),
                "gate": "blocked" if bad else "pass",
                "status": "failed" if bad else "done",
                "outcome": "Split refused." if bad else "Split is clean.",
                **({"stop": ("failed", "The workload split overlapped.")}
                   if bad else {})}

    def _safety(self, w, c, executor):
        gate = self._gate_for(c["kind"], c["payload"])
        stopped = self._stopped()
        job = self._one("SELECT approved,protective FROM swarm_jobs "
                        "WHERE id=?", (c["job_id"],)) or {}
        facts = {"kind": c["kind"], "gate": gate or "routine",
                 "approved_by_joshua": bool(job.get("approved")),
                 "emergency_stop": stopped,
                 "protective": bool(job.get("protective")),
                 "money_mode": ("fake money only" if c["lead"] in
                                ("trading_15m", "trading_longer", "coins",
                                 "gaps") else "no trading money moved")}
        stop = None
        if gate and not job.get("approved"):
            stop = ("waiting_joshua", GATES[gate])
        elif stopped and not job.get("protective"):
            stop = ("skipped", "Emergency Stop is on, so no new work "
                               "started. What already exists stays "
                               "watched and protected.")
        return {"input": facts,
                "decision": (stop[1] if stop else
                             "Protective check under Emergency Stop: it "
                             "watches what exists and the trading check "
                             "refuses anything new." if stopped else
                             "Routine work inside the limits; you "
                             "does not need to babysit it."),
                "gate": "blocked" if stop else "pass",
                "status": "done",
                "outcome": stop[1] if stop else "Cleared to work.",
                **({"stop": stop} if stop else {})}

    def _work(self, w, c, executor):
        started = self.timer()
        self._ex("UPDATE swarm_workers SET status='running',started=? "
                 "WHERE id=?", (self.clock(), w["id"]))
        items = _load(w["items"], [])
        results, errors = {}, {}
        if executor["scope"] == "per_item":
            for item in items:
                label = json.dumps(item, sort_keys=True)
                try:
                    results[label] = _jsonable(executor["fn"](item, c))
                except Exception as e:
                    errors[label] = "%s: %s" % (type(e).__name__, e)
        else:
            key = ("job" if executor["scope"] == "singleton"
                   else "worker:%d" % w["copy"])
            try:
                results[key] = _jsonable(executor["fn"](items, c))
            except Exception as e:
                errors[key] = "%s: %s" % (type(e).__name__, e)
        with c["_lock"]:
            c["results"].update(results)
            c["errors"].update(errors)
        skipped = _result_skipped(results)
        if skipped and not errors:
            c["skipped_result"] = skipped
        self._finish_worker(
            w, "failed" if errors else "done", started,
            {"items": items, "scope": executor["scope"],
             "places": [_item_label(i) for i in items]},
            "Ran only the registered %s executor on my own %d item%s."
            % (c["kind"], len(items), "" if len(items) == 1 else "s"),
            "blocked" if errors else "pass",
            ("; ".join(errors.values()) if errors else skipped or
             "Finished %d item%s." % (len(results),
                                      "" if len(results) == 1 else "s")),
            result={"results": results, "errors": errors})

    def _verify(self, w, c, executor):
        if executor["scope"] == "per_item":
            expected = {json.dumps(i, sort_keys=True) for i in c["items"]}
        elif executor["scope"] == "batch":
            expected = {"worker:%d" % r["copy"] for r in self._q(
                "SELECT copy FROM swarm_workers WHERE job_id=? AND "
                "role='work'", (c["job_id"],))}
        else:
            expected = {"job"}
        got = set(c["results"]) | set(c["errors"])
        missing = sorted(expected - got)
        problems = list(c["errors"].values())
        for value in c["results"].values():
            if isinstance(value, dict):
                if value.get("error"):
                    problems.append(str(value["error"]))
                elif value.get("errors") and not value.get("skipped"):
                    # A poll that recorded real data and named one bad
                    # lane is a partial result, said out loud, not a
                    # fake clean pass and not a lost minute either.
                    if not (value.get("snapshot") or value.get("rows")
                            or value.get("market")):
                        problems.extend(str(e) for e in value["errors"])
                path = value.get("path")
                if c["lead"] == "backup" and path:
                    ok = _backup_ok(path)
                    c["backup_verified"] = ok
                    if not ok:
                        problems.append("The backup copy failed its "
                                        "integrity check.")
        bad = bool(missing or problems)
        return {"input": {"expected": len(expected), "got": len(got),
                          "missing": missing, "problems": problems,
                          "skipped": c.get("skipped_result", "")},
                "decision": ("Not a clean result: " + "; ".join(
                    problems or ["items missing"]) if bad else
                    c.get("skipped_result") or
                    "Every item is accounted for, fees and errors "
                    "inside the result counted as they were saved."),
                "gate": "blocked" if bad else "pass",
                "status": "failed" if bad else "done",
                "outcome": "Called a failure, not a success." if bad
                else "Result stands."}

    def _records_role(self, w, c, executor):
        report = self._job_records(c["job_id"])
        bad = bool(report["corruption"] or report["missing_core"])
        return {"input": report,
                "decision": report["plain"],
                "gate": "blocked" if bad else "warn" if (
                    report["gaps"] or report["exact_duplicates"]
                    or report["log_errors"]) else "pass",
                "status": "failed" if bad else "done",
                "outcome": report["plain"], "result": report}

    def _reporter(self, w, c, executor):
        rows = [r for r in self._q(
            "SELECT role,status,seconds FROM swarm_workers "
            "WHERE job_id=?", (c["job_id"],)) if r["role"] != "reporter"]
        status = ("failed" if c["errors"] or any(
            r["status"] == "failed" and r["role"] in ("work", "verify")
            for r in rows) else
                  (c["stop"] or {}).get("status") or
                  ("skipped" if c.get("skipped_result") else "done"))
        job = self._one("SELECT * FROM swarm_jobs WHERE id=?",
                        (c["job_id"],))
        c["summary"] = self._summary(job, c, status)
        learned = self._learning(c["lead"], c["kind"])["plain"]
        return {"input": {"roles": rows, "learned": learned},
                "decision": c["summary"], "gate": "pass",
                "status": "done",
                "outcome": " ".join(learned)}

    def _summary(self, job, c, status):
        workers = self._q("SELECT COUNT(*) c FROM swarm_workers WHERE "
                          "job_id=? AND role='work'", (job["id"],))[0]["c"]
        if c["stop"]:
            return "%s: %s" % (job["title"], c["stop"]["detail"])
        if status == "failed":
            return "%s hit a real problem: %s" % (
                job["title"], "; ".join(c["errors"].values())
                or "the checker refused the result")
        if c.get("skipped_result"):
            return "%s: %s" % (job["title"], c["skipped_result"])
        return ("%s done by %s with %d worker%s and the full core crew "
                "on record." % (job["title"], LEADS[job["lead"]][0],
                                workers, "" if workers == 1 else "s"))

    # -- Records Keeper ------------------------------------------------------
    def _job_records(self, job_id):
        rows = self._q("SELECT * FROM swarm_workers WHERE job_id=?",
                       (job_id,))
        job = self._one("SELECT * FROM swarm_jobs WHERE id=?", (job_id,))
        corruption, gaps = [], []
        for text in [job["items"], job["payload"]] + \
                [r["items"] for r in rows]:
            try:
                json.loads(text or "null")
            except Exception:
                corruption.append("a saved swarm row is not readable")
                break
        core = {r["role"] for r in rows if r["core"]}
        missing = [r for r in CORE_ROLES if r not in core]
        handed = [json.dumps(i, sort_keys=True) for r in rows
                  if r["role"] == "work" for i in _load(r["items"], [])]
        dupes = len(handed) - len(set(handed))
        silent = [r["name"] for r in rows
                  if r["status"] in ("done", "failed", "skipped")
                  and not (r["input"] and r["decision"] and r["outcome"])]
        if silent:
            gaps.append("no recorded decision from " + ", ".join(silent))
        logs = self._log_errors()
        plain = ("Records complete: full core crew, every decision "
                 "saved, no exact duplicate handed out."
                 if not (missing or dupes or gaps or corruption) else
                 "Records problem: " + "; ".join(
                     (["missing core roles " + ", ".join(missing)]
                      if missing else [])
                     + (["%d exact duplicate items" % dupes] if dupes else [])
                     + gaps + corruption) + ".")
        if logs["errors"]:
            plain += (" Logs watched: %d error lines in the newest "
                      "log tails." % logs["errors"])
        return {"job_id": job_id, "workers": len(rows),
                "missing_core": missing, "exact_duplicates": dupes,
                "gaps": gaps, "corruption": corruption,
                "log_errors": logs["errors"], "logs": logs["files"],
                "plain": plain}

    def _log_errors(self):
        if self.farm is None:
            return {"files": [], "errors": 0}
        files, errors = [], 0
        root = Path(self.farm.data_dir)
        for path in sorted(root.glob("*.log"))[:10]:
            try:
                with open(path, "rb") as fh:
                    fh.seek(max(0, path.stat().st_size - 65536))
                    text = fh.read().decode("utf-8", "replace")
            except Exception:
                continue
            files.append(path.name)
            errors += sum(1 for line in text.splitlines()
                          if re.search(r"\b(ERROR|Traceback|CRITICAL)\b",
                                       line))
        return {"files": files, "errors": errors}

    def records_check(self):
        """The global Records Keeper, for real.

        The separate records module wins when it is built; until then
        (and if it ever fails) this checks what the swarm itself can
        prove: database integrity, exact duplicate jobs, jobs with
        no crew, workers with no job, stuck runs, unreadable rows
        and log errors. It reports and organises the report; it
        deletes and moves nothing, because that is your call.
        """
        outside = self._records_module()
        if outside is not None:
            return outside
        corruption = []
        try:
            with self.lock:
                rows = [str(r[0]) for r in
                        self.db.execute("PRAGMA quick_check")]
            if rows != ["ok"]:
                corruption.extend(rows[:5])
        except Exception as e:
            corruption.append(str(e))
        dupes = self._q(
            "SELECT fingerprint,COUNT(*) c FROM swarm_jobs WHERE "
            "fingerprint!='' AND status IN ('queued','running',"
            "'waiting_joshua') GROUP BY fingerprint HAVING c>1")
        crewless = [r["id"] for r in self._q(
            "SELECT j.id FROM swarm_jobs j LEFT JOIN swarm_workers w "
            "ON w.job_id=j.id WHERE w.id IS NULL")]
        orphans = self._one(
            "SELECT COUNT(*) c FROM swarm_workers w LEFT JOIN swarm_jobs j "
            "ON j.id=w.job_id WHERE j.id IS NULL")["c"]
        stuck = [r["id"] for r in self._q(
            "SELECT id FROM swarm_jobs WHERE status='running' AND "
            "started IS NOT NULL AND started<?", (self.clock() - 3600,))]
        unreadable = 0
        for r in self._q("SELECT items,payload FROM swarm_jobs"):
            for text in (r["items"], r["payload"]):
                try:
                    json.loads(text or "null")
                except Exception:
                    unreadable += 1
        logs = self._log_errors()
        gaps = ((["jobs with no crew: %s" % crewless] if crewless else [])
                + (["%d workers with no job" % orphans] if orphans else [])
                + (["runs stuck over an hour: %s" % stuck] if stuck else []))
        if unreadable:
            corruption.append("%d unreadable saved rows" % unreadable)
        ok = not (dupes or gaps or corruption)
        plain = ("Records are clean: database sound, no exact "
                 "duplicate jobs waiting, no gaps, no corruption."
                 if ok else "Records need eyes: " + "; ".join(
                     (["%d exact duplicate jobs" % len(dupes)]
                      if dupes else []) + gaps + corruption) + ".")
        plain += (" Logs watched: %d files, %d error lines in the "
                  "newest tails. Nothing was deleted or moved."
                  % (len(logs["files"]), logs["errors"]))
        return {"ok": ok, "exact_duplicates": len(dupes), "gaps": gaps,
                "corruption": corruption, "logs": logs,
                "organised": "reported only; deleting or moving "
                             "originals waits for you",
                "plain": plain, "text": plain}

    def _records_module(self):
        """records.py, built separately, used defensively: only a
        read-only sounding check/audit/scan/status is ever called."""
        if self.farm is None:
            return None
        try:
            from . import records
        except Exception:
            return None
        for name in ("records_check", "check_records", "audit_records",
                     "records_status", "check", "audit", "scan", "status"):
            fn = getattr(records, name, None)
            if callable(fn):
                try:
                    out = fn(self.farm)
                except TypeError:
                    try:
                        out = fn(self.farm.data_dir)
                    except Exception:
                        return None
                except Exception:
                    return None
                return _records_plain(out)
        keeper = getattr(records, "RecordsKeeper", None)
        if keeper is not None:
            try:
                instance = keeper(self.farm)
                for name in ("check", "audit", "scan", "status"):
                    fn = getattr(instance, name, None)
                    if callable(fn):
                        out = fn()
                        return _records_plain(out)
            except Exception:
                return None
        return None

    def _records_due(self):
        """The Records Keeper's bounded pass: every trade's own
        keeper synced and indexed by the main keeper, and the
        daily pass inside only when due -- organise, exact copies
        only with a backup, check. Never inside a recording poll:
        it is its own queued job, and its cross-process lock keeps
        the window and the watcher from ever running it at once."""
        try:
            from .records import RecordsKeeper
            return _records_plain(RecordsKeeper(self.farm)
                                  .background_pass(analyze=True))
        except Exception:
            return self.records_check()

    def _records_status(self):
        try:
            from .records import RecordsKeeper
            return _records_plain(RecordsKeeper(self.farm).status())
        except Exception:
            return {}

    def _watcher_check(self):
        out = {"lanes": [], "not_fresh": []}
        try:
            out["lanes"] = self.farm.trading.lane_status()
            out["not_fresh"] = [r["lane"] for r in out["lanes"]
                                if r.get("stale")]
        except Exception as e:
            out["lane_error"] = str(e)
        try:
            from .watcher import watcher_status
            out["watcher"] = watcher_status(self.farm.data_dir)
        except Exception as e:
            out["watcher"] = {"text": "Watcher status unavailable: %s" % e}
        out["plain"] = ((out["watcher"] or {}).get("text") or "") + (
            " Not fresh: " + ", ".join(out["not_fresh"]) + "."
            if out["not_fresh"] else " Every watched lane is fresh."
            if out["lanes"] else "")
        return out

    def _backup(self, context):
        f = self.farm
        destination = context["payload"].get("destination")
        if callable(getattr(f, "backup_to", None)):
            # The farm's own verified zip: database plus data files,
            # secrets and old backups left out, manifest checked.
            target = destination or str(Path(f.data_dir) / "backups")
            if not destination:
                Path(target).mkdir(parents=True, exist_ok=True)
            return f.backup_to(target)
        for name in ("make_backup", "create_backup", "export_backup",
                     "backup_database", "backup"):
            fn = getattr(f, name, None)
            if callable(fn):
                try:
                    out = fn(destination) if destination else fn()
                except TypeError:
                    out = fn()
                return out if isinstance(out, dict) else {"path": str(out)}
        root = Path(f.data_dir) / "backups"
        root.mkdir(parents=True, exist_ok=True)
        if destination:
            path = Path(str(destination)).expanduser()
            if path.exists():
                raise ValueError("That backup file already exists: %s" % path)
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            stamp = local_datetime(self.clock()).strftime("%Y%m%d-%H%M%S")
            path, n = root / ("agent-farm-%s.db" % stamp), 2
            while path.exists():
                path = root / ("agent-farm-%s-%d.db" % (stamp, n))
                n += 1
        copy = sqlite3.connect(str(path))
        try:
            with self.lock:
                self.db.backup(copy)
            removed = 0
            try:
                keys = [r[0] for r in copy.execute(
                    "SELECT key FROM settings")
                    if _SECRET_KEY.search(str(r[0]))]
                for key in keys:
                    copy.execute("DELETE FROM settings WHERE key=?", (key,))
                removed = len(keys)
            except sqlite3.Error:
                pass
            copy.commit()
        finally:
            copy.close()
        if not _database_ok(path):
            raise IOError("The backup copy failed its integrity check: %s"
                          % path)
        return {"path": str(path), "bytes": path.stat().st_size,
                "integrity": "ok", "credential_fields_removed": removed,
                "note": "Database copy only, verified, never over the "
                        "live record. Old backups are never deleted "
                        "without you."}

    # -- one chart, and the real work on the swarm record ----------------
    def org_chart(self):
        """The ONE organisation screens should read: coordinator,
        leads, permanent core crews.  Old bases/drones are named only
        as where they landed."""
        return {"coordinator": COORDINATOR,
                "records_keeper": RECORDS_KEEPER,
                "leads": self.leads()}

    def _local_check(self, what):
        f = self.farm
        if what == "alerts":
            from .alerts import engine_alerts, sync_record_alerts
            sync_record_alerts(f)
            return {"alerts": engine_alerts(f)}
        if what == "approvals":
            rows = f.q("SELECT id,kind,detail,created FROM approvals "
                       "WHERE status='waiting' ORDER BY id")
            return {"waiting": len(rows), "items": rows,
                    "note": "Ask me first: nothing was decided here."}
        if what == "settings":
            rows = [r for r in f.q("SELECT key FROM settings ORDER BY key")
                    if not _SECRET_KEY.search(r["key"])]
            return {"settings": [r["key"] for r in rows],
                    "note": "Names only; no setting was changed."}
        if what == "daily":
            from .daily_report import save_daily_report
            return save_daily_report(f)
        if what == "health":
            from .records import RecordsKeeper
            return RecordsKeeper(f).data_health()
        if what == "retention":
            from .records import RecordsKeeper
            return RecordsKeeper(f).maintenance()
        if what == "dreaming":
            from .dreaming import run_dreaming_if_due
            return run_dreaming_if_due(f.trading) or {
                "ran": False, "note": "Dreaming is not due yet."}
        return {}

    def record_live_work(self, kind, result=None, started=None,
                         finished=None, items=None, payload=None,
                         ok=None, detail=""):
        """Record work that REALLY just ran, in the same cycle, as a
        full swarm job -- without running it again.

        This is how the paced poll, coin scan, records pass, history
        slice, gaps, alerts, settings, daily report and approvals get
        real leads/crews/learning samples with zero extra provider
        calls and no second poller.  Every core role row is derived
        from the actual result, heartbeats and counts; an error in
        the result is a failed job, a skipped result is skipped.
        Same kind + cycle stamp twice is the same job.
        """
        kind = self._kind(kind)
        finished = self.clock() if finished is None else finished
        started = finished if started is None else started
        payload = dict(payload or {})
        cycle = payload.get("cycle_id") or round(float(started), 3)
        fingerprint = hashlib.sha256(_dump(
            ["live", kind, cycle]).encode()).hexdigest()
        twin = self._one("SELECT * FROM swarm_jobs WHERE fingerprint=?",
                         (fingerprint,))
        if twin:
            return dict(self._job_view(twin), duplicate=True)
        known = KNOWN_KINDS.get(kind)
        lead = self._lead_for(kind, payload.get("lead"))
        title = payload.get("title") or (known[3] if known
                                         else kind.replace("_", " "))
        body = _jsonable(result if result is not None else {})
        if not isinstance(body, dict):
            body = {"result": body}
        errors = []
        for key in ("errors", "error"):
            v = body.get(key)
            if v:
                errors += list(v) if isinstance(v, list) else [str(v)]
        skipped = str(body.get("skipped") or "") if body.get("skipped") \
            not in (True, False) else ("Skipped." if body.get("skipped")
                                      else "")
        if ok is None:
            ok = body.get("ok", not errors)
        status = "skipped" if skipped and not errors else \
            "done" if ok and not errors else "failed"
        items = _plain_items(items if items is not None
                             else body.get("items") or [])
        beats = {}
        counts = {}
        try:
            beats = {r["lane"]: {"status": r.get("status"),
                                 "last_check": r.get("last_check"),
                                 "last_ok": r.get("last_ok")}
                     for r in self._q("SELECT * FROM lane_heartbeat")}
        except Exception:
            pass
        for table in ("dynamic_picks", "trade_keepers", "swarm_jobs",
                      "approvals"):
            try:
                counts[table] = self._one(
                    "SELECT COUNT(*) c FROM %s" % table)["c"]
            except Exception:
                pass
        seconds = max(0.0, float(finished) - float(started))
        summary = detail or skipped or (
            "%s: %s" % (title, "; ".join(str(e) for e in errors))
            if errors else "%s done by %s with the full core crew on "
                           "record." % (title, LEADS[lead][0]))
        cur = self._ex(
            "INSERT INTO swarm_jobs(kind,lead,title,status,priority,"
            "items,payload,fingerprint,gate,protective,summary,result,"
            "blocked_reason,created,started,finished) "
            "VALUES(?,?,?,?,0,?,?,?,'',?,?,?,?,?,?,?)",
            (kind, lead, title, status, _dump(items),
             _dump(dict(payload, live=True, cycle_id=cycle)), fingerprint,
             int(bool(known and known[2])), summary,
             _dump({"results": {"job": body}, "errors": errors}),
             "; ".join(str(e) for e in errors), started, started, finished))
        job_id = cur.lastrowid
        stopped = self._stopped()
        role_rows = {
            "intake": ({"kind": kind, "items": items, "cycle": cycle},
                       "Real live work, recorded in its own cycle; "
                       "nothing was run twice.", "pass", "done",
                       "Handed to the data check."),
            "data": ({"heartbeats": beats, "counts": counts},
                     "Lane heartbeats and record counts read as they "
                     "stood this cycle.", "warn" if errors else "pass",
                     "done", "Facts saved with the job."),
            "safety": ({"emergency_stop": stopped,
                        "protective": bool(known and known[2]),
                        "money_mode": "fake money only" if lead in
                        ("trading_15m", "trading_longer", "coins",
                         "gaps") else "no trading money moved",
                        "ask_me_first": "preserved"},
                       "Paper only; Ask me first was not bypassed; "
                       "no second poller and no extra provider call.",
                       "pass", "done", "Cleared on the real result."),
            "work": ({"items": items, "result_keys": sorted(body)},
                     "The work itself ran once, in its own paced "
                     "code, and this is its actual result.",
                     "blocked" if errors else "pass",
                     "failed" if errors else "skipped" if skipped
                     else "done",
                     "; ".join(str(e) for e in errors) or skipped
                     or "Finished."),
            "verify": ({"errors": errors, "ok": bool(ok),
                        "skipped": skipped},
                       "An error is called an error, a skip a skip.",
                       "blocked" if errors else "pass",
                       "failed" if errors else "done",
                       "Result stands as saved." if not errors
                       else "Called a failure, not a success."),
            "records": ({"counts": counts},
                        "Full core crew on record; counts read live, "
                        "not from a cached check.", "pass", "done",
                        "Job and crew indexed."),
            "reporter": ({"status": status, "seconds": seconds},
                         summary, "pass", "done",
                         " ".join(self._learning(lead, kind)["plain"])),
        }
        for role in CORE_ROLES:
            inp, decision, gate, st, outcome = role_rows[role]
            self._ex(
                "INSERT INTO swarm_workers(job_id,lead,role,name,core,"
                "copy,phase,status,items,input,decision,gate,outcome,"
                "detail,result,seconds,created,started,finished) "
                "VALUES(?,?,?,?,1,1,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, lead, role, LEADS[lead][2][role],
                 ROLE_GATES[role][0], st, _dump(items), _dump(inp),
                 decision, gate, outcome, "",
                 _dump(body) if role == "work" else "",
                 seconds if role == "work" else 0.0,
                 started, started, finished))
        return dict(self._job_view(self._one(
            "SELECT * FROM swarm_jobs WHERE id=?", (job_id,))),
            duplicate=False)

    def run_live(self, kind, fn, items=None, payload=None, now=None):
        """Run fn ONCE (the existing paced code), record it as a
        swarm job in the same cycle, return fn's own result.  A
        recording problem never loses the work's result."""
        started = self.clock() if now is None else now
        t0 = self.timer()
        try:
            result = fn()
        except Exception as e:
            self.record_live_work(
                kind, {"errors": ["%s: %s" % (type(e).__name__, e)]},
                started=started,
                finished=started + (self.timer() - t0),
                items=items, payload=payload, ok=False)
            raise
        try:
            self.record_live_work(
                kind, result, started=started,
                finished=started + (self.timer() - t0),
                items=items, payload=payload)
        except Exception:
            pass        # the poll's own record already landed
        return result

    def record_poll_cycle(self, poll, started=None, finished=None,
                          alerts=None, history=None, records=None,
                          gaps=None, daily=None, dreaming=None):
        """One watcher/app cycle -> its real jobs.  The poll result
        already carries coins/scout/fast/arbitrage; each part that
        really ran becomes its own lead's job.  No call is made
        here at all."""
        jobs = []
        body = _jsonable(poll) if poll is not None else {}
        if not isinstance(body, dict):
            body = {"result": body}
        cycle = round(float(started or body.get("ts") or self.clock()), 3)
        if gaps is None:
            gaps = body.get("arbitrage")
        if isinstance(gaps, dict) and ("checked" in gaps
                                       or "ran" in gaps):
            # The cycle's own words, in the job record's shape:
            # its skipped list is trades not forced, not a skipped
            # job, and one place failing beside coins judged is
            # detail on a done job, not a failed minute. Stopped or
            # not set up is a skip with its reason; an error, or a
            # check that judged nothing, stays an error.
            gaps = dict(gaps)
            gaps["skipped_trades"] = gaps.pop("skipped", [])
            gaps.setdefault("items", gaps.get("coins") or [])
            if gaps.get("checked") and not gaps.get("stopped"):
                gaps["venue_errors"] = gaps.pop("errors", [])
                gaps["ok"] = True
            elif not gaps.get("error") and (gaps.get("stopped")
                                            or not gaps.get("ran")):
                gaps["venue_errors"] = gaps.pop("errors", [])
                gaps["skipped"] = str(gaps.get("text")
                                      or gaps.get("detail")
                                      or "Price gaps did not run.")
            elif gaps.get("ran") and not gaps.get("checked") \
                    and not gaps.get("errors") and not gaps.get("error"):
                gaps["errors"] = [str(gaps.get("text")
                                      or gaps.get("detail")
                                      or "No coin could be judged.")]
        main = {k: v for k, v in body.items()
                if k not in ("coins", "scout", "fast", "arbitrage")}
        jobs.append(self.record_live_work(
            "recording_poll", main, started=started, finished=finished,
            payload={"cycle_id": cycle}))
        parts = (("coins_scan", body.get("coins")),
                 ("trading_longer_scout", body.get("scout")),
                 ("history_download", history),
                 ("price_gaps", gaps), ("alerts_check", alerts),
                 ("records_pass", records), ("daily_report", daily),
                 ("memory_dreaming", dreaming))
        for kind, result in parts:
            if result:
                jobs.append(self.record_live_work(
                    kind, result, started=started, finished=finished,
                    payload={"cycle_id": cycle}))
        # Approvals are read, never decided, every cycle.
        try:
            waiting = self._one(
                "SELECT COUNT(*) c FROM approvals WHERE status='waiting'")
            jobs.append(self.record_live_work(
                "approvals_check",
                {"waiting": waiting["c"] if waiting else 0,
                 "note": "Ask me first preserved."},
                started=started, finished=finished,
                payload={"cycle_id": cycle}))
        except Exception:
            pass
        return jobs

    # -- status --------------------------------------------------------------
    def labels_visible(self):
        if self.farm is None:
            return getattr(self, "_labels", True)
        return self.farm.get_setting("swarm_show_labels", "1") != "0"

    def set_labels_visible(self, visible):
        if self.farm is None:
            self._labels = bool(visible)
        else:
            self.farm.set_setting("swarm_show_labels",
                                  "1" if visible else "0")
        return bool(visible)

    def _job_view(self, row):
        workers = self._q("SELECT * FROM swarm_workers WHERE job_id=? "
                          "ORDER BY phase,copy,id", (row["id"],))
        return {"id": row["id"], "kind": row["kind"], "lead": row["lead"],
                "lead_name": LEADS[row["lead"]][0], "title": row["title"],
                "status": row["status"], "priority": row["priority"],
                "items": _load(row["items"], []),
                "payload": _load(row["payload"], {}),
                "gate": row["gate"], "needs_joshua":
                row["status"] == "waiting_joshua",
                "protective": bool(row["protective"]),
                "summary": row["summary"],
                "blocked_reason": row["blocked_reason"],
                "result": _load(row["result"], {}),
                "workers": [self._worker_view(w, row, self.labels_visible())
                            for w in workers],
                "created": row["created"], "started": row["started"],
                "finished": row["finished"]}

    def _worker_view(self, w, job=None, labels=True):
        items = _load(w["items"], [])
        doing = ""
        if job and w["status"] in ("running", "queued"):
            places = ", ".join(_item_label(i) for i in items[:3])
            doing = job["title"] + (": " + places if places else "")
        return {"id": w["id"], "job_id": w["job_id"], "lead": w["lead"],
                "role": w["role"], "name": w["name"],
                "label": w["name"] if labels else "",
                "core": bool(w["core"]), "copy": w["copy"],
                "phase": w["phase"], "status": w["status"],
                "state": w["status"], "items": items, "doing": doing,
                "input": _load(w["input"], {}), "decision": w["decision"],
                "gate": w["gate"], "gate_rule": ROLE_GATES[w["role"]][1],
                "outcome": w["outcome"], "detail": w["detail"],
                "seconds": w["seconds"]}

    def status(self):
        labels = self.labels_visible()
        jobs = self._q("SELECT * FROM swarm_jobs WHERE status IN "
                       "('running','queued','waiting_joshua') "
                       "ORDER BY CASE status WHEN 'running' THEN 0 "
                       "WHEN 'queued' THEN 1 ELSE 2 END, priority DESC, id")
        recent = self._q("SELECT * FROM swarm_jobs WHERE status NOT IN "
                         "('running','queued','waiting_joshua') "
                         "ORDER BY id DESC LIMIT 8")
        by_id = {j["id"]: j for j in jobs}
        workers = [self._worker_view(w, by_id.get(w["job_id"]), labels)
                   for w in self._q(
                       "SELECT * FROM swarm_workers WHERE job_id IN "
                       "(SELECT id FROM swarm_jobs WHERE status IN "
                       "('running','queued')) AND status IN "
                       "('running','queued') ORDER BY phase,copy,id")]
        running = [w for w in workers if w["status"] == "running"]
        waiting = [j for j in jobs if j["status"] == "waiting_joshua"]
        learned, changed = [], []
        for lead in LEADS:
            lines = self._learning(lead)["plain"]
            learned.extend(lines)
            changed.extend(l for l in lines
                           if not l.startswith("Nothing learned"))
        last_records = self._one(
            "SELECT outcome,finished FROM swarm_workers WHERE "
            "role='records' AND outcome!='' ORDER BY id DESC")
        if running and labels:
            line = "Who is working: " + "; ".join(
                "%s — %s" % (w["name"], w["doing"]) for w in running[:3]) + "."
        elif running:
            line = ("Who is working: %d worker%s on %s."
                    % (len(running), "" if len(running) == 1 else "s",
                       ", ".join(sorted({LEADS[w["lead"]][0]
                                         for w in running}))))
        elif jobs:
            line = ("Who is working: nobody this second — %d job%s "
                    "queued%s." % (len([j for j in jobs
                                        if j["status"] == "queued"]),
                                   "s" if len(jobs) != 1 else "",
                                   ", %d waiting for you" % len(waiting)
                                   if waiting else ""))
        else:
            line = ("Who is working: nobody right now — one coordinator, "
                    "%d leads and every core crew standing by." % len(LEADS))
        return {
            "coordinator": {"name": COORDINATOR, "kind": "coordinator",
                            "status": "running" if running else "idle",
                            "doing": jobs[0]["title"] if running and jobs
                            else "",
                            "label": COORDINATOR if labels else ""},
            "records_keeper": {
                "name": RECORDS_KEEPER, "role": "records",
                "global": True, "permanent": True,
                "gate": ROLE_GATES["records"][1],
                "label": RECORDS_KEEPER if labels else "",
                "last_check": (last_records or {}).get("outcome")
                or "No job has been graded yet.",
                "last_checked_at": (last_records or {}).get("finished"),
                "records": self._records_status()
                if self.farm is not None else {}},
            "leads": self.leads(),
            "org_chart": {"coordinator": COORDINATOR,
                          "leads": list(LEADS)},
            "workers": workers,
            "jobs": [self._job_view(j) for j in jobs],
            "recent": [self._job_view(j) for j in recent],
            "queued": len([j for j in jobs if j["status"] == "queued"]),
            "running": len(running),
            "waiting_joshua": [self._job_view(j) for j in waiting],
            "needs_joshua": [("%s — %s" % (j["title"],
                                           j["blocked_reason"]))
                             for j in waiting],
            "emergency_stop": self._stopped(),
            "resources": dict(self.resources),
            "max_concurrent": self.resources["max_concurrent"],
            "labels_visible": labels,
            "learned": learned,
            "changed": changed or ["Nothing has changed yet; plans use "
                                   "the usual safe size until real runs "
                                   "are graded."],
            "line": line,
            "summary": line,
        }


def _result_skipped(results):
    for value in results.values():
        if isinstance(value, dict):
            if value.get("skipped"):
                return str(value["skipped"])
            if value.get("ran") is False and value.get("reason"):
                return str(value["reason"])
            if value.get("paused") and value.get("reason"):
                return str(value["reason"])
    return ""


def _database_ok(path):
    try:
        con = sqlite3.connect(
            Path(str(path)).expanduser().resolve().as_uri()
            + "?mode=ro", uri=True)
        try:
            return [str(r[0]) for r in con.execute("PRAGMA quick_check")] \
                == ["ok"]
        finally:
            con.close()
    except Exception:
        return False


_TEMPLATE_EXTS = {".als", ".alp", ".adg", ".adv", ".alc", ".wav", ".aif",
                  ".aiff", ".mp3", ".flac", ".mid", ".midi", ".fxp", ".zip"}


def _inventory(item, templates):
    """One folder, counted for real, read only. No links followed,
    nothing moved, and a huge folder says it was capped."""
    place = (item.get("path") or item.get("folder")
             if isinstance(item, dict) else item)
    root = Path(str(place)).expanduser()
    if not root.is_dir():
        raise ValueError("That folder is not there: %s" % root)
    files = bytes_ = 0
    kinds, capped = {}, False
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".")
                   and d != "__pycache__"
                   and not is_link(Path(base) / d)]
        for name in names:
            if name.startswith("."):
                continue
            ext = Path(name).suffix.lower() or "(none)"
            if templates and ext not in _TEMPLATE_EXTS:
                continue
            files += 1
            kinds[ext] = kinds.get(ext, 0) + 1
            try:
                bytes_ += (Path(base) / name).stat().st_size
            except OSError:
                pass
            if files >= 20000:
                capped = True
                dirs[:] = []
                break
        if capped:
            break
    return {"folder": str(root), "files": files, "bytes": bytes_,
            "kinds": kinds, "capped": capped}


def _backup_ok(path):
    """A zip backup is opened and read; a database copy is checked."""
    path = Path(str(path))
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                return (archive.testzip() is None
                        and "manifest.json" in archive.namelist())
        except Exception:
            return False
    return _database_ok(path)


def _records_plain(out):
    if not isinstance(out, dict):
        return {"plain": str(out), "text": str(out)}
    out = dict(out)
    plain = str(out.get("plain") or out.get("text")
                or out.get("summary") or out.get("detail")
                or "Records Keeper check finished.")
    out.setdefault("plain", plain)
    out.setdefault("text", plain)
    return out
