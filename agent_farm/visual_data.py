"""The saved facts behind the living screens. Paper only.

One bounded read for everything the animated dashboard draws: the
live Bitcoin window, the real saved price line, settled windows for
the tape / tiles / torus, what each lead is doing and when it last
really checked, refusal reasons grouped (never a long list), and
the best real price gap against its fees. Direct SQL, no network,
no invented price or activity: a pulse on screen only ever comes
from a timestamp saved in here.
"""
import re
import time

from .plain import plain_reason, plain_symbol

# Real cadences from the lanes themselves: the minute cycle
# (trading/watcher POLL_SECONDS), coin scans every five minutes
# (spot CONTINUOUS_SCAN_SECONDS), Polymarket every five
# (polymarket POLL_SECONDS), records every three
# (watcher RECORDS_SECONDS). "Next check" is last saved check +
# that cadence, labelled about, never a promise.
LEADS = (
    ("kalshi", "Kalshi", ("kalshi-15m", "kalshi-5m",
                          "kalshi-longer"), 60,
     "Bitcoin 15-minute and longer markets"),
    ("coins", "Coins", ("coins",), 300, "Coin prices and campaigns"),
    ("polymarket", "Polymarket", ("polymarket",), 300,
     "Polymarket markets"),
    ("gaps", "Price gaps", ("gaps",), 60,
     "Same coin, two prices, after both fees"),
    ("records", "Records", (), 180,
     "Writing down checks and trades"),
    ("work", "Work", ("watcher",), 60,
     "Keeping checks running and doing file jobs"),
)

_TICKER = re.compile(r"\bKX[A-Z0-9]{2,}(?:-[A-Z0-9.]+)*\b")

_REASON_GROUPS = (
    ("Already in that market",
     ("already has a", "same or opposite side", "already open")),
    ("Resting after losses",
     ("consecutive-loss", "rests about", "lost in a row", "brake")),
    ("Timing said no",
     ("too late", "seconds left", "entry window", "outside the",
      "final 24 hours", "already traded and exited", "window is closed",
      "ends in")),
    ("Price not good enough after fees",
     ("edge after fees", "clearance", "below its", "does not clear",
      "not good enough", "too small", "edge dies", "no edge")),
    ("Cash or a cap said no",
     ("cap", "cash", "cannot fund", "allowance", "room", "$0:")),
    ("Market or data not right",
     ("unclear", "downtrend", "pullback", "regime", "trend", "range",
      "dip grid", "do not agree", "moved from", "recheck", "stale",
      "quote says", "missing", "snapshots yet", "paused",
      "interrupted", "never finished", "429", "budget", "not evidence",
      "no saved", "no best bid", "daily bars")),
)


def _clean(text, limit=170):
    out = _TICKER.sub("a Bitcoin market", str(text or ""))
    out = re.sub(r"(?i)\bshadow[- ]?(kalshi|coins|only|tests?|picks?)?\b",
                 "test", out)
    out = re.sub(r"(?i)\bdynamic swarm:\s*", "", out)
    out = re.sub(r"\s+", " ", out).strip(" ·,;")
    if limit and len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(" ·,;") + "…"
    return out


def _rows(farm, sql, args=()):
    try:
        return farm.q(sql, args)
    except Exception:
        return []


def _one(farm, sql, args=()):
    rows = _rows(farm, sql, args)
    return rows[0] if rows else {}


def _live(farm, now):
    snap = _one(farm, "SELECT * FROM kalshi_snapshots "
                      "WHERE source='live' ORDER BY ts DESC LIMIT 1") \
        or _one(farm, "SELECT * FROM kalshi_snapshots "
                      "ORDER BY ts DESC LIMIT 1")
    if not snap:
        return {"have": False}
    w = _one(farm, "SELECT * FROM kalshi_windows WHERE ticker=?",
             (snap.get("ticker"),))
    feeds = [(name.title(), snap.get(name))
             for name in ("coinbase", "kraken", "bitstamp")]
    # The chart: this window's own saved prices when there are
    # enough, else the newest saved prices, said plainly either way.
    rows = _rows(farm, "SELECT ts, standin FROM kalshi_snapshots "
                       "WHERE ticker=? AND standin IS NOT NULL "
                       "ORDER BY ts", (snap.get("ticker"),))
    # This market's own prices only.  Older markets are never
    # stitched under this target to make the line look fuller.
    scope = "this window only"
    if len(rows) > 420:                      # even downsample
        step = len(rows) / 420.0
        rows = [rows[int(i * step)] for i in range(420)] + [rows[-1]]
    return {
        "have": True, "price": snap.get("standin"),
        "target": w.get("target"), "close_ts": w.get("close_ts"),
        "open_ts": w.get("open_ts"), "snap_ts": snap.get("ts"),
        "yes_ask": snap.get("yes_ask"), "no_ask": snap.get("no_ask"),
        "yes_bid": snap.get("yes_bid"), "no_bid": snap.get("no_bid"),
        "feeds": feeds,
        # A saved value is not a live source.  Sources only count
        # as live while the snapshot itself is fresh; the screen
        # says "saved, old" for the rest.
        "feeds_saved": sum(1 for _n, v in feeds if v),
        "feeds_live": (sum(1 for _n, v in feeds if v)
                       if snap.get("ts") and now - snap["ts"] <= 180
                       else 0),
        "chart": [(r["ts"], r["standin"]) for r in rows],
        "chart_scope": scope,
        "fresh": bool(snap.get("ts") and now - snap["ts"] <= 180)}


def _windows(farm):
    """One length only: past 15-minute Bitcoin markets."""
    where = ("result IN ('yes','no') AND close_ts IS NOT NULL AND "
             "((open_ts IS NOT NULL AND close_ts-open_ts BETWEEN "
             "840 AND 960) OR (open_ts IS NULL AND "
             "upper(ticker) LIKE '%15M%'))")
    settled = _rows(
        farm, "SELECT ticker, open_ts, close_ts, target, result, "
              "expiration_value FROM kalshi_windows WHERE " + where
              + " ORDER BY close_ts DESC LIMIT 900")
    total = _one(farm, "SELECT COUNT(*) c, "
                       "SUM(result='yes') up, SUM(result='no') dn, "
                       "MIN(close_ts) a, MAX(close_ts) b "
                       "FROM kalshi_windows WHERE " + where)
    latest = settled[:35]
    for w in latest:
        first = _one(farm, "SELECT yes_ask FROM kalshi_snapshots "
                           "WHERE ticker=? AND yes_ask IS NOT NULL "
                           "ORDER BY ts LIMIT 1", (w["ticker"],))
        w["yes_open"] = first.get("yes_ask")
    n = int(total.get("c") or 0)
    shown = settled[:620]
    return {"settled": settled, "latest": latest,
            "count": n, "shown": len(shown),
            "up": sum(r.get("result") == "yes" for r in shown),
            "down": sum(r.get("result") == "no" for r in shown),
            "up_pct": round(100.0 * (total.get("up") or 0) / n, 1)
            if n else None,
            "from_ts": min((r["close_ts"] for r in shown), default=None),
            "to_ts": max((r["close_ts"] for r in shown), default=None),
            "length": "15-minute",
            "days": round(((total.get("b") or 0)
                           - (total.get("a") or 0)) / 86400.0, 1)
            if n else 0.0}

def _leads(farm, now, stopped):
    beats = {r["lane"]: r for r in
             _rows(farm, "SELECT * FROM lane_heartbeat")}
    picks = {}
    for r in _rows(farm, "SELECT lane, state, COUNT(*) c, "
                         "MAX(created) last FROM dynamic_picks "
                         "GROUP BY lane, state"):
        key = {"kalshi": "kalshi", "shadow-kalshi": "kalshi",
               "coins": "coins", "shadow-coins": "coins",
               "polymarket": "polymarket"}.get(r["lane"], r["lane"])
        d = picks.setdefault(key, {"judged": 0, "refused": 0,
                                   "no_fill": 0, "finished": 0,
                                   "last_event": 0})
        d["judged"] += r["c"]
        if r["state"] == "refused":
            d["refused"] += r["c"]
        if r["state"] == "no_fill":
            d["no_fill"] += r["c"]
        if r["state"] == "settled":
            d["finished"] += r["c"]
        d["last_event"] = max(d["last_event"], r["last"] or 0)
    gaps_live = _one(farm, "SELECT COUNT(*) c, MAX(ts) last "
                           "FROM arb_scans")
    gaps_arch_max = _archived_param(farm, "archived_max_ts:arb_scans")
    gaps_last = gaps_live.get("last")
    if gaps_arch_max is not None:
        gaps_last = float(gaps_arch_max) if gaps_last is None else \
            max(gaps_last, float(gaps_arch_max))
    gaps = {"c": int(gaps_live.get("c") or 0)
                 + _archived_total(farm, "arb_scans"),
            "last": gaps_last}
    jobs_live = _one(farm, "SELECT COUNT(*) c, MAX(finished) last "
                           "FROM hive_jobs")
    # The newest finished hive jobs always stay live (the crew
    # keeps the newest per lead), so MAX(finished) is live truth;
    # the count adds back what the crew archived.
    jobs = {"c": int(jobs_live.get("c") or 0)
                 + _swarm_archived_total(farm, "hive_jobs"),
            "last": jobs_live.get("last")}
    tasks = _one(farm, "SELECT COUNT(*) c FROM tasks "
                       "WHERE status='done'")
    out = []
    for key, name, beat_keys, cadence, what in LEADS:
        rows = [beats[k] for k in beat_keys if k in beats]
        # Kalshi is judged by its 15-minute check, not by whichever
        # slower scout happened to run last: one fresh scout must
        # not dress a stale main market up as working.
        newest = (beats["kalshi-15m"] if key == "kalshi"
                  and "kalshi-15m" in beats else
                  max(rows, key=lambda r: r.get("last_check") or 0)
                  if rows else {})
        ts = newest.get("last_check")
        status = str(newest.get("status") or "")
        if key == "records":
            # Records is the trade record itself.  Kalshi history
            # has its own heartbeat and can be behind while records
            # are current, or the other way round.
            ts = _one(farm, "SELECT MAX(recorded_ts) ts FROM "
                            "trade_records").get("ts")
            status = "ok" if ts else ""
            newest = {}
        age = now - ts if ts else None
        detail_low = str(newest.get("detail") or "").lower()
        if stopped:
            state = "stopped"
        elif not ts:
            state = "waiting"
        elif status != "ok" and ("slow down" in detail_low
                                 or "request budget" in detail_low):
            state = "paused"
        elif status == "error" and age is not None and age <= cadence * 4:
            state = "problem"
        elif "paus" in status or status == "budget":
            state = "paused"
        elif status == "gap":
            state = "stale"   # a fresh gap word is not working
        elif age is not None and age <= max(cadence * 3, 240):
            state = "alive"
        else:
            state = "stale"
        d = picks.get(key, {})
        counts = {"judged": d.get("judged", 0),
                  "refused": d.get("refused", 0),
                  "no_fill": d.get("no_fill", 0),
                  "finished": d.get("finished", 0)}
        last_event = max(ts or 0, d.get("last_event") or 0)
        if key == "gaps":
            gap_trades = int(_one(
                farm, "SELECT COUNT(*) c FROM arb_trades").get("c") or 0)
            gap_open = int(_one(
                farm, "SELECT COUNT(*) c FROM arb_trades "
                      "WHERE state='OPEN'").get("c") or 0)
            counts = {"judged": int(gaps.get("c") or 0),
                      "refused": max(0, int(gaps.get("c") or 0)
                                     - gap_trades),
                      "open": gap_open,
                      "finished": max(0, gap_trades - gap_open)}
            last_event = max(last_event, gaps.get("last") or 0)
        if key == "records":
            counts = {"judged": int(jobs.get("c") or 0), "refused": 0,
                      "finished": int(jobs.get("c") or 0)}
            last_event = max(last_event, jobs.get("last") or 0)
            if not ts and jobs.get("last"):
                ts, age = jobs["last"], now - jobs["last"]
                state = "alive" if age <= 900 and not stopped else state
        if key == "work":
            counts = {"judged": int(tasks.get("c") or 0), "refused": 0,
                      "finished": int(tasks.get("c") or 0)}
        detail = _clean(re.split(r"(?<=[.;]) ",
                                 str(newest.get("detail") or ""))[0], 150)
        doing = {"kalshi": "Watching Bitcoin",
                 "coins": "Watching coins",
                 "polymarket": "Watching Polymarket",
                 "gaps": "Hunting price gaps",
                 "records": "Saving and checking history",
                 "work": "Keeping the checks running"}.get(key, what)
        paused_until = None
        setting = {"kalshi": "trading_kalshi_paused_until",
                   "coins": "spot_paused_until",
                   "gaps": "spot_paused_until"}.get(key)
        if setting:
            row = _one(farm, "SELECT value FROM settings WHERE key=?",
                       (setting,))
            try:
                paused_until = float(row.get("value") or 0) or None
            except (TypeError, ValueError):
                paused_until = None
        if key == "polymarket":
            row = _one(farm, "SELECT paused_until FROM polymarket_state "
                             "WHERE id=1")
            paused_until = float(row.get("paused_until") or 0) or None
        if paused_until and paused_until > now and not stopped:
            state = "paused"
        elif paused_until and paused_until <= now:
            paused_until = None
        if state == "paused" and not paused_until and age is not None \
                and age > max(cadence * 3, 240):
            # An old "paused/budget" word with no future resume time
            # is behind, not a live pause that will resume itself.
            state = "stale"
        if state == "problem":
            doing = "Broken: " + (detail or "the last check failed")
        elif state == "paused":
            doing = "Paused — resumes itself"
        elif state == "stale":
            doing = "Behind — last check is old"
        elif state == "stopped":
            doing = "Stopped by Emergency Stop"
        elif state == "waiting":
            doing = "Waiting for its first check"
        if key == "records":
            hist_ts = (beats.get("kalshi-history") or {}).get("last_check")
            detail = ("Records and Kalshi history are separate. "
                      "Kalshi history %s."
                      % ("is behind" if hist_ts and now - hist_ts > 3600
                         else "checked recently" if hist_ts
                         else "has not checked yet"))
        out.append({
            "key": key, "name": name, "what": what, "state": state,
            "last_check": ts, "age": age, "cadence": cadence,
            "next_due": (ts + cadence) if ts else None,
            "detail": detail, "doing": doing,
            "paused_until": paused_until, "counts": counts,
            "last_event": last_event or None})
    return out


