"""The event spine: workers run on triggers, not timers.

Joshua's rule (2026-12-19): a worker should not sit on a clock
when its real trigger is a condition. When the thing a worker
was waiting for actually happens -- a pick settles, a grading
lands, a lane errors, a pause expires, the database crosses a
size line -- an ALERT fires at that moment, into the
process_events record the sweep built, and the responsible
worker is invoked on that event in the same pass that can run
it, not at the next throttle tick.

Timers do not disappear; they are demoted. Every throttle that
used to be the only way a worker ran is now a named BACKSTOP:
it catches whatever arrived without an event (a row written by
an older path, a process that died before it could emit), and
nothing else. Genuinely periodic work -- polling venues that
offer no push channel, the daily report -- stays periodic and
says so where it lives.

What an alert is here: a process_events row whose decision is
"alert" and whose payload carries {"alert": True, "kind": ...}.
The row is written at the moment the thing happens, in the
same flow that caused it, so the record can never claim an
event was handled before it existed.

HONEST BOUNDARY: these alerts are immediate INSIDE the
program -- the event is recorded and handled at the moment it
happens. Delivery OUT of the program to Joshua still rides
the external monitor's check; this module does not invent a
push channel that does not exist. What it guarantees is that
nothing inside DUBHUB waits on a timer to be acted on.

Emitting never raises: an alert that failed to write must not
take the settlement, heartbeat or grading that caused it down
with it. The backstop cadences exist for exactly that case.
"""

import time

# Event kinds. Evidence kinds are the ones that mean "new
# graded material exists; the analysts' input just changed".
SETTLEMENT = "settlement"
GRADING = "grading"
LANE_ERROR = "lane_error"
PAUSE_EXPIRED = "pause_expired"
DB_THRESHOLD = "db_threshold"
RECORDS_FAILURE = "records_failure"

EVIDENCE_KINDS = (SETTLEMENT, GRADING)
EVIDENCE_PROCESS = "evidence"

_HANDLED_KEY = "evidence_handled_ts"

_subscribers = []


def subscribe(fn):
    """Register an in-process callback fn(kind, payload).

    Called synchronously, in the emitting thread, the moment an
    alert fires -- this is how a worker in the same process (the
    watcher's records thread) wakes on the event instead of on
    its cadence. Subscribers must be cheap and must not raise;
    a raising subscriber is swallowed and never blocks the next
    one or the emitter.
    """
    if fn not in _subscribers:
        _subscribers.append(fn)


def _notify(kind, payload):
    for fn in list(_subscribers):
        try:
            fn(kind, payload)
        except Exception:
            pass


def emit_alert(farm, kind, reason, process, platform=None,
               market_key=None, payload=None, now=None):
    """Write an alert row at the moment the thing happened.

    Returns the process_events row id, or None if the write
    failed (the caller carries on regardless; the backstop
    cadences are the safety net for a lost alert). Also
    notifies in-process subscribers immediately.
    """
    now = time.time() if now is None else now
    body = dict(payload or {})
    body["alert"] = True
    body["kind"] = kind
    row_id = None
    try:
        from .architecture import record_process_event
        row_id = record_process_event(
            farm, process, "alert", reason, platform=platform,
            market_key=market_key, payload=body, now=now)
    except Exception:
        row_id = None
    _notify(kind, body)
    return row_id


def emit_evidence(farm, kind, reason, platform=None,
                  market_key=None, payload=None, now=None):
    """An evidence event: new graded material just landed.

    Written under process='evidence' so the history crew can
    ask one cheap question -- "is there evidence newer than
    the last event-driven pass?" -- and run on the answer.
    """
    return emit_alert(farm, kind, reason, EVIDENCE_PROCESS,
                      platform=platform, market_key=market_key,
                      payload=payload, now=now)


def pending_evidence_ts(farm):
    """The newest unconsumed evidence event's ts, or None.

    An event is consumed when an event-driven history pass has
    run at or after it (see mark_evidence_handled). Evidence
    that arrived any other way -- a row settled by a path that
    predates events -- has no row here and is exactly what the
    backstop history cadence exists to catch.
    """
    try:
        handled = float(farm.get_setting(_HANDLED_KEY, "") or 0)
    except Exception:
        handled = 0.0
    try:
        row = farm.one(
            "SELECT MAX(ts) AS ts FROM process_events "
            "WHERE process=? AND decision='alert'",
            (EVIDENCE_PROCESS,))
    except Exception:
        return None
    if not row or row.get("ts") is None:
        return None
    newest = float(row["ts"])
    return newest if newest > handled else None


def mark_evidence_handled(farm, ts):
    """Record that an event-driven pass has covered evidence
    up to ts. Events landing after ts stay pending and will
    trigger the next pass on their own."""
    try:
        farm.set_setting(_HANDLED_KEY, repr(float(ts)))
    except Exception:
        pass
