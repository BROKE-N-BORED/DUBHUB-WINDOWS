"""The Records Keeper: one true copy of every recorded log.

A fundamental role in the hive, whatever the job size. It watches
the recorded logs, organises them so they can be read by lane,
market, time, trade, role and outcome, flags gaps, stale lanes,
orphans and corruption, and removes exact copies only.

The safety rules are the whole point, so they are stated here and
kept in code, not in a promise:

* Exact means exact. A row is a copy only when every saved field
  except its own id matches, NULLs included -- for a role record
  that is pick, place in the chain, role, verdict, reason, numbers
  and time; for a snapshot or a scan it is every price, size,
  source and time. The field list is read from the table itself,
  so a column added later (a worker name, say) is part of the
  comparison at once: two rows that differ there are two records.
  Each exact record has a SHA-256 hash over its table and typed
  fields, and that hash is its unique key in the keeper's audit.
* Only log tables are ever cleaned: dynamic_roles,
  kalshi_snapshots, scout_snapshots, spot_scans and arb_scans.
  Trades are never deleted, however alike they look -- picks,
  paper trades, orders, campaigns and fills are evidence, and an
  exact-looking trade is flagged for a person, not removed.
  trading_audit is hash-chained, so a repeated entry is flagged
  and the chain is checked, never cut. Messages keep their time
  to the second, so the same words twice may be real: flagged
  only. Order books are pointed at by paper orders, so they stay.
* No live table gains a UNIQUE index. That would turn the next
  honest duplicate insert into a crash in the middle of a poll;
  the keeper cleans copies after the fact instead.
* A verified SQLite backup lands in data_dir/records-backups
  before anything is removed, compacted or archived away, and
  cleanup without one is refused. Every removal is written to
  records_audit with the hash, the row kept, the ids removed and
  the record itself. If the database fails its integrity check,
  nothing is removed at all.
* Archiving copies old snapshots and scans to their own verified
  database and, by default, removes nothing. Removing them from
  the main record takes an explicit remove=True and a backup,
  and downloaded history stays unless include_historical=True,
  because backtests read it. VACUUM happens only when compact()
  is called by name.

Use, for whoever wires this in::

    keeper = RecordsKeeper(farm)     # cheap: one small table
    keeper.check()                   # duplicates, gaps, stale,
                                     # orphans, chain, integrity
    keeper.clean()                   # exact copies only, backed up
    keeper.organize()                # indexes and reading views
    keeper.status()                  # cheap, for a screen refresh
    keeper.run_due(now)              # daily: organise, clean, check
    keeper.archive(older_than_days=90)            # copy only
    keeper.archive(older_than_days=90, remove=True)
    keeper.compact()                 # explicit VACUUM, backed up

run_due does a full integrity check and, the first time, builds
indexes, so call it from a quiet moment (startup, the watcher's
idle minute), not inside a recording poll with a minute to live.
Every result is a plain dict with a plain "text" line; the numbers
behind it sit in the same dict for Show details. No network, no
model, no trade is ever changed here.
"""
from .timeutil import local_date, local_datetime, parse_saved_time
from .platform_layer import lock_handle, unlock_handle
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, time as day_time, timedelta
from pathlib import Path

# The only tables cleanup may touch: recorded logs nothing points
# at by id. Everything else is evidence a person judges.
EXACT_TABLES = ("dynamic_roles", "kalshi_snapshots", "scout_snapshots",
                "spot_scans", "arb_scans", "polymarket_snapshots")
ARCHIVE_TABLES = ("kalshi_snapshots", "scout_snapshots", "spot_scans",
                  "arb_scans")
# Flagged, never removed. trading_audit is compared on its content
# only, because its chain hashes differ by design.
FLAGGED_TABLES = {
    "trading_audit": ("ts", "book", "kind", "reason", "payload"),
    "messages": None,
    "dynamic_picks": None,
    "kalshi_paper": None,
}
FLAGGED_WHY = {
    "trading_audit": "The audit is hash-chained, so it is never cut.",
    "messages": "Message times stop at the second, so the same words "
                "twice may be real.",
    "dynamic_picks": "A pick is a trade record; only a person removes one.",
    "kalshi_paper": "A paper trade is evidence; only a person removes one.",
}
CHECK_INTERVAL_SECONDS = 86400     # the daily records pass
# BACKSTOP only: a failed pass fires its alert at the moment it
# fails (run_due, events.py); this hour is just when the retry
# happens if nothing sooner triggers a pass.
RETRY_SECONDS = 3600               # after a failed pass, not every poll
# The database-size EVENT (events.py): when the file's free
# pages -- space deleted rows left behind, reclaimable by the
# keeper's pass -- cross BOTH of these measured lines, and the
# file has also grown DB_GROWTH_STEP_BYTES past the size at
# which the last threshold pass ran, the threshold itself is
# the trigger: an alert fires and a maintenance pass runs on
# the event, instead of the growth waiting for the daily pass
# to notice it. The daily pass remains the backstop.
DB_FREELIST_MIN_BYTES = 128 * 1024 * 1024      # 128 MiB freeable
DB_FREELIST_MIN_FRACTION = 0.20                # and 20% of the file
DB_GROWTH_STEP_BYTES = 128 * 1024 * 1024       # per threshold pass
# Fallback only, for a farm with no trading hive attached; the live
# thresholds come from farm.trading.lane_status() when it exists.
LANE_STALE_SECONDS = {"kalshi-5m": 360, "kalshi-15m": 180,
                      "kalshi-longer": 900, "coins": 900}
COUNT_TABLES = ("dynamic_picks", "dynamic_roles", "trade_keepers",
                "trade_records", "trade_record_index", "kalshi_windows",
                "kalshi_snapshots", "kalshi_orderbooks", "kalshi_paper",
                "kalshi_paper_orders", "scout_markets", "scout_snapshots",
                "spot_scans", "arb_scans", "spot_campaigns", "spot_fills",
                "polymarket_markets", "polymarket_snapshots",
                "polymarket_orderbooks", "polymarket_shadow",
                "polymarket_signals",
                "trading_audit", "messages", "lane_heartbeat",
                "swarm_jobs", "swarm_workers", "records_audit")

SCHEMA = """
CREATE TABLE IF NOT EXISTS records_audit(
 id INTEGER PRIMARY KEY, ts REAL, kind TEXT, table_name TEXT,
 record_hash TEXT, kept_id INTEGER, removed_ids TEXT,
 backup_path TEXT, record TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS records_audit_time
 ON records_audit(kind, ts);
CREATE INDEX IF NOT EXISTS records_audit_hash
 ON records_audit(record_hash);
"""