def _archived_total(farm, table):
    """Rows of one table the records crew has archived, from its
    rollup counts; zero on a farm the crew has not tended yet."""
    try:
        from .records import archived_rows_total
        return archived_rows_total(farm, table)
    except Exception:
        return 0


def _swarm_archived_total(farm, table):
    """Finished swarm/hive rows the records crew archived, from
    swarm_rollup; zero on a farm the crew has not tended yet."""
    try:
        row = _one(farm, "SELECT COALESCE(SUM(n),0) s FROM "
                         "swarm_rollup WHERE table_name=?",
                   (table,)) or {}
        return int(row.get("s") or 0)
    except Exception:
        return 0


def _archived_param(farm, key):
    try:
        row = _one(farm, "SELECT value FROM records_params WHERE "
                         "param=?", (key,)) or {}
        return row.get("value")
    except Exception:
        return None


def _arb_archived(farm):
    """What the records crew's arb_scans rollup carries: rows by
    class (coin = product ending -USD, the readers' own split),
    the best net ever archived, and the newest archived scan."""
    out = {"rows": 0, "coin": 0, "kalshi": 0, "max_net": None,
           "max_ts": None, "latest_ts": None, "latest_reason": None}
    try:
        for r in _rows(farm, "SELECT class, rows, max_net, max_ts "
                             "FROM arb_rollup"):
            out["rows"] += int(r.get("rows") or 0)
            if r.get("class") in ("coin", "kalshi"):
                out[r["class"]] = int(r.get("rows") or 0)
            if r.get("max_net") is not None:
                out["max_net"] = r["max_net"] if out["max_net"] is None \
                    else max(out["max_net"], r["max_net"])
            if r.get("max_ts") is not None:
                out["max_ts"] = r["max_ts"] if out["max_ts"] is None \
                    else max(out["max_ts"], r["max_ts"])
        raw = _archived_param(farm, "archived_latest:arb_scans")
        if raw:
            import json as _json
            latest = _json.loads(raw)
            out["latest_ts"] = latest.get("ts")
            out["latest_reason"] = latest.get("reason")
    except Exception:
        pass
    return out


def _candidate_archive_totals(farm):
    """What the records crew's candidate reduction has archived:
    rows, refused rows, markets and check times that left the live
    table, so the totals below read the same before and after.
    All zeros on a farm the crew has not tended yet."""
    try:
        sums = _one(farm, "SELECT COALESCE(SUM(rows_archived),0) rows_a, "
                          "COALESCE(SUM(refused_archived),0) refused_a "
                          "FROM candidate_rollup") or {}
        markets = _one(farm, "SELECT COUNT(*) c FROM candidate_rollup "
                             "WHERE market_id NOT IN (SELECT DISTINCT "
                             "market_id FROM "
                             "polymarket_candidate_history)") or {}
        checks = _one(farm, "SELECT COUNT(*) c FROM candidate_archive_ts "
                            "WHERE ts NOT IN (SELECT DISTINCT ts FROM "
                            "polymarket_candidate_history)") or {}
        return {"rows": int(sums.get("rows_a") or 0),
                "refused": int(sums.get("refused_a") or 0),
                "markets": int(markets.get("c") or 0),
                "checks": int(checks.get("c") or 0)}
    except Exception:
        return {"rows": 0, "refused": 0, "markets": 0, "checks": 0}


def _snapshot_archive_totals(farm):
    """Snapshot check times the records crew has archived out of
    polymarket_snapshots: how many distinct times left the live
    table, and the newest archived time, so the check count and
    last-check time below read the same before and after."""
    try:
        gone = _one(farm, "SELECT COUNT(*) c FROM records_archive_ts "
                          "WHERE table_name='polymarket_snapshots' "
                          "AND ts NOT IN (SELECT DISTINCT ts FROM "
                          "polymarket_snapshots)") or {}
        row = _one(farm, "SELECT value FROM records_params WHERE "
                         "param='archived_max_ts:polymarket_snapshots'") \
            or {}
        newest = row.get("value")
        return {"checks": int(gone.get("c") or 0),
                "last": float(newest) if newest is not None else None}
    except Exception:
        return {"checks": 0, "last": None}


def polymarket_counts(farm):
    markets = _one(farm, "SELECT COUNT(*) c FROM polymarket_markets")
    checks = _one(farm, "SELECT COUNT(DISTINCT ts) c, MAX(ts) ts "
                        "FROM polymarket_snapshots")
    snap_arch = _snapshot_archive_totals(farm)
    last = checks.get("ts")
    if snap_arch["last"] is not None:
        last = snap_arch["last"] if last is None else max(
            last, snap_arch["last"])
    hist = _one(farm, "SELECT COUNT(*) c, COUNT(DISTINCT market_id) m, "
                      "COUNT(DISTINCT ts) checks, MAX(ts) ts, "
                      "SUM(verdict='refused') refused "
                      "FROM polymarket_candidate_history")
    arch = _candidate_archive_totals(farm)
    latest = _one(farm, "SELECT COUNT(*) c, SUM(clean) clean, "
                        "SUM(clean=0) skipped FROM polymarket_snapshots "
                        "WHERE ts=(SELECT MAX(ts) FROM polymarket_snapshots)")
    return {"markets": int(markets.get("c") or 0),
            "checks": int(checks.get("c") or 0) + snap_arch["checks"],
            "last": last,
            "candidates": int(hist.get("c") or 0) + arch["rows"],
            "candidate_markets": int(hist.get("m") or 0)
                                 + arch["markets"],
            "candidate_checks": int(hist.get("checks") or 0)
                                + arch["checks"],
            "candidate_refused": int(hist.get("refused") or 0)
                                 + arch["refused"],
            "latest_markets": int(latest.get("c") or 0),
            "latest_clean": int(latest.get("clean") or 0),
            "latest_skipped": int(latest.get("skipped") or 0),
            "books": int(_one(farm, "SELECT COUNT(*) c FROM "
                              "polymarket_orderbooks").get("c") or 0)}


def _refused(farm):
    rows = _rows(farm, "SELECT lane, state, reason, "
                       "MAX(created) created, COUNT(*) c "
                       "FROM dynamic_picks WHERE state IN "
                       "('refused','no_fill') "
                       "GROUP BY lane,state,reason "
                       "ORDER BY created DESC")
    for r in _rows(farm, "SELECT reason, MAX(ts) created, COUNT(*) c "
                         "FROM polymarket_candidate_history "
                         "WHERE verdict='refused' GROUP BY reason"):
        rows.append({"lane": "polymarket", "state": "refused",
                     "reason": r.get("reason"), "created": r.get("created"),
                     "c": r.get("c")})
    # Refusals the records crew archived with the superseded
    # candidate judgements ride in candidate_rollup_reason, so a
    # reason's count and latest time read the same after archiving.
    try:
        for r in _rows(farm, "SELECT reason, n, max_ts FROM "
                             "candidate_rollup_reason"):
            hit = next((x for x in rows
                        if x.get("lane") == "polymarket"
                        and x.get("reason") == r.get("reason")), None)
            if hit:
                hit["c"] = int(hit.get("c") or 0) + int(r.get("n") or 0)
                hit["created"] = max(hit.get("created") or 0,
                                     r.get("max_ts") or 0)
            else:
                rows.append({"lane": "polymarket", "state": "refused",
                             "reason": r.get("reason"),
                             "created": r.get("max_ts"),
                             "c": int(r.get("n") or 0)})
    except Exception:
        pass
    rows.sort(key=lambda r: -(r.get("created") or 0))
    groups = {}
    by_lane = {}
    for r in rows:
        by_lane.setdefault(
            {"kalshi": "kalshi", "shadow-kalshi": "kalshi",
             "coins": "coins", "shadow-coins": "coins",
             "polymarket": "polymarket"}.get(r["lane"], "kalshi"),
            []).append(r)
    for r in rows:
        if r["state"] == "no_fill":
            name = "Approved, but could not buy"
        else:
            low = str(r.get("reason") or "").lower()
            name = next((g for g, words in _REASON_GROUPS
                         if any(w in low for w in words)),
                        "Other real reasons")
        d = groups.setdefault(name, {"name": name, "count": 0,
                                     "latest": None, "example": ""})
        d["count"] += int(r.get("c") or 1)
        if d["latest"] is None:          # rows are newest first
            d["latest"] = r.get("created")
            d["example"] = _clean(plain_reason(r.get("reason"),
                                               r["state"]), 190)
    lanes = {}
    for lane, lane_rows in by_lane.items():
        sub = {}
        for r in lane_rows:
            if r["state"] == "no_fill":
                name = "Approved, but could not buy"
            else:
                low = str(r.get("reason") or "").lower()
                name = next((g for g, words in _REASON_GROUPS
                             if any(w in low for w in words)),
                            "Other real reasons")
            d = sub.setdefault(name, {"name": name, "count": 0,
                                      "latest": None, "example": ""})
            d["count"] += int(r.get("c") or 1)
            if d["latest"] is None:
                d["latest"] = r.get("created")
                d["example"] = _clean(plain_reason(r.get("reason"),
                                                   r["state"]), 190)
        lanes[lane] = {"total": sum(int(r.get("c") or 1) for r in lane_rows),
                       "passed": sum(int(r.get("c") or 1) for r in lane_rows
                                     if r["state"] == "refused"),
                       "could_not_buy": sum(int(r.get("c") or 1)
                                            for r in lane_rows
                                            if r["state"] == "no_fill"),
                       "groups": sorted(sub.values(),
                                        key=lambda d: -d["count"])}
    scans=_one(farm,"SELECT COUNT(*) c FROM arb_scans")
    arb=_one(farm,"SELECT COUNT(*) c FROM arb_trades")
    latest=_one(farm,"SELECT reason,ts FROM arb_scans ORDER BY id DESC LIMIT 1")
    arch=_arb_archived(farm)
    if arch["latest_ts"] is not None and (latest.get("ts") is None
            or arch["latest_ts"] >= (latest.get("ts") or 0)):
        latest={"reason": arch["latest_reason"], "ts": arch["latest_ts"]}
    gap_passed=max(0,int(scans.get("c") or 0)+arch["rows"]
                   -int(arb.get("c") or 0))
    lanes["gaps"]={"total":gap_passed,"passed":gap_passed,"could_not_buy":0,"groups":[{"name":"Gap did not clear both fees","count":gap_passed,"latest":latest.get("ts"),"example":_clean(latest.get("reason"),190)}] if gap_passed else []}
    return {"total": sum(int(r.get("c") or 1) for r in rows),
            "passed": sum(int(r.get("c") or 1) for r in rows
                          if r["state"] == "refused"),
            "could_not_buy": sum(int(r.get("c") or 1) for r in rows
                                 if r["state"] == "no_fill"),
            "groups": sorted(groups.values(),
                             key=lambda d: -d["count"]),
            "by_lane": lanes, "polymarket": polymarket_counts(farm)}


