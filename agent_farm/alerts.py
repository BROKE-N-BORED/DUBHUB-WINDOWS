"""One fast, plain alert when an Ask-me-first trade needs you.

The trading lanes already make exactly one waiting ``trade_exit``
approval per trade, however many minutes that trade's plan keeps
saying exit (``TradingHive.request_exit_approval``). That waiting
approval IS the exit episode, so it is the alert's identity too:

* one alert row per approval id, enforced by the database, so the
  background watcher and the open window racing each other still
  produce one alert and at most one desktop notification;
* the episode ends when that approval stops waiting -- your
  Kill button finished the trade, or the trade finished by itself
  and its lane closed the approval. A part sale keeps the approval,
  so it keeps the same episode and never alerts twice;
* a later exit request is a new approval id, so it is a new episode
  and alerts again. Nothing has to be reset by hand.

Alerting never trades. It reads waiting approvals, writes its own
small table, puts one line in the trade's own record (the pick's
``dynamic_roles`` chain when there is a pick, and the hash-chained
trading audit either way), and tries one desktop notification.
A missing or broken notification tool is recorded and swallowed:
the urgent banner in the app does not depend on it, and a recording
poll must never fail because a desktop would not show a bubble.

The trade's own Records Keeper gets it too, once, through
``RecordsKeeper.record_alert`` (kind ``alert``, the approval id as
its identity, so the exact same alert can never land twice),
beside the ``Exit Manager`` role line the keeper's sync also
carries and the hash-chained ``exit_alert`` audit.
"""
import json
import os
import re
import shutil
import subprocess
import time

from .platform_layer import IS_WINDOWS, toast_available, windows_toast

SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_exit_alerts(
 id INTEGER PRIMARY KEY, approval_id INTEGER NOT NULL UNIQUE,
 trade TEXT, lane TEXT, pick_id INTEGER, label TEXT, reason TEXT,
 created REAL, notification TEXT DEFAULT 'pending',
 notification_detail TEXT DEFAULT '', notified_ts REAL,
 resolved_ts REAL);
CREATE INDEX IF NOT EXISTS trade_exit_alerts_trade
 ON trade_exit_alerts(trade, created);
CREATE TABLE IF NOT EXISTS trade_engine_alerts(
 id INTEGER PRIMARY KEY, kind TEXT, key TEXT, text TEXT,
 numbers TEXT, created REAL, updated REAL, resolved_ts REAL,
 UNIQUE(kind, key));
"""

TITLE = "DUBHUB needs you now"
# Tests and headless runs set this; the alert record and the in-app
# banner still happen, only the desktop bubble is skipped.
DISABLE_ENV = "AGENT_FARM_DISABLE_NOTIFICATIONS"
NOTIFY_TIMEOUT = 3          # seconds, bounded: a poll is a minute


def _clean(text, limit):
    """One bounded line of ordinary characters. Labels and reasons
    come from saved market rows, so control characters and line
    breaks never reach a notification argument."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    text = " ".join(text.split())
    return text[:limit].rstrip()


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args) or []
    except Exception:
        return []


def _table(farm, name):
    return bool(_rows(farm, "SELECT name FROM sqlite_master "
                            "WHERE type='table' AND name=?", (name,)))


def _payload(row):
    try:
        out = json.loads((row or {}).get("payload") or "{}")
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def _pick_id(farm, trade):
    """The pick behind a stable trade key, when there is one.

    ``kalshi-pick:12`` / ``coins-pick:12`` name it outright; a coin
    campaign is mirrored by the pick whose external_id it is. The
    older paper book has no pick, and none is invented."""
    m = re.fullmatch(r"[\w-]+-pick:(\d+)", str(trade or ""))
    if m:
        rows = _rows(farm, "SELECT id FROM dynamic_picks WHERE id=?",
                     (int(m.group(1)),))
        return rows[0]["id"] if rows else None
    m = re.fullmatch(r"coins-campaign:(\d+)", str(trade or ""))
    if m:
        rows = _rows(farm, "SELECT id FROM dynamic_picks "
                           "WHERE lane='coins' AND external_id=? ORDER BY id",
                     (int(m.group(1)),))
        return rows[0]["id"] if rows else None
    return None


