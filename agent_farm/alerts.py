"""Plain alerts for real engine events, and nothing else.

One deduped, updating alert per (kind, key) in
``trade_engine_alerts``: a fill, the farm being full, broken
records. Same kind+key updates in place instead of piling up, a
desktop bubble is tried once per new text where the computer has
one, and every failure comes back as a plain result instead of an
exception -- a poll that just saved real prices must never die
over an alert.

The old Ask-me-first exit-alert apparatus (one alert row per
waiting trade_exit approval) was removed in the v2.4.2 merge: the
approval apparatus it surfaced had no production caller, planned
paper sells execute on the trade's own plan, and the only manual
close is his Kill button. Broken-records alerts
(``sync_record_alerts``) are the records crew's loud failure path
and are untouched.
"""
import json
import os
import re
import shutil
import subprocess
import time

from .platform_layer import IS_WINDOWS, toast_available, windows_toast

SCHEMA = """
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