def _gaps(farm):
    """Coin arbitrage and Kalshi Yes+No, never mixed.

    A one-pair Kalshi scan losing a fraction of a cent is not the
    "best" version of a roughly $400 coin scan.  Each kind shows
    its own latest saved batch, venues, size and exact net after
    both fees (before the named price-move and safety allowances).
    """
    agg = _one(farm, "SELECT COUNT(*) c, MAX(net) best, MAX(ts) last "
                     "FROM arb_scans")
    arch = _arb_archived(farm)
    agg_best = agg.get("best")
    if arch["max_net"] is not None:
        agg_best = arch["max_net"] if agg_best is None else max(
            agg_best, arch["max_net"])
    agg_last = agg.get("last")
    if arch["max_ts"] is not None:
        agg_last = arch["max_ts"] if agg_last is None else max(
            agg_last, arch["max_ts"])
    trades = _one(farm, "SELECT COUNT(*) c FROM arb_trades")

    def batch(where):
        ts = _one(farm, "SELECT MAX(ts) ts FROM arb_scans WHERE "
                        + where).get("ts")
        if not ts:
            return None
        rows = _rows(farm, "SELECT * FROM arb_scans WHERE " + where
                           + " AND ts=? ORDER BY id", (ts,))
        return ts, rows

    coin = batch("product LIKE '%-USD'")
    kalshi = batch("product NOT LIKE '%-USD'")
    out = {"scans": int(agg.get("c") or 0) + arch["rows"],
           "best": agg_best,
           "best_recent": None, "last": agg_last,
           "trades": int(trades.get("c") or 0),
           "coin_scans": int(_one(
               farm, "SELECT COUNT(*) c FROM arb_scans WHERE "
                     "product LIKE '%-USD'").get("c") or 0)
               + arch["coin"],
           "kalshi_scans": int(_one(
               farm, "SELECT COUNT(*) c FROM arb_scans WHERE "
                     "product NOT LIKE '%-USD'").get("c") or 0)
               + arch["kalshi"],
           "coin": None, "kalshi": None}
    if coin:
        ts, rows = coin
        def pct(r):
            base = float(r.get("quantity") or 0) * float(r.get("buy_vwap") or 0)
            return float(r.get("net") or 0) / base if base else -9
        best = max(rows, key=pct)
        amounts = re.findall(r"\$([\d.]+) (?:slippage|safety)",
                             str(best.get("reason") or ""))
        out["coin"] = {
            "ts": ts, "checked": [plain_symbol(r.get("product"))
                                  for r in rows],
            "product": plain_symbol(best.get("product")),
            "direction": _clean(best.get("direction"), 80),
            "net": float(best.get("net") or 0),
            "net_pct": round(100 * pct(best), 3),
            "coin_value": round(float(best.get("quantity") or 0)
                                * float(best.get("buy_vwap") or 0), 2),
            "quantity": best.get("quantity"),
            "buy_price": best.get("buy_vwap"),
            "sell_price": best.get("sell_vwap"),
            "executable": bool(best.get("executable")),
            "allowances": [float(x) for x in amounts[:2]],
            "reason": _clean(best.get("reason"), 180)}
    if kalshi:
        ts, rows = kalshi
        best = max(rows, key=lambda r: float(r.get("net") or 0)
                   / max(float(r.get("quantity") or 1), 1e-9))
        out["kalshi"] = {
            "ts": ts, "checked": len(rows),
            "net": float(best.get("net") or 0),
            "quantity": float(best.get("quantity") or 1),
            "net_per_pair": float(best.get("net") or 0)
            / max(float(best.get("quantity") or 1), 1e-9),
            "executable": bool(best.get("executable")),
            "reason": _clean(best.get("reason"), 180)}
    return out


LANE_OF = {"kalshi": "kalshi", "shadow-kalshi": "kalshi",
           "coins": "coins", "shadow-coins": "coins",
           "polymarket": "polymarket"}


def lane_counts(farm):
    """One source of truth for every count on every screen.

    Judged is every pick row, and it adds up out loud:
    refused + never filled + open + waiting + finished + other.
    Price gaps count their own scans and trades.
    """
    keys = ("all", "kalshi", "coins", "polymarket", "gaps")
    out = {k: {"judged": 0, "refused": 0, "no_fill": 0, "open": 0,
               "pending": 0, "finished": 0, "other": 0,
               "finished_result": 0.0} for k in keys}
    for r in _rows(farm, "SELECT lane, state, COUNT(*) c, "
                         "COALESCE(SUM(pnl),0) pnl FROM dynamic_picks "
                         "GROUP BY lane, state"):
        lane = LANE_OF.get(r["lane"], "kalshi")
        field = {"refused": "refused", "no_fill": "no_fill",
                 "open": "open", "pending": "pending",
                 "settled": "finished"}.get(r["state"], "other")
        for k in ("all", lane):
            out[k]["judged"] += r["c"]
            out[k][field] += r["c"]
            if field == "finished":
                out[k]["finished_result"] += float(r["pnl"] or 0)
    for r in _rows(farm, "SELECT c.* FROM spot_campaigns c WHERE NOT EXISTS "
                         "(SELECT 1 FROM dynamic_picks p WHERE p.lane='coins' "
                         "AND p.external_id=c.id)"):
        field="finished" if str(r.get("state") or "").upper()=="CLOSED" else "open"
        for k in ("all","coins"):
            out[k]["judged"]+=1; out[k][field]+=1
            if field=="finished": out[k]["finished_result"]+=float(r.get("cash") or 0)+float(r.get("vault") or 0)-float(r.get("start_money") or 0)
    poly = polymarket_counts(farm)
    for k in ("all", "polymarket"):
        out[k]["judged"] += poly["candidate_refused"]
        out[k]["refused"] += poly["candidate_refused"]
    out["polymarket"].update(poly)
    scans = _one(farm, "SELECT COUNT(*) c FROM arb_scans")
    arb = _rows(farm, "SELECT state, COUNT(*) c, "
                      "COALESCE(SUM(net),0) net FROM arb_trades "
                      "GROUP BY state")
    g = out["gaps"]
    g["judged"] = int(scans.get("c") or 0) \
        + _archived_total(farm, "arb_scans")
    for r in arb:
        if r["state"] == "OPEN":
            g["open"] += r["c"]
        else:
            g["finished"] += r["c"]
            g["finished_result"] += float(r["net"] or 0)
    g["refused"] = max(0, g["judged"] - g["open"] - g["finished"])
    for k in keys:
        out[k]["finished_result"] = round(out[k]["finished_result"], 4)
    return out


def _json_dict(value):
    import json as _json
    try:
        out = _json.loads(value or "{}")
    except Exception:
        return {}
    return out if isinstance(out, dict) else {}


def _market_kind(row, lane):
    symbol = str(row.get("symbol") or "")
    if lane == "kalshi":
        return symbol.split("-")[0] or "Kalshi"
    if lane == "coins":
        return symbol.split("-")[0] or "coin"
    return lane


def _time_bucket(seconds):
    if seconds is None:
        return None
    seconds = float(seconds)
    if seconds <= 180:
        return "under 3 minutes left"
    if seconds <= 600:
        return "3–10 minutes left"
    if seconds <= 3600:
        return "10–60 minutes left"
    return "over an hour left"


def trade_facts(farm, trade_id):
    """The saved row and a genuinely similar finished record.

    Similarity is one finished trade per market, same market kind
    and side, the same 10-cent entry band for yes/no trades, a hive
    estimate within 10 points when both were saved, and the same
    time-left band when that was saved.  Nothing is blended.
    """
    row = _one(farm, "SELECT * FROM dynamic_picks WHERE id=?",
               (trade_id,))
    if not row:
        return {}
    plan = _json_dict(row.get("plan"))
    numbers = _json_dict(row.get("numbers"))
    lane = LANE_OF.get(row.get("lane"), "kalshi")
    entry = row.get("avg_price") or row.get("price")
    estimate = row.get("calibrated_prob")
    if estimate is None:
        estimate = row.get("model_prob")
    seconds = numbers.get("seconds_left")
    if seconds is None:
        seconds = numbers.get("timing_seconds_left")
    bucket = _time_bucket(seconds)
    kind = _market_kind(row, lane)
    bits = ["same market kind and side", "one trade per market"]
    if entry is not None and 0 < float(entry) <= 1:
        bits.append("same 10¢ entry band")
    if estimate is not None:
        bits.append("hive estimate within 10 points")
    if bucket:
        bits.append(bucket)
    hist = {"n": 0, "wins": 0, "losses": 0, "pnl": 0.0,
            "similarity": ", ".join(bits)}
    lanes = [k for k, v in LANE_OF.items() if v == lane]
    marks = ",".join("?" * len(lanes))
    candidates = _rows(
        farm, "SELECT * FROM dynamic_picks WHERE state='settled' "
              "AND lane IN (%s) AND side=? AND id!=? "
              "ORDER BY COALESCE(outcome_ts, created) DESC" % marks,
        tuple(lanes) + (row.get("side"), row["id"]))
    chosen, seen = [], set()
    for other in candidates:
        market = (str(other.get("symbol") or ""),
                  str(other.get("side") or ""))
        if market in seen or _market_kind(other, lane) != kind:
            continue
        other_entry = other.get("avg_price") or other.get("price")
        if entry is not None and 0 < float(entry) <= 1:
            if other_entry is None or not 0 < float(other_entry) <= 1:
                continue
            if int(float(entry) * 10) != int(float(other_entry) * 10):
                continue
        other_estimate = other.get("calibrated_prob")
        if other_estimate is None:
            other_estimate = other.get("model_prob")
        if estimate is not None and (
                other_estimate is None
                or abs(float(other_estimate) - float(estimate)) > 0.10):
            continue
        if bucket:
            other_numbers = _json_dict(other.get("numbers"))
            other_seconds = other_numbers.get("seconds_left")
            if other_seconds is None:
                other_seconds = other_numbers.get("timing_seconds_left")
            if _time_bucket(other_seconds) != bucket:
                continue
        seen.add(market)
        chosen.append(other)
    hist.update(
        n=len(chosen),
        wins=sum(float(r.get("pnl") or 0) > 0 for r in chosen),
        losses=sum(float(r.get("pnl") or 0) < 0 for r in chosen),
        pnl=round(sum(float(r.get("pnl") or 0) for r in chosen), 4))
    campaign = {}
    if row.get("external_id") and row.get("lane") == "coins":
        campaign = _one(farm, "SELECT * FROM spot_campaigns WHERE id=?",
                        (row["external_id"],))
    target = None
    w = _one(farm, "SELECT target, close_ts FROM kalshi_windows "
                   "WHERE ticker=?", (row.get("symbol"),))
    if w:
        target = w.get("target")
    return {"row": row, "plan": plan, "numbers": numbers,
            "history": hist, "campaign": campaign, "target": target,
            "lane": lane}

CREW = (
    ("Intake", "takes the job in and checks the numbers are fresh"),
    ("Worker", "does the actual job"),
    ("Checker", "checks the work before anything counts"),
    ("Records Keeper", "writes down everything so nothing is lost"),
    ("Reporter", "says what happened in plain words"),
)