def waiting_exit_approvals(farm):
    """Every Ask-me-first exit still waiting, oldest first.

    Read only, and it works before the alert table exists: a trade
    that needed you before this feature shipped is still urgent
    on the first screen, alert row or not."""
    out = []
    alerts = {}
    if _table(farm, "trade_exit_alerts"):
        alerts = {r["approval_id"]: r for r in _rows(
            farm, "SELECT * FROM trade_exit_alerts "
                  "WHERE resolved_ts IS NULL")}
    for row in _rows(farm, "SELECT * FROM approvals "
                           "WHERE kind='trade_exit' "
                           "AND status='waiting' ORDER BY id"):
        p = _payload(row)
        trade = str(p.get("trade") or "")
        label = _clean(p.get("label") or trade or "A fake trade", 120)
        reason = _clean(p.get("reason")
                        or "Its own plan says exit.", 300)
        alert = alerts.get(row["id"]) or {}
        details = p.get("details") or {}
        buyer, seconds = details.get("best_buyer"), \
            details.get("seconds_left")
        market = ""
        if "best_buyer" in details or seconds is not None:
            market = (" Best buyer %s%s." % (
                "none right now -- nobody is buying, so it could "
                "not be sold this check" if buyer is None
                else "%.1f cents" % (buyer * 100),
                ", %.0f seconds left" % seconds
                if seconds is not None else ""))
        out.append({
            "approval_id": row["id"], "trade": trade,
            "lane": p.get("lane"), "type": p.get("type"),
            "label": label, "reason": reason,
            "detail": row.get("detail") or "",
            "created": row.get("created"),
            "pick_id": alert.get("pick_id") or _pick_id(farm, trade),
            "alert_id": alert.get("id"),
            "notification": alert.get("notification"),
            "details": details, "best_buyer": buyer,
            "seconds_left": seconds,
            "text": ("%s needs you: %s%s Nothing was sold and adding "
                     "is paused. Only your Kill button can close "
                     "this fake trade."
                     % (label, reason if reason.endswith((".", "!"))
                        else reason + ".", market)),
        })
    return out


def urgent_exit_state(farm):
    """The urgent plain state, for the first screen and the banner.

    Read only. Empty means empty: no banner, no invented urgency."""
    waiting = waiting_exit_approvals(farm)
    if not waiting:
        return {"urgent": False, "count": 0, "waiting": [],
                "banner": "", "text": "", "approval_id": None}
    first = waiting[0]
    more = ("" if len(waiting) == 1 else
            " %d more fake trade%s need%s you too."
            % (len(waiting) - 1, "" if len(waiting) == 2 else "s",
               "s" if len(waiting) == 2 else ""))
    banner = "NEEDS YOU NOW — " + first["text"] + more
    return {"urgent": True, "count": len(waiting), "waiting": waiting,
            "banner": banner, "text": first["text"] + more,
            "approval_id": first["approval_id"],
            "trade": first["trade"], "label": first["label"]}