# -- the Records Keeper hierarchy ---------------------------------------
# your exact order: every trade/pick, however small, has its OWN
# Records Keeper in its fundamental core crew, and the main
# coordinator's Records Keeper receives and indexes every trade
# record. The trade keeper owns one complete, ordered, hash-chained
# record (the data it was judged on, every role/gate/check, its plan,
# fills, fees, campaign, approvals/alerts, outcome and lesson),
# drops exact copies inside that trade only and flags its gaps. The
# main keeper only indexes metadata about that record -- lane, market,
# state, entry count, head hash, gaps -- and never writes, edits or
# deletes a trade's evidence. Append-only: a changed pick is a new
# snapshot entry, never a rewrite of the old one.
MAIN_RECORDS_KEEPER = "Main Coordinator Records Keeper"
TRADE_RECORDS_KEEPER = "Records Keeper"
TRADE_SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_keepers(
 pick_id INTEGER PRIMARY KEY, role TEXT, keeper TEXT,
 reports_to TEXT, assigned_ts REAL, updated_ts REAL,
 entry_count INTEGER DEFAULT 0, head_hash TEXT DEFAULT '',
 gaps_json TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS trade_records(
 id INTEGER PRIMARY KEY, pick_id INTEGER, seq INTEGER, kind TEXT,
 source_table TEXT, source_id INTEGER, ts REAL, summary TEXT,
 payload TEXT, content_hash TEXT, prev_hash TEXT, hash TEXT,
 recorded_ts REAL,
 UNIQUE(pick_id, seq), UNIQUE(pick_id, content_hash));
CREATE INDEX IF NOT EXISTS trade_records_pick
 ON trade_records(pick_id, seq);
CREATE INDEX IF NOT EXISTS trade_records_kind
 ON trade_records(kind, ts);
CREATE TABLE IF NOT EXISTS trade_record_index(
 pick_id INTEGER PRIMARY KEY, keeper TEXT, lane TEXT, symbol TEXT,
 rule TEXT, state TEXT, created REAL, outcome_ts REAL, dollars REAL,
 pnl REAL, entry_count INTEGER DEFAULT 0, head_hash TEXT DEFAULT '',
 gaps_json TEXT DEFAULT '[]', indexed_ts REAL);
CREATE INDEX IF NOT EXISTS trade_record_index_lane
 ON trade_record_index(lane, symbol, created);
CREATE INDEX IF NOT EXISTS trade_record_index_state
 ON trade_record_index(state, outcome_ts);
CREATE TABLE IF NOT EXISTS trade_record_dirty(
 pick_id INTEGER PRIMARY KEY, reason TEXT, dirty_ts REAL);
CREATE TABLE IF NOT EXISTS trade_record_sync_state(
 pick_id INTEGER PRIMARY KEY, role_max_id INTEGER DEFAULT 0,
 campaign_last_ts REAL, synced_ts REAL);
CREATE TABLE IF NOT EXISTS lane_gap_ledger(
 id INTEGER PRIMARY KEY, lane TEXT, start_ts REAL, end_ts REAL,
 seconds REAL, status TEXT, detail TEXT,
 UNIQUE(lane, start_ts));
CREATE INDEX IF NOT EXISTS lane_gap_ledger_lane
 ON lane_gap_ledger(lane, start_ts);
"""
# The data a pick was judged on. These fields never change after the
# pick is made, so they are the trade record's first entry; everything
# that does change arrives later as its own snapshot.
_PICK_DATA_FIELDS = ("id", "created", "lane", "symbol", "rule", "side",
                     "group_key", "price", "model_prob",
                     "calibrated_prob", "edge", "uncertainty",
                     "liquidity", "numbers")
# The pick core crew (picks.ROLES spelling; kept here to avoid a
# circular import).  A veto must leave a "not reached" row for the
# rest -- lane A writes those; the keeper flags their absence.
PICK_CORE_ROLES = ("Coordinator", "Eyes/Data", "Data Check", "Scanner",
                   "Market State", "Timeframe", "Analyst/Fair Value",
                   "Timing/Opportunity", "Strategy", "Fees/Liquidity",
                   "Accuracy/History", "Portfolio", "Risk",
                   "Sizing/Allocator", "Exit Manager",
                   "Paper Execution", "Grader", "Memory/Dreaming")
LANE_LABELS_PLAIN = {"kalshi-5m": "5-minute", "kalshi-15m": "15-minute",
                     "kalshi-longer": "Longer markets",
                     "kalshi-history": "History", "coins": "Coins",
                     "watcher": "Background watcher"}


def plain_lane(lane):
    return LANE_LABELS_PLAIN.get(str(lane), str(lane or "A lane")
                                 .replace("-", " ").replace("_", " ").title())


def money_plain(value):
    value = float(value or 0)
    return "-$%.2f" % abs(value) if value < 0 else "$%.2f" % value


def mark_trade_dirty(db, pick_id, reason="changed", now=None):
    """The one-line hook every mutation path can call (grade, fill,
    no_fill, campaign, approval).  Detection in dirty_pick_ids()
    also catches paths that forget, so this is speed, not a crutch."""
    now = time.time() if now is None else now
    db.execute("CREATE TABLE IF NOT EXISTS trade_record_dirty("
               "pick_id INTEGER PRIMARY KEY, reason TEXT, dirty_ts REAL)")
    db.execute("INSERT INTO trade_record_dirty(pick_id,reason,dirty_ts) "
               "VALUES(?,?,?) ON CONFLICT(pick_id) DO UPDATE SET "
               "reason=excluded.reason,dirty_ts=excluded.dirty_ts",
               (pick_id, str(reason), now))


def dirty_pick_ids(db, limit=None):
    """Picks whose keeper is missing or provably behind, dirty first.

    Behind means: queued dirty, no keeper/index/sync state, index
    state/outcome/pnl/dollars differ from the pick, a role row newer
    than the sync watermark, or a campaign updated since the sync.
    No newest-100 window: an old coin graded hours later is found.
    """
    if not _has_table(db, "dynamic_picks"):
        return []
    db.executescript(TRADE_SCHEMA)
    campaign = ("EXISTS (SELECT 1 FROM spot_campaigns c WHERE "
                "p.lane='coins' AND c.id=p.external_id AND COALESCE(c.last_ts,c.started) > "
                "COALESCE(s.campaign_last_ts,0))"
                if _has_table(db, "spot_campaigns") else "0")
    roles = ("COALESCE((SELECT MAX(id) FROM dynamic_roles r WHERE "
             "r.pick_id=p.id),0) > COALESCE(s.role_max_id,0)"
             if _has_table(db, "dynamic_roles") else "0")
    sql = (
        "SELECT p.id, CASE WHEN d.pick_id IS NOT NULL THEN 0 "
        "WHEN k.pick_id IS NULL OR i.pick_id IS NULL THEN 1 "
        "WHEN p.state IN ('judging','pending','open') THEN 2 ELSE 3 END "
        "AS pri FROM dynamic_picks p "
        "LEFT JOIN trade_keepers k ON k.pick_id=p.id "
        "LEFT JOIN trade_record_index i ON i.pick_id=p.id "
        "LEFT JOIN trade_record_dirty d ON d.pick_id=p.id "
        "LEFT JOIN trade_record_sync_state s ON s.pick_id=p.id "
        "WHERE d.pick_id IS NOT NULL OR k.pick_id IS NULL "
        "OR i.pick_id IS NULL OR s.pick_id IS NULL "
        "OR i.state IS NOT p.state OR i.outcome_ts IS NOT p.outcome_ts "
        "OR i.pnl IS NOT p.pnl OR i.dollars IS NOT p.dollars "
        "OR %s OR %s ORDER BY pri, p.id" % (roles, campaign))
    if limit:
        sql += " LIMIT %d" % int(limit)
    return [r[0] for r in db.execute(sql)]


def _dicts(cur):
    cols = [d[0] for d in cur.description or ()]
    return [dict(zip(cols, tuple(r))) for r in cur.fetchall()]


def _has_table(db, name):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone())


def assign_trade_keeper(db, pick_id, now=None):
    """This pick's own Records Keeper, in its core crew from birth.

    No commit and no lock here: the caller owns the transaction, so
    in evaluate() the keeper and the pick land together or not at
    all -- a pick with no keeper cannot be committed by that path,
    however small the trade. Idempotent for picks made before this
    hierarchy existed."""
    now = time.time() if now is None else now
    keeper = "%s (pick %s)" % (TRADE_RECORDS_KEEPER, pick_id)
    db.execute(
        "INSERT OR IGNORE INTO trade_keepers(pick_id,role,keeper,"
        "reports_to,assigned_ts,updated_ts) VALUES(?,?,?,?,?,?)",
        (pick_id, TRADE_RECORDS_KEEPER, keeper, MAIN_RECORDS_KEEPER,
         now, now))
    return keeper


def _entry_hash(pick_id, seq, kind, content, prev):
    return hashlib.sha256(("%s|%s|%s|%s|%s" % (
        prev or "", pick_id, seq, kind, content)).encode()).hexdigest()


def _append_trade_entries(db, pick_id, events, now):
    """Append unseen events to one trade's record, in event order.

    Exact means exact, the keeper's one rule: an event whose kind and
    every payload field already sit in this trade's record is a copy
    and is ignored (the UNIQUE index says so too); one field
    different -- a later check, another fee, a changed reason -- is
    distinct evidence and stays. Nothing is ever deleted here."""
    have = {r[0] for r in db.execute(
        "SELECT content_hash FROM trade_records WHERE pick_id=?",
        (pick_id,))}
    last = db.execute(
        "SELECT seq,hash FROM trade_records WHERE pick_id=? "
        "ORDER BY seq DESC LIMIT 1", (pick_id,)).fetchone()
    seq, prev = (last[0], last[1] or "") if last else (0, "")
    added = copies = 0
    for event in sorted(events, key=lambda e: (
            e["ts"] is None, e["ts"] or 0.0, e["priority"],
            e["source_id"] or 0)):
        content = record_hash("trade_records:" + event["kind"],
                              event["payload"])
        if content in have:
            copies += 1
            continue
        seq += 1
        digest = _entry_hash(pick_id, seq, event["kind"], content, prev)
        db.execute(
            "INSERT INTO trade_records(pick_id,seq,kind,source_table,"
            "source_id,ts,summary,payload,content_hash,prev_hash,hash,"
            "recorded_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (pick_id, seq, event["kind"], event["source_table"],
             event["source_id"], event["ts"], event["summary"],
             json.dumps(_jsonable(event["payload"]), default=str,
                        sort_keys=True),
             content, prev, digest, now))
        have.add(content)
        prev = digest
        added += 1
    return added, copies


def _trade_events(db, pick):
    """Every saved thing that belongs to this one trade, read from
    the tables that own it. Missing tables (an older farm) are a
    smaller record, not an error."""
    pid, created = pick["id"], pick.get("created")
    events = [{"kind": "data", "source_table": "dynamic_picks",
               "source_id": pid, "ts": created, "priority": 0,
               "summary": "The data this pick was judged on.",
               "payload": {k: pick.get(k) for k in _PICK_DATA_FIELDS}}]
    events.append({"kind": "keeper", "source_table": "trade_keepers",
                   "source_id": pid, "ts": created, "priority": 5,
                   "summary": "Records Keeper (pick %s) holds this "
                              "trade's complete ordered record." % pid,
                   "payload": {"pick_id": pid, "role": TRADE_RECORDS_KEEPER,
                               "reports_to": MAIN_RECORDS_KEEPER}})
    roles = []
    if _has_table(db, "dynamic_roles"):
        roles = _dicts(db.execute(
            "SELECT * FROM dynamic_roles WHERE pick_id=? ORDER BY id",
            (pid,)))
        for r in roles:
            # The role row's own id is not evidence: two rows alike
            # in every other field are one exact copy, not two checks.
            events.append({
                "kind": "role", "source_table": "dynamic_roles",
                "source_id": r["id"], "ts": r.get("ts"), "priority": 20,
                "summary": "%s: %s. %s" % (r.get("role"),
                                           r.get("verdict"),
                                           r.get("reason") or ""),
                "payload": {k: v for k, v in r.items() if k != "id"}})
    if pick.get("plan"):
        events.append({"kind": "plan", "source_table": "dynamic_picks",
                       "source_id": pid, "ts": created, "priority": 15,
                       "summary": "This trade's own loss, pause and "
                                  "profit plan.",
                       "payload": {"pick_id": pid,
                                   "plan": pick["plan"]}})
    external = pick.get("external_id")
    campaign = None
    if pick.get("lane") == "coins" and external is not None and _has_table(db, "spot_campaigns"):
        rows = _dicts(db.execute(
            "SELECT * FROM spot_campaigns WHERE id=?", (external,)))
        campaign = rows[0] if rows else None
        if campaign:
            events.append({
                "kind": "campaign", "source_table": "spot_campaigns",
                "source_id": campaign["id"],
                "ts": campaign.get("last_ts") or campaign.get("started"),
                "priority": 85,
                "summary": "Coin campaign %s: $%.2f in, $%.4f fees, "
                           "$%.2f realized." % (
                               campaign.get("state"),
                               campaign.get("start_money") or 0,
                               campaign.get("fees") or 0,
                               campaign.get("realized") or 0),
                "payload": campaign})
    if pick.get("lane") == "coins" and external is not None and _has_table(db, "spot_fills"):
        for r in _dicts(db.execute(
                "SELECT * FROM spot_fills WHERE campaign_id=? "
                "ORDER BY ts, id", (external,))):
            events.append({
                "kind": "fill", "source_table": "spot_fills",
                "source_id": r["id"], "ts": r.get("ts"), "priority": 30,
                "summary": "%s %g at $%.4f, $%.4f fee. %s" % (
                    r.get("side"), r.get("quantity") or 0,
                    r.get("price") or 0, r.get("fee") or 0,
                    r.get("reason") or ""),
                "payload": {k: v for k, v in r.items() if k != "id"}})
    if _has_table(db, "approvals"):
        # Ask-me-first approvals for this trade only, matched on the
        # exact trade key in the payload, never on a look-alike id.
        keys = {"%s-pick:%s" % (pick.get("lane"), pid),
                "kalshi-pick:%s" % pid, "coins-pick:%s" % pid}
        if pick.get("lane") == "coins" and external is not None:
            keys.add("coins-campaign:%s" % external)
        for r in _dicts(db.execute(
                "SELECT * FROM approvals WHERE kind='trade_exit' "
                "AND (payload LIKE ? OR payload LIKE ?) ORDER BY id",
                ("%%pick:%s%%" % pid,
                 "%%campaign:%s%%" % external))):
            try:
                payload = json.loads(r.get("payload") or "{}")
            except ValueError:
                continue
            if payload.get("trade") not in keys:
                continue
            ats = payload.get("ts") or payload.get("created_ts")
            if not ats:
                ats = parse_saved_time(r.get("created")) or created
            events.append({
                "kind": "approval", "source_table": "approvals",
                "source_id": r["id"], "ts": ats, "priority": 40,
                "summary": r.get("detail") or "Ask me first.",
                "payload": r})
    # The pick as it stands now -- state, dollars, fill, fees, result,
    # vault, shadow grade. A later change is a later entry; this one
    # is never rewritten.
    stamps = [t for t in (created, pick.get("fill_ts"),
                          pick.get("outcome_ts")) if t]
    events.append({
        "kind": "pick", "source_table": "dynamic_picks",
        "source_id": pid, "ts": max(stamps) if stamps else None,
        "priority": 90,
        "summary": "%s %s: %s%s" % (
            pick.get("symbol"), pick.get("state"),
            pick.get("reason") or "",
            "" if pick.get("pnl") is None else
            " Fake result $%.2f after $%.4f fees." % (
                pick["pnl"], (pick.get("fee") or 0)
                + (pick.get("exit_fee") or 0))),
        "payload": dict(pick)})
    return events, roles, campaign


def _trade_gaps(db, pick, roles, campaign, now=None):
    """What this trade's own record is missing, in plain words.
    Flagged only: the keeper invents no evidence and removes none."""
    gaps = []
    names = [r.get("role") for r in roles]
    state = pick.get("state")
    if not roles:
        gaps.append("No role or gate record at all.")
    if state == "judging":
        gaps.append("Still judging: this check never finished.")
    if state in ("pending", "open", "settled") and (pick.get("dollars")
                                                    or 0) > 0:
        if not pick.get("plan"):
            gaps.append("Fake money sized with no exit plan on record.")
        for role in ("Sizing/Allocator", "Exit Manager",
                     "Paper Execution"):
            if role not in names:
                gaps.append("No %s record." % role)
    if (pick.get("filled") or 0) > 0 and not pick.get("fill_ts"):
        gaps.append("A fill with no fill time.")
    if state == "settled":
        if "Grader" not in names:
            gaps.append("Settled with no Grader record.")
        if "Memory/Dreaming" not in names:
            gaps.append("Settled with no lesson on record.")
        if pick.get("pnl") is None:
            gaps.append("Settled with no result.")
    if pick.get("lane") == "coins" and pick.get("external_id") \
            is not None and campaign is None:
        gaps.append("Its coin campaign cannot be found.")
    now = time.time() if now is None else now
    # Core-crew completeness: a veto is fine, a silent missing role
    # is not.  Judging roles are expected on every finished check
    # (as a real row or lane A's "not reached" row); Grader/Memory
    # only where an outcome exists to grade.
    if state in ("refused", "no_fill", "pending", "open", "settled"):
        expected = list(PICK_CORE_ROLES[:-2])
        if state == "settled":
            expected += ["Grader", "Memory/Dreaming"]
        elif pick.get("shadow_pnl") is not None or pick.get("outcome_ts"):
            expected += ["Grader"]
        missing = [r for r in expected if r not in names]
        if missing:
            gaps.append("Core crew incomplete: no %s record (not even "
                        "not-reached)." % ", ".join(missing))
    empty = [r.get("role") for r in roles
             if str(r.get("numbers") or "{}") in ("{}", "")]
    if empty:
        gaps.append("No numbers on: %s." % ", ".join(
            sorted({str(x) for x in empty})))
    try:
        numbers = json.loads(pick.get("numbers") or "{}")
    except ValueError:
        numbers = {}
    horizon = numbers.get("timeframe_seconds") or 900
    due = (pick.get("created") or now) + float(horizon) + 3600
    if state in ("refused", "no_fill") and now > due \
            and pick.get("shadow_pnl") is None:
        gaps.append("Ungraded %s: its window ended and no shadow "
                    "grade is on record." % state.replace("_", " "))
    if state == "no_fill" and not pick.get("outcome_ts") and now > due:
        gaps.append("No-fill with no outcome time.")
    if state == "settled" and "Grader" in names:
        graded = [r for r in roles if r.get("role") == "Grader"]
        try:
            gp = json.loads(graded[-1].get("numbers") or "{}").get("pnl")
        except ValueError:
            gp = None
        if gp is not None and pick.get("pnl") is not None \
                and abs(float(gp) - float(pick["pnl"])) > 0.005:
            gaps.append("Stale outcome: Grader says %s, pick says %s."
                        % (money_plain(gp), money_plain(pick["pnl"])))
    rows = _dicts(db.execute(
        "SELECT seq,kind,content_hash,prev_hash,hash FROM trade_records "
        "WHERE pick_id=? ORDER BY seq", (pick["id"],)))
    prev = ""
    for i, r in enumerate(rows, 1):
        if r["seq"] != i:
            gaps.append("Trade record entry %d is missing." % i)
            break
        if (r["prev_hash"] or "") != prev or r["hash"] != _entry_hash(
                pick["id"], r["seq"], r["kind"], r["content_hash"], prev):
            gaps.append("Trade record hash chain breaks at entry %d."
                        % r["seq"])
            break
        prev = r["hash"] or ""
    return gaps


def sync_trade_record(db, pick_id, now=None):
    """One trade keeper brings its record up to date, and the main
    keeper indexes it. No commit, no lock: the caller owns the
    transaction (evaluate() does this inside the pick's own). The
    index row is the only thing ever updated, and it holds metadata,
    never evidence. Returns None when the pick is not there."""
    now = time.time() if now is None else now
    rows = _dicts(db.execute("SELECT * FROM dynamic_picks WHERE id=?",
                             (pick_id,)))
    if not rows:
        return None
    pick = rows[0]
    keeper = assign_trade_keeper(db, pick_id, pick.get("created") or now)
    events, roles, campaign = _trade_events(db, pick)
    added, copies = _append_trade_entries(db, pick_id, events, now)
    gaps = _trade_gaps(db, pick, roles, campaign, now)
    last = db.execute(
        "SELECT COUNT(*), COALESCE((SELECT hash FROM trade_records "
        "WHERE pick_id=? ORDER BY seq DESC LIMIT 1), '') "
        "FROM trade_records WHERE pick_id=?",
        (pick_id, pick_id)).fetchone()
    count, head = last[0], last[1] or ""
    db.execute(
        "UPDATE trade_keepers SET updated_ts=?,entry_count=?,"
        "head_hash=?,gaps_json=? WHERE pick_id=?",
        (now, count, head, json.dumps(gaps), pick_id))
    db.execute(
        "INSERT INTO trade_record_index(pick_id,keeper,lane,symbol,rule,"
        "state,created,outcome_ts,dollars,pnl,entry_count,head_hash,"
        "gaps_json,indexed_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(pick_id) DO UPDATE SET keeper=excluded.keeper,"
        "lane=excluded.lane,symbol=excluded.symbol,rule=excluded.rule,"
        "state=excluded.state,created=excluded.created,"
        "outcome_ts=excluded.outcome_ts,dollars=excluded.dollars,"
        "pnl=excluded.pnl,entry_count=excluded.entry_count,"
        "head_hash=excluded.head_hash,gaps_json=excluded.gaps_json,"
        "indexed_ts=excluded.indexed_ts",
        (pick_id, keeper, pick.get("lane"), pick.get("symbol"),
         pick.get("rule"), pick.get("state"), pick.get("created"),
         pick.get("outcome_ts"), pick.get("dollars"), pick.get("pnl"),
         count, head, json.dumps(gaps), now))
    db.execute("CREATE TABLE IF NOT EXISTS trade_record_sync_state("
               "pick_id INTEGER PRIMARY KEY, role_max_id INTEGER "
               "DEFAULT 0, campaign_last_ts REAL, synced_ts REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS trade_record_dirty("
               "pick_id INTEGER PRIMARY KEY, reason TEXT, dirty_ts REAL)")
    db.execute(
        "INSERT INTO trade_record_sync_state(pick_id,role_max_id,"
        "campaign_last_ts,synced_ts) VALUES(?,?,?,?) "
        "ON CONFLICT(pick_id) DO UPDATE SET "
        "role_max_id=excluded.role_max_id,"
        "campaign_last_ts=excluded.campaign_last_ts,"
        "synced_ts=excluded.synced_ts",
        (pick_id, max([r["id"] for r in roles] or [0]),
         (campaign or {}).get("last_ts") or (campaign or {}).get("started"),
         now))
    db.execute("DELETE FROM trade_record_dirty WHERE pick_id=?", (pick_id,))
    return {"pick_id": pick_id, "keeper": keeper,
            "reports_to": MAIN_RECORDS_KEEPER, "added": added,
            "exact_copies_ignored": copies, "entries": count,
            "head_hash": head, "gaps": gaps, "state": pick.get("state")}


def sync_arb_record(db, trade_id, now=None):
    """A price-gap trade's own keeper (negative id namespace, so it
    can never collide with a dynamic pick), indexed by the main
    keeper. Append-only: open, legs/fills and settled snapshots."""
    now = time.time() if now is None else now
    if not _has_table(db, "arb_trades"):
        return None
    db.executescript(TRADE_SCHEMA)
    rows = _dicts(db.execute("SELECT * FROM arb_trades WHERE id=?", (trade_id,)))
    if not rows:
        return None
    t = rows[0]; pid = -int(trade_id)
    keeper = assign_trade_keeper(db, pid, t.get("ts") or now)
    events = [
        {"kind":"data","source_table":"arb_trades","source_id":trade_id,"ts":t.get("ts"),"priority":0,
         "summary":"Real book, fees, slippage, margin and this trade's own settings.",
         "payload":{k:t.get(k) for k in ("id","ts","scan_id","product","direction","quantity","buy_vwap","sell_vwap","buy_fee","sell_fee","slippage_allowance","safety_margin","detail")}},
        {"kind":"keeper","source_table":"trade_keepers","source_id":pid,"ts":t.get("ts"),"priority":5,
         "summary":"Records Keeper holds this price-gap trade's complete record.",
         "payload":{"pick_id":pid,"arb_trade_id":trade_id,"reports_to":MAIN_RECORDS_KEEPER}},
        {"kind":"plan","source_table":"arb_trades","source_id":trade_id,"ts":t.get("ts"),"priority":15,
         "summary":"Both legs together; planned finish automatic.",
         "payload":{"own_settings":{"size_dollars":t.get("buy_cost"),"quantity":t.get("quantity"),"margin":t.get("safety_margin"),"slippage":t.get("slippage_allowance")},"detail":t.get("detail")}}]
    if _has_table(db, "arb_legs"):
        for r in _dicts(db.execute("SELECT * FROM arb_legs WHERE trade_id=? ORDER BY id",(trade_id,))):
            events.append({"kind":"fill","source_table":"arb_legs","source_id":r["id"],"ts":r.get("ts"),"priority":30,
                           "summary":"%s leg, exact fee." % r.get("side"),"payload":{k:v for k,v in r.items() if k!="id"}})
    done = t.get("state") != "OPEN"
    pick = dict(t, lane="price_gaps", symbol=t.get("product"), state="settled" if done else "open",
                dollars=t.get("buy_cost"), pnl=t.get("net") if done else None,
                fee=(t.get("buy_fee") or 0)+(t.get("sell_fee") or 0), terminal_reason=t.get("grade"))
    events.append({"kind":"pick","source_table":"arb_trades","source_id":trade_id,"ts":now if done else t.get("ts"),"priority":90,
                   "summary":t.get("reason") or "Price-gap trade.","payload":pick})
    added,copies = _append_trade_entries(db,pid,events,now)
    count,head = db.execute("SELECT COUNT(*),COALESCE((SELECT hash FROM trade_records WHERE pick_id=? ORDER BY seq DESC LIMIT 1),'') FROM trade_records WHERE pick_id=?",(pid,pid)).fetchone()
    db.execute("UPDATE trade_keepers SET updated_ts=?,entry_count=?,head_hash=?,gaps_json='[]' WHERE pick_id=?",(now,count,head,pid))
    db.execute("INSERT INTO trade_record_index(pick_id,keeper,lane,symbol,rule,state,created,outcome_ts,dollars,pnl,entry_count,head_hash,gaps_json,indexed_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(pick_id) DO UPDATE SET state=excluded.state,outcome_ts=excluded.outcome_ts,dollars=excluded.dollars,pnl=excluded.pnl,entry_count=excluded.entry_count,head_hash=excluded.head_hash,indexed_ts=excluded.indexed_ts",
               (pid,keeper,"price_gaps",t.get("product"),t.get("direction"),pick["state"],t.get("ts"),now if done else None,t.get("buy_cost"),pick["pnl"],count,head,"[]",now))
    return {"pick_id":pid,"entries":count,"added":added,"head_hash":head}


# Reading indexes by lane, market, time, trade, role and outcome.
# None is UNIQUE (see the module note), and none repeats an index
# the owning module already made. A spec whose table or columns are
# not on this farm yet is skipped, not an error.
INDEXES = (
    ("records_picks_lane_market", "dynamic_picks",
     ("lane", "symbol", "created")),
    ("records_picks_lane_state", "dynamic_picks",
     ("lane", "state", "created")),
    ("records_picks_market", "dynamic_picks", ("symbol", "created")),
    ("records_picks_outcome", "dynamic_picks", ("state", "outcome_ts")),
    ("records_roles_role", "dynamic_roles", ("role", "verdict", "ts")),
    ("records_roles_time", "dynamic_roles", ("ts",)),
    ("records_kalshi_source", "kalshi_snapshots",
     ("source", "ticker", "ts")),
    ("records_scout_time", "scout_snapshots", ("ts",)),
    ("records_spot_scans_product", "spot_scans", ("product", "ts")),
    ("records_spot_scans_time", "spot_scans", ("ts", "passed")),
    ("records_arb_scans_product", "arb_scans", ("product", "ts")),
    ("records_audit_book", "trading_audit", ("book", "kind", "ts")),
    ("records_paper_book", "kalshi_paper", ("book", "state", "entry_ts")),
    ("records_paper_market", "kalshi_paper", ("ticker", "entry_ts")),
    ("records_orders_market", "kalshi_paper_orders",
     ("ticker", "state", "decision_ts")),
    ("records_campaigns_product", "spot_campaigns",
     ("product", "state", "started")),
    ("records_fills_campaign", "spot_fills", ("campaign_id", "ts")),
    ("records_messages_chat", "messages", ("chat_id", "created")),
    ("records_scout_markets_state", "scout_markets",
     ("series", "status", "close_ts")),
    ("records_windows_close", "kalshi_windows", ("close_ts", "status")),
)

# Orphans: a saved row pointing at a record that is not there, or a
# pick with no role record at all. Flagged with counts and a sample
# of ids; the keeper never deletes an orphan, because the missing
# half may be the part worth recovering.
ORPHANS = (
    ("roles_without_pick", ("dynamic_roles", "dynamic_picks"),
     "SELECT r.id FROM dynamic_roles r LEFT JOIN dynamic_picks p "
     "ON p.id=r.pick_id WHERE p.id IS NULL"),
    ("picks_without_roles", ("dynamic_picks", "dynamic_roles"),
     "SELECT p.id FROM dynamic_picks p LEFT JOIN dynamic_roles r "
     "ON r.pick_id=p.id WHERE r.id IS NULL"),
    ("snapshots_without_window", ("kalshi_snapshots", "kalshi_windows"),
     "SELECT s.id FROM kalshi_snapshots s LEFT JOIN kalshi_windows w "
     "ON w.ticker=s.ticker WHERE w.ticker IS NULL"),
    ("scout_snapshots_without_market",
     ("scout_snapshots", "scout_markets"),
     "SELECT s.id FROM scout_snapshots s LEFT JOIN scout_markets m "
     "ON m.ticker=s.ticker WHERE m.ticker IS NULL"),
    ("orders_without_orderbook",
     ("kalshi_paper_orders", "kalshi_orderbooks"),
     "SELECT o.id FROM kalshi_paper_orders o "
     "LEFT JOIN kalshi_orderbooks b ON b.id=o.orderbook_id "
     "WHERE o.orderbook_id IS NOT NULL AND b.id IS NULL"),
    ("orders_without_trade", ("kalshi_paper_orders", "kalshi_paper"),
     "SELECT o.id FROM kalshi_paper_orders o LEFT JOIN kalshi_paper t "
     "ON t.id=o.trade_id WHERE o.trade_id IS NOT NULL AND t.id IS NULL"),
    ("fills_without_campaign", ("spot_fills", "spot_campaigns"),
     "SELECT f.id FROM spot_fills f LEFT JOIN spot_campaigns c "
     "ON c.id=f.campaign_id WHERE c.id IS NULL"),
    ("coin_picks_without_campaign", ("dynamic_picks", "spot_campaigns"),
     "SELECT p.id FROM dynamic_picks p LEFT JOIN spot_campaigns c "
     "ON c.id=p.external_id WHERE p.lane='coins' "
     "AND p.external_id IS NOT NULL AND c.id IS NULL"),
    ("messages_without_chat", ("messages", "chats"),
     "SELECT m.id FROM messages m LEFT JOIN chats c ON c.id=m.chat_id "
     "WHERE c.id IS NULL"),
    ("swarm_workers_without_job", ("swarm_workers", "swarm_jobs"),
     "SELECT w.id FROM swarm_workers w LEFT JOIN swarm_jobs j "
     "ON j.id=w.job_id WHERE j.id IS NULL"),
    ("picks_without_keeper", ("dynamic_picks", "trade_keepers"),
     "SELECT p.id FROM dynamic_picks p LEFT JOIN trade_keepers k "
     "ON k.pick_id=p.id WHERE k.pick_id IS NULL"),
    ("trade_records_without_pick", ("trade_records", "dynamic_picks"),
     "SELECT r.id FROM trade_records r LEFT JOIN dynamic_picks p "
     "ON p.id=r.pick_id WHERE p.id IS NULL"),
    ("swarm_jobs_without_crew", ("swarm_jobs", "swarm_workers"),
     "SELECT j.id FROM swarm_jobs j LEFT JOIN swarm_workers w "
     "ON w.job_id=j.id WHERE w.id IS NULL"),
)

# Saved fields that are JSON by contract. caps on a pick is plain
# words, so it is not here; a field only joins this list when its
# writer dumps JSON and its readers load it.
JSON_FIELDS = (
    ("dynamic_picks", "id", ("numbers", "plan")),
    ("dynamic_roles", "id", ("numbers",)),
    ("trading_audit", "id", ("payload",)),
    ("spot_scans", "id", ("detail",)),
    ("lane_heartbeat", "lane", ("counts_json",)),
    ("swarm_jobs", "id", ("items", "payload")),
    ("swarm_workers", "id", ("items",)),
)


def _encode(value):
    """One field, typed, so NULL, '' , 1 and 1.0 never hash alike."""
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["int", str(int(value))]
    if isinstance(value, int):
        return ["int", str(value)]
    if isinstance(value, float):
        return ["float", repr(0.0 if value == 0 else value)]
    if isinstance(value, (bytes, bytearray)):
        return ["bytes", bytes(value).hex()]
    return ["text", str(value)]


def record_hash(table, values):
    """The unique key of one exact record: its table and every field,
    typed and in name order, so column order never changes it."""
    body = json.dumps(
        {"table": table,
         "fields": [[k, _encode(values[k])] for k in sorted(values)]},
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def _jsonable(values):
    return {k: ({"bytes_hex": bytes(v).hex()}
                if isinstance(v, (bytes, bytearray)) else v)
            for k, v in values.items()}


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _stamp(ts):
    return ("" if ts is None else
            local_datetime(ts).strftime("%Y-%m-%d %H:%M"))


# -- storage: tiered retention, rollup, bounded verification -------------
# The record grows by hundreds of thousands of rows a day, and most
# of the growth is not evidence: snapshots and scans re-saved every
# cycle, request ledgers, picker decisions nobody reads back, swarm
# and hive work logs. A full integrity check or VACUUM over the
# whole file takes minutes on the machine this runs on, so the old
# shape -- one big check, settings a person had to set, nothing
# happening until then -- failed twice over: the check timed out
# and the settings were never set.
#
# The tiers, by what the program's own readers demonstrably use:
# * EVIDENCE stays in the live database, untouched: picks, roles,
#   trade records, fills, campaigns, graded outcomes, adjustments,
#   the audit chain. The keeper's law above is unchanged.
# * ROLLUP families are read in aggregate or not at all past a
#   window: snapshots/scans/books (counts and latest rows),
#   the request ledger (last two hours), picker decisions and
#   coordinator records (latest only), superseded Polymarket
#   candidate judgements (the analyst reduces them to the latest
#   per market per day before it reads anything), swarm/hive work
#   logs (the last few hundred per lead). Past the window the raw
#   rows move to a verified archive file beside the database --
#   the same copy-verify-then-remove pattern archive() uses --
#   and the aggregates every reader actually uses are kept in
#   rollup tables, so a count taken before archiving and the same
#   count taken after agree exactly.
# * EXPIRED CACHE rows (provider_cache past their own expiry) are
#   never served again by their own reader, so they are deleted
#   under the writer's own housekeeping rule, counted, no archive.
#
# The windows are the records crew's own parameters, recorded in
# records_params with the read that justifies each one -- not a
# settings panel for a person. The four dormant settings the old
# maintenance() read (records_retention_days,
# records_retention_remove, records_backup_keep, records_compact)
# are retired: nothing reads them any more.
#
# Space comes back in slices: archive slices free pages to the
# freelist, which new writes reuse, so the file stops growing from
# exhaust the day this starts. Switching the file to incremental
# auto-vacuum needs one full VACUUM first (SQLite's rule, not a
# choice); enable_incremental_vacuum() is that maintenance-window
# operation, by name, backed up first, and after it the pass
# returns vacuum_page_budget pages per pass. Verification is a
# rotation: each pass reads one bounded chunk of one or more
# tables end to end (every page decoded, index counts reconciled,
# foreign keys checked), writes the verdict to records_verify_state
# and process_events, and covers the whole database over a
# rotation instead of timing out on one full check.

STORAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS records_params(
 param TEXT PRIMARY KEY, value TEXT, basis TEXT, updated_ts REAL);
CREATE TABLE IF NOT EXISTS records_rollup_counts(
 table_name TEXT, day_start REAL, rows INTEGER,
 PRIMARY KEY(table_name, day_start));
CREATE TABLE IF NOT EXISTS records_archive_ts(
 table_name TEXT, ts REAL, PRIMARY KEY(table_name, ts));
CREATE TABLE IF NOT EXISTS arb_rollup(
 class TEXT PRIMARY KEY, rows INTEGER DEFAULT 0,
 max_net REAL, max_ts REAL);
CREATE TABLE IF NOT EXISTS records_archive_ledger(
 id INTEGER PRIMARY KEY, ts REAL, table_name TEXT, kind TEXT,
 archive_path TEXT, rows INTEGER, sha256 TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS records_verify_state(
 table_name TEXT PRIMARY KEY, rotation INTEGER DEFAULT 0,
 last_ok INTEGER, ok_ts REAL, rows INTEGER, max_rowid INTEGER,
 checksum TEXT, upto INTEGER DEFAULT 0, chunk_rows INTEGER DEFAULT 0,
 chunk_checksum TEXT, last_pass_ts REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS provider_request_rollup(
 day_start REAL, host TEXT, lane TEXT, outcome TEXT, n INTEGER,
 PRIMARY KEY(day_start, host, lane, outcome));
CREATE TABLE IF NOT EXISTS decisions_rollup(
 day_start REAL, table_name TEXT, platform TEXT, decision TEXT,
 n INTEGER, PRIMARY KEY(day_start, table_name, platform, decision));
CREATE TABLE IF NOT EXISTS coord_rollup(
 day_start REAL, table_name TEXT, n INTEGER,
 PRIMARY KEY(day_start, table_name));
CREATE TABLE IF NOT EXISTS swarm_rollup(
 day_start REAL, table_name TEXT, lead TEXT, kind TEXT, status TEXT,
 n INTEGER, PRIMARY KEY(day_start, table_name, lead, kind, status));
CREATE TABLE IF NOT EXISTS candidate_rollup(
 market_id TEXT PRIMARY KEY, rows_archived INTEGER DEFAULT 0,
 refused_archived INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS candidate_rollup_reason(
 reason TEXT PRIMARY KEY, n INTEGER DEFAULT 0, max_ts REAL);
CREATE TABLE IF NOT EXISTS candidate_archive_ts(
 ts REAL PRIMARY KEY);
"""

STORAGE_PARAMS = {
    "snapshot_live_days": (
        "14", "Row-level readers of snapshots, scans and books use "
        "the latest row or the last hour (maker lane, pairs, exits); "
        "analytics rebuilds features only for windows settled "
        "inside two weeks; the learning source counts are carried "
        "by records_rollup_counts forever, and downloaded history "
        "stays in the main record by the archive law above."),
    "ledger_live_hours": (
        "48", "The request ledger is read for pacing and freshness "
        "over two hours at most (data_freshness, the 429 streak "
        "window). Forty-eight hours is twenty-four times the "
        "demonstrated read."),
    "decision_live_days": (
        "7", "Picker decisions, pick-team checks and coordinator "
        "compilations/distributions have no program reader past the "
        "latest compilation and the latest distribution per "
        "platform and role. Seven days stay live for a person "
        "reading the record; counts live on in the rollups."),
    "cycle_log_live_days": (
        "7", "The watcher cycle log has no program reader at all "
        "-- a person or the monitor reads recent cycles when a "
        "stall is being diagnosed. Seven days stay live, the same "
        "window the decision records keep for a person reading "
        "them; per-day counts live on in records_rollup_counts "
        "forever. A row with no finish time never moves at any "
        "age: it is the stall watchdog's evidence."),
    "candidate_reduce_days": (
        "2", "The edge analyst reduces candidate history to the "
        "latest judgement per market per day before reading it. "
        "Superseded judgements are archived once their day is two "
        "days closed; the latest of each day stays live, so the "
        "analyst's values are unchanged."),
    "swarm_keep_jobs": (
        "500", "Swarm and hive readers use the last 60 finished "
        "workers per lead and role and the newest jobs per lead. "
        "Five hundred finished jobs per lead stay live, far past "
        "any demonstrated read."),
    "swarm_keep_workers": (
        "200", "The swarm's graded record reads the last 60 "
        "finished workers per lead and role; 200 stay live."),
    "verify_row_budget": (
        "20000", "Rows one verification slice reads. At the "
        "fattest rows on record that is bounded, chunked work -- "
        "seconds, never a trading cycle."),
    "slice_row_budget": (
        "20000", "Rows one archive slice moves, per family per "
        "pass."),
    "vacuum_page_budget": (
        "4096", "Pages one incremental-vacuum slice returns "
        "(about 16 MB at 4 KB pages)."),
    "full_check_max_pages": (
        "50000", "Under about 200 MB the daily pass still runs "
        "the full integrity check. Past it, the rotating "
        "verification is the gate: a full check on the live record "
        "takes minutes and already times out."),
    "storage_interval_seconds": (
        "600", "The storage pass runs on the history crew's own "
        "cadence, at most once in ten minutes."),
}

# Snapshot/scan/book tables the storage slices archive, in the
# archive() pattern. kalshi_snapshots rows with source='historical'
# are never in a slice: downloaded history stays (see archive()).
SNAPSHOT_ARCHIVE_TABLES = tuple(dict.fromkeys(
    t for t in ARCHIVE_TABLES + ("polymarket_snapshots",
                                 "spot_orderbooks",
                                 "kalshi_orderbooks")
    if t != "kalshi_snapshots"))
# Tables whose saved-time column is not named "ts": the snapshot
# slice keys on each table's own time column. kalshi_orderbooks
# sat in no archive family at all before v2.4.19; its readers use
# the latest row per ticker or the last hour (the maker lane's
# joins, the pairs reader) -- the read pattern the
# snapshot_live_days basis already documents for books -- so it
# joins the family on receipt_ts, with its counts and archived
# times carried by the same rollups as every other member.
SNAPSHOT_TS_COLUMNS = {"kalshi_orderbooks": "receipt_ts"}
# kalshi_snapshots is NOT in the automatic rotation, on the
# readers' own evidence: learning's market baseline reads every
# live Kalshi snapshot there is (best per settled window, no
# limit) and its base-rate estimator reads settled-window
# snapshots newest-first by the thousand. Those rows are the
# market record those analysts are built on, so they stay live
# like the downloaded history does. The by-name archive() path
# is unchanged.
DECISION_TABLES = ("picker_decisions", "pick_team_checks",
                   "coord_compilations", "coord_distributions")
# Append-only by design: a completed verification whose row count
# and last rowid stand still while its checksum moves means the
# content was changed under the record, and that stays loud.
APPEND_ONLY_TABLES = ("trade_records", "records_audit",
                      "trading_audit")
SWARM_TERMINAL = ("done", "failed", "refused", "skipped")


def _day_start(ts):
    """The local day boundary at or before a saved time."""
    return datetime.combine(local_date(ts), day_time.min).timestamp()


def archived_rows_before(farm, table, ts):
    """Rows of one table that storage slices have archived away
    with a saved time before ``ts``, from records_rollup_counts.

    Exact for any ``ts`` at or past the table's archive horizon
    (every archived row is older than the horizon); inside the
    horizon it counts whole archived days only, a floor. Readers
    that count history before "now" (learning's source counts)
    always ask past the horizon, so their totals are exact and a
    count taken before archiving equals the same count after.
    """
    db = farm.db
    if not _has_table(db, "records_rollup_counts"):
        return 0
    horizon = None
    if _has_table(db, "records_params"):
        row = db.execute(
            "SELECT value FROM records_params WHERE param=?",
            ("archive_horizon:" + table,)).fetchone()
        if row:
            try:
                horizon = float(row[0])
            except (TypeError, ValueError):
                horizon = None
    if horizon is not None and ts >= horizon:
        row = db.execute(
            "SELECT COALESCE(SUM(rows),0) FROM records_rollup_counts "
            "WHERE table_name=?", (table,)).fetchone()
        return int(row[0] or 0)
    row = db.execute(
        "SELECT COALESCE(SUM(rows),0) FROM records_rollup_counts "
        "WHERE table_name=? AND day_start + 86400 <= ?",
        (table, float(ts))).fetchone()
    return int(row[0] or 0)


def archived_rows_total(farm, table):
    """Every row of one table the storage slices have archived,
    from records_rollup_counts. Readers that count a whole table
    (the price-gap displays count arb_scans) add this to the live
    count and get the same total they got before the rows moved."""
    db = farm.db
    if not _has_table(db, "records_rollup_counts"):
        return 0
    row = db.execute(
        "SELECT COALESCE(SUM(rows),0) FROM records_rollup_counts "
        "WHERE table_name=?", (table,)).fetchone()
    return int(row[0] or 0)


class RecordsKeeper:
    def __init__(self, farm):
        self.farm = farm
        self.data_dir = Path(farm.data_dir)
        with farm.lock:
            farm.db.executescript(SCHEMA)
            farm.db.executescript(TRADE_SCHEMA)
            farm.db.executescript(STORAGE_SCHEMA)
            self._seed_storage_params()
            farm.db.commit()

    # -- storage parameters: the records crew's own, recorded ----------
    def _seed_storage_params(self):
        """First run only: the crew's working parameters land in
        records_params with the read that justifies each. After
        that the table is the record of what the crew runs on;
        INSERT OR IGNORE never overwrites a standing value."""
        have = self.db.execute(
            "SELECT COUNT(*) FROM records_params").fetchone()[0]
        if have:
            return
        now = time.time()
        was = self.db.in_transaction
        for name, (value, basis) in STORAGE_PARAMS.items():
            self.db.execute(
                "INSERT OR IGNORE INTO records_params(param,value,"
                "basis,updated_ts) VALUES(?,?,?,?)",
                (name, value, basis, now))
        if not was:
            self.db.commit()

    def _param(self, name):
        row = self.db.execute(
            "SELECT value FROM records_params WHERE param=?",
            (name,)).fetchone()
        if row is not None:
            return row[0]
        return STORAGE_PARAMS[name][0]

    def _param_float(self, name):
        try:
            return float(self._param(name))
        except (TypeError, ValueError):
            return float(STORAGE_PARAMS[name][0])

    def _param_int(self, name):
        return int(self._param_float(name))

    def _set_param(self, name, value, basis, now):
        # A self-contained write: it commits its own transaction
        # and joins a caller's when one is open (the house
        # pattern).  Before v2.4.18 it left its transaction
        # dangling and relied on some later helper committing
        # it -- in practice Farm.ex's old unconditional commit,
        # the very hazard this version removes -- and a dangling
        # write transaction then broke the explicit
        # BEGIN IMMEDIATE blocks downstream of it.
        was = self.db.in_transaction
        self.db.execute(
            "INSERT INTO records_params(param,value,basis,updated_ts) "
            "VALUES(?,?,?,?) ON CONFLICT(param) DO UPDATE SET "
            "value=excluded.value,basis=excluded.basis,"
            "updated_ts=excluded.updated_ts",
            (name, str(value), basis, now))
        if not was:
            self.db.commit()

    def _event(self, process, decision, reason, payload=None, now=None):
        """A process_events row, the sweep's traceability record.
        Recording a storage verdict must never break the pass that
        produced it, so a failure here is swallowed on purpose."""
        try:
            from .architecture import record_process_event
            record_process_event(self.farm, process, decision, reason,
                                 payload=payload, now=now)
        except Exception:
            pass

    # -- small storage helpers, row factory or not ---------------------
    @property
    def db(self):
        return self.farm.db

    def _rows(self, sql, args=()):
        cur = self.db.execute(sql, args)
        cols = [d[0] for d in cur.description or ()]
        return [dict(zip(cols, tuple(r))) for r in cur.fetchall()]

    def _one(self, sql, args=()):
        rows = self._rows(sql, args)
        return rows[0] if rows else None

    def _tables(self):
        return {r["name"] for r in self._rows(
            "SELECT name FROM sqlite_master WHERE type='table'")}

    def _columns(self, table):
        return [r["name"] for r in self._rows(
            "PRAGMA table_info(%s)" % _quote(table))]

    def _audit(self, kind, now, table=None, digest=None, kept_id=None,
               removed_ids=None, backup_path=None, record=None,
               detail=None):
        """One records_audit row. The caller commits, so a removal
        and its audit land in the same transaction or not at all."""
        self.db.execute(
            "INSERT INTO records_audit(ts,kind,table_name,record_hash,"
            "kept_id,removed_ids,backup_path,record,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (now, kind, table, digest, kept_id,
             json.dumps(list(removed_ids or [])),
             str(backup_path) if backup_path else None,
             json.dumps(_jsonable(record), default=str)
             if record is not None else None,
             json.dumps(detail or {}, default=str)))

    def _last(self, kind):
        r = self._one("SELECT * FROM records_audit WHERE kind=? "
                      "ORDER BY id DESC LIMIT 1", (kind,))
        if not r:
            return None
        try:
            r["detail"] = json.loads(r["detail"] or "{}")
        except ValueError:
            r["detail"] = {}
        return r

    # -- the record itself: integrity, chain, copies, orphans ----------
    def _integrity(self):
        try:
            messages = [str(r[0]) for r in
                        self.db.execute("PRAGMA integrity_check")]
            keys = [tuple(r) for r in
                    self.db.execute("PRAGMA foreign_key_check")]
        except sqlite3.Error as e:
            return {"ok": False, "messages": [str(e)],
                    "foreign_key_problems": []}
        return {"ok": messages == ["ok"] and not keys,
                "messages": messages,
                "foreign_key_problems": [list(k) for k in keys]}

    def _chain(self):
        """The trading audit's hash chain, recomputed end to end.

        The writer hashes "%s" of the time it was handed, and a REAL
        column hands a whole-number time back as 123.0, so both
        spellings are tried before a row is called broken.
        """
        if "trading_audit" not in self._tables():
            return {"ok": True, "checked": 0, "breaks": [],
                    "break_count": 0}
        if not {"id", "ts", "book", "kind", "reason", "payload",
                "prev_hash", "hash"} <= set(
                    self._columns("trading_audit")):
            return {"ok": False, "checked": 0, "break_count": 1,
                    "breaks": [{"id": None, "problem":
                                "the audit table is missing fields"}]}
        rows = self._rows("SELECT * FROM trading_audit ORDER BY id")
        breaks, prev = [], ""
        for r in rows:
            if (r.get("prev_hash") or "") != prev:
                breaks.append({"id": r["id"], "problem":
                               "does not follow the entry before it"})
            ts = r.get("ts")
            spellings = {str(ts), repr(ts)}
            if isinstance(ts, float) and ts.is_integer():
                spellings.add(str(int(ts)))
            digests = {hashlib.sha256(
                ("%s|%s|%s|%s|%s|%s" % (
                    r.get("prev_hash") or "", s, r.get("book"),
                    r.get("kind"), r.get("reason"),
                    r.get("payload"))).encode()).hexdigest()
                for s in spellings}
            if r.get("hash") not in digests:
                breaks.append({"id": r["id"], "problem":
                               "its words no longer match its hash"})
            prev = r.get("hash") or ""
        ids = sorted({b["id"] for b in breaks if b["id"] is not None})
        all_ids = [r["id"] for r in rows]
        links_ok = not any("does not follow" in b["problem"]
                           for b in breaks)
        prefix = bool(ids) and ids == all_ids[:len(ids)] and links_ok
        if not breaks:
            cls, plain = "sound", "The trading audit chain verifies."
        elif prefix:
            cls = "legacy_prefix_unprovable"
            plain = ("The first %d audit entries (ids %s-%s) do not "
                     "match today's hash, their links to each other "
                     "line up, and every later entry verifies. That "
                     "fits an older hash format, but it is NOT proven, "
                     "so they stay loud, classified and untouched -- "
                     "history is never rewritten to make a check pass."
                     % (len(ids), ids[0], ids[-1]))
        else:
            cls = "broken"
            plain = ("The trading audit chain is broken at ids %s. "
                     "Nothing in it was touched."
                     % ", ".join(str(i) for i in ids[:10]))
        return {"ok": not breaks, "checked": len(rows),
                "breaks": breaks[:50], "break_count": len(breaks),
                "broken_ids": ids, "classification": cls,
                "quarantined_ids": ids if prefix else [],
                "plain": plain,
                "fingerprint": hashlib.sha256(json.dumps(
                    [ids, cls, len(rows) and rows[-1].get("hash")],
                    default=str).encode()).hexdigest()}

    def _duplicate_groups(self, table, columns=None):
        """Exact copies in one table, grouped by the database itself.

        GROUP BY over every field but id keeps NULLs together and
        never loads a whole history into memory; only the groups
        that really repeat come back, each with its hash.
        """
        if table not in self._tables():
            return []
        have = self._columns(table)
        if "id" not in have:
            return []
        cols = ([c for c in columns if c in have] if columns
                else [c for c in have if c != "id"])
        if not cols:
            return []
        listed = ", ".join(_quote(c) for c in cols)
        groups = []
        for r in self._rows(
                "SELECT %s, GROUP_CONCAT(id) AS _ids FROM %s "
                "GROUP BY %s HAVING COUNT(*)>1 ORDER BY MIN(id)"
                % (listed, _quote(table), listed)):
            ids = sorted(int(x) for x in str(r["_ids"]).split(","))
            values = {c: r[c] for c in cols}
            groups.append({"table": table, "columns": cols,
                           "hash": record_hash(table, values),
                           "record": values, "ids": ids,
                           "kept_id": ids[0], "removed_ids": ids[1:],
                           "count": len(ids), "extra": len(ids) - 1})
        return groups

    @staticmethod
    def _public(groups, limit):
        return {"groups": len(groups),
                "rows": sum(g["count"] for g in groups),
                "extra": sum(g["extra"] for g in groups),
                "items": [dict(g, record=_jsonable(g["record"]))
                          for g in groups[:limit]]}

    def _orphans(self):
        have, out = self._tables(), {}
        for name, tables, sql in ORPHANS:
            if not set(tables) <= have:
                continue
            try:
                count = self._one(
                    "SELECT COUNT(*) c FROM (%s)" % sql)["c"]
                ids = ([r["id"] for r in
                        self._rows(sql + " ORDER BY 1 LIMIT 20")]
                       if count else [])
            except sqlite3.Error:
                continue       # an older partial table, not no orphans
            out[name] = {"count": count, "ids": ids}
        return out

    def _lanes(self, now):
        trading = getattr(self.farm, "trading", None)
        rows = None
        if trading is not None and hasattr(trading, "lane_status"):
            try:
                rows = trading.lane_status(now)
            except Exception:
                rows = None      # a torn heartbeat still gets read raw
        if rows is None:
            saved = {}
            if "lane_heartbeat" in self._tables():
                saved = {r["lane"]: r for r in
                         self._rows("SELECT * FROM lane_heartbeat")}
            rows = []
            for lane in list(LANE_STALE_SECONDS) + sorted(
                    set(saved) - set(LANE_STALE_SECONDS)):
                r = dict(saved.get(lane) or {"lane": lane,
                                             "last_check": None,
                                             "last_ok": None,
                                             "status": "never checked",
                                             "detail": "No check saved yet."})
                age = (None if r.get("last_ok") is None
                       else max(0.0, now - r["last_ok"]))
                r.update(age_seconds=age,
                         stale=age is None or age >
                         LANE_STALE_SECONDS.get(lane, 900))
                rows.append(r)
        lanes = []
        for r in rows:
            missing = r.get("last_check") is None
            lanes.append({
                "lane": r.get("lane"), "status": r.get("status"),
                "detail": r.get("detail") or "",
                "last_check": r.get("last_check"),
                "last_ok": r.get("last_ok"),
                "age_seconds": r.get("age_seconds"),
                "missing": missing, "stale": bool(r.get("stale")),
                "gap": missing or str(r.get("status") or "").lower()
                in ("gap", "error")})
        return lanes


    def _unreadable(self):
        """JSON fields that no longer read back, by the database's
        own json_valid. Corruption a person should see; the rows
        stay exactly as they are."""
        have, out = self._tables(), []
        for table, key, cols in JSON_FIELDS:
            if table not in have:
                continue
            present = set(self._columns(table))
            for col in cols:
                if col not in present or key not in present:
                    continue
                where = ("%s IS NOT NULL AND %s<>'' AND "
                         "NOT json_valid(%s)"
                         % (_quote(col), _quote(col), _quote(col)))
                count = self._one("SELECT COUNT(*) c FROM %s WHERE %s"
                                  % (_quote(table), where))["c"]
                if count:
                    out.append({"table": table, "field": col,
                                "count": count,
                                "ids": [r[key] for r in self._rows(
                                    "SELECT %s FROM %s WHERE %s LIMIT 20"
                                    % (_quote(key), _quote(table),
                                       where))]})
        return out

    def _swarm(self, now):
        """The swarm's own record, when this farm has one: exact
        jobs waiting twice, and runs stuck over an hour. Flagged
        only -- killing work is your call, and the queue itself
        refuses a twin at the door."""
        if "swarm_jobs" not in self._tables() or not {
                "id", "fingerprint", "status", "started"} <= set(
                    self._columns("swarm_jobs")):
            return {"duplicate_jobs": [], "stuck_jobs": []}
        dupes = self._rows(
            "SELECT fingerprint, COUNT(*) AS count, "
            "GROUP_CONCAT(id) AS ids FROM swarm_jobs "
            "WHERE fingerprint IS NOT NULL AND fingerprint<>'' "
            "AND status IN ('queued','running','waiting_joshua') "
            "GROUP BY fingerprint HAVING COUNT(*)>1")
        for d in dupes:
            d["ids"] = sorted(int(x) for x in str(d["ids"]).split(","))
        stuck = [r["id"] for r in self._rows(
            "SELECT id FROM swarm_jobs WHERE status='running' "
            "AND started IS NOT NULL AND started<? ORDER BY id",
            (now - 3600,))]
        return {"duplicate_jobs": dupes, "stuck_jobs": stuck}

    def _logs(self):
        """The newest tails of the log files beside the database:
        how many error lines they hold, never the lines themselves
        and never a file changed."""
        files, errors = [], 0
        try:
            paths = sorted(self.data_dir.glob("*.log"))[:10]
        except OSError:
            paths = []
        for path in paths:
            try:
                with open(path, "rb") as fh:
                    fh.seek(max(0, path.stat().st_size - 65536))
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            found = sum(1 for line in text.splitlines()
                        if re.search(r"\b(ERROR|Traceback|CRITICAL)\b",
                                     line))
            files.append({"name": path.name, "errors": found})
            errors += found
        return {"files": files, "errors": errors}

    def _counts(self):
        have = self._tables()
        return {t: self._one("SELECT COUNT(*) c FROM %s" % _quote(t))["c"]
                for t in COUNT_TABLES if t in have}

    # -- check ------------------------------------------------------------
    def check(self, now=None, persist=True, limit=50):
        """Read the whole record and say what is wrong, changing
        nothing but the keeper's own audit. "ok" means the database
        and the audit chain are sound; "clean" means no exact
        copies; gaps, stale lanes and orphans are listed either way,
        because a lane being off is not the record being corrupt.
        """
        now = time.time() if now is None else now
        with self.farm.lock:
            return self._check(now, persist, limit, self._integrity())

    def _check(self, now, persist, limit, integrity):
        errors = []

        def safe(label, fn, default):
            try:
                return fn()
            except sqlite3.Error as e:
                errors.append("%s could not be read: %s" % (label, e))
                return default

        exact = {t: safe(t, lambda t=t: self._duplicate_groups(t), [])
                 for t in EXACT_TABLES}
        flagged = {}
        for table, cols in FLAGGED_TABLES.items():
            groups = safe(table, lambda t=table, c=cols:
                          self._duplicate_groups(t, c), [])
            if groups:
                flagged[table] = dict(self._public(groups, limit),
                                      why=FLAGGED_WHY[table],
                                      removed="never")
        orphans = safe("orphans", self._orphans, {})
        chain = safe("the audit chain", self._chain,
                     {"ok": False, "checked": 0, "breaks": []})
        lanes = safe("lane heartbeats", lambda: self._lanes(now), [])
        counts = safe("table counts", self._counts, {})
        unreadable = safe("saved JSON", self._unreadable, [])
        swarm = safe("the swarm record", lambda: self._swarm(now),
                     {"duplicate_jobs": [], "stuck_jobs": []})
        logs = self._logs()
        duplicates = {t: self._public(g, limit) for t, g in exact.items()}
        extra = sum(d["extra"] for d in duplicates.values())
        orphan_count = sum(o["count"] for o in orphans.values())
        stale = [x for x in lanes if x["stale"] and not x["missing"]]
        gaps = [x for x in lanes if x["gap"]]

        issues = list(errors)
        if not integrity["ok"]:
            why = ("; ".join(integrity["messages"][:3])
                   if integrity["messages"] != ["ok"] else
                   "%d foreign-key problems"
                   % len(integrity["foreign_key_problems"]))
            issues.append("The database failed its own integrity "
                          "check: " + why)
        if not chain["ok"]:
            issues.append(chain.get("plain") or
                          "The trading audit chain has %d broken links."
                          % chain.get("break_count", len(chain["breaks"])))
        if extra:
            issues.append("%d exact %s of recorded logs can be removed "
                          "safely." % (extra, "copy" if extra == 1
                                       else "copies"))
        for name, o in orphans.items():
            if o["count"]:
                issues.append("%d %s." % (o["count"],
                                          name.replace("_", " ")))
        for x in lanes:
            if x["missing"]:
                issues.append("The %s lane has no check saved yet."
                              % plain_lane(x["lane"]))
            elif x["gap"]:
                issues.append("The %s lane last reported %s%s."
                              % (plain_lane(x["lane"]), x["status"],
                                 ": " + x["detail"] if x["detail"] else ""))
            elif x["stale"]:
                issues.append("The %s lane has had no good check for "
                              "%d minutes."
                              % (plain_lane(x["lane"]), (x["age_seconds"] or 0) // 60))
        for u in unreadable:
            issues.append("%d %s %s %s no longer read back."
                          % (u["count"], u["table"].replace("_", " "),
                             u["field"],
                             "row" if u["count"] == 1 else "rows"))
        if swarm["duplicate_jobs"]:
            issues.append("%d exact swarm %s waiting more than once; "
                          "left for a person."
                          % (len(swarm["duplicate_jobs"]),
                             "job" if len(swarm["duplicate_jobs"]) == 1
                             else "jobs"))
        if swarm["stuck_jobs"]:
            issues.append("Swarm %s running over an hour: %s."
                          % ("job" if len(swarm["stuck_jobs"]) == 1
                             else "jobs",
                             ", ".join(str(i)
                                       for i in swarm["stuck_jobs"][:10])))
        if logs["errors"]:
            issues.append("%d error %s in the newest log tails."
                          % (logs["errors"],
                             "line" if logs["errors"] == 1 else "lines"))
        for table, f in flagged.items():
            issues.append("%d exact-looking %s %s left alone. %s"
                          % (f["extra"], table.replace("_", " "),
                             "row" if f["extra"] == 1 else "rows",
                             f["why"]))

        ok = bool(integrity["ok"] and chain["ok"] and not errors
                  and not unreadable)
        if not integrity["ok"]:
            text = ("The records database is damaged. Nothing was "
                    "removed; it needs recovery before cleanup.")
        elif not chain["ok"]:
            text = ("The trading audit chain is broken. Nothing in it "
                    "was touched"
                    + ("; unreadable rows are listed too."
                       if unreadable else "."))
        elif extra or orphan_count or unreadable:
            bits = []
            if extra:
                bits.append("%d exact %s to remove"
                            % (extra, "copy" if extra == 1 else "copies"))
            if orphan_count:
                bits.append("%d %s pointing at a missing record"
                            % (orphan_count,
                               "row" if orphan_count == 1 else "rows"))
            if unreadable:
                bad = sum(u["count"] for u in unreadable)
                bits.append("%d saved %s that no longer read back"
                            % (bad, "row" if bad == 1 else "rows"))
            text = "Records checked: " + " and ".join(bits) + "."
        else:
            text = ("Records are in order. No exact copies, and every "
                    "row points at a record that is there.")
        result = {"ok": ok, "clean": extra == 0, "ts": now,
                  "integrity": integrity, "audit_chain": chain,
                  "duplicates": duplicates,
                  "duplicate_groups": sum(d["groups"]
                                          for d in duplicates.values()),
                  "duplicate_rows": extra, "extra_rows": extra,
                  "flagged_duplicates": flagged, "orphans": orphans,
                  "orphan_rows": orphan_count, "lanes": lanes,
                  "gaps": gaps, "stale": stale, "counts": counts,
                  "unreadable": unreadable, "swarm": swarm,
                  "logs": logs,
                  "issues": issues, "text": text}
        if persist:
            try:
                self._audit("check", now, detail={
                    "ok": ok, "clean": extra == 0, "extra_rows": extra,
                    "duplicate_groups": result["duplicate_groups"],
                    "by_table": {t: d["extra"]
                                 for t, d in duplicates.items()},
                    "flagged": {t: f["extra"]
                                for t, f in flagged.items()},
                    "orphans": {k: o["count"]
                                for k, o in orphans.items()},
                    "orphan_rows": orphan_count,
                    "integrity_ok": integrity["ok"],
                    "chain_ok": chain["ok"],
                    "chain": {k: chain.get(k) for k in
                              ("break_count", "broken_ids",
                               "classification", "quarantined_ids",
                               "plain", "fingerprint")},
                    "gaps": [x["lane"] for x in gaps],
                    "stale": [x["lane"] for x in stale],
                    "unreadable": sum(u["count"] for u in unreadable),
                    "swarm_duplicate_jobs": len(swarm["duplicate_jobs"]),
                    "swarm_stuck_jobs": swarm["stuck_jobs"],
                    "log_errors": logs["errors"],
                    "counts": counts, "issues": issues, "text": text})
                if not chain["ok"]:
                    seen = self._one(
                        "SELECT id FROM records_audit WHERE "
                        "kind='chain_classification' AND record_hash=?",
                        (chain.get("fingerprint"),))
                    if not seen:
                        self._audit("chain_classification", now,
                                    digest=chain.get("fingerprint"),
                                    detail={"classification":
                                            chain.get("classification"),
                                            "ids": chain.get("broken_ids"),
                                            "plain": chain.get("plain"),
                                            "history_rewritten": False})
                self.db.commit()
                result["audit_saved"] = True
            except sqlite3.Error:
                self.db.rollback()
                result["audit_saved"] = False
        return result

    # -- backup, then exact copies only -----------------------------------
    def _make_backup(self, now, reason):
        folder = self.data_dir / "records-backups"
        folder.mkdir(parents=True, exist_ok=True)
        name = "%s-%s-%s.db" % (
            local_datetime(now).strftime("%Y%m%d-%H%M%S"),
            "".join(c for c in reason if c.isalnum() or c == "-"),
            uuid.uuid4().hex[:8])
        path = folder / ("agent-farm-" + name)
        if self.db.in_transaction:
            self.db.commit()
        saved = sqlite3.connect(str(path))
        try:
            self.db.backup(saved)
            saved.commit()
        finally:
            saved.close()
        try:
            path.chmod(0o600)
        except OSError:
            pass
        reader = sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                 uri=True)
        try:
            messages = [str(r[0]) for r in
                        reader.execute("PRAGMA integrity_check")]
        finally:
            reader.close()
        if messages != ["ok"]:
            raise RuntimeError("The backup at %s did not verify (%s), "
                               "so nothing was removed."
                               % (path, "; ".join(messages[:3])))
        return path

    def backup(self, now=None, reason="manual"):
        now = time.time() if now is None else now
        with self.farm.lock:
            path = self._make_backup(now, reason)
            self._audit("backup", now, backup_path=path,
                        detail={"reason": reason,
                                "bytes": path.stat().st_size})
            self.db.commit()
        return {"ok": True, "backup": str(path),
                "bytes": path.stat().st_size,
                "text": "A verified copy of the records was saved first."}

    def _row_still_exact(self, group, row_id):
        r = self._one("SELECT * FROM %s WHERE id=?"
                      % _quote(group["table"]), (row_id,))
        return bool(r) and record_hash(
            group["table"],
            {c: r.get(c) for c in group["columns"]}) == group["hash"]

    def _sweep_gate(self, now):
        """The duplicate sweep's verification gate, in the shape
        _integrity() returns -- proportionate to the record and
        scoped to what the sweep touches.

        On a small record the full integrity check is cheap and
        stays: the crew's own full_check_max_pages line, the same
        line the daily pass (run_due) already gates on. On a
        large one, a full integrity_check plus a full
        foreign_key_check reads the whole database end to end;
        on XP's 2.3 GB record on a spinning disk that gate read
        over 14 GB without finishing in twenty minutes, so the
        sweep it guarded never ran at all. There the gate is the
        rotating verification the storage design already trusts,
        read for the tables the sweep can touch (EXACT_TABLES):
        a table's completed rotation read decoded every row end
        to end, reconciled its index counts and checked that
        table's own foreign keys (see _verify_finish) -- the
        same checks, scoped to the sweep's ground instead of the
        whole database. One bounded verification slice runs
        first, so the verdicts the gate reads are as fresh as
        this pass can make them. A swept table standing failed
        closes the gate; a swept table the rotation has not
        reached yet does not (the rotation is the check now, and
        the coverage is stated in the messages)."""
        if self._page_count() <= self._param_int(
                "full_check_max_pages"):
            gate = self._integrity()
            gate["gate"] = "full"
            return gate
        self.verify_slice(now)
        states = {r["table_name"]: r for r in self._rows(
            "SELECT * FROM records_verify_state")}
        swept = [t for t in EXACT_TABLES if t in self._tables()]
        bad = [t for t in swept if states.get(t)
               and states[t].get("last_ok") == 0]
        verified = sum(1 for t in swept if states.get(t)
                       and states[t].get("last_ok") == 1)
        messages = (
            ["rotating verification found problems in swept "
             "table(s): %s" % ", ".join(bad)] if bad else
            ["rotating verification: %d of %d swept tables "
             "verified" % (verified, len(swept))])
        return {"ok": not bad, "messages": messages,
                "foreign_key_problems": [], "gate": "rotation",
                "swept_tables": swept, "verified": verified}

    def clean(self, backup=True, now=None):
        """Remove exact copies of recorded logs, and nothing else.

        The lowest id of each exact group is the one true record.
        A verified backup is taken first; then, inside one write
        transaction, every row is hashed again, so a row that
        changed after the backup -- or a copy that only appeared
        after it -- is left for the next pass. No copies means no
        backup and no removal. backup=False is refused outright.
        The sweep runs only behind its verification gate (see
        _sweep_gate); a gate that fails stands the sweep down
        with the reason recorded, and nothing is removed.
        """
        now = time.time() if now is None else now
        with self.farm.lock:
            return self._clean(now, backup, self._sweep_gate(now))

    def _clean(self, now, backup, integrity):
        refused = {"ok": False, "removed": 0, "groups": 0, "by_table": {},
                   "backup": None, "ts": now}
        if not backup:
            return dict(refused, reason="no backup",
                        text="Cleanup without a backup first is refused. "
                             "Nothing was removed.")
        if not integrity["ok"]:
            self._audit("clean", now,
                        detail={"removed": 0, "groups": 0,
                                "by_table": {},
                                "refused": "integrity",
                                "gate": integrity.get("gate", "full"),
                                "messages": integrity.get(
                                    "messages", [])})
            self.db.commit()
            return dict(refused, reason="integrity",
                        integrity=integrity,
                        text="The records database failed its integrity "
                             "check, so nothing was removed.")
        groups = [g for t in EXACT_TABLES
                  for g in self._duplicate_groups(t)]
        if not groups:
            self._audit("clean", now,
                        detail={"removed": 0, "groups": 0, "by_table": {}})
            self.db.commit()
            return {"ok": True, "removed": 0, "groups": 0, "by_table": {},
                    "backup": None, "ts": now, "skipped": 0,
                    "text": "No exact copies. Nothing was removed and "
                            "no backup was needed."}
        path = self._make_backup(now, "before-cleanup")
        removed, skipped, by_table, done = 0, 0, {}, []
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for g in groups:
                if not self._row_still_exact(g, g["kept_id"]):
                    skipped += len(g["removed_ids"])
                    continue
                ids = []
                for row_id in g["removed_ids"]:
                    if self._row_still_exact(g, row_id):
                        self.db.execute("DELETE FROM %s WHERE id=?"
                                        % _quote(g["table"]), (row_id,))
                        ids.append(row_id)
                    else:
                        skipped += 1
                if ids:
                    self._audit("duplicate_removed", now, table=g["table"],
                                digest=g["hash"], kept_id=g["kept_id"],
                                removed_ids=ids, backup_path=path,
                                record=g["record"],
                                detail={"columns": g["columns"],
                                        "copies": g["count"]})
                    removed += len(ids)
                    by_table[g["table"]] = (by_table.get(g["table"], 0)
                                            + len(ids))
                    done.append(dict(g, removed_ids=ids,
                                     record=_jsonable(g["record"])))
            self._audit("clean", now, backup_path=path,
                        detail={"removed": removed, "groups": len(done),
                                "by_table": by_table, "skipped": skipped})
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        text = ("Removed %d exact %s of recorded logs. One true copy "
                "of each stayed, every trade stayed, and a verified "
                "backup was saved first."
                % (removed, "copy" if removed == 1 else "copies")
                if removed else
                "Nothing was removed: %d %s changed after the verified "
                "backup, so %s left for the next pass."
                % (skipped, "row" if skipped == 1 else "rows",
                   "it was" if skipped == 1 else "they were"))
        return {"ok": True, "removed": removed, "groups": len(done),
                "by_table": by_table, "backup": str(path), "ts": now,
                "skipped": skipped, "items": done, "text": text}

    # -- organise: indexes and reading views --------------------------------
    def _views(self):
        have = self._tables()
        columns = {t: set(self._columns(t)) for t in have}

        def has(table, *cols):
            return table in have and set(cols) <= columns[table]

        views = {}
        if has("dynamic_picks", "id", "lane", "symbol", "rule", "side",
               "state", "created", "outcome_ts", "pnl", "shadow_result",
               "shadow_pnl") and has(
                "dynamic_roles", "id", "pick_id", "seq", "role",
                "verdict", "reason", "numbers", "ts"):
            views["records_pick_roles"] = (
                "SELECT p.id AS pick_id, p.lane, p.symbol AS market, "
                "p.rule, p.side, p.state, p.created, p.outcome_ts, "
                "p.pnl, p.shadow_result, p.shadow_pnl, r.id AS role_id, "
                "r.seq, r.role, r.verdict, r.reason AS role_reason, "
                "r.numbers AS role_numbers, r.ts AS role_ts "
                "FROM dynamic_picks p JOIN dynamic_roles r "
                "ON r.pick_id=p.id")
        if has("dynamic_picks", "id", "lane", "symbol", "rule", "side",
               "state", "created", "fill_ts", "outcome_ts", "dollars",
               "filled", "fee", "pnl", "vault", "shadow_result",
               "shadow_pnl", "reason"):
            views["records_trade_outcomes"] = (
                "SELECT id AS pick_id, lane, symbol AS market, rule, "
                "side, state, created, fill_ts, outcome_ts, dollars, "
                "filled, fee, pnl, vault, shadow_result, shadow_pnl, "
                "CASE WHEN state='settled' AND pnl>0 THEN 'win' "
                "WHEN state='settled' AND pnl<0 THEN 'loss' "
                "WHEN state='settled' AND pnl=0 THEN 'even' "
                "WHEN shadow_result IS NOT NULL THEN shadow_result "
                "ELSE state END AS outcome, reason FROM dynamic_picks")
        parts = []
        for lane, table, market, note in (
                ("kalshi", "kalshi_snapshots", "ticker", "source"),
                ("kalshi-scout", "scout_snapshots", "ticker", "source"),
                ("coins", "spot_scans", "product", "state"),
                ("arbitrage", "arb_scans", "product", "direction")):
            if has(table, "id", "ts", market, note):
                parts.append(
                    "SELECT '%s' AS lane, %s AS market, ts, "
                    "'%s' AS table_name, id AS record_id, %s AS note "
                    "FROM %s" % (lane, market, table, note, table))
        if parts:
            views["records_market_times"] = " UNION ALL ".join(parts)
        if has("lane_heartbeat", "lane", "last_check", "last_ok",
               "status", "detail", "counts_json"):
            views["records_lane_heartbeat"] = (
                "SELECT lane, last_check, last_ok, status, detail, "
                "counts_json FROM lane_heartbeat")
        if has("swarm_workers", "id", "job_id", "lead", "role", "name",
               "status", "outcome", "created", "started", "finished",
               "seconds") and has("swarm_jobs", "id", "kind", "title"):
            views["records_swarm_workers"] = (
                "SELECT w.id AS worker_id, w.job_id, j.kind, j.title, "
                "w.lead, w.role, w.name, w.status, w.outcome, "
                "w.created, w.started, w.finished, w.seconds "
                "FROM swarm_workers w LEFT JOIN swarm_jobs j "
                "ON j.id=w.job_id")
        return views

    def organize(self, now=None, analyze=True):
        """Indexes and views so the record reads by lane, market,
        time, trade, role and outcome. Nothing is moved or removed,
        and no index is UNIQUE, so a recorder can never crash on one.
        """
        now = time.time() if now is None else now
        with self.farm.lock:
            have = self._tables()
            known = {r["name"] for r in self._rows(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            made, present = [], []
            for name, table, cols in INDEXES:
                if table not in have or not set(cols) <= set(
                        self._columns(table)):
                    continue
                self.db.execute(
                    "CREATE INDEX IF NOT EXISTS %s ON %s(%s)"
                    % (_quote(name), _quote(table),
                       ", ".join(_quote(c) for c in cols)))
                (present if name in known else made).append(name)
            views = self._views()
            for name, sql in views.items():
                self.db.execute("DROP VIEW IF EXISTS %s" % _quote(name))
                self.db.execute("CREATE VIEW %s AS %s"
                                % (_quote(name), sql))
            if analyze:
                self.db.execute("ANALYZE")
            self._audit("organize", now,
                        detail={"indexes_made": made,
                                "indexes_present": present,
                                "views": sorted(views)})
            self.db.commit()
        return {"ok": True, "indexes_made": made,
                "indexes_present": present,
                "indexes": sorted(made + present),
                "views": sorted(views), "ts": now,
                "text": "Records are organised by lane, market, time, "
                        "trade, role and outcome. Nothing was moved."}

    # -- archive and compact, both explicit ---------------------------------
    def archive(self, before_ts=None, older_than_days=None, remove=False,
                tables=None, include_historical=False, now=None, **kw):
        """Copy old snapshots and scans to their own database.

        A cutoff must be named; there is no default age. By default
        this only copies, and the copy is verified row by row
        against the hashes it was made from. remove=True also takes
        the verified rows out of the main record, after a backup,
        re-hashing each one inside the transaction. Downloaded
        history is copied but kept in the main record unless
        include_historical=True, because backtests read it. Roles,
        trades, orders, fills and the audit can never be archived
        away from here.
        """
        now = time.time() if now is None else now
        if older_than_days is None:
            older_than_days = kw.get("days")
        if before_ts is None and older_than_days is not None:
            before_ts = now - float(older_than_days) * 86400
        if not before_ts or float(before_ts) <= 0:
            raise ValueError("Name a cutoff: before_ts, or "
                             "older_than_days. No age is assumed.")
        before_ts = float(before_ts)
        if isinstance(tables, str):
            tables = (tables,)
        chosen = tuple(dict.fromkeys(tables or ARCHIVE_TABLES))
        bad = [t for t in chosen if t not in ARCHIVE_TABLES]
        if bad:
            raise ValueError("Only old snapshots and scans can be "
                             "archived here, not %s." % ", ".join(bad))
        with self.farm.lock:
            integrity = self._integrity()
            if not integrity["ok"]:
                return {"ok": False, "copied": 0, "removed": 0,
                        "archive": None, "backup": None, "ts": now,
                        "integrity": integrity,
                        "text": "The records database failed its "
                                "integrity check, so nothing was archived."}
            have = self._tables()
            found = {}
            for table in chosen:
                if table not in have or "ts" not in self._columns(table):
                    continue
                rows = self._rows("SELECT * FROM %s WHERE ts<? ORDER BY id"
                                  % _quote(table), (before_ts,))
                if rows:
                    found[table] = rows
            copied = sum(len(r) for r in found.values())
            if not copied:
                self._audit("archive", now,
                            detail={"before_ts": before_ts, "copied": 0,
                                    "removed": 0})
                self.db.commit()
                return {"ok": True, "copied": 0, "removed": 0,
                        "by_table": {}, "archive": None, "backup": None,
                        "before_ts": before_ts, "ts": now,
                        "text": "No snapshots or scans are that old. "
                                "Nothing was copied or removed."}
            folder = self.data_dir / "records-archive"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / ("agent-farm-records-%s-%s.db" % (
                local_datetime(now).strftime("%Y%m%d-%H%M%S"),
                uuid.uuid4().hex[:8]))
            hashes = {t: {r["id"]: record_hash(
                t, {k: v for k, v in r.items() if k != "id"})
                for r in rows} for t, rows in found.items()}
            saved = sqlite3.connect(str(path))
            try:
                saved.execute(
                    "CREATE TABLE records_archive_manifest("
                    "table_name TEXT, record_id INTEGER, record_hash TEXT, "
                    "before_ts REAL, archived REAL)")
                for table, rows in found.items():
                    sql = self._one(
                        "SELECT sql FROM sqlite_master WHERE type='table' "
                        "AND name=?", (table,))["sql"]
                    saved.execute(sql)
                    cols = list(rows[0])
                    saved.executemany(
                        "INSERT INTO %s(%s) VALUES(%s)"
                        % (_quote(table), ", ".join(map(_quote, cols)),
                           ", ".join("?" * len(cols))),
                        [[r[c] for c in cols] for r in rows])
                    saved.executemany(
                        "INSERT INTO records_archive_manifest VALUES"
                        "(?,?,?,?,?)",
                        [(table, r["id"], hashes[table][r["id"]],
                          before_ts, now) for r in rows])
                saved.commit()
                saved.row_factory = sqlite3.Row
                for table, rows in found.items():
                    back = {r["id"]: dict(r) for r in saved.execute(
                        "SELECT * FROM %s" % _quote(table))}
                    if set(back) != {r["id"] for r in rows} or any(
                            record_hash(table, {k: v for k, v in
                                                back[i].items()
                                                if k != "id"}) != h
                            for i, h in hashes[table].items()):
                        raise RuntimeError(
                            "The archive copy of %s did not verify, so "
                            "nothing was removed from the main record."
                            % table)
            finally:
                saved.close()
            try:
                path.chmod(0o600)
            except OSError:
                pass

            removed, kept_historical, backup_path = 0, 0, None
            by_table = {t: len(r) for t, r in found.items()}
            if remove:
                targets = {}
                for table, rows in found.items():
                    keep = [r for r in rows
                            if table == "kalshi_snapshots"
                            and r.get("source") == "historical"
                            and not include_historical]
                    kept_historical += len(keep)
                    keep_ids = {r["id"] for r in keep}
                    targets[table] = [r for r in rows
                                      if r["id"] not in keep_ids]
                if any(targets.values()):
                    backup_path = self._make_backup(now, "before-archive")
                    self.db.execute("BEGIN IMMEDIATE")
                    try:
                        for table, rows in targets.items():
                            cols = [c for c in self._columns(table)
                                    if c != "id"]
                            for r in rows:
                                group = {"table": table, "columns": cols,
                                         "hash": hashes[table][r["id"]]}
                                if self._row_still_exact(group, r["id"]):
                                    self.db.execute(
                                        "DELETE FROM %s WHERE id=?"
                                        % _quote(table), (r["id"],))
                                    removed += 1
                        self._audit(
                            "archive", now, backup_path=backup_path,
                            detail={"before_ts": before_ts,
                                    "copied": copied, "removed": removed,
                                    "by_table": by_table,
                                    "archive": str(path),
                                    "kept_historical": kept_historical})
                        self.db.commit()
                    except Exception:
                        self.db.rollback()
                        raise
            if not remove or backup_path is None:
                self._audit("archive", now,
                            detail={"before_ts": before_ts,
                                    "copied": copied, "removed": removed,
                                    "by_table": by_table,
                                    "archive": str(path),
                                    "kept_historical": kept_historical})
                self.db.commit()
        text = ("Copied %d old snapshots and scans to their own verified "
                "archive. " % copied)
        text += ("The main record still holds every one." if not removed
                 else "%d left the main record after a verified backup%s."
                 % (removed, "; downloaded history stayed"
                    if kept_historical else ""))
        return {"ok": True, "copied": copied, "removed": removed,
                "by_table": by_table, "archive": str(path),
                "backup": str(backup_path) if backup_path else None,
                "before_ts": before_ts, "kept_historical": kept_historical,
                "ts": now, "text": text}

    def compact(self, now=None):
        """VACUUM, only because it was asked for by name, after a
        verified backup and a clean integrity check."""
        now = time.time() if now is None else now
        with self.farm.lock:
            integrity = self._integrity()
            if not integrity["ok"]:
                return {"ok": False, "backup": None, "ts": now,
                        "integrity": integrity,
                        "text": "The records database failed its "
                                "integrity check, so it was not compacted."}
            path = self._make_backup(now, "before-compact")
            before = self._database_bytes()
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("VACUUM")
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            after = self._database_bytes()
            checked = self._integrity()
            self._audit("compact", now, backup_path=path,
                        detail={"bytes_before": before,
                                "bytes_after": after,
                                "integrity_ok": checked["ok"]})
            self.db.commit()
        return {"ok": checked["ok"], "backup": str(path), "ts": now,
                "bytes_before": before, "bytes_after": after,
                "integrity": checked,
                "text": ("Records were compacted after a verified "
                         "backup. Every record stayed."
                         if checked["ok"] else
                         "Compaction ran after a verified backup, but "
                         "the database then failed its integrity "
                         "check; the backup is the safe copy.")}

    def _database_bytes(self):
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.data_dir / "agent-farm.db") + suffix)
            if p.exists():
                total += p.stat().st_size
        return total

    # -- the hierarchy: a keeper a trade, this keeper over all -----------
    def sync_trade(self, pick_id, now=None):
        """One trade's keeper, up to date, and indexed here."""
        now = time.time() if now is None else now
        with self.farm.lock:
            out = sync_trade_record(self.db, pick_id, now)
            self.db.commit()
        return out

    def trade_record(self, pick_id, now=None, read_only=False):
        """One trade's complete ordered record, synced first.

        Entries come back in the keeper's sequence with their kind,
        time, plain summary, full payload and hash chain, plus the
        keeper who owns them and the gaps it flags."""
        now = time.time() if now is None else now
        with self.farm.lock:
            synced = ({"pick_id": pick_id} if read_only and self._one(
                "SELECT pick_id FROM trade_keepers WHERE pick_id=?",
                (pick_id,)) else None if read_only else
                sync_trade_record(self.db, pick_id, now))
            if not read_only:
                self.db.commit()
            if synced is None:
                return None
            keeper = self._one("SELECT * FROM trade_keepers "
                               "WHERE pick_id=?", (pick_id,))
            entries = self._rows(
                "SELECT * FROM trade_records WHERE pick_id=? "
                "ORDER BY seq", (pick_id,))
            index = self._one("SELECT * FROM trade_record_index "
                              "WHERE pick_id=?", (pick_id,))
        for e in entries:
            try:
                e["payload"] = json.loads(e["payload"] or "{}")
            except ValueError:
                e["payload"] = {}
        keeper["gaps"] = json.loads(keeper.pop("gaps_json") or "[]")
        if index:
            index["gaps"] = json.loads(index.pop("gaps_json") or "[]")
        return {"pick_id": pick_id, "keeper": keeper, "index": index,
                "entries": entries,
                "timeline": sorted(entries, key=lambda e: (
                    e["ts"] is None, e["ts"] or 0, e["seq"])),
                "gaps": keeper["gaps"],
                "text": "%s holds %d ordered entries for pick %s%s."
                        % (keeper["keeper"], len(entries), pick_id,
                           "; gaps: " + " ".join(keeper["gaps"])
                           if keeper["gaps"] else "; no gaps")}

    def record_alert(self, pick_id, text, ts=None, payload=None,
                     kind="alert", source="alerts"):
        """The hook an alerts lane calls: one alert into that trade's
        own record, in sequence, hash-chained, then re-indexed.

        ``payload`` should carry whatever identifies the alert (its
        own id, level, numbers); the exact same alert sent twice is
        one entry, a changed one is distinct evidence. Returns the
        sync result plus ``alert_added``, or None for no such pick.
        It sends nothing and changes no trade."""
        ts = time.time() if ts is None else ts
        body = dict(payload or {})
        body.update(pick_id=pick_id, text=str(text), ts=ts)
        with self.farm.lock:
            if not self._one("SELECT id FROM dynamic_picks WHERE id=?",
                             (pick_id,)):
                return None
            assign_trade_keeper(self.db, pick_id, ts)
            added, _copies = _append_trade_entries(self.db, pick_id, [{
                "kind": kind, "source_table": source,
                "source_id": body.get("id"), "ts": ts, "priority": 40,
                "summary": str(text), "payload": body}], ts)
            out = sync_trade_record(self.db, pick_id, ts)
            self.db.commit()
        return dict(out or {}, alert_added=bool(added))

    def sync_trade_records(self, now=None, limit=100, deadline=None,
                           converge=True):
        """Dirty/missing/stale keepers first, in bounded batches,
        until 100% or the time deadline.  ``left`` is the real dirty
        count afterwards -- never total-minus-batch."""
        now = time.time() if now is None else now
        with self.farm.lock:
            if "dynamic_picks" not in self._tables():
                return {"synced": 0, "added": 0, "gaps": 0, "left": 0,
                        "trades": 0, "text": "No trades recorded yet."}
            total = self._one("SELECT COUNT(*) c FROM dynamic_picks")["c"]
        synced = added = gaps = batches = 0
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break
            with self.farm.lock:
                ids = dirty_pick_ids(self.db, limit=limit or 100)
            if not ids:
                break
            batches += 1
            for pick_id in ids:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                with self.farm.lock:
                    out = sync_trade_record(self.db, pick_id, now)
                    self.db.commit()
                if out:
                    synced += 1; added += out["added"]
                    gaps += bool(out["gaps"])
            if not converge:
                break
        with self.farm.lock:
            left = len(dirty_pick_ids(self.db))
            keepers = self._one(
                "SELECT COUNT(*) c FROM trade_keepers")["c"]
        return {"synced": synced, "added": added, "gaps": gaps,
                "trades": total, "keepers": keepers, "left": left,
                "batches": batches,
                "text": "%d trade records checked by their own keepers "
                        "and indexed by the main keeper; %d new "
                        "entries, %d trades with a gap flagged, %d "
                        "still behind." % (synced, added, gaps, left)}

    def trade_index(self, lane=None, state=None, limit=200):
        """The main keeper's index: every trade record it holds,
        metadata only. A trade's evidence is read through its own
        keeper, never rewritten from here."""
        where, args = [], []
        if lane:
            where.append("lane=?"); args.append(lane)
        if state:
            where.append("state=?"); args.append(state)
        with self.farm.lock:
            rows = self._rows(
                "SELECT * FROM trade_record_index %s "
                "ORDER BY created DESC, pick_id DESC LIMIT ?"
                % ("WHERE " + " AND ".join(where) if where else ""),
                tuple(args) + (int(limit),))
            counts = {r["state"]: r["c"] for r in self._rows(
                "SELECT state, COUNT(*) c FROM trade_record_index "
                "GROUP BY state")}
            picks = (self._one("SELECT COUNT(*) c FROM dynamic_picks")["c"]
                     if "dynamic_picks" in self._tables() else 0)
        for r in rows:
            r["gaps"] = json.loads(r.pop("gaps_json") or "[]")
        indexed = sum(counts.values())
        return {"keeper": MAIN_RECORDS_KEEPER, "trades": picks,
                "indexed": indexed, "unindexed": max(0, picks - indexed),
                "by_state": counts, "items": rows,
                "gaps": [r["pick_id"] for r in rows if r["gaps"]],
                "text": "The main keeper indexes %d of %d trade records, "
                        "each held by that trade's own Records Keeper."
                        % (indexed, picks)}

    def daily_trade_report(self, now=None, day=None):
        """The day from dynamic_picks ITSELF, never the partial index.
        Keeper coverage is reported beside it, honestly.  Local
        midnight to local midnight, so DST days are 23/25 hours."""
        now = time.time() if now is None else now
        day = day or local_datetime(now).date()
        if isinstance(day, str):
            from datetime import date as _d
            day = _d.fromisoformat(day[:10])
        start = datetime.combine(day, day_time.min).timestamp()
        end = datetime.combine(day + timedelta(days=1),
                               day_time.min).timestamp()
        with self.farm.lock:
            rows = self._rows(
                "SELECT p.*, k.pick_id AS has_keeper, "
                "i.gaps_json AS index_gaps FROM dynamic_picks p "
                "LEFT JOIN trade_keepers k ON k.pick_id=p.id "
                "LEFT JOIN trade_record_index i ON i.pick_id=p.id "
                "WHERE p.created>=? AND p.created<? ORDER BY p.id",
                (start, end)) if "dynamic_picks" in self._tables() else []
        lanes = {}
        for r in rows:
            d = lanes.setdefault(r["lane"], {
                "judged": 0, "in": 0, "settled": 0, "refused": 0,
                "pnl": 0.0, "gaps": [], "keepers": 0})
            d["judged"] += 1
            d["keepers"] += bool(r.get("has_keeper"))
            d["in"] += r["state"] in ("pending", "open")
            d["settled"] += r["state"] == "settled"
            d["refused"] += r["state"] in ("refused", "no_fill")
            if r["state"] == "settled":
                d["pnl"] = round(d["pnl"] + (r["pnl"] or 0.0), 4)
            if r.get("index_gaps") and json.loads(r["index_gaps"] or "[]"):
                d["gaps"].append(r["id"])
        keepers = sum(d["keepers"] for d in lanes.values())
        pnl = round(sum(d["pnl"] for d in lanes.values()), 4)
        return {"date": str(day), "lanes": lanes, "judged": len(rows),
                "start": start, "end": end, "keepers": keepers,
                "missing_keepers": len(rows) - keepers, "pnl": pnl,
                "gaps": [i for d in lanes.values() for i in d["gaps"]],
                "text": "%d pick%s judged today across %d lane%s, fake "
                        "result %s, %d of %d with its own keeper."
                        % (len(rows), "" if len(rows) == 1 else "s",
                           len(lanes), "" if len(lanes) == 1 else "s",
                           money_plain(pnl), keepers, len(rows))}

    def background_pass(self, now=None, seconds=30.0, picks=100,
                        daily=True, analyze=False):
        """The keeper's background pass, for the watcher.

        Never called inside a recording poll, and built so it cannot
        hold one up: the watcher runs it on its own thread with its
        own database connection, so the poll's lock is never touched;
        WAL reads do not block the poll's writes; trade records
        commit one short transaction a trade under a row and time
        budget; and a cross-process lock means the window's keeper
        and the watcher's never run at once. The daily pass keeps
        every existing rule -- integrity first, a verified backup
        before any exact copy goes -- and is only started while the
        budget still has room; put off, it stays due. One read phase
        (the integrity check itself) can run past the budget on a
        huge record, but it holds no poll lock and no writer."""
        now = time.time() if now is None else now
        started = time.monotonic()
        deadline = started + max(0.0, float(seconds))
        handle = open(self.data_dir / "records-keeper.lock", "a+", encoding="utf-8")
        try:
            lock_handle(handle, nonblocking=True)
        except BlockingIOError:
            handle.close()
            return {"ran": False, "skipped": True, "ts": now,
                    "text": "Another Records Keeper pass is already "
                            "running, so this one was skipped."}
        try:
            self.observe_heartbeats(now)
            trades = self.sync_trade_records(now, limit=picks,
                                             deadline=deadline)
            report = self.daily_trade_report(now)
            # The database-size EVENT (events.py): the keeper
            # measures the file it is already holding; if the
            # reclaimable space crossed the line, the alert
            # fires in this pass and the maintenance pass runs
            # on the event below -- the daily boundary is only
            # the backstop for growth under the line.
            threshold = None
            try:
                threshold = self._db_threshold_event(now)
            except Exception:
                threshold = None
            if threshold is not None:
                try:
                    from . import events
                    events.emit_alert(
                        self.farm, events.DB_THRESHOLD,
                        "The records database crossed its size "
                        "line: %.0f MiB on disk, %.0f MiB of it "
                        "free pages a keeper pass can reclaim "
                        "(%.0f%%). A maintenance pass runs on "
                        "this event now, not at the daily pass."
                        % (threshold["total_bytes"] / 1048576.0,
                           threshold["free_bytes"] / 1048576.0,
                           100 * threshold["free_fraction"]),
                        "records.db_threshold",
                        payload=threshold, now=now)
                except Exception:
                    pass
            due = None
            if daily and time.monotonic() < deadline:
                # No ANALYZE behind the watcher: it is the one
                # long write in the daily pass. The window's own
                # pass asks for it, in its quiet thread.
                due = self.run_due(now, analyze=analyze,
                                   force_event=threshold)
                if threshold is not None and due.get("ran"):
                    try:
                        self.farm.set_setting(
                            "records_db_threshold_watermark",
                            repr(float(threshold["total_bytes"])))
                    except Exception:
                        pass
            # The HISTORY/RECORDS crew's own learning pass lives
            # here, on the keeper's cadence -- never inside a
            # pick, never at a trade finish (architecture
            # .history_cycle, throttled to ~10 minutes).
            try:
                from .architecture import history_cycle
                history_cycle(self.farm, now)
            except Exception:
                pass
            dream = saved = maintenance = datapacks = None
            if time.monotonic() < deadline:
                try:
                    from .dreaming import run_dreaming_if_due
                    dream = run_dreaming_if_due(self.farm.trading, now)
                except Exception:
                    pass
                try:
                    from .daily_report import daily_report_due
                    saved = daily_report_due(self.farm, now)
                except Exception:
                    pass
                try:
                    maintenance = self.maintenance(now)
                except Exception:
                    pass
                try:
                    datapacks = self.verify_data_packs_due(now)
                except Exception:
                    datapacks = None
            swarm = getattr(self.farm, "swarm", None)
            if swarm is not None:
                try:
                    swarm.record_live_work(
                        "records_pass",
                        {"trades": trades, "ok": True},
                        started=now, finished=now,
                        payload={"cycle_id": round(now, 3)})
                    if dream:
                        swarm.record_live_work(
                            "memory_dreaming", dream, started=now,
                            finished=now,
                            payload={"cycle_id": round(now, 3)})
                    if saved:
                        swarm.record_live_work(
                            "daily_report", {"saved": saved["saved"]},
                            started=now, finished=now,
                            payload={"cycle_id": round(now, 3)})
                except Exception:
                    pass
            return {"ran": True, "skipped": False, "ts": now,
                    "trades": trades, "daily_report": report,
                    "daily": due, "dreaming": dream,
                    "saved_daily": saved, "maintenance": maintenance,
                    "data_packs": datapacks,
                    "seconds": time.monotonic() - started,
                    "text": trades["text"] + (
                        " " + due["text"] if due else
                        " The daily pass waits for the next quiet "
                        "pass; it is still due.")}
        finally:
            unlock_handle(handle)
            handle.close()

    # -- the data-verification worker ------------------------------------
    def verify_data_packs_due(self, now=None):
        """Daily due-check for the data-verification worker: the
        records pass is the trigger; the day is the cadence (the
        packs change on builds, not on minutes)."""
        now = time.time() if now is None else now
        try:
            last = float(self.farm.get_setting(
                "records_datapack_verify_last", "") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if last and now - last < 86400:
            return {"ran": False, "ts": now,
                    "next_due": last + 86400,
                    "text": "Data packs were verified %.0fh ago."
                            % ((now - last) / 3600.0)}
        out = self.verify_data_packs(now)
        try:
            self.farm.set_setting("records_datapack_verify_last",
                                  repr(float(now)))
        except Exception:
            pass
        return out

    def verify_data_packs(self, now=None):
        """The data-verification worker (Joshua's rule: things
        that require reports get a worker). On the records pass
        the crew re-verifies the program's data-pack claims
        against the source files on disk, read-only against
        every source:

        * each bundled packet file's cell count and sample total
          against the rows the farm actually imported under that
          file's own version label;
        * the Polymarket row-level record's presence and row
          count against its build record (the meta file the
          build wrote beside the parquet);
        * every coin-history file the download manifest lists,
          present on disk at its recorded size.

        A claim whose source is not on this machine is not
        checked -- nothing is claimed for data that is not here.
        Any mismatch raises a records_failure alert on the
        events spine at the moment it is found, and the verdict
        is written to the records audit either way."""
        now = time.time() if now is None else now
        issues = []
        checked = {}
        # -- packet files vs the imported tables ----------------
        from . import packets as _packets
        try:
            # The import is the program's own first act on any
            # farm that runs lanes; a farm whose records pass
            # runs first must not false-alert "nothing imported"
            # for files it simply has not imported yet. Ensuring
            # the import here makes the check what it claims to
            # be: the imported tables against the files on disk.
            _packets.ensure_packets(self.farm)
        except Exception:
            pass
        farm_rows = {}
        try:
            for r in self._rows(
                    "SELECT version, COUNT(*) AS cells, "
                    "COALESCE(SUM(n),0) AS samples FROM base_rates "
                    "GROUP BY version"):
                farm_rows[r["version"]] = r
        except Exception:
            farm_rows = {}
        for path in (_packets._DATA_PATH, _packets._data_path_v2()):
            name = os.path.basename(path)
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    payload = json.load(fh)
            except Exception as e:
                issues.append("Packet file %s cannot be read "
                              "(%s: %s)." % (name, type(e).__name__, e))
                continue
            version = payload.get("version")
            cells = payload.get("base_rates") or []
            want_cells = len(cells)
            want_samples = sum(int(c.get("n") or 0) for c in cells)
            checked[str(version)] = {"cells": want_cells,
                                     "samples": want_samples}
            row = farm_rows.get(version)
            if row is None:
                issues.append(
                    "Packet file %s (%s) is on disk but nothing "
                    "was imported under its version."
                    % (name, version))
            elif int(row["cells"]) != want_cells or \
                    int(row["samples"]) != want_samples:
                issues.append(
                    "Packet file %s (%s) claims %d cells and %d "
                    "samples; the farm holds %d cells and %d "
                    "samples under that version."
                    % (name, version, want_cells, want_samples,
                       int(row["cells"]), int(row["samples"])))
        # -- the row-level record vs its build record -----------
        from . import packet_learning as _pl
        parquet = _pl._rowlevel_path(self.farm)
        meta_dirs = []
        if parquet:
            meta_dirs.append(os.path.dirname(parquet))
        meta_dirs.append(str(self.data_dir))
        seen_meta = set()
        for folder in meta_dirs:
            meta_path = os.path.join(
                folder, "polymarket_rowlevel_meta.json")
            if meta_path in seen_meta or not os.path.exists(meta_path):
                continue
            seen_meta.add(meta_path)
            try:
                with open(meta_path, encoding="utf-8") as fh:
                    meta = json.load(fh)
                expected = int(meta["rows_out"])
            except Exception:
                continue
            local = os.path.join(folder,
                                 "polymarket_rowlevel.parquet")
            if not os.path.exists(local):
                issues.append(
                    "The row-level build record is in %s but the "
                    "parquet it describes is not there." % folder)
                continue
            actual = None
            try:
                import pyarrow.parquet as _pq
                actual = _pq.ParquetFile(local).metadata.num_rows
            except Exception:
                actual = None
            if actual is None:
                checked["rowlevel"] = {
                    "rows": expected, "counted": False}
            elif int(actual) != expected:
                issues.append(
                    "The row-level build record claims %d rows; "
                    "the parquet holds %d."
                    % (expected, int(actual)))
            else:
                checked["rowlevel"] = {"rows": expected,
                                        "counted": True}
        # -- coin history vs its download manifest --------------
        manifest_candidates = []
        if parquet:
            manifest_candidates.append(os.path.join(
                os.path.dirname(os.path.dirname(parquet)),
                "coins-history", "download_manifest.json"))
        manifest_candidates.append(os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "agent-farm", "phase2-data", "coins-history",
            "download_manifest.json"))
        for manifest_path in manifest_candidates:
            if not os.path.exists(manifest_path):
                continue
            try:
                with open(manifest_path, encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except Exception:
                continue
            base = os.path.dirname(manifest_path)
            missing = wrong_size = 0
            for key, entry in manifest.items():
                symbol, month = key.split("/")
                fpath = os.path.join(
                    base, symbol,
                    "%s-1h-%s.zip" % (symbol, month))
                if not os.path.exists(fpath):
                    missing += 1
                elif entry.get("size") is not None and \
                        os.path.getsize(fpath) != int(entry["size"]):
                    wrong_size += 1
            checked["coins"] = {"entries": len(manifest),
                                "missing": missing,
                                "wrong_size": wrong_size}
            if missing:
                issues.append(
                    "The coins manifest lists %d history files "
                    "that are not on disk." % missing)
            if wrong_size:
                issues.append(
                    "%d coin history files differ from the size "
                    "their manifest records." % wrong_size)
            break
        if issues:
            try:
                from . import events
                events.emit_alert(
                    self.farm, events.RECORDS_FAILURE,
                    "Data-pack verification found %d mismatch(es): "
                    "%s" % (len(issues), "; ".join(issues[:3])),
                    "records.verify_data_packs",
                    payload={"issues": issues[:10],
                             "count": len(issues)}, now=now)
            except Exception:
                pass
        try:
            self._audit("data_pack_verify", now,
                        detail={"ok": not issues, "issues": issues,
                                "checked": checked})
            self.db.commit()
        except Exception:
            pass
        return {"ran": True, "ok": not issues, "issues": issues,
                "checked": checked, "ts": now,
                "text": ("Data packs verified against their sources."
                         if not issues else
                         "Data-pack verification found %d "
                         "mismatch(es); the alert is on the record."
                         % len(issues))}

    # -- data health, search, retention ----------------------------------
    def observe_heartbeats(self, now=None):
        """Gap ledger: a lane silent past its stale bound opens a
        gap row; its next check closes it with start/end/duration.
        History is kept, not overwritten by the latest heartbeat."""
        now = time.time() if now is None else now
        with self.farm.lock:
            self.db.executescript(TRADE_SCHEMA)
            if "lane_heartbeat" not in self._tables():
                return []
            for r in self._rows("SELECT * FROM lane_heartbeat"):
                lane, last = r["lane"], r.get("last_check")
                if not last:
                    continue
                bound = LANE_STALE_SECONDS.get(lane, 900)
                open_row = self._one(
                    "SELECT * FROM lane_gap_ledger WHERE lane=? AND "
                    "end_ts IS NULL ORDER BY id DESC", (lane,))
                if open_row and last > open_row["start_ts"]:
                    self.db.execute(
                        "UPDATE lane_gap_ledger SET end_ts=?,seconds=? "
                        "WHERE id=?",
                        (last, last - open_row["start_ts"], open_row["id"]))
                    open_row = None
                if not open_row and now - last > bound:
                    self.db.execute(
                        "INSERT OR IGNORE INTO lane_gap_ledger(lane,"
                        "start_ts,status,detail) VALUES(?,?,?,?)",
                        (lane, last, r.get("status"),
                         "%s silent past %d seconds."
                         % (plain_lane(lane), bound)))
            self.db.commit()
            return self._rows("SELECT * FROM lane_gap_ledger "
                              "ORDER BY start_ts DESC LIMIT 50")

    def watcher_heartbeat(self, now=None, status="ok", detail="",
                          counts=None):
        """The watcher row that never existed live.  One call a
        cycle from watcher/app; also feeds the gap ledger."""
        now = time.time() if now is None else now
        trading = getattr(self.farm, "trading", None)
        if trading is not None and hasattr(trading, "heartbeat"):
            out = trading.heartbeat("watcher", status, detail,
                                    counts or {}, now=now,
                                    ok=status == "ok")
        else:
            out = {"lane": "watcher", "last_check": now, "status": status}
        self.observe_heartbeats(now)
        return out

    def data_health(self, now=None):
        now = time.time() if now is None else now
        gaps = self.observe_heartbeats(now)
        with self.farm.lock:
            tables, stale = {}, []
            checks = {"spot_candles": "ts", "spot_candles_tf": "ts",
                      "btc_minute_closes": "ts", "spot_scans": "ts",
                      "kalshi_snapshots": "ts", "scout_snapshots": "ts",
                      "polymarket_snapshots": "ts",
                      "dynamic_picks": "created", "arb_scans": "ts"}
            for table, col in checks.items():
                if table not in self._tables() \
                        or col not in self._columns(table):
                    continue
                r = self._one("SELECT COUNT(*) c, MAX(%s) m FROM %s"
                              % (_quote(col), _quote(table)))
                age = None if not r["m"] else max(0.0, now - r["m"])
                tables[table] = {"rows": r["c"], "latest": r["m"],
                                 "age_seconds": age}
                # Hourly candle rows are stamped at the candle START:
                # the newest closed one is normally 1-2 hours old,
                # plus the 5-minute scan and a deferred minute. A
                # flat 1-hour bound called fresh candles stale every
                # day (2026-12-16). Past 2h15 it really is behind.
                bound = 8100 if table == "spot_candles" else 3600
                if age is not None and age > bound and r["c"]:
                    stale.append(table)
            lanes = self._lanes(now)
            dirty = len(dirty_pick_ids(self.db))
            counts = self._counts()
            chain = (self._last("check") or {}).get("detail", {}).get(
                "chain", {})
        return {"ts": now, "lanes": lanes, "gap_ledger": gaps,
                "tables": tables, "stale_tables": stale,
                "dirty_picks": dirty, "counts": counts, "chain": chain,
                "database_bytes": self._database_bytes(),
                "database_mb": round(self._database_bytes() / 1048576, 2),
                "text": "Database %.1f MB; %d pick%s behind their "
                        "keeper; stale tables: %s."
                        % (self._database_bytes() / 1048576, dirty,
                           "" if dirty == 1 else "s",
                           ", ".join(stale) or "none")}



    def export_trade_record(self, pick_id, now=None):
        rec = self.trade_record(pick_id, now=now, read_only=True)
        if rec is None:
            return None
        lines = ["# Trade record %s" % pick_id, "", rec["text"], ""]
        for e in rec["timeline"]:
            lines.append("- %s [%s] %s" % (
                _stamp(e["ts"]), e["kind"], e["summary"]))
        root = self.data_dir / "memory" / "reports"
        root.mkdir(parents=True, exist_ok=True)
        path = root / ("trade-%s.md" % pick_id)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"path": str(path), "text": "\n".join(lines)}

    def health_alerts(self, now=None):
        """Real-event alerts data (fill, broken chain, cap-full,
        stale lane) for the alerts/UI lane.  Read only."""
        now = time.time() if now is None else now
        h = self.data_health(now)
        out = []
        if h["chain"].get("plain") and h["chain"].get("classification") \
                not in (None, "sound"):
            out.append({"kind": "records_chain", "urgent": True,
                        "text": h["chain"]["plain"]})
        for t in h["stale_tables"]:
            out.append({"kind": "stale_table", "urgent": False,
                        "text": "%s has had no new row for over an hour." % t})
        with self.farm.lock:
            if "spot_fills" in self._tables():
                for r in self._rows("SELECT * FROM spot_fills WHERE ts>=? "
                                    "ORDER BY ts DESC LIMIT 10",
                                    (now - 86400,)):
                    out.append({"kind": "fill", "urgent": False, "ts": r["ts"],
                                "text": "Coin fill: %s %s at %s." % (
                                    r.get("side"), r.get("quantity"),
                                    r.get("price"))})
            if "dynamic_picks" in self._tables():
                cap = self._one(
                    "SELECT COUNT(*) c FROM dynamic_picks WHERE "
                    "state='refused' AND created>=? AND (reason LIKE "
                    "'%cap%' OR reason LIKE '%left%')", (now - 3600,))
                if cap and cap["c"] >= 3:
                    out.append({"kind": "cap_full", "urgent": False,
                                "text": "Farm may be full: %d picks "
                                        "refused for room in the last "
                                        "hour." % cap["c"]})
        return out

    def search_records(self, query, limit=50):
        """Search trades/records/audit/memory for the UI lane.
        Read only; reading a pick here mutates nothing."""
        q = str(query or "").strip()
        if not q:
            return {"query": q, "items": [], "text": "Type something."}
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
            .replace("_", "\\_") + "%"
        items = []
        with self.farm.lock:
            if "dynamic_picks" in self._tables():
                for r in self._rows(
                        "SELECT id,created,lane,symbol,rule,state,reason,"
                        "pnl FROM dynamic_picks WHERE symbol LIKE ? "
                        "ESCAPE '\\' OR lane LIKE ? ESCAPE '\\' OR rule "
                        "LIKE ? ESCAPE '\\' OR state LIKE ? ESCAPE '\\' "
                        "OR reason LIKE ? ESCAPE '\\' OR CAST(id AS TEXT)=? "
                        "ORDER BY id DESC LIMIT ?",
                        (like,) * 5 + (q, int(limit))):
                    items.append(dict(r, kind="pick",
                                      label="%s pick %s (%s)"
                                      % (r["symbol"], r["id"], r["state"])))
            if "trade_records" in self._tables():
                for r in self._rows(
                        "SELECT pick_id,seq,kind,ts,summary FROM "
                        "trade_records WHERE summary LIKE ? ESCAPE '\\' "
                        "ORDER BY id DESC LIMIT ?", (like, int(limit))):
                    items.append(dict(r, kind="record",
                                      label=r["summary"]))
            if "trading_audit" in self._tables():
                for r in self._rows(
                        "SELECT id,ts,kind,reason FROM trading_audit "
                        "WHERE reason LIKE ? ESCAPE '\\' OR kind LIKE ? "
                        "ESCAPE '\\' ORDER BY id DESC LIMIT ?",
                        (like, like, int(limit))):
                    items.append(dict(r, kind="audit", label=r["reason"]))
        root = self.data_dir / "memory"
        if root.is_dir():
            for path in sorted(root.rglob("*.md"))[:500]:
                try:
                    text = path.read_text(encoding="utf-8",
                                          errors="replace")
                except OSError:
                    continue
                if q.lower() in text.lower():
                    items.append({"kind": "memory", "path": str(path),
                                  "label": str(path.relative_to(root))})
        return {"query": q, "items": items[:int(limit) * 2],
                "text": "%d result%s for %s."
                        % (len(items), "" if len(items) == 1 else "s", q)}

    # -- storage slices: archive, rollup, vacuum, verify -----------------
    def _rows_iter(self, sql, args=(), chunk=1000):
        """Stream result dicts in small fetches, so a slice never
        holds a whole fat table in memory."""
        cur = self.db.execute(sql, args)
        cols = [d[0] for d in cur.description or ()]
        while True:
            part = cur.fetchmany(chunk)
            if not part:
                return
            for r in part:
                yield dict(zip(cols, tuple(r)))

    def _hashes(self, table, rows):
        return [record_hash(table, {k: v for k, v in r.items()
                                    if k not in ("id", "_rid")})
                for r in rows]

    def _archive_db_slice(self, table, rows, now, cutoff):
        """The archive() pattern, bounded: the slice's rows land in
        their own database beside the record, with the same
        manifest, and every row is re-read and re-hashed before
        anything is removed. Returns the archive path."""
        folder = self.data_dir / "records-archive"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("agent-farm-records-%s-%s-%s.db" % (
            local_datetime(now).strftime("%Y%m%d-%H%M%S"), table,
            uuid.uuid4().hex[:8]))
        hashes = self._hashes(table, rows)
        saved = sqlite3.connect(str(path))
        try:
            saved.execute(
                "CREATE TABLE records_archive_manifest("
                "table_name TEXT, record_id INTEGER, record_hash TEXT, "
                "before_ts REAL, archived REAL)")
            sql = self._one(
                "SELECT sql FROM sqlite_master WHERE type='table' "
                "AND name=?", (table,))["sql"]
            saved.execute(sql)
            cols = [c for c in rows[0] if c != "_rid"]
            saved.executemany(
                "INSERT INTO %s(%s) VALUES(%s)"
                % (_quote(table), ", ".join(map(_quote, cols)),
                   ", ".join("?" * len(cols))),
                [[r[c] for c in cols] for r in rows])
            saved.executemany(
                "INSERT INTO records_archive_manifest VALUES(?,?,?,?,?)",
                [(table, r["_rid"], h, cutoff, now)
                 for r, h in zip(rows, hashes)])
            saved.commit()
            saved.row_factory = sqlite3.Row
            back = [dict(r) for r in saved.execute(
                "SELECT * FROM %s" % _quote(table))]
            if len(back) != len(rows) or sorted(
                    self._hashes(table, back)) != sorted(hashes):
                raise RuntimeError(
                    "The archive copy of %s did not verify, so "
                    "nothing was removed from the main record." % table)
        finally:
            saved.close()
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return path

    def _archive_gz_slice(self, table, rows, now, kind):
        """The same verified move for operational exhaust, as a
        compressed line file: every row is re-read from the file
        and re-hashed before anything is removed. The ledger row
        carries the SHA-256 of the exact decompressed bytes.
        Returns (path, sha256, hashes)."""
        import gzip
        folder = self.data_dir / "records-archive"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("agent-farm-%s-%s-%s.jsonl.gz" % (
            kind, local_datetime(now).strftime("%Y%m%d-%H%M%S"),
            uuid.uuid4().hex[:8]))
        hashes = self._hashes(table, rows)
        body = "".join(
            json.dumps(_jsonable({k: v for k, v in r.items()
                                  if k != "_rid"}),
                       sort_keys=True, default=str) + "\n"
            for r in rows).encode()
        digest = hashlib.sha256(body).hexdigest()
        with open(path, "wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw,
                               mtime=0) as gz:
                gz.write(body)
        with gzip.open(path, "rb") as gz:
            back_body = gz.read()
        if hashlib.sha256(back_body).hexdigest() != digest:
            raise RuntimeError(
                "The archive copy of %s did not verify, so nothing "
                "was removed from the main record." % table)
        back = [json.loads(line) for line in
                back_body.decode().splitlines() if line.strip()]
        if len(back) != len(rows) or sorted(
                self._hashes(table, back)) != sorted(hashes):
            raise RuntimeError(
                "The archive copy of %s did not verify, so nothing "
                "was removed from the main record." % table)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return path, digest, hashes

    def _delete_verified(self, table, rows, hashes):
        """Remove exactly the archived rows, re-hashing each one
        inside the transaction: a row that changed after its copy
        was made is left for the next pass. Returns the rows that
        actually left."""
        gone = []
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cols = self._columns(table)
            for r, h in zip(rows, hashes):
                cur = [dict(zip(cols, tuple(x))) for x in self.db.execute(
                    "SELECT %s FROM %s WHERE rowid=?" % (
                        ", ".join(map(_quote, cols)), _quote(table)),
                    (r["_rid"],))]
                if not cur or record_hash(
                        table, {k: v for k, v in cur[0].items()
                                if k != "id"}) != h:
                    continue
                self.db.execute("DELETE FROM %s WHERE rowid=?"
                                % _quote(table), (r["_rid"],))
                gone.append(r)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return gone

    def _ledger(self, now, table, kind, path, rows, digest, detail):
        self.db.execute(
            "INSERT INTO records_archive_ledger(ts,table_name,kind,"
            "archive_path,rows,sha256,detail) VALUES(?,?,?,?,?,?,?)",
            (now, table, kind, str(path), rows, digest,
             json.dumps(detail or {}, default=str)))
        self._audit("storage_archive", now, table=table,
                    backup_path=None,
                    detail={"kind": kind, "archive": str(path),
                            "rows": rows, "sha256": digest,
                            **(detail or {})})
        self.db.commit()

    def _rollup_counts(self, table, gone):
        """Per-day archived row counts, so a reader counting
        history before a time gets the same total it got before
        the rows moved (see archived_rows_before)."""
        days = {}
        for r in gone:
            if r.get("ts") is None:
                continue
            d = _day_start(float(r["ts"]))
            days[d] = days.get(d, 0) + 1
        was = self.db.in_transaction
        for d, n in days.items():
            self.db.execute(
                "INSERT INTO records_rollup_counts(table_name,"
                "day_start,rows) VALUES(?,?,?) ON CONFLICT(table_name,"
                "day_start) DO UPDATE SET rows=rows+excluded.rows",
                (table, d, n))
        if days and not was:
            self.db.commit()

    def _note_horizon(self, table, cutoff, now):
        row = self.db.execute(
            "SELECT value FROM records_params WHERE param=?",
            ("archive_horizon:" + table,)).fetchone()
        if row is None or float(row[0]) < cutoff:
            self._set_param(
                "archive_horizon:" + table, repr(float(cutoff)),
                "The oldest saved time still held live in %s; "
                "everything older is in a verified archive and "
                "counted by records_rollup_counts." % table, now)

    def _rollup_arb(self, gone, now):
        """The price-gap readers use whole-history aggregates of
        arb_scans -- totals, the coin/Kalshi split, the best net
        ever seen, and the newest scan's reason -- so the slice
        carries exactly those forward as the rows leave."""
        classes = {}
        for r in gone:
            cls = "coin" if str(r.get("product") or "").endswith(
                "-USD") else "kalshi"
            d = classes.setdefault(cls, {"n": 0, "net": None,
                                         "ts": None})
            d["n"] += 1
            if r.get("net") is not None and (d["net"] is None
                                             or r["net"] > d["net"]):
                d["net"] = float(r["net"])
            if r.get("ts") is not None and (d["ts"] is None
                                            or r["ts"] > d["ts"]):
                d["ts"] = float(r["ts"])
        for cls, d in classes.items():
            old = self._one(
                "SELECT rows, max_net, max_ts FROM arb_rollup "
                "WHERE class=?", (cls,)) or {}
            net = d["net"] if old.get("max_net") is None else (
                old["max_net"] if d["net"] is None else
                max(float(old["max_net"]), d["net"]))
            ts = d["ts"] if old.get("max_ts") is None else (
                old["max_ts"] if d["ts"] is None else
                max(float(old["max_ts"]), d["ts"]))
            self.db.execute(
                "INSERT INTO arb_rollup(class,rows,max_net,max_ts) "
                "VALUES(?,?,?,?) ON CONFLICT(class) DO UPDATE SET "
                "rows=rows+excluded.rows, max_net=excluded.max_net, "
                "max_ts=excluded.max_ts",
                (cls, d["n"], net, ts))
        # The gaps display's "latest" is the last-saved scan
        # (highest row id), so the rollup tracks that row, not
        # the highest saved time.
        newest = max(gone, key=lambda r: r.get("_rid") or 0)
        if newest.get("ts") is not None:
            key = "archived_latest:arb_scans"
            row = self.db.execute(
                "SELECT value FROM records_params WHERE param=?",
                (key,)).fetchone()
            old = None
            if row:
                try:
                    old = json.loads(row[0])
                except Exception:
                    old = None
            if not old or (newest.get("_rid") or 0) >= int(
                    old.get("rid") or 0):
                self._set_param(
                    key, json.dumps({"ts": float(newest["ts"]),
                                     "rid": newest.get("_rid"),
                                     "reason": newest.get("reason")}),
                    "The last-saved price-gap scan archived so "
                    "far; the gaps display takes the later of "
                    "this and the live table's last-saved scan.",
                    now)

    def _note_archived_ts(self, table, gone, now):
        """Record the distinct saved times and the newest saved
        time among rows that just left ``table``, so a reader
        counting distinct check times (or asking for the latest)
        gets the same answer it got before the rows moved."""
        seen = {float(r["ts"]) for r in gone
                if r.get("ts") is not None}
        if not seen:
            return
        was = self.db.in_transaction
        self.db.executemany(
            "INSERT OR IGNORE INTO records_archive_ts(table_name,"
            "ts) VALUES(?,?)", [(table, t) for t in sorted(seen)])
        if not was:
            self.db.commit()
        key = "archived_max_ts:" + table
        row = self.db.execute(
            "SELECT value FROM records_params WHERE param=?",
            (key,)).fetchone()
        newest = max(seen)
        if row is None or float(row[0]) < newest:
            self._set_param(
                key, repr(float(newest)),
                "The newest saved time archived out of %s so far; "
                "readers take the later of this and the live "
                "table's newest time." % table, now)

    def _slice_snapshots(self, now):
        """One snapshot/scan/book table per pass: rows older than
        the crew's window move to a verified archive database.
        Downloaded history (source='historical') never moves."""
        budget = self._param_int("slice_row_budget")
        cutoff = _day_start(now - self._param_float(
            "snapshot_live_days") * 86400)
        have = self._tables()
        start = int(self.farm.get_setting(
            "records_slice_snapshot_idx", "0") or 0)
        tables = [t for t in SNAPSHOT_ARCHIVE_TABLES if t in have
                  and SNAPSHOT_TS_COLUMNS.get(t, "ts")
                  in self._columns(t)]
        for step in range(len(tables)):
            table = tables[(start + step) % len(tables)]
            ts_col = SNAPSHOT_TS_COLUMNS.get(table, "ts")
            where, args = "%s<?" % _quote(ts_col), (cutoff,)
            if table == "kalshi_snapshots" and "source" in \
                    self._columns(table):
                where += " AND COALESCE(source,'live')<>'historical'"
            rows = list(self._rows_iter(
                "SELECT rowid AS _rid, * FROM %s WHERE %s "
                "ORDER BY %s LIMIT ?" % (_quote(table), where,
                                         _quote(ts_col)),
                args + (budget,)))
            if not rows:
                continue
            self.farm.set_setting("records_slice_snapshot_idx",
                                  str((start + step + 1) % len(tables)))
            path = self._archive_db_slice(table, rows, now, cutoff)
            gone = self._delete_verified(
                table, rows, self._hashes(table, rows))
            if ts_col != "ts":
                # The rollups key on "ts"; carry this table's own
                # time column under that name so its counts and
                # archived times read exactly like the family's.
                gone = [dict(r, ts=r[ts_col]) for r in gone]
            self._rollup_counts(table, gone)
            self._note_archived_ts(table, gone, now)
            if table == "arb_scans" and gone:
                self._rollup_arb(gone, now)
            self._note_horizon(table, cutoff, now)
            self._ledger(now, table, "snapshot-db", path, len(gone),
                         None, {"cutoff": cutoff})
            self.db.commit()
            return {table: len(gone)}
        return {}

    def _slice_ledger(self, now):
        """The provider request ledger: pacing and freshness read
        the last two hours; older rows roll up to per-day counts
        and archive compressed."""
        table = "provider_request_ledger"
        if table not in self._tables():
            return {}
        budget = self._param_int("slice_row_budget")
        cutoff = now - self._param_float("ledger_live_hours") * 3600
        rows = list(self._rows_iter(
            "SELECT rowid AS _rid, * FROM %s WHERE ts<? ORDER BY ts "
            "LIMIT ?" % _quote(table), (cutoff, budget)))
        if not rows:
            return {}
        path, digest, hashes = self._archive_gz_slice(
            table, rows, now, "ledger")
        gone = self._delete_verified(table, rows, hashes)
        groups = {}
        for r in gone:
            key = (_day_start(float(r["ts"])), r.get("host") or "",
                   r.get("lane") or "", r.get("outcome") or "")
            groups[key] = groups.get(key, 0) + 1
        for (d, host, lane, outcome), n in groups.items():
            self.db.execute(
                "INSERT INTO provider_request_rollup(day_start,host,"
                "lane,outcome,n) VALUES(?,?,?,?,?) ON CONFLICT("
                "day_start,host,lane,outcome) DO UPDATE SET "
                "n=n+excluded.n", (d, host, lane, outcome, n))
        self._ledger(now, table, "jsonl.gz", path, len(gone), digest,
                     {"cutoff": cutoff})
        self.db.commit()
        return {table: len(gone)}

    def _slice_decisions(self, now):
        """Picker decisions, pick-team checks and coordinator
        records: no reader past the latest, so past the window
        they roll up to per-day counts and archive compressed.
        The latest distribution per platform and role, and the
        latest compilation, are never in a slice."""
        budget = self._param_int("slice_row_budget")
        cutoff = _day_start(now - self._param_float(
            "decision_live_days") * 86400)
        have = self._tables()
        start = int(self.farm.get_setting(
            "records_slice_decision_idx", "0") or 0)
        tables = [t for t in DECISION_TABLES if t in have
                  and "ts" in self._columns(t)]
        for step in range(len(tables)):
            table = tables[(start + step) % len(tables)]
            guard = ""
            if table == "coord_distributions":
                guard = (" AND rowid NOT IN (SELECT MAX(rowid) FROM "
                         "coord_distributions GROUP BY platform, "
                         "target_role)")
            elif table == "coord_compilations":
                guard = (" AND rowid<>(SELECT MAX(rowid) FROM "
                         "coord_compilations)")
            rows = list(self._rows_iter(
                "SELECT rowid AS _rid, * FROM %s WHERE ts<?%s "
                "ORDER BY ts LIMIT ?" % (_quote(table), guard),
                (cutoff, budget)))
            if not rows:
                continue
            self.farm.set_setting("records_slice_decision_idx",
                                  str((start + step + 1) % len(tables)))
            path, digest, hashes = self._archive_gz_slice(
                table, rows, now, "decisions")
            gone = self._delete_verified(table, rows, hashes)
            if table in ("picker_decisions", "pick_team_checks"):
                groups = {}
                for r in gone:
                    key = (_day_start(float(r["ts"])), table,
                           r.get("platform") or "",
                           r.get("decision") or "")
                    groups[key] = groups.get(key, 0) + 1
                for (d, t, platform, decision), n in groups.items():
                    self.db.execute(
                        "INSERT INTO decisions_rollup(day_start,"
                        "table_name,platform,decision,n) VALUES"
                        "(?,?,?,?,?) ON CONFLICT(day_start,table_name,"
                        "platform,decision) DO UPDATE SET "
                        "n=n+excluded.n", (d, t, platform, decision, n))
            else:
                days = {}
                for r in gone:
                    d = _day_start(float(r["ts"]))
                    days[d] = days.get(d, 0) + 1
                for d, n in days.items():
                    self.db.execute(
                        "INSERT INTO coord_rollup(day_start,table_name,"
                        "n) VALUES(?,?,?) ON CONFLICT(day_start,"
                        "table_name) DO UPDATE SET n=n+excluded.n",
                        (d, table, n))
            self._ledger(now, table, "jsonl.gz", path, len(gone),
                         digest, {"cutoff": cutoff})
            self.db.commit()
            return {table: len(gone)}
        return {}

    def _slice_candidates(self, now):
        """Polymarket candidate history, reduced in place: the
        edge analyst reads the latest judgement per market per
        analyst day (ts // 86400, its own bucketing) and nothing
        else, so superseded judgements inside a closed day are
        archived and the day's latest stays. The display totals
        (rows, markets, checks, refusals by reason) are carried
        in candidate rollups, so they read the same after."""
        table = "polymarket_candidate_history"
        if table not in self._tables():
            return {}
        budget = self._param_int("slice_row_budget")
        cutoff = _day_start(now - self._param_float(
            "candidate_reduce_days") * 86400)
        rows = list(self._rows_iter(
            "SELECT rowid AS _rid, * FROM %s h WHERE h.ts<? AND "
            "EXISTS (SELECT 1 FROM %s n WHERE n.market_id=h.market_id "
            "AND CAST(n.ts/86400 AS INTEGER)=CAST(h.ts/86400 AS "
            "INTEGER) AND (n.ts>h.ts OR (n.ts=h.ts AND "
            "n.rowid>h.rowid))) ORDER BY h.ts LIMIT ?"
            % (_quote(table), _quote(table)), (cutoff, budget)))
        if not rows:
            return {}
        path, digest, hashes = self._archive_gz_slice(
            table, rows, now, "candidates")
        gone = self._delete_verified(table, rows, hashes)
        for r in gone:
            refused = 1 if r.get("verdict") == "refused" else 0
            self.db.execute(
                "INSERT INTO candidate_rollup(market_id,rows_archived,"
                "refused_archived) VALUES(?,?,?) ON CONFLICT(market_id) "
                "DO UPDATE SET rows_archived=rows_archived+excluded."
                "rows_archived, refused_archived=refused_archived+"
                "excluded.refused_archived",
                (r.get("market_id") or "", 1, refused))
            self.db.execute(
                "INSERT OR IGNORE INTO candidate_archive_ts(ts) "
                "VALUES(?)", (float(r["ts"]),))
            if refused:
                self.db.execute(
                    "INSERT INTO candidate_rollup_reason(reason,n,"
                    "max_ts) VALUES(?,?,?) ON CONFLICT(reason) DO "
                    "UPDATE SET n=n+excluded.n, max_ts=MAX(max_ts,"
                    "excluded.max_ts)",
                    (r.get("reason") or "", 1, float(r["ts"])))
        self._ledger(now, table, "jsonl.gz", path, len(gone), digest,
                     {"cutoff": cutoff})
        self.db.commit()
        return {table: len(gone)}

    def _slice_swarm(self, now):
        """Swarm and hive work logs: readers use the newest jobs
        per lead and the last few hundred finished workers per
        lead and role. Older finished jobs archive with their
        workers; unfinished work never moves."""
        have = self._tables()
        budget = self._param_int("slice_row_budget")
        keep_jobs = self._param_int("swarm_keep_jobs")
        keep_workers = self._param_int("swarm_keep_workers")
        moved = {}

        def rollup(table, rows, kind_of):
            groups = {}
            for r in rows:
                stamp = r.get("finished") or r.get("created") \
                    or r.get("started") or now
                key = (_day_start(float(stamp)), table,
                       r.get("lead") or "", kind_of(r),
                       r.get("status") or r.get("state") or "")
                groups[key] = groups.get(key, 0) + 1
            for (d, t, lead, kind, status), n in groups.items():
                self.db.execute(
                    "INSERT INTO swarm_rollup(day_start,table_name,"
                    "lead,kind,status,n) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(day_start,table_name,lead,kind,"
                    "status) DO UPDATE SET n=n+excluded.n",
                    (d, t, lead, kind, status, n))

        def move(table, rows, kind):
            """Archive + delete one bounded batch; returns the rows
            that actually left."""
            if not rows or budget_left[0] <= 0:
                return []
            rows = rows[:budget_left[0]]
            path, digest, hashes = self._archive_gz_slice(
                table, rows, now, kind)
            gone = self._delete_verified(table, rows, hashes)
            budget_left[0] -= len(gone)
            if gone:
                rollup(table, gone, lambda r: r.get("kind")
                       or r.get("job") or "")
                self._ledger(now, table, "jsonl.gz", path, len(gone),
                             digest, {})
                self.db.commit()
                moved[table] = moved.get(table, 0) + len(gone)
            return gone

        budget_left = [budget]
        if "swarm_jobs" in have:
            marks = ",".join("?" * len(SWARM_TERMINAL))
            victims = []
            for lead in [r[0] for r in self.db.execute(
                    "SELECT DISTINCT lead FROM swarm_jobs")]:
                edge = self.db.execute(
                    "SELECT id FROM swarm_jobs WHERE lead IS ? AND "
                    "status IN (%s) ORDER BY id DESC LIMIT 1 "
                    "OFFSET ?" % marks,
                    (lead, *SWARM_TERMINAL, keep_jobs - 1)).fetchone()
                if not edge:
                    continue        # this lead has <= keep finished
                victims += list(self._rows_iter(
                    "SELECT rowid AS _rid, * FROM swarm_jobs WHERE "
                    "lead IS ? AND status IN (%s) AND id<? ORDER BY "
                    "id LIMIT ?" % marks,
                    (lead, *SWARM_TERMINAL, edge[0],
                     max(0, budget_left[0] - len(victims)))))
                if len(victims) >= budget_left[0]:
                    break
            kinds = {r["id"]: r.get("kind") or "" for r in victims}
            gone_jobs = move("swarm_jobs", victims, "swarm-jobs")
            if gone_jobs and "swarm_workers" in have:
                ids = [r["id"] for r in gone_jobs]
                workers = list(self._rows_iter(
                    "SELECT rowid AS _rid, * FROM swarm_workers "
                    "WHERE job_id IN (%s) ORDER BY id"
                    % ",".join("?" * len(ids)), tuple(ids)))
                for w in workers:
                    w["kind"] = kinds.get(w.get("job_id"), "")
                move("swarm_workers", workers, "swarm-workers")
        if "swarm_workers" in have and budget_left[0] > 0:
            marks = ",".join("?" * len(SWARM_TERMINAL))
            rows = list(self._rows_iter(
                "SELECT rowid AS _rid, id, lead, role FROM "
                "swarm_workers WHERE status IN (%s) ORDER BY id DESC"
                % marks, tuple(SWARM_TERMINAL)))
            seen, extra = {}, []
            for r in rows:
                key = (r.get("lead"), r.get("role"))
                seen[key] = seen.get(key, 0) + 1
                if seen[key] > keep_workers:
                    extra.append(r["id"])
            if extra:
                full = list(self._rows_iter(
                    "SELECT rowid AS _rid, * FROM swarm_workers "
                    "WHERE id IN (%s) ORDER BY id"
                    % ",".join("?" * len(extra)), tuple(extra)))
                move("swarm_workers", full, "swarm-workers")
        if "hive_jobs" in have and budget_left[0] > 0:
            victims = []
            for lead in [r[0] for r in self.db.execute(
                    "SELECT DISTINCT lead FROM hive_jobs")]:
                edge = self.db.execute(
                    "SELECT id FROM hive_jobs WHERE lead IS ? AND "
                    "finished IS NOT NULL ORDER BY id DESC LIMIT 1 "
                    "OFFSET ?", (lead, keep_jobs - 1)).fetchone()
                if not edge:
                    continue
                victims += list(self._rows_iter(
                    "SELECT rowid AS _rid, * FROM hive_jobs WHERE "
                    "lead IS ? AND finished IS NOT NULL AND id<? "
                    "ORDER BY id LIMIT ?",
                    (lead, edge[0],
                     max(0, budget_left[0] - len(victims)))))
                if len(victims) >= budget_left[0]:
                    break
            move("hive_jobs", victims, "hive-jobs")
        if "hive_workers" in have and budget_left[0] > 0:
            orphans = list(self._rows_iter(
                "SELECT rowid AS _rid, * FROM hive_workers WHERE "
                "job_id NOT IN (SELECT id FROM hive_jobs) ORDER BY id"))
            move("hive_workers", orphans, "hive-workers")
        return moved

    def _slice_cache(self, now):
        """Expired provider cache rows: their own reader never
        serves them again (it returns None at expiry), and the
        writer's own housekeeping deletes them a day past expiry.
        The slice applies that same rule on the crew's cadence,
        counted, with no archive -- a cache entry is reproducible
        by refetching, and the request itself is in the ledger."""
        if "provider_cache" not in self._tables():
            return {}
        budget = self._param_int("slice_row_budget")
        rows = [r[0] for r in self.db.execute(
            "SELECT cache_key FROM provider_cache WHERE "
            "expires_ts<? ORDER BY expires_ts LIMIT ?",
            (now - 86400, budget))]
        if not rows:
            return {}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "DELETE FROM provider_cache WHERE cache_key IN (%s)"
                % ",".join("?" * len(rows)), tuple(rows))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        self._audit("storage_cache_purge", now, table="provider_cache",
                    detail={"rows": len(rows),
                            "rule": "expires_ts a day past, the "
                                    "writer's own housekeeping rule"})
        self.db.commit()
        return {"provider_cache": len(rows)}

    def _slice_cycle_log(self, now):
        """The watcher cycle log (v2.4.19): written every cycle,
        read by no program -- a person or the monitor reads
        recent cycles when a stall is being diagnosed. Finished
        rows past the keeper's window archive compressed and
        their per-day counts roll up, so the totals stay true
        forever. A row with no finish time NEVER moves, at any
        age: it is the stall watchdog's evidence that a cycle
        started and never finished."""
        table = "watcher_cycle_log"
        if table not in self._tables():
            return {}
        budget = self._param_int("slice_row_budget")
        cutoff = _day_start(now - self._param_float(
            "cycle_log_live_days") * 86400)
        rows = list(self._rows_iter(
            "SELECT rowid AS _rid, * FROM %s WHERE finished "
            "IS NOT NULL AND started<? ORDER BY started LIMIT ?"
            % _quote(table), (cutoff, budget)))
        if not rows:
            return {}
        path, digest, hashes = self._archive_gz_slice(
            table, rows, now, "cycle-log")
        gone = self._delete_verified(table, rows, hashes)
        # The rollups key on "ts"; the log's saved time is its
        # start, carried under that name like the orderbooks'.
        stamped = [dict(r, ts=r["started"]) for r in gone]
        self._rollup_counts(table, stamped)
        self._note_archived_ts(table, stamped, now)
        self._note_horizon(table, cutoff, now)
        self._ledger(now, table, "jsonl.gz", path, len(gone),
                     digest, {"cutoff": cutoff})
        self.db.commit()
        return {table: len(gone)}

    # -- verification in rotation -----------------------------------------
    def _verify_chunk(self, table, state, budget, now):
        """Read one bounded chunk of one table end to end, in
        rowid order, hashing every row. Returns (rows_read,
        finished, error). A read that raises is the corruption
        signal: the slice stops there and the verdict is written."""
        upto = int(state.get("upto") or 0) if state else 0
        digest = hashlib.sha256(bytes.fromhex(
            state["chunk_checksum"])) if state and \
            state.get("chunk_checksum") else hashlib.sha256()
        read = 0
        try:
            cur = self.db.execute(
                "SELECT rowid AS _rid, * FROM %s WHERE rowid>? "
                "ORDER BY rowid" % _quote(table), (upto,))
            cols = [d[0] for d in cur.description or ()]
            while read < budget:
                part = cur.fetchmany(min(1000, budget - read))
                if not part:
                    return read, True, None
                for raw in part:
                    row = dict(zip(cols, tuple(raw)))
                    upto = int(row["_rid"])
                    digest.update(bytes.fromhex(record_hash(
                        table, {k: v for k, v in row.items()
                                if k not in ("id", "_rid")})))
                    read += 1
            return read, False, None
        except sqlite3.Error as e:
            return read, False, str(e)
        finally:
            self._verify_save_chunk(table, upto, read, digest, now)

    def _verify_save_chunk(self, table, upto, added, digest, now):
        row = self.db.execute(
            "SELECT chunk_rows FROM records_verify_state WHERE "
            "table_name=?", (table,)).fetchone()
        total = (row[0] if row else 0) + added
        self.db.execute(
            "INSERT INTO records_verify_state(table_name,upto,"
            "chunk_rows,chunk_checksum,last_pass_ts) VALUES(?,?,?,?,?) "
            "ON CONFLICT(table_name) DO UPDATE SET upto=excluded.upto,"
            "chunk_rows=excluded.chunk_rows,chunk_checksum=excluded."
            "chunk_checksum,last_pass_ts=excluded.last_pass_ts",
            (table, upto, total, digest.hexdigest(), now))
        self.db.commit()

    def _verify_finish(self, table, state, now):
        """A table's read is complete: reconcile its index counts
        and foreign keys, check an append-only table for silent
        content change, and record the verdict."""
        problems = []
        rows = int(state.get("chunk_rows") or 0)
        try:
            for idx in self._rows(
                    "SELECT name, sql FROM sqlite_master WHERE "
                    "type='index' AND tbl_name=?", (table,)):
                sql = idx.get("sql") or ""
                if not sql or "WHERE" in sql.upper():
                    continue        # partial index: counts differ
                inner = sql[sql.find("(") + 1:sql.rfind(")")]
                if "(" in inner:
                    continue        # expression index
                n = self.db.execute(
                    "SELECT COUNT(*) FROM %s INDEXED BY %s"
                    % (_quote(table), _quote(idx["name"]))).fetchone()[0]
                if n != rows:
                    problems.append("index %s holds %d entries for "
                                    "%d rows" % (idx["name"], n, rows))
            keys = [tuple(r) for r in self.db.execute(
                "PRAGMA foreign_key_check('%s')"
                % table.replace("'", "''"))]
            if keys:
                problems.append("%d foreign key problems"
                                % len(keys))
        except sqlite3.Error as e:
            problems.append(str(e))
        checksum = state.get("chunk_checksum")
        prev = self._one(
            "SELECT * FROM records_verify_state WHERE table_name=?",
            (table,))
        drift = bool(
            table in APPEND_ONLY_TABLES and prev
            and prev.get("last_ok") == 1
            and prev.get("rows") == rows
            and prev.get("max_rowid") == int(state.get("upto") or 0)
            and prev.get("checksum") and checksum
            and prev["checksum"] != checksum)
        if drift:
            problems.append("content changed while the row count "
                            "and last row stood still (append-only "
                            "table)")
        ok = not problems
        self.db.execute(
            "UPDATE records_verify_state SET last_ok=?, ok_ts=?, "
            "rows=?, max_rowid=?, checksum=?, detail=? WHERE "
            "table_name=?",
            (1 if ok else 0, now, rows, int(state.get("upto") or 0),
             checksum, "; ".join(problems) if problems else "verified",
             table))
        self.db.commit()
        if not ok:
            self._event(
                "records_verify", "corruption_found",
                "Rotating verification of %s failed: %s. The table "
                "is flagged in records_verify_state and the daily "
                "pass will refuse removals until it verifies again."
                % (table, "; ".join(problems)),
                payload={"table": table, "problems": problems},
                now=now)
        return ok

    def verify_slice(self, now=None, row_budget=None):
        """One bounded slice of the rotating verification: the
        next tables in rotation, read in chunks of at most
        row_budget rows in total, until the whole database has
        been covered -- then the rotation starts over. Verdicts
        land in records_verify_state and, on failure, in
        process_events."""
        now = time.time() if now is None else now
        budget = int(row_budget) if row_budget else \
            self._param_int("verify_row_budget")
        with self.farm.lock:
            tables = sorted(t for t in self._tables()
                            if not t.startswith("sqlite_"))
            if not tables:
                return {"ok": True, "tables": [], "rotation_done": True}
            rotation = int(self.farm.get_setting(
                "records_verify_rotation", "1") or 1)
            states = {r["table_name"]: r for r in self._rows(
                "SELECT * FROM records_verify_state")}
            cursor = int(self.farm.get_setting(
                "records_verify_cursor", "0") or 0) % len(tables)
            order = tables[cursor:] + tables[:cursor]
            spent, done, bad = 0, [], []
            worked_last = None
            for table in order:
                state = states.get(table)
                if state and state.get("rotation") == rotation \
                        and state.get("last_ok") is not None \
                        and not state.get("upto"):
                    continue            # already done this rotation
                if spent >= budget and (done or worked_last):
                    break
                worked_last = table
                if not state or state.get("rotation") != rotation:
                    self.db.execute(
                        "INSERT INTO records_verify_state(table_name,"
                        "rotation,upto,chunk_rows,chunk_checksum) "
                        "VALUES(?,?,0,0,'') ON CONFLICT(table_name) DO "
                        "UPDATE SET rotation=excluded.rotation,"
                        "upto=0,chunk_rows=0,chunk_checksum=''",
                        (table, rotation))
                    self.db.commit()
                    state = self._one(
                        "SELECT * FROM records_verify_state WHERE "
                        "table_name=?", (table,))
                read, finished, error = self._verify_chunk(
                    table, state, max(1, budget - spent), now)
                spent += read
                if error is not None:
                    self.db.execute(
                        "UPDATE records_verify_state SET last_ok=0, "
                        "ok_ts=?, detail=? WHERE table_name=?",
                        (now, "read failed: %s" % error, table))
                    self.db.commit()
                    self._event(
                        "records_verify", "corruption_found",
                        "Rotating verification could not read %s: "
                        "%s. The table is flagged in "
                        "records_verify_state and the daily pass "
                        "will refuse removals until it verifies "
                        "again." % (table, error),
                        payload={"table": table, "error": error},
                        now=now)
                    bad.append(table)
                    break
                state = self._one(
                    "SELECT * FROM records_verify_state WHERE "
                    "table_name=?", (table,))
                if finished:
                    if self._verify_finish(table, state, now):
                        done.append(table)
                    else:
                        bad.append(table)
                    self.db.execute(
                        "UPDATE records_verify_state SET upto=0, "
                        "chunk_rows=0, chunk_checksum='' WHERE "
                        "table_name=?", (table,))
                    self.db.commit()
            states = {r["table_name"]: r for r in self._rows(
                "SELECT * FROM records_verify_state")}
            remaining = [t for t in tables
                         if not (states.get(t) and states[t].get(
                             "rotation") == rotation and states[t].get(
                             "last_ok") is not None
                             and not states[t].get("upto"))]
            rotation_done = not remaining
            cursor = (tables.index(worked_last) % len(tables)
                      if worked_last and not rotation_done else 0)
            self.farm.set_setting("records_verify_cursor", str(cursor))
            if rotation_done:
                self.farm.set_setting("records_verify_rotation",
                                      str(rotation + 1))
                self.farm.set_setting("records_verify_rotation_ts",
                                      repr(now))
                standing_bad = sorted(
                    t for t, s in states.items()
                    if s.get("last_ok") == 0)
                self._event(
                    "records_verify", "rotation_complete",
                    "Rotating verification covered all %d tables. "
                    "%s" % (len(tables), "Every table verified."
                            if not standing_bad else
                            "Problems stand in: %s."
                            % ", ".join(standing_bad)),
                    payload={"tables": len(tables), "bad": standing_bad,
                             "rotation": rotation}, now=now)
            return {"ok": not bad, "tables": done, "bad": bad,
                    "rows_read": spent, "rotation": rotation,
                    "rotation_done": rotation_done}

    def _rotation_integrity(self):
        """The daily pass's gate on a large record: the rotation's
        standing verdicts, in the shape _integrity() returns. A
        table that failed verification keeps the gate closed until
        it verifies again; a table never yet verified does not
        close it (the rotation is the check now, and it is
        recorded), but the coverage is stated in the messages."""
        states = {r["table_name"]: r for r in self._rows(
            "SELECT * FROM records_verify_state")}
        tables = [t for t in self._tables()
                  if not t.startswith("sqlite_")]
        bad = [t for t in tables if states.get(t)
               and states[t].get("last_ok") == 0]
        verified = sum(1 for t in tables if states.get(t)
                       and states[t].get("last_ok") == 1)
        last = self.farm.get_setting("records_verify_rotation_ts", "")
        messages = (
            ["rotating verification found problems in: %s"
             % ", ".join(bad)] if bad else
            ["rotating verification: %d of %d tables verified, "
             "last full rotation %s"
             % (verified, len(tables),
                _stamp(float(last)) if last else "not yet complete")])
        return {"ok": not bad, "messages": messages,
                "foreign_key_problems": []}

    def _page_count(self):
        return self.db.execute("PRAGMA page_count").fetchone()[0]

    # -- vacuum: slices now, one window operation to enable ----------------
    def _vacuum_slice(self, now):
        mode = self.db.execute("PRAGMA auto_vacuum").fetchone()[0]
        free = self.db.execute("PRAGMA freelist_count").fetchone()[0]
        out = {"auto_vacuum": mode, "freelist_pages": free,
               "freed_pages": 0}
        if mode == 2 and free > 0:
            # One PRAGMA call releases only the pages already at
            # the end of the file; when the last page is live it
            # relocates that one page and stops. So the slice
            # repeats the call, each time with the pages left in
            # this pass's budget, until the budget is spent or a
            # call frees nothing. Every call is a single small
            # step, and the pass never frees more than its budget.
            budget = self._param_int("vacuum_page_budget")
            freed = 0
            while freed < budget:
                before = self._page_count()
                self.db.execute("PRAGMA incremental_vacuum(%d)"
                                % (budget - freed))
                moved = before - self._page_count()
                if moved <= 0:
                    break
                freed += moved
            out["freed_pages"] = freed
            out["freelist_pages"] = self.db.execute(
                "PRAGMA freelist_count").fetchone()[0]
        return out

    def enable_incremental_vacuum(self, now=None):
        """The one maintenance-window operation: switch the file
        to incremental auto-vacuum. SQLite only changes the mode
        across a full VACUUM, so this is by name only, after a
        verified backup and a clean integrity check, exactly like
        compact(). Nothing calls it automatically."""
        now = time.time() if now is None else now
        with self.farm.lock:
            mode = self.db.execute("PRAGMA auto_vacuum").fetchone()[0]
            if mode == 2:
                return {"ok": True, "already": True, "ts": now,
                        "text": "The record already returns space "
                                "in slices; nothing to enable."}
            integrity = self._integrity()
            if not integrity["ok"]:
                return {"ok": False, "backup": None, "ts": now,
                        "integrity": integrity,
                        "text": "The records database failed its "
                                "integrity check, so its vacuum "
                                "mode was not changed."}
            path = self._make_backup(now, "before-auto-vacuum")
            before = self._database_bytes()
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self.db.execute("VACUUM")
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            mode = self.db.execute("PRAGMA auto_vacuum").fetchone()[0]
            after = self._database_bytes()
            checked = self._integrity()
            self._audit("auto_vacuum_enabled", now, backup_path=path,
                        detail={"bytes_before": before,
                                "bytes_after": after,
                                "mode": mode,
                                "integrity_ok": checked["ok"]})
            self.db.commit()
        return {"ok": checked["ok"] and mode == 2,
                "backup": str(path), "ts": now,
                "bytes_before": before, "bytes_after": after,
                "integrity": checked,
                "text": ("The record now returns space in slices: "
                         "incremental auto-vacuum is on, after a "
                         "verified backup, and every record stayed."
                         if checked["ok"] and mode == 2 else
                         "The vacuum mode change ran after a "
                         "verified backup but did not verify; the "
                         "backup is the safe copy.")}

    def _resize_slice_budget(self, step_seconds, step_rows,
                               budget_seconds, step_count, now):
        """Size the next archive slices from this pass's measured
        cost on this database. The v242 row budget was a prior: on
        a slow disk one 20,000-row slice can itself run for
        minutes, so the standing budget is set to the rows that
        fit one slice's share of the pass budget at the measured
        seconds per row -- in whichever direction the measurement
        points. It shrinks when the measured cost rises, and it
        grows back when the measured cost falls: a budget fitted
        during one congested hour and then held forever while the
        disk sits idle starves the slices exactly as surely as an
        oversized slice stalls a pass (the v2.4.9 record: fitted
        down to 282 rows on XP's disk under load, never refitted
        up, and a 371,986-row backlog outran the passes for
        days). Measurements too small to time reliably leave the
        standing budget alone; the pass deadline still guards the
        total. The measurement and the decision are written to
        records_params with their basis, so the sizing is the
        crew's own record, not a constant."""
        archive_names = ("snapshots", "ledger", "decisions",
                         "candidates", "swarm", "cache")
        rows = sum(int(step_rows.get(name) or 0)
                   for name in archive_names)
        seconds = sum(float(step_seconds.get(name) or 0.0)
                      for name in archive_names)
        if rows <= 0 or seconds < 0.25:
            return None
        measured_rows = rows
        measured_seconds = seconds
        prior_rows = self.db.execute(
            "SELECT value FROM records_params WHERE param=?",
            ("storage_measured_rows",)).fetchone()
        prior_seconds = self.db.execute(
            "SELECT value FROM records_params WHERE param=?",
            ("storage_measured_seconds",)).fetchone()
        if prior_rows is not None and prior_seconds is not None:
            try:
                measured_rows += int(float(prior_rows[0]))
                measured_seconds += float(prior_seconds[0])
            except (TypeError, ValueError):
                measured_rows, measured_seconds = rows, seconds
        seconds_per_row = measured_seconds / measured_rows
        target = max(1.0, float(budget_seconds)) / max(
            1, int(step_count) + 1)
        current = self._param_int("slice_row_budget")
        fitted = int(target / seconds_per_row) if seconds_per_row > 0 \
            else current
        result = {"rows": rows, "seconds": seconds,
                  "measured_rows": measured_rows,
                  "measured_seconds": measured_seconds,
                  "seconds_per_row": seconds_per_row,
                  "target_slice_seconds": target,
                  "before": current, "after": current}
        self._set_param(
            "storage_measured_rows", str(measured_rows),
            "Cumulative rows moved by timed storage-pass archive "
            "slices on this database.", now)
        self._set_param(
            "storage_measured_seconds", repr(measured_seconds),
            "Cumulative measured seconds spent moving those rows "
            "on this database.", now)
        if fitted != current:
            result["after"] = max(1, fitted)
            self._set_param(
                "slice_row_budget", str(result["after"]),
                "Sized from the storage crew's own measured record "
                "on this database: %d rows in %.3f seconds "
                "(%.6f seconds per row over %d measured rows); "
                "one slice is fitted to %.3f seconds, its share of "
                "the %.1f-second pass budget. The fit is applied "
                "in both directions: %s."
                % (rows, seconds, seconds_per_row, measured_rows,
                   target, float(budget_seconds),
                   "the measured cost fell, so the slice grows "
                   "back toward the fit" if fitted > current else
                   "the measured cost rose, so the slice shrinks "
                   "to the fit"), now)
        return result

    # -- the storage pass itself ---------------------------------------------
    def storage_pass(self, now=None, budget_seconds=25.0):
        """The records crew's storage pass, on its own cadence:
        one verification slice, bounded slices of each archive
        family, the expired-cache purge, and one vacuum slice.
        The archive families slice in rounds: while the last
        round still moved rows (a backlog remains) and the pass's
        own deadline still has room, they slice again, so a pass
        drains toward caught-up instead of advancing one slice
        per family while the record grows faster. Every slice is
        row-bounded and deadline-aware, so the pass can never
        stall a trading cycle; what does not fit waits for the
        next pass, still due. Nothing here touches an evidence
        table."""
        now = time.time() if now is None else now
        with self.farm.lock:
            last = self.farm.get_setting("records_storage_last", "")
            interval = self._param_float("storage_interval_seconds")
            if last and now - float(last) < interval:
                return {"ran": False, "ts": now,
                        "next_due": float(last) + interval,
                        "text": "Storage was tended %.0fs ago."
                                % (now - float(last))}
            self.farm.set_setting("records_storage_last", repr(now))
            started = time.monotonic()
            deadline = started + max(1.0, float(budget_seconds))
            out = {"ran": True, "ts": now, "verify": None,
                   "archive": {}, "vacuum": None, "errors": []}
            steps = (("verify", lambda: self.verify_slice(now)),
                     ("snapshots", lambda: self._slice_snapshots(now)),
                     ("ledger", lambda: self._slice_ledger(now)),
                     ("decisions", lambda: self._slice_decisions(now)),
                     ("candidates", lambda: self._slice_candidates(now)),
                     ("swarm", lambda: self._slice_swarm(now)),
                     ("cache", lambda: self._slice_cache(now)),
                     ("cycle_log",
                      lambda: self._slice_cycle_log(now)))
            step_seconds = {}
            step_rows = {}

            def run_step(name, step):
                """One slice, timed and recorded like every slice
                before it; returns the rows it moved. A family's
                archive entry accumulates across rounds."""
                step_started = time.monotonic()
                moved_rows = 0
                try:
                    result = step()
                    if name == "verify":
                        out["verify"] = result
                    elif result:
                        family = out["archive"].setdefault(name, {})
                        if isinstance(result, dict):
                            for table, n in result.items():
                                if isinstance(n, int):
                                    family[table] = family.get(
                                        table, 0) + n
                                    moved_rows += n
                        step_rows[name] = step_rows.get(name, 0) \
                            + moved_rows
                except Exception as e:
                    out["errors"].append("%s: %s" % (name, e))
                    self._event(
                        "records_storage", "error",
                        "The storage pass's %s slice failed: %s: %s. "
                        "Nothing was removed by that slice; the "
                        "failure is recorded here."
                        % (name, type(e).__name__, e),
                        payload={"step": name,
                                 "error_type": type(e).__name__,
                                 "error": str(e)}, now=now)
                finally:
                    step_seconds[name] = step_seconds.get(name, 0.0) \
                        + (time.monotonic() - step_started)
                return moved_rows

            for name, step in steps:
                if time.monotonic() > deadline and name != "verify":
                    out.setdefault("deferred", []).append(name)
                    continue
                run_step(name, step)
            # A slice that filled its row budget may be the front
            # of a backlog, not the whole of it: one bounded slice
            # per family per pass drains at the slice's pace while
            # the record grows at its own, and on XP that gap
            # compounded to a 371,986-row backlog the passes could
            # never catch. So while the last round still moved
            # rows -- the measured sign a backlog remains -- and
            # this pass's own deadline still has room, the archive
            # families slice again. The round that moves nothing
            # is the caught-up round, and the deadline ends the
            # pass either way; what genuinely does not fit stays
            # due for the next pass.
            rounds = 1
            round_moved = sum(step_rows.values())
            while round_moved > 0 and time.monotonic() < deadline:
                round_moved = 0
                for name, step in steps[1:]:
                    if time.monotonic() > deadline:
                        break
                    round_moved += run_step(name, step)
                if round_moved:
                    rounds += 1
            out["rounds"] = rounds
            vacuum_started = time.monotonic()
            try:
                out["vacuum"] = self._vacuum_slice(now)
            except Exception as e:
                out["errors"].append("vacuum: %s" % e)
            step_seconds["vacuum"] = time.monotonic() - vacuum_started
            moved = sum(sum(v.values()) if isinstance(v, dict) else 0
                        for v in out["archive"].values())
            out["moved"] = moved
            out["seconds"] = time.monotonic() - started
            out["step_seconds"] = step_seconds
            sizing = self._resize_slice_budget(
                step_seconds, step_rows, budget_seconds, len(steps), now)
            out["slice_sizing"] = sizing
            self._audit("storage_pass", now, detail={
                "moved": moved, "archive": out["archive"],
                "rounds": rounds,
                "seconds": out["seconds"],
                "step_seconds": step_seconds,
                "slice_sizing": sizing,
                "verify": {k: out["verify"].get(k) for k in
                           ("ok", "tables", "bad", "rotation_done")}
                if out["verify"] else None,
                "vacuum": out["vacuum"], "errors": out["errors"]})
            self.db.commit()
            out["database_bytes"] = self._database_bytes()
            out["text"] = (
                "Storage pass: %d rows moved to verified archives, "
                "%s, %d pages waiting to be returned."
                % (moved,
                   "verification slice clean"
                   if out["verify"] and out["verify"].get("ok")
                   else "verification found a problem (recorded)",
                   (out["vacuum"] or {}).get("freelist_pages", 0)))
            return out

    def _storage_status(self, now):
        """Cheap storage summary for status(). A farm too bare to
        answer (no settings store, no storage tables yet) gets an
        empty summary, never an error on a screen refresh."""
        try:
            states = self._rows("SELECT * FROM records_verify_state")
            tables = [t for t in self._tables()
                      if not t.startswith("sqlite_")]
            archived = self._one(
                "SELECT COALESCE(SUM(rows),0) s FROM "
                "records_rollup_counts")
            gz = self._one(
                "SELECT COALESCE(SUM(rows),0) s FROM "
                "records_archive_ledger")
            return {
                "pages": self._page_count(),
                "freelist_pages": self.db.execute(
                    "PRAGMA freelist_count").fetchone()[0],
                "auto_vacuum": self.db.execute(
                    "PRAGMA auto_vacuum").fetchone()[0],
                "archived_rows_counted": int(
                    (archived or {}).get("s") or 0),
                "archived_rows_ledger": int((gz or {}).get("s") or 0),
                "verify": {
                    "verified": sum(1 for s in states
                                    if s.get("last_ok") == 1),
                    "bad": [s["table_name"] for s in states
                            if s.get("last_ok") == 0],
                    "tables": len(tables),
                    "last_rotation": self.farm.get_setting(
                        "records_verify_rotation_ts", "") or None}}
        except Exception:
            return {}

    def maintenance(self, now=None):
        """The records crew's storage pass (see storage_pass).

        This used to read four settings a person had to set --
        records_retention_days, records_retention_remove,
        records_backup_keep, records_compact -- and with none of
        them set, which was every farm on record, it did nothing
        at all while the record grew. Those settings are retired:
        nothing reads them any more. The windows are the crew's
        own recorded parameters (records_params), each set from
        what the program's readers demonstrably use, and every
        pass is written to records_audit."""
        now = time.time() if now is None else now
        out = self.storage_pass(now)
        return {"ts": now, "archive": out.get("archive"),
                "pruned_backups": [], "compact": out.get("vacuum"),
                "database_bytes": self._database_bytes(),
                "storage": out,
                "text": out.get("text", "Storage pass did not run.")}

    # -- status and the daily pass --------------------------------------------
    def _db_threshold_event(self, now):
        """The measured database-size event, or None.

        Reads the live file's page count and freelist (cheap
        pragmas on the keeper's own connection). Fires when the
        reclaimable space crosses BOTH measured lines and the
        file has grown a full step past the size at which the
        last threshold pass ran -- the growth step is the
        hysteresis that keeps one crossing to one pass. The
        watermark advances only when a threshold pass actually
        runs (background_pass), so a crossing the budget put
        off fires again next pass instead of being lost."""
        try:
            def _pragma(name):
                row = next(iter(self.db.execute("PRAGMA " + name)),
                           None)
                return int(row[0]) if row is not None else 0
            page_size = _pragma("page_size")
            total = _pragma("page_count") * page_size
            free_bytes = _pragma("freelist_count") * page_size
        except Exception:
            return None
        if total <= 0 or free_bytes < DB_FREELIST_MIN_BYTES:
            return None
        if free_bytes < DB_FREELIST_MIN_FRACTION * total:
            return None
        try:
            watermark = float(self.farm.get_setting(
                "records_db_threshold_watermark", "") or 0)
        except Exception:
            watermark = 0.0
        if total < watermark + DB_GROWTH_STEP_BYTES:
            return None
        return {"total_bytes": total, "free_bytes": free_bytes,
                "free_fraction": round(free_bytes / total, 4),
                "watermark_before": watermark, "ts": now}

    def _due(self, now):
        last = self._last("run_due")
        if not last:
            return True, None, None
        done = last["detail"].get("completed", last["detail"].get("ok"))
        wait = CHECK_INTERVAL_SECONDS if done else RETRY_SECONDS
        next_due = (last["ts"] or 0) + wait
        return now >= next_due, last, next_due

    def due(self, now=None):
        now = time.time() if now is None else now
        with self.farm.lock:
            return self._due(now)[0]

    def status(self, now=None):
        """Cheap enough for a screen refresh: saved verdicts, counts
        and heartbeats. It never rescans a history or the database."""
        now = time.time() if now is None else now
        with self.farm.lock:
            checked, cleaned = self._last("check"), self._last("clean")
            is_due, last_run, next_due = self._due(now)
            lanes, counts = self._lanes(now), self._counts()
            folder = self.data_dir / "records-backups"
            backups = (sorted(folder.glob("*.db"),
                              key=lambda p: p.stat().st_mtime)
                       if folder.exists() else [])
            detail = checked["detail"] if checked else {}
            # Cheap live truth beats the cached daily check: keeper
            # coverage and dirty picks are read now, every refresh.
            picks_n = counts.get("dynamic_picks", 0)
            keepers_n = counts.get("trade_keepers", 0)
            dirty_n = len(dirty_pick_ids(self.db)) \
                if "dynamic_picks" in self._tables() else 0
            live_issues = [i for i in detail.get("issues", [])
                           if "without keeper" not in i]
            if picks_n - keepers_n > 0:
                live_issues.append("%d picks without keeper."
                                   % (picks_n - keepers_n))
            if dirty_n:
                live_issues.append("%d picks behind their keeper."
                                   % dirty_n)
            if detail.get("chain", {}).get("plain") and \
                    detail["chain"]["plain"] not in live_issues:
                live_issues.append(detail["chain"]["plain"])
        if not checked:
            text = "Records have not been checked yet."
        elif not detail.get("integrity_ok", True):
            text = ("Records were checked %s and the database was "
                    "damaged. Nothing was removed." % _stamp(checked["ts"]))
        else:
            text = "Records checked %s: %d exact %s, %d %s pointing " \
                   "at a missing record." % (
                       _stamp(checked["ts"]), detail.get("extra_rows", 0),
                       "copy" if detail.get("extra_rows") == 1 else "copies",
                       detail.get("orphan_rows", 0),
                       "row" if detail.get("orphan_rows") == 1 else "rows")
        return {"ok": bool(detail.get("ok")) if checked else None,
                "checked": bool(checked),
                "last_check": checked["ts"] if checked else None,
                "last_check_detail": detail,
                "last_clean": cleaned["ts"] if cleaned else None,
                "last_clean_detail": cleaned["detail"] if cleaned else {},
                "last_run": last_run["ts"] if last_run else None,
                "due": is_due, "next_due": next_due,
                "duplicate_rows": detail.get("extra_rows"),
                "orphan_rows": detail.get("orphan_rows"),
                "issues": live_issues, "lanes": lanes,
                "chain": detail.get("chain", {}), "dirty_picks": dirty_n,
                "gaps": [x for x in lanes if x["gap"]],
                "stale": [x for x in lanes
                          if x["stale"] and not x["missing"]],
                "counts": counts, "database_bytes": self._database_bytes(),
                "storage": self._storage_status(now),
                "backups": len(backups),
                "latest_backup": str(backups[-1]) if backups else None,
                "trade_records": {
                    "keepers": counts.get("trade_keepers", 0),
                    "entries": counts.get("trade_records", 0),
                    "indexed": counts.get("trade_record_index", 0),
                    "picks": picks_n, "dirty": dirty_n,
                    "missing": max(0, picks_n - keepers_n)},
                "ts": now, "text": text}

    def run_due(self, now=None, analyze=True, force_event=None):
        """The continuous keeper's one daily pass, when it is due
        -- or when an event forces it.

        Integrity first; a damaged database is reported and left
        exactly as it is, with a retry in an hour rather than a
        rescan every poll. A sound one is organised, exact copies
        are cleaned with a backup, and the final record is checked
        and saved. Archiving and compacting are never automatic.

        force_event (events.py): a measured threshold crossing
        -- the database-size event from _db_threshold_event --
        runs this same pass on the event, in the records pass
        that sees it, instead of the growth waiting for the
        daily boundary. The daily interval then stands as the
        backstop, measured from this run like any other.
        """
        now = time.time() if now is None else now
        started = time.monotonic()
        with self.farm.lock:
            is_due, last, next_due = self._due(now)
            if not is_due and not force_event:
                return {"ok": True, "ran": False, "due": False,
                        "last_run": last["ts"] if last else None,
                        "next_due": next_due, "ts": now,
                        "text": "Records were already checked today."}
            # The gate: on a small record the full integrity check
            # is cheap and stays. On a large one it takes minutes
            # and already times out, so the pass runs one bounded
            # verification slice and gates on the rotation's
            # standing verdicts instead (see _rotation_integrity).
            if self._page_count() <= self._param_int(
                    "full_check_max_pages"):
                integrity = self._integrity()
            else:
                self.verify_slice(now)
                integrity = self._rotation_integrity()
            if not integrity["ok"]:
                text = ("The records database is damaged. Nothing was "
                        "organised or removed.")
                # The failure is an EVENT (events.py): the alert
                # fires at this moment, in this pass. The hourly
                # retry below is only the backstop that re-runs
                # the pass if nothing sooner triggers one.
                try:
                    from . import events
                    events.emit_alert(
                        self.farm, events.RECORDS_FAILURE,
                        "The records database failed its integrity "
                        "check in the keeper's pass: %s. Nothing "
                        "was organised or removed."
                        % "; ".join(integrity["messages"][:3]),
                        "records.run_due",
                        payload={"messages":
                                 integrity["messages"][:3]},
                        now=now)
                except Exception:
                    pass
                try:
                    self._audit("run_due", now,
                                detail={"ok": False, "completed": False,
                                        "text": text,
                                        "integrity": integrity["messages"]})
                    self.db.commit()
                except sqlite3.Error:
                    self.db.rollback()
                return {"ok": False, "ran": True, "due": True, "ts": now,
                        "integrity": integrity, "removed": 0,
                        "next_due": now + RETRY_SECONDS, "text": text,
                        "seconds": time.monotonic() - started}
            organised = self.organize(now, analyze=analyze)
            cleaned = self._clean(now, True, integrity)
            checked = self._check(now, True, 50, integrity)
            ok = bool(cleaned["ok"] and checked["ok"])
            text = (cleaned["text"] + " " + checked["text"]
                    if cleaned["removed"] else checked["text"])
            self._audit("run_due", now, backup_path=cleaned["backup"],
                        detail={"ok": ok, "completed": ok,
                                "removed": cleaned["removed"],
                                "by_table": cleaned["by_table"],
                                "extra_rows": checked["extra_rows"],
                                "orphan_rows": checked["orphan_rows"],
                                "issues": checked["issues"], "text": text,
                                "trigger": ("db_threshold_event"
                                            if force_event else "due"),
                                "event_trigger": force_event})
            self.db.commit()
        return {"ok": ok, "ran": True, "due": True, "ts": now,
                "trigger": "db_threshold_event" if force_event
                           else "due",
                "organize": organised, "clean": cleaned,
                "check": checked, "removed": cleaned["removed"],
                # A broken chain stays loud and is rechecked within
                # the hour, never hidden for a day behind "ok".
                "next_due": now + (CHECK_INTERVAL_SECONDS if ok
                                   else RETRY_SECONDS),
                "seconds": time.monotonic() - started, "text": text}