def _job_words(raw):
    low = str(raw or "").lower()
    if "librarian" in low:
        return ("indexed the learning library, checked it for "
                "duplicates and stale entries")
    if "shadow-fills" in low or "recorded fills" in low:
        return "graded recorded Kalshi fills"
    if "risk-and-allocate" in low:
        return "checked risk and sized trades"
    if "settled" in low:
        return "graded a finished trade"
    if "decision" in low:
        return "judged a market with its crew"
    if "daily" in low and "coin" in low:
        return "checked daily coin setups"
    if "records" in low:
        return "checked and organized records"
    if "history" in low:
        return "saved market history"
    return _clean(re.sub(r"[-_]+", " ",
                         re.sub(r"-v\d+$", "", str(raw or ""))), 64)


def _bases(farm, leads, now, stopped):
    """The Work hive map: eight bases, one plain line each."""
    by = {l["key"]: l for l in leads}
    running = _rows(farm, "SELECT title FROM tasks "
                          "WHERE status='running' LIMIT 3")
    done = _one(farm, "SELECT COUNT(*) c FROM tasks WHERE status='done'")
    runs = _one(farm, "SELECT COUNT(*) c FROM runs")
    templates = _one(farm, "SELECT COUNT(*) c FROM runs WHERE "
                           "lower(request) LIKE '%template%'")
    picks = _one(farm, "SELECT COUNT(*) c FROM dynamic_picks")
    settled = _one(farm, "SELECT COUNT(*) c FROM dynamic_picks "
                         "WHERE state='settled'")
    graded = _one(farm, "SELECT COUNT(*) c FROM learning_outcomes "
                        "WHERE state='closed'")
    active = _one(farm, "SELECT COUNT(*) c FROM learning_adjustments "
                        "WHERE status='active' AND ("
                        "kind LIKE '%bench%' OR "
                        "ABS(COALESCE(extra_edge,0))>0.0005 OR "
                        "ABS(COALESCE(size_factor,1)-1)>0.0005)")
    def lane_base(key, name, what, doing):
        l = dict(by.get(key) or {})
        # The friendly job line only while the lane really is
        # working; behind/paused/stopped keep their honest words
        # from _leads instead of "Watching ..." over an old check.
        if l.get("state") != "alive" and l.get("doing"):
            doing = l["doing"]
        l.update(key=key, name=name, what=what, doing=doing)
        return l
    files_state = "stopped" if stopped else \
        "alive" if running else "waiting"
    # Learning runs off the records check: saved past results do
    # not make it WORKING an hour and a half later.  It is only
    # working while that check is fresh, behind when it is old.
    _rec = by.get("records") or {}
    _review = _one(farm, "SELECT MAX(ts) ts FROM learning_reviews")
    _review_ts = _review.get("ts")
    if stopped:
        learning_state = "stopped"
    elif _review_ts:
        learning_state = "alive" if now - _review_ts <= 1200 else "stale"
    elif graded.get("c") and not _rec.get("last_check"):
        learning_state = "stale"
    elif not graded.get("c"):
        learning_state = "waiting"
    elif _rec.get("state") == "alive":
        learning_state = "alive"
    elif _rec.get("state") == "paused" and _rec.get("paused_until"):
        learning_state = "paused"
    else:
        learning_state = "stale"
    learning_doing = (
        "Reviewed all recorded real data and work"
        if learning_state == "alive" and _review_ts else
        "%s past results checked" % format(int(graded.get("c") or 0), ",")
        if learning_state == "alive" else
        "Behind — last all-data review is old"
        if learning_state == "stale" and _review_ts else
        "Behind — %s past results saved"
        % format(int(graded.get("c") or 0), ",")
        if learning_state == "stale" else
        "Stopped by Emergency Stop" if learning_state == "stopped"
        else "Paused — resumes itself" if learning_state == "paused"
        else "Waiting for the first all-data review")
    bases = [
        lane_base("kalshi", "Kalshi eyes",
                  "Watches Bitcoin markets and trades fake money "
                  "only when a deal passes every check.",
                  "Watching Bitcoin"),
        lane_base("coins", "Coins",
                  "Watches coin prices and runs coin campaigns "
                  "under their own plans.", "Watching coins"),
        lane_base("polymarket", "Polymarket",
                  "Watches Polymarket markets with fake money.",
                  "Watching Polymarket"),
        lane_base("gaps", "Price gaps",
                  "Looks for the same coin at two prices, and only "
                  "trades if it still makes money after both fees.",
                  "Hunting price gaps"),
        {"key": "files", "name": "Files",
         "what": "Does file jobs you give it. Originals are copied, "
                 "never moved.",
         "doing": ("Working: " + _clean(running[0]["title"], 60))
         if running else "Waiting for a job from you",
         "state": files_state, "last_check": None, "next_due": None,
         "detail": "", "counts": {"judged": int(done.get("c") or 0),
                                  "finished": int(runs.get("c") or 0)},
         "last_event": now if running else None},
        {"key": "templates", "name": "Templates",
         "what": "Packages a folder into a checked pack with a "
                 "cover, previews and a listing.",
         "doing": "Waiting for a folder from you",
         "state": "stopped" if stopped else "waiting",
         "last_check": None, "next_due": None, "detail": "",
         "counts": {"judged": int(templates.get("c") or 0),
                    "finished": int(templates.get("c") or 0)},
         "last_event": None},
        dict(lane_base("records", "Records",
                       "Writes down every check and trade so nothing "
                       "is lost, and keeps the history.",
                       "Keeping the record"),
             counts={"judged": int(picks.get("c") or 0),
                     "finished": int(settled.get("c") or 0)}),
        {"key": "learning", "name": "Learning",
         "what": "Reviews all recorded real data and work, then "
                 "moves the next pick's bar and size.",
         "doing": learning_doing,
         "state": learning_state,
         "last_check": _review_ts or (by.get("records") or {}).get("last_check"),
         "next_due": None,
         "detail": "%d bigger learning changes are on, each "
                   "checked on later results."
                   % int(active.get("c") or 0),
         "counts": {"judged": int(graded.get("c") or 0),
                    "finished": int(active.get("c") or 0)},
         "last_event": _review_ts or (by.get("records") or {}).get("last_event")},
    ]
    lead_map = {"kalshi": ("shadow-kalshi", "recording", "grading",
                            "risk"),
                "coins": ("shadow-coins", "risk"),
                "records": ("records", "history", "grading", "librarian"),
                "learning": ("learning",)}
    role_words = {
        "intake": "takes the real job in",
        "data-check": "checks the numbers are fresh",
        "safety": "stops unsafe work",
        "work": "does the actual job",
        "verify": "checks the work",
        "records": "writes down what happened",
        "reporter": "says what happened"}
    for b in bases:
        leads_for = lead_map.get(b["key"], ())
        crew = []
        if leads_for:
            marks = ",".join("?" * len(leads_for))
            # The headline job is the newest ANALYSIS or DECISION
            # job.  Settlement grading is bookkeeping: it happens
            # constantly, so letting it headline every base made
            # the whole hive look like it only grades papers.  It
            # is still counted, as one small clause.
            latest = _one(
                farm, "SELECT * FROM hive_jobs WHERE lead IN (%s) "
                      "AND job NOT IN ('kalshi-shadow-settled',"
                      "'kalshi-shadow-fills') ORDER BY id DESC "
                      "LIMIT 1" % marks, leads_for)
            graded = _one(
                farm, "SELECT COUNT(*) c FROM hive_jobs WHERE lead "
                      "IN (%s) AND job IN ('kalshi-shadow-settled',"
                      "'kalshi-shadow-fills') AND started>=?"
                      % marks, leads_for + (now - 86400,))
            graded_n = int((graded or {}).get("c") or 0)
            if latest is None:
                latest = _one(
                    farm, "SELECT * FROM hive_jobs WHERE lead IN (%s) "
                          "ORDER BY id DESC LIMIT 1" % marks, leads_for)
                graded_n = 0
            failed = _one(
                farm, "SELECT COUNT(*) c FROM hive_jobs WHERE lead "
                      "IN (%s) AND state IN ('error','failed')"
                      % marks, leads_for)
            if int(failed.get("c") or 0):
                b["detail"] = ((b.get("detail") + " ")
                               if b.get("detail") else "") + (
                    "%d past job(s) failed; the newest result is "
                    "shown, not hidden." % int(failed["c"]))
            if latest:
                graded_clause = (
                    " Also graded %d finished trade%s in the last "
                    "day (bookkeeping)." % (
                        graded_n, "" if graded_n == 1 else "s")
                    if graded_n else "")
                for w in _rows(
                        farm, "SELECT * FROM hive_workers WHERE "
                              "job_id=? ORDER BY id LIMIT 12",
                        (latest["id"],)):
                    crew.append({
                        "name": str(w.get("role") or "Worker").replace(
                            "-", " ").title(),
                        "job": "%s. Last real job: %s — %s.%s" % (
                            role_words.get(w.get("role"),
                                           "does its saved job"),
                            _job_words(latest.get("job")),
                            _clean(w.get("state"), 30),
                            graded_clause),
                        "state": w.get("state")})
        b["crew"] = crew or [{"name": "No saved crew run yet",
                              "job": "This base has no saved crew "
                                     "job to show. Nothing was "
                                     "invented."}]
        b.setdefault("cadence", 60)
    return bases


def load_visual(farm, now=None, stopped=False):
    """Everything the living screens draw, one bounded read."""
    now = time.time() if now is None else now
    leads = _leads(farm, now, stopped)
    return {"ts": now, "live": _live(farm, now),
            "windows": _windows(farm), "leads": leads,
            "bases": _bases(farm, leads, now, stopped),
            "refused": _refused(farm), "gaps": _gaps(farm),
            "lane_counts": lane_counts(farm)}