def desktop_notify(title, body, runner=None, which=None):
    """One desktop bubble through notify-send, where it exists.

    An argument list, never a shell, so a market name can never
    become a command. Bounded time, bounded words, and every
    failure comes back as a plain result instead of an exception.
    There is no tray icon in this app to borrow, so this plus the
    in-app banner is the whole route."""
    if os.environ.get(DISABLE_ENV) == "1":
        return {"status": "unavailable",
                "detail": "Desktop notifications are turned off here."}
    if IS_WINDOWS:
        sent, detail = windows_toast(
            _clean(title, 120) or TITLE, _clean(body, 400))
        if sent:
            return {"status": "sent",
                    "detail": "Desktop notification sent."}
        return {"status": "failed",
                "detail": "The desktop notification did not run "
                          "(%s). The alert shows in the app." % detail}
    tool = (which or shutil.which)("notify-send")
    if not tool:
        return {"status": "unavailable",
                "detail": "This computer has no notify-send, so the "
                          "alert shows in the app only."}
    cmd = [tool, "--app-name=DUBHUB", "--urgency=critical",
           "--category=agent-farm.trade-exit",
           _clean(title, 120) or TITLE, _clean(body, 400)]
    try:
        done = (runner or subprocess.run)(
            cmd, capture_output=True, text=True, errors="replace",
            timeout=NOTIFY_TIMEOUT)
    except Exception as e:
        return {"status": "failed",
                "detail": "The desktop notification did not run "
                          "(%s). The alert shows in the app."
                          % type(e).__name__}
    if getattr(done, "returncode", 1) == 0:
        return {"status": "sent", "detail": "Desktop notification sent."}
    err = _clean(getattr(done, "stderr", "") or "", 200)
    return {"status": "failed",
            "detail": "The desktop refused the notification%s. "
                      "The alert shows in the app."
                      % (": " + err if err else "")}


def _record(farm, item, note, now):
    """The alert in the trade's own record, best effort.

    The pick's role chain through the picks lane's own writer when
    it is there (so the place in the chain stays theirs to define),
    and the hash-chained audit either way. A record problem never
    loses the alert itself, which is already saved."""
    numbers = {"alert": "trade_exit",
               "approval_id": item["approval_id"],
               "trade": item["trade"], "lane": item.get("lane"),
               "notification": note["status"]}
    text = ("One alert made for you for this exit: %s %s"
            % (item["text"], note["detail"]))
    try:
        writer = getattr(getattr(getattr(farm, "trading", None),
                                 "picks", None), "_role", None)
        if item.get("pick_id") and callable(writer):
            writer(item["pick_id"], "Exit Manager", "alert", text,
                   numbers, now)
    except Exception:
        pass
    try:
        farm.trading.audit("exit_alert", text,
                           dict(numbers, pick_id=item.get("pick_id")),
                           ts=now)
    except Exception:
        pass
    if item.get("pick_id"):
        try:
            # Here, not at the top: records.py must never be able
            # to circle back into alerts. Only the one winner of
            # the unique approval id reaches _record, and the
            # keeper drops an exact copy besides, so one episode
            # is one alert entry however often the sync runs.
            from .records import RecordsKeeper
            RecordsKeeper(farm).record_alert(
                item["pick_id"], text, ts=now,
                payload=dict(numbers, id=item["approval_id"],
                             label=item["label"],
                             reason=item["reason"]))
        except Exception:
            pass


def alert_delivery_state(which=None):
    """Where an alert can really reach you, said BEFORE entry.

    No phone route or credentials exist in this app, so phone is
    never claimed. Desktop bubble only where notify-send really is;
    otherwise in-app only, in plain words on the trade's own plan."""
    if IS_WINDOWS:
        if os.environ.get(DISABLE_ENV) == "1" or not toast_available(which):
            return {"route": "in_app_only", "phone": False,
                    "desktop": False,
                    "text": "Alerts for this trade show in the app only "
                            "-- no desktop bubble here and no phone "
                            "alert is connected. If you are not looking "
                            "at the app you may not see it in time, and "
                            "Ask me first still sells nothing."}
        return {"route": "desktop_and_in_app", "phone": False,
                "desktop": True,
                "text": "Alerts for this trade show in the app and as a "
                        "desktop notification on this computer. No phone "
                        "alert is connected."}
    if os.environ.get(DISABLE_ENV) == "1" or not (which or shutil.which)(
            "notify-send"):
        return {"route": "in_app_only", "phone": False,
                "desktop": False,
                "text": "Alerts for this trade show in the app only "
                        "-- no desktop bubble here and no phone "
                        "alert is connected. If you are not looking "
                        "at the app you may not see it in time, and "
                        "Ask me first still sells nothing."}
    return {"route": "desktop_and_in_app", "phone": False,
            "desktop": True,
            "text": "Alerts for this trade show in the app and as a "
                    "desktop bubble on this computer. No phone alert "
                    "is connected."}


def _ensure_schema(farm):
    with farm.lock:
        farm.db.executescript(SCHEMA)
        cols = {r[1] for r in farm.db.execute(
            "PRAGMA table_info(trade_exit_alerts)")}
        for name, kind in (("updated_ts", "REAL"),
                           ("updates", "INTEGER DEFAULT 0"),
                           ("detail_text", "TEXT")):
            if name not in cols:
                farm.db.execute(
                    "ALTER TABLE trade_exit_alerts ADD COLUMN %s %s"
                    % (name, kind))
        farm.db.commit()


def record_engine_alert(farm, kind, key, text, numbers=None, now=None,
                        notifier=None):
    """One deduped, updating alert for a real engine event: a fill,
    the farm being full, broken records. The audit found the first
    spot fill, a broken chain and a full cap all produced zero
    alerts because the lane only watched exits. Same kind+key
    updates in place instead of piling up; never raises."""
    now = time.time() if now is None else now
    try:
        _ensure_schema(farm)
        old = _rows(farm, "SELECT * FROM trade_engine_alerts "
                          "WHERE kind=? AND key=?", (kind, str(key)))
        farm.ex(
            "INSERT INTO trade_engine_alerts(kind,key,text,numbers,"
            "created,updated,resolved_ts) VALUES(?,?,?,?,?,?,NULL) "
            "ON CONFLICT(kind,key) DO UPDATE SET text=excluded.text,"
            "numbers=excluded.numbers,updated=excluded.updated,"
            "resolved_ts=NULL",
            (kind, str(key), _clean(text, 600),
             json.dumps(numbers or {}, default=str), now, now))
        if not old or (old[0].get("text") != _clean(text, 600)):
            try:
                (notifier or desktop_notify)(TITLE, text)
            except Exception:
                pass
        return {"kind": kind, "key": str(key), "text": text,
                "new": not bool(old)}
    except Exception as e:
        return {"kind": kind, "key": str(key), "error": str(e)}


def engine_alerts(farm, now=None):
    try:
        _ensure_schema(farm)
    except Exception:
        return []
    out = _rows(farm, "SELECT * FROM trade_engine_alerts "
                      "WHERE resolved_ts IS NULL ORDER BY updated DESC")
    for r in out:
        try:
            r["numbers"] = json.loads(r.get("numbers") or "{}")
        except Exception:
            r["numbers"] = {}
    return out


def sync_record_alerts(farm, issues=None, now=None):
    """Broken records stay loud. ``issues`` is the records lane's
    own list where it has one; with none passed, the trading audit
    hash chain is recomputed here (local, no network) so a break
    can never be hidden by a later "already checked today"."""
    import hashlib
    now = time.time() if now is None else now
    found = list(issues or [])
    if issues is None and _table(farm, "trading_audit"):
        prev = ""
        for r in _rows(farm, "SELECT * FROM trading_audit ORDER BY id"):
            body = r.get("payload") or "{}"
            digest = hashlib.sha256(
                ("%s|%s|%s|%s|%s|%s" % (
                    r.get("prev_hash") or "", r.get("ts"),
                    r.get("book"), r.get("kind"), r.get("reason"),
                    body)).encode()).hexdigest()
            if digest != r.get("hash") or (r.get("prev_hash") or "") != prev:
                found.append("trading audit link %s does not match "
                             "its hash" % r.get("id"))
            prev = r.get("hash") or ""
    if found:
        return record_engine_alert(
            farm, "broken_records", "trading-records",
            "Records need you: %d broken link(s) or issue(s) -- %s. "
            "This stays visible until it is repaired; no later "
            "check hides it." % (len(found), "; ".join(found[:3])),
            {"issues": found[:50], "count": len(found)}, now)
    try:
        _ensure_schema(farm)
        farm.ex("UPDATE trade_engine_alerts SET resolved_ts=? "
                "WHERE kind='broken_records' AND resolved_ts IS NULL",
                (now,))
    except Exception:
        pass
    return {"kind": "broken_records", "count": 0}