def load_live_work(farm, now=None):
    """What is actually working, reviewed, logged and learned.

    Real saved rows only, collapsed to plain lines: heartbeats are
    'between checks', never 'working now' unless a job row says
    running; each pick is one choice line naming who decided.
    """
    import json as _json
    now = time.time() if now is None else now

    def _clean(text, limit=170):
        out = str(text or "")
        for old, new in (("shadow-kalshi", "Kalshi"),
                         ("shadow-coins", "Coins"),
                         ("shadow", "recorded")):
            out = out.replace(old, new)
        return globals()["_clean"](out, limit)

    def ago(ts):
        if not ts:
            return "never"
        s = max(0, int(now - ts))
        return ("%ds ago" % s if s < 120 else
                "%dm ago" % (s // 60) if s < 7200 else
                "%dh ago" % (s // 3600))

    # Structured, plain view data for the visual Work screen.  The
    # line lists below stay for the daily report and older tests;
    # the screen never has to parse a wall of backend text.
    lane_names = {
        "kalshi-15m": "Bitcoin 15 min", "kalshi-5m": "Bitcoin 5 min",
        "kalshi-longer": "Longer Bitcoin",
        "kalshi-history": "History", "coins": "Coins",
        "polymarket": "Polymarket", "gaps": "Price gaps",
        "watcher": "Watcher", "kalshi": "Kalshi",
        "shadow-kalshi": "Kalshi", "shadow-coins": "Coins"}

    def _plain_detail(raw, lane="", complete=False):
        out = str(raw or "")
        low = out.lower()
        if "slow down" in low or "429" in low:
            if lane == "watcher":
                return ("Checks ran. Kalshi is paused and resumes "
                        "itself; the rest keeps working.")
            return ("Kalshi asked us to slow down. Paused — "
                    "it resumes itself; the rest keeps working.")
        if "request budget is spent" in low:
            return ("Kalshi's shared request limit is used up for "
                    "now, so this check waits instead of asking "
                    "again. Coins and records keep running.")
        if lane == "kalshi-5m" and "0 market" in low:
            nxt = re.search(r"next check in ([^.]+)", low)
            return ("Kalshi lists no open 5-minute Bitcoin market, "
                    "so no book was fetched and nothing was "
                    "invented%s." % (("; next check in " + nxt.group(1))
                                      if nxt else ""))
        out = re.sub(r"(?i)\b\w*(?:Error|Exception):\s*", "", out)
        out = out.replace("Market feed:", "").replace("Lane problem:", "")
        for key, name in lane_names.items():
            if "-" in key:
                out = out.replace(key, name)
        for old, new in (("paced check", "scheduled check"),
                         ("paced scout cycle", "scheduled check"),
                         ("fake trade", "paper trade"),
                         ("venue fees", "exchange fees"),
                         ("slippage allowance", "price-move allowance"),
                         ("could be modelled", "could be judged"),
                         ("minute candles", "minute prices"), ("model ", "estimate "), ("ask ", "buy price "), ("edge ", "deal ")):
            out = re.sub(r"(?i)" + re.escape(old), new, out)
        if complete:
            # The newest-check card grows to fit: never cut a saved
            # check at a semicolon into a fragment like "Coins are on".
            return _clean(out, 0)
        out = _clean(out, 220)
        parts = re.split(r"(?<=[.;])\s+", out)
        return _clean(parts[0] if parts else out, 132)

    def _why(raw):
        out = re.sub(r"(?i)^(refused|cash|dynamic swarm):\s*", "",
                     str(raw or ""))
        low = out.lower()
        m = re.search(r"too late.*?(\d+) seconds left.*?needs about "
                      r"(\d+) seconds", low)
        if m:
            return ("Too late: %s seconds left; this pick needed "
                    "about %s seconds to enter safely." % m.groups())
        if "dip grid" in low:
            return ("Sideways coin. The old dip-buying setup lost "
                    "money, so no trade was parked.")
        m = re.search(r"edge after fees (-?[\d.]+)% is below its "
                      r"(-?[\d.]+)% bar", low)
        if m:
            return ("Deal after fees %s%%; it needed %s%%."
                    % m.groups())
        if "above its pullback entry" in low:
            return ("Price was above its planned entry. No money "
                    "parked; it checks again on fresh prices.")
        m = re.search(r"move is ([\d.]+)%.*?against ([\d.]+)%", low)
        if m and "does not clear" in low:
            return ("Expected move %s%% did not clear %s%% in "
                    "fees, spread and safety." % m.groups())
        if "none of it at a price" in low:
            return ("Plenty was for sale, but none at a price that "
                    "cleared fees and the bar.")
        m = re.search(r"ends in ([\d.]+) hours.*?final 24 hours", low)
        if m:
            return ("Ends in %s hours. New paper trades wait for "
                    "the final 24 hours, then check fresh prices."
                    % m.group(1))
        if "accuracy check kills it" in low:
            return ("Past prices did not back a move big enough "
                    "to clear fees and safety.")
        if "below its" in low and "bar" in low:
            return _clean(re.split(r"(?<=[.;])\s+", out)[0], 150)
        return _plain_detail(out)

    def _subject(raw):
        out = str(raw or "").strip()
        upper = out.upper()
        if upper.startswith("KXBTC15M"):
            return "Bitcoin 15-minute"
        if upper.startswith("KXBTC5M"):
            return "Bitcoin 5-minute"
        if upper.startswith("KX"):
            return "a Bitcoin market"
        return _clean(plain_symbol(out), 48)

    def _logged_words(raw, kind=""):
        """One useful saved event, without crew bookkeeping noise."""
        out = str(raw or "").strip()
        low = out.lower()
        if not out or "not_reached" in low or "not reached" in low:
            return ""
        if low in ("the data this pick was judged on.",
                   "this trade's own loss, pause and profit plan."):
            return ""
        if kind == "keeper" or low.startswith("records keeper"):
            return "Records Keeper filed a complete trade record."
        m = re.match(r"coin campaign active:\s*\$([\d.]+) in, "
                     r"\$([\d.]+) fees", low)
        if m:
            return ("Open coin trade checked: $%.2f in, $%.2f fees."
                    % tuple(float(v) for v in m.groups()))
        m = re.match(r"(buy|sell)\s+[\d.]+ at \$([\d,]+(?:\.\d+)?), "
                     r"\$([\d.]+) fee", low)
        if m:
            return ("Paper %s filled at $%s; $%.2f fee."
                    % (m.group(1), m.group(2), float(m.group(3))))
        m = re.match(r"([^:]{2,32}):\s*(pass|refuse|pause|wait|hold)\."
                     r"\s*(.*)", out, re.I)
        if m:
            role, verdict, body = m.groups()
            if role.lower() == "exit manager" and verdict.lower() == "hold":
                money = re.search(r"\$([\d.]+) bought", body)
                return (("Exit Manager held the $%.2f open trade."
                         % float(money.group(1))) if money else
                        "Exit Manager checked an open trade and held it.")
            if role.lower() == "grader":
                return ("Grader followed a skipped pick with no money."
                        if "skipped" in body.lower() else
                        "Grader saved its trade check.")
            # The pick's own outcome row below says what happened;
            # repeating every crew pass would bury the real events.
            return ""
        m = re.match(r"(.+?)\s+(refused|pending|open|settled|closed|"
                     r"no_fill):\s*(.*)", out, re.I)
        if m:
            subject, state, body = _subject(m.group(1)), m.group(2).lower(), m.group(3)
            if state == "refused":
                return "Passed on %s — %s" % (subject, _why(body))
            if state == "pending":
                money = re.search(r"\$([\d,]+(?:\.\d+)?)", body)
                return (("Waiting to buy %s — $%s planned."
                         % (subject, money.group(1))) if money else
                        "Waiting to buy %s." % subject)
            if state == "no_fill":
                return "Could not buy %s — %s" % (subject, _why(body))
            label = {"open": "Opened", "settled": "Finished",
                     "closed": "Closed"}[state]
            detail = _why(body)
            return ("%s %s — %s" % (label, subject, detail)
                    if detail else "%s %s." % (label, subject))
        if kind in ("approval", "alert"):
            return "A trade alert was saved."
        return _clean(out.replace("REGIME_INVALID", "the market turned")
                      .replace("campaign", "trade"), 150)

    def _job_words(raw):
        low = str(raw or "").lower()
        if "shadow-fills" in low or "recorded fills" in low:
            return "Graded recorded Kalshi trades"
        if "risk-and-allocate" in low:
            return "Checked risk and sized trades"
        if "settled" in low:
            return "Graded a finished trade"
        if "decision" in low:
            return "Judged a market with its crew"
        if "daily" in low and "coin" in low:
            return "Checked daily coin setups"
        if "records" in low:
            return "Checked and organized records"
        if "history" in low:
            return "Saved market history"
        return _clean(re.sub(r"[-_]+", " ",
                             re.sub(r"-v\d+$", "", str(raw or ""))), 64)

    view = {"lanes": [], "running": [], "choices": [], "crews": [],
            "logged": [], "review": None, "dreaming": None}
    now_lines = []
    running = _rows(farm, "SELECT lead,job,started,copies FROM hive_jobs "
                    "WHERE state='running' ORDER BY started DESC "
                    "LIMIT 12")
    # The headline job is the newest ANALYSIS or DECISION job.
    # Settlement grading is bookkeeping: it runs constantly, so
    # letting it headline made Home and Work look like grading is
    # all the hive does.  Grading jobs leave the running list and
    # are counted once, as a clause on the headline -- the same
    # treatment the per-base crew text got.
    def _is_grading(job_name):
        return _job_words(job_name).startswith("Graded")
    graded_24h = _one(
        farm, "SELECT COUNT(*) c FROM hive_jobs WHERE job IN "
              "('kalshi-shadow-settled','kalshi-shadow-fills') "
              "AND started>=?", (now - 86400,))
    graded_n = int((graded_24h or {}).get("c") or 0)
    graded_clause = (
        " Also graded %d finished trade%s in the last day "
        "(bookkeeping)." % (graded_n, "" if graded_n == 1 else "s")
        if graded_n else "")
    entries = []
    for r in running:
        if _is_grading(r["job"]):
            continue
        entries.append({
            "lead": lane_names.get(r["lead"],
                                   _clean(r["lead"], 32).title()),
            "job": _job_words(r["job"]), "ts": r["started"],
            "copies": int(r["copies"] or 1)})
    if entries and graded_clause:
        entries[0]["job"] += graded_clause
    elif not entries and graded_clause:
        newest_grading = next((r for r in running
                               if _is_grading(r["job"])), None)
        if newest_grading is not None:
            entries.append({
                "lead": lane_names.get(
                    newest_grading["lead"],
                    _clean(newest_grading["lead"], 32).title()),
                "job": graded_clause.strip(),
                "ts": newest_grading["started"],
                "copies": int(newest_grading["copies"] or 1)})
    view["running"] = entries[:6]
    for e in view["running"]:
        now_lines.append("WORKING NOW — %s: %s (%s, %d copies)"
                         % (e["lead"], e["job"], ago(e["ts"]),
                            e["copies"]))
    _order = {k: i for i, k in enumerate((
        "kalshi-15m", "coins", "polymarket", "gaps",
        "kalshi-longer", "kalshi-history", "kalshi-5m", "watcher"))}
    for r in sorted(_rows(farm, "SELECT * FROM lane_heartbeat"),
                    key=lambda r: _order.get(r["lane"], 99)):
        now_lines.append("%s — %s, checked %s%s" % (
            r["lane"], r["status"], ago(r["last_check"]),
            ": " + _clean(r["detail"], 90) if r.get("detail") else ""))
        low = str(r.get("detail") or "").lower()
        age = now - r["last_check"] if r.get("last_check") else None
        if r["status"] != "ok" and ("slow down" in low
                                    or "request budget" in low):
            state = "paused"
        elif r["status"] == "error":
            state = "problem"
        elif r["status"] == "gap":
            state = "waiting"
        elif age is not None and age > 1200:
            state = "stale"
        elif r.get("last_check"):
            state = "alive"
        else:
            state = "waiting"
        view["lanes"].append({
            "key": r["lane"],
            "name": lane_names.get(r["lane"],
                                   _clean(r["lane"], 32).title()),
            "state": state, "ts": r.get("last_check"),
            "detail": _plain_detail(r.get("detail"), r["lane"],
                                        complete=True)})
    crews = []
    for job in _rows(
            farm, "SELECT * FROM hive_jobs WHERE id IN (SELECT MAX(id) "
            "FROM hive_jobs GROUP BY lead) ORDER BY lead"):
        workers = _rows(farm, "SELECT role,copy_index,state,reason "
                        "FROM hive_workers WHERE job_id=? ORDER BY id "
                        "LIMIT 14", (job["id"],))
        crew = ", ".join(
            "%s%s %s" % (w["role"],
                         " #%d" % w["copy_index"]
                         if (w["copy_index"] or 0) > 1 else "",
                         w["state"]) for w in workers)
        crews.append("%s lead — %s (%s, %s). Crew: %s" % (
            _clean(job["lead"], 40), _clean(job["job"], 60),
            job["state"], ago(job["finished"] or job["started"]),
            crew or "no worker rows"))
        _roles = {}
        for w in workers:
            name = str(w["role"] or "worker").replace("-", " ").title()
            d = _roles.setdefault(name, {"name": name, "copies": 0,
                                         "state": w["state"]})
            d["copies"] += 1
            if str(w["state"]).lower() in ("error", "failed"):
                d["state"] = w["state"]
        view["crews"].append({
            "lead": lane_names.get(job["lead"],
                                   _clean(job["lead"], 32).title()),
            "job": _job_words(job["job"]), "state": job["state"],
            "ts": job["finished"] or job["started"],
            "workers": list(_roles.values())})
    choices = []
    for r in _rows(farm, "SELECT * FROM dynamic_picks ORDER BY id DESC "
                   "LIMIT 7"):
        role = _one(farm, "SELECT role,verdict,reason FROM dynamic_roles "
                    "WHERE pick_id=? AND verdict IN ('refuse','pause') "
                    "ORDER BY seq LIMIT 1", (r["id"],))
        try:
            nums = _json.loads(r.get("numbers") or "{}")
        except ValueError:
            nums = {}
        learn = ""
        if nums.get("learning_extra_edge"):
            learn = " Learning bar +%.1fc, size %.0f%%." % (
                100 * nums["learning_extra_edge"],
                100 * (nums.get("learning_factor") or 1))
        choices.append("%s %s %s at %s — %s%s%s" % (
            ago(r["created"]), _clean(r["lane"], 20),
            _clean(plain_symbol(r["symbol"]), 45),
            ("%.0fc" % (100 * r["price"])) if r.get("price")
            and r["price"] < 1 else "saved price",
            r["state"],
            ("; %s: %s" % (role["role"], _clean(role["reason"], 110)))
            if role else ("; " + _clean(r.get("reason"), 110)
                          if r.get("reason") else ""), learn))
        _lane = lane_names.get(r["lane"], _clean(r["lane"], 24).title())
        _price = r.get("price")
        if _price is None:
            _price_words = ""
        elif _lane == "Coins":
            _price_words = "$" + format(float(_price), ",.2f")
        elif float(_price) < 1:
            _price_words = "%.0f¢" % (100 * float(_price))
        else:
            _price_words = "$" + format(float(_price), ",.2f")
        view["choices"].append({
            "id": r["id"], "ts": r["created"], "lane": _lane,
            "title": _clean(plain_symbol(r["symbol"]), 48),
            "state": {"refused": "PASSED ON", "open": "OPEN",
                      "settled": "FINISHED", "pending": "WAITING",
                      "no_fill": "COULD NOT BUY"}.get(
                          r["state"], str(r["state"]).replace(
                              "_", " ").upper()),
            "raw_state": r["state"], "price": _price_words,
            "side": str(r.get("side") or "").title(),
            "why": _why((role or {}).get("reason")
                        or r.get("reason") or ""),
            "role": ({"Timing/Opportunity": "Timing",
                      "Paper Execution": "Buying",
                      "Fees/Liquidity": "Fees and buyers",
                      "Accuracy/History": "History",
                      "Sizing/Allocator": "Sizing",
                      "Memory/Dreaming": "Learning",
                      "Eyes/Data": "Data"}.get(
                          str(role["role"]),
                          str(role["role"]).replace("-", " ").title())
                     if role else ""),
            "bar": nums.get("learning_extra_edge"),
            "size": nums.get("learning_factor"),
            "all_data_bar": nums.get("all_data_extra_edge"),
            "all_data_size": nums.get("all_data_size_factor"),
            "seconds_left": nums.get("seconds_left"),
            "dollars": r.get("dollars"), "pnl": r.get("pnl")})
    _poly = polymarket_counts(farm)
    _poly_row = _one(farm, "SELECT * FROM polymarket_candidate_history "
                           "ORDER BY ts DESC LIMIT 1")
    if _poly_row:
        _batch = _one(farm, "SELECT COUNT(*) c FROM "
                            "polymarket_candidate_history WHERE ts=?",
                      (_poly_row.get("ts"),))
        view["choices"].sort(key=lambda d: -(d.get("ts") or 0))
        view["choices"] = view["choices"][:5] + [{
            "id": None, "ts": _poly_row.get("ts"), "lane": "Polymarket",
            "title": "Latest Polymarket check", "state": "PASSED ON",
            "raw_state": "refused", "price": "", "side": "",
            "why": ("%d markets saved this check; %d candidate "
                    "markets passed on. Lifetime: %s markets, %s "
                    "checks, %s candidate refusals across %d markets. "
                    "Example: %s — %s" % (
                        _poly["latest_markets"], int(_batch.get("c") or 0),
                        format(_poly["markets"], ","),
                        format(_poly["checks"], ","),
                        format(_poly["candidate_refused"], ","),
                        _poly["candidate_markets"],
                        _clean(_poly_row.get("question"), 70),
                        _clean(_poly_row.get("reason"), 150))),
            "role": "", "bar": None, "size": None,
            "all_data_bar": None, "all_data_size": None,
            "seconds_left": None, "dollars": 0, "pnl": None}]
        choices.append("Polymarket latest check: %d candidate "
                       "refusals; %s lifetime."
                       % (int(_batch.get("c") or 0),
                          format(_poly["candidate_refused"], ",")))
    _logged_rows = _rows(farm, "SELECT recorded_ts,kind,summary FROM "
                         "trade_records ORDER BY id DESC LIMIT 240")
    _seen = set()
    for r in _logged_rows:
        words = _logged_words(r["summary"], r.get("kind") or "")
        if not words or words.lower() in _seen:
            continue
        _seen.add(words.lower())
        view["logged"].append({"ts": r["recorded_ts"], "text": words})
        if len(view["logged"]) >= 8:
            break
    logged = ["%s — %s" % (ago(r["ts"]), r["text"])
              for r in view["logged"][:5]]
    review = _one(farm, "SELECT * FROM learning_reviews "
                  "ORDER BY id DESC LIMIT 1")
    learning = []
    if review:
        try:
            sources = _json.loads(review["sources"] or "{}")
            before = _json.loads(review["settings_before"] or "{}")
            after = _json.loads(review["settings_after"] or "{}")
        except ValueError:
            sources, before, after = {}, {}, {}
        learning.append("Reviewed %s: %s." % (
            ago(review["ts"]),
            ", ".join("%s %s" % (format(v, ","), k)
                      for k, v in sources.items() if v)))
        for name, v in after.items():
            old = before.get(name) or {}
            learning.append(
                "%s settings: bar +%.1fc -> +%.1fc, size %.0f%% -> "
                "%.0f%%." % (name, 100 * (old.get("extra_edge") or 0),
                             100 * (v.get("extra_edge") or 0),
                             100 * (old.get("size_factor")
                                    if old.get("size_factor") is not None
                                    else 1),
                             100 * (v.get("size_factor") or 1)))
            learning.extend("  because " + n + "."
                            for n in v.get("notes") or [])
        view["review"] = {
            "ts": review["ts"],
            "sources": sorted(
                ({"name": str(k), "count": int(v)}
                 for k, v in sources.items() if v),
                key=lambda d: -d["count"]),
            "total": sum(int(v) for v in sources.values() if v),
            "settings": [{
                "name": str(name),
                "bar_before": (before.get(name) or {}).get("extra_edge"),
                "bar_after": v.get("extra_edge") or 0,
                "size_before": (before.get(name) or {}).get("size_factor"),
                "size_after": (v.get("size_factor")
                               if v.get("size_factor") is not None else 1),
                "notes": [_clean(n, 190) for n in v.get("notes") or []],
                "facts": v.get("facts") or {}}
                for name, v in after.items()]}
    else:
        learning.append("No all-data learning review saved yet; the "
                        "next learning cycle writes one here.")
    for r in _rows(farm, "SELECT kind,status,reason,created FROM "
                   "learning_adjustments WHERE status='active' "
                   "ORDER BY id DESC LIMIT 3"):
        learning.append("Active %s: %s" % (r["kind"],
                                           _clean(r["reason"], 150)))
    dreaming = _one(farm, "SELECT ts,settled_count FROM dreaming_runs "
                    "ORDER BY ts DESC LIMIT 1")
    if dreaming:
        learning.append("Dreaming last reviewed %s (%d settled)."
                        % (ago(dreaming["ts"]),
                           dreaming["settled_count"] or 0))
        view["dreaming"] = {"ts": dreaming["ts"],
                            "settled": dreaming["settled_count"] or 0}
    return {"now": now_lines, "crews": crews, "choices": choices,
            "logged": logged, "learning": learning, "view": view}


def _learning_plain(text, limit=320):
    out = _clean(text, 0)
    for old, new in (("Learned from the graded record: ", ""),
                     ("the bar rises", "the required deal rises"),
                     ("so the bar", "so the required deal"),
                     ("price band", "price range"),
                     ("settled windows", "finished markets"),
                     ("shadow", "recorded"), ("extra_edge", "required deal")):
        out = out.replace(old, new)
    return _clean(out, limit)


def _effect_words(lane, nums):
    extra = float(nums.get("learning_extra_edge") or 0)
    factor = nums.get("learning_factor")
    bits = []
    if extra:
        bits.append("had to look %.2f%% better than the basic check"
                    % (100 * extra) if lane == "coins" else
                    "had to look %.1f¢ per $1 contract better than "
                    "the basic check" % (100 * extra))
    if factor is not None and abs(float(factor) - 1) > .005:
        bits.append("could use %.0f%% of its normal size"
                    % (100 * float(factor)))
    return " and ".join(bits)


def _effect_short(lane, nums):
    """The same learning effect in card-short words."""
    extra = float(nums.get("learning_extra_edge") or 0)
    factor = nums.get("learning_factor")
    bits = []
    if extra:
        bits.append("+%.2f%% needed" % (100 * extra)
                    if lane == "coins" else
                    "+%.1f¢ needed" % (100 * extra))
    if factor is not None and abs(float(factor) - 1) > .005:
        bits.append("%.0f%% of normal size" % (100 * float(factor)))
    return " · ".join(bits)


def _accuracy_cards(acc, cause_lines, lane_rows, model, fees=None):
    fees = fees or {}

    def fee_line(lane):
        slot = fees.get(lane) or {}
        paid = float(slot.get("fees") or 0)
        wins = float(slot.get("gross_wins") or 0)
        if not paid:
            return None
        if wins > 0:
            return ("Fees paid so far: $%.2f — fees took %.0f%% of "
                    "gross wins." % (paid, 100.0 * paid / wins))
        return ("Fees paid so far: $%.2f — no gross wins yet to "
                "measure them against." % paid)
    """Accuracy as plain cards, one platform a card, never blended.

    Presentation only: every number comes from the graded record
    ``accuracy_report`` already counted and the fitted model's own
    out-of-sample standing.  Short lines, verdict first -- what it
    predicted vs what happened, how many chances, and whether it
    beat the market price.  Coins have no graded chances in that
    record, so their card says so instead of borrowing another
    platform's numbers.
    """
    acc = acc or {}
    rows = acc.get("rows") or []
    totals = acc.get("totals") or {}
    oos = acc.get("oos") or {}
    lane_rows = list(lane_rows or [])

    def band_rows(lane, source):
        return [r for r in rows if r.get("lane") == lane
                and r.get("source") == source
                and r.get("kind") == "band" and (r.get("n") or 0) >= 20]

    def said_won(r):
        return ("said %.0f%%, won %.0f%% — %s at %s"
                % (100 * r["said"], 100 * r["actual"],
                   format(r["n"], ","), r["key"]))

    def lane_note(prefix):
        for text in lane_rows:
            if text.startswith(prefix):
                return text[len(prefix):].strip()
        return ""

    cards = []
    # Kalshi: the fitted prediction model is Kalshi's, so its
    # market-price standing belongs on this card only.
    total = totals.get("kalshi") or {}
    lines = []
    if total.get("model") or total.get("market"):
        lines.append("%s model chances graded · %s market prices"
                     % (format(total.get("model") or 0, ","),
                        format(total.get("market") or 0, ",")))
    bands = band_rows("kalshi", "model")
    if bands:
        worst = max(bands, key=lambda r: abs(r["error"]))
        best = min(bands, key=lambda r: abs(r["error"]))
        lines.append("Most off: " + said_won(worst))
        if best is not worst:
            lines.append("About right: " + said_won(best))
    test = oos.get("kalshi") or {}
    if test.get("test_n"):
        lines.append("Test: %s later chances · miss %.0f pts "
                     "(%.0f raw)"
                     % (format(test["test_n"], ","),
                        100 * test["corrected_error"],
                        100 * test["raw_error"]))
    model = model or {}
    if model.get("fitted") and model.get("test_n"):
        verdict = ("Beat the market price on its test"
                   if model.get("beats_market") else
                   "Did not beat the market price")
        lines.append("Vs market: %s later windows · %.3f vs "
                     "%.3f, lower wins"
                     % (format(model["test_n"], ","),
                        model.get("model_brier") or 0,
                        model.get("market_brier") or 0))
    elif total.get("model"):
        verdict = "Not proven against the market price yet"
    else:
        verdict = "Not proven yet — no graded chances"
        lines.append("No model accuracy to claim yet.")
    fl = fee_line("kalshi")
    if fl:
        # The fee line is a headline number, not a footnote: it
        # goes right under the counts line so the 5-line cap can
        # never slice it off.
        lines.insert(1 if lines else 0, fl)
    cards.append({"lane": "kalshi", "label": "Kalshi",
                  "verdict": verdict, "lines": lines[:5]})

    # Polymarket: its own graded record only.
    total = totals.get("polymarket") or {}
    lines = []
    if total.get("model") or total.get("market"):
        lines.append("%s model chances graded · %s market prices"
                     % (format(total.get("model") or 0, ","),
                        format(total.get("market") or 0, ",")))
    bands = band_rows("polymarket", "model")
    if bands:
        worst = max(bands, key=lambda r: abs(r["error"]))
        lines.append("Most off: " + said_won(worst))
        best = min(bands, key=lambda r: abs(r["error"]))
        if best is not worst:
            lines.append("About right: " + said_won(best))
    else:
        market_bands = band_rows("polymarket", "market")
        if market_bands:
            worst = max(market_bands, key=lambda r: abs(r["error"]))
            lines.append("Market " + said_won(worst))
    test = oos.get("polymarket") or {}
    if test.get("test_n"):
        lines.append("Test: %s later chances · miss %.0f pts "
                     "(%.0f raw)"
                     % (format(test["test_n"], ","),
                        100 * test["corrected_error"],
                        100 * test["raw_error"]))
    if not total.get("model"):
        verdict = "Not proven yet — no model chances graded"
        lines.append("No model accuracy to claim yet.")
    elif total["model"] < 20:
        verdict = ("Not proven yet — %d model chance%s graded"
                   % (total["model"],
                      "" if total["model"] == 1 else "s"))
    else:
        verdict = "Not proven against the market price yet"
    note = lane_note("Polymarket:")
    if note:
        lines.append(note[:1].upper() + note[1:])
    fl = fee_line("polymarket")
    if fl:
        lines.insert(1 if lines else 0, fl)
    cards.append({"lane": "polymarket", "label": "Polymarket",
                  "verdict": verdict, "lines": lines[:5]})

    # Coins: recorded, but no graded chances -- say exactly that.
    lines = ["No model accuracy to claim for coins yet."]
    for prefix in ("Coins:", "Price gaps:"):
        note = lane_note(prefix)
        if note:
            text = note[:1].upper() + note[1:]
            lines.append(text if prefix == "Coins:"
                         else "Price gaps: " + note)
    fl = fee_line("coins")
    if fl:
        lines.insert(1 if lines else 0, fl)
    cards.append({"lane": "coins", "label": "Coins",
                  "verdict": "Not proven yet — no graded chances",
                  "lines": lines[:5]})

    cards.append({"lane": "errors", "label": "Finished trades",
                  "verdict": "",
                  "lines": ["• " + str(x) for x in
                            list(cause_lines or [])[:4]]
                  or ["No finished trade diagnosed yet."]})
    return cards


def load_learning(farm, now=None):
    """One plain learning record from saved rows only.

    The review probes are two named examples, not global settings.
    A later pick is only called refused by learning when its saved
    deal would have cleared without the learning amount and did not
    clear with it; otherwise learning was applied, but another
    check may have made the call.  Per-trade rows show the next
    same-lane pick's saved learning fields and never claim one
    result alone caused an aggregate correction.
    """
    import json as _json
    now = time.time() if now is None else now
    names = {"kalshi": "Kalshi", "shadow-kalshi": "Kalshi",
             "coins": "Coins", "shadow-coins": "Coins",
             "polymarket": "Polymarket"}

    def nums(row):
        try:
            d = _json.loads((row or {}).get("numbers") or "{}")
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    def title(row):
        lane = LANE_OF.get(row.get("lane"), row.get("lane"))
        if lane == "polymarket":
            return _clean(nums(row).get("question") or "Polymarket market", 80)
        out = _clean(plain_symbol(row.get("symbol")), 60)
        side = str(row.get("side") or "").title()
        return out + ((" — " + side) if side in ("Yes", "No")
                      and side.lower() not in out.lower() else "")

    review = _one(farm, "SELECT * FROM learning_reviews "
                        "ORDER BY id DESC LIMIT 1")
    out = {"review": None, "cards": [], "since": {}, "lanes": [],
           "lane_rows": [], "trades": [], "loss_plain": "",
           "accuracy_cards": []}
    if review:
        def parse(key):
            try:
                d = _json.loads(review.get(key) or "{}")
            except Exception:
                return {}
            return d if isinstance(d, dict) else {}
        sources, before, after = (parse("sources"),
                                  parse("settings_before"),
                                  parse("settings_after"))
        out["review"] = {
            "ts": review.get("ts"),
            "total": sum(int(v) for v in sources.values() if v),
            "sources": sorted(({"name": k, "count": int(v)}
                               for k, v in sources.items() if v),
                              key=lambda d: -d["count"])}
        for name, v in after.items():
            old = before.get(name) or {}
            facts = v.get("facts") or {}
            sw, own = (facts.get("settled_windows") or {},
                       facts.get("own_similar") or {})
            pattern = []
            if sw.get("n"):
                pattern.append(
                    "%s finished Kalshi markets at a similar price "
                    "and time: %s won. After fees, that price range "
                    "was behind." % (format(sw["n"], ","),
                                     format(sw.get("wins") or 0, ",")))
            if own.get("n"):
                ret = float(own.get("return") or 0)
                pattern.append(
                    "DUBHUB's %d similar finished trades: %d won%s."
                    % (own["n"], own.get("wins") or 0,
                       ", losing %.0f%% of the money put in" % (-100 * ret)
                       if ret < 0 else ""))
            if facts.get("gaps_24h"):
                pattern.append("%d saved data gaps in the last day also "
                               "made it more careful." % facts["gaps_24h"])
            bar_b, bar_a = old.get("extra_edge"), float(v.get("extra_edge") or 0)
            size_b = old.get("size_factor")
            size_a = float(v.get("size_factor")
                           if v.get("size_factor") is not None else 1)
            changed = ("Required extra deal: %s. Size allowed: %s. "
                       "Plain meaning: a similar pick must look that "
                       "much better per $1 contract than the basic "
                       "check, and it gets that share of normal size."
                       % (("%.1f¢ → %.1f¢" % (100 * bar_b, 100 * bar_a))
                          if bar_b is not None else "now %.1f¢" % (100 * bar_a),
                          ("%.0f%% → %.0f%%" % (100 * size_b, 100 * size_a))
                          if size_b is not None else "now %.0f%%" % (100 * size_a)))
            if bar_b is not None and abs(bar_b - bar_a) < .00005 \
                    and size_b is not None and abs(size_b - size_a) < .005:
                changed = "No change in this review. " + changed
            label = (name.replace("cheap Kalshi (10c)",
                                  "Cheap Kalshi, about 10¢")
                     .replace("even Kalshi (50c)",
                              "Even Kalshi, about 50¢"))
            # Short lines for the cards on screen: the same saved
            # facts, one fact a line, nothing cut off with an
            # ellipsis to make it fit.
            pattern_lines = []
            if sw.get("n"):
                edge = sw.get("empirical_edge")
                pattern_lines.append(
                    "%s similar finished markets · %s won%s"
                    % (format(sw["n"], ","), format(sw.get("wins") or 0, ","),
                       " · behind after fees" if edge is not None
                       and float(edge) < 0 else ""))
            if own.get("n"):
                ret = float(own.get("return") or 0)
                pattern_lines.append(
                    "DUBHUB: %d similar trades · %d won%s"
                    % (own["n"], own.get("wins") or 0,
                       " · lost %.0f%% of the money in" % (-100 * ret)
                       if ret < 0 else ""))
            if facts.get("gaps_24h"):
                pattern_lines.append("%d data gaps in the last day, so "
                                     "more careful" % facts["gaps_24h"])
            if not pattern_lines:
                pattern_lines = [_learning_plain(
                    " ".join(v.get("notes") or []), 0)
                    or "No pattern saved in this review."]
            no_change = bool(
                bar_b is not None and abs(bar_b - bar_a) < .00005
                and size_b is not None and abs(size_b - size_a) < .005)
            change_lines = [
                "Extra deal needed: %s" % (
                    "%.1f¢ → %.1f¢" % (100 * bar_b, 100 * bar_a)
                    if bar_b is not None else "now %.1f¢" % (100 * bar_a)),
                "Size allowed: %s%s" % (
                    "%.0f%% → %.0f%%" % (100 * size_b, 100 * size_a)
                    if size_b is not None else "now %.0f%%" % (100 * size_a),
                    "  (no change)" if no_change else "")]
            out["cards"].append({"name": label,
                                 "pattern": " ".join(pattern) or
                                 _learning_plain(" ".join(v.get("notes") or [])),
                                 "pattern_lines": pattern_lines,
                                 "change_lines": change_lines,
                                 "changed": changed})
        rows = _rows(farm, "SELECT * FROM dynamic_picks WHERE created>=? "
                           "ORDER BY id DESC LIMIT 5000",
                     (review.get("ts") or 0,))
        applied, decisive, affected, affected_rows = 0, 0, [], []
        for r in rows:
            n, lane = nums(r), LANE_OF.get(r.get("lane"), r.get("lane"))
            effect = _effect_words(lane, n)
            if not effect:
                continue
            applied += 1
            edge, minimum = n.get("edge"), n.get("min_edge")
            extra = float(n.get("learning_extra_edge") or 0)
            was_decisive = bool(
                r.get("state") == "refused" and edge is not None
                and minimum is not None and extra
                and float(edge) < float(minimum)
                and float(edge) >= float(minimum) - extra)
            decisive += was_decisive
            if len(affected) < 6:
                state = {"refused": "passed on", "open": "open",
                         "pending": "waiting", "settled": "finished",
                         "no_fill": "could not buy"}.get(
                             r.get("state"), r.get("state") or "")
                affected.append(
                    "%s, %s — %s; it %s%s."
                    % (names.get(r.get("lane"), "Trading"), title(r),
                       state, effect,
                       ". Learning was the price difference"
                       if was_decisive else ""))
                _extra = float(n.get("learning_extra_edge") or 0)
                _factor = n.get("learning_factor")
                _bits = []
                if _extra:
                    _bits.append("+%.2f%% needed" % (100 * _extra)
                                 if lane == "coins" else
                                 "+%.1f¢ needed" % (100 * _extra))
                if _factor is not None and abs(float(_factor) - 1) > .005:
                    _bits.append("%.0f%% of normal size"
                                 % (100 * float(_factor)))
                affected_rows.append({
                    "name": "%s · %s" % (names.get(r.get("lane"), "Trading"),
                                         title(r)),
                    "state": state, "effect": effect,
                    "effect_short": " · ".join(_bits) or effect,
                    "decisive": bool(was_decisive)})
        started = [r for r in rows if r.get("state") in
                   ("open", "pending", "settled")]
        finished = [r for r in started if r.get("state") == "settled"]
        out["since"] = {
            "checked": len(rows), "applied": applied,
            "decisive": decisive, "affected": affected,
            "affected_rows": affected_rows,
            "started": len(started), "finished": len(finished),
            "finished_result": round(sum(float(r.get("pnl") or 0)
                                         for r in finished), 4),
            "open": sum(r.get("state") == "open" for r in rows),
            "waiting": sum(r.get("state") == "pending" for r in rows)}
    # Other lanes: newest saved learning fields, or say there are none.
    for lane, label in (("coins", "Coins"), ("polymarket", "Polymarket")):
        row = _one(farm, "SELECT * FROM dynamic_picks WHERE lane=? "
                         "ORDER BY id DESC LIMIT 1", (lane,))
        n = nums(row) if row else {}
        effect = _effect_words(lane, n)
        if not row and lane == "polymarket":
            pc = polymarket_counts(farm)
            text = ("Polymarket: %s markets, %s checks and %s candidate "
                    "refusals recorded; no trade pick or learning size "
                    "change saved yet." % (format(pc["markets"], ","),
                    format(pc["checks"], ","), format(pc["candidate_refused"], ",")))
        elif not row:
            text = "%s: no pick saved yet." % label
        elif effect:
            text = ("%s: newest pick %s. Why: %s"
                    % (label, effect,
                       _learning_plain(n.get("learning_reason"), 0)
                       or "reason not saved."))
        else:
            text = ("%s: data is recorded, but no learning change was "
                    "saved on its newest pick." % label)
        out["lanes"].append(text)
        out["lane_rows"].append(
            "%s: newest pick %s." % (label, effect) if effect
            else "%s: recorded; no learning change on its newest "
                 "pick." % label if row
            else "%s: no pick saved yet." % label)
    gaps = {"c": int((_one(farm, "SELECT COUNT(*) c FROM arb_scans")
                      or {}).get("c") or 0)
                 + _archived_total(farm, "arb_scans")}
    out["lanes"].append(
        "Price gaps: %s checks recorded. Their fee results can make "
        "coins more careful; no separate price-gap size change is saved."
        % format(int(gaps.get("c") or 0), ","))
    out["lane_rows"].append(
        "Price gaps: %s checks recorded; their fees can make coins "
        "more careful." % format(int(gaps.get("c") or 0), ","))
    # Every finished pick (bounded newest 200), then the next pick in
    # the same lane.  Outcome time is the dividing line.
    finished = _rows(
        farm, "SELECT * FROM dynamic_picks WHERE state='settled' "
              "ORDER BY COALESCE(outcome_ts,created) DESC LIMIT 200")
    for r in finished:
        ts = r.get("outcome_ts") or r.get("created") or 0
        lane = LANE_OF.get(r.get("lane"), r.get("lane"))
        raw = tuple(k for k, v in LANE_OF.items() if v == lane) or (r.get("lane"),)
        marks = ",".join("?" * len(raw))
        nxt = _one(farm, "SELECT * FROM dynamic_picks WHERE lane IN (%s) "
                         "AND created>? AND id!=? ORDER BY created,id "
                         "LIMIT 1" % marks, raw + (ts, r.get("id")))
        next_text, next_short, why_lines = "", "", []
        if not nxt:
            correction = "No next %s pick has been checked yet." % names.get(
                r.get("lane"), "same-lane")
            next_text = correction
            next_short = correction
        else:
            n = nums(nxt)
            effect = _effect_words(lane, n)
            state = {"refused": "was passed on", "open": "opened",
                     "pending": "is waiting", "settled": "finished",
                     "no_fill": "could not be bought"}.get(
                         nxt.get("state"), "was checked")
            correction = (
                "Next %s pick %s and %s. %s"
                % (names.get(r.get("lane"), ""), effect, state,
                   _learning_plain(n.get("learning_reason"), 0))
                if effect else
                "Next %s pick %s. No learning change was saved on it%s."
                % (names.get(r.get("lane"), ""), state,
                   (": " + _learning_plain(n.get("learning_reason"), 0))
                   if n.get("learning_reason") else ""))
            # Card shape: the next pick in one short line, then the
            # whole saved reason a clause a line.  The old screen
            # cut this at 260 characters with an ellipsis, so the
            # why was never actually readable.
            next_text = ("Next %s pick %s and %s."
                         % (names.get(r.get("lane"), ""), effect, state)
                         if effect else
                         "Next %s pick %s. No learning change was "
                         "saved on it." % (names.get(r.get("lane"), ""),
                                           state))
            # Card-short form for the PC trade card, which has no
            # inner scroll to hide a three-line next-pick sentence.
            short_state = state.replace("was ", "")
            bits = _effect_short(lane, n)
            next_short = ("Next %s pick: %s · %s."
                          % (names.get(r.get("lane"), ""), bits,
                             short_state)
                          if bits else
                          "Next %s pick %s. No learning change saved."
                          % (names.get(r.get("lane"), ""), state))
            why_lines = [x.strip().rstrip(".") + "."
                         for x in _learning_plain(
                             n.get("learning_reason"), 0).split(";")
                         if x.strip()]
        if nxt:
            _trail = nums(nxt).get("learning_trail") or {}
            if _trail.get("records_reviewed"):
                correction = ("Record reviewed: %d finished record(s), %d entries → Pattern: %s → Correction: %s → Next pick affected: %s → Result since: %s." % (
                    len(_trail["records_reviewed"]), sum(x.get("entries") or 0 for x in _trail["records_reviewed"]),
                    _trail.get("pattern") or "", _trail.get("correction") or "", correction,
                    ("$%.2f" % float(nxt["pnl"])) if nxt.get("pnl") is not None else "not finished yet"))
                why_lines = [
                    "Record reviewed: %d finished record(s), %d entries."
                    % (len(_trail["records_reviewed"]),
                       sum(x.get("entries") or 0
                           for x in _trail["records_reviewed"])),
                    "Pattern: %s" % (_trail.get("pattern") or "not saved"),
                    "Correction: %s" % (_trail.get("correction")
                                        or "not saved"),
                    "Result since: %s." % (
                        "$%.2f" % float(nxt["pnl"])
                        if nxt.get("pnl") is not None
                        else "not finished yet")] + why_lines
        out["trades"].append({
            "id": r.get("id"), "ts": ts, "lane": names.get(r.get("lane"), ""),
            "title": title(r), "pnl": float(r.get("pnl") or 0),
            "cost": float(r.get("dollars") or 0),
            "next_text": next_text, "next_short": next_short,
            "why_lines": why_lines,
            "correction": correction})
    chronological = list(reversed(out["trades"]))
    losses = [abs(t["pnl"]) for t in chronological if t["pnl"] < 0]
    if len(losses) >= 4:
        half = len(losses) // 2
        first = sum(losses[:half]) / half
        rest = losses[half:]
        later = sum(rest) / len(rest)
        word = ("smaller" if later < first else
                "bigger" if later > first else "the same")
        out["loss_plain"] = (
            "Average loss: $%.2f first %d · $%.2f later %d — "
            "%s so far. Small record, not proof."
            % (first, half, later, len(rest), word))
    elif losses:
        out["loss_plain"] = ("Only %d loss(es) so far — too few to say "
                             "whether losses are shrinking." % len(losses))
    else:
        out["loss_plain"] = "No finished loss yet."
    out["chronological"] = chronological
    # Accuracy and error causes: the model said X% vs what actually
    # won (market price beside it), and what each finished trade
    # did wrong, counted.  From the graded record only.
    acc = {}
    try:
        from .learning import accuracy_report, diagnosis_counts
        acc = accuracy_report(farm, now)
        out["accuracy"] = acc
        out["accuracy_lines"] = acc.get("plain_lines") or []
        diag = diagnosis_counts(farm, now)
        out["causes"] = diag
        out["cause_lines"] = diag.get("lines") or []
    except Exception:
        out["accuracy_lines"] = []
        out["cause_lines"] = []
    # The analytics layer, named honestly: the fitted model's
    # out-of-sample standing and the newest recorded features.
    model = {}
    try:
        from .analytics import analytics_status
        st = analytics_status(farm, now)
        model = st.get("model") or {}
        if st.get("plain_model"):
            out["accuracy_lines"].append(st["plain_model"])
        lf = st.get("latest_features") or {}
        if lf:
            vol = (lf.get("volatility") or {}).get("1h")
            out["accuracy_lines"].append(
                "Analytics now: distance %s%% (%s volatility "
                "units), 1h volatility %s, momentum 5m %s%%, "
                "book imbalance %s."
                % (lf.get("distance_pct"),
                   lf.get("distance_vol_units"),
                   ("%.4f" % vol) if vol else "unknown",
                   lf.get("momentum_5m_pct"),
                   lf.get("book_imbalance")))
    except Exception:
        pass
    # Fee drag per lane, from the same settled record: fees paid
    # and fees as a share of gross wins, so the cost of each lane
    # is visible next to its accuracy.
    fees = {}
    try:
        for r in _rows(farm, "SELECT lane, "
                             "COALESCE(SUM(fee),0)+COALESCE(SUM(exit_fee),0) f, "
                             "COALESCE(SUM(CASE WHEN pnl>0 THEN pnl ELSE 0 END),0) w "
                             "FROM dynamic_picks WHERE state='settled' "
                             "GROUP BY lane"):
            key = LANE_OF.get(r["lane"], r["lane"])
            slot = fees.setdefault(key, {"fees": 0.0, "gross_wins": 0.0})
            slot["fees"] += float(r["f"] or 0)
            slot["gross_wins"] += float(r["w"] or 0)
        for r in _rows(farm, "SELECT COALESCE(SUM(c.fees),0) f, "
                             "COALESCE(SUM(CASE WHEN c.realized>0 THEN c.realized ELSE 0 END),0) w "
                             "FROM spot_campaigns c WHERE c.state='CLOSED' "
                             "AND NOT EXISTS (SELECT 1 FROM dynamic_picks p "
                             "WHERE p.lane='coins' AND p.external_id=c.id)"):
            slot = fees.setdefault("coins", {"fees": 0.0, "gross_wins": 0.0})
            slot["fees"] += float(r["f"] or 0)
            slot["gross_wins"] += float(r["w"] or 0)
    except Exception:
        fees = {}
    out["fee_cards"] = fees
    # The screen and the phone paint these plain per-platform
    # cards; the dense joined strip they replaced is gone.
    out["accuracy_cards"] = _accuracy_cards(
        acc, out.get("cause_lines"), out.get("lane_rows"), model,
        fees=fees)
    # Own-past tracking (accuracy.py): is each platform calling
    # better than its own previous trades?  One plain card a
    # platform, headline = improvement over its own past, the
    # market price's score underneath as the honesty check.
    try:
        from .accuracy import tracking_cards
        out["tracking_cards"] = tracking_cards(farm, now)
    except Exception:
        out["tracking_cards"] = []
    # The learning map: the same record as nodes and real recorded
    # influence -- sources it read, patterns it found and changed,
    # and finished trades whose result changed the next pick.  A
    # line is drawn only inside one platform, or from the shared
    # coordinator; nothing decorative, nothing simulated.
    def _map_lane(text):
        t = str(text or "").lower()
        if "kalshi" in t:
            return "kalshi"
        if "polymarket" in t:
            return "polymarket"
        if "coin" in t:
            return "coins"
        if "gap" in t:
            return "gaps"
        return "shared"
    review = out.get("review") or {}
    sources = []
    for s in (review.get("sources") or [])[:8]:
        sources.append({"name": s.get("name"),
                        "count": s.get("count"),
                        "lane": _map_lane(s.get("name"))})
    patterns = []
    _since = {}
    try:
        from .accuracy import results_since as _results_since
    except Exception:
        _results_since = None
    for c in out.get("cards") or []:
        lane = _map_lane(c.get("name"))
        entry = {
            "name": c.get("name"), "lane": lane,
            "found": list(c.get("pattern_lines") or []),
            "changed": list(c.get("change_lines") or []),
            "changed_text": c.get("changed") or ""}
        # Results since this change, from the tracking record:
        # what the lane's graded chances did after the review
        # that made the change.  One computation per lane.
        if _results_since is not None and review.get("ts") \
                and lane in ("kalshi", "polymarket", "coins"):
            if lane not in _since:
                try:
                    _since[lane] = _results_since(
                        farm, lane, review["ts"], now)
                except Exception:
                    _since[lane] = ""
            if _since.get(lane):
                entry["results_since"] = _since[lane]
        patterns.append(entry)
    touched = []
    for t in out.get("trades") or []:
        touched.append({
            "id": t.get("id"), "title": t.get("title"),
            "lane": _map_lane(t.get("lane")), "pnl": t.get("pnl"),
            "cost": t.get("cost"), "ts": t.get("ts"),
            "next_short": t.get("next_short") or "",
            "next_text": t.get("next_text") or ""})
    touched.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    out["map"] = {"review_ts": review.get("ts"),
                  "total": review.get("total"),
                  "sources": sources, "patterns": patterns,
                  "touched": touched[:6],
                  "verdicts": {c.get("lane"): c.get("verdict")
                               for c in out["accuracy_cards"]}}
    # The v2.4.0 graph: per-platform nodes and recorded-
    # influence edges only, built by learning_map.build_map
    # from the same records (learning adjustments, allocation
    # adjustments, picks' saved numbers, reviews).  The legacy
    # "map" above stays for the consumers that read it; the
    # Learning screen and the phone render this graph.
    try:
        from .learning_map import build_map
        out["map_graph"] = build_map(farm, now)
    except Exception:
        out["map_graph"] = {"platforms": {}, "events": [],
                            "ts": now}
    # The opening view of the Learning screen (v2.4.2): plain
    # per-platform cards -- beating its own past, what changed
    # lately, the values in force -- from the same records.
    try:
        from .learning_map import build_overview
        out["overview"] = build_overview(farm, now)
    except Exception:
        out["overview"] = {"platforms": {}, "ts": now}
    # The variables inventory and the brain library, counted from
    # the same record.  Guarded: a missing table shows as missing,
    # never as a crash and never as invented rows.
    try:
        from .learning import data_inventory, library_view
        out["inventory"] = data_inventory(farm, now)
        out["library"] = library_view(farm, now)
    except Exception:
        out["inventory"] = {"lanes": {}, "lines": []}
        out["library"] = {"sections": [], "packets": [], "entries": 0}
    return out