def sync_exit_alerts(farm, now=None, notifier=None):
    """Alert once for each new waiting exit; close ended episodes.

    Safe to call after every poll, from the watcher and from the
    window at the same time: the unique approval id picks one
    winner, and only the winner notifies. Never raises -- a poll
    that just saved real prices must not die over an alert -- so a
    problem comes back in ``error`` and the waiting approvals still
    drive the urgent banner."""
    now = time.time() if now is None else now
    out = {"new": [], "waiting": [], "count": 0, "urgent": False,
           "banner": "", "error": ""}
    try:
        _ensure_schema(farm)
        # An approval that stopped waiting ended its episode,
        # however it ended. The row stays as the record.
        farm.ex("UPDATE trade_exit_alerts SET resolved_ts=? "
                "WHERE resolved_ts IS NULL AND approval_id NOT IN "
                "(SELECT id FROM approvals WHERE kind='trade_exit' "
                "AND status='waiting')", (now,))
        for item in waiting_exit_approvals(farm):
            with farm.lock:
                cur = farm.db.execute(
                    "INSERT OR IGNORE INTO trade_exit_alerts"
                    "(approval_id,trade,lane,pick_id,label,reason,"
                    "created) VALUES(?,?,?,?,?,?,?)",
                    (item["approval_id"], item["trade"],
                     item.get("lane"), item.get("pick_id"),
                     item["label"], item["reason"], now))
                farm.db.commit()
                won = cur.rowcount == 1
            if not won:
                # Same episode, newest story. A flip (loss -> planned
                # profit), a new buyer or no buyer updates the one
                # alert and notifies again; an unchanged check does
                # not spam.
                rows = _rows(farm, "SELECT * FROM trade_exit_alerts "
                                   "WHERE approval_id=?",
                             (item["approval_id"],))
                old = rows[0] if rows else {}
                if old.get("detail_text") == item["text"]:
                    continue
                farm.ex("UPDATE trade_exit_alerts SET reason=?,"
                        "label=?,updated_ts=?,updates="
                        "COALESCE(updates,0)+1,detail_text=? "
                        "WHERE approval_id=?",
                        (item["reason"], item["label"], now,
                         item["text"], item["approval_id"]))
                try:
                    note = (notifier or desktop_notify)(
                        TITLE, "Updated: " + item["text"])
                except Exception:
                    note = {"status": "failed",
                            "detail": "The alert shows in the app."}
                if not isinstance(note, dict):
                    note = {"status": "sent" if note else "unavailable",
                            "detail": "Desktop notification."}
                _record(farm, item, note, now)
                out.setdefault("updated", []).append(item)
                continue
            try:
                note = (notifier or desktop_notify)(TITLE, item["text"])
            except Exception as e:
                note = {"status": "failed",
                        "detail": "The desktop notification did not "
                                  "run (%s). The alert shows in the "
                                  "app." % type(e).__name__}
            if not isinstance(note, dict) or note.get("status") not in (
                    "sent", "unavailable", "failed"):
                note = {"status": "sent" if note else "unavailable",
                        "detail": "Desktop notification %s."
                                  % ("sent" if note else "not available")}
            farm.ex("UPDATE trade_exit_alerts SET notification=?,"
                    "notification_detail=?,notified_ts=?,"
                    "updated_ts=?,detail_text=? "
                    "WHERE approval_id=?",
                    (note["status"], _clean(note.get("detail"), 300),
                     now, now, item["text"], item["approval_id"]))
            _record(farm, item, note, now)
            out["new"].append(dict(item, notification=note["status"],
                                   notification_detail=note["detail"]))
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
    state = urgent_exit_state(farm)
    out.update(waiting=state["waiting"], count=state["count"],
               urgent=state["urgent"], banner=state["banner"])
    return out
